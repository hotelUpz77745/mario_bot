# Path: MarioBot/tests/test_adverse_sl_time_map.py
# Role: Юнит-тесты карты ступенчатых тайм-стопов в просадке (AdverseSlTimeMapGuard: hold_age и underwater_dwell)

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from MarioBot.CORE.models import Candle, OpenPosition
from MarioBot.CORE.STRATEGY.adverse_sl_time_map import AdverseSlTimeMapGuard, parse_sl_time_map


def _bar(sym: str, ts_ms: int, close: float) -> Candle:
    return Candle(sym, ts_ms - 14_400_000, ts_ms, close, close, close, close, 100.0)


class TestAdverseSlTimeMap(unittest.TestCase):
    def test_parse_map_supports_nested_sl_dict_and_inf_and_rejects_bad_keys(self) -> None:
        steps = parse_sl_time_map({"sl": {"1atr": 345600, "2.5atr": 172800, "5atr": "inf"}})
        self.assertEqual(len(steps), 2)
        self.assertAlmostEqual(steps[0].atr_mult, 2.5)
        self.assertEqual(steps[0].wait_sec, 172800.0)
        self.assertAlmostEqual(steps[1].atr_mult, 1.0)
        self.assertEqual(steps[1].wait_sec, 345600.0)

        with self.assertRaises(ValueError):
            parse_sl_time_map({"bad_key": 100})

    def test_hold_age_mode_triggers_after_wait_sec_when_loss_exceeds_atr(self) -> None:
        guard = AdverseSlTimeMapGuard({"sl": {"1atr": 172800, "5atr": "inf"}}, mode="hold_age")
        t0 = 1_700_000_000_000
        pos = OpenPosition("SOLUSDT", "LONG", 1.0, 100.0, t0, 75.0, None, 0.0, 0.0)
        atr = 5.0  # 1 ATR = $5 -> убыток >= 1 ATR при цене <= $95

        # Через 1 день в убытке -1.2 ATR -> ещё рано (< 2d)
        self.assertFalse(guard.check_exit("SOLUSDT", _bar("SOLUSDT", t0 + 86_400_000, 94.0), pos, atr))
        # Через 2 дня в убытке -0.6 ATR -> просадка меньше 1 ATR -> не закрываем
        self.assertFalse(guard.check_exit("SOLUSDT", _bar("SOLUSDT", t0 + 172_800_000, 97.0), pos, atr))
        # Через 2 дня в убытке -1.1 ATR -> ПРИНУДИТЕЛЬНОЕ ЗАКРЫТИЕ!
        self.assertTrue(guard.check_exit("SOLUSDT", _bar("SOLUSDT", t0 + 172_800_000, 94.5), pos, atr))

    def test_underwater_dwell_mode_counts_from_breach_and_resets_on_recovery(self) -> None:
        guard = AdverseSlTimeMapGuard({"sl": {"1atr": 172800, "5atr": "inf"}}, mode="underwater_dwell")
        t0 = 1_700_000_000_000
        pos = OpenPosition("ETHUSDT", "SHORT", 1.0, 100.0, t0, 125.0, None, 0.0, 0.0)
        atr = 5.0  # для SHORT убыток >= 1 ATR при цене >= $105

        # День 1..3: в профите ($96) -> таймер не запущен
        self.assertFalse(guard.check_exit("ETHUSDT", _bar("ETHUSDT", t0 + 3 * 86_400_000, 96.0), pos, atr))
        # День 4: впервые ушли в -1.2 ATR ($106) -> старт таймера просадки (0д в просадке)
        self.assertFalse(guard.check_exit("ETHUSDT", _bar("ETHUSDT", t0 + 4 * 86_400_000, 106.0), pos, atr))
        # День 5: вернулись в профит ($99) -> таймер сбросился!
        self.assertFalse(guard.check_exit("ETHUSDT", _bar("ETHUSDT", t0 + 5 * 86_400_000, 99.0), pos, atr))
        # День 6: снова -1.2 ATR ($106) -> новый старт таймера
        self.assertFalse(guard.check_exit("ETHUSDT", _bar("ETHUSDT", t0 + 6 * 86_400_000, 106.0), pos, atr))
        # День 7: 1 день в просадке (< 2д) -> держим
        self.assertFalse(guard.check_exit("ETHUSDT", _bar("ETHUSDT", t0 + 7 * 86_400_000, 107.0), pos, atr))
        # День 8: ровно 2 дня в просадке >= 1 ATR -> ПРИНУДИТЕЛЬНОЕ ЗАКРЫТИЕ!
        self.assertTrue(guard.check_exit("ETHUSDT", _bar("ETHUSDT", t0 + 8 * 86_400_000, 105.5), pos, atr))


if __name__ == "__main__":
    unittest.main()
