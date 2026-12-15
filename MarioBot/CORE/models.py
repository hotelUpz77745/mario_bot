# Path: MarioBot/CORE/models.py
# Role: Типизированные модели данных (свечи, свинги, сигналы, ордера, позиции с MFE/MAE/храповиком, сделки)

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Literal, Optional


SideType = Literal["LONG", "SHORT"]
RegimeType = Literal["NEUTRAL", "BULLISH", "BEARISH"]
SwingKindType = Literal["HH", "HL", "LH", "LL", "SH_INIT", "SL_INIT"]
ExitReasonType = Literal[
    "STOP_LOSS",
    "TAKE_PROFIT",
    "PROFIT_TRAIL",
    "MA_TRAIL_EXIT",
    "PORTFOLIO_MA_TP",
    "OPPOSITE_SIGNAL",
    "SIDEWAYS_EXIT",
    "TIME_STOP_EXIT",
    "STALE_DRIFT_EXIT",
    "SIGNAL_EXIT",
    "BAILOUT_EXIT",
    "DELISTING",
    "EQUITY_CUTOFF",
    "END_OF_SIM",
    "MANUAL",
]


@dataclass(frozen=True, slots=True)
class Candle:
    """Единая модель OHLCV-свечи любого таймфрейма."""
    symbol: str
    open_ts_ms: int
    close_ts_ms: int
    open: float
    high: float
    low: float
    close: float
    volume: float


@dataclass(frozen=True, slots=True)
class SwingPoint:
    """Подтверждённый локальный экстремум (свинг) на графике."""
    bar_index: int
    ts_ms: int
    price: float
    polarity: Literal["HIGH", "LOW"]
    kind: SwingKindType


@dataclass(frozen=True, slots=True)
class MarketStructureState:
    """Снимок рыночной структуры после закрытия очередной свечи."""
    symbol: str
    bar_index: int
    regime: RegimeType
    last_hh: Optional[SwingPoint]
    last_hl: Optional[SwingPoint]
    last_lh: Optional[SwingPoint]
    last_ll: Optional[SwingPoint]
    last_swing_high: Optional[SwingPoint]
    last_swing_low: Optional[SwingPoint]


@dataclass(frozen=True, slots=True)
class SignalEvent:
    """Универсальное событие входа/разворота от любого сигнального плагина."""
    symbol: str
    side: SideType
    signal_ts_ms: int
    entry_ref_price: float
    broken_level_price: Optional[float] = None
    broken_level_bar_index: Optional[int] = None
    origin_extreme_price: Optional[float] = None
    size_multiplier: float = 1.0
    confidence_multiplier: Optional[float] = None
    volatility_multiplier: Optional[float] = None
    entry_atr: Optional[float] = None
    signal_metrics: Optional[Dict[str, Any]] = None


@dataclass(frozen=True, slots=True)
class OrderPlan:
    """Сформированный план рыночного входа с опциональными жёсткими SL/TP и телеметрией входа."""
    symbol: str
    side: SideType
    qty: float
    entry_ref_price: float
    stop_loss: Optional[float]
    take_profit: Optional[float]
    signal_ts_ms: int
    notional_usd: float
    entry_atr: Optional[float] = None
    sizing_meta: Optional[Dict[str, Any]] = None
    signal_metrics: Optional[Dict[str, Any]] = None


