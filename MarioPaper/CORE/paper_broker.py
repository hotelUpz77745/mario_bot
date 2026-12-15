# Path: MarioPaper/CORE/paper_broker.py
# Role: Брокер бумажной торговли MarioPaper (псевдоордера, системные SL/TP, живой MFE/MAE, аудит-логи, 8h funding)

from __future__ import annotations

import time
from typing import Callable, Dict, List, Optional, Sequence

from MarioBot.ANALYTICS.live_analytics import LiveAnalyticsManager
from MarioBot.c_log import UnifiedLogger
from MarioBot.CORE.EXECUTION.base_broker import ExecutionBroker
from MarioBot.CORE.EXECUTION.runtime_state_store import MarioRuntimeStateStore
from MarioBot.CORE.models import ClosedTrade, OpenPosition, OrderPlan, SideType
from MarioBot.CORE.SERVICES.audit_logger import MarioAuditLogger


class PaperExecutionBroker(ExecutionBroker):
    """
    Исполняет псевдоордера по живым тикам из общего IPC-стрима цен (без плеча в расчётах):
    - taker-комиссия (0.05%) + проскальзывание (0.01%) на вход и выход;
    - виртуальные SL и TP проверяются системным триггером check_virtual_triggers (в игровой лупе каждые ~0.1с);
    - живой трекинг MFE/MAE, накопленного фандинга и состояния трейлинг-храповика с атомарным сохранением;
    - подробное аудит-логирование [ENTRY]/[FUNDING]/[EXIT] через MarioAuditLogger.
    """

    def __init__(
        self,
        start_balance_usd: float,
        taker_fee_rate: float,
        slippage_rate: float,
        slot_id: str,
        runtime_store: MarioRuntimeStateStore,
        analytics: Optional[LiveAnalyticsManager] = None,
        on_trade_event: Optional[Callable[[str], None]] = None,
        max_open_positions: Optional[int] = None,
    ):
        self.logger = UnifiedLogger("MarioPaperBroker")
        self.audit = MarioAuditLogger(f"MarioPaper[{slot_id}]")
        self.start_balance_usd = float(start_balance_usd)
        self.taker_fee_rate = float(taker_fee_rate)
        self.slippage_rate = float(slippage_rate)
        self.slot_id = str(slot_id)
        self.runtime_store = runtime_store
        self.analytics = analytics
        self.on_trade_event = on_trade_event
        self.max_open_positions = max_open_positions

        self.balance_usd: float = float(start_balance_usd)
        self.positions: Dict[str, OpenPosition] = {}
        self.last_prices: Dict[str, float] = {}
        self.last_price_ts_ms: Dict[str, int] = {}
        self._last_funding_bucket: int = -1
        self._tracked_symbols: List[str] = []
        self._pending_exit_details: Dict[str, str] = {}
        self._dirty_extrema_symbols: set[str] = set()

    def set_pending_exit_detail(self, symbol: str, detail: str) -> None:
        self._pending_exit_details[symbol.upper().strip()] = str(detail)

    def persist_position_state(self, symbol: str) -> None:
        sym_u = symbol.upper().strip()
        if sym_u in self.positions:
            self._persist_symbol(sym_u)
            self._dirty_extrema_symbols.discard(sym_u)

    def flush_dirty_extrema(self) -> None:
        for sym in list(self._dirty_extrema_symbols):
            if sym in self.positions:
                self._persist_symbol(sym)
            self._dirty_extrema_symbols.discard(sym)

    def restore_and_sync(self, symbols: Sequence[str], fallback_sl_fn: Optional[object] = None) -> int:
        wanted = [s.upper().strip() for s in symbols]
        self._tracked_symbols = list(wanted)
        meta = self.runtime_store.load_slot_meta(self.slot_id, self.start_balance_usd)
        self.balance_usd = float(meta["realized_balance_usd"])
        self._last_funding_bucket = int(meta["last_funding_bucket"])
        self.positions = self.runtime_store.load_slot_positions(self.slot_id, wanted)
        self.runtime_store.sync_slot(
            slot_id=self.slot_id,
            symbols=wanted,
            positions=self.positions,
            start_balance_usd=self.start_balance_usd,
            realized_balance_usd=self.balance_usd,
            last_funding_bucket=self._last_funding_bucket,
        )
        self.logger.info(
            f"[PAPER] Runtime restored: balance=${self.balance_usd:.2f}, open_positions={len(self.positions)}"
        )
        for sym, pos in sorted(self.positions.items()):
            self.logger.info(
                f"[PAPER RESTORE] {sym} {pos.side} qty={pos.qty} in={pos.entry_price:.6g} "
                f"SL={pos.stop_loss} eATR={pos.entry_atr} MFE=+{pos.mfe_pct:.2f}% MAE=-{pos.mae_pct:.2f}% "
                f"trail={pos.trail_armed}(L{pos.trail_stage} stop={pos.trail_stop_price} ratchets={pos.ratchet_triggers_count})"
            )
        return len(self.positions)

    def reconcile_positions(self, symbols: Sequence[str], fallback_sl_fn: Optional[object] = None) -> int:
        return self.restore_and_sync(symbols, fallback_sl_fn=fallback_sl_fn)

    def _persist_symbol(self, symbol: str) -> None:
        self.runtime_store.save_symbol_position(self.slot_id, symbol, self.positions.get(symbol))
        self.runtime_store.save_slot_meta(
            self.slot_id, self.start_balance_usd, self.balance_usd, self._last_funding_bucket
        )

    def on_price_tick(self, symbol: str, price: float, event_time_ms: Optional[int] = None) -> None:
        """Обновляет рыночную цену тика и O(1) экстремумы MFE/MAE открытой позиции (0 I/O на тик)."""
        if price <= 0.0:
            return
        sym_u = symbol.upper().strip()
        self.last_prices[sym_u] = float(price)
        self.last_price_ts_ms[sym_u] = int(event_time_ms if event_time_ms is not None else time.time() * 1000)
        pos = self.positions.get(sym_u)
        if pos is not None and pos.update_price_extremes(float(price)):
            self._dirty_extrema_symbols.add(sym_u)

    def check_virtual_triggers(self, now_ms: Optional[int] = None) -> List[ClosedTrade]:
        """Системная проверка виртуальных SL и TP по живым ценам (вызывается в игровой лупе каждые ~0.1с)."""
        ts_ms = int(now_ms) if now_ms is not None else int(time.time() * 1000)
        closed: List[ClosedTrade] = []
        for sym, pos in list(self.positions.items()):
            px = self.last_prices.get(sym)
            if px is None or px <= 0.0:
                continue
            reason: Optional[str] = None
            detail = ""
            if pos.stop_loss is not None:
                if (pos.side == "LONG" and px <= pos.stop_loss) or (pos.side == "SHORT" and px >= pos.stop_loss):
                    reason = "STOP_LOSS"
                    detail = f"tick={px:.6g} breached virtual_SL={pos.stop_loss:.6g}"
            if reason is None and pos.take_profit is not None:
                if (pos.side == "LONG" and px >= pos.take_profit) or (pos.side == "SHORT" and px <= pos.take_profit):
                    reason = "TAKE_PROFIT"
                    detail = f"tick={px:.6g} reached virtual_TP={pos.take_profit:.6g}"
            if reason is not None:
                self._pending_exit_details[sym] = detail
                exec_px = px * (1.0 - self.slippage_rate) if pos.side == "LONG" else px * (1.0 + self.slippage_rate)
                closed.append(self._close_internal(sym, pos, exec_px, ts_ms, reason))
        return closed

    def apply_funding(self, symbol: str, funding_rate: float, mark_price: Optional[float] = None) -> float:
        sym_u = symbol.upper().strip()
        pos = self.positions.get(sym_u)
        if pos is None or funding_rate == 0.0:
            return 0.0
        px = float(mark_price) if (mark_price and mark_price > 0.0) else self.last_prices.get(sym_u, pos.entry_price)
        notional = pos.qty * px
        cashflow = (-notional * funding_rate) if pos.side == "LONG" else (notional * funding_rate)
        self.balance_usd += cashflow
        pos.accrued_funding_usd += cashflow
        self._persist_symbol(sym_u)
        self.audit.log_funding("PAPER", sym_u, pos.side, funding_rate, notional, cashflow, pos.accrued_funding_usd, self.balance_usd)
        if self.analytics is not None:
            self.analytics.record_funding(sym_u, cashflow, self.get_equity_usd())
        return cashflow

    def has_open_position(self, symbol: str) -> bool:
        return symbol.upper() in self.positions

    def get_open_position(self, symbol: str) -> Optional[OpenPosition]:
        return self.positions.get(symbol.upper())

    def get_open_position_side(self, symbol: str) -> Optional[SideType]:
        pos = self.positions.get(symbol.upper())
        return pos.side if pos is not None else None

    def open_positions_count(self) -> int:
        return len(self.positions)

    def get_all_open_positions(self) -> Dict[str, OpenPosition]:
        return dict(self.positions)

    def get_equity_usd(self) -> float:
        unr = 0.0
        for sym, pos in self.positions.items():
            px = self.last_prices.get(sym, pos.entry_price)
            unr += ((px - pos.entry_price) * pos.qty) if pos.side == "LONG" else ((pos.entry_price - px) * pos.qty)
        return max(0.0, self.balance_usd + unr)

    def get_free_margin_usd(self) -> float:
        return self.get_equity_usd()

    def submit_close_market(self, symbol: str, reason: str = "OPPOSITE_SIGNAL") -> bool:
        sym_u = symbol.upper()
        pos = self.positions.get(sym_u)
        if pos is None:
            return False
        raw_px = self.last_prices.get(sym_u, pos.entry_price)
        exec_px = raw_px * (1.0 - self.slippage_rate) if pos.side == "LONG" else raw_px * (1.0 + self.slippage_rate)
        self._close_internal(sym_u, pos, exec_px, int(time.time() * 1000), reason)
        return True

    def submit_market_with_bracket(self, plan: OrderPlan) -> bool:
        sym_u = plan.symbol.upper()
        if sym_u in self.positions or self.get_equity_usd() <= 0.0:
            return False
        raw_px = self.last_prices.get(sym_u, plan.entry_ref_price)
        fill_px = raw_px * (1.0 + self.slippage_rate) if plan.side == "LONG" else raw_px * (1.0 - self.slippage_rate)
        notional = plan.qty * fill_px
        fee = notional * self.taker_fee_rate

        self.balance_usd -= fee
        pos = OpenPosition(
            symbol=sym_u,
            side=plan.side,
            qty=plan.qty,
            entry_price=fill_px,
            entry_ts_ms=plan.signal_ts_ms,
            stop_loss=plan.stop_loss,
            take_profit=plan.take_profit,
            margin_used_usd=0.0,
            entry_fee_usd=fee,
            entry_atr=plan.entry_atr,
            mfe_price=fill_px,
            mae_price=fill_px,
        )
        self.positions[sym_u] = pos
        self._persist_symbol(sym_u)
        eq_now = self.get_equity_usd()
        port_risk_pct = (
            (sum(p.open_risk_usd() for p in self.positions.values()) / eq_now) * 100.0 if eq_now > 0.0 else 0.0
        )
        if self.analytics is not None:
            self.analytics.update_open_positions(self.positions, self.last_prices, eq_now)
            self.analytics.flush()
        self.audit.log_entry(
            mode="PAPER",
            plan=plan,
            fill_px=fill_px,
            fill_qty=plan.qty,
            entry_fee_usd=fee,
            equity_usd=eq_now,
            open_count=len(self.positions),
            max_open=self.max_open_positions,
            portfolio_open_risk_pct=port_risk_pct,
        )
        if self.on_trade_event is not None:
            sl_pct = (abs(fill_px - plan.stop_loss) / fill_px * 100.0) if (plan.stop_loss and fill_px > 0) else 0.0
            risk_usd = pos.open_risk_usd()
            sz_mode = (plan.sizing_meta or {}).get("mode", "?")
            self.on_trade_event(
                f"📥 <b>[PAPER] OPEN {sym_u} {plan.side}</b>\n"
                f"Qty: <code>{plan.qty}</code> @ <code>{fill_px:.6g}</code> (Notional: <code>${notional:.2f}</code> | Mode: <code>{sz_mode}</code>)\n"
                f"Virtual SL: <code>{plan.stop_loss}</code> (<code>{sl_pct:.2f}%</code> / Risk: <code>${risk_usd:.2f}</code>)"
            )
        return True

    def _close_internal(
        self,
        symbol: str,
        pos: OpenPosition,
        exit_px: float,
        exit_ts_ms: int,
        reason: str,
    ) -> ClosedTrade:
        eq_before = self.get_equity_usd()
        pos.update_price_extremes(exit_px)
        del self.positions[symbol]
        self._dirty_extrema_symbols.discard(symbol)
        detail = self._pending_exit_details.pop(symbol, None)

        gross = ((exit_px - pos.entry_price) * pos.qty) if pos.side == "LONG" else ((pos.entry_price - exit_px) * pos.qty)
        exit_fee = (exit_px * pos.qty) * self.taker_fee_rate
        self.balance_usd += gross - exit_fee
        total_fees = pos.entry_fee_usd + exit_fee
        net_pnl = gross - total_fees
        self._persist_symbol(symbol)

        trade = ClosedTrade(
            symbol=symbol,
            side=pos.side,
            qty=pos.qty,
            entry_price=pos.entry_price,
            exit_price=exit_px,
            entry_ts_ms=pos.entry_ts_ms,
            exit_ts_ms=exit_ts_ms,
            stop_loss=pos.stop_loss,
            take_profit=pos.take_profit,
            gross_pnl_usd=gross,
            fees_usd=total_fees,
            net_pnl_usd=net_pnl,
            exit_reason=reason,  # type: ignore[arg-type]
            margin_used_usd=0.0,
            funding_usd=pos.accrued_funding_usd,
            mfe_pct=pos.mfe_pct,
            mfe_usd=pos.mfe_usd,
            mae_pct=pos.mae_pct,
            mae_usd=pos.mae_usd,
            ratchet_triggers_count=pos.ratchet_triggers_count,
            final_trail_stage=pos.trail_stage,
            final_trail_stage_name=pos.trail_stage_name,
            final_trail_stop=pos.trail_stop_price,
            entry_atr=pos.entry_atr,
            exit_detail=detail,
        )
        eq_after = self.get_equity_usd()
        if self.analytics is not None:
            self.analytics.record_closed_trade(trade, eq_after)
        self.audit.log_exit("PAPER", trade, eq_before, eq_after, self.balance_usd)
        if self.on_trade_event is not None:
            hold_h = max(0.0, (exit_ts_ms - pos.entry_ts_ms) / 3_600_000.0)
            notional = max(1e-9, pos.qty * pos.entry_price)
            net_tot = net_pnl + pos.accrued_funding_usd
            net_pct = (net_tot / notional) * 100.0
            self.on_trade_event(
                f"📤 <b>[PAPER] CLOSE {symbol} {pos.side}</b> (<code>{reason}</code>)\n"
                f"Вход: <code>{pos.entry_price:.6g}</code> → Выход: <code>{exit_px:.6g}</code> | Hold: <code>{hold_h:.1f}h</code>\n"
                f"Net PnL: <b>${net_tot:+.2f}</b> (<code>{net_pct:+.2f}%</code> от ТВХ) | Equity: <code>${eq_after:,.2f}</code>\n"
                f"Peak: <code>+{pos.mfe_pct:.2f}%</code> (<code>+${pos.mfe_usd:.2f}</code>) | DD: <code>-{pos.mae_pct:.2f}%</code> | Курки: <code>{pos.ratchet_triggers_count}</code>"
            )
        return trade
