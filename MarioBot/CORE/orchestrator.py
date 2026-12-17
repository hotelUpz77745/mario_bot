# Path: MarioBot/CORE/orchestrator.py
# Role: Единый универсальный оркестратор жизненного цикла с инъекцией сигнального плагина и аудит-логированием

from __future__ import annotations

from typing import List, Optional, Tuple
from MarioBot.CORE.config_loader import StrategyPassport
from MarioBot.CORE.EXECUTION.base_broker import ExecutionBroker
from MarioBot.CORE.models import Candle, OpenPosition, OrderPlan
from MarioBot.CORE.SERVICES.audit_logger import MarioAuditLogger
from MarioBot.CORE.spec_manager import SpecManager
from MarioBot.CORE.STRATEGY.base_signal_plugin import BaseSignalPlugin
from MarioBot.CORE.STRATEGY.ema_trend_filter import EmaTrendFilter
from MarioBot.CORE.STRATEGY.grid_remora_gate import GridRemoraGate, GridStateProvider
from MarioBot.CORE.STRATEGY.markov_regime_filter import MarkovRegimeFilter
from MarioBot.CORE.STRATEGY.market_sentinel import MarketSentinel
from MarioBot.CORE.STRATEGY.portfolio_risk_guard import PortfolioRiskGuard
from MarioBot.CORE.STRATEGY.portfolio_ma_closer import PortfolioCloseDecision, PortfolioMaProfitCloser
from MarioBot.CORE.STRATEGY.position_sizer import PositionSizer
from MarioBot.CORE.STRATEGY.remora_dynamic_sizer import RemoraDynamicSizer
from MarioBot.CORE.STRATEGY.risk_sl_tp_calculator import RiskStopTargetCalculator
from MarioBot.CORE.STRATEGY.session_window_filter import SessionWindowFilter
from MarioBot.CORE.STRATEGY.signal_registry import SignalPluginRegistry
from MarioBot.CORE.STRATEGY.trend_fatigue_filter import TrendFatigueFilter