@dataclass(slots=True)
class OpenPosition:
    """Активная позиция в брокере/симуляторе с живой телеметрией MFE/MAE и состоянием трейлинг-храповика."""
    symbol: str
    side: SideType
    qty: float
    entry_price: float
    entry_ts_ms: int
    stop_loss: Optional[float]
    take_profit: Optional[float]
    margin_used_usd: float
    entry_fee_usd: float
    entry_atr: Optional[float] = None
    mfe_price: Optional[float] = None
    mfe_pct: float = 0.0
    mfe_usd: float = 0.0
    mae_price: Optional[float] = None
    mae_pct: float = 0.0
    mae_usd: float = 0.0
    accrued_funding_usd: float = 0.0
    trail_armed: bool = False
    trail_stage: int = 0
    trail_stage_name: Optional[str] = None
    trail_stop_price: Optional[float] = None
    trail_step_atr: Optional[float] = None
    ratchet_triggers_count: int = 0
    trail_state_blob: Dict[str, Any] = field(default_factory=dict)

    def update_price_extremes(self, price: float) -> bool:
        """O(1) обновление плавающего пика (MFE) и макс. просадки (MAE) по текущей цене. Возвращает True при новом экстремуме."""
        if price <= 0.0 or self.entry_price <= 0.0:
            return False
        changed = False
        if self.side == "LONG":
            move_pct = ((price - self.entry_price) / self.entry_price) * 100.0
            pnl_usd = (price - self.entry_price) * self.qty
            if self.mfe_price is None or price > self.mfe_price:
                self.mfe_price = price
                if move_pct > self.mfe_pct:
                    self.mfe_pct = move_pct
                    self.mfe_usd = pnl_usd
                    changed = True
            if self.mae_price is None or price < self.mae_price:
                self.mae_price = price
                adv_pct = max(0.0, -move_pct)
                if adv_pct > self.mae_pct:
                    self.mae_pct = adv_pct
                    self.mae_usd = max(0.0, -pnl_usd)
                    changed = True
        else:
            move_pct = ((self.entry_price - price) / self.entry_price) * 100.0
            pnl_usd = (self.entry_price - price) * self.qty
            if self.mfe_price is None or price < self.mfe_price:
                self.mfe_price = price
                if move_pct > self.mfe_pct:
                    self.mfe_pct = move_pct
                    self.mfe_usd = pnl_usd
                    changed = True
            if self.mae_price is None or price > self.mae_price:
                self.mae_price = price
                adv_pct = max(0.0, -move_pct)
                if adv_pct > self.mae_pct:
                    self.mae_pct = adv_pct
                    self.mae_usd = max(0.0, -pnl_usd)
                    changed = True
        return changed

    def effective_stop_price(self) -> Optional[float]:
        """Возвращает наиболее строгий активный защитный уровень (виртуальный SL или подтянутый trail_stop)."""
        if self.trail_armed and self.trail_stop_price is not None:
            if self.stop_loss is None:
                return self.trail_stop_price
            if self.side == "LONG":
                return max(self.stop_loss, self.trail_stop_price)
            return min(self.stop_loss, self.trail_stop_price)
        return self.stop_loss

    def open_risk_usd(self) -> float:
        """Возвращает остаточный риск до эффективного стопа в USD (0.0, если трейлинг уже в прибыли/безубытке)."""
        eff_sl = self.effective_stop_price()
        if eff_sl is None or self.qty <= 0.0:
            return 0.0
        if self.side == "LONG":
            return max(0.0, (self.entry_price - eff_sl) * self.qty)
        return max(0.0, (eff_sl - self.entry_price) * self.qty)


@dataclass(frozen=True, slots=True)
class ClosedTrade:
    """Завершённая сделка для журнала, телеметрии и блока аналитики."""
    symbol: str
    side: SideType
    qty: float
    entry_price: float
    exit_price: float
    entry_ts_ms: int
    exit_ts_ms: int
    stop_loss: Optional[float]
    take_profit: Optional[float]
    gross_pnl_usd: float
    fees_usd: float
    net_pnl_usd: float
    exit_reason: ExitReasonType
    margin_used_usd: float
    funding_usd: float = 0.0
    mfe_pct: float = 0.0
    mfe_usd: float = 0.0
    mae_pct: float = 0.0
    mae_usd: float = 0.0
    ratchet_triggers_count: int = 0
    final_trail_stage: int = 0
    final_trail_stage_name: Optional[str] = None
    final_trail_stop: Optional[float] = None
    entry_atr: Optional[float] = None
    exit_detail: Optional[str] = None
