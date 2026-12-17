# Path: MarioBot/tests/test_clean_cache.py
# Role: Юнит-тесты сервиса очистки кэша классического Mario (clean_cache.py: paper/prod/all + защита specs и данных)

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from clean_cache import MarioCacheCleaner, format_bytes


class TestMarioCacheCleaner(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="test_mario_clean_"))
        for rel in (
            "MarioPaper/CFG/runtime/markov_alpha_top14_paper/adausdt.json",
            "MarioPaper/CFG/sizing/template.json",
            "MarioPaper/CFG/sizing/symbols/ETHUSDT.json",
            "MarioPaper/ANALYTICS/LEDGERS/trades_ledger_markov_alpha_top14_paper.csv",
            "MarioPaper/ANALYTICS/STATS/analytics_markov_alpha_top14_paper.json",
            "MarioPaper/ANALYTICS/STATS/summary_markov_alpha_top14_paper.txt",
            "MarioPaper/ANALYTICS/images/equity.png",
            "MarioPaper/logs/all.log",
            "MarioBot/CFG/runtime/markov_alpha_top14_main/solusdt.json",
            "MarioBot/CFG/sizing/template.json",
            "MarioBot/CFG/sizing/symbols/ETHUSDT.json",
            "MarioBot/CACHE/specifications.json",
            "MarioBot/CACHE/ipc/streamer.lock",
            "MarioBot/ANALYTICS/LEDGERS/trades_ledger_markov_alpha_top14_main.csv",
            "MarioBot/ANALYTICS/STATS/analytics_markov_alpha_top14_main.json",
            "MarioBot/ANALYTICS/images/equity.png",
            "MarioBot/logs/all.log",
            "MarioBacktest/CACHE/funding/ADAUSDT_funding.npz",
            "MarioBacktest/CACHE/tmp_precomp.npz",
            "MarioBacktest/DATA/cache_1m/ADAUSDT_1m_M_2026-11.npz",
            "MarioBacktest/REPORTS/report.md",
        ):
            p = self.tmp / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("data", encoding="utf-8")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_dry_run_deletes_nothing(self) -> None:
        cleaner = MarioCacheCleaner(project_root=self.tmp, target="all", dry_run=True)
        stats = cleaner.clean_all()
        self.assertGreater(stats["files_removed"], 0)
        self.assertTrue((self.tmp / "MarioPaper/logs/all.log").exists())
        self.assertTrue((self.tmp / "MarioBot/logs/all.log").exists())
        self.assertTrue((self.tmp / "MarioBot/CACHE/ipc/streamer.lock").exists())

    def test_target_paper_isolates_prod_and_specs(self) -> None:
        cleaner = MarioCacheCleaner(project_root=self.tmp, target="paper", dry_run=False)
        stats = cleaner.clean_all()
        self.assertEqual(stats["errors"], [])

        self.assertFalse((self.tmp / "MarioPaper/logs/all.log").exists())
        self.assertFalse((self.tmp / "MarioPaper/CFG/runtime/markov_alpha_top14_paper/adausdt.json").exists())
        self.assertFalse((self.tmp / "MarioPaper/ANALYTICS/LEDGERS/trades_ledger_markov_alpha_top14_paper.csv").exists())
        self.assertFalse((self.tmp / "MarioPaper/ANALYTICS/STATS/summary_markov_alpha_top14_paper.txt").exists())
        self.assertTrue((self.tmp / "MarioBot/logs/all.log").exists())
        self.assertTrue((self.tmp / "MarioBot/CACHE/ipc/streamer.lock").exists())
        self.assertTrue((self.tmp / "MarioBot/CACHE/specifications.json").exists())
        self.assertTrue((self.tmp / "MarioBot/CFG/sizing/template.json").exists())
        self.assertTrue((self.tmp / "MarioBot/CFG/sizing/symbols/ETHUSDT.json").exists())
        self.assertTrue((self.tmp / "MarioPaper/CFG/sizing/template.json").exists())
        self.assertTrue((self.tmp / "MarioPaper/CFG/sizing/symbols/ETHUSDT.json").exists())

    def test_target_all_cleans_ipc_but_protects_specs_and_backtest_data(self) -> None:
        cleaner = MarioCacheCleaner(project_root=self.tmp, target="all", dry_run=False)
        stats = cleaner.clean_all()
        self.assertEqual(stats["errors"], [])

        self.assertFalse((self.tmp / "MarioBot/logs/all.log").exists())
        self.assertFalse((self.tmp / "MarioBot/CACHE/ipc/streamer.lock").exists())
        self.assertTrue((self.tmp / "MarioBot/CACHE/specifications.json").exists())
        self.assertTrue((self.tmp / "MarioBot/CFG/sizing/template.json").exists())
        self.assertTrue((self.tmp / "MarioBot/CFG/sizing/symbols/ETHUSDT.json").exists())
        self.assertTrue((self.tmp / "MarioPaper/CFG/sizing/template.json").exists())
        self.assertTrue((self.tmp / "MarioPaper/CFG/sizing/symbols/ETHUSDT.json").exists())
        self.assertTrue((self.tmp / "MarioBacktest/CACHE/funding/ADAUSDT_funding.npz").exists())
        self.assertTrue((self.tmp / "MarioBacktest/DATA/cache_1m/ADAUSDT_1m_M_2026-11.npz").exists())
        self.assertTrue((self.tmp / "MarioBacktest/REPORTS/report.md").exists())
        self.assertEqual(stats["skipped"], 1)

    def test_explicit_flags_remove_temp_caches_while_keeping_data(self) -> None:
        cleaner = MarioCacheCleaner(
            project_root=self.tmp,
            target="all",
            keep_specs=False,
            include_backtest_cache=True,
            include_reports=True,
            dry_run=False,
        )
        stats = cleaner.clean_all()
        self.assertEqual(stats["errors"], [])
        self.assertFalse((self.tmp / "MarioBot/CACHE/specifications.json").exists())
        self.assertFalse((self.tmp / "MarioBacktest/CACHE/tmp_precomp.npz").exists())
        self.assertFalse((self.tmp / "MarioBacktest/REPORTS/report.md").exists())
        self.assertTrue((self.tmp / "MarioBacktest/CACHE/funding/ADAUSDT_funding.npz").exists())
        self.assertTrue((self.tmp / "MarioBacktest/DATA/cache_1m/ADAUSDT_1m_M_2026-11.npz").exists())

    def test_format_bytes(self) -> None:
        self.assertEqual(format_bytes(512), "512.0 B")
        self.assertIn("KB", format_bytes(2048))


if __name__ == "__main__":
    unittest.main()
