# Path: MarioBot/ANALYTICS/position_telemetry.py
# Role: Форматирование подробной пер-монетной и пер-позиционной аналитики (MFE, MAE, курки храповика, Net% от ТВХ, причины выхода)

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional

from MarioBot.CORE.models import OpenPosition


def describe_trail_progress(
    pos: OpenPosition,
    current_px: float,
    trailing_engine: Optional[Any] = None,
) -> str:
    """Формирует живой статус и прогресс ступеней трейлинг-храповика (текущая ступень, lock%, запас, курки, цель след. ступени)."""
    px = current_px if current_px > 0.0 else pos.entry_price
    move_pct = (
        ((px - pos.entry_price) / pos.entry_price) * 100.0
        if pos.side == "LONG"
        else ((pos.entry_price - px) / pos.entry_price) * 100.0
    ) if pos.entry_price > 0.0 else 0.0
    peak_pct = max(pos.mfe_pct, move_pct)

    stages = getattr(trailing_engine, "stages", None) or []
    total_st = len(stages)
    cadence = str(getattr(trailing_engine, "eval_cadence", "") or "")
    cad_lbl = "1H" if cadence == "1h_close" else ("4H" if cadence == "4h_close" else "tick")
    mode = str(getattr(trailing_engine, "mode", "") or "")

    if pos.trail_armed:
        st_idx = int(pos.trail_stage or 1)
        st_lbl = f"L{st_idx}/{total_st}" if total_st > 0 else f"L{st_idx}"
        step_s = f" {pos.trail_step_atr:.2g}×eATR" if pos.trail_step_atr is not None else ""
        if pos.trail_stop_price is not None and pos.entry_price > 0.0 and px > 0.0:
            lock_pct = (
                ((pos.trail_stop_price - pos.entry_price) / pos.entry_price) * 100.0
                if pos.side == "LONG"
                else ((pos.entry_price - pos.trail_stop_price) / pos.entry_price) * 100.0
            )
            cushion_pct = (
                ((px - pos.trail_stop_price) / px) * 100.0
                if pos.side == "LONG"
                else ((pos.trail_stop_price - px) / px) * 100.0
            )
            stop_part = f"@{pos.trail_stop_price:.6g} (lock {lock_pct:+.1f}%, запас {cushion_pct:.1f}%)"
        else:
            stop_part = "(MA)"
        nxt_part = ""
        if total_st > 0:
            if st_idx < total_st:
                nxt = stages[st_idx]
                p_req = f"+{nxt.min_activation_profit_ratio * 100.0:.0f}%" if nxt.min_activation_profit_ratio is not None else ""
                a_req = f"{nxt.activation_atr_mult:.0f}×eATR" if nxt.activation_atr_mult is not None else ""
                req = "/".join(x for x in (p_req, a_req) if x)
                nxt_part = f" | →L{st_idx + 1} при {req}" if req else ""
            else:
                nxt_part = " | MAX ступень"
        return f"{st_lbl}{step_s} {stop_part} | курки={pos.ratchet_triggers_count}{nxt_part}"

    # Не взведён: показываем либо готовность к взведению на ближайшем 1H/4H, либо дистанцию до L1
    if mode == "step_atr_ratchet" and total_st > 0:
        peak_ratio = peak_pct / 100.0
        peak_atr = (
            (peak_ratio * pos.entry_price) / pos.entry_atr
            if (pos.entry_atr is not None and pos.entry_atr > 0.0)
            else 0.0
        )
        reached = 0
        for idx, st in enumerate(stages, start=1):
            if trailing_engine._stage_reached(st, peak_atr, peak_ratio):
                reached = idx
        if reached > 0:
            st = stages[reached - 1]
            nxt_s = ""
            if reached < total_st and stages[reached].min_activation_profit_ratio is not None:
                nxt_s = f" | →L{reached + 1} +{stages[reached].min_activation_profit_ratio * 100.0:.0f}%"
            return f"⏳ ждёт {cad_lbl} → L{reached}/{total_st} ({st.trail_distance_atr_mult:.2g}×eATR){nxt_s}"
        st1 = stages[0]
        target_pct = (st1.min_activation_profit_ratio or 0.0) * 100.0
        left_pct = max(0.0, target_pct - move_pct)
        return f"WAIT→L1/{total_st} (+{target_pct:.1f}%) | осталось +{left_pct:.1f}%"

    if mode in ("ma_smoothed_drawdown", "ma_crossover") and trailing_engine is not None:
        ma_c = getattr(trailing_engine, "_ma_closer", None)
        act_pct = (getattr(ma_c, "activation_profit_ratio", 0.10)) * 100.0
        if peak_pct >= act_pct:
            return f"⏳ ждёт {cad_lbl} → MA-ARM"
        return f"WAIT→MA (+{act_pct:.0f}%) | осталось +{max(0.0, act_pct - move_pct):.1f}%"

    return "OFF"


