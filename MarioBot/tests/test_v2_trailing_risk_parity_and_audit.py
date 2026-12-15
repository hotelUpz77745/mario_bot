# Path: MarioBot/tests/test_v2_trailing_risk_parity_and_audit.py
# Role: Юнит-тесты для ProfitTrailingEngine, risk_parity_atr без leverage_display, персистентности рантайма и аналитики

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from MarioBot.ANALYTICS.live_analytics import LiveAnalyticsManager
from MarioBot.ANALYTICS.position_telemetry import format_coins_detail_html, format_status_positions_html
from MarioBot.CORE.config_loader import CapitalConfig, PortfolioRiskConfig, StrictConfigLoader
from MarioBot.CORE.EXECUTION.runtime_state_store import MarioRuntimeStateStore, atomic_write_json
from MarioBot.CORE.models import OpenPosition, OrderPlan
from MarioBot.CORE.spec_manager import SpecManager, SymbolSpec
from MarioBot.CORE.STRATEGY.portfolio_risk_guard import PortfolioRiskGuard
from MarioBot.CORE.STRATEGY.position_sizer import PositionSizer
from MarioBot.CORE.STRATEGY.profit_trailing_engine import ProfitTrailingEngine
from MarioPaper.CORE.paper_broker import PaperExecutionBroker


def _make_spec_mgr() -> SpecManager:
    return SpecManager(
        {
            "HBARUSDT": {"tick_size": 0.00001, "step_size": 1.0, "min_qty": 1.0, "min_notional_usd": 5.0},
            "SOLUSDT": {"tick_size": 0.01, "step_size": 0.01, "min_qty": 0.01, "min_notional_usd": 5.0},
        }
    )


