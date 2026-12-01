# Path: MarioBot/tests/test_equity_peak_and_chart.py
# Role: Юнит-тесты трекинга абсолютного пика баланса (ATH по сделкам бота), EquitySnapshotStore, графика эквити и TG-роутера

from __future__ import annotations

import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from MarioBot.ANALYTICS.equity_trajectory import EquitySnapshotStore
from MarioBot.ANALYTICS.live_analytics import LiveAnalyticsManager
from MarioBot.ANALYTICS.plotter import MATPLOTLIB_AVAILABLE, generate_equity_curve
from MarioBot.CORE.EXECUTION.cluster_runtime import MarioClusterRuntime
from MarioBot.CORE.models import ClosedTrade
from MarioBot.TG.keyboards import get_analytics_inline_keyboard
from MarioBot.TG.log_export_service import LogExportService
from MarioBot.TG.router import MarioTelegramRouter


class TestMarioEquityPeakAndChart(unittest.TestCase):
    def test_snapshot_store_throttling_persistence_and_ledger_merge(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cache_file = Path(td) / "equity_snapshots_cache.json"
            store = EquitySnapshotStore(cache_file, interval_sec=300, retention_days=30.0)
            now_ms = int(time.time() * 1000)

            self.assertTrue(store.record_snapshot("mario_1", 1000.0, now_ms=now_ms - 600_000))
            self.assertFalse(store.record_snapshot("mario_1", 1012.0, now_ms=now_ms - 500_000))
            self.assertTrue(store.record_snapshot("mario_1", 1055.25, now_ms=now_ms - 400_000, force=True))
            self.assertTrue(store.record_snapshot("mario_1", 1028.0, now_ms=now_ms - 60_000))

            store2 = EquitySnapshotStore(cache_file, interval_sec=300, retention_days=30.0)
            self.assertEqual(len(store2.get_snapshots("mario_1")), 3)
            self.assertAlmostEqual(store2.get_max_recorded_equity("mario_1") or 0.0, 1055.25, places=4)

            times, net_profits, balances = store2.extract_series(
                scope_id="mario_1",
                start_balance=1000.0,
                current_equity=1035.0,
                ledger_points=[(now_ms - 900_000, 1010.0)],
            )
            self.assertGreaterEqual(len(times), 4)
            self.assertEqual(len(times), len(balances))
            self.assertEqual(len(times), len(net_profits))
            self.assertAlmostEqual(balances[-1], 1035.0, places=2)
            self.assertAlmostEqual(net_profits[-1], 35.0, places=2)
            self.assertIn(1055.25, balances)

    def test_bot_only_ath_floating_closed_funding_and_legacy_json_migration(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            storage_dir = Path(td)
            now_ms = int(time.time() * 1000)

            mgr = LiveAnalyticsManager("mario_ath", "PAPER", 1000.0, storage_dir, symbols=["SOLUSDT"])
            # 1. Плавающий ATH на открытой позиции (строго по расчёту бота, без обращения к балансу биржи)
            mgr.on_live_tick(1092.5, now_ms=now_ms - 300_000, has_open_positions=True)
            self.assertAlmostEqual(mgr.state["peak_equity_usd"], 1092.5, places=2)
            self.assertEqual(mgr.state["peak_equity_ts_ms"], now_ms - 300_000)
            self.assertAlmostEqual(mgr.state["peak_realized_equity_usd"], 1000.0, places=2)

            # 2. Закрытие прибыльной сделки (+$50 net) -> closed peak $1050, абсолютный ATH остаётся $1092.5
            t1 = ClosedTrade(
                symbol="SOLUSDT",
                side="LONG",
                qty=10.0,
                entry_price=100.0,
                exit_price=105.1,
                entry_ts_ms=now_ms - 360_000,
                exit_ts_ms=now_ms - 240_000,
                stop_loss=90.0,
                take_profit=None,
                gross_pnl_usd=51.0,
                fees_usd=1.0,
                net_pnl_usd=50.0,
                exit_reason="PROFIT_TRAIL",
                margin_used_usd=500.0,
            )
            mgr.record_closed_trade(t1, current_equity_usd=1050.0)
            self.assertAlmostEqual(mgr.state["peak_realized_equity_usd"], 1050.0, places=2)
            self.assertAlmostEqual(mgr.state["peak_equity_usd"], 1092.5, places=2)

            # 3. Начисление положительного фандинга (+$3.5) -> closed peak обновляется до $1053.5
            mgr.record_funding("SOLUSDT", 3.5, current_equity_usd=1053.5)
            self.assertAlmostEqual(mgr.state["peak_realized_equity_usd"], 1053.5, places=2)

            # 4. Убыточная сделка (-$80) -> equity падает до $973.5, оба пика сохраняются
            t2 = ClosedTrade(
                symbol="SOLUSDT",
                side="SHORT",
                qty=10.0,
                entry_price=100.0,
                exit_price=107.9,
                entry_ts_ms=now_ms - 180_000,
                exit_ts_ms=now_ms - 120_000,
                stop_loss=110.0,
                take_profit=None,
                gross_pnl_usd=-79.0,
                fees_usd=1.0,
                net_pnl_usd=-80.0,
                exit_reason="STOP_LOSS",
                margin_used_usd=500.0,
            )
            mgr.record_closed_trade(t2, current_equity_usd=973.5)
            self.assertAlmostEqual(mgr.state["peak_equity_usd"], 1092.5, places=2)
            self.assertAlmostEqual(mgr.state["peak_realized_equity_usd"], 1053.5, places=2)
            self.assertAlmostEqual(mgr.state["min_equity_usd"], 973.5, places=2)
            self.assertGreater(mgr.state["max_drawdown_usd"], 118.9)

            # 5. Миграция старого analytics.json без полей peak_realized_equity_usd / peak_equity_ts_ms
            raw = json.loads(mgr.json_path.read_text(encoding="utf-8"))
            raw.pop("peak_realized_equity_usd", None)
            raw.pop("peak_equity_ts_ms", None)
            raw.pop("min_equity_ts_ms", None)
            mgr.json_path.write_text(json.dumps(raw), encoding="utf-8")

            reloaded = LiveAnalyticsManager("mario_ath", "PAPER", 1000.0, storage_dir, symbols=["SOLUSDT"])
            # Восстанавливает закрытый пик из CSV-леджера ($1050) и абсолютный ATH ($1092.5)
            self.assertAlmostEqual(reloaded.state["peak_realized_equity_usd"], 1050.0, places=2)
            self.assertAlmostEqual(reloaded.state["peak_equity_usd"], 1092.5, places=2)
            self.assertIsNotNone(reloaded.state["peak_equity_ts_ms"])

    def test_game_loop_step_tracks_floating_ath_and_5min_snapshots(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            analytics = LiveAnalyticsManager("slot_gl", "PAPER", 1000.0, Path(td) / "an", symbols=["SOLUSDT"])
            eq_holder = [1000.0]
            open_holder = [1]

            fake_broker = SimpleNamespace(
                get_equity_usd=lambda: eq_holder[0],
                open_positions_count=lambda: open_holder[0],
                check_virtual_triggers=lambda _ts: [],
            )
            fake_slot = SimpleNamespace(slot_id="slot_gl", broker=fake_broker, analytics=analytics)
            rt = object.__new__(MarioClusterRuntime)
            rt.slots = [fake_slot]
            rt.armor = None

            now_ms = int(time.time() * 1000)
            eq_holder[0] = 1084.75
            rt.game_loop_step(now_ms=now_ms - 400_000)
            self.assertAlmostEqual(analytics.state["peak_equity_usd"], 1084.75, places=2)

            # Откат цены -> пик не теряется, а через >5 мин дописывается второй слепок
            eq_holder[0] = 1018.25
            rt.game_loop_step(now_ms=now_ms - 50_000)
            self.assertAlmostEqual(analytics.state["peak_equity_usd"], 1084.75, places=2)
            self.assertEqual(len(analytics.snapshot_store.get_snapshots("slot_gl")), 2)

    @unittest.skipUnless(MATPLOTLIB_AVAILABLE, "matplotlib is not installed")
    def test_generate_equity_curve_png_zero_and_multi_trade(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            storage_dir = Path(td)
            now_ms = int(time.time() * 1000)

            fresh = LiveAnalyticsManager("mario_empty", "PAPER", 1000.0, storage_dir, symbols=["SOLUSDT"])
            png_empty = generate_equity_curve(fresh)
            self.assertIsNotNone(png_empty)
            assert png_empty is not None
            self.assertTrue(png_empty.exists())
            raw_empty = png_empty.read_bytes()
            self.assertTrue(raw_empty.startswith(b"\x89PNG\r\n\x1a\n"))
            self.assertGreater(len(raw_empty), 10_000)

            mgr = LiveAnalyticsManager("mario_multi", "PAPER", 1000.0, storage_dir, symbols=["SOLUSDT"])
            mgr.on_live_tick(1120.0, now_ms=now_ms - 600_000, has_open_positions=True)
            t1 = ClosedTrade(
                symbol="SOLUSDT",
                side="LONG",
                qty=10.0,
                entry_price=100.0,
                exit_price=107.5,
                entry_ts_ms=now_ms - 700_000,
                exit_ts_ms=now_ms - 400_000,
                stop_loss=92.0,
                take_profit=None,
                gross_pnl_usd=75.0,
                fees_usd=0.8,
                net_pnl_usd=74.2,
                exit_reason="PROFIT_TRAIL",
                margin_used_usd=500.0,
            )
            mgr.record_closed_trade(t1, current_equity_usd=1074.2)
            mgr.on_live_tick(1041.0, now_ms=now_ms - 60_000, has_open_positions=True)

            png_multi = generate_equity_curve(mgr)
            self.assertIsNotNone(png_multi)
            assert png_multi is not None
            self.assertTrue(png_multi.exists())
            raw_multi = png_multi.read_bytes()
            self.assertTrue(raw_multi.startswith(b"\x89PNG\r\n\x1a\n"))
            self.assertGreater(len(raw_multi), 15_000)

    @unittest.skipUnless(MATPLOTLIB_AVAILABLE, "matplotlib is not installed")
    def test_telegram_analytics_card_status_and_chart_callback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            now_ms = int(time.time() * 1000)
            analytics = LiveAnalyticsManager("mario_tg", "PAPER", 1000.0, td_p / "an", symbols=["SOLUSDT"])
            analytics.on_live_tick(1115.5, now_ms=now_ms - 120_000, has_open_positions=True)
            analytics.update_live_equity(1045.0, now_ms=now_ms - 10_000)
            analytics.flush()

            fake_broker = SimpleNamespace(
                get_all_open_positions=lambda: {},
                last_prices={},
                get_equity_usd=lambda: 1045.0,
            )
            fake_cap = SimpleNamespace(
                sizing_mode="reinvest",
                reinvest_notional_equity_ratio=0.12,
                fixed_notional_usd=0.0,
                leverage=2,
                max_open_positions=14,
            )
            fake_slot = SimpleNamespace(
                slot_id="mario_tg",
                passport=SimpleNamespace(capital=fake_cap),
                broker=fake_broker,
                analytics=analytics,
            )
            fake_rt = SimpleNamespace(
                mode="PAPER",
                is_paused=False,
                app_cfg={"binance_futures": {"dry_run": False}},
                slots=[fake_slot],
                price_hub=None,
                armor=None,
                game_loop_interval_sec=0.1,
            )
            router = MarioTelegramRouter(fake_rt, LogExportService(td_p, SimpleNamespace(create_backup_file=lambda *a, **k: None)))

            kb = get_analytics_inline_keyboard()
            cb_datas = [btn.callback_data for row in kb.inline_keyboard for btn in row]
            self.assertIn("mario_an_chart", cb_datas)

            st_txt = router.format_status_text()
            self.assertIn("Peak: <code>$1,115.50</code>", st_txt)

            an_txt = router.format_primary_analytics_text()
            self.assertIn("ATH | PeakEq: <code>$1,115.50</code>", an_txt)
            self.assertIn("Пик по закрытым", an_txt)
            self.assertIn("Float:", an_txt)

            wait_msg = SimpleNamespace(delete=AsyncMock())
            msg = SimpleNamespace(
                answer=AsyncMock(return_value=wait_msg),
                answer_photo=AsyncMock(),
            )
            cb = SimpleNamespace(answer=AsyncMock(), message=msg)

            asyncio.run(router.cb_analytics_chart(cb))
            cb.answer.assert_awaited_once()
            wait_msg.delete.assert_awaited_once()
            msg.answer_photo.assert_awaited_once()
            photo_kwargs = msg.answer_photo.call_args.kwargs
            self.assertIn("ATH: <code>$1,115.50</code>", photo_kwargs["caption"])


if __name__ == "__main__":
    unittest.main()