def build_open_position_snapshot(
    pos: OpenPosition,
    current_px: float,
    now_ms: int,
    trailing_engine: Optional[Any] = None,
) -> Dict[str, Any]:
    """Формирует структурированный словарь телеметрии одной открытой позиции."""
    px = current_px if current_px > 0.0 else pos.entry_price
    notional = max(1e-9, pos.qty * pos.entry_price)
    upnl_usd = ((px - pos.entry_price) * pos.qty) if pos.side == "LONG" else ((pos.entry_price - px) * pos.qty)
    move_pct = (
        ((px - pos.entry_price) / pos.entry_price) * 100.0
        if pos.side == "LONG"
        else ((pos.entry_price - px) / pos.entry_price) * 100.0
    )
    net_float_usd = upnl_usd - pos.entry_fee_usd + pos.accrued_funding_usd
    net_float_pct = (net_float_usd / notional) * 100.0
    hold_h = max(0.0, (now_ms - pos.entry_ts_ms) / 3_600_000.0) if pos.entry_ts_ms > 0 else 0.0
    return {
        "symbol": pos.symbol,
        "side": pos.side,
        "qty": round(pos.qty, 6),
        "entry_price": round(pos.entry_price, 6),
        "current_price": round(px, 6),
        "notional_usd": round(notional, 2),
        "hold_hours": round(hold_h, 2),
        "unrealized_pnl_usd": round(upnl_usd, 4),
        "move_pct": round(move_pct, 2),
        "net_float_usd": round(net_float_usd, 4),
        "net_float_pct": round(net_float_pct, 2),
        "mfe_pct": round(pos.mfe_pct, 2),
        "mfe_usd": round(pos.mfe_usd, 2),
        "mae_pct": round(pos.mae_pct, 2),
        "mae_usd": round(pos.mae_usd, 2),
        "funding_usd": round(pos.accrued_funding_usd, 4),
        "stop_loss": pos.stop_loss,
        "trail_armed": pos.trail_armed,
        "trail_stage": pos.trail_stage,
        "trail_stage_name": pos.trail_stage_name,
        "trail_stop_price": pos.trail_stop_price,
        "trail_step_atr": pos.trail_step_atr,
        "ratchet_triggers_count": pos.ratchet_triggers_count,
        "trail_progress": describe_trail_progress(pos, px, trailing_engine),
        "open_risk_usd": round(pos.open_risk_usd(), 2),
    }


