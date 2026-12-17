# Path: MarioBot/CORE/STRATEGY/position_sizer.py
# Role: Унифицированный расчёт объёма позиции: risk_parity_atr (по образцу NVDA), reinvest, fixed (без плеча в расчётах)

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple

from MarioBot.CORE.config_loader import CapitalConfig
from MarioBot.CORE.spec_manager import SpecManager


@dataclass(frozen=True, slots=True)
class SizingBreakdown:
    """Полная раскладка расчёта сайза позиции для аудит-логирования."""
    mode: str
    qty: float
    final_notional_usd: float
    base_notional_usd: float
    risk_usd: Optional[float]
    sl_dist_ratio: Optional[float]
    applied_multiplier: float
    clamped_min: bool = False
    clamped_max: bool = False
    reject_reason: Optional[str] = None

    def to_meta(
        self,
        conf_mult: float = 1.0,
        vol_mult: Optional[float] = None,
        btc_mult: float = 1.0,
        fund_mult: float = 1.0,
    ) -> Dict[str, Any]:
        vol_s = (
            "SKIP(rp)"
            if self.mode in ("risk_parity_atr", "reinvest_risk_parity_grid")
            else (f"{vol_mult:.2f}" if vol_mult is not None else "1.00")
        )
        return {
            "mode": self.mode,
            "base_notional_usd": round(self.base_notional_usd, 2),
            "final_notional_usd": round(self.final_notional_usd, 2),
            "risk_usd": round(self.risk_usd, 2) if self.risk_usd is not None else None,
            "sl_dist_pct": round(self.sl_dist_ratio * 100.0, 2) if self.sl_dist_ratio is not None else None,
            "conf_mult": round(conf_mult, 3),
            "vol_mult_str": vol_s,
            "btc_mult": round(btc_mult, 3),
            "fund_mult": round(fund_mult, 3),
            "total_mult": round(self.applied_multiplier, 3),
            "clamped_min": self.clamped_min,
            "clamped_max": self.clamped_max,
        }