class TradeEngineOrchestrator:
    """
    Универсальный жизненный цикл любой стратегии (Prod, Paper и Backtest):
    1. Обновляет signal_plugin, TrendFatigueFilter, MarkovRegimeFilter, MarketSentinel.
    2. Сопровождает открытые позиции (4H/1H/tick ProfitTrailingEngine + аудит-логирование).
    3. Фильтрует и сайзит новые входы (risk_parity_atr / reinvest / fixed без двойного vol_mult).
    """

    def __init__(
        self,
        passport: StrategyPassport,
        spec_manager: SpecManager,
        broker: ExecutionBroker,
        signal_plugin: Optional[BaseSignalPlugin] = None,
        grid_state_provider: Optional[GridStateProvider] = None,
        audit_logger: Optional[MarioAuditLogger] = None,
    ):
        self.passport = passport
        self.spec_manager = spec_manager
        self.broker = broker
        self.trading_enabled: bool = True
        self.portfolio_ready: bool = True
        self.audit = audit_logger or MarioAuditLogger(f"Audit[{passport.strategy_id}]")

        self.signal_plugin: BaseSignalPlugin = (
            signal_plugin if signal_plugin is not None else SignalPluginRegistry.create(passport)
        )
        self.session_filter = SessionWindowFilter(passport.session_window)
        self.fatigue_filter = TrendFatigueFilter(passport.trend_fatigue_filter, passport.timeframe)
        self.ema_trend_filter = EmaTrendFilter(passport.ema_trend_filter)
        self.markov_filter = MarkovRegimeFilter(passport.markov_regime)
        self.market_sentinel = MarketSentinel(passport.market_sentinel, passport.symbols)
        self.portfolio_risk = PortfolioRiskGuard(passport.portfolio_risk, passport.capital.start_balance_usd)
        self.portfolio_closer = PortfolioMaProfitCloser(passport.portfolio_profit_closer, passport.capital.start_balance_usd)
        self.risk_calculator = RiskStopTargetCalculator(passport.risk_management, spec_manager)
        self.position_sizer = PositionSizer(passport.capital, spec_manager, symbol_configs=passport.symbol_sizing)
        self.remora_gate = GridRemoraGate(passport.remora_gate, grid_state_provider)
        self.remora_sizer = RemoraDynamicSizer(
            leverage=int(passport.capital.leverage or 1),
            cfg=passport.remora_gate.dynamic_sizing,
            spec_manager=spec_manager,
        )

    def set_grid_state_provider(self, provider: Optional[GridStateProvider]) -> None:
        self.remora_gate.set_provider(provider)

    def get_tracking_symbols(self, now_ms: int, universe_symbols: Optional[List[str]] = None) -> List[str]:
        """Возвращает активный пул HRON_3 + монеты, по которым в Mario ещё открыты позиции."""
        candidates = universe_symbols if universe_symbols is not None else self.passport.symbols
        if not self.remora_gate.cfg.enabled:
            return list(candidates)
        tracked = set(self.remora_gate.get_active_pool_symbols(now_ms))
        for sym in candidates:
            if self.broker.has_open_position(sym):
                tracked.add(sym)
        return sorted(tracked)

    def set_trading_enabled(self, enabled: bool) -> None:
        self.trading_enabled = enabled

    def set_portfolio_ready(self, ready: bool) -> None:
        self.portfolio_ready = bool(ready)

    def on_portfolio_tick(self, now_ms: int) -> PortfolioCloseDecision:
        """Проверяет портфельный MA-автоклозер по кривой equity (0.1s лупа PROD/PAPER и 1m бэктест)."""
        if not self.portfolio_ready or not self.portfolio_closer.cfg.enabled:
            return PortfolioCloseDecision()
        open_pos = self.broker.get_all_open_positions()
        last_px = getattr(self.broker, "last_prices", getattr(self.broker, "last_close_prices", {}))
        last_ts = getattr(self.broker, "last_price_ts_ms", None)
        dec = self.portfolio_closer.evaluate_tick(
            equity_usd=self.broker.get_equity_usd(),
            open_symbols=sorted(open_pos.keys()),
            last_prices=last_px,
            now_ms=now_ms,
            last_price_ts_ms=last_ts,
        )
        if not dec.should_close_all or not open_pos:
            return dec

        closed_pairs: List[Tuple[str, str]] = []
        for sym, pos in list(open_pos.items()):
            try:
                if self._submit_close_with_detail(sym, reason="PORTFOLIO_MA_TP", detail=dec.detail):
                    closed_pairs.append((sym, pos.side))
            except Exception as exc:
                self.audit.logger.error(f"[PORTFOLIO_MA_TP] Close error {sym}: {exc}")

        if closed_pairs and len(closed_pairs) == len(open_pos):
            self.portfolio_closer.record_portfolio_close(closed_pairs, now_ms, self.broker.get_equity_usd())
            self.audit.logger.info(
                f"[PORTFOLIO_MA_TP] Closed {len(closed_pairs)} positions | {dec.detail} | "
                f"cooldown={self.portfolio_closer.cfg.reentry_cooldown_hours:.1f}h"
            )
        elif closed_pairs:
            cd_ms = int(round(self.portfolio_closer.cfg.reentry_cooldown_hours * 3_600_000.0))
            if cd_ms > 0:
                until = int(now_ms) + cd_ms
                for sym_c, side_c in closed_pairs:
                    self.portfolio_closer.cooldowns_until_ms[self.portfolio_closer._cooldown_key(sym_c, side_c)] = until
        return dec

    def on_benchmark_candle(self, candle: Candle) -> None:
        self.market_sentinel.update_benchmark(candle)
        if self.trading_enabled and self.market_sentinel.last_btc_day_committed:
            d_l = self.market_sentinel.evaluate("LONG")
            d_s = self.market_sentinel.evaluate("SHORT")
            self.audit.log_market_sentinel(
                benchmark_symbol=candle.symbol,
                close_px=candle.close,
                regime=self.market_sentinel.btc_regime,
                ret_pct=self.market_sentinel.last_btc_ret_pct,
                ema_val=self.market_sentinel.last_btc_ema,
                adx_val=self.market_sentinel.last_btc_adx,
                long_mult=d_l.size_multiplier,
                short_mult=d_s.size_multiplier,
            )

    def on_funding_rate(self, symbol: str, funding_rate: float) -> None:
        self.portfolio_risk.update_funding_rate(symbol, funding_rate)

    def _emit_trail_events_and_persist(self, symbol: str, pos: OpenPosition) -> None:
        events = getattr(self.signal_plugin, "last_trail_events", {}).pop(symbol, [])
        changed = getattr(self.signal_plugin, "last_trail_state_changed", {}).pop(symbol, False)
        for ev in events:
            self.audit.log_trail_event(symbol, pos.side, ev)
        if (events or changed) and hasattr(self.broker, "persist_position_state"):
            self.broker.persist_position_state(symbol)  # type: ignore[attr-defined]

    def _submit_close_with_detail(self, symbol: str, reason: str, detail: Optional[str] = None) -> bool:
        if detail and hasattr(self.broker, "set_pending_exit_detail"):
            self.broker.set_pending_exit_detail(symbol, detail)  # type: ignore[attr-defined]
        return self.broker.submit_close_market(symbol, reason=reason)

    def on_1h_candle_close(self, symbol: str, candle_1h: Candle) -> bool:
        """Проверка 1H-трейлинга/MA-клозера по открытой позиции (вызывается на закрытии 1H-бара)."""
        if not self.trading_enabled:
            return False
        open_pos = self.broker.get_open_position(symbol)
        if open_pos is None or not hasattr(self.signal_plugin, "check_1h_exit"):
            return False
        reason = self.signal_plugin.check_1h_exit(symbol, candle_1h, open_pos)  # type: ignore[attr-defined]
        self._emit_trail_events_and_persist(symbol, open_pos)
        if reason is not None:
            detail = getattr(self.signal_plugin, "last_exit_detail", {}).pop(symbol, None)
            return self._submit_close_with_detail(symbol, reason=reason, detail=detail)
        return False

    def on_live_tick_trailing(self, symbol: str, price: float, now_ms: int) -> bool:
        """Проверка тикового/бакетного трейлинга из 0.1s игровой лупы (0 I/O в штатном режиме)."""
        open_pos = self.broker.get_open_position(symbol)
        if open_pos is None or not hasattr(self.signal_plugin, "check_live_tick_exit"):
            return False
        reason = self.signal_plugin.check_live_tick_exit(symbol, price, now_ms, open_pos)  # type: ignore[attr-defined]
        self._emit_trail_events_and_persist(symbol, open_pos)
        if reason is not None:
            detail = getattr(self.signal_plugin, "last_exit_detail", {}).pop(symbol, None)
            return self._submit_close_with_detail(symbol, reason=reason, detail=detail)
        return False

    def on_candle_close(self, symbol: str, candle: Candle) -> Optional[OrderPlan]:
        signal = self.signal_plugin.update_and_evaluate(symbol, candle)
        self.fatigue_filter.update(symbol, candle)
        self.ema_trend_filter.update(symbol, candle)
        self.markov_filter.update(symbol, candle)
        mk_state = (
            self.markov_filter.evaluate(symbol, "LONG").current_state
            if self.passport.markov_regime.enabled
            else "DISABLED"
        )
        self.market_sentinel.update_symbol(symbol, candle, mk_state)

        scan_log = (
            self.signal_plugin.consume_pending_scan(symbol)
            if hasattr(self.signal_plugin, "consume_pending_scan")
            else None
        )
        if not self.trading_enabled:
            return None

        if scan_log is not None:
            self.audit.log_signal_scan(
                symbol=symbol,
                close_px=candle.close,
                metrics=scan_log,
                raw_side=scan_log.get("raw_side"),
                skip_reason=scan_log.get("skip_reason"),
            )

        self.portfolio_risk.update_equity(self.broker.get_equity_usd())

        open_pos = self.broker.get_open_position(symbol)
        if open_pos is not None:
            open_pos.update_price_extremes(candle.high)
            open_pos.update_price_extremes(candle.low)
            exit_reason = self.signal_plugin.check_exit(symbol, candle, open_pos)
            self._emit_trail_events_and_persist(symbol, open_pos)
            if exit_reason is not None:
                detail = getattr(self.signal_plugin, "last_exit_detail", {}).pop(symbol, None)
                self._submit_close_with_detail(symbol, reason=exit_reason, detail=detail)
                return None
            cur_atr = self.signal_plugin.get_atr(symbol) if hasattr(self.signal_plugin, "get_atr") else None
            self.audit.log_pos_heartbeat(open_pos, candle.close, candle.close_ts_ms, cur_atr)
            if signal is None or signal.side == open_pos.side:
                target_mult = self.signal_plugin.check_scale_in(symbol, candle, open_pos)
                if target_mult is not None and target_mult > 0.0:
                    self._try_scale_in(symbol, candle, open_pos, target_mult)

        if signal is None:
            return None

        if self.portfolio_closer.is_cooldown_active(symbol, signal.side, candle.close_ts_ms):
            self.audit.log_signal_reject(
                symbol, signal.side, "PORTFOLIO_COOLDOWN",
                f"CD_{self.portfolio_closer.cfg.reentry_cooldown_hours:.1f}h",
            )
            return None

        open_side = self.broker.get_open_position_side(symbol)
        is_reversal = False
        if open_side is not None:
            if not self.passport.signal.exit_on_opposite_signal or open_side == signal.side:
                return None
            self._submit_close_with_detail(symbol, reason="OPPOSITE_SIGNAL", detail=f"flip {open_side}->{signal.side}")
            is_reversal = True

        max_pos = self.passport.capital.max_open_positions
        effective_open = self.broker.open_positions_count() - (1 if is_reversal else 0)
        if max_pos is not None and effective_open >= max_pos:
            self.audit.log_signal_reject(symbol, signal.side, "CAPACITY", "MAX_OPEN_POSITIONS", f"{effective_open}/{max_pos}")
            return None

        if not self.session_filter.is_allowed(candle.close_ts_ms):
            self.audit.log_signal_reject(symbol, signal.side, "SESSION", "OUTSIDE_WINDOW")
            return None

        if self.fatigue_filter.is_fatigued(symbol, signal.side):
            self.audit.log_signal_reject(symbol, signal.side, "FATIGUE", "TREND_FATIGUED")
            return None

        if not self.ema_trend_filter.is_allowed(symbol, signal.side):
            self.audit.log_signal_reject(symbol, signal.side, "EMA_TREND", "COUNTER_EMA")
            return None

        markov_decision = self.markov_filter.evaluate(symbol, signal.side)
        if not markov_decision.allowed:
            self.audit.log_signal_reject(
                symbol, signal.side, "MARKOV_GATE", f"STATE={markov_decision.current_state}",
                f"edge={markov_decision.net_score_ratio:+.3f}"
            )
            return None

        sentinel_decision = self.market_sentinel.evaluate(signal.side)
        if not sentinel_decision.allowed:
            self.audit.log_signal_reject(
                symbol, signal.side, "SENTINEL", f"BTC={sentinel_decision.btc_regime}",
                f"trending={sentinel_decision.trending_coins}"
            )
            return None

        pr_decision = self.portfolio_risk.evaluate(
            symbol=symbol,
            side=signal.side,
            equity_usd=self.broker.get_equity_usd(),
            open_positions=self.broker.get_all_open_positions(),
            exclude_symbol=symbol if is_reversal else None,
        )
        if not pr_decision.allowed:
            self.audit.log_signal_reject(
                symbol, signal.side, "PORTFOLIO_RISK", str(pr_decision.block_reason),
                f"same_side={pr_decision.same_side_count} open_risk={pr_decision.open_risk_ratio*100:.2f}% dd={pr_decision.drawdown_ratio*100:.2f}%"
            )
            return None

        if self.remora_gate.cfg.enabled:
            if is_reversal and not self.remora_gate.cfg.allow_reversal_outside_pool:
                if not self.remora_gate.is_in_active_pool(symbol, candle.close_ts_ms):
                    self.audit.log_signal_reject(symbol, signal.side, "REMORA", "OUTSIDE_POOL")
                    return None
            if not self.remora_gate.can_open_entry(symbol, signal.side, candle.close_ts_ms):
                self.audit.log_signal_reject(symbol, signal.side, "REMORA", "GATE_BLOCKED")
                return None

        is_valid, sl_price, tp_price = self.risk_calculator.calculate(signal)
        if not is_valid:
            self.audit.log_signal_reject(symbol, signal.side, "RISK_CALC", "INVALID_SL_TP")
            return None

        conf_mult = signal.confidence_multiplier if signal.confidence_multiplier is not None else signal.size_multiplier
        if self.position_sizer.symbol_mode(symbol) in ("risk_parity_atr", "reinvest_risk_parity_grid"):
            # В risk_parity волатильность уже учтена в знаменателе (5*ATR SL) -> исключаем двойной vol_mult!
            eff_sig_mult = conf_mult
        else:
            eff_sig_mult = signal.size_multiplier

        total_mult = (
            eff_sig_mult
            * markov_decision.size_multiplier
            * sentinel_decision.size_multiplier
            * pr_decision.size_multiplier
        )
        sizing_meta = None
        if self.remora_gate.cfg.enabled and self.remora_gate.cfg.dynamic_sizing.enabled:
            qty = self.remora_sizer.calculate_qty(
                symbol=symbol,
                equity_usd=self.broker.get_equity_usd(),
                free_margin_usd=self.broker.get_free_margin_usd(),
                entry_price=signal.entry_ref_price,
                open_positions_count=effective_open,
                triggered_pool_count=self.remora_gate.count_triggered_coins(candle.close_ts_ms),
                size_multiplier=total_mult,
            )
        else:
            qty, breakdown = self.position_sizer.calculate_qty_with_breakdown(
                symbol=symbol,
                equity_usd=self.broker.get_equity_usd(),
                free_margin_usd=self.broker.get_free_margin_usd(),
                entry_price=signal.entry_ref_price,
                stop_loss_price=sl_price,
                size_multiplier=total_mult,
            )
            if qty <= 0.0:
                self.audit.log_signal_reject(
                    symbol, signal.side, "SIZER", str(breakdown.reject_reason or "ZERO_QTY"),
                    f"mode={breakdown.mode} not=${breakdown.final_notional_usd:.2f}"
                )
                return None
            sizing_meta = breakdown.to_meta(
                conf_mult=conf_mult,
                vol_mult=signal.volatility_multiplier,
                btc_mult=sentinel_decision.size_multiplier,
                fund_mult=pr_decision.size_multiplier,
            )

        if qty <= 0.0:
            return None

        sig_meta = dict(signal.signal_metrics) if isinstance(signal.signal_metrics, dict) else {}
        sig_meta["btc_regime"] = sentinel_decision.btc_regime

        plan = OrderPlan(
            symbol=symbol,
            side=signal.side,
            qty=qty,
            entry_ref_price=signal.entry_ref_price,
            stop_loss=sl_price,
            take_profit=tp_price,
            signal_ts_ms=signal.signal_ts_ms,
            notional_usd=qty * signal.entry_ref_price,
            entry_atr=signal.entry_atr,
            sizing_meta=sizing_meta,
            signal_metrics=sig_meta,
        )
        if self.broker.open_positions_count() == 0:
            self.portfolio_closer.ensure_fresh_wave_if_empty(self.broker.get_equity_usd())
        submitted = self.broker.submit_market_with_bracket(plan)
        return plan if submitted else None

    def _try_scale_in(self, symbol: str, candle: Candle, open_pos: OpenPosition, target_mult: float) -> None:
        markov_decision = self.markov_filter.evaluate(symbol, open_pos.side)
        if not markov_decision.allowed:
            return
        if self.remora_gate.cfg.enabled and self.remora_gate.cfg.dynamic_sizing.enabled:
            target_qty = self.remora_sizer.calculate_qty(
                symbol=symbol,
                equity_usd=self.broker.get_equity_usd(),
                free_margin_usd=self.broker.get_free_margin_usd() + open_pos.margin_used_usd,
                entry_price=candle.close,
                open_positions_count=max(0, self.broker.open_positions_count() - 1),
                triggered_pool_count=self.remora_gate.count_triggered_coins(candle.close_ts_ms),
                size_multiplier=target_mult * markov_decision.size_multiplier,
            )
        else:
            target_qty = self.position_sizer.calculate_qty(
                symbol=symbol,
                equity_usd=self.broker.get_equity_usd(),
                free_margin_usd=self.broker.get_free_margin_usd(),
                entry_price=candle.close,
                stop_loss_price=open_pos.stop_loss,
                size_multiplier=target_mult * markov_decision.size_multiplier,
            )
        add_qty = self.spec_manager.round_qty(symbol, max(0.0, target_qty - open_pos.qty))
        if add_qty <= 0.0 or not self.spec_manager.check_min_notional(symbol, add_qty, candle.close):
            return
        plan = OrderPlan(
            symbol=symbol,
            side=open_pos.side,
            qty=add_qty,
            entry_ref_price=candle.close,
            stop_loss=open_pos.stop_loss,
            take_profit=open_pos.take_profit,
            signal_ts_ms=candle.close_ts_ms,
            notional_usd=add_qty * candle.close,
        )
        self.broker.submit_scale_in_market(plan)
