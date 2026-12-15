# Path: MarioBot/TG/router.py
# Role: Роутер Telegram-команд MarioBot / MarioPaper (идемпотентные Start/Stop/Status, Analytics 1-й стратегии, Logs)

from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime, timezone
from typing import Any, Optional

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, FSInputFile, Message

from MarioBot.ANALYTICS.plotter import MATPLOTLIB_AVAILABLE, generate_equity_curve
from MarioBot.ANALYTICS.position_telemetry import format_coins_detail_html, format_status_positions_html
from MarioBot.c_log import UnifiedLogger
from MarioBot.TG.keyboards import (
    get_analytics_inline_keyboard,
    get_logs_inline_keyboard,
    get_main_keyboard,
)
from MarioBot.TG.log_export_service import LogExportService


class MarioTelegramRouter:
    """
    Роутер панели управления Mario (Dumb Executor поверх MarioClusterRuntime):
    - Start / Stop / Status полностью идемпотентны;
    - Analytics строго по первой активной стратегии из active_strategies (runtime.slots[0]);
    - Logs — хвост 1000 строк, ZIP, ротации и Runtime Backup (.json).
    """

    def __init__(self, runtime: Any, log_service: LogExportService):
        self.runtime = runtime
        self.log_service = log_service
        self.logger = UnifiedLogger("TGMarioRouter")
        self.router = Router(name="mario_router")
        self._register_routes()

    def _register_routes(self) -> None:
        r = self.router
        r.message(Command("start"))(self.on_status)
        r.message(Command("help"))(self.on_status)
        r.message(Command("status"))(self.on_status)
        r.message(Command("analytics"))(self.on_analytics)
        r.message(Command("logs"))(self.on_logs)
        r.message(F.text == "▶️ Start")(self.on_start_trading)
        r.message(F.text == "⏸️ Stop")(self.on_stop_trading)
        r.message(F.text == "ℹ️ Status")(self.on_status)
        r.message(F.text == "📊 Analytics")(self.on_analytics)
        r.message(F.text == "📜 Logs")(self.on_logs)
        r.callback_query(F.data == "mario_an_chart")(self.cb_analytics_chart)
        r.callback_query(F.data == "mario_an_coins")(self.cb_analytics_coins)
        r.callback_query(F.data == "mario_an_refresh")(self.cb_analytics_refresh)
        r.callback_query(F.data == "mario_an_csv")(self.cb_analytics_csv)
        r.callback_query(F.data == "mario_an_txt")(self.cb_analytics_txt)
        r.callback_query(F.data == "mario_logs_tail")(self.cb_logs_tail)
        r.callback_query(F.data == "mario_logs_zip")(self.cb_logs_zip)
        r.callback_query(F.data == "mario_logs_all")(self.cb_logs_all)
        r.callback_query(F.data == "mario_logs_backup")(self.cb_logs_backup)

    def _primary_slot(self) -> Optional[Any]:
        return self.runtime.slots[0] if getattr(self.runtime, "slots", None) else None

    def format_status_text(self) -> str:
        rt = self.runtime
        mode = getattr(rt, "mode", "PROD")
        dry_run = bool(rt.app_cfg["binance_futures"]["dry_run"])
        mode_badge = f"PAPER" if mode == "PAPER" else ("PROD [DRY_RUN]" if dry_run else "PROD [LIVE HEDGE]")
        run_badge = "⏸️ Paused" if getattr(rt, "is_paused", False) else "▶️ Running"
        ipc_role = getattr(getattr(rt, "price_hub", None), "role", "UNKNOWN")
        ipc_syms = len(getattr(getattr(rt, "price_hub", None), "cluster_symbols", []))

        lines = [
            f"🍄 <b>Mario Control Panel</b> (<code>{mode_badge}</code>)",
            f"Статус торговли: <b>{run_badge}</b>",
            f"IPC Price Stream: <b>{ipc_role}</b> (<code>{ipc_syms}</code> символов)",
            f"Игровая лупа SL/TP: <code>{getattr(rt, 'game_loop_interval_sec', 0.1):.2f}s</code>",
        ]

        slot = self._primary_slot()
        armor = getattr(rt, "armor", None)
        if armor is not None and hasattr(armor, "format_status_lines"):
            lines.extend(armor.format_status_lines(slot))

        if slot is not None:
            cap = slot.passport.capital
            if cap.sizing_mode in ("risk_parity_atr", "reinvest_risk_parity_grid"):
                if cap.risk_parity_risk_equity_ratio is not None:
                    r_desc = f"{cap.risk_parity_risk_equity_ratio * 100.0:.2f}% eq"
                else:
                    r_desc = f"${float(cap.risk_parity_risk_per_trade_usd or 0.0):.0f}/tr"
                tag = cap.sizing_mode.upper()
                sfx = " × eq/base" if cap.sizing_mode == "reinvest_risk_parity_grid" else ""
                sz_desc = (
                    f"{tag} ({r_desc}, "
                    f"${float(cap.risk_parity_min_notional_usd or 0.0):.0f}..${float(cap.risk_parity_max_notional_usd or 0.0):.0f}{sfx})"
                )
            elif cap.sizing_mode == "reinvest":
                sz_desc = f"REINVEST ({(cap.reinvest_notional_equity_ratio or 0.0) * 100.0:.1f}% eq)"
            elif cap.sizing_mode == "fixed":
                sz_desc = f"FIXED (${float(cap.fixed_notional_usd or 0.0):.2f})"
            else:
                sz_desc = cap.sizing_mode.upper()

            eq = slot.broker.get_equity_usd()
            peak_eq = max(float(slot.analytics.state.get("peak_equity_usd", eq)), eq)
            open_pos = slot.broker.get_all_open_positions()
            last_px = getattr(slot.broker, "last_prices", {})
            lines.append("")
            lines.append(f"🎯 <b>Стратегия #1:</b> <code>{slot.slot_id}</code>")
            lines.append(f"Сайзинг: <code>{sz_desc}</code>")
            lines.append(
                f"Equity: <b>${eq:,.2f}</b> (Peak: <code>${peak_eq:,.2f}</code>) | "
                f"Открыто позиций: <b>{len(open_pos)}/{cap.max_open_positions}</b>"
            )
            orch = getattr(slot, "orchestrator", None)
            p_cl = getattr(orch, "portfolio_closer", None) if orch is not None else None
            if p_cl is not None and p_cl.cfg.enabled:
                wave_net = eq - p_cl.cycle_baseline_equity_usd
                lines.append(
                    f"📈 Port-MA (<code>{p_cl.cfg.mode}</code>): Wave <code>${wave_net:+.2f}</code> | "
                    f"Peak <code>${p_cl.peak_profit_usd:+.2f}</code> / Порог <code>+{p_cl.cfg.min_profit_equity_ratio*100:.1f}%</code>"
                )
            if open_pos:
                lines.append("")
                lines.append("📌 <b>Открытые позиции:</b>")
                t_eng = getattr(slot.orchestrator.signal_plugin, "trailing_engine", None)
                lines.extend(format_status_positions_html(open_pos, last_px, trailing_engine=t_eng))
        return "\n".join(lines)

    def format_primary_analytics_text(self) -> str:
        slot = self._primary_slot()
        if slot is None:
            return "⚠️ Активные стратегии не найдены."
        slot.analytics.update_open_positions(
            slot.broker.get_all_open_positions(),
            getattr(slot.broker, "last_prices", {}),
            slot.broker.get_equity_usd(),
        )
        st = slot.analytics.state
        open_cnt = int(st["open_longs"]) + int(st["open_shorts"])
        hold_min = st["hold_min_h"] if st["hold_min_h"] is not None else 0.0
        start_bal = float(st["start_balance_usd"])
        peak_eq = max(float(st["peak_equity_usd"]), float(st["current_equity_usd"]), start_bal)
        peak_roi = ((peak_eq - start_bal) / max(1e-9, start_bal)) * 100.0
        peak_realized = max(float(st.get("peak_realized_equity_usd", start_bal)), start_bal)
        peak_ts = st.get("peak_equity_ts_ms")
        peak_time_s = ""
        if peak_ts:
            pt_dt = datetime.fromtimestamp(float(peak_ts) / 1000.0, tz=timezone.utc)
            peak_time_s = f" @ {pt_dt.strftime('%m-%d %H:%M')} UTC"
        ex_map = st.get("exit_reasons") or {}
        ex_line = (
            "\nВыходы: " + " | ".join(f"<code>{k}={v}</code>" for k, v in sorted(ex_map.items()))
            if ex_map
            else ""
        )
        return (
            f"📊 <b>Аналитика стратегии #1</b> (<code>{st['mode']}</code>)\n"
            f"ID: <code>{st['strategy_id']}</code>\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"Старт: <code>${start_bal:,.2f}</code> → Equity: <b>${st['current_equity_usd']:,.2f}</b>\n"
            f"Net PnL: <b>${st['net_pnl_usd']:+,.2f}</b> (<b>{st['roi_pct']:+.2f}%</b>) "
            f"[Real: <code>${st['realized_pnl_usd']:+.2f}</code> | Float: <code>${st['unrealized_pnl_usd']:+.2f}</code>]\n"
            f"🏆 ATH | PeakEq: <code>${peak_eq:,.2f}</code> (<code>{peak_roi:+.2f}%</code>{peak_time_s})\n"
            f"🔒 Пик по закрытым: <code>${peak_realized:,.2f}</code> | Дно (MinEq): <code>${st['min_equity_usd']:,.2f}</code>\n"
            f"MaxDD: <code>{st['max_drawdown_pct']:.2f}%</code> (<code>${st['max_drawdown_usd']:,.2f}</code>)\n"
            f"Сделок: <b>{st['trades_total']}</b> | "
            f"WR: <b>{st['winrate_pct']:.1f}%</b> | PF: <b>{st['profit_factor']:.2f}</b>\n"
            f"Комиссии: <code>-${abs(st['total_fees_usd']):,.2f}</code> | Funding: <code>${st['total_funding_usd']:+,.2f}</code>\n"
            f"Удержание (ч): min <code>{hold_min}</code> / avg <code>{st['hold_avg_h']}</code> / max <code>{st['hold_max_h']}</code>\n"
            f"Ср. сделка: <code>${st['avg_trade_pnl_usd']:+.2f}</code> (<code>{st['avg_trade_roi_pct']:+.2f}%</code>)\n"
            f"Лучшая: <code>${st['best_trade_usd']:+.2f}</code> | Худшая: <code>${st['worst_trade_usd']:+.2f}</code>\n"
            f"Max TP%: <code>+{st['max_tp_move_pct']:.2f}%</code> | Max SL%: <code>-{st['max_sl_exec_pct']:.2f}%</code>\n"
            f"Открыто сейчас: <b>{open_cnt}</b> (<code>{st['open_longs']}L / {st['open_shorts']}S</code> | Risk: <code>{st['open_portfolio_risk_pct']:.2f}%</code>)"
            f"{ex_line}"
        )

    async def on_start_trading(self, message: Message) -> None:
        changed = self.runtime.start_trading(persist_app_cfg=True)
        if not changed:
            await message.answer(
                "ℹ️ Торговля уже запущена (<b>▶️ Running</b>).",
                reply_markup=get_main_keyboard(),
                parse_mode="HTML",
            )
            return
        await message.answer(
            "✅ <b>Торговля запущена!</b>\nСтатус: <b>▶️ Running</b> (<code>auto_start=true</code> сохранён).",
            reply_markup=get_main_keyboard(),
            parse_mode="HTML",
        )

    async def on_stop_trading(self, message: Message) -> None:
        changed = self.runtime.stop_trading(persist_app_cfg=True)
        if not changed:
            await message.answer(
                "ℹ️ Торговля уже на паузе (<b>⏸️ Paused</b>).",
                reply_markup=get_main_keyboard(),
                parse_mode="HTML",
            )
            return
        await message.answer(
            "⏸️ <b>Торговля поставлена на паузу</b> (<code>auto_start=false</code> сохранён).\n"
            "Новые входы заблокированы. Открытые позиции и системные триггеры SL/TP продолжают контролироваться.",
            reply_markup=get_main_keyboard(),
            parse_mode="HTML",
        )

    async def on_status(self, message: Message) -> None:
        await message.answer(
            self.format_status_text(),
            reply_markup=get_main_keyboard(),
            parse_mode="HTML",
        )

    async def on_analytics(self, message: Message) -> None:
        await message.answer(
            self.format_primary_analytics_text(),
            reply_markup=get_analytics_inline_keyboard(),
            parse_mode="HTML",
        )

    async def cb_analytics_chart(self, callback: CallbackQuery) -> None:
        await callback.answer("Строю график эквити...")
        slot = self._primary_slot()
        if slot is None or callback.message is None:
            return
        if not MATPLOTLIB_AVAILABLE:
            await callback.message.answer(
                "⚠️ Модуль <code>matplotlib</code> не установлен — график эквити недоступен.",
                parse_mode="HTML",
            )
            return
        slot.analytics.update_open_positions(
            slot.broker.get_all_open_positions(),
            getattr(slot.broker, "last_prices", {}),
            slot.broker.get_equity_usd(),
        )
        slot.analytics.flush()
        wait_msg = await callback.message.answer("⏳ <i>Генерация графика эквити...</i>", parse_mode="HTML")
        try:
            plot_path = await asyncio.to_thread(generate_equity_curve, slot.analytics)
        except Exception as exc:
            self.logger.error(f"[TG] Ошибка генерации графика эквити: {exc}")
            plot_path = None
        finally:
            with contextlib.suppress(Exception):
                await wait_msg.delete()

        if plot_path is None or not plot_path.exists():
            await callback.message.answer("⚠️ Не удалось построить график эквити.")
            return

        st = slot.analytics.state
        start_bal = float(st["start_balance_usd"])
        peak_eq = max(float(st["peak_equity_usd"]), float(st["current_equity_usd"]), start_bal)
        peak_roi = ((peak_eq - start_bal) / max(1e-9, start_bal)) * 100.0
        caption = (
            f"📈 <b>График эквити</b> [<code>{st['mode']}</code> | <code>{slot.slot_id}</code>]\n"
            f"Equity: <b>${st['current_equity_usd']:,.2f}</b> (Net: <b>${st['net_pnl_usd']:+,.2f}</b> / <code>{st['roi_pct']:+.2f}%</code>)\n"
            f"🏆 ATH: <code>${peak_eq:,.2f}</code> (<code>{peak_roi:+.2f}%</code>) | "
            f"MinEq: <code>${st['min_equity_usd']:,.2f}</code> | MaxDD: <code>{st['max_drawdown_pct']:.2f}%</code>"
        )
        await callback.message.answer_photo(
            FSInputFile(str(plot_path), filename=plot_path.name),
            caption=caption,
            parse_mode="HTML",
        )

    async def cb_analytics_coins(self, callback: CallbackQuery) -> None:
        await callback.answer()
        slot = self._primary_slot()
        if slot is None or callback.message is None:
            return
        slot.analytics.update_open_positions(
            slot.broker.get_all_open_positions(),
            getattr(slot.broker, "last_prices", {}),
            slot.broker.get_equity_usd(),
        )
        await callback.message.answer(
            format_coins_detail_html(slot.analytics.state),
            parse_mode="HTML",
        )

    async def cb_analytics_refresh(self, callback: CallbackQuery) -> None:
        await callback.answer("Обновлено")
        if callback.message is None:
            return
        try:
            await callback.message.edit_text(
                self.format_primary_analytics_text(),
                reply_markup=get_analytics_inline_keyboard(),
                parse_mode="HTML",
            )
        except Exception:
            pass

    async def cb_analytics_csv(self, callback: CallbackQuery) -> None:
        await callback.answer()
        slot = self._primary_slot()
        if slot is None or callback.message is None:
            return
        slot.analytics.flush()
        csv_path = slot.analytics.ledger_path
        if not csv_path.exists():
            await callback.message.answer("⚠️ Файл сделок ещё пуст.")
            return
        await callback.message.answer_document(
            FSInputFile(str(csv_path), filename=csv_path.name),
            caption=f"📝 <b>Trades Ledger (.csv)</b>: <code>{slot.slot_id}</code>",
            parse_mode="HTML",
        )

    async def cb_analytics_txt(self, callback: CallbackQuery) -> None:
        await callback.answer()
        slot = self._primary_slot()
        if slot is None or callback.message is None:
            return
        slot.analytics.flush()
        txt_path = slot.analytics.report_path
        if not txt_path.exists():
            await callback.message.answer("⚠️ Файл сводки ещё не создан.")
            return
        await callback.message.answer_document(
            FSInputFile(str(txt_path), filename=txt_path.name),
            caption=f"📄 <b>Summary Report (.txt)</b>: <code>{slot.slot_id}</code>",
            parse_mode="HTML",
        )

    async def on_logs(self, message: Message) -> None:
        await message.answer(
            "📜 <b>Выберите выгрузку логов или бэкап рантайма:</b>",
            reply_markup=get_logs_inline_keyboard(),
            parse_mode="HTML",
        )

    async def cb_logs_tail(self, callback: CallbackQuery) -> None:
        await callback.answer("Готовлю срез 1000 строк...")
        await self.log_service.send_part_tail(callback, max_lines=1000)

    async def cb_logs_zip(self, callback: CallbackQuery) -> None:
        await callback.answer("Упаковываю all.log в ZIP...")
        await self.log_service.send_current_zip(callback)

    async def cb_logs_all(self, callback: CallbackQuery) -> None:
        await callback.answer("Собираю все ротации логов...")
        await self.log_service.send_all_archives(callback)

    async def cb_logs_backup(self, callback: CallbackQuery) -> None:
        await callback.answer("Создаю Runtime Backup...")
        await self.log_service.send_runtime_backup(callback)
