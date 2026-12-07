# Path: MarioBot/CORE/SERVICES/audit_logger.py
# Role: Подробное структурированное аудит-логирование сигналов, входов, храповика, 4H-статуса, фандинга и выходов

from __future__ import annotations

from typing import Any, Dict, Optional

from MarioBot.c_log import UnifiedLogger
from MarioBot.CORE.models import ClosedTrade, OpenPosition, OrderPlan
from MarioBot.CORE.STRATEGY.profit_trailing_engine import TrailEventInfo


class MarioAuditLogger:
    """
    Выделенный сервис «мониторинга истины» (SRP):
    - пишет информативные ключевые метрики сигнала, входов, 4H-жизни позиций, курков храповика,
      начисления фандинга и полного вскрытия выхода;
    - при MARIO_BACKTEST=1 полностью бесшумен (через UnifiedLogger).
    """

    def __init__(self, scope: str = "MarioAudit"):
        self.logger = UnifiedLogger(scope)

    def log_market_sentinel(
        self,
        benchmark_symbol: str,
        close_px: float,
        regime: str,
        ret_pct: float,
        ema_val: Optional[float],
        adx_val: Optional[float],
        long_mult: float,
        short_mult: float,
    ) -> None:
        ema_s = f"{ema_val:.2f}" if ema_val is not None else "n/a"
        adx_s = f"{adx_val:.1f}" if adx_val is not None else "n/a"
        self.logger.info(
            f"[MARKET_SENTINEL] {benchmark_symbol} close={close_px:.4f} | regime={regime} "
            f"ret={ret_pct:+.2f}% EMA={ema_s} ADX={adx_s} | mults: LONG={long_mult:.2f} SHORT={short_mult:.2f}"
        )

    def log_signal_scan(
        self,
        symbol: str,
        close_px: float,
        metrics: Dict[str, Any],
        raw_side: Optional[str],
        skip_reason: Optional[str] = None,
    ) -> None:
        gmm_st = metrics.get("gmm_state", "?")
        edge = float(metrics.get("net_score", 0.0))
        pers = float(metrics.get("persistence", 0.0))
        er = metrics.get("er")
        er_s = f"{float(er):.3f}" if er is not None else "n/a"
        atr = metrics.get("atr")
        atr_pct = metrics.get("atr_pct")
        atr_s = f"{float(atr):.6g}({float(atr_pct):.2f}%)" if (atr is not None and atr_pct is not None) else "n/a"
        ret20 = metrics.get("ret_20d_pct")
        ret_s = f"{float(ret20):+.2f}%" if ret20 is not None else "n/a"
        thr = metrics.get("gmm_thresh")
        thr_s = f"+{thr[0]*100:.1f}%/-{thr[1]*100:.1f}%" if isinstance(thr, (list, tuple)) and len(thr) == 2 else "fixed"
        verdict = f"PASS side={raw_side}" if (raw_side and not skip_reason) else f"SKIP({skip_reason or 'NO_SIGNAL'})"
        self.logger.info(
            f"[SIGNAL_SCAN] {symbol} close={close_px:.6g} | GMM={gmm_st}(ret20={ret_s}, thr={thr_s}) "
            f"| edge={edge:+.3f} P[s,s]={pers:.3f} ER={er_s} ATR={atr_s} -> {verdict}"
        )

    def log_signal_reject(
        self,
        symbol: str,
        side: str,
        stage: str,
        reason: str,
        detail: str = "",
    ) -> None:
        extra = f" | {detail}" if detail else ""
        self.logger.info(f"[SIGNAL_REJECT] {symbol} {side} | filter={stage} reason={reason}{extra}")

    def log_entry(
        self,
        mode: str,
        plan: OrderPlan,
        fill_px: float,
        fill_qty: float,
        entry_fee_usd: float,
        equity_usd: float,
        open_count: int,
        max_open: Optional[int],
        portfolio_open_risk_pct: float,
    ) -> None:
        notional = fill_qty * fill_px
        exp_pct = (notional / equity_usd * 100.0) if equity_usd > 0.0 else 0.0
        slip_bps = ((abs(fill_px - plan.entry_ref_price) / plan.entry_ref_price) * 10_000.0) if plan.entry_ref_price > 0 else 0.0
        sl_s = f"{plan.stop_loss:.6g}" if plan.stop_loss is not None else "None"
        sl_dist_pct = (abs(fill_px - plan.stop_loss) / fill_px * 100.0) if (plan.stop_loss and fill_px > 0) else 0.0
        sl_dist_atr = (abs(fill_px - plan.stop_loss) / plan.entry_atr) if (plan.stop_loss and plan.entry_atr and plan.entry_atr > 0) else 0.0
        risk_usd = (abs(fill_px - plan.stop_loss) * fill_qty) if plan.stop_loss is not None else 0.0
        risk_pct = (risk_usd / equity_usd * 100.0) if equity_usd > 0.0 else 0.0
        atr_s = (
            f"{plan.entry_atr:.6g}({(plan.entry_atr / fill_px) * 100.0:.2f}%)"
            if (plan.entry_atr is not None and fill_px > 0)
            else "n/a"
        )
        sz = plan.sizing_meta or {}
        sz_line = (
            f"mode={sz.get('mode', '?')} base=${float(sz.get('base_notional_usd', notional)):.2f} "
            f"mults[conf={float(sz.get('conf_mult', 1.0)):.2f} vol={sz.get('vol_mult_str', '1.00')} "
            f"btc={float(sz.get('btc_mult', 1.0)):.2f} fund={float(sz.get('fund_mult', 1.0)):.2f} "
            f"tot={float(sz.get('total_mult', 1.0)):.2f}]"
        )
        sm = plan.signal_metrics or {}
        sig_line = (
            f"GMM={sm.get('gmm_state', '?')} edge={float(sm.get('net_score', 0.0)):+.3f} "
            f"P[s,s]={float(sm.get('persistence', 0.0)):.3f} ER={sm.get('er_str', 'n/a')} "
            f"BTC={sm.get('btc_regime', '?')}"
        )
        self.logger.info(
            f"[ENTRY][{mode}] {plan.symbol} {plan.side} | qty={fill_qty} @ fill={fill_px:.6g} "
            f"(ref={plan.entry_ref_price:.6g} slip={slip_bps:.1f}bps) | not=${notional:.2f} ({exp_pct:.1f}% eq) "
            f"| eq=${equity_usd:.2f} | SL={sl_s} ({sl_dist_atr:.2f}*ATR / {sl_dist_pct:.2f}%) "
            f"| risk=${risk_usd:.2f} ({risk_pct:.2f}% eq) | fee=${entry_fee_usd:.4f} | eATR={atr_s} "
            f"| slots={open_count}/{max_open} portRisk={portfolio_open_risk_pct:.2f}% | {sz_line} | {sig_line}"
        )

    def log_trail_event(self, symbol: str, side: str, ev: TrailEventInfo) -> None:
        tag = "[TRAIL_ARM]" if ev.kind == "ARM" else "[TRAIL_RATCHET]"
        old_s = f"{ev.old_stop:.6g}" if ev.old_stop is not None else "None"
        new_s = f"{ev.new_stop:.6g}" if ev.new_stop is not None else "None"
        step_s = f"{ev.step_atr:.2f}*ATR" if ev.step_atr is not None else "MA"
        self.logger.info(
            f"{tag} {symbol} {side} | event={ev.kind} trigger#{ev.ratchet_count} "
            f"stage=L{ev.stage_idx}({ev.stage_name}) step={step_s} | stop: {old_s}->{new_s} "
            f"| locked={ev.locked_profit_pct:+.2f}% peak={ev.peak_profit_pct:+.2f}%"
        )

    def log_pos_heartbeat(
        self,
        pos: OpenPosition,
        close_px: float,
        now_ms: int,
        current_atr: Optional[float],
    ) -> None:
        age_h = max(0.0, (now_ms - pos.entry_ts_ms) / 3_600_000.0)
        move_pct = (
            ((close_px - pos.entry_price) / pos.entry_price) * 100.0
            if pos.side == "LONG"
            else ((pos.entry_price - close_px) / pos.entry_price) * 100.0
        )
        upnl = (
            (close_px - pos.entry_price) * pos.qty
            if pos.side == "LONG"
            else (pos.entry_price - close_px) * pos.qty
        )
        mv_eatr = (
            abs(close_px - pos.entry_price) / pos.entry_atr * (1.0 if move_pct >= 0 else -1.0)
            if (pos.entry_atr and pos.entry_atr > 0)
            else 0.0
        )
        mv_catr = (
            abs(close_px - pos.entry_price) / current_atr * (1.0 if move_pct >= 0 else -1.0)
            if (current_atr and current_atr > 0)
            else 0.0
        )
        if pos.trail_armed:
            ts_s = f"{pos.trail_stop_price:.6g}" if pos.trail_stop_price is not None else "MA"
            st_s = f"{pos.trail_step_atr:.2f}*ATR" if pos.trail_step_atr is not None else "MA"
            trail_s = f"ARMED[L{pos.trail_stage}:{pos.trail_stage_name} {st_s} stop={ts_s} ratchets={pos.ratchet_triggers_count}]"
        else:
            trail_s = "OFF"
        sl_s = f"{pos.stop_loss:.6g}" if pos.stop_loss is not None else "None"
        self.logger.info(
            f"[POS_4H_STATUS] {pos.symbol} {pos.side} | age={age_h:.1f}h ({age_h/24.0:.1f}d) "
            f"| in={pos.entry_price:.6g} now={close_px:.6g} | uPnL=${upnl:+.2f} ({move_pct:+.2f}%) "
            f"| move={mv_eatr:+.2f}*eATR ({mv_catr:+.2f}*cATR) | MFE=+{pos.mfe_pct:.2f}%(+${pos.mfe_usd:.2f}) "
            f"MAE=-{pos.mae_pct:.2f}%(-${pos.mae_usd:.2f}) | trail={trail_s} | SL={sl_s} "
            f"| openRisk=${pos.open_risk_usd():.2f} | fund=${pos.accrued_funding_usd:+.3f}"
        )

    def log_funding(
        self,
        mode: str,
        symbol: str,
        side: str,
        funding_rate: float,
        notional_usd: float,
        cashflow_usd: float,
        cum_trade_funding_usd: float,
        balance_usd: float,
    ) -> None:
        self.logger.info(
            f"[FUNDING][{mode}] {symbol} {side} | rate={funding_rate*100:+.4f}% not=${notional_usd:.2f} "
            f"| cashflow=${cashflow_usd:+.4f} | trade_fund=${cum_trade_funding_usd:+.4f} | bal=${balance_usd:.2f}"
        )

    def log_exit(
        self,
        mode: str,
        trade: ClosedTrade,
        equity_before: float,
        equity_after: float,
        realized_balance: float,
    ) -> None:
        hold_h = max(0.0, (trade.exit_ts_ms - trade.entry_ts_ms) / 3_600_000.0)
        notional = max(1e-9, trade.qty * trade.entry_price)
        net_with_fund = trade.net_pnl_usd + trade.funding_usd
        net_pct_entry = (net_with_fund / notional) * 100.0
        move_pct = (
            ((trade.exit_price - trade.entry_price) / trade.entry_price) * 100.0
            if trade.side == "LONG"
            else ((trade.entry_price - trade.exit_price) / trade.entry_price) * 100.0
        )
        giveback_pct = max(0.0, trade.mfe_pct - move_pct)
        giveback_usd = max(0.0, trade.mfe_usd - trade.gross_pnl_usd)
        det = f" ({trade.exit_detail})" if trade.exit_detail else ""
        self.logger.info(
            f"[EXIT][{mode}] {trade.symbol} {trade.side} | reason={trade.exit_reason}{det} "
            f"| in={trade.entry_price:.6g} -> out={trade.exit_price:.6g} | qty={trade.qty} not=${notional:.2f} "
            f"| hold={hold_h:.1f}h ({hold_h/24.0:.1f}d) | gross=${trade.gross_pnl_usd:+.2f} "
            f"fees=-${trade.fees_usd:.4f} fund=${trade.funding_usd:+.4f} "
            f"| NET=${net_with_fund:+.2f} ({net_pct_entry:+.2f}% от ТВХ, move={move_pct:+.2f}%) "
            f"| MFE=+{trade.mfe_pct:.2f}%(+${trade.mfe_usd:.2f}) MAE=-{trade.mae_pct:.2f}%(-${trade.mae_usd:.2f}) "
            f"giveback=-{giveback_pct:.2f}%(-${giveback_usd:.2f}) "
            f"| ratchets={trade.ratchet_triggers_count} stage=L{trade.final_trail_stage}({trade.final_trail_stage_name or '-'}) "
            f"| eq: ${equity_before:.2f}->${equity_after:.2f} (realized=${realized_balance:.2f})"
        )