def format_summary_telemetry_blocks(state: Dict[str, Any]) -> List[str]:
    """Формирует текстовые блоки для summary_<slot>.txt: причины выходов, открытые позы, закрытые сделки и пер-монетная сводка."""
    lines: List[str] = []

    ex_map = state.get("exit_reasons") or {}
    if ex_map:
        parts = [f"{k}={v}" for k, v in sorted(ex_map.items(), key=lambda x: (-int(x[1]), str(x[0])))]
        lines.append(f"ExitReasons: {' | '.join(parts)}")

    open_det: Dict[str, Dict[str, Any]] = state.get("open_positions_detail") or {}
    if open_det:
        lines.append("")
        lines.append("=== OPEN POSITIONS (LIVE TELEMETRY) ===")
        for sym in sorted(open_det.keys()):
            d = open_det[sym]
            tr_s = d.get("trail_progress") or (
                f"ARMED[L{d.get('trail_stage', 0)}:{d.get('trail_stage_name') or '-'}]"
                if d.get("trail_armed")
                else "OFF"
            )
            sl_s = f"{d['stop_loss']:.6g}" if d.get("stop_loss") is not None else "-"
            lines.append(
                f"{sym:12s} {d['side']:5s} | not=${d['notional_usd']:6.1f} | in={d['entry_price']:.6g} now={d['current_price']:.6g} "
                f"| age={d['hold_hours']:.1f}h ({d['hold_hours']/24.0:.1f}d) "
                f"| uPnL=${d['unrealized_pnl_usd']:+.2f} ({d['move_pct']:+.2f}%) "
                f"| Peak=+{d['mfe_pct']:.2f}%(+${d['mfe_usd']:.2f}) DD=-{d['mae_pct']:.2f}%(-${d['mae_usd']:.2f}) "
                f"| Trail={tr_s} | SL={sl_s} | risk=${d['open_risk_usd']:.2f} | fund=${d['funding_usd']:+.3f}"
            )

    recent: List[Dict[str, Any]] = state.get("recent_trades") or []
    if recent:
        lines.append("")
        lines.append("=== CLOSED TRADES (PER-POSITION AUDIT) ===")
        for tr in recent[-25:]:
            lines.append(
                f"{tr['close_utc']} | {tr['symbol']:12s} {tr['side']:5s} | in={tr['entry_price']:.6g} -> out={tr['exit_price']:.6g} "
                f"| hold={tr['hold_hours']:.1f}h ({tr['hold_hours']/24.0:.1f}d) "
                f"| Peak=+{tr['mfe_pct']:.2f}%(+${tr['mfe_usd']:.2f}) DD=-{tr['mae_pct']:.2f}%(-${tr['mae_usd']:.2f}) "
                f"| Ratchets={tr['ratchet_triggers_count']}(L{tr['final_trail_stage']}) "
                f"| Net=${tr['net_total_usd']:+.2f} ({tr['net_pct_from_entry']:+.2f}% от ТВХ) "
                f"| Reason={tr['exit_reason']}"
            )

    per_coin: Dict[str, Dict[str, Any]] = state.get("per_coin") or {}
    active_coins = [
        (sym, c)
        for sym, c in sorted(per_coin.items())
        if int(c.get("trades", 0)) > 0 or c.get("active_side") is not None
    ]
    if active_coins:
        lines.append("")
        lines.append("=== PER-COIN SUMMARY ===")
        for sym, c in active_coins:
            st_s = f"OPEN({c['active_side']} ${c.get('unrealized_pnl_usd', 0.0):+.2f})" if c.get("active_side") else "FLAT"
            lines.append(
                f"{sym:12s} | tr={c['trades']:2d} WR={c['winrate_pct']:5.1f}% | Net=${c['net_pnl_usd']:+.2f} "
                f"Fund=${c.get('funding_usd', 0.0):+.2f} | BestMFE=+{c.get('max_mfe_pct', 0.0):.2f}% "
                f"WorstMAE=-{c.get('max_mae_pct', 0.0):.2f}% | Ratchets={c.get('ratchet_triggers_total', 0)} "
                f"| AvgHold={c.get('avg_hold_h', 0.0):.1f}h | {st_s}"
            )
    return lines


def format_status_positions_html(
    open_positions: Dict[str, OpenPosition],
    last_prices: Dict[str, float],
    now_ms: int | None = None,
    trailing_engine: Optional[Any] = None,
) -> List[str]:
    """Подробные строки открытых позиций для Telegram ℹ️ Status."""
    ts = int(now_ms) if now_ms is not None else int(time.time() * 1000)
    lines: List[str] = []
    for sym, pos in sorted(open_positions.items()):
        snap = build_open_position_snapshot(
            pos, float(last_prices.get(sym, pos.entry_price)), ts, trailing_engine=trailing_engine
        )
        sl_s = f"{pos.stop_loss:.6g}" if pos.stop_loss is not None else "—"
        tr_s = snap["trail_progress"]
        lines.append(
            f"• <b>{sym}</b> <code>{pos.side}</code> <code>${snap['notional_usd']:.0f}</code> "
            f"| <code>{pos.entry_price:.6g}→{snap['current_price']:.6g}</code> "
            f"| uPnL <b>${snap['unrealized_pnl_usd']:+.2f}</b> (<code>{snap['move_pct']:+.2f}%</code>)\n"
            f"  Peak <code>+{snap['mfe_pct']:.1f}%</code> (<code>+${snap['mfe_usd']:.2f}</code>) "
            f"| DD <code>-{snap['mae_pct']:.1f}%</code> | Age <code>{snap['hold_hours']:.1f}h</code> "
            f"| SL <code>{sl_s}</code>\n"
            f"  🎯 Trail: <code>{tr_s}</code>"
        )
    return lines


