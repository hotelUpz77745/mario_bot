# Path: MarioBacktest/ENGINE/sim_broker.py
# Role: 1-минутный симулятор брокера (рыночное исполнение, MFE/MAE, ProfitTrailingEngine, funding, SL раньше TP)

from __future__ import annotations

from typing import Dict, List, Optional
from MarioBot.CORE.EXECUTION.base_broker import ExecutionBroker
from MarioBot.CORE.models import ClosedTrade, ExitReasonType, OpenPosition, OrderPlan, SideType
from MarioBot.CORE.STRATEGY.profit_trailing_engine import ProfitTrailingEngine


class SimExecutionBroker(ExecutionBroker):
    """
    Симулирует портфельный счёт бэктеста на минутном потоке (1m OHLC):
    1. Заявки на закрытие и новые входы исполняются по Open следующей 1m-свечи.
    2. При активных SL/TP/ProfitTrail внутри каждой 1m-свечи SL проверяется ПЕРВЫМ, ProfitTrail — ВТОРЫМ, TP — ТРЕТЬИМ.
    3. При leverage=None работает строго без плеча в расчётах (100% паритет с PROD и PAPER).
    """

    def __init__(
        self,
        start_balance_usd: float,
        leverage: Optional[int],
        taker_fee_rate: float,
        maker_fee_rate: float,
        slippage_rate: float,
        tp_slippage_rate: float,
    ):
        self.balance_usd: float = float(start_balance_usd)
        self.leverage: Optional[int] = int(leverage) if leverage is not None else None
        self.taker_fee_rate: float = float(taker_fee_rate)
        self.maker_fee_rate: float = float(maker_fee_rate)
        self.slippage_rate: float = float(slippage_rate)
        self.tp_slippage_rate: float = float(tp_slippage_rate)

        self.positions: Dict[str, OpenPosition] = {}
        self.pending_closes: Dict[str, ExitReasonType] = {}
        self.pending_exit_details: Dict[str, str] = {}
        self.pending_orders: Dict[str, OrderPlan] = {}
        self.pending_scale_ins: Dict[str, OrderPlan] = {}
        self.last_close_prices: Dict[str, float] = {}
        self.last_price_ts_ms: Dict[str, int] = {}
        self.closed_trades: List[ClosedTrade] = []
        self.total_funding_usd: float = 0.0

        self._trailing_engine: Optional[ProfitTrailingEngine] = None
        self._symbol_atr: Dict[str, float] = {}

    def set_pending_exit_detail(self, symbol: str, detail: str) -> None:
        self.pending_exit_details[symbol.upper().strip()] = str(detail)

    def configure_profit_trailing(self, engine: Optional[ProfitTrailingEngine]) -> None:
        """Подключает единый ProfitTrailingEngine для 1m-внутрисвечной / суб-часовой MA оценки."""
        self._trailing_engine = engine

    def configure_intrabar_profit_trail(self, activation_atr_mult: float, distance_atr_mult: float) -> None:
        """Обратная совместимость: включает легаси 1m внутрисвечной профит-трейлинг."""
        self._trailing_engine = ProfitTrailingEngine(
            {
                "mode": "legacy_atr_trail",
                "eval_cadence": "intrabar_tick",
                "atr_anchor_mode": "current_atr",
                "activation_atr_mult": float(activation_atr_mult),
                "distance_atr_mult": float(distance_atr_mult),
            }
        )

    def update_symbol_atr(self, symbol: str, atr: Optional[float]) -> None:
        if atr is not None and atr > 0.0:
            self._symbol_atr[symbol] = float(atr)

    def is_intrabar_trail_relevant(self, pos: OpenPosition, bar_high: float, bar_low: float) -> bool:
        """True, если внутри 4H-блока нужно прогнать 1m-свечи для ProfitTrailingEngine."""
        eng = self._trailing_engine
        if eng is None or not eng.enabled:
            return False
        if eng.is_ma_mode:
            return True
        if pos.trail_armed:
            return True
        atr = eng._resolve_ref_atr(pos, self._symbol_atr.get(pos.symbol))
        if atr is None or atr <= 0.0:
            return False
        if eng.mode == "legacy_atr_trail" and eng.legacy_act_mult is not None:
            act_dist = eng.legacy_act_mult * atr
            return (bar_high >= pos.entry_price + act_dist) if pos.side == "LONG" else (bar_low <= pos.entry_price - act_dist)
        if eng.mode == "step_atr_ratchet" and eng.stages:
            peak_px = bar_high if pos.side == "LONG" else bar_low
            move_abs = max(0.0, (peak_px - pos.entry_price) if pos.side == "LONG" else (pos.entry_price - peak_px))
            return eng._stage_reached(eng.stages[0], move_abs / atr, move_abs / max(1e-9, pos.entry_price))
        return False

    def has_open_position(self, symbol: str) -> bool:
        if symbol in self.pending_orders:
            return True
        return symbol in self.positions and symbol not in self.pending_closes

    def get_open_position(self, symbol: str) -> Optional[OpenPosition]:
        if symbol in self.positions and symbol not in self.pending_closes:
            return self.positions[symbol]
        return None

    def get_open_position_side(self, symbol: str) -> Optional[SideType]:
        if symbol in self.pending_orders:
            return self.pending_orders[symbol].side
        if symbol in self.positions and symbol not in self.pending_closes:
            return self.positions[symbol].side
        return None

    def open_positions_count(self) -> int:
        active = (set(self.positions.keys()) - set(self.pending_closes.keys())) | set(self.pending_orders.keys())
        return len(active)

    def get_all_open_positions(self) -> Dict[str, OpenPosition]:
        out: Dict[str, OpenPosition] = {
            sym: pos for sym, pos in self.positions.items() if sym not in self.pending_closes
        }
        # Учитываем отложенные ордера текущей 4H-свечи (как в LIVE/PAPER, где вход мгновенный) —
        # иначе PortfolioRiskGuard (max_same_side / max_portfolio_risk) пропустит несколько монет на одном баре!
        for sym, plan in self.pending_orders.items():
            if sym not in out:
                out[sym] = OpenPosition(
                    symbol=sym,
                    side=plan.side,
                    entry_price=plan.entry_ref_price,
                    qty=plan.qty,
                    stop_loss=plan.stop_loss,
                    take_profit=plan.take_profit,
                    entry_ts_ms=plan.signal_ts_ms,
                    margin_used_usd=0.0,
                    entry_fee_usd=0.0,
                    entry_atr=plan.entry_atr,
                )
        return out

    def apply_funding(self, symbol: str, ts_ms: int, funding_rate: float, mark_price: float) -> float:
        pos = self.positions.get(symbol)
        if pos is None or mark_price <= 0.0 or funding_rate == 0.0:
            return 0.0
        if pos.entry_ts_ms > ts_ms:
            return 0.0
        notional = pos.qty * mark_price
        cashflow = (-notional * funding_rate) if pos.side == "LONG" else (notional * funding_rate)
        self.balance_usd += cashflow
        pos.accrued_funding_usd += cashflow
        self.total_funding_usd += cashflow
        return cashflow

    def get_equity_usd(self) -> float:
        unrealized = 0.0
        for sym, pos in self.positions.items():
            px = self.last_close_prices.get(sym, pos.entry_price)
            if pos.side == "LONG":
                unrealized += (px - pos.entry_price) * pos.qty
            else:
                unrealized += (pos.entry_price - px) * pos.qty
        return self.balance_usd + unrealized

    def get_free_margin_usd(self) -> float:
        if self.leverage is None:
            return max(0.0, self.get_equity_usd())
        locked = sum(p.margin_used_usd for sym, p in self.positions.items() if sym not in self.pending_closes)
        pending_locked = sum(p.notional_usd / float(self.leverage) for p in self.pending_orders.values())
        return max(0.0, self.get_equity_usd() - locked - pending_locked)

    def submit_close_market(self, symbol: str, reason: str = "OPPOSITE_SIGNAL") -> bool:
        if symbol not in self.positions or symbol in self.pending_closes:
            return False
        self.pending_closes[symbol] = reason  # type: ignore[assignment]
        return True

    def submit_market_with_bracket(self, plan: OrderPlan) -> bool:
        if self.has_open_position(plan.symbol):
            return False
        self.pending_orders[plan.symbol] = plan
        return True

    def submit_scale_in_market(self, plan: OrderPlan) -> bool:
        pos = self.get_open_position(plan.symbol)
        if pos is None or pos.side != plan.side or plan.qty <= 0.0:
            return False
        self.pending_scale_ins[plan.symbol] = plan
        return True

    def fill_pending_closes_at_minute_open(self, symbol: str, ts_ms: int, open_price: float) -> None:
        if open_price <= 0.0:
            return
        close_reason = self.pending_closes.pop(symbol, None)
        if close_reason is not None and symbol in self.positions:
            pos = self.positions[symbol]
            exit_px = (
                open_price * (1.0 - self.slippage_rate)
                if pos.side == "LONG"
                else open_price * (1.0 + self.slippage_rate)
            )
            self._close_position(symbol, pos, exit_px, ts_ms, self.taker_fee_rate, close_reason)

    def fill_pending_entries_at_minute_open(self, symbol: str, ts_ms: int, open_price: float) -> None:
        if open_price <= 0.0:
            return
        self.last_close_prices[symbol] = float(open_price)
        self.last_price_ts_ms[symbol] = int(ts_ms)
        plan = self.pending_orders.pop(symbol, None)
        if plan is not None and symbol not in self.positions:
            self._execute_open_plan(plan, ts_ms, open_price)
        scale_plan = self.pending_scale_ins.pop(symbol, None)
        if scale_plan is not None and symbol in self.positions:
            self._execute_scale_in(scale_plan, open_price)

    def fill_pending_at_minute_open(self, symbol: str, ts_ms: int, open_price: float) -> None:
        if open_price <= 0.0:
            return
        self.last_close_prices[symbol] = float(open_price)
        self.last_price_ts_ms[symbol] = int(ts_ms)
        self.fill_pending_closes_at_minute_open(symbol, ts_ms, open_price)

        plan = self.pending_orders.pop(symbol, None)
        if plan is not None and symbol not in self.positions:
            self._execute_open_plan(plan, ts_ms, open_price)

        scale_plan = self.pending_scale_ins.pop(symbol, None)
        if scale_plan is not None and symbol in self.positions:
            self._execute_scale_in(scale_plan, open_price)

    def _execute_open_plan(self, plan: OrderPlan, ts_ms: int, open_price: float) -> None:
        if plan.side == "LONG":
            fill_price = open_price * (1.0 + self.slippage_rate)
            if plan.stop_loss is not None and fill_price <= plan.stop_loss:
                return
        else:
            fill_price = open_price * (1.0 - self.slippage_rate)
            if plan.stop_loss is not None and fill_price >= plan.stop_loss:
                return

        notional = plan.qty * fill_price
        margin = (notional / float(self.leverage)) if self.leverage is not None else 0.0
        entry_fee = notional * self.taker_fee_rate
        if self.leverage is not None and (margin + entry_fee > self.get_free_margin_usd()):
            return
        if self.get_equity_usd() <= 0.0:
            return

        self.balance_usd -= entry_fee
        self.positions[plan.symbol] = OpenPosition(
            symbol=plan.symbol,
            side=plan.side,
            qty=plan.qty,
            entry_price=fill_price,
            entry_ts_ms=ts_ms,
            stop_loss=plan.stop_loss,
            take_profit=plan.take_profit,
            margin_used_usd=margin,
            entry_fee_usd=entry_fee,
            entry_atr=plan.entry_atr,
            mfe_price=fill_price,
            mae_price=fill_price,
        )

    def _execute_scale_in(self, plan: OrderPlan, open_price: float) -> None:
        pos = self.positions.get(plan.symbol)
        if pos is None or pos.side != plan.side:
            return
        fill_price = (
            open_price * (1.0 + self.slippage_rate)
            if pos.side == "LONG"
            else open_price * (1.0 - self.slippage_rate)
        )
        add_notional = plan.qty * fill_price
        add_margin = (add_notional / float(self.leverage)) if self.leverage is not None else 0.0
        add_fee = add_notional * self.taker_fee_rate
        if self.leverage is not None and (add_margin + add_fee > self.get_free_margin_usd()):
            return

        self.balance_usd -= add_fee
        tot_qty = pos.qty + plan.qty
        pos.entry_price = ((pos.qty * pos.entry_price) + (plan.qty * fill_price)) / tot_qty
        pos.qty = tot_qty
        pos.margin_used_usd += add_margin
        pos.entry_fee_usd += add_fee

    def process_1m_bar(self, symbol: str, ts_ms: int, o: float, h: float, l: float, c: float) -> None:
        self.last_close_prices[symbol] = c
        self.last_price_ts_ms[symbol] = int(ts_ms) + 60_000
        pos = self.positions.get(symbol)
        if pos is None:
            return

        if pos.side == "LONG":
            if pos.stop_loss is not None and l <= pos.stop_loss:
                pos.update_price_extremes(l)
                raw_exit = min(o, pos.stop_loss)
                exit_price = raw_exit * (1.0 - self.slippage_rate)
                self._close_position(symbol, pos, exit_price, ts_ms, self.taker_fee_rate, "STOP_LOSS")
                return
            if self._check_intrabar_profit_trail(symbol, pos, ts_ms, o, h, l, c):
                return
            pos.update_price_extremes(h)
            pos.update_price_extremes(l)
            if pos.take_profit is not None and h >= pos.take_profit:
                raw_exit = max(o, pos.take_profit)
                exit_price = raw_exit * (1.0 - self.tp_slippage_rate)
                self._close_position(symbol, pos, exit_price, ts_ms, self.maker_fee_rate, "TAKE_PROFIT")
                return
        else:
            if pos.stop_loss is not None and h >= pos.stop_loss:
                pos.update_price_extremes(h)
                raw_exit = max(o, pos.stop_loss)
                exit_price = raw_exit * (1.0 + self.slippage_rate)
                self._close_position(symbol, pos, exit_price, ts_ms, self.taker_fee_rate, "STOP_LOSS")
                return
            if self._check_intrabar_profit_trail(symbol, pos, ts_ms, o, h, l, c):
                return
            pos.update_price_extremes(l)
            pos.update_price_extremes(h)
            if pos.take_profit is not None and l <= pos.take_profit:
                raw_exit = min(o, pos.take_profit)
                exit_price = raw_exit * (1.0 + self.tp_slippage_rate)
                self._close_position(symbol, pos, exit_price, ts_ms, self.maker_fee_rate, "TAKE_PROFIT")
                return

    def _check_intrabar_profit_trail(
        self, symbol: str, pos: OpenPosition, ts_ms: int, o: float, h: float, l: float, c: float
    ) -> bool:
        eng = self._trailing_engine
        if eng is None or not eng.enabled:
            return False
        dec = eng.evaluate_bar(
            pos=pos,
            bar_open=o,
            bar_high=h,
            bar_low=l,
            bar_close=c,
            bar_close_ts_ms=ts_ms + 60_000,
            current_atr=self._symbol_atr.get(symbol),
            is_intrabar_1m=True,
        )
        if dec.should_exit and dec.exit_reason is not None:
            raw_exit = dec.exit_price_hint if dec.exit_price_hint is not None else c
            exit_px = (
                raw_exit * (1.0 - self.slippage_rate)
                if pos.side == "LONG"
                else raw_exit * (1.0 + self.slippage_rate)
            )
            self.pending_exit_details[symbol] = dec.detail
            self._close_position(symbol, pos, exit_px, ts_ms, self.taker_fee_rate, dec.exit_reason)
            return True
        return False

    def force_close_all(self, ts_ms: int) -> None:
        for sym in list(self.positions.keys()):
            pos = self.positions[sym]
            px = self.last_close_prices.get(sym, pos.entry_price)
            exit_px = px * (1.0 - self.slippage_rate) if pos.side == "LONG" else px * (1.0 + self.slippage_rate)
            self._close_position(sym, pos, exit_px, ts_ms, self.taker_fee_rate, "END_OF_SIM")

    def _close_position(
        self,
        symbol: str,
        pos: OpenPosition,
        exit_price: float,
        exit_ts_ms: int,
        exit_fee_rate: float,
        reason: ExitReasonType,
    ) -> None:
        del self.positions[symbol]
        detail = self.pending_exit_details.pop(symbol, None)
        if pos.side == "LONG":
            gross_pnl = (exit_price - pos.entry_price) * pos.qty
        else:
            gross_pnl = (pos.entry_price - exit_price) * pos.qty

        exit_fee = (exit_price * pos.qty) * exit_fee_rate
        self.balance_usd += gross_pnl - exit_fee
        total_fees = pos.entry_fee_usd + exit_fee
        net_pnl = gross_pnl - total_fees

        self.closed_trades.append(
            ClosedTrade(
                symbol=symbol,
                side=pos.side,
                qty=pos.qty,
                entry_price=pos.entry_price,
                exit_price=exit_price,
                entry_ts_ms=pos.entry_ts_ms,
                exit_ts_ms=exit_ts_ms,
                stop_loss=pos.stop_loss,
                take_profit=pos.take_profit,
                gross_pnl_usd=gross_pnl,
                fees_usd=total_fees,
                net_pnl_usd=net_pnl,
                exit_reason=reason,
                margin_used_usd=pos.margin_used_usd,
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
        )
