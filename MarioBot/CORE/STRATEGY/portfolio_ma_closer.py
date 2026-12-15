# Path: MarioBot/CORE/STRATEGY/portfolio_ma_closer.py
# Role: Портфельный MA-автоклозер прибыли корзины (smoothed_drawdown и ma_crossover по кривой equity) с защитой рестартов и сбоев

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple


@dataclass(frozen=True, slots=True)
class PortfolioProfitCloserConfig:
    """Строгая конфигурация портфельного MA-автоклозера (все пороги задаются в долях капитала цикла)."""

    enabled: bool
    mode: str  # 'smoothed_drawdown' | 'ma_crossover'
    sample_interval_sec: int
    min_samples: int
    min_profit_equity_ratio: float
    min_locked_profit_equity_ratio: float
    ma_window_samples: int
    max_drawdown_ratio: float
    fast_ma_samples: int
    slow_ma_samples: int
    slow_non_growing_lookback_samples: int
    require_slow_ma_non_growing: bool
    reentry_cooldown_hours: float
    max_price_staleness_sec: float
    restart_grace_samples: int
    max_gap_reset_sec: float

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "PortfolioProfitCloserConfig":
        cfg = cls(
            enabled=bool(raw["enabled"]),
            mode=str(raw["mode"]).strip().lower(),
            sample_interval_sec=int(raw["sample_interval_sec"]),
            min_samples=int(raw["min_samples"]),
            min_profit_equity_ratio=float(raw["min_profit_equity_ratio"]),
            min_locked_profit_equity_ratio=float(raw["min_locked_profit_equity_ratio"]),
            ma_window_samples=int(raw["ma_window_samples"]),
            max_drawdown_ratio=float(raw["max_drawdown_ratio"]),
            fast_ma_samples=int(raw["fast_ma_samples"]),
            slow_ma_samples=int(raw["slow_ma_samples"]),
            slow_non_growing_lookback_samples=int(raw["slow_non_growing_lookback_samples"]),
            require_slow_ma_non_growing=bool(raw["require_slow_ma_non_growing"]),
            reentry_cooldown_hours=float(raw["reentry_cooldown_hours"]),
            max_price_staleness_sec=float(raw["max_price_staleness_sec"]),
            restart_grace_samples=int(raw["restart_grace_samples"]),
            max_gap_reset_sec=float(raw["max_gap_reset_sec"]),
        )
        cfg.validate()
        return cfg

    def validate(self) -> None:
        if self.mode not in ("smoothed_drawdown", "ma_crossover"):
            raise ValueError(f"Unsupported portfolio_profit_closer.mode: {self.mode}")
        if self.sample_interval_sec <= 0:
            raise ValueError("portfolio_profit_closer.sample_interval_sec must be > 0")
        if self.min_samples < 1:
            raise ValueError("portfolio_profit_closer.min_samples must be >= 1")
        if self.min_profit_equity_ratio <= 0.0:
            raise ValueError("portfolio_profit_closer.min_profit_equity_ratio must be > 0")
        if self.min_locked_profit_equity_ratio < 0.0:
            raise ValueError("portfolio_profit_closer.min_locked_profit_equity_ratio must be >= 0")
        if self.min_locked_profit_equity_ratio > self.min_profit_equity_ratio:
            raise ValueError("min_locked_profit_equity_ratio must be <= min_profit_equity_ratio")
        if self.mode == "smoothed_drawdown":
            if self.ma_window_samples < 1 or self.min_samples < self.ma_window_samples:
                raise ValueError("smoothed_drawdown requires min_samples >= ma_window_samples >= 1")
            if not (0.0 < self.max_drawdown_ratio < 1.0):
                raise ValueError("max_drawdown_ratio must be in (0, 1)")
        else:
            if self.fast_ma_samples < 1 or self.fast_ma_samples >= self.slow_ma_samples:
                raise ValueError("ma_crossover requires 1 <= fast_ma_samples < slow_ma_samples")
            if self.min_samples < self.slow_ma_samples:
                raise ValueError("ma_crossover requires min_samples >= slow_ma_samples")
            if self.slow_non_growing_lookback_samples < 1:
                raise ValueError("slow_non_growing_lookback_samples must be >= 1")
        if self.reentry_cooldown_hours < 0.0:
            raise ValueError("reentry_cooldown_hours must be >= 0")
        if self.max_price_staleness_sec <= 0.0 or self.max_gap_reset_sec <= 0.0:
            raise ValueError("staleness/gap bounds must be > 0")
        if self.restart_grace_samples < 0:
            raise ValueError("restart_grace_samples must be >= 0")


