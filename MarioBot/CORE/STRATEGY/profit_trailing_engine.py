# Path: MarioBot/CORE/STRATEGY/profit_trailing_engine.py
# Role: Полиморфный движок адаптивного профит-трейлинга (Step-Down ATR Ratchet, HRON_3 MA Closer, Legacy ATR) с персистентностью

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from MarioBot.CORE.models import ExitReasonType, OpenPosition
from MarioBot.CORE.STRATEGY.ma_profit_closer import MaRatchetTierConfig, PerCoinMaProfitCloser


@dataclass(frozen=True, slots=True)
class RatchetStageConfig:
    """Одна ступень сжимающегося ATR-храповика (строго без магических дефолтов)."""
    name: str
    activation_atr_mult: Optional[float]
    min_activation_profit_ratio: Optional[float]
    trail_distance_atr_mult: float
    min_floor_profit_ratio: Optional[float]


@dataclass(frozen=True, slots=True)
class TrailEventInfo:
    """Событие изменения состояния храповика (для подробного аудит-логирования)."""
    kind: str  # "ARM" | "STAGE_UP" | "RATCHET_BUMP"
    stage_idx: int
    stage_name: str
    old_stop: Optional[float]
    new_stop: Optional[float]
    step_atr: Optional[float]
    locked_profit_pct: float
    peak_profit_pct: float
    ratchet_count: int


@dataclass(slots=True)
class TrailDecision:
    """Результат проверки трейлинга на свече или тике."""
    should_exit: bool = False
    exit_reason: Optional[ExitReasonType] = None
    exit_price_hint: Optional[float] = None
    detail: str = ""
    events: List[TrailEventInfo] = field(default_factory=list)
    state_changed: bool = False


