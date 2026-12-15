# Path: MarioBot/tests/test_portfolio_ma_closer.py
# Role: Юнит-тесты портфельного MA-автоклозера (smoothed_drawdown, ma_crossover, сбои/рестарты, 1h кулдаун и 1m бэктест)

from __future__ import annotations

import copy
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from MarioBot.CORE.config_loader import StrictConfigLoader
from MarioBot.CORE.EXECUTION.runtime_state_store import MarioRuntimeStateStore
from MarioBot.CORE.models import OrderPlan
from MarioBot.CORE.orchestrator import TradeEngineOrchestrator
from MarioBot.CORE.spec_manager import SpecManager
from MarioBot.CORE.STRATEGY.portfolio_ma_closer import PortfolioMaProfitCloser, PortfolioProfitCloserConfig
from MarioPaper.CORE.paper_broker import PaperExecutionBroker
from MarioBacktest.ENGINE.backtest_runner import BacktestRunner
from MarioBacktest.ENGINE.vision_parser import Aligned1mDataset


def _make_closer(mode: str = "smoothed_drawdown", **overrides) -> PortfolioMaProfitCloser:
    raw = {
        "enabled": True,
        "mode": mode,
        "sample_interval_sec": 60,
        "min_samples": 10 if mode == "smoothed_drawdown" else 12,
        "min_profit_equity_ratio": 0.05,
        "min_locked_profit_equity_ratio": 0.025,
        "ma_window_samples": 4,
        "max_drawdown_ratio": 0.25,
        "fast_ma_samples": 3,
        "slow_ma_samples": 8,
        "slow_non_growing_lookback_samples": 2,
        "require_slow_ma_non_growing": False,
        "reentry_cooldown_hours": 1.0,
        "max_price_staleness_sec": 120.0,
        "restart_grace_samples": 3,
        "max_gap_reset_sec": 1800.0,
    }
    raw.update(overrides)
    return PortfolioMaProfitCloser(PortfolioProfitCloserConfig.from_dict(raw), initial_equity_usd=1000.0)