class TestProfitTrailingEngine(unittest.TestCase):
    def test_step_atr_ratchet_hbar_runaway_atr_scenario(self) -> None:
        """Проверяет, что якорь entry_atr ловит обвал HBAR +27.6% даже при удвоении current_ATR."""
        eng = ProfitTrailingEngine(
            {
                "mode": "step_atr_ratchet",
                "eval_cadence": "1h_close",
                "atr_anchor_mode": "entry_atr",
                "stage_activation_logic": "or",
                "min_locked_profit_ratio": 0.03,
                "ratchet_bump_min_step_ratio": 0.005,
                "stages": [
                    {"name": "L1_ARM", "activation_atr_mult": None, "min_activation_profit_ratio": 0.05, "trail_distance_atr_mult": 2.0, "min_floor_profit_ratio": 0.03},
                    {"name": "L2_STEP", "activation_atr_mult": 6.0, "min_activation_profit_ratio": 0.12, "trail_distance_atr_mult": 1.5, "min_floor_profit_ratio": 0.07},
                    {"name": "L3_CLIMAX", "activation_atr_mult": 10.0, "min_activation_profit_ratio": 0.22, "trail_distance_atr_mult": 1.25, "min_floor_profit_ratio": 0.15},
                ],
            }
        )
        pos = OpenPosition(
            symbol="HBARUSDT",
            side="SHORT",
            qty=2000.0,
            entry_price=0.054625,
            entry_ts_ms=1_700_000_000_000,
            stop_loss=0.06144,
            take_profit=None,
            margin_used_usd=0.0,
            entry_fee_usd=0.05,
            entry_atr=0.001363,
            mfe_price=0.054625,
            mae_price=0.054625,
        )

        # 1. Падение на +13% -> взведение L2 и сужение шага
        d1 = eng.evaluate_bar(pos, 0.052, 0.0525, 0.0475, 0.0480, 1_700_003_600_000, current_atr=0.0022)
        self.assertFalse(d1.should_exit)
        self.assertTrue(pos.trail_armed)
        self.assertEqual(pos.trail_stage, 2)
        self.assertGreaterEqual(pos.ratchet_triggers_count, 1)
        self.assertEqual(pos.open_risk_usd(), 0.0)

        # 2. Кульминация обвала до 0.03952 (+27.65%) при раздутом current_ATR=0.0024 -> L3_CLIMAX (1.25 * entry_atr)
        d2 = eng.evaluate_bar(pos, 0.045, 0.0455, 0.03952, 0.0402, 1_700_007_200_000, current_atr=0.0024)
        self.assertFalse(d2.should_exit)
        self.assertEqual(pos.trail_stage, 3)
        self.assertAlmostEqual(pos.trail_stop_price or 0.0, 0.03952 + 1.25 * 0.001363, places=6)
        self.assertGreaterEqual(pos.ratchet_triggers_count, 2)

        # 3. Откат до 0.0415 (> trail_stop 0.04122) -> PROFIT_TRAIL на +24% вместо +8%!
        d3 = eng.evaluate_bar(pos, 0.0402, 0.0418, 0.0400, 0.0415, 1_700_010_800_000, current_atr=0.0024)
        self.assertTrue(d3.should_exit)
        self.assertEqual(d3.exit_reason, "PROFIT_TRAIL")
        self.assertGreater(pos.mfe_pct, 27.0)

    def test_hron_ma_smoothed_drawdown_per_coin(self) -> None:
        eng = ProfitTrailingEngine(
            {
                "mode": "ma_smoothed_drawdown",
                "eval_cadence": "1h_close",
                "sample_interval_sec": 3600,
                "min_samples": 4,
                "ma_window_samples": 3,
                "activation_profit_ratio": 0.10,
                "min_locked_profit_ratio": 0.05,
                "max_drawdown_ratio": 0.25,
                "ratchet_tiers": [
                    {"name": "MA_T1", "peak_profit_ratio": 0.20, "max_drawdown_ratio": 0.20, "min_floor_profit_ratio": 0.10}
                ],
            }
        )
        pos = OpenPosition("SOLUSDT", "SHORT", 2.0, 100.0, 0, 112.0, None, 0.0, 0.1, entry_atr=2.4)
        # Рост профита по часам: +10%, +18%, +26%, затем откат до +16%, +14% -> MA пробивает 26%*(1-0.20)=20.8%
        prices = [90.0, 82.0, 74.0, 84.0, 86.0]
        triggered = None
        for i, px in enumerate(prices, start=1):
            dec = eng.evaluate_bar(pos, px, px, px, px, i * 3_600_000, current_atr=2.4)
            if dec.should_exit:
                triggered = dec
                break
        self.assertIsNotNone(triggered)
        assert triggered is not None
        self.assertEqual(triggered.exit_reason, "MA_TRAIL_EXIT")
        self.assertTrue(pos.trail_armed)
        self.assertIn("profit_history", pos.trail_state_blob)