class ProfitTrailingEngine:
    """
    Универсальный пер-позиционный движок профит-трейлинга (единый для PROD, PAPER и Backtest):
    - 'off': отключён;
    - 'legacy_atr_trail': классический 1-ступенчатый profit_trail (совместимость с V2_PROFIT_TRAIL10);
    - 'step_atr_ratchet': ступенчатый сжимающийся ATR-храповик с якорем на entry_ATR (или min) и мин. % полом;
    - 'ma_smoothed_drawdown': пер-позиционный порт HRON_3 SmoothedProfitDrawdownCloser по % профита;
    - 'ma_crossover': пер-позиционный порт HRON_3 MaCrossoverCloser (Fast/Slow MA на % профита).

    Всё состояние хранится прямо в полях OpenPosition (и в pos.trail_state_blob),
    что гарантирует 100% восстановление после рестарта через MarioRuntimeStateStore.
    """

    SUPPORTED_MODES = (
        "off",
        "legacy_atr_trail",
        "step_atr_ratchet",
        "ma_smoothed_drawdown",
        "ma_crossover",
    )

    def __init__(self, cfg: Dict[str, Any]):
        self.mode: str = str(cfg["mode"]).strip().lower()
        if self.mode not in self.SUPPORTED_MODES:
            raise ValueError(f"Unsupported profit_trailing.mode '{self.mode}'")
        self.eval_cadence: str = str(cfg["eval_cadence"]).strip().lower()
        if self.eval_cadence not in ("4h_close", "1h_close", "intrabar_tick", "bucket"):
            raise ValueError(f"Unsupported profit_trailing.eval_cadence '{self.eval_cadence}'")

        self.atr_anchor_mode: str = "entry_atr"
        self.stage_activation_logic: str = "and"
        self.min_locked_profit_ratio: float = 0.0
        self.ratchet_bump_min_step_ratio: float = 0.005
        self.stages: List[RatchetStageConfig] = []

        self.legacy_act_mult: Optional[float] = None
        self.legacy_dist_mult: Optional[float] = None
        self.sample_interval_sec: int = 3600
        self._ma_closer: Optional[PerCoinMaProfitCloser] = None

        if self.mode == "legacy_atr_trail":
            self.legacy_act_mult = float(cfg["activation_atr_mult"])
            self.legacy_dist_mult = float(cfg["distance_atr_mult"])
            self.atr_anchor_mode = str(cfg["atr_anchor_mode"]).strip().lower()
        elif self.mode == "step_atr_ratchet":
            self.atr_anchor_mode = str(cfg["atr_anchor_mode"]).strip().lower()
            if self.atr_anchor_mode not in ("entry_atr", "min_entry_or_current", "current_atr"):
                raise ValueError(f"Unsupported atr_anchor_mode '{self.atr_anchor_mode}'")
            self.stage_activation_logic = str(cfg["stage_activation_logic"]).strip().lower()
            if self.stage_activation_logic not in ("and", "or"):
                raise ValueError(f"Unsupported stage_activation_logic '{self.stage_activation_logic}'")
            self.min_locked_profit_ratio = float(cfg["min_locked_profit_ratio"])
            self.ratchet_bump_min_step_ratio = float(cfg["ratchet_bump_min_step_ratio"])
            raw_stages = cfg["stages"]
            if not isinstance(raw_stages, list) or not raw_stages:
                raise ValueError("step_atr_ratchet requires non-empty 'stages' list")
            for st in raw_stages:
                self.stages.append(
                    RatchetStageConfig(
                        name=str(st["name"]),
                        activation_atr_mult=(
                            float(st["activation_atr_mult"]) if st["activation_atr_mult"] is not None else None
                        ),
                        min_activation_profit_ratio=(
                            float(st["min_activation_profit_ratio"])
                            if st["min_activation_profit_ratio"] is not None
                            else None
                        ),
                        trail_distance_atr_mult=float(st["trail_distance_atr_mult"]),
                        min_floor_profit_ratio=(
                            float(st["min_floor_profit_ratio"])
                            if st["min_floor_profit_ratio"] is not None
                            else None
                        ),
                    )
                )
        elif self.mode in ("ma_smoothed_drawdown", "ma_crossover"):
            self._ma_closer = PerCoinMaProfitCloser(self.mode, cfg)
            self.sample_interval_sec = self._ma_closer.sample_interval_sec
            self.min_locked_profit_ratio = self._ma_closer.min_locked_profit_ratio

    @classmethod
    def from_signal_params(cls, params: Dict[str, Any]) -> "ProfitTrailingEngine":
        """Строит движок из signal.params (поддерживает новый блок 'profit_trailing' и легаси-поля V2)."""
        if "profit_trailing" in params and params["profit_trailing"] is not None:
            return cls(params["profit_trailing"])
        act = params.get("profit_trail_activation_atr_mult")
        dist = params.get("profit_trail_distance_atr_mult")
        if act is not None and dist is not None:
            cadence = str(params.get("profit_trail_mode", "4h_close")).strip().lower()
            return cls(
                {
                    "mode": "legacy_atr_trail",
                    "eval_cadence": cadence,
                    "atr_anchor_mode": "current_atr",
                    "activation_atr_mult": float(act),
                    "distance_atr_mult": float(dist),
                }
            )
        return cls({"mode": "off", "eval_cadence": "4h_close"})

    @property
    def enabled(self) -> bool:
        return self.mode != "off"

    @property
    def is_ma_mode(self) -> bool:
        return self.mode in ("ma_smoothed_drawdown", "ma_crossover")

    def _resolve_ref_atr(self, pos: OpenPosition, current_atr: Optional[float]) -> Optional[float]:
        e_atr = pos.entry_atr if (pos.entry_atr is not None and pos.entry_atr > 0.0) else None
        c_atr = current_atr if (current_atr is not None and current_atr > 0.0) else None
        if self.atr_anchor_mode == "entry_atr":
            return e_atr if e_atr is not None else c_atr
        if self.atr_anchor_mode == "min_entry_or_current":
            if e_atr is not None and c_atr is not None:
                return min(e_atr, c_atr)
            return e_atr if e_atr is not None else c_atr
        return c_atr if c_atr is not None else e_atr

    @staticmethod
    def _profit_ratio(side: str, entry: float, price: float) -> float:
        if entry <= 0.0:
            return 0.0
        return ((price - entry) / entry) if side == "LONG" else ((entry - price) / entry)

    def _stage_reached(self, stage: RatchetStageConfig, peak_move_atr: float, peak_move_ratio: float) -> bool:
        atr_ok = (
            peak_move_atr >= stage.activation_atr_mult
            if stage.activation_atr_mult is not None
            else None
        )
        pct_ok = (
            peak_move_ratio >= stage.min_activation_profit_ratio
            if stage.min_activation_profit_ratio is not None
            else None
        )
        if atr_ok is not None and pct_ok is not None:
            return (atr_ok and pct_ok) if self.stage_activation_logic == "and" else (atr_ok or pct_ok)
        if atr_ok is not None:
            return atr_ok
        if pct_ok is not None:
            return pct_ok
        return False

    def evaluate_bar(
        self,
        pos: OpenPosition,
        bar_open: float,
        bar_high: float,
        bar_low: float,
        bar_close: float,
        bar_close_ts_ms: int,
        current_atr: Optional[float],
        is_intrabar_1m: bool = False,
    ) -> TrailDecision:
        """
        Оценивает позицию на закрытой свече (4H / 1H / 1m):
        - Для 1m intrabar выполняется пессимистическая проверка отката по предыдущему trail_stop ДО обновления пика.
        - Для MA-режимов сэмплирует бакет по sample_interval_sec (единый формат с HRON_3).
        """
        if not self.enabled or pos.entry_price <= 0.0:
            return TrailDecision()
        if self.is_ma_mode:
            return self._evaluate_ma(pos, bar_close, bar_close_ts_ms)

        ref_atr = self._resolve_ref_atr(pos, current_atr)
        if ref_atr is None or ref_atr <= 0.0:
            return TrailDecision()

        if self.mode == "legacy_atr_trail":
            return self._evaluate_legacy_atr(
                pos, bar_open, bar_high, bar_low, bar_close, ref_atr, is_intrabar_1m=is_intrabar_1m
            )
        return self._evaluate_step_atr(
            pos, bar_open, bar_high, bar_low, bar_close, ref_atr, is_intrabar_1m=is_intrabar_1m
        )

    def evaluate_live_tick(
        self,
        pos: OpenPosition,
        price: float,
        now_ms: int,
        current_atr: Optional[float],
    ) -> TrailDecision:
        """Живая оценка в 0.1s лупе (для eval_cadence='intrabar_tick' или бакетных MA-режимов)."""
        if not self.enabled or price <= 0.0 or pos.entry_price <= 0.0:
            return TrailDecision()
        if self.is_ma_mode:
            return self._evaluate_ma(pos, price, now_ms)
        if self.eval_cadence != "intrabar_tick":
            return TrailDecision()
        ref_atr = self._resolve_ref_atr(pos, current_atr)
        if ref_atr is None or ref_atr <= 0.0:
            return TrailDecision()
        if self.mode == "legacy_atr_trail":
            return self._evaluate_legacy_atr(pos, price, price, price, price, ref_atr, is_intrabar_1m=True)
        return self._evaluate_step_atr(pos, price, price, price, price, ref_atr, is_intrabar_1m=True)

    def _evaluate_legacy_atr(
        self,
        pos: OpenPosition,
        bar_open: float,
        bar_high: float,
        bar_low: float,
        bar_close: float,
        ref_atr: float,
        is_intrabar_1m: bool,
    ) -> TrailDecision:
        assert self.legacy_act_mult is not None and self.legacy_dist_mult is not None
        decision = TrailDecision()
        act_dist = self.legacy_act_mult * ref_atr
        trail_dist = self.legacy_dist_mult * ref_atr

        best = pos.mfe_price if pos.mfe_price is not None else pos.entry_price
        if is_intrabar_1m and pos.trail_armed and pos.trail_stop_price is not None:
            if pos.side == "LONG" and bar_low <= pos.trail_stop_price:
                decision.should_exit = True
                decision.exit_reason = "PROFIT_TRAIL"
                decision.exit_price_hint = min(bar_open, pos.trail_stop_price)
                decision.detail = f"legacy_intrabar low={bar_low:.6g}<=stop={pos.trail_stop_price:.6g}"
                return decision
            if pos.side == "SHORT" and bar_high >= pos.trail_stop_price:
                decision.should_exit = True
                decision.exit_reason = "PROFIT_TRAIL"
                decision.exit_price_hint = max(bar_open, pos.trail_stop_price)
                decision.detail = f"legacy_intrabar high={bar_high:.6g}>=stop={pos.trail_stop_price:.6g}"
                return decision

        prev_armed = pos.trail_armed
        prev_stop = pos.trail_stop_price
        if pos.side == "LONG":
            best = max(best, bar_high)
            pos.update_price_extremes(bar_high)
            pos.update_price_extremes(bar_low)
            if not pos.trail_armed and best >= (pos.entry_price + act_dist):
                pos.trail_armed = True
                pos.trail_stage = 1
                pos.trail_stage_name = "LEGACY_TRAIL"
                pos.ratchet_triggers_count += 1
                decision.state_changed = True
            if pos.trail_armed:
                cand = best - trail_dist
                pos.trail_stop_price = cand
                pos.trail_step_atr = self.legacy_dist_mult
                if not prev_armed:
                    decision.events.append(
                        TrailEventInfo(
                            "ARM", 1, "LEGACY_TRAIL", prev_stop, cand, self.legacy_dist_mult,
                            self._profit_ratio("LONG", pos.entry_price, cand) * 100.0,
                            self._profit_ratio("LONG", pos.entry_price, best) * 100.0,
                            pos.ratchet_triggers_count,
                        )
                    )
                if bar_close <= cand:
                    decision.should_exit = True
                    decision.exit_reason = "PROFIT_TRAIL"
                    decision.exit_price_hint = bar_close
                    decision.detail = f"legacy close={bar_close:.6g}<=stop={cand:.6g} (peak={best:.6g})"
        else:
            best = min(best, bar_low)
            pos.update_price_extremes(bar_low)
            pos.update_price_extremes(bar_high)
            if not pos.trail_armed and best <= (pos.entry_price - act_dist):
                pos.trail_armed = True
                pos.trail_stage = 1
                pos.trail_stage_name = "LEGACY_TRAIL"
                pos.ratchet_triggers_count += 1
                decision.state_changed = True
            if pos.trail_armed:
                cand = best + trail_dist
                pos.trail_stop_price = cand
                pos.trail_step_atr = self.legacy_dist_mult
                if not prev_armed:
                    decision.events.append(
                        TrailEventInfo(
                            "ARM", 1, "LEGACY_TRAIL", prev_stop, cand, self.legacy_dist_mult,
                            self._profit_ratio("SHORT", pos.entry_price, cand) * 100.0,
                            self._profit_ratio("SHORT", pos.entry_price, best) * 100.0,
                            pos.ratchet_triggers_count,
                        )
                    )
                if bar_close >= cand:
                    decision.should_exit = True
                    decision.exit_reason = "PROFIT_TRAIL"
                    decision.exit_price_hint = bar_close
                    decision.detail = f"legacy close={bar_close:.6g}>=stop={cand:.6g} (peak={best:.6g})"
        return decision

    def _evaluate_step_atr(
        self,
        pos: OpenPosition,
        bar_open: float,
        bar_high: float,
        bar_low: float,
        bar_close: float,
        ref_atr: float,
        is_intrabar_1m: bool,
    ) -> TrailDecision:
        decision = TrailDecision()

        # 1. Пессимистическая внутрисвечная проверка (до обновления пика текущей свечи)
        if is_intrabar_1m and pos.trail_armed and pos.trail_stop_price is not None:
            if pos.side == "LONG" and bar_low <= pos.trail_stop_price:
                decision.should_exit = True
                decision.exit_reason = "PROFIT_TRAIL"
                decision.exit_price_hint = min(bar_open, pos.trail_stop_price)
                decision.detail = (
                    f"{pos.trail_stage_name}: low={bar_low:.6g}<=stop={pos.trail_stop_price:.6g} "
                    f"(ratchets={pos.ratchet_triggers_count})"
                )
                return decision
            if pos.side == "SHORT" and bar_high >= pos.trail_stop_price:
                decision.should_exit = True
                decision.exit_reason = "PROFIT_TRAIL"
                decision.exit_price_hint = max(bar_open, pos.trail_stop_price)
                decision.detail = (
                    f"{pos.trail_stage_name}: high={bar_high:.6g}>=stop={pos.trail_stop_price:.6g} "
                    f"(ratchets={pos.ratchet_triggers_count})"
                )
                return decision

        # 2. Обновление пика и расчёт достигнутой ступени храповика
        best = pos.mfe_price if pos.mfe_price is not None else pos.entry_price
        if pos.side == "LONG":
            best = max(best, bar_high)
            pos.update_price_extremes(bar_high)
            pos.update_price_extremes(bar_low)
            peak_move_abs = max(0.0, best - pos.entry_price)
        else:
            best = min(best, bar_low)
            pos.update_price_extremes(bar_low)
            pos.update_price_extremes(bar_high)
            peak_move_abs = max(0.0, pos.entry_price - best)

        peak_move_ratio = peak_move_abs / pos.entry_price
        peak_move_atr = peak_move_abs / ref_atr

        reached_idx = 0
        for idx, st in enumerate(self.stages, start=1):
            if self._stage_reached(st, peak_move_atr, peak_move_ratio):
                reached_idx = idx
        # Ступень храповика монотонна (не деградирует при сужении/изменении ATR)
        eff_stage_idx = max(pos.trail_stage, reached_idx)
        if eff_stage_idx <= 0:
            return decision

        stage = self.stages[eff_stage_idx - 1]
        prev_armed = pos.trail_armed
        prev_stage = pos.trail_stage
        prev_stop = pos.trail_stop_price
        trail_dist = stage.trail_distance_atr_mult * ref_atr
        eff_floor_ratio = max(self.min_locked_profit_ratio, stage.min_floor_profit_ratio or 0.0)

        if pos.side == "LONG":
            atr_stop = best - trail_dist
            floor_stop = pos.entry_price * (1.0 + eff_floor_ratio)
            cand_stop = max(atr_stop, floor_stop)
            new_stop = max(prev_stop, cand_stop) if prev_stop is not None else cand_stop
        else:
            atr_stop = best + trail_dist
            floor_stop = pos.entry_price * (1.0 - eff_floor_ratio)
            cand_stop = min(atr_stop, floor_stop)
            new_stop = min(prev_stop, cand_stop) if prev_stop is not None else cand_stop

        pos.trail_armed = True
        pos.trail_stage = eff_stage_idx
        pos.trail_stage_name = stage.name
        pos.trail_stop_price = new_stop
        pos.trail_step_atr = stage.trail_distance_atr_mult

        locked_pct = self._profit_ratio(pos.side, pos.entry_price, new_stop) * 100.0
        peak_pct = peak_move_ratio * 100.0
        last_counted = pos.trail_state_blob.get("last_counted_stop")

        if not prev_armed:
            pos.ratchet_triggers_count += 1
            pos.trail_state_blob["last_counted_stop"] = new_stop
            decision.state_changed = True
            decision.events.append(
                TrailEventInfo(
                    "ARM", eff_stage_idx, stage.name, prev_stop, new_stop,
                    stage.trail_distance_atr_mult, locked_pct, peak_pct, pos.ratchet_triggers_count,
                )
            )
        elif eff_stage_idx > prev_stage:
            pos.ratchet_triggers_count += 1
            pos.trail_state_blob["last_counted_stop"] = new_stop
            decision.state_changed = True
            decision.events.append(
                TrailEventInfo(
                    "STAGE_UP", eff_stage_idx, stage.name, prev_stop, new_stop,
                    stage.trail_distance_atr_mult, locked_pct, peak_pct, pos.ratchet_triggers_count,
                )
            )
        elif last_counted is not None:
            shift_ratio = abs(new_stop - float(last_counted)) / pos.entry_price
            if shift_ratio >= self.ratchet_bump_min_step_ratio:
                pos.ratchet_triggers_count += 1
                pos.trail_state_blob["last_counted_stop"] = new_stop
                decision.state_changed = True
                decision.events.append(
                    TrailEventInfo(
                        "RATCHET_BUMP", eff_stage_idx, stage.name, float(last_counted), new_stop,
                        stage.trail_distance_atr_mult, locked_pct, peak_pct, pos.ratchet_triggers_count,
                    )
                )

        if prev_stop is None or abs(new_stop - prev_stop) > 1e-12:
            decision.state_changed = True

        # 3. Проверка пробоя на закрытии свечи (или тика)
        triggered = (bar_close <= new_stop) if pos.side == "LONG" else (bar_close >= new_stop)
        if triggered:
            decision.should_exit = True
            decision.exit_reason = "PROFIT_TRAIL"
            decision.exit_price_hint = bar_close
            cmp_op = "<=" if pos.side == "LONG" else ">="
            decision.detail = (
                f"{stage.name}: close={bar_close:.6g}{cmp_op}stop={new_stop:.6g} "
                f"(step={stage.trail_distance_atr_mult:.2f}*ATR, lock={locked_pct:+.2f}%, ratchets={pos.ratchet_triggers_count})"
            )
        return decision

    def _evaluate_ma(self, pos: OpenPosition, price: float, ts_ms: int) -> TrailDecision:
        if self._ma_closer is None:
            return TrailDecision()
        return self._ma_closer.evaluate(pos, price, ts_ms, TrailDecision, TrailEventInfo)
