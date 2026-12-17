# Path: MarioBot/tests/test_per_symbol_sizing.py
# Role: Юнит-тесты пер-символьного сайзинга (HRON_3 bootstrap CFG/sizing, не-перезапись правок, PositionSizer/Orchestrator per-symbol)

from __future__ import annotations

import copy
import dataclasses
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from MarioBot.CORE.config_loader import StrategyPassport, StrictConfigLoader
from MarioBot.CORE.EXECUTION.mock_live_broker import MockLiveExecutionBroker
from MarioBot.CORE.EXECUTION.sizing_bootstrap import PerSymbolSizingBootstrap
from MarioBot.CORE.models import Candle, SignalEvent
from MarioBot.CORE.orchestrator import TradeEngineOrchestrator
from MarioBot.CORE.spec_manager import SpecManager
from MarioBot.CORE.STRATEGY.base_signal_plugin import BaseSignalPlugin
from MarioBot.CORE.STRATEGY.position_sizer import PositionSizer


class _DualCoinSignalPlugin(BaseSignalPlugin):
    """Эмитирует одинаковый LONG-сигнал (ATR=2%, SL=-10%) для тестирования per-symbol сайзера."""

    def __init__(self) -> None:
        self.fired: set[str] = set()

    def update_and_evaluate(self, symbol: str, candle: Candle) -> SignalEvent | None:
        if symbol in self.fired:
            return None
        self.fired.add(symbol)
        return SignalEvent(
            symbol=symbol,
            side="LONG",
            signal_ts_ms=candle.close_ts_ms,
            entry_ref_price=candle.close,
            broken_level_price=candle.close,
            broken_level_bar_index=1,
            origin_extreme_price=candle.close * 0.90,
            size_multiplier=1.0,
            confidence_multiplier=1.0,
            volatility_multiplier=1.35,
            entry_atr=candle.close * 0.02,
        )


