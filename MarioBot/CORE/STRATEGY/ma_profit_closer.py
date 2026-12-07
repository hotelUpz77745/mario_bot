# Path: MarioBot/CORE/STRATEGY/ma_profit_closer.py
# Role: Пер-позиционный MA-автоклозер профита по образцу HRON_3 (ma_smoothed_drawdown и ma_crossover) с персистентностью

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from MarioBot.CORE.models import OpenPosition


@dataclass(frozen=True, slots=True)
class MaRatchetTierConfig:
    """Ступень сжатия допустимого отката MA для режима ma_smoothed_drawdown (по образцу HRON_3)."""
    name: str
    peak_profit_ratio: float
    max_drawdown_ratio: float
    min_floor_profit_ratio: Optional[float]


class PerCoinMaProfitCloser:
    """
    Пер-позиционный порт автоклозеров HRON_3 на % профита конкретной монеты:
    - 'ma_smoothed_drawdown': сглаженная MA профита + ступенчатый откат от пика + защитный пол;
    - 'ma_crossover': пересечение Fast MA <= Slow MA при незатухающем/не растущем Slow MA.
    История бакетов и пик сохраняются в OpenPosition.trail_state_blob (100% устойчивость к рестарту).
    """

    def __init__(self, mode: str, cfg: Dict[str, Any]):
        self.mode = mode
        self.sample_interval_sec: int = int(cfg["sample_interval_sec"])
        self.min_samples: int = int(cfg["min_samples"])
        self.activation_profit_ratio: float = float(cfg["activation_profit_ratio"])
        self.min_locked_profit_ratio: float = float(cfg["min_locked_profit_ratio"])

        self.ma_window_samples: int = 4
        self.max_drawdown_ratio: float = 0.25
        self.tiers: List[MaRatchetTierConfig] = []

        self.fast_ma_samples: int = 3
        self.slow_ma_samples: int = 12
        self.slow_non_growing_lookback: int = 3
        self.require_slow_ma_non_growing: bool = False

        if mode == "ma_smoothed_drawdown":
            self.ma_window_samples = int(cfg["ma_window_samples"])
            self.max_drawdown_ratio = float(cfg["max_drawdown_ratio"])
            for tr in cfg["ratchet_tiers"]:
                self.tiers.append(
                    MaRatchetTierConfig(
                        name=str(tr["name"]),
                        peak_profit_ratio=float(tr["peak_profit_ratio"]),
                        max_drawdown_ratio=float(tr["max_drawdown_ratio"]),
                        min_floor_profit_ratio=(
                            float(tr["min_floor_profit_ratio"])
                            if tr["min_floor_profit_ratio"] is not None
                            else None
                        ),
                    )
                )
            self.tiers.sort(key=lambda t: t.peak_profit_ratio)
        elif mode == "ma_crossover":
            self.fast_ma_samples = int(cfg["fast_ma_samples"])
            self.slow_ma_samples = int(cfg["slow_ma_samples"])
            self.slow_non_growing_lookback = int(cfg["slow_non_growing_lookback_samples"])
            self.require_slow_ma_non_growing = bool(cfg["require_slow_ma_non_growing"])
        else:
            raise ValueError(f"Unsupported PerCoinMaProfitCloser mode '{mode}'")

    @staticmethod
    def _profit_ratio(side: str, entry: float, price: float) -> float:
        if entry <= 0.0:
            return 0.0
        return ((price - entry) / entry) if side == "LONG" else ((entry - price) / entry)

    def evaluate(
        self,
        pos: OpenPosition,
        price: float,
        ts_ms: int,
        decision_cls: Any,
        event_cls: Any,
    ) -> Any:
        decision = decision_cls()
        blob = pos.trail_state_blob
        cur_bucket = int((ts_ms // 1000) // self.sample_interval_sec)
        last_bucket = blob.get("last_sample_bucket")
        if last_bucket is not None and cur_bucket <= int(last_bucket):
            return decision

        prof_ratio = self._profit_ratio(pos.side, pos.entry_price, price)
        history: List[float] = list(blob.get("profit_history", []))
        history.append(round(prof_ratio, 6))
        max_keep = max(
            self.min_samples,
            self.ma_window_samples,
            self.slow_ma_samples + self.slow_non_growing_lookback,
        ) + 32
        if len(history) > max_keep:
            history = history[-max_keep:]
        peak_prof = max(float(blob.get("peak_profit_ratio", prof_ratio)), prof_ratio)

        blob["last_sample_bucket"] = cur_bucket
        blob["profit_history"] = history
        blob["peak_profit_ratio"] = peak_prof
        decision.state_changed = True

        prev_armed = pos.trail_armed
        if not pos.trail_armed and peak_prof >= self.activation_profit_ratio:
            pos.trail_armed = True
            pos.trail_stage = 1
            pos.trail_stage_name = "MA_ARM"
            pos.ratchet_triggers_count += 1
            decision.events.append(
                event_cls(
                    "ARM", 1, "MA_ARM", None, None, None,
                    self.min_locked_profit_ratio * 100.0, peak_prof * 100.0, pos.ratchet_triggers_count,
                )
            )
        if not pos.trail_armed:
            return decision

        if self.mode == "ma_smoothed_drawdown":
            return self._eval_smoothed_dd(pos, price, prof_ratio, peak_prof, history, prev_armed, decision, event_cls)
        return self._eval_crossover(pos, price, prof_ratio, peak_prof, history, decision)

    def _eval_smoothed_dd(
        self,
        pos: OpenPosition,
        price: float,
        prof_ratio: float,
        peak_prof: float,
        history: List[float],
        prev_armed: bool,
        decision: Any,
        event_cls: Any,
    ) -> Any:
        if len(history) < self.min_samples or len(history) < self.ma_window_samples:
            return decision
        ma_val = sum(history[-self.ma_window_samples :]) / float(self.ma_window_samples)
        eff_dd = self.max_drawdown_ratio
        eff_min_lock = self.min_locked_profit_ratio
        eff_stage_idx = 1
        eff_stage_name = "MA_SD_BASE"
        for idx, tier in enumerate(self.tiers, start=2):
            if peak_prof >= tier.peak_profit_ratio:
                eff_dd = tier.max_drawdown_ratio
                eff_min_lock = max(eff_min_lock, tier.min_floor_profit_ratio or 0.0)
                eff_stage_idx = idx
                eff_stage_name = tier.name
        if eff_stage_idx > pos.trail_stage:
            pos.trail_stage = eff_stage_idx
            pos.trail_stage_name = eff_stage_name
            pos.ratchet_triggers_count += 1
            decision.events.append(
                event_cls(
                    "STAGE_UP", eff_stage_idx, eff_stage_name, None, None, None,
                    eff_min_lock * 100.0, peak_prof * 100.0, pos.ratchet_triggers_count,
                )
            )
        trigger_ratio = max(eff_min_lock, peak_prof * (1.0 - eff_dd))
        pos.trail_stop_price = (
            pos.entry_price * (1.0 + trigger_ratio)
            if pos.side == "LONG"
            else pos.entry_price * (1.0 - trigger_ratio)
        )
        if prof_ratio >= eff_min_lock and ma_val <= trigger_ratio:
            decision.should_exit = True
            decision.exit_reason = "MA_TRAIL_EXIT"
            decision.exit_price_hint = price
            decision.detail = (
                f"{eff_stage_name}: MA({self.ma_window_samples})={ma_val*100:.2f}%<="
                f"trig={trigger_ratio*100:.2f}% (peak={peak_prof*100:.2f}%, dd={eff_dd*100:.0f}%)"
            )
        elif prev_armed and 0.0 < prof_ratio <= eff_min_lock and peak_prof >= self.activation_profit_ratio:
            decision.should_exit = True
            decision.exit_reason = "MA_TRAIL_EXIT"
            decision.exit_price_hint = price
            decision.detail = (
                f"{eff_stage_name}: floor_guard prof={prof_ratio*100:.2f}%<=floor={eff_min_lock*100:.2f}%"
            )
        return decision

    def _eval_crossover(
        self,
        pos: OpenPosition,
        price: float,
        prof_ratio: float,
        peak_prof: float,
        history: List[float],
        decision: Any,
    ) -> Any:
        req_len = max(
            self.min_samples,
            self.slow_ma_samples + (self.slow_non_growing_lookback if self.require_slow_ma_non_growing else 0),
        )
        if len(history) < req_len:
            return decision
        ma_fast = sum(history[-self.fast_ma_samples :]) / float(self.fast_ma_samples)
        ma_slow = sum(history[-self.slow_ma_samples :]) / float(self.slow_ma_samples)
        ma_slow_prev: Optional[float] = None
        if self.require_slow_ma_non_growing:
            lb = self.slow_non_growing_lookback
            ma_slow_prev = sum(history[-(self.slow_ma_samples + lb) : -lb]) / float(self.slow_ma_samples)

        pos.trail_stage_name = f"MA{self.fast_ma_samples}/{self.slow_ma_samples}"
        pos.trail_stop_price = (
            pos.entry_price * (1.0 + max(self.min_locked_profit_ratio, ma_slow))
            if pos.side == "LONG"
            else pos.entry_price * (1.0 - max(self.min_locked_profit_ratio, ma_slow))
        )
        if prof_ratio < self.min_locked_profit_ratio or ma_fast < self.min_locked_profit_ratio:
            return decision
        if ma_fast > ma_slow:
            return decision
        if self.require_slow_ma_non_growing and ma_slow_prev is not None and ma_slow > ma_slow_prev:
            return decision
        decision.should_exit = True
        decision.exit_reason = "MA_TRAIL_EXIT"
        decision.exit_price_hint = price
        decision.detail = (
            f"MA_CROSS: fast({self.fast_ma_samples})={ma_fast*100:.2f}%<=slow({self.slow_ma_samples})={ma_slow*100:.2f}% "
            f"(cur={prof_ratio*100:.2f}%, peak={peak_prof*100:.2f}%)"
        )
        return decision