class TestRiskParitySizingAndRiskGuard(unittest.TestCase):
    def test_risk_parity_fixed_and_reinvest_and_clamps(self) -> None:
        sm = _make_spec_mgr()
        cfg = CapitalConfig(
            start_balance_usd=1000.0,
            leverage=None,
            max_open_positions=10,
            risk_per_trade_ratio=None,
            fixed_notional_usd=200.0,
            sizing_mode="risk_parity_atr",
            risk_parity_risk_per_trade_usd=30.0,
            risk_parity_risk_equity_ratio=None,
            risk_parity_min_notional_usd=100.0,
            risk_parity_max_notional_usd=700.0,
            risk_parity_apply_signal_multipliers=True,
        )
        sizer = PositionSizer(cfg, sm)
        # SL = 10% -> raw notional = $30 / 0.10 = $300 -> qty = 3.0 @ $100
        qty, bd = sizer.calculate_qty_with_breakdown("SOLUSDT", 1000.0, 1000.0, 100.0, 110.0, size_multiplier=1.0)
        self.assertAlmostEqual(qty, 3.0, places=2)
        self.assertAlmostEqual(bd.final_notional_usd, 300.0, places=1)

        # Очень широкий SL = 50% -> raw $60 -> clamp min $100
        qty_min, bd_min = sizer.calculate_qty_with_breakdown("SOLUSDT", 1000.0, 1000.0, 100.0, 150.0, size_multiplier=1.0)
        self.assertTrue(bd_min.clamped_min)
        self.assertAlmostEqual(qty_min * 100.0, 100.0, places=1)

        # Очень узкий SL = 2% -> raw $1500 -> clamp max $700
        qty_max, bd_max = sizer.calculate_qty_with_breakdown("SOLUSDT", 1000.0, 1000.0, 100.0, 102.0, size_multiplier=1.0)
        self.assertTrue(bd_max.clamped_max)
        self.assertAlmostEqual(qty_max * 100.0, 700.0, places=1)

        # Режим с risk_per_trade_equity_ratio (автореинвест 3% при equity=$2000 -> risk=$60 -> $600 при SL=10%)
        cfg_eq = CapitalConfig(
            start_balance_usd=1000.0,
            leverage=None,
            max_open_positions=10,
            risk_per_trade_ratio=None,
            fixed_notional_usd=200.0,
            sizing_mode="risk_parity_atr",
            risk_parity_risk_per_trade_usd=30.0,
            risk_parity_risk_equity_ratio=0.03,
            risk_parity_min_notional_usd=100.0,
            risk_parity_max_notional_usd=700.0,
            risk_parity_apply_signal_multipliers=False,
        )
        sizer_eq = PositionSizer(cfg_eq, sm)
        qty_eq, bd_eq = sizer_eq.calculate_qty_with_breakdown("SOLUSDT", 2000.0, 2000.0, 100.0, 110.0, size_multiplier=1.5)
        self.assertAlmostEqual(qty_eq, 6.0, places=2)
        self.assertAlmostEqual(bd_eq.risk_usd or 0.0, 60.0, places=2)

    def test_reinvest_risk_parity_grid_scales_bounds_with_equity(self) -> None:
        sm = _make_spec_mgr()
        root_dir = Path(__file__).resolve().parents[2]
        app_cfg = StrictConfigLoader.read_json(root_dir / "MarioBot" / "CFG" / "app.json")
        slot_cfg = dict(app_cfg["active_strategies"]["markov_alpha_top14_main"])
        slot_cfg["sizing"] = dict(slot_cfg["sizing"])
        slot_cfg["sizing"]["mode"] = "reinvest_risk_parity_grid"
        passport = StrictConfigLoader.load_strategy_passport(
            root_dir / "MarioBot" / "CFG" / "strategies" / str(slot_cfg["passport"]),
            slot_cfg=slot_cfg,
            slot_id="rrpg_test",
        )
        self.assertEqual(passport.capital.sizing_mode, "reinvest_risk_parity_grid")

        sizer = PositionSizer(passport.capital, sm)
        # 1) На старте ($1,000, scale=1.0): коридор [$150, $1,000], риск $25; SL=2% -> raw $1,250 -> clamp $1,000
        q1, b1 = sizer.calculate_qty_with_breakdown("SOLUSDT", 1000.0, 1000.0, 100.0, 102.0, size_multiplier=1.0)
        self.assertTrue(b1.clamped_max)
        self.assertAlmostEqual(q1 * 100.0, 1000.0, places=1)
        self.assertEqual(b1.to_meta(vol_mult=1.35)["vol_mult_str"], "SKIP(rp)")

        # 2) Разгон x15 ($15,000): потолок вырастает до $15,000 (SL=2% -> risk=$375 -> raw $18,750 -> clamp $15,000)
        q15, b15 = sizer.calculate_qty_with_breakdown("SOLUSDT", 15000.0, 15000.0, 100.0, 102.0, size_multiplier=1.0)
        self.assertTrue(b15.clamped_max)
        self.assertAlmostEqual(b15.risk_usd or 0.0, 375.0, places=2)
        self.assertAlmostEqual(q15 * 100.0, 15000.0, places=1)

        # 3) Просадка x0.5 ($500): нижний порог сжимается с $150 до $75 (SL=50% -> risk=$12.50 -> raw $25 -> clamp $75)
        q_dd, b_dd = sizer.calculate_qty_with_breakdown("SOLUSDT", 500.0, 500.0, 100.0, 150.0, size_multiplier=1.0)
        self.assertTrue(b_dd.clamped_min)
        self.assertAlmostEqual(q_dd * 100.0, 75.0, places=1)

        # 4) Фоллбек на фикс-риск $25 при risk_per_trade_equity_ratio=None также масштабируется по equity/start_balance
        cfg_usd = CapitalConfig(
            start_balance_usd=1000.0,
            leverage=None,
            max_open_positions=10,
            risk_per_trade_ratio=None,
            fixed_notional_usd=200.0,
            sizing_mode="reinvest_risk_parity_grid",
            risk_parity_risk_per_trade_usd=25.0,
            risk_parity_risk_equity_ratio=None,
            risk_parity_min_notional_usd=150.0,
            risk_parity_max_notional_usd=1000.0,
            risk_parity_apply_signal_multipliers=False,
        )
        sizer_usd = PositionSizer(cfg_usd, sm)
        q_u, b_u = sizer_usd.calculate_qty_with_breakdown("SOLUSDT", 4000.0, 4000.0, 100.0, 110.0, size_multiplier=1.0)
        self.assertAlmostEqual(b_u.risk_usd or 0.0, 100.0, places=2)
        self.assertAlmostEqual(q_u * 100.0, 1000.0, places=1)

    def test_portfolio_risk_guard_frees_budget_on_profitable_trail(self) -> None:
        guard = PortfolioRiskGuard(
            PortfolioRiskConfig(
                enabled=True,
                max_same_side_positions=5,
                max_portfolio_risk_ratio=0.10,
                dd_throttle_enabled=False,
                dd_tier1_ratio=0.2,
                dd_tier1_multiplier=0.6,
                dd_tier2_ratio=0.35,
                dd_tier2_multiplier=0.35,
                funding_guard_enabled=False,
                max_adverse_funding_rate=0.0005,
                adverse_funding_multiplier=0.5,
            ),
            start_equity_usd=1000.0,
        )
        # Позиция с начальным риском $120 (12% > 10%), но трейл уже заперт в прибыли (trail_stop=90 < entry=100 для SHORT)
        pos = OpenPosition(
            "SOLUSDT", "SHORT", 10.0, 100.0, 0, stop_loss=112.0, take_profit=None,
            margin_used_usd=0.0, entry_fee_usd=0.5, trail_armed=True, trail_stop_price=90.0,
        )
        dec = guard.evaluate("HBARUSDT", "SHORT", 1000.0, {"SOLUSDT": pos})
        self.assertTrue(dec.allowed)
        self.assertEqual(dec.open_risk_ratio, 0.0)