class TestMarioPerSymbolSizing(unittest.TestCase):
    def setUp(self) -> None:
        self.bot_dir = ROOT_DIR / "MarioBot"
        self.paper_dir = ROOT_DIR / "MarioPaper"
        self.app_cfg = StrictConfigLoader.read_json(self.bot_dir / "CFG" / "app.json")
        self.spec_mgr = SpecManager.from_app_config(self.bot_dir, self.app_cfg)

    def test_bootstrap_one_time_creation_and_preserves_manual_edits(self) -> None:
        slot_cfg = copy.deepcopy(self.app_cfg["active_strategies"]["markov_alpha_top14_main"])
        with tempfile.TemporaryDirectory() as td:
            sizing_dir = Path(td) / "CFG" / "sizing"
            sym_map_1 = PerSymbolSizingBootstrap.bootstrap_and_load_for_slot(
                sizing_dir=sizing_dir,
                slot_cfg=slot_cfg,
                symbols=["ADAUSDT", "ETHUSDT", "LINKUSDT"],
                create_missing=True,
            )
            tpl_path = sizing_dir / "template.json"
            eth_path = sizing_dir / "symbols" / "ETHUSDT.json"
            ada_path = sizing_dir / "symbols" / "ADAUSDT.json"
            self.assertTrue(tpl_path.exists())
            self.assertTrue(eth_path.exists())
            self.assertTrue(ada_path.exists())
            base_min = float(slot_cfg["sizing"][slot_cfg["sizing"]["mode"]]["min_notional_usd"])
            self.assertAlmostEqual(sym_map_1["ETHUSDT"].risk_parity_min_notional_usd or 0.0, base_min, places=4)

            # Ручная правка ETHUSDT.json: индивидуальный режим reinvest_risk_parity_grid и min=350
            eth_raw = json.loads(eth_path.read_text(encoding="utf-8"))
            eth_raw["mode"] = "reinvest_risk_parity_grid"
            eth_raw["reinvest_risk_parity_grid"]["min_notional_usd"] = 350.0
            eth_raw["risk_parity_atr"]["min_notional_usd"] = 350.0
            eth_path.write_text(json.dumps(eth_raw, indent=2), encoding="utf-8")

            # Изменяем template.json -> существующие ETHUSDT/ADAUSDT НЕ перезаписываются, новая SOLUSDT берёт новый шаблон
            tpl_raw = json.loads(tpl_path.read_text(encoding="utf-8"))
            tpl_raw["risk_parity_atr"]["min_notional_usd"] = 123.0
            tpl_raw["reinvest_risk_parity_grid"]["min_notional_usd"] = 123.0
            tpl_path.write_text(json.dumps(tpl_raw, indent=2), encoding="utf-8")

            sym_map_2 = PerSymbolSizingBootstrap.bootstrap_and_load_for_slot(
                sizing_dir=sizing_dir,
                slot_cfg=slot_cfg,
                symbols=["ADAUSDT", "ETHUSDT", "SOLUSDT"],
                create_missing=True,
            )
            self.assertEqual(sym_map_2["ETHUSDT"].sizing_mode, "reinvest_risk_parity_grid")
            self.assertAlmostEqual(sym_map_2["ETHUSDT"].risk_parity_min_notional_usd or 0.0, 350.0, places=4)
            self.assertAlmostEqual(sym_map_2["ADAUSDT"].risk_parity_min_notional_usd or 0.0, base_min, places=4)
            self.assertAlmostEqual(sym_map_2["SOLUSDT"].risk_parity_min_notional_usd or 0.0, 123.0, places=4)

            with self.assertRaises(FileNotFoundError):
                PerSymbolSizingBootstrap.bootstrap_and_load_for_slot(
                    sizing_dir=sizing_dir,
                    slot_cfg=slot_cfg,
                    symbols=["XRPUSDT"],
                    create_missing=False,
                )

            slot_cfg["per_symbol_sizing"]["enabled"] = False
            self.assertEqual(
                PerSymbolSizingBootstrap.bootstrap_and_load_for_slot(sizing_dir, slot_cfg, ["ADAUSDT"], create_missing=False),
                {},
            )

    def test_position_sizer_and_orchestrator_resolve_per_symbol_overrides(self) -> None:
        slot_cfg = copy.deepcopy(self.app_cfg["active_strategies"]["markov_alpha_top14_main"])
        slot_cfg["symbols"] = ["ADAUSDT", "ETHUSDT"]
        slot_cfg["sizing"]["mode"] = "reinvest_risk_parity_grid"
        slot_cfg["sizing"]["reinvest_risk_parity_grid"]["min_notional_usd"] = 100.0
        slot_cfg["sizing"]["reinvest_risk_parity_grid"]["max_notional_usd"] = 1000.0

        with tempfile.TemporaryDirectory() as td:
            sizing_dir = Path(td) / "sizing"
            strat_dir = self.bot_dir / "CFG" / "strategies"
            # Первичный bootstrap: создаёт template.json, ADAUSDT.json ($100) и ETHUSDT.json ($100)
            PerSymbolSizingBootstrap.load_slot_passport(strat_dir, sizing_dir, "slot_t", slot_cfg)
            # Индивидуальный ручной оверрайд для ETHUSDT -> min=$350, и повторная загрузка паспорта
            eth_path = sizing_dir / "symbols" / "ETHUSDT.json"
            eth_raw = json.loads(eth_path.read_text(encoding="utf-8"))
            eth_raw["reinvest_risk_parity_grid"]["min_notional_usd"] = 350.0
            eth_path.write_text(json.dumps(eth_raw, indent=2), encoding="utf-8")

            passport: StrategyPassport = PerSymbolSizingBootstrap.load_slot_passport(strat_dir, sizing_dir, "slot_t", slot_cfg)
            self.assertAlmostEqual(passport.resolve_capital("ETHUSDT").risk_parity_min_notional_usd or 0.0, 350.0, places=4)
            self.assertAlmostEqual(passport.resolve_capital("ADAUSDT").risk_parity_min_notional_usd or 0.0, 100.0, places=4)

            sizer = PositionSizer(passport.capital, self.spec_mgr, symbol_configs=passport.symbol_sizing)
            # При SL=50% ($25 / 0.50 = $50 raw < min): ADA clamps до $100, ETH clamps до $350 на equity=$1,000
            q_ada, b_ada = sizer.calculate_qty_with_breakdown("ADAUSDT", 1000.0, 1000.0, 1.0, 0.5, size_multiplier=1.0)
            q_eth, b_eth = sizer.calculate_qty_with_breakdown("ETHUSDT", 1000.0, 1000.0, 2000.0, 1000.0, size_multiplier=1.0)
            self.assertTrue(b_ada.clamped_min)
            self.assertTrue(b_eth.clamped_min)
            self.assertAlmostEqual(q_ada * 1.0, 100.0, delta=2.0)
            self.assertAlmostEqual(q_eth * 2000.0, 350.0, delta=4.0)

            # На equity=$2,000 обе границы масштабируются x2 (ADA -> $200, ETH -> $700)
            q_ada2, _ = sizer.calculate_qty_with_breakdown("ADAUSDT", 2000.0, 2000.0, 1.0, 0.5, size_multiplier=1.0)
            q_eth2, _ = sizer.calculate_qty_with_breakdown("ETHUSDT", 2000.0, 2000.0, 2000.0, 1000.0, size_multiplier=1.0)
            self.assertAlmostEqual(q_ada2 * 1.0, 200.0, delta=2.0)
            self.assertAlmostEqual(q_eth2 * 2000.0, 700.0, delta=6.0)

            # Проверка интеграции в TradeEngineOrchestrator (SOL -> fixed $500 vs ADA -> standard risk_parity)
            ada_path = sizing_dir / "symbols" / "ADAUSDT.json"
            ada_raw = json.loads(ada_path.read_text(encoding="utf-8"))
            ada_raw["mode"] = "fixed"
            ada_raw["fixed"]["notional_usd"] = 420.0
            ada_raw["fixed"]["apply_signal_multipliers"] = False
            ada_path.write_text(json.dumps(ada_raw, indent=2), encoding="utf-8")

            p_orch = PerSymbolSizingBootstrap.load_slot_passport(strat_dir, sizing_dir, "slot_t", slot_cfg)
            p_orch_clean = dataclasses.replace(
                p_orch,
                markov_regime=dataclasses.replace(p_orch.markov_regime, enabled=False),
                market_sentinel=dataclasses.replace(p_orch.market_sentinel, enabled=False),
            )
            broker = MockLiveExecutionBroker(start_balance_usd=1000.0, leverage=None, taker_fee_rate=0.0005)
            orch = TradeEngineOrchestrator(p_orch_clean, self.spec_mgr, broker, signal_plugin=_DualCoinSignalPlugin())
            t0 = 1_700_000_000_000
            plan_ada = orch.on_candle_close("ADAUSDT", Candle("ADAUSDT", t0, t0 + 14_400_000, 1.0, 1.01, 0.99, 1.0, 1000.0))
            assert plan_ada is not None
            self.assertAlmostEqual(plan_ada.notional_usd, 420.0, delta=2.0)
            self.assertEqual(plan_ada.sizing_meta["mode"], "fixed")


if __name__ == "__main__":
    unittest.main()