class TestPortfolioMaProfitCloser(unittest.TestCase):
    def test_smoothed_drawdown_screenshot_rollback_and_5k_scaling(self) -> None:
        # 1. На депо $1,000 пик $48.31 (<5% = $50) НЕ активирует закрытие
        cl_1k = _make_closer("smoothed_drawdown", min_samples=10, ma_window_samples=4)
        for m in range(12):
            eq = 1000.0 + (48.31 if m < 8 else 18.64)
            d = cl_1k.evaluate_tick(equity_usd=eq, open_symbols=["SOLUSDT"], last_prices={"SOLUSDT": 50.0}, now_ms=m * 60_000)
            self.assertFalse(d.should_close_all)

        # 2. Пик $52.00 (>= 5% = $50) и откат 25% -> MA4 <= $52 * 0.75 = $39.0 -> триггер!
        cl_1k2 = _make_closer("smoothed_drawdown", min_samples=10, ma_window_samples=4)
        triggered = None
        for m in range(15):
            eq = 1000.0 + (52.0 if m < 10 else 32.0)
            d = cl_1k2.evaluate_tick(equity_usd=eq, open_symbols=["SOLUSDT"], last_prices={"SOLUSDT": 50.0}, now_ms=m * 60_000)
            if d.should_close_all:
                triggered = d
                break
        self.assertIsNotNone(triggered)
        self.assertEqual(triggered.reason, "PORTFOLIO_MA_TP")
        self.assertGreater(triggered.cycle_net_usd, 25.0)

        # 3. Масштабирование порога на $5,000 (5% = $250): прибыль $52 не триггерит!
        cl_5k = PortfolioMaProfitCloser(cl_1k.cfg, initial_equity_usd=5000.0)
        for m in range(16):
            eq = 5000.0 + (60.0 if m < 10 else 35.0)
            d = cl_5k.evaluate_tick(equity_usd=eq, open_symbols=["SOLUSDT"], last_prices={"SOLUSDT": 50.0}, now_ms=m * 60_000)
            self.assertFalse(d.should_close_all)

    def test_ma_crossover_respects_floor_and_non_growing_slow(self) -> None:
        cl = _make_closer(
            "ma_crossover", min_samples=10, fast_ma_samples=3, slow_ma_samples=8,
            min_profit_equity_ratio=0.05, min_locked_profit_equity_ratio=0.04,
            require_slow_ma_non_growing=True, slow_non_growing_lookback_samples=2,
        )
        # Рост до +$70, затем плавный разворот до +$41 (> пола $40), MA_slow прекращает рост -> триггер!
        curve = [10.0, 20.0, 35.0, 50.0, 65.0, 70.0, 70.0, 65.0, 55.0, 48.0, 44.0, 42.0, 41.5, 41.0]
        fired = False
        for m, pnl in enumerate(curve):
            d = cl.evaluate_tick(equity_usd=1000.0 + pnl, open_symbols=["ADAUSDT"], last_prices={"ADAUSDT": 0.5}, now_ms=m * 60_000)
            if d.should_close_all:
                fired = True
                break
        self.assertTrue(fired)

        # Жёсткий блок при откате ниже пола $40
        cl_low = _make_closer(
            "ma_crossover", min_samples=10, fast_ma_samples=3, slow_ma_samples=8,
            min_profit_equity_ratio=0.05, min_locked_profit_equity_ratio=0.04,
        )
        for m, pnl in enumerate([55.0] * 8 + [35.0, 35.0, 35.0]):
            d = cl_low.evaluate_tick(equity_usd=1000.0 + pnl, open_symbols=["ADAUSDT"], last_prices={"ADAUSDT": 0.5}, now_ms=m * 60_000)
            self.assertFalse(d.should_close_all)

    def test_stale_price_outage_restart_grace_and_store_preservation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = MarioRuntimeStateStore(Path(tmp))
            cl = _make_closer("smoothed_drawdown", min_samples=6, ma_window_samples=3, restart_grace_samples=3)
            # 1. Сетевой сбой: один из открытых символов с устаревшим тиком (>120s) -> сэмплирование и триггер заблокированы
            d_stale = cl.evaluate_tick(
                equity_usd=1060.0, open_symbols=["SOLUSDT", "ADAUSDT"],
                last_prices={"SOLUSDT": 50.0, "ADAUSDT": 0.5},
                last_price_ts_ms={"SOLUSDT": 1_000_000, "ADAUSDT": 800_000},
                now_ms=1_000_000,
            )
            self.assertFalse(d_stale.should_close_all)
            self.assertEqual(len(cl.profit_history), 0)

            # 2. Накапливаем живую историю + пик $60, сохраняем в _slot_state.json
            for m in range(7):
                t = (m + 1) * 60_000
                cl.evaluate_tick(
                    equity_usd=1060.0, open_symbols=["SOLUSDT"], last_prices={"SOLUSDT": 50.0},
                    last_price_ts_ms={"SOLUSDT": t}, now_ms=t,
                )
            store.load_slot_meta("slot1", 1000.0)
            store.save_portfolio_closer_state("slot1", cl.export_state())
            # Проверка: save_slot_meta при обновлении позиции НЕ стирает portfolio_closer_state!
            store.save_slot_meta("slot1", 1000.0, 1000.0, 5)
            reloaded = store.load_slot_meta("slot1", 1000.0)
            self.assertIsNotNone(reloaded["portfolio_closer_state"])

            # 3. Рестарт: после restore_state требуются 3 свежих бакета (restart_grace_samples=3), на 1-2 тиках триггера НЕТ!
            cl2 = _make_closer("smoothed_drawdown", min_samples=6, ma_window_samples=3, restart_grace_samples=3)
            cl2.restore_state(reloaded["portfolio_closer_state"], 1000.0)
            for idx in (8, 9):
                t = idx * 60_000
                d_r = cl2.evaluate_tick(
                    equity_usd=1032.0, open_symbols=["SOLUSDT"], last_prices={"SOLUSDT": 50.0},
                    last_price_ts_ms={"SOLUSDT": t}, now_ms=t,
                )
                self.assertFalse(d_r.should_close_all)
            t10 = 10 * 60_000
            d_ok = cl2.evaluate_tick(
                equity_usd=1032.0, open_symbols=["SOLUSDT"], last_prices={"SOLUSDT": 50.0},
                last_price_ts_ms={"SOLUSDT": t10}, now_ms=t10,
            )
            self.assertTrue(d_ok.should_close_all)

            # 4. Длительный разрыв > max_gap_reset_sec (1800s): история MA сбрасывается без падения
            t_gap = t10 + 3_600_000
            d_gap = cl2.evaluate_tick(
                equity_usd=1032.0, open_symbols=["SOLUSDT"], last_prices={"SOLUSDT": 50.0},
                last_price_ts_ms={"SOLUSDT": t_gap}, now_ms=t_gap,
            )
            self.assertFalse(d_gap.should_close_all)
            self.assertEqual(len(cl2.profit_history), 1)

    def test_orchestrator_closes_basket_and_enforces_1h_cooldown(self) -> None:
        app_cfg = StrictConfigLoader.read_json(ROOT_DIR / "MarioBot" / "CFG" / "app.json")
        slot_cfg = copy.deepcopy(app_cfg["active_strategies"]["markov_alpha_top14_main"])
        slot_cfg["symbols"] = ["SOLUSDT", "ADAUSDT"]
        raw_p = StrictConfigLoader.read_json(
            ROOT_DIR / "MarioBot" / "CFG" / "strategies" / "markov_pure_4h_gmm_conf_antichop_exit_sw_sl5_top14_r15_port_ma.json"
        )
        raw_p["portfolio_profit_closer"]["min_samples"] = 4
        raw_p["portfolio_profit_closer"]["ma_window_samples"] = 2
        raw_p["portfolio_profit_closer"]["restart_grace_samples"] = 1
        passport = StrictConfigLoader.parse_strategy_passport(raw_p, slot_cfg=slot_cfg, slot_id="test_slot")
        specs = SpecManager.from_app_config(ROOT_DIR / "MarioBot", app_cfg)

        with tempfile.TemporaryDirectory() as tmp:
            store = MarioRuntimeStateStore(Path(tmp))
            broker = PaperExecutionBroker(1000.0, 0.0005, 0.0001, "test_slot", store)
            orch = TradeEngineOrchestrator(passport, specs, broker)
            t0 = 1_760_000_000_000
            broker.on_price_tick("SOLUSDT", 50.0, t0)
            broker.on_price_tick("ADAUSDT", 0.50, t0)
            broker.submit_market_with_bracket(OrderPlan("SOLUSDT", "SHORT", 10.0, 50.0, 58.0, None, t0, 500.0))
            broker.submit_market_with_bracket(OrderPlan("ADAUSDT", "SHORT", 1000.0, 0.50, 0.58, None, t0, 500.0))

            # Прокачиваем прибыль до +$180 (> 15%), затем откат к +$100 (> 7.5% пол и <= $180 * 0.75 = $135)
            for m, (ps, pa) in enumerate([(41.0, 0.41), (41.0, 0.41), (45.0, 0.45), (45.0, 0.45)]):
                tm = t0 + (m + 1) * 60_000
                broker.on_price_tick("SOLUSDT", ps, tm)
                broker.on_price_tick("ADAUSDT", pa, tm)
                dec = orch.on_portfolio_tick(tm)
                if dec.should_close_all:
                    break
            self.assertEqual(broker.open_positions_count(), 0)
            self.assertTrue(orch.portfolio_closer.is_cooldown_active("SOLUSDT", "SHORT", t0 + 5 * 60_000))
            self.assertFalse(orch.portfolio_closer.is_cooldown_active("SOLUSDT", "LONG", t0 + 5 * 60_000))
            self.assertFalse(orch.portfolio_closer.is_cooldown_active("SOLUSDT", "SHORT", t0 + 65 * 60_000))

    def test_backtest_runner_triggers_portfolio_ma_tp_intrabar(self) -> None:
        app_cfg = StrictConfigLoader.read_json(ROOT_DIR / "MarioBot" / "CFG" / "app.json")
        slot_cfg = copy.deepcopy(app_cfg["active_strategies"]["markov_alpha_top14_main"])
        slot_cfg["symbols"] = ["SOLUSDT"]
        raw_p = StrictConfigLoader.read_json(
            ROOT_DIR / "MarioBot" / "CFG" / "strategies" / "markov_pure_4h_gmm_conf_antichop_exit_sw_sl5_top14_r15_port_ma.json"
        )
        raw_p["markov_regime"]["enabled"] = True
        raw_p["markov_regime"]["min_history_states"] = 10
        raw_p["market_sentinel"]["enabled"] = False
        raw_p["signal"]["params"]["threshold_mode"] = "fixed"
        raw_p["signal"]["params"]["min_efficiency_ratio"] = None
        raw_p["signal"]["params"]["exit_on_sideways"] = False
        raw_p["portfolio_profit_closer"]["min_samples"] = 5
        raw_p["portfolio_profit_closer"]["ma_window_samples"] = 2
        raw_p["portfolio_profit_closer"]["restart_grace_samples"] = 1
        passport = StrictConfigLoader.parse_strategy_passport(raw_p, slot_cfg=slot_cfg, slot_id="bt_port")
        specs = SpecManager.from_app_config(ROOT_DIR / "MarioBot", app_cfg)

        # Строим синтетический 1m датасет с выравниванием на 00:00 UTC:
        # 45д прогрева (устойчивый LONG-тренд для fixed Markov >= 10 состояний), вход на 04:00 UTC (минута 240),
        # затем всплеск +20% и откат до +8% -> срабатывает PORTFOLIO_MA_TP
        warm_n = 45 * 24 * 60
        sim_n = 24 * 60
        t_start = 1_760_054_400_000  # ровно 00:00 UTC (2025-10-10 00:00:00 UTC)
        w_ts = np.asarray([t_start - (warm_n - i) * 60_000 for i in range(warm_n)], dtype=np.int64)
        w_px = np.linspace(50.0, 100.0, warm_n, dtype=np.float64)
        w_oh = np.zeros((warm_n, 1, 5), dtype=np.float64)
        w_oh[:, 0, :4] = w_px[:, None]
        w_oh[:, 0, 1] += 0.5
        w_oh[:, 0, 2] -= 0.5
        w_oh[:, 0, 4] = 100.0

        s_ts = np.asarray([t_start + i * 60_000 for i in range(sim_n)], dtype=np.int64)
        s_px = np.full(sim_n, 100.0, dtype=np.float64)
        # Начиная с минуты 250 (после 04:00 входа) цена взлетает +20% (портфель >> +5%) и затем откатывает до +8%
        s_px[250:310] = 120.0
        s_px[310:] = 108.0
        s_oh = np.zeros((sim_n, 1, 5), dtype=np.float64)
        s_oh[:, 0, :4] = s_px[:, None]
        s_oh[:, 0, 4] = 100.0

        ds = Aligned1mDataset(
            symbols=["SOLUSDT"],
            warmup_ts_ms=w_ts,
            warmup_ohlcv=w_oh,
            warmup_valid=np.ones((warm_n, 1), dtype=bool),
            sim_ts_ms=s_ts,
            sim_ohlcv=s_oh,
            sim_valid=np.ones((sim_n, 1), dtype=bool),
        )
        runner = BacktestRunner(specs, {"taker_fee_rate": 0.0005, "maker_fee_rate": 0.0002, "slippage_rate": 0.0001, "tp_slippage_rate": 0.0, "annualization_days": 365, "equity_sample_interval_minutes": 60})
        res = runner.run_passport(passport, ds, include_trades=True)
        self.assertGreaterEqual(res["exit_reasons"].get("PORTFOLIO_MA_TP", 0), 1)


if __name__ == "__main__":
    unittest.main()