class PositionSizer:
    """
    Рассчитывает количество контрактов/монет для входа БЕЗ участия плеча в формулах:
    - mode == 'risk_parity_atr' (единый стандарт с NVDA):
        risk_usd = (equity * risk_per_trade_equity_ratio) if set else risk_per_trade_usd;
        raw_notional = (risk_usd / sl_dist_ratio) * (mult if apply_signal_multipliers else 1.0);
        final_notional = clamp(raw_notional, min_notional_usd, max_notional_usd).
    - mode == 'reinvest_risk_parity_grid': то же самое, но min_notional_usd / max_notional_usd (и фикс-риск фоллбек)
        динамически масштабируются как equity_usd / start_balance_usd (нет потолка при разгоне и перегруза на просадке);
    - mode == 'reinvest': target_notional = equity_usd * notional_equity_ratio * (mult if apply_signal_multipliers else 1.0);
    - mode == 'fixed': target_notional = fixed_notional_usd * (mult if apply_signal_multipliers else 1.0);
    - mode == 'legacy_risk' (обратная совместимость для архивных бэктест-паспортов из CFG/artifacts/).
    """

    def __init__(
        self,
        cfg: CapitalConfig,
        spec_manager: SpecManager,
        symbol_configs: Optional[Dict[str, CapitalConfig]] = None,
    ):
        self.cfg = cfg
        self.symbol_configs: Dict[str, CapitalConfig] = {
            str(k).upper().strip(): v for k, v in (symbol_configs or {}).items()
        }
        self.sizing_mode = cfg.sizing_mode
        self.start_balance_usd = max(1e-9, float(cfg.start_balance_usd))
        self.leverage = cfg.leverage
        self.reinvest_notional_equity_ratio = cfg.reinvest_notional_equity_ratio
        self.reinvest_apply_signal_multipliers = cfg.reinvest_apply_signal_multipliers
        self.fixed_notional_usd = cfg.fixed_notional_usd
        self.fixed_apply_signal_multipliers = cfg.fixed_apply_signal_multipliers
        self.risk_parity_risk_per_trade_usd = cfg.risk_parity_risk_per_trade_usd
        self.risk_parity_risk_equity_ratio = cfg.risk_parity_risk_equity_ratio
        self.risk_parity_min_notional_usd = cfg.risk_parity_min_notional_usd
        self.risk_parity_max_notional_usd = cfg.risk_parity_max_notional_usd
        self.risk_parity_apply_signal_multipliers = cfg.risk_parity_apply_signal_multipliers
        self.risk_per_trade_ratio = cfg.risk_per_trade_ratio
        self.spec_manager = spec_manager

    def capital_for(self, symbol: Optional[str] = None) -> CapitalConfig:
        if symbol is not None:
            sym_key = symbol.upper().strip()
            if sym_key in self.symbol_configs:
                return self.symbol_configs[sym_key]
        return self.cfg

    def symbol_mode(self, symbol: Optional[str] = None) -> str:
        return self.capital_for(symbol).sizing_mode

    def calculate_qty_with_breakdown(
        self,
        symbol: str,
        equity_usd: float,
        free_margin_usd: float,
        entry_price: float,
        stop_loss_price: Optional[float],
        size_multiplier: float = 1.0,
    ) -> Tuple[float, SizingBreakdown]:
        c = self.capital_for(symbol)
        sz_mode = c.sizing_mode
        start_bal = max(1e-9, float(c.start_balance_usd))
        if equity_usd <= 0.0 or entry_price <= 0.0 or size_multiplier <= 0.0:
            return 0.0, SizingBreakdown(sz_mode, 0.0, 0.0, 0.0, None, None, size_multiplier, reject_reason="INVALID_INPUT")

        base_notional = 0.0
        risk_usd: Optional[float] = None
        sl_dist_ratio: Optional[float] = None
        eff_mult = 1.0
        clamped_min = False
        clamped_max = False

        if sz_mode in ("risk_parity_atr", "reinvest_risk_parity_grid"):
            scale = (
                max(0.0, float(equity_usd) / start_bal)
                if sz_mode == "reinvest_risk_parity_grid"
                else 1.0
            )
            if c.risk_parity_risk_equity_ratio is not None:
                risk_usd = equity_usd * c.risk_parity_risk_equity_ratio
            elif c.risk_parity_risk_per_trade_usd is not None:
                risk_usd = float(c.risk_parity_risk_per_trade_usd) * scale
            else:
                risk_usd = None
            if risk_usd is None or risk_usd <= 0.0:
                return 0.0, SizingBreakdown(sz_mode, 0.0, 0.0, 0.0, risk_usd, None, 1.0, reject_reason="ZERO_RISK_BUDGET")

            min_not = float(c.risk_parity_min_notional_usd or 0.0) * scale
            max_not = float(c.risk_parity_max_notional_usd or 0.0) * scale
            if stop_loss_price is not None and stop_loss_price > 0.0:
                sl_dist_ratio = abs(entry_price - stop_loss_price) / entry_price
            if sl_dist_ratio is None or sl_dist_ratio <= 1e-6:
                base_notional = min_not
            else:
                base_notional = risk_usd / sl_dist_ratio
            eff_mult = size_multiplier if c.risk_parity_apply_signal_multipliers else 1.0
            scaled = base_notional * eff_mult
            final_notional = scaled
            if min_not > 0.0 and final_notional < min_not:
                final_notional = min_not
                clamped_min = True
            if max_not > 0.0 and final_notional > max_not:
                final_notional = max_not
                clamped_max = True

        elif sz_mode == "reinvest":
            if c.reinvest_notional_equity_ratio is None or c.reinvest_notional_equity_ratio <= 0.0:
                return 0.0, SizingBreakdown(sz_mode, 0.0, 0.0, 0.0, None, None, 1.0, reject_reason="ZERO_RATIO")
            base_notional = equity_usd * c.reinvest_notional_equity_ratio
            eff_mult = size_multiplier if c.reinvest_apply_signal_multipliers else 1.0
            final_notional = base_notional * eff_mult

        elif sz_mode == "fixed":
            if c.fixed_notional_usd is None or c.fixed_notional_usd <= 0.0:
                return 0.0, SizingBreakdown(sz_mode, 0.0, 0.0, 0.0, None, None, 1.0, reject_reason="ZERO_FIXED")
            base_notional = c.fixed_notional_usd
            eff_mult = size_multiplier if c.fixed_apply_signal_multipliers else 1.0
            final_notional = base_notional * eff_mult

        else:
            # Архивный режим бэктеста (CFG/artifacts/*)
            if free_margin_usd <= 0.0:
                return 0.0, SizingBreakdown(sz_mode, 0.0, 0.0, 0.0, None, None, size_multiplier, reject_reason="NO_FREE_MARGIN")
            lev = float(c.leverage if c.leverage is not None else 1)
            eff_mult = size_multiplier
            if c.fixed_notional_usd is not None:
                base_notional = c.fixed_notional_usd
                target_notional = base_notional * size_multiplier
            elif c.risk_per_trade_ratio is not None:
                if stop_loss_price is not None:
                    sl_distance = abs(entry_price - stop_loss_price)
                    if sl_distance <= 0.0:
                        return 0.0, SizingBreakdown(sz_mode, 0.0, 0.0, 0.0, None, 0.0, size_multiplier, reject_reason="ZERO_SL_DIST")
                    sl_dist_ratio = sl_distance / entry_price
                    risk_usd = equity_usd * c.risk_per_trade_ratio * size_multiplier
                    base_notional = (equity_usd * c.risk_per_trade_ratio / sl_distance) * entry_price
                    target_notional = (risk_usd / sl_distance) * entry_price
                else:
                    base_notional = equity_usd * c.risk_per_trade_ratio * lev
                    target_notional = base_notional * size_multiplier
            else:
                return 0.0, SizingBreakdown(sz_mode, 0.0, 0.0, 0.0, None, None, size_multiplier, reject_reason="NO_LEGACY_CFG")
            final_notional = min(target_notional, free_margin_usd * lev)

        raw_qty = final_notional / entry_price
        rounded_qty = self.spec_manager.round_qty(symbol, raw_qty)

        if rounded_qty <= 0.0:
            return 0.0, SizingBreakdown(sz_mode, 0.0, final_notional, base_notional, risk_usd, sl_dist_ratio, eff_mult, clamped_min, clamped_max, "ROUNDED_QTY_ZERO")
        if not self.spec_manager.check_min_notional(symbol, rounded_qty, entry_price):
            return 0.0, SizingBreakdown(sz_mode, 0.0, final_notional, base_notional, risk_usd, sl_dist_ratio, eff_mult, clamped_min, clamped_max, "BELOW_MIN_NOTIONAL")

        return rounded_qty, SizingBreakdown(
            mode=sz_mode,
            qty=rounded_qty,
            final_notional_usd=rounded_qty * entry_price,
            base_notional_usd=base_notional,
            risk_usd=risk_usd,
            sl_dist_ratio=sl_dist_ratio,
            applied_multiplier=eff_mult,
            clamped_min=clamped_min,
            clamped_max=clamped_max,
        )

    def calculate_qty(
        self,
        symbol: str,
        equity_usd: float,
        free_margin_usd: float,
        entry_price: float,
        stop_loss_price: Optional[float],
        size_multiplier: float = 1.0,
    ) -> float:
        qty, _ = self.calculate_qty_with_breakdown(
            symbol=symbol,
            equity_usd=equity_usd,
            free_margin_usd=free_margin_usd,
            entry_price=entry_price,
            stop_loss_price=stop_loss_price,
            size_multiplier=size_multiplier,
        )
        return qty