@dataclass(frozen=True, slots=True)
class PortfolioCloseDecision:
    should_close_all: bool = False
    state_changed: bool = False
    reason: str = ""
    detail: str = ""
    cycle_net_usd: float = 0.0
    peak_profit_usd: float = 0.0
    ma_fast: float = 0.0
    ma_slow_or_trigger: float = 0.0


class PortfolioMaProfitCloser:
    """
    Чистый доменный автоклозер портфельной прибыли по кривой equity (0 I/O, детерминированный):
    - отслеживает чистый результат текущей волны `cycle_net_usd = equity_now - cycle_baseline_equity_usd`;
    - сэмплирует бакеты строго 1 раз за `sample_interval_sec` при свежих ценах по всем открытым позициям;
    - защищён от ложных срабатываний при сетевых обрывах (`max_price_staleness_sec`), стартах (`restart_grace_samples`)
      и длительных простоях (`max_gap_reset_sec`);
    - после `PORTFOLIO_MA_TP` активирует пер-символьный 1h кулдаун по закрытым сторонам.
    """

    def __init__(self, cfg: PortfolioProfitCloserConfig, initial_equity_usd: float):
        self.cfg = cfg
        self.cycle_baseline_equity_usd: float = max(1e-9, float(initial_equity_usd))
        self.peak_profit_usd: float = 0.0
        self.last_sample_bucket: Optional[int] = None
        self.profit_history: List[float] = []
        self.cooldowns_until_ms: Dict[str, int] = {}
        self._session_fresh_samples: int = 0
        self._post_gap_reset: bool = False
        self._max_history_keep: int = max(
            cfg.min_samples, cfg.ma_window_samples, cfg.slow_ma_samples + cfg.slow_non_growing_lookback_samples
        ) + 32

    @staticmethod
    def _cooldown_key(symbol: str, side: str) -> str:
        return f"{symbol.upper().strip()}:{side.upper().strip()}"

    def is_cooldown_active(self, symbol: str, side: str, now_ms: int) -> bool:
        if not self.cfg.enabled or self.cfg.reentry_cooldown_hours <= 0.0:
            return False
        key = self._cooldown_key(symbol, side)
        until = self.cooldowns_until_ms.get(key)
        if until is None:
            return False
        if int(now_ms) >= until:
            self.cooldowns_until_ms.pop(key, None)
            return False
        return True

    def record_portfolio_close(self, closed_pairs: List[Tuple[str, str]], now_ms: int, new_baseline_equity: float) -> None:
        cooldown_ms = int(round(self.cfg.reentry_cooldown_hours * 3_600_000.0))
        if cooldown_ms > 0:
            until = int(now_ms) + cooldown_ms
            for sym, side in closed_pairs:
                self.cooldowns_until_ms[self._cooldown_key(sym, side)] = until
        self._reset_wave(new_baseline_equity)

    def ensure_fresh_wave_if_empty(self, equity_usd: float) -> bool:
        """Синхронизирует baseline новой волны, если на момент входа книга была пуста."""
        self._session_fresh_samples = 0
        return self._reset_wave(equity_usd)

    def _reset_wave(self, baseline_equity: float) -> bool:
        b = max(1e-9, float(baseline_equity))
        changed = (
            abs(self.cycle_baseline_equity_usd - b) > 1e-6
            or self.peak_profit_usd != 0.0
            or self.last_sample_bucket is not None
            or bool(self.profit_history)
        )
        self.cycle_baseline_equity_usd = b
        self.peak_profit_usd = 0.0
        self.last_sample_bucket = None
        self.profit_history.clear()
        self._post_gap_reset = False
        return changed

    def export_state(self) -> Dict[str, Any]:
        return {
            "cycle_baseline_equity_usd": round(self.cycle_baseline_equity_usd, 6),
            "peak_profit_usd": round(self.peak_profit_usd, 6),
            "last_sample_bucket": self.last_sample_bucket,
            "profit_history": [round(float(x), 4) for x in self.profit_history[-self._max_history_keep :]],
            "cooldowns_until_ms": dict(self.cooldowns_until_ms),
        }

    def restore_state(self, raw: Optional[Dict[str, Any]], fallback_equity_usd: float) -> None:
        self._session_fresh_samples = 0
        if not isinstance(raw, dict):
            return
        if raw.get("cycle_baseline_equity_usd") is not None:
            self.cycle_baseline_equity_usd = max(1e-9, float(raw["cycle_baseline_equity_usd"]))
        else:
            self.cycle_baseline_equity_usd = max(1e-9, float(fallback_equity_usd))
        self.peak_profit_usd = float(raw.get("peak_profit_usd", 0.0))
        lsb = raw.get("last_sample_bucket")
        self.last_sample_bucket = int(lsb) if lsb is not None else None
        hist = raw.get("profit_history") or []
        self.profit_history = [float(x) for x in hist[-self._max_history_keep :]]
        cds = raw.get("cooldowns_until_ms") or {}
        self.cooldowns_until_ms = {str(k): int(v) for k, v in cds.items()}

    def _prices_are_fresh(
        self,
        open_symbols: List[str],
        last_prices: Dict[str, float],
        last_price_ts_ms: Optional[Dict[str, int]],
        now_ms: int,
    ) -> bool:
        if last_price_ts_ms is None:
            for sym in open_symbols:
                px = last_prices.get(sym)
                if px is None or px <= 0.0:
                    return False
            return True
        cutoff_ms = int(now_ms) - int(self.cfg.max_price_staleness_sec * 1000.0)
        for sym in open_symbols:
            px = last_prices.get(sym)
            if px is None or px <= 0.0:
                return False
            ts = last_price_ts_ms.get(sym)
            if ts is None or ts < cutoff_ms:
                return False
        return True

    def evaluate_tick(
        self,
        *,
        equity_usd: float,
        open_symbols: List[str],
        last_prices: Dict[str, float],
        now_ms: int,
        last_price_ts_ms: Optional[Dict[str, int]] = None,
    ) -> PortfolioCloseDecision:
        if not self.cfg.enabled:
            return PortfolioCloseDecision()

        # Очищаем истекшие кулдауны детерминированно по часам
        cd_changed = False
        if self.cooldowns_until_ms:
            expired = [k for k, v in self.cooldowns_until_ms.items() if now_ms >= v]
            if expired:
                cd_changed = True
                for k in expired:
                    self.cooldowns_until_ms.pop(k, None)

        if not open_symbols:
            wave_changed = self._reset_wave(equity_usd)
            self._session_fresh_samples = 0
            return PortfolioCloseDecision(state_changed=(wave_changed or cd_changed))

        if not self._prices_are_fresh(open_symbols, last_prices, last_price_ts_ms, now_ms):
            return PortfolioCloseDecision(state_changed=cd_changed)

        cur_bucket = int(now_ms // 1000) // self.cfg.sample_interval_sec
        if self.last_sample_bucket is not None and cur_bucket <= self.last_sample_bucket:
            return PortfolioCloseDecision(state_changed=cd_changed)

        # Проверка разрыва данных при долгом офлайне: чистим устаревшее окно MA, сохраняя baseline & peak
        if self.last_sample_bucket is not None:
            gap_sec = (cur_bucket - self.last_sample_bucket) * self.cfg.sample_interval_sec
            if gap_sec > self.cfg.max_gap_reset_sec:
                self.profit_history.clear()
                self._post_gap_reset = True

        cycle_net = float(equity_usd) - self.cycle_baseline_equity_usd
        self.profit_history.append(round(cycle_net, 4))
        if len(self.profit_history) > self._max_history_keep:
            self.profit_history = self.profit_history[-self._max_history_keep :]
        self.last_sample_bucket = cur_bucket
        if cycle_net > self.peak_profit_usd:
            self.peak_profit_usd = cycle_net
        self._session_fresh_samples += 1

        if self._session_fresh_samples < self.cfg.restart_grace_samples:
            return PortfolioCloseDecision(state_changed=True, cycle_net_usd=cycle_net, peak_profit_usd=self.peak_profit_usd)

        req_samples = (
            (self.cfg.ma_window_samples if self.cfg.mode == "smoothed_drawdown" else self.cfg.slow_ma_samples)
            if self._post_gap_reset
            else self.cfg.min_samples
        )
        if len(self.profit_history) < req_samples:
            return PortfolioCloseDecision(state_changed=True, cycle_net_usd=cycle_net, peak_profit_usd=self.peak_profit_usd)
        self._post_gap_reset = False

        min_act_usd = self.cycle_baseline_equity_usd * self.cfg.min_profit_equity_ratio
        min_floor_usd = self.cycle_baseline_equity_usd * self.cfg.min_locked_profit_equity_ratio
        if self.peak_profit_usd < min_act_usd:
            return PortfolioCloseDecision(state_changed=True, cycle_net_usd=cycle_net, peak_profit_usd=self.peak_profit_usd)

        if self.cfg.mode == "smoothed_drawdown":
            w = self.cfg.ma_window_samples
            ma_val = sum(self.profit_history[-w:]) / float(w)
            trigger = self.peak_profit_usd * (1.0 - self.cfg.max_drawdown_ratio)
            if ma_val > min_floor_usd and cycle_net > min_floor_usd and ma_val <= trigger:
                detail = (
                    f"SMOOTH_DD MA{w}=${ma_val:+.2f} <= Trig=${trigger:+.2f} "
                    f"(Peak=${self.peak_profit_usd:+.2f} >= {self.cfg.min_profit_equity_ratio*100:.1f}%, "
                    f"Net=${cycle_net:+.2f}, Floor=${min_floor_usd:+.2f})"
                )
                return PortfolioCloseDecision(True, True, "PORTFOLIO_MA_TP", detail, cycle_net, self.peak_profit_usd, ma_val, trigger)
            return PortfolioCloseDecision(False, True, "", "", cycle_net, self.peak_profit_usd, ma_val, trigger)

        # mode == 'ma_crossover'
        f_w, s_w = self.cfg.fast_ma_samples, self.cfg.slow_ma_samples
        lb = self.cfg.slow_non_growing_lookback_samples
        if self.cfg.require_slow_ma_non_growing and len(self.profit_history) < s_w + lb:
            return PortfolioCloseDecision(state_changed=True, cycle_net_usd=cycle_net, peak_profit_usd=self.peak_profit_usd)

        ma_fast = sum(self.profit_history[-f_w:]) / float(f_w)
        ma_slow = sum(self.profit_history[-s_w:]) / float(s_w)
        if ma_fast <= min_floor_usd or cycle_net <= min_floor_usd or ma_fast > ma_slow:
            return PortfolioCloseDecision(False, True, "", "", cycle_net, self.peak_profit_usd, ma_fast, ma_slow)

        if self.cfg.require_slow_ma_non_growing:
            ma_slow_prev = sum(self.profit_history[-(s_w + lb) : -lb]) / float(s_w)
            if ma_slow > ma_slow_prev:
                return PortfolioCloseDecision(False, True, "", "", cycle_net, self.peak_profit_usd, ma_fast, ma_slow)

        detail = (
            f"MA_CROSS MA{f_w}=${ma_fast:+.2f} <= MA{s_w}=${ma_slow:+.2f} "
            f"(Peak=${self.peak_profit_usd:+.2f} >= {self.cfg.min_profit_equity_ratio*100:.1f}%, "
            f"Net=${cycle_net:+.2f}, Floor=${min_floor_usd:+.2f})"
        )
        return PortfolioCloseDecision(True, True, "PORTFOLIO_MA_TP", detail, cycle_net, self.peak_profit_usd, ma_fast, ma_slow)