class TestPersistenceAndTelemetryAnalytics(unittest.TestCase):
    def test_runtime_persistence_roundtrip_and_legacy_compat(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = MarioRuntimeStateStore(Path(td))
            pos = OpenPosition(
                symbol="HBARUSDT",
                side="SHORT",
                qty=2000.0,
                entry_price=0.0546,
                entry_ts_ms=1_700_000_000_000,
                stop_loss=0.0614,
                take_profit=None,
                margin_used_usd=0.0,
                entry_fee_usd=0.05,
                entry_atr=0.00136,
                mfe_price=0.0395,
                mfe_pct=27.65,
                mfe_usd=30.20,
                mae_price=0.0558,
                mae_pct=2.20,
                mae_usd=2.40,
                accrued_funding_usd=0.14,
                trail_armed=True,
                trail_stage=3,
                trail_stage_name="L3_CLIMAX",
                trail_stop_price=0.0412,
                trail_step_atr=1.25,
                ratchet_triggers_count=5,
                trail_state_blob={"last_counted_stop": 0.0412, "profit_history": [0.1, 0.2]},
            )
            store.save_symbol_position("slot1", "HBARUSDT", pos)

            # Легаси-файл со старого VPS без новых полей
            legacy_path = store.symbol_path("slot1", "SOLUSDT")
            atomic_write_json(
                legacy_path,
                {
                    "symbol": "SOLUSDT",
                    "slot_id": "slot1",
                    "in_position": True,
                    "side": "SHORT",
                    "qty": 1.34,
                    "entry_price": 71.68,
                    "entry_ts_ms": 1_700_000_000_000,
                    "stop_loss": 79.56,
                    "take_profit": None,
                    "entry_fee_usd": 0.05,
                    "last_updated_ts_ms": 1_700_000_000_000,
                },
            )

            restored = store.load_slot_positions("slot1", ["HBARUSDT", "SOLUSDT"])
            self.assertEqual(set(restored.keys()), {"HBARUSDT", "SOLUSDT"})
            h = restored["HBARUSDT"]
            self.assertTrue(h.trail_armed)
            self.assertEqual(h.trail_stage, 3)
            self.assertEqual(h.ratchet_triggers_count, 5)
            self.assertAlmostEqual(h.mfe_pct, 27.65, places=2)
            self.assertAlmostEqual(h.accrued_funding_usd, 0.14, places=3)
            self.assertEqual(h.trail_state_blob["profit_history"], [0.1, 0.2])
            self.assertFalse(restored["SOLUSDT"].trail_armed)

    def test_paper_broker_full_lifecycle_analytics_and_ledger(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store = MarioRuntimeStateStore(root / "runtime")
            an = LiveAnalyticsManager("test_slot", "PAPER", 1000.0, root / "analytics", symbols=["HBARUSDT"])
            broker = PaperExecutionBroker(1000.0, 0.0005, 0.0001, "test_slot", store, analytics=an, max_open_positions=10)

            broker.on_price_tick("HBARUSDT", 0.054625)
            plan = OrderPlan(
                "HBARUSDT", "SHORT", 3000.0, 0.054625, 0.06144, None, 1_700_000_000_000, 163.88,
                entry_atr=0.001363, sizing_meta={"mode": "risk_parity_atr"}, signal_metrics={"gmm_state": "BEAR"},
            )
            self.assertTrue(broker.submit_market_with_bracket(plan))
            broker.on_price_tick("HBARUSDT", 0.05580)  # MAE
            broker.on_price_tick("HBARUSDT", 0.03952)  # MFE
            broker.apply_funding("HBARUSDT", 0.0001, 0.045)
            pos = broker.get_open_position("HBARUSDT")
            assert pos is not None
            pos.trail_armed = True
            pos.trail_stage = 3
            pos.trail_stage_name = "L3_CLIMAX"
            pos.trail_stop_price = 0.0412
            pos.ratchet_triggers_count = 4

            status_lines = format_status_positions_html(broker.get_all_open_positions(), broker.last_prices)
            self.assertTrue(any("HBARUSDT" in ln and "Peak" in ln for ln in status_lines))

            broker.on_price_tick("HBARUSDT", 0.0415)
            broker.set_pending_exit_detail("HBARUSDT", "L3_CLIMAX hit")
            self.assertTrue(broker.submit_close_market("HBARUSDT", reason="PROFIT_TRAIL"))

            summary_txt = an.report_path.read_text(encoding="utf-8")
            self.assertIn("PROFIT_TRAIL=1", summary_txt)
            self.assertIn("CLOSED TRADES (PER-POSITION AUDIT)", summary_txt)
            self.assertIn("Ratchets=4", summary_txt)
            ledger_txt = an.ledger_path.read_text(encoding="utf-8")
            self.assertIn("NetPctFromEntry;HoldHours;Reason;MFE_Pct", ledger_txt)
            html_card = format_coins_detail_html(an.state)
            self.assertIn("PROFIT_TRAIL", html_card)
            self.assertIn("Курки: <code>4</code>", html_card)

    def test_legacy_vps_runtime_and_13col_ledger_hot_upgrade(self) -> None:
        """Горячий апгрейд со старого VPS-коммита 50b562c: старый runtime JSON + старый 13-колоночный CSV мигрируют без потерь."""
        import json

        with tempfile.TemporaryDirectory() as tmp:
            rt_dir = Path(tmp) / "runtime"
            an_dir = Path(tmp) / "analytics"
            slot_dir = rt_dir / "markov_alpha_top14_paper"
            slot_dir.mkdir(parents=True, exist_ok=True)
            # 1. Старый 10-польный JSON открытой позиции (без entry_atr, mfe, trail_*)
            legacy_sol = {
                "symbol": "SOLUSDT",
                "slot_id": "markov_alpha_top14_paper",
                "in_position": True,
                "side": "SHORT",
                "qty": 1.34,
                "entry_price": 71.682831,
                "entry_ts_ms": 1764302400000,
                "stop_loss": 79.56,
                "take_profit": None,
                "entry_fee_usd": 0.048,
            }
            (slot_dir / "SOLUSDT.json").write_text(json.dumps(legacy_sol), encoding="utf-8")
            store = MarioRuntimeStateStore(rt_dir)
            loaded = store.load_slot_positions("markov_alpha_top14_paper", ["SOLUSDT"])
            self.assertIn("SOLUSDT", loaded)
            pos = loaded["SOLUSDT"]
            self.assertAlmostEqual(pos.entry_price, 71.682831)
            self.assertIsNone(pos.entry_atr)
            self.assertFalse(pos.trail_armed)
            self.assertEqual(pos.trail_state_blob, {})
            # Восстановление исторического entry_atr из |SL - Entry| / 5.0
            pos.entry_atr = abs(float(pos.stop_loss) - pos.entry_price) / 5.0
            self.assertAlmostEqual(pos.entry_atr, 1.5754338, places=5)
            store.save_symbol_position("markov_alpha_top14_paper", "SOLUSDT", pos)
            reloaded = store.load_slot_positions("markov_alpha_top14_paper", ["SOLUSDT"])["SOLUSDT"]
            self.assertAlmostEqual(reloaded.entry_atr or 0.0, 1.5754338, places=5)

            # 2. Старый 13-колоночный CSV-леджер с VPS -> автомиграция в 23 колонки без потери EquityUSD
            led_dir = an_dir / "LEDGERS"
            led_dir.mkdir(parents=True, exist_ok=True)
            led_file = led_dir / "trades_ledger_markov_alpha_top14_paper.csv"
            led_file.write_text(
                "OpenUTC;CloseUTC;Symbol;Side;Qty;Entry;Exit;MovePct;HoldHours;Reason;FeesUSD;NetPnLUSD;EquityUSD\n"
                "2026-11-27 04:00:00;2026-11-28 04:00:00;BCHUSDT;SHORT;0.422;216.128385;209.670965;2.99;24.0;SIGNAL_EXIT;0.0898;2.64;1002.64\n"
                "2026-11-27 04:00:00;2026-12-06 04:00:00;HBARUSDT;SHORT;1542.0;0.054625;0.049775;8.88;216.0;SIGNAL_EXIT;0.0805;7.40;1010.19\n",
                encoding="utf-8",
            )
            an = LiveAnalyticsManager("markov_alpha_top14_paper", "PAPER", 1000.0, an_dir, ["SOLUSDT", "BCHUSDT", "HBARUSDT"])
            pts = an.read_ledger_equity_points()
            self.assertEqual(len(pts), 2)
            self.assertAlmostEqual(pts[0][1], 1002.64, places=2)
            self.assertAlmostEqual(pts[1][1], 1010.19, places=2)
            header = led_file.read_text(encoding="utf-8").splitlines()[0].split(";")
            self.assertEqual(len(header), 23)
            self.assertEqual(header[-1], "EquityUSD")
            # Проверяем автоматический бэкфилл recent_trades из старого CSV для кнопки 'По монетам / Позы'
            self.assertEqual(len(an.state["recent_trades"]), 2)
            html_after = format_coins_detail_html(an.state)
            self.assertIn("BCHUSDT", html_after)
            self.assertIn("HBARUSDT", html_after)
            self.assertIn("+7.40", html_after)


if __name__ == "__main__":
    unittest.main()
