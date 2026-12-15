# Path: MarioBot/CORE/EXECUTION/binance_broker.py
# Role: Боевой HEDGE-брокер Binance Futures (виртуальные SL/TP, живой MFE/MAE, аудит-логи, ресторация рантайма)

from __future__ import annotations

import time
from typing import Any, Callable, Dict, List, Optional, Sequence

from MarioBot.API.BINANCE.rest_client import BinanceFuturesRestClient, BinanceRestConfig
from MarioBot.c_log import UnifiedLogger
from MarioBot.CORE.EXECUTION.base_broker import ExecutionBroker
from MarioBot.CORE.EXECUTION.runtime_state_store import MarioRuntimeStateStore
from MarioBot.CORE.models import ClosedTrade, OpenPosition, OrderPlan, SideType
from MarioBot.CORE.SERVICES.audit_logger import MarioAuditLogger
from MarioBot.CORE.spec_manager import SpecManager


FallbackSlFn = Callable[[str, SideType, float], Optional[float]]


class BinanceFuturesProdBroker(ExecutionBroker):
    """
    Боевой HEDGE-брокер MarioBot (чистый слой исполнения без HTTP-транспорта — клиент приходит через DI):
    - физические ордера на биржу ТОЛЬКО MARKET (вход и выход через BinanceFuturesRestClient);
    - Stop-Loss и Take-Profit — виртуальные системные триггеры, проверяемые в игровой лупе по живым тикам;
    - плечо НЕ участвует в расчётах объёма и маржи;
    - пер-символьная запись рантайма (MFE/MAE/храповик) и подробное аудит-логирование.
    """

    def __init__(
        self,
        cfg: BinanceRestConfig,
        spec_manager: SpecManager,
        rest_client: BinanceFuturesRestClient,
        start_balance_usd: float,
        slot_id: str = "default",
        runtime_store: Optional[MarioRuntimeStateStore] = None,
        analytics: Optional[Any] = None,
        on_trade_event: Optional[Callable[[str], None]] = None,
        max_open_positions: Optional[int] = None,
    ):
        self.logger = UnifiedLogger(f"BinanceProdBroker[{rest_client.api_key_name}]")
        self.audit = MarioAuditLogger(f"MarioProd[{slot_id}]")
        self.cfg = cfg
        self.spec_manager = spec_manager
        self.rest = rest_client
        self.slot_id = str(slot_id)
        self.runtime_store = runtime_store
        self.analytics = analytics
        self.on_trade_event = on_trade_event
        self.max_open_positions = max_open_positions

        self.start_balance_usd: float = float(start_balance_usd)
        self.realized_balance_usd: float = float(start_balance_usd)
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

    def on_price_tick(self, symbol: str, price: float, event_time_ms: Optional[int] = None) -> None:
        if price <= 0.0:
            return
        sym_u = symbol.upper().strip()
        self.last_prices[sym_u] = float(price)
        self.last_price_ts_ms[sym_u] = int(event_time_ms if event_time_ms is not None else time.time() * 1000)
        pos = self.positions.get(sym_u)
        if pos is not None and pos.update_price_extremes(float(price)):
            self._dirty_extrema_symbols.add(sym_u)

    def check_virtual_triggers(self, now_ms: Optional[int] = None) -> List[ClosedTrade]:
        """Системная проверка виртуальных SL и TP по живым тикам (вызывается главной игровой лупой каждые ~0.1с)."""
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
                trade = self._close_market_internal(sym, reason=reason, now_ms=now_ms)
                if trade is not None:
                    closed.append(trade)
        return closed

    def restore_and_sync(
        self,
        symbols: Sequence[str],
        fallback_sl_fn: Optional[FallbackSlFn] = None,
    ) -> int:
        wanted = [s.upper().strip() for s in symbols]
        self._tracked_symbols = list(wanted)

        if self.runtime_store is not None:
            meta = self.runtime_store.load_slot_meta(self.slot_id, self.start_balance_usd)
            self.realized_balance_usd = float(meta["realized_balance_usd"])
            self._last_funding_bucket = int(meta["last_funding_bucket"])
            self.positions = self.runtime_store.load_slot_positions(self.slot_id, wanted)

        if self.cfg.dry_run:
            self._persist_all(wanted)
            self.logger.info(f"[DRY_RUN] Runtime restored from disk: {len(self.positions)} open")
            return len(self.positions)

        acc = self.rest.fetch_account_info()
        live_map: Dict[str, tuple[SideType, float, float]] = {}
        wanted_set = set(wanted)
        for row in acc.get("positions", []):
            sym = str(row.get("symbol", "")).upper()
            if sym not in wanted_set:
                continue
            amt = float(row.get("positionAmt", 0.0))
            if abs(amt) <= 0.0:
                continue
            pside_raw = str(row.get("positionSide", "")).upper()
            side: SideType = (
                "LONG"
                if (pside_raw == "LONG" or (pside_raw not in ("LONG", "SHORT") and amt > 0))
                else "SHORT"
            )
            live_map[sym] = (side, abs(amt), float(row.get("entryPrice", 0.0)))

        now_ms = int(time.time() * 1000)
        synced: Dict[str, OpenPosition] = {}
        for sym in wanted:
            live = live_map.get(sym)
            if live is None:
                if sym in self.positions:
                    self.logger.info(f"[{sym}] Position absent on exchange -> resetting runtime to default")
                continue
            live_side, live_qty, live_entry = live
            cached = self.positions.get(sym)
            if cached is not None and cached.side == live_side:
                entry_px = live_entry if live_entry > 0.0 else cached.entry_price
                sl_px = cached.stop_loss
                if sl_px is None and fallback_sl_fn is not None and entry_px > 0.0:
                    sl_px = fallback_sl_fn(sym, live_side, entry_px)
                synced[sym] = OpenPosition(
                    symbol=sym,
                    side=live_side,
                    qty=live_qty,
                    entry_price=entry_px,
                    entry_ts_ms=cached.entry_ts_ms,
                    stop_loss=sl_px,
                    take_profit=cached.take_profit,
                    margin_used_usd=0.0,
                    entry_fee_usd=cached.entry_fee_usd,
                    entry_atr=cached.entry_atr,
                    mfe_price=cached.mfe_price,
                    mfe_pct=cached.mfe_pct,
                    mfe_usd=cached.mfe_usd,
                    mae_price=cached.mae_price,
                    mae_pct=cached.mae_pct,
                    mae_usd=cached.mae_usd,
                    accrued_funding_usd=cached.accrued_funding_usd,
                    trail_armed=cached.trail_armed,
                    trail_stage=cached.trail_stage,
                    trail_stage_name=cached.trail_stage_name,
                    trail_stop_price=cached.trail_stop_price,
                    trail_step_atr=cached.trail_step_atr,
                    ratchet_triggers_count=cached.ratchet_triggers_count,
                    trail_state_blob=dict(cached.trail_state_blob),
                )
            else:
                sl_px = fallback_sl_fn(sym, live_side, live_entry) if (fallback_sl_fn and live_entry > 0.0) else None
                synced[sym] = OpenPosition(
                    symbol=sym,
                    side=live_side,
                    qty=live_qty,
                    entry_price=live_entry,
                    entry_ts_ms=now_ms,
                    stop_loss=sl_px,
                    take_profit=None,
                    margin_used_usd=0.0,
                    entry_fee_usd=0.0,
                    mfe_price=live_entry,
                    mae_price=live_entry,
                )
                self.logger.info(
                    f"[{sym}] Adopted live exchange position: {live_side} qty={live_qty} entry={live_entry} virtual_SL={sl_px}"
                )

        self.positions = synced
        self._persist_all(wanted)
        self.logger.info(f"Runtime restored & synced with exchange: {len(self.positions)} open positions")
        return len(self.positions)

    def reconcile_positions(self, symbols: Sequence[str], fallback_sl_fn: Optional[FallbackSlFn] = None) -> int:
        return self.restore_and_sync(symbols, fallback_sl_fn=fallback_sl_fn)

    def _persist_symbol(self, symbol: str) -> None:
        if self.runtime_store is not None:
            self.runtime_store.save_symbol_position(self.slot_id, symbol, self.positions.get(symbol))
            self.runtime_store.save_slot_meta(
                self.slot_id, self.start_balance_usd, self.realized_balance_usd, self._last_funding_bucket
            )

    def _persist_all(self, symbols: Sequence[str]) -> None:
        if self.runtime_store is not None:
            self.runtime_store.sync_slot(
                slot_id=self.slot_id,
                symbols=symbols,
                positions=self.positions,
                start_balance_usd=self.start_balance_usd,
                realized_balance_usd=self.realized_balance_usd,
                last_funding_bucket=self._last_funding_bucket,
            )

    def apply_funding(self, symbol: str, funding_rate: float, mark_price: Optional[float] = None) -> float:
        sym = symbol.upper().strip()
        pos = self.positions.get(sym)
        if pos is None or funding_rate == 0.0:
            return 0.0
        px = float(mark_price) if (mark_price and mark_price > 0.0) else self.last_prices.get(sym, pos.entry_price)
        notional = pos.qty * px
        cashflow = (-notional * funding_rate) if pos.side == "LONG" else (notional * funding_rate)
        self.realized_balance_usd += cashflow
        pos.accrued_funding_usd += cashflow
        self._persist_symbol(sym)
        mode_tag = "DRY_RUN" if self.cfg.dry_run else "LIVE"
        self.audit.log_funding(mode_tag, sym, pos.side, funding_rate, notional, cashflow, pos.accrued_funding_usd, self.realized_balance_usd)
        if self.analytics is not None:
            self.analytics.record_funding(sym, cashflow, self.get_equity_usd())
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

    def _calc_unrealized(self) -> float:
        unr = 0.0
        for sym, pos in self.positions.items():
            px = self.last_prices.get(sym, pos.entry_price)
            unr += ((px - pos.entry_price) * pos.qty) if pos.side == "LONG" else ((pos.entry_price - px) * pos.qty)
        return unr

    def get_equity_usd(self) -> float:
        return max(0.0, self.realized_balance_usd + self._calc_unrealized())

    def get_free_margin_usd(self) -> float:
        return self.get_equity_usd()

    def submit_close_market(self, symbol: str, reason: str = "OPPOSITE_SIGNAL") -> bool:
        return self._close_market_internal(symbol, reason=reason, now_ms=None) is not None

    def _close_market_internal(
        self, symbol: str, reason: str, now_ms: Optional[int]
    ) -> Optional[ClosedTrade]:
        sym = symbol.upper()
        pos = self.positions.get(sym)
        if pos is None:
            return None
        eq_before = self.get_equity_usd()
        close_side = "SELL" if pos.side == "LONG" else "BUY"
        ts_ms = int(now_ms) if now_ms is not None else int(time.time() * 1000)
        mode_tag = "DRY_RUN" if self.cfg.dry_run else "LIVE"

        if self.cfg.dry_run:
            exit_px = self.last_prices.get(sym, pos.entry_price)
        else:
            resp = self.rest.place_hedge_market_order(sym, close_side, pos.side, pos.qty)
            exit_px = float(resp.get("avgPrice") or self.last_prices.get(sym, pos.entry_price))
            if exit_px <= 0.0:
                exit_px = self.last_prices.get(sym, pos.entry_price)

        pos.update_price_extremes(exit_px)
        del self.positions[sym]
        self._dirty_extrema_symbols.discard(sym)
        detail = self._pending_exit_details.pop(sym, None)

        gross = ((exit_px - pos.entry_price) * pos.qty) if pos.side == "LONG" else ((pos.entry_price - exit_px) * pos.qty)
        exit_fee = (exit_px * pos.qty) * self.cfg.taker_fee_rate
        self.realized_balance_usd += gross - exit_fee
        net = gross - pos.entry_fee_usd - exit_fee
        self._persist_symbol(sym)

        trade = ClosedTrade(
            symbol=sym,
            side=pos.side,
            qty=pos.qty,
            entry_price=pos.entry_price,
            exit_price=exit_px,
            entry_ts_ms=pos.entry_ts_ms,
            exit_ts_ms=ts_ms,
            stop_loss=pos.stop_loss,
            take_profit=pos.take_profit,
            gross_pnl_usd=gross,
            fees_usd=pos.entry_fee_usd + exit_fee,
            net_pnl_usd=net,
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
            self.analytics.record_closed_trade(trade, current_equity_usd=eq_after)
        self.audit.log_exit(mode_tag, trade, eq_before, eq_after, self.realized_balance_usd)
        if self.on_trade_event is not None:
            hold_h = max(0.0, (ts_ms - pos.entry_ts_ms) / 3_600_000.0)
            notional = max(1e-9, pos.qty * pos.entry_price)
            net_tot = net + pos.accrued_funding_usd
            net_pct = (net_tot / notional) * 100.0
            self.on_trade_event(
                f"📤 <b>CLOSE {sym} {pos.side}</b> (<code>{reason}</code>)\n"
                f"Вход: <code>{pos.entry_price:.6g}</code> → Выход: <code>{exit_px:.6g}</code> | Hold: <code>{hold_h:.1f}h</code>\n"
                f"Net PnL: <b>${net_tot:+.2f}</b> (<code>{net_pct:+.2f}%</code> от ТВХ) | Equity: <code>${eq_after:,.2f}</code>\n"
                f"Peak: <code>+{pos.mfe_pct:.2f}%</code> (<code>+${pos.mfe_usd:.2f}</code>) | DD: <code>-{pos.mae_pct:.2f}%</code> | Курки: <code>{pos.ratchet_triggers_count}</code>"
            )
        return trade

    def submit_market_with_bracket(self, plan: OrderPlan) -> bool:
        sym = plan.symbol.upper()
        if sym in self.positions:
            return False
        order_side = "BUY" if plan.side == "LONG" else "SELL"
        sl_rounded = self.spec_manager.round_price(sym, plan.stop_loss) if plan.stop_loss is not None else None
        tp_rounded = self.spec_manager.round_price(sym, plan.take_profit) if plan.take_profit is not None else None
        mode_tag = "DRY_RUN" if self.cfg.dry_run else "LIVE"

        if self.cfg.dry_run:
            fill_px = self.last_prices.get(sym, plan.entry_ref_price)
            fill_qty = plan.qty
        else:
            resp = self.rest.place_hedge_market_order(sym, order_side, plan.side, plan.qty)
            fill_qty = float(resp.get("executedQty") or plan.qty)
            fill_px = float(resp.get("avgPrice") or plan.entry_ref_price) or plan.entry_ref_price

        entry_fee = (fill_qty * fill_px) * self.cfg.taker_fee_rate
        self.realized_balance_usd -= entry_fee
        pos = OpenPosition(
            symbol=sym,
            side=plan.side,
            qty=fill_qty,
            entry_price=fill_px,
            entry_ts_ms=plan.signal_ts_ms,
            stop_loss=sl_rounded,
            take_profit=tp_rounded,
            margin_used_usd=0.0,
            entry_fee_usd=entry_fee,
            entry_atr=plan.entry_atr,
            mfe_price=fill_px,
            mae_price=fill_px,
        )
        self.positions[sym] = pos
        self._persist_symbol(sym)
        eq_now = self.get_equity_usd()
        port_risk_pct = (
            (sum(p.open_risk_usd() for p in self.positions.values()) / eq_now) * 100.0 if eq_now > 0.0 else 0.0
        )
        if self.analytics is not None:
            self.analytics.update_open_positions(self.positions, self.last_prices, eq_now)
            self.analytics.flush()
        self.audit.log_entry(
            mode=mode_tag,
            plan=plan,
            fill_px=fill_px,
            fill_qty=fill_qty,
            entry_fee_usd=entry_fee,
            equity_usd=eq_now,
            open_count=len(self.positions),
            max_open=self.max_open_positions,
            portfolio_open_risk_pct=port_risk_pct,
        )
        if self.on_trade_event is not None:
            sl_pct = (abs(fill_px - sl_rounded) / fill_px * 100.0) if (sl_rounded and fill_px > 0) else 0.0
            risk_usd = pos.open_risk_usd()
            sz_mode = (plan.sizing_meta or {}).get("mode", "?")
            self.on_trade_event(
                f"📥 <b>OPEN {sym} {plan.side}</b>\n"
                f"Qty: <code>{fill_qty}</code> @ <code>{fill_px:.6g}</code> (Notional: <code>${fill_qty * fill_px:.2f}</code> | Mode: <code>{sz_mode}</code>)\n"
                f"Virtual SL: <code>{sl_rounded}</code> (<code>{sl_pct:.2f}%</code> / Risk: <code>${risk_usd:.2f}</code>)"
            )
        return True
