# Path: MarioBacktest/ENGINE/backtest_runner.py
# Role: Высокоскоростной 1m-прогон через TradeEngineOrchestrator (4H-блоки + 1H/1m ProfitTrailingEngine + 1m SL/TP)

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple
import numpy as np
from MarioBot.ANALYTICS.equity_tracker import EquityTracker
from MarioBot.ANALYTICS.metrics_engine import AnalyticsMetricsEngine
from MarioBot.CORE.candle_aggregator import timeframe_to_ms
from MarioBot.CORE.config_loader import StrategyPassport
from MarioBot.CORE.models import Candle, OpenPosition
from MarioBot.CORE.orchestrator import TradeEngineOrchestrator
from MarioBot.CORE.spec_manager import SpecManager
from MarioBacktest.ENGINE.sim_broker import SimExecutionBroker
from MarioBacktest.ENGINE.vision_parser import Aligned1mDataset


def _aggregate_4h_blocks(
    ts_ms: np.ndarray,
    ohlcv: np.ndarray,
    valid: np.ndarray,
    tf_ms: int,
    symbols: List[str],
    active_indices: List[Tuple[str, int]],
) -> List[Tuple[int, int, Dict[str, Candle], np.ndarray]]:
    n = int(ts_ms.shape[0])
    if n == 0:
        return []

    bucket_ids = ts_ms // tf_ms
    change_pts = np.flatnonzero(bucket_ids[1:] != bucket_ids[:-1]) + 1
    starts = np.concatenate(([0], change_pts))
    ends = np.concatenate((change_pts, [n]))

    blocks: List[Tuple[int, int, Dict[str, Candle], np.ndarray]] = []
    for b_idx in range(len(starts)):
        s_i = int(starts[b_idx])
        e_i = int(ends[b_idx])
        b_open_ms = int(bucket_ids[s_i]) * tf_ms
        b_close_ms = b_open_ms + tf_ms
        block_candles: Dict[str, Candle] = {}

        for sym, sym_col in active_indices:
            v_slice = valid[s_i:e_i, sym_col]
            if not np.any(v_slice):
                continue
            sub = ohlcv[s_i:e_i, sym_col][v_slice]
            block_candles[sym] = Candle(
                symbol=sym,
                open_ts_ms=b_open_ms,
                close_ts_ms=b_close_ms,
                open=float(sub[0, 0]),
                high=float(np.max(sub[:, 1])),
                low=float(np.min(sub[:, 2])),
                close=float(sub[-1, 3]),
                volume=float(np.sum(sub[:, 4])),
            )
        blocks.append((s_i, e_i, block_candles, ohlcv[s_i:e_i]))
    return blocks