def format_coins_detail_html(state: Dict[str, Any]) -> str:
    """Форматирует HTML-карточку Telegram для кнопки '🪙 По монетам / Позы' (укладывается в 4096 символов)."""
    lines: List[str] = [
        f"🪙 <b>Детали по позициям и монетам</b> (<code>{state.get('mode', '?')}</code>)",
        f"ID: <code>{state.get('strategy_id', '?')}</code>",
        "━━━━━━━━━━━━━━━━━━",
    ]
    open_det: Dict[str, Dict[str, Any]] = state.get("open_positions_detail") or {}
    if open_det:
        lines.append("📌 <b>Открытые позиции:</b>")
        for sym in sorted(open_det.keys()):
            d = open_det[sym]
            tr_s = d.get("trail_progress") or (
                f"L{d.get('trail_stage', 0)}@{d['trail_stop_price']:.6g} (курки={d.get('ratchet_triggers_count', 0)})"
                if (d.get("trail_armed") and d.get("trail_stop_price") is not None)
                else ("MA-ARMED" if d.get("trail_armed") else "OFF")
            )
            lines.append(
                f"• <b>{sym}</b> <code>{d['side']}</code> (<code>${d['notional_usd']:.0f}</code>) | "
                f"<code>{d['entry_price']:.6g}→{d['current_price']:.6g}</code> | <code>{d['hold_hours']:.1f}h</code>\n"
                f"  uPnL: <b>${d['unrealized_pnl_usd']:+.2f}</b> (<code>{d['move_pct']:+.2f}%</code>) | "
                f"Peak: <code>+{d['mfe_pct']:.2f}%</code> (<code>+${d['mfe_usd']:.2f}</code>) | "
                f"MaxDD: <code>-{d['mae_pct']:.2f}%</code>\n"
                f"  🎯 Trail: <code>{tr_s}</code> | Fund: <code>${d['funding_usd']:+.2f}</code>"
            )
    else:
        lines.append("📌 Открытых позиций нет.")

    recent: List[Dict[str, Any]] = state.get("recent_trades") or []
    if recent:
        lines.append("")
        lines.append("🧾 <b>Последние закрытые сделки (до 10):</b>")
        for tr in reversed(recent[-10:]):
            is_legacy_arch = (
                float(tr.get("mfe_pct", 0.0)) == 0.0
                and float(tr.get("mae_pct", 0.0)) == 0.0
                and int(tr.get("ratchet_triggers_count", 0)) == 0
                and str(tr.get("exit_reason", "")) == "SIGNAL_EXIT"
            )
            tel_line = (
                "  <i>Peak/DD/Курки: архив до v3 (нет в старом CSV)</i>"
                if is_legacy_arch
                else (
                    f"  Peak: <code>+{tr['mfe_pct']:.2f}%</code> (<code>+${tr['mfe_usd']:.2f}</code>) | "
                    f"DD: <code>-{tr['mae_pct']:.2f}%</code> | Курки: <code>{tr['ratchet_triggers_count']}</code>"
                )
            )
            lines.append(
                f"• <b>{tr['symbol']}</b> <code>{tr['side']}</code> [<code>{tr['exit_reason']}</code>]\n"
                f"  <code>{tr['entry_price']:.6g}→{tr['exit_price']:.6g}</code> | <code>{tr['hold_hours']:.1f}h</code> | "
                f"Net: <b>${tr['net_total_usd']:+.2f}</b> (<code>{tr['net_pct_from_entry']:+.2f}%</code>)\n"
                f"{tel_line}"
            )
    else:
        lines.append("")
        lines.append("🧾 Закрытых сделок пока нет.")

    text = "\n".join(lines)
    if len(text) > 3950:
        text = text[:3940] + "\n…"
    return text
