# Path: MarioBot/CORE/STRATEGY/adverse_sl_time_map.py
# Role: Карта ступенчатых тайм-стопов в просадке (sl_time_map: {'1atr': 172800, '2atr': 86400, '5atr': 'inf'})

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from MarioBot.CORE.models import Candle, OpenPosition


_ATR_KEY_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*atr\s*$", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class AdverseSlStep:
    """Одна ступень карты тайм-стопа: если просадка >= atr_mult * ATR и прошло >= wait_sec -> закрытие."""
    atr_mult: float
    wait_sec: float


def parse_sl_time_map(raw_map: Optional[Dict[str, Any]]) -> List[AdverseSlStep]:
    """
    Парсит карту стоп-лоссов вида {"1atr": 172800, "2atr": 86400, "5atr": "inf"}.
    - Ключи вида "<num>atr" (например "1atr", "1.5atr", "2atr");
    - Значения в секундах (int/float >= 0). Значения None / "inf" / float('inf') пропускаются
      как внешний жёсткий стоп (контролируется основным виртуальным atr_sl_mult в игровой лупе).
    Возвращает ступени, отсортированные от большего убытка к меньшему.
    """
    if not raw_map or not isinstance(raw_map, dict):
        return []
    src = raw_map.get("sl") if ("sl" in raw_map and isinstance(raw_map["sl"], dict)) else raw_map
    steps: List[AdverseSlStep] = []
    for raw_k, raw_v in src.items():
        m = _ATR_KEY_RE.match(str(raw_k))
        if not m:
            raise ValueError(f"Invalid sl_time_map key '{raw_k}': expected '<number>atr', e.g. '1atr' or '2.5atr'")
        atr_mult = float(m.group(1))
        if atr_mult <= 0.0:
            raise ValueError(f"sl_time_map ATR multiplier must be > 0, got '{raw_k}'")
        if raw_v is None:
            continue
        if isinstance(raw_v, str) and raw_v.strip().lower() in ("inf", "+inf", "infinity", "none", "null"):
            continue
        wait_sec = float(raw_v)
        if math.isinf(wait_sec):
            continue
        if wait_sec < 0.0:
            raise ValueError(f"sl_time_map wait_sec must be >= 0, got {raw_v} for '{raw_k}'")
        steps.append(AdverseSlStep(atr_mult=atr_mult, wait_sec=wait_sec))
    steps.sort(key=lambda s: s.atr_mult, reverse=True)
    return steps


class AdverseSlTimeMapGuard:
    """
    Механика раннего признания ошибки по карте тайм-стопов в ATR (время в секундах):
    - Режим 'hold_age': если возраст позиции (now - entry_ts) >= wait_sec И текущая просадка >= atr_mult * ATR -> BAILOUT_EXIT.
    - Режим 'underwater_dwell': засекает момент первого захода в просадку >= atr_mult * ATR для каждой ступени;
      если позиция остаётся в просадке >= atr_mult * ATR дольше wait_sec -> BAILOUT_EXIT
      (при возврате цены в профит выше entry таймеры сбрасываются).
    """

    def __init__(self, raw_map: Optional[Dict[str, Any]], mode: str = "hold_age"):
        self.steps: List[AdverseSlStep] = parse_sl_time_map(raw_map)
        self.mode: str = str(mode or "hold_age").strip().lower()
        if self.mode not in ("hold_age", "underwater_dwell"):
            raise ValueError(f"Unsupported sl_time_map_mode '{self.mode}'. Expected 'hold_age' or 'underwater_dwell'.")
        # symbol -> (entry_ts_ms, {step_idx: first_breach_ts_ms})
        self._dwell_state: Dict[str, Tuple[int, Dict[int, int]]] = {}

    @property
    def enabled(self) -> bool:
        return bool(self.steps)

    def check_exit(self, symbol: str, candle: Candle, open_pos: OpenPosition, atr: Optional[float]) -> bool:
        if not self.steps or atr is None or atr <= 0.0:
            return False

        adverse_move = (
            (open_pos.entry_price - candle.close)
            if open_pos.side == "LONG"
            else (candle.close - open_pos.entry_price)
        )
        adverse_atr = adverse_move / atr

        if self.mode == "hold_age":
            if adverse_atr <= 0.0:
                return False
            hold_sec = (candle.close_ts_ms - open_pos.entry_ts_ms) / 1000.0
            for step in self.steps:
                if adverse_atr >= step.atr_mult and hold_sec >= step.wait_sec:
                    return True
            return False

        # Режим 'underwater_dwell': таймер считается с момента захода за порог -X*ATR
        prev_entry_ts, breach_map = self._dwell_state.get(symbol, (-1, {}))
        if prev_entry_ts != open_pos.entry_ts_ms:
            breach_map = {}

        # Возврат в безубыток/профит полностью сбрасывает таймеры просадки
        if adverse_atr <= 0.0:
            self._dwell_state[symbol] = (open_pos.entry_ts_ms, {})
            return False

        for idx, step in enumerate(self.steps):
            if adverse_atr >= step.atr_mult:
                first_ts = breach_map.get(idx)
                if first_ts is None:
                    breach_map[idx] = candle.close_ts_ms
                    first_ts = candle.close_ts_ms
                dwell_sec = (candle.close_ts_ms - first_ts) / 1000.0
                if dwell_sec >= step.wait_sec:
                    self._dwell_state[symbol] = (open_pos.entry_ts_ms, breach_map)
                    return True
            else:
                breach_map.pop(idx, None)

        self._dwell_state[symbol] = (open_pos.entry_ts_ms, breach_map)
        return False