class BacktestRunner:
    """
    Исполняет стратегию по паспорту на выровненном 1-минутном наборе данных:
    - Прогревает оркестратор на 4H-свечах (trading_enabled=False).
    - На боевом отрезке закрывает 4H-свечу, исполняет входы/выходы на 1m Open,
      проверяет 1m SL/TP и поддерживает все режимы ProfitTrailingEngine (4h_close, 1h_close, intrabar_tick, MA-бакеты).
    """

    def __init__(self, spec_manager: SpecManager, exec_cfg: Dict[str, Any]):
        self.spec_manager = spec_manager
        self.taker_fee_rate = float(exec_cfg["taker_fee_rate"])
        self.maker_fee_rate = float(exec_cfg["maker_fee_rate"])
        self.slippage_rate = float(exec_cfg["slippage_rate"])
        self.tp_slippage_rate = float(exec_cfg["tp_slippage_rate"])
        self.annualization_days = int(exec_cfg["annualization_days"])
        self.equity_sample_interval_minutes = int(exec_cfg["equity_sample_interval_minutes"])
        self._blocks_cache: Dict[Tuple[int, int, int, Tuple[str, ...]], Tuple[Any, Any]] = {}
        self._sub1h_cache: Dict[Tuple[int, int, Tuple[str, ...]], List[List[Tuple[int, int, Dict[str, Candle]]]]] = {}

    @staticmethod
    def _pos_triggered_in_block(pos: OpenPosition, bar: Optional[Candle]) -> bool:
        if bar is None:
            return True
        if pos.side == "LONG":
            if pos.stop_loss is not None and bar.low <= pos.stop_loss:
                return True
            if pos.take_profit is not None and bar.high >= pos.take_profit:
                return True
            return False
        if pos.stop_loss is not None and bar.high >= pos.stop_loss:
            return True
        if pos.take_profit is not None and bar.low <= pos.take_profit:
            return True
        return False

    def _get_blocks(
        self,
        dataset: Aligned1mDataset,
        tf_ms: int,
        active_indices: List[Tuple[str, int]],
    ) -> Tuple[Any, Any]:
        cache_key = (id(dataset), int(dataset.sim_ts_ms.shape[0]), tf_ms, tuple(s for s, _ in active_indices))
        cached = self._blocks_cache.get(cache_key)
        if cached is not None:
            return cached
        warmup_blocks = _aggregate_4h_blocks(
            dataset.warmup_ts_ms, dataset.warmup_ohlcv, dataset.warmup_valid, tf_ms, dataset.symbols, active_indices
        )
        sim_blocks = _aggregate_4h_blocks(
            dataset.sim_ts_ms, dataset.sim_ohlcv, dataset.sim_valid, tf_ms, dataset.symbols, active_indices
        )
        if len(self._blocks_cache) >= 8:
            self._blocks_cache.clear()
        self._blocks_cache[cache_key] = (warmup_blocks, sim_blocks)
        return warmup_blocks, sim_blocks

    def _get_1h_subblocks(
        self,
        dataset: Aligned1mDataset,
        sim_blocks: List[Tuple[int, int, Dict[str, Candle], np.ndarray]],
        active_indices: List[Tuple[str, int]],
    ) -> List[List[Tuple[int, int, Dict[str, Candle]]]]:
        cache_key = (id(dataset), int(dataset.sim_ts_ms.shape[0]), tuple(s for s, _ in active_indices))
        cached = self._sub1h_cache.get(cache_key)
        if cached is not None:
            return cached
        s_ts = dataset.sim_ts_ms
        s_valid = dataset.sim_valid
        all_per_blk: List[List[Tuple[int, int, Dict[str, Candle]]]] = []
        for s_i, e_i, _bc, block_ohlcv in sim_blocks:
            hr_ids = s_ts[s_i:e_i] // 3_600_000
            chg = np.flatnonzero(hr_ids[1:] != hr_ids[:-1]) + 1
            h_starts = np.concatenate(([0], chg))
            h_ends = np.concatenate((chg, [e_i - s_i]))
            sub_list: List[Tuple[int, int, Dict[str, Candle]]] = []
            for h_idx in range(len(h_starts)):
                hs = int(h_starts[h_idx])
                he = int(h_ends[h_idx])
                abs_s = s_i + hs
                h_open_ms = int(hr_ids[hs]) * 3_600_000
                h_close_ms = h_open_ms + 3_600_000
                h_candles: Dict[str, Candle] = {}
                for sym, col in active_indices:
                    v_col = s_valid[abs_s : s_i + he, col]
                    if not np.any(v_col):
                        continue
                    sub = block_ohlcv[hs:he, col][v_col]
                    h_candles[sym] = Candle(
                        symbol=sym,
                        open_ts_ms=h_open_ms,
                        close_ts_ms=h_close_ms,
                        open=float(sub[0, 0]),
                        high=float(np.max(sub[:, 1])),
                        low=float(np.min(sub[:, 2])),
                        close=float(sub[-1, 3]),
                        volume=float(np.sum(sub[:, 4])),
                    )
                sub_list.append((hs, he, h_candles))
            all_per_blk.append(sub_list)
        if len(self._sub1h_cache) >= 4:
            self._sub1h_cache.clear()
        self._sub1h_cache[cache_key] = all_per_blk
        return all_per_blk

    def _run_1h_subblocks(
        self,
        s_i: int,
        e_i: int,
        s_ts: np.ndarray,
        s_valid: np.ndarray,
        block_ohlcv: np.ndarray,
        active_indices: List[Tuple[str, int]],
        broker: SimExecutionBroker,
        orchestrator: TradeEngineOrchestrator,
        precomputed_1h: List[Tuple[int, int, Dict[str, Candle]]],
    ) -> None:
        """Исполняет предкэшированные 1H-срезы внутри 4H-блока: сначала 1m SL/TP, затем on_1h_candle_close (без lookahead)."""
        for hs, he, h_candles in precomputed_1h:
            abs_s = s_i + hs
            if broker.pending_closes:
                for sym, col in active_indices:
                    if sym not in broker.pending_closes:
                        continue
                    v_col = s_valid[abs_s : s_i + he, col]
                    if np.any(v_col):
                        fp = int(np.flatnonzero(v_col)[0])
                        broker.fill_pending_at_minute_open(sym, int(s_ts[abs_s + fp]), float(block_ohlcv[hs + fp, col, 0]))
            if not broker.positions:
                break
            sl_check_cols = [
                (sym, col)
                for sym, col in active_indices
                if sym in broker.positions and sym in h_candles and self._pos_triggered_in_block(broker.positions[sym], h_candles[sym])
            ]
            if sl_check_cols:
                for k in range(hs, he):
                    t_ms = int(s_ts[s_i + k])
                    for sym, col in sl_check_cols:
                        if sym not in broker.positions or not bool(s_valid[s_i + k, col]):
                            continue
                        row = block_ohlcv[k, col]
                        broker.process_1m_bar(sym, t_ms, float(row[0]), float(row[1]), float(row[2]), float(row[3]))
            for sym, c_1h in h_candles.items():
                if sym in broker.positions:
                    broker.positions[sym].update_price_extremes(c_1h.high)
                    broker.positions[sym].update_price_extremes(c_1h.low)
                    orchestrator.on_1h_candle_close(sym, c_1h)

    def run_passport(
        self,
        passport: StrategyPassport,
        dataset: Aligned1mDataset,
        include_trades: bool = False,
    ) -> Dict[str, Any]:
        broker = SimExecutionBroker(
            start_balance_usd=passport.capital.start_balance_usd,
            leverage=passport.capital.leverage,
            taker_fee_rate=self.taker_fee_rate,
            maker_fee_rate=self.maker_fee_rate,
            slippage_rate=self.slippage_rate,
            tp_slippage_rate=self.tp_slippage_rate,
        )
        orchestrator = TradeEngineOrchestrator(
            passport=passport,
            spec_manager=self.spec_manager,
            broker=broker,
        )
        trail_eng = getattr(orchestrator.signal_plugin, "trailing_engine", None)
        intrabar_trail = bool(
            trail_eng is not None
            and trail_eng.enabled
            and (
                trail_eng.eval_cadence == "intrabar_tick"
                or (trail_eng.is_ma_mode and trail_eng.sample_interval_sec < 3600)
            )
        )
        hourly_trail = bool(
            trail_eng is not None
            and trail_eng.enabled
            and not intrabar_trail
            and (
                trail_eng.eval_cadence == "1h_close"
                or (trail_eng.is_ma_mode and trail_eng.sample_interval_sec == 3600)
            )
        )
        if intrabar_trail:
            broker.configure_profit_trailing(trail_eng)

        tracker = EquityTracker(passport.capital.start_balance_usd)
        tf_ms = timeframe_to_ms(passport.timeframe)

        sym_to_idx = {s: idx for idx, s in enumerate(dataset.symbols)}
        active_indices = [(sym, sym_to_idx[sym]) for sym in passport.symbols if sym in sym_to_idx]
        bench_sym = passport.market_sentinel.benchmark_symbol
        feed_indices = list(active_indices)
        if bench_sym is not None and bench_sym in sym_to_idx and bench_sym not in passport.symbols:
            feed_indices.append((bench_sym, sym_to_idx[bench_sym]))

        # 1. Прогрев на блоках таймфрейма
        orchestrator.set_trading_enabled(False)
        orchestrator.set_portfolio_ready(False)
        port_ma_enabled = bool(passport.portfolio_profit_closer.enabled)
        warmup_blocks, sim_blocks = self._get_blocks(dataset, tf_ms, feed_indices)
        sub1h_all = self._get_1h_subblocks(dataset, sim_blocks, active_indices) if hourly_trail else None
        for _s, _e, block_candles, _slice in warmup_blocks:
            if bench_sym is not None and bench_sym in block_candles:
                orchestrator.on_benchmark_candle(block_candles[bench_sym])
            for sym, _col in active_indices:
                bar = block_candles.get(sym)
                if bar is not None:
                    orchestrator.on_candle_close(sym, bar)
        if intrabar_trail and hasattr(orchestrator.signal_plugin, "get_atr"):
            for sym, _col in active_indices:
                broker.update_symbol_atr(sym, orchestrator.signal_plugin.get_atr(sym))  # type: ignore[attr-defined]

        # 2. Боевая симуляция
        orchestrator.set_trading_enabled(True)
        orchestrator.set_portfolio_ready(True)
        s_ts = dataset.sim_ts_ms
        s_valid = dataset.sim_valid
        s_fund_rates = dataset.sim_funding_rates
        s_fund_mask = dataset.sim_funding_mask
        t_len = int(s_ts.shape[0])
        prev_candles: Optional[Dict[str, Candle]] = None

        block_funding_events: List[List[Tuple[str, int, float]]] = []
        if s_fund_rates is not None and s_fund_mask is not None:
            for s_i, e_i, _bc, _bo in sim_blocks:
                ev: List[Tuple[str, int, float]] = []
                if np.any(s_fund_mask[s_i:e_i]):
                    f_local = np.flatnonzero(s_fund_mask[s_i:e_i])
                    for off in f_local.tolist():
                        abs_idx = s_i + off
                        ts_ev = int(s_ts[abs_idx])
                        for sym, col in active_indices:
                            rt = float(s_fund_rates[abs_idx, col])
                            if rt != 0.0:
                                ev.append((sym, ts_ev, rt))
                block_funding_events.append(ev)

        for blk_idx, (s_i, e_i, block_candles, block_ohlcv) in enumerate(sim_blocks):
            if block_funding_events:
                for sym_f, ts_f, rt_f in block_funding_events[blk_idx]:
                    orchestrator.on_funding_rate(sym_f, rt_f)
                    if sym_f in broker.positions:
                        bar_f = block_candles.get(sym_f)
                        mark_px = (
                            bar_f.open
                            if bar_f is not None
                            else broker.last_close_prices.get(sym_f, broker.positions[sym_f].entry_price)
                        )
                        broker.apply_funding(sym_f, ts_f, rt_f, mark_px)

            if port_ma_enabled and broker.pending_closes:
                for sym, col in active_indices:
                    if sym not in broker.pending_closes:
                        continue
                    v_col = s_valid[s_i:e_i, col]
                    if np.any(v_col):
                        fp = int(np.flatnonzero(v_col)[0])
                        broker.fill_pending_closes_at_minute_open(
                            sym, int(s_ts[s_i + fp]), float(block_ohlcv[fp, col, 0])
                        )
                if not broker.positions:
                    orchestrator.on_portfolio_tick(int(s_ts[s_i]) + 60_000)

            if prev_candles is not None:
                if bench_sym is not None and bench_sym in prev_candles:
                    orchestrator.on_benchmark_candle(prev_candles[bench_sym])
                for sym, _col in active_indices:
                    prev_bar = prev_candles.get(sym)
                    if prev_bar is not None:
                        orchestrator.on_candle_close(sym, prev_bar)
                        if intrabar_trail and hasattr(orchestrator.signal_plugin, "get_atr"):
                            broker.update_symbol_atr(sym, orchestrator.signal_plugin.get_atr(sym))  # type: ignore[attr-defined]

            if broker.pending_orders or broker.pending_closes or broker.pending_scale_ins:
                if port_ma_enabled:
                    for sym, col in active_indices:
                        if sym not in broker.pending_closes:
                            continue
                        v_col = s_valid[s_i:e_i, col]
                        if np.any(v_col):
                            fp = int(np.flatnonzero(v_col)[0])
                            broker.fill_pending_closes_at_minute_open(
                                sym, int(s_ts[s_i + fp]), float(block_ohlcv[fp, col, 0])
                            )
                    if not broker.positions:
                        orchestrator.on_portfolio_tick(int(s_ts[s_i]) + 60_000)
                    for sym, col in active_indices:
                        if sym not in broker.pending_orders and sym not in broker.pending_scale_ins:
                            continue
                        v_col = s_valid[s_i:e_i, col]
                        if np.any(v_col):
                            fp = int(np.flatnonzero(v_col)[0])
                            broker.fill_pending_entries_at_minute_open(
                                sym, int(s_ts[s_i + fp]), float(block_ohlcv[fp, col, 0])
                            )
                else:
                    for sym, col in active_indices:
                        if (
                            sym not in broker.pending_orders
                            and sym not in broker.pending_closes
                            and sym not in broker.pending_scale_ins
                        ):
                            continue
                        v_col = s_valid[s_i:e_i, col]
                        if np.any(v_col):
                            first_pos = int(np.flatnonzero(v_col)[0])
                            broker.fill_pending_at_minute_open(
                                sym, int(s_ts[s_i + first_pos]), float(block_ohlcv[first_pos, col, 0])
                            )

            if broker.positions and port_ma_enabled:
                hr_end_map = (
                    {he - 1: h_candles for _hs, he, h_candles in sub1h_all[blk_idx]}
                    if (hourly_trail and sub1h_all is not None)
                    else {}
                )
                block_len = e_i - s_i
                ts_block_list = s_ts[s_i:e_i].tolist()
                open_cols = [(sym, col) for sym, col in active_indices if sym in broker.positions]
                col_valid_lists = {col: s_valid[s_i:e_i, col].tolist() for _sym, col in open_cols}
                col_ohlc_lists = {col: block_ohlcv[:, col, :4].tolist() for _sym, col in open_cols}
                process_1m = broker.process_1m_bar
                on_port_tick = orchestrator.on_portfolio_tick
                get_eq = broker.get_equity_usd
                rec_eq = tracker.record
                pos_dict = broker.positions
                pend_closes = broker.pending_closes
                for k in range(block_len):
                    t_ms = ts_block_list[k]
                    if pend_closes:
                        for sym, col in open_cols:
                            if sym in pend_closes and col_valid_lists[col][k]:
                                broker.fill_pending_closes_at_minute_open(sym, t_ms, col_ohlc_lists[col][k][0])
                        if not pos_dict:
                            rec_eq(t_ms, get_eq(), False)
                            on_port_tick(t_ms + 60_000)
                            break
                    for sym, col in open_cols:
                        if sym in pos_dict and col_valid_lists[col][k]:
                            o, h, l, c = col_ohlc_lists[col][k]
                            process_1m(sym, t_ms, o, h, l, c)
                    rec_eq(t_ms, get_eq(), False)
                    if not pos_dict:
                        on_port_tick(t_ms + 60_000)
                        break
                    if hr_end_map and k in hr_end_map:
                        for sym_h, c_1h in hr_end_map[k].items():
                            if sym_h in pos_dict:
                                orchestrator.on_1h_candle_close(sym_h, c_1h)
                    on_port_tick(t_ms + 60_000)
                if pos_dict:
                    rec_eq(int(s_ts[e_i - 1]), get_eq(), False)
            elif broker.positions:
                if hourly_trail and sub1h_all is not None:
                    self._run_1h_subblocks(
                        s_i, e_i, s_ts, s_valid, block_ohlcv, active_indices, broker, orchestrator, sub1h_all[blk_idx]
                    )
                else:
                    triggered_cols = [
                        (sym, col)
                        for sym, col in active_indices
                        if sym in broker.positions
                        and (
                            self._pos_triggered_in_block(broker.positions[sym], block_candles.get(sym))
                            or (
                                intrabar_trail
                                and block_candles.get(sym) is not None
                                and broker.is_intrabar_trail_relevant(
                                    broker.positions[sym],
                                    block_candles[sym].high,
                                    block_candles[sym].low,
                                )
                            )
                        )
                    ]
                    if triggered_cols:
                        block_len = e_i - s_i
                        for k in range(block_len):
                            t_ms = int(s_ts[s_i + k])
                            for sym, col in triggered_cols:
                                if sym not in broker.positions or not bool(s_valid[s_i + k, col]):
                                    continue
                                row = block_ohlcv[k, col]
                                broker.process_1m_bar(sym, t_ms, float(row[0]), float(row[1]), float(row[2]), float(row[3]))
                            if not any(sym in broker.positions for sym, _c in triggered_cols):
                                break

                if broker.positions:
                    for sym, pos in broker.positions.items():
                        bar = block_candles.get(sym)
                        if bar is not None:
                            pos.update_price_extremes(bar.high)
                            pos.update_price_extremes(bar.low)
                            broker.last_close_prices[sym] = bar.low if pos.side == "LONG" else bar.high
                    tracker.record(int(s_ts[e_i - 1]), broker.get_equity_usd(), record_curve_point=False)

            for sym, _col in active_indices:
                bar = block_candles.get(sym)
                if bar is not None:
                    broker.last_close_prices[sym] = bar.close
            if port_ma_enabled and not broker.positions:
                orchestrator.on_portfolio_tick(int(s_ts[e_i - 1]) + 60_000)

            tracker.record(int(s_ts[e_i - 1]), broker.get_equity_usd(), record_curve_point=True)
            prev_candles = block_candles

        if prev_candles is not None and t_len > 0:
            if bench_sym is not None and bench_sym in prev_candles:
                orchestrator.on_benchmark_candle(prev_candles[bench_sym])
            for sym, _col in active_indices:
                prev_bar = prev_candles.get(sym)
                if prev_bar is not None:
                    orchestrator.on_candle_close(sym, prev_bar)

        sim_start_ms = int(s_ts[0]) if t_len > 0 else 0
        sim_end_ms = int(s_ts[-1]) + 60_000 if t_len > 0 else 0
        broker.force_close_all(sim_end_ms)
        end_equity = broker.get_equity_usd()
        tracker.record(sim_end_ms, end_equity, record_curve_point=True)

        summary = AnalyticsMetricsEngine.compute(
            strategy_id=passport.strategy_id,
            start_balance_usd=passport.capital.start_balance_usd,
            end_equity_usd=end_equity,
            trades=broker.closed_trades,
            tracker=tracker,
            sim_start_ms=sim_start_ms,
            sim_end_ms=sim_end_ms,
            annualization_days=self.annualization_days,
        )
        summary["exit_reasons"] = self._count_exit_reasons(broker)
        summary["total_funding_usd"] = round(broker.total_funding_usd, 2)
        if broker.closed_trades:
            summary["avg_mfe_pct"] = round(sum(t.mfe_pct for t in broker.closed_trades) / len(broker.closed_trades), 2)
            summary["avg_mae_pct"] = round(sum(t.mae_pct for t in broker.closed_trades) / len(broker.closed_trades), 2)
            summary["total_ratchet_triggers"] = sum(t.ratchet_triggers_count for t in broker.closed_trades)
        else:
            summary["avg_mfe_pct"] = 0.0
            summary["avg_mae_pct"] = 0.0
            summary["total_ratchet_triggers"] = 0
        if include_trades:
            summary["trades"] = [
                {
                    "symbol": t.symbol,
                    "side": t.side,
                    "entry_price": round(t.entry_price, 6),
                    "exit_price": round(t.exit_price, 6),
                    "qty": round(t.qty, 6),
                    "notional_usd": round(t.qty * t.entry_price, 2),
                    "hold_h": round(max(0.0, (t.exit_ts_ms - t.entry_ts_ms) / 3_600_000.0), 1),
                    "mfe_pct": round(t.mfe_pct, 2),
                    "mfe_usd": round(t.mfe_usd, 2),
                    "mae_pct": round(t.mae_pct, 2),
                    "mae_usd": round(t.mae_usd, 2),
                    "ratchets": t.ratchet_triggers_count,
                    "stage": t.final_trail_stage_name or f"L{t.final_trail_stage}",
                    "net_pnl_usd": round(t.net_pnl_usd + t.funding_usd, 2),
                    "net_pct_entry": round(((t.net_pnl_usd + t.funding_usd) / max(1e-9, t.qty * t.entry_price)) * 100.0, 2),
                    "reason": t.exit_reason,
                    "detail": t.exit_detail,
                }
                for t in broker.closed_trades
            ]
        return summary

    @staticmethod
    def _count_exit_reasons(broker: SimExecutionBroker) -> Dict[str, int]:
        counts: Dict[str, int] = {}
        for tr in broker.closed_trades:
            counts[tr.exit_reason] = counts.get(tr.exit_reason, 0) + 1
        return counts
