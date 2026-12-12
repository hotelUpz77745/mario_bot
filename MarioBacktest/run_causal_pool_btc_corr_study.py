# Path: MarioBacktest/run_causal_pool_btc_corr_study.py
# Role: Исследование связи BTC-корреляции (методика CHERRY_ROD) с доходностью Alpha14 по 32 монетам + строго каузальный Walk-Forward отбор пула без look-ahead

from __future__ import annotations

import copy
import gc
import math
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np

os.environ["MARIO_BACKTEST"] = "1"
ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from MarioBot.ANALYTICS.equity_tracker import EquityTracker
from MarioBot.ANALYTICS.metrics_engine import AnalyticsMetricsEngine
from MarioBot.ANALYTICS.report_formatter import ReportFormatter
from MarioBot.CORE.candle_aggregator import timeframe_to_ms
from MarioBot.CORE.config_loader import StrategyPassport, StrictConfigLoader
from MarioBot.CORE.models import Candle, ExitReasonType, OpenPosition, SignalEvent
from MarioBot.CORE.orchestrator import TradeEngineOrchestrator
from MarioBot.CORE.STRATEGY.base_signal_plugin import BaseSignalPlugin
from MarioBot.CORE.STRATEGY.pool_selector import PoolSelectorConfig, WalkForwardPoolSelector
from MarioBot.CORE.STRATEGY.signal_registry import SignalPluginRegistry
from MarioBacktest.ENGINE.sim_broker import SimExecutionBroker
from MarioBacktest.ENGINE.tournament_runner import TournamentRunner
from MarioBacktest.ENGINE.vision_parser import Aligned1mDataset
from MarioBacktest.run_tier1_tier2_pool_study import (
    TIER1_14,
    TIER1_PLUS_TIER2_32,
    TIER2_18,
    _attach_funding_multi,
    _slice_dataset,
)
from MarioBacktest.run_trailing_and_sizing_study import _enable_pure_gmm_memoization


def _extract_daily_series(blocks: List[Tuple[int, int, Dict[str, Candle], np.ndarray]], symbols: Sequence[str]) -> Tuple[List[int], Dict[str, np.ndarray], Dict[str, np.ndarray], Dict[str, np.ndarray]]:
    """Агрегирует 4H блоки в строго выровненные дневные (00:00 UTC) массивы Close, QuoteVol, Range%."""
    day_data: Dict[int, Dict[str, Tuple[float, float, float, float]]] = {}
    for _s, _e, b_candles, _bo in blocks:
        for sym, c in b_candles.items():
            d_idx = (c.close_ts_ms - 1) // 86_400_000
            dm = day_data.setdefault(d_idx, {})
            prev = dm.get(sym)
            qv = c.volume * c.close
            if prev is None:
                dm[sym] = (c.high, c.low, c.close, qv)
            else:
                dm[sym] = (max(prev[0], c.high), min(prev[1], c.low), c.close, prev[3] + qv)
    days = sorted(day_data.keys())
    n_d = len(days)
    closes: Dict[str, np.ndarray] = {s: np.full(n_d, np.nan, dtype=np.float64) for s in symbols}
    qvols: Dict[str, np.ndarray] = {s: np.zeros(n_d, dtype=np.float64) for s in symbols}
    rngs: Dict[str, np.ndarray] = {s: np.full(n_d, np.nan, dtype=np.float64) for s in symbols}
    for i, d in enumerate(days):
        for sym, (hi, lo, cl, qv) in day_data[d].items():
            if sym in closes and cl > 0.0:
                closes[sym][i] = cl
                qvols[sym][i] = qv
                rngs[sym][i] = max(0.0, (hi - lo) / cl)
    return days, closes, qvols, rngs


def _pearson(x: Sequence[float], y: Sequence[float]) -> float:
    ax, ay = np.asarray(x, dtype=np.float64), np.asarray(y, dtype=np.float64)
    if ax.shape[0] < 5 or ax.shape[0] != ay.shape[0]:
        return 0.0
    sx, sy = float(np.std(ax)), float(np.std(ay))
    if sx <= 1e-12 or sy <= 1e-12:
        return 0.0
    c = float(np.cov(ax, ay, ddof=0)[0, 1]) / (sx * sy)
    return 0.0 if math.isnan(c) else c


def _spearman(x: Sequence[float], y: Sequence[float]) -> float:
    if len(x) < 5 or len(x) != len(y):
        return 0.0
    rx = np.argsort(np.argsort(np.asarray(x, dtype=np.float64)))
    ry = np.argsort(np.argsort(np.asarray(y, dtype=np.float64)))
    return _pearson(rx.astype(np.float64), ry.astype(np.float64))


def _btc_corr_stats(sym_cl: np.ndarray, btc_cl: np.ndarray, qvol: np.ndarray, rng: np.ndarray, er_win: int = 14) -> Optional[Dict[str, float]]:
    """Метрики CHERRY_ROD (Pearson BTC corr, beta, vol%) + ER и ATR% строго по выровненному окну."""
    mask = np.isfinite(sym_cl) & np.isfinite(btc_cl) & (sym_cl > 0.0) & (btc_cl > 0.0)
    idx = np.flatnonzero(mask)
    if idx.shape[0] < 20:
        return None
    sc = sym_cl[idx]
    bc = btc_cl[idx]
    consec = idx[1:] == (idx[:-1] + 1)
    r_s = ((sc[1:] - sc[:-1]) / sc[:-1])[consec]
    r_b = ((bc[1:] - bc[:-1]) / bc[:-1])[consec]
    if r_s.shape[0] < 15:
        return None
    std_s, std_b = float(np.std(r_s)), float(np.std(r_b))
    var_b = std_b * std_b
    if std_s <= 1e-12 or var_b <= 1e-12:
        return None
    cov = float(np.cov(r_s, r_b, ddof=0)[0, 1])
    corr = cov / (std_s * std_b)
    beta = cov / var_b
    diffs = np.abs(np.diff(sc))
    ers: List[float] = []
    for k in range(er_win, sc.shape[0]):
        den = float(np.sum(diffs[k - er_win : k]))
        if den > 0.0:
            ers.append(abs(float(sc[k] - sc[k - er_win])) / den)
    return {
        "days": int(idx.shape[0]),
        "corr_btc": round(float(corr), 4),
        "beta_btc": round(float(beta), 3),
        "daily_vol_pct": round(std_s * 100.0, 2),
        "med_range_pct": round(float(np.nanmedian(rng[idx])) * 100.0, 2),
        "avg_er": round(float(np.mean(ers)) if ers else 0.0, 4),
        "avg_qvol_m": round(float(np.mean(qvol[idx])) / 1e6, 2),
    }


def _run_sim_with_blocks(
    runner: Any,
    passport: StrategyPassport,
    ds: Aligned1mDataset,
    warmup_blocks: List[Tuple[int, int, Dict[str, Candle], np.ndarray]],
    sim_blocks: List[Tuple[int, int, Dict[str, Candle], np.ndarray]],
    all_sym_to_idx: Dict[str, int],
    plugin_factory: Optional[Callable[[StrategyPassport], BaseSignalPlugin]] = None,
    include_trades: bool = False,
) -> Dict[str, Any]:
    """Точная 1m-симуляция на заранее агрегированных блоках (идентична BacktestRunner, без пересборки кэша)."""
    broker = SimExecutionBroker(
        passport.capital.start_balance_usd, passport.capital.leverage,
        runner.taker_fee_rate, runner.maker_fee_rate, runner.slippage_rate, runner.tp_slippage_rate,
    )
    plugin = plugin_factory(passport) if plugin_factory is not None else SignalPluginRegistry.create(passport)
    orchestrator = TradeEngineOrchestrator(passport=passport, spec_manager=runner.spec_manager, broker=broker, signal_plugin=plugin)
    tracker = EquityTracker(passport.capital.start_balance_usd)
    active_indices = [(s, all_sym_to_idx[s]) for s in passport.symbols if s in all_sym_to_idx]
    bench_sym = passport.market_sentinel.benchmark_symbol

    orchestrator.set_trading_enabled(False)
    for _s, _e, b_candles, _bo in warmup_blocks:
        if bench_sym and bench_sym in b_candles:
            orchestrator.on_benchmark_candle(b_candles[bench_sym])
        for sym, _col in active_indices:
            bar = b_candles.get(sym)
            if bar is not None:
                orchestrator.on_candle_close(sym, bar)

    orchestrator.set_trading_enabled(True)
    s_ts, s_valid = ds.sim_ts_ms, ds.sim_valid
    s_fr, s_fm = ds.sim_funding_rates, ds.sim_funding_mask
    t_len = int(s_ts.shape[0])
    prev_candles: Optional[Dict[str, Candle]] = None

    block_funding: List[List[Tuple[str, int, float]]] = []
    if s_fr is not None and s_fm is not None:
        for s_i, e_i, _bc, _bo in sim_blocks:
            ev: List[Tuple[str, int, float]] = []
            if np.any(s_fm[s_i:e_i]):
                for off in np.flatnonzero(s_fm[s_i:e_i]).tolist():
                    ai = s_i + off
                    ts_ev = int(s_ts[ai])
                    for sym, col in active_indices:
                        rt = float(s_fr[ai, col])
                        if rt != 0.0:
                            ev.append((sym, ts_ev, rt))
            block_funding.append(ev)

    for blk_idx, (s_i, e_i, b_candles, block_ohlcv) in enumerate(sim_blocks):
        if block_funding:
            for sym_f, ts_f, rt_f in block_funding[blk_idx]:
                orchestrator.on_funding_rate(sym_f, rt_f)
                if sym_f in broker.positions:
                    bf = b_candles.get(sym_f)
                    mpx = bf.open if bf is not None else broker.last_close_prices.get(sym_f, broker.positions[sym_f].entry_price)
                    broker.apply_funding(sym_f, ts_f, rt_f, mpx)
        if prev_candles is not None:
            if bench_sym and bench_sym in prev_candles:
                orchestrator.on_benchmark_candle(prev_candles[bench_sym])
            for sym, _col in active_indices:
                pb = prev_candles.get(sym)
                if pb is not None:
                    orchestrator.on_candle_close(sym, pb)
        if broker.pending_orders or broker.pending_closes or broker.pending_scale_ins:
            for sym, col in active_indices:
                if sym not in broker.pending_orders and sym not in broker.pending_closes and sym not in broker.pending_scale_ins:
                    continue
                vc = s_valid[s_i:e_i, col]
                if np.any(vc):
                    fp = int(np.flatnonzero(vc)[0])
                    broker.fill_pending_at_minute_open(sym, int(s_ts[s_i + fp]), float(block_ohlcv[fp, col, 0]))
        if broker.positions:
            trig = [(sym, col) for sym, col in active_indices if sym in broker.positions and runner._pos_triggered_in_block(broker.positions[sym], b_candles.get(sym))]
            if trig:
                for k in range(e_i - s_i):
                    t_ms = int(s_ts[s_i + k])
                    for sym, col in trig:
                        if sym not in broker.positions or not bool(s_valid[s_i + k, col]):
                            continue
                        row = block_ohlcv[k, col]
                        broker.process_1m_bar(sym, t_ms, float(row[0]), float(row[1]), float(row[2]), float(row[3]))
                    if not any(sym in broker.positions for sym, _c in trig):
                        break
            for sym, pos in broker.positions.items():
                bar = b_candles.get(sym)
                if bar is not None:
                    pos.update_price_extremes(bar.high)
                    pos.update_price_extremes(bar.low)
                    broker.last_close_prices[sym] = bar.low if pos.side == "LONG" else bar.high
            tracker.record(int(s_ts[e_i - 1]), broker.get_equity_usd(), record_curve_point=False)
        for sym, _col in active_indices:
            bar = b_candles.get(sym)
            if bar is not None:
                broker.last_close_prices[sym] = bar.close
        tracker.record(int(s_ts[e_i - 1]), broker.get_equity_usd(), record_curve_point=True)
        prev_candles = b_candles

    if prev_candles is not None and t_len > 0:
        if bench_sym and bench_sym in prev_candles:
            orchestrator.on_benchmark_candle(prev_candles[bench_sym])
        for sym, _col in active_indices:
            pb = prev_candles.get(sym)
            if pb is not None:
                orchestrator.on_candle_close(sym, pb)

    sim_start_ms = int(s_ts[0]) if t_len > 0 else 0
    sim_end_ms = int(s_ts[-1]) + 60_000 if t_len > 0 else 0
    broker.force_close_all(sim_end_ms)
    end_eq = broker.get_equity_usd()
    tracker.record(sim_end_ms, end_eq, record_curve_point=True)
    snap = AnalyticsMetricsEngine.compute(
        strategy_id=passport.strategy_id,
        start_balance_usd=passport.capital.start_balance_usd,
        end_equity_usd=end_eq,
        trades=broker.closed_trades,
        tracker=tracker,
        sim_start_ms=sim_start_ms,
        sim_end_ms=sim_end_ms,
        annualization_days=runner.annualization_days,
    )
    sb = float(snap["start_balance_usd"])
    roi = ((end_eq - sb) / sb) * 100.0
    mdd = float(snap["max_drawdown_pct"])
    days = max(1.0, (sim_end_ms - sim_start_ms) / 86_400_000.0)
    yrs = days / 365.0
    cagr = ((max(end_eq, 1.0) / sb) ** (1.0 / yrs) - 1.0) * 100.0 if yrs >= 0.8 else roi
    out: Dict[str, Any] = {
        "end_eq": round(end_eq, 2), "roi_pct": round(roi, 2), "max_dd_pct": round(mdd, 2),
        "min_eq": round(float(snap["min_equity_usd"]), 2), "calmar": round((cagr / mdd) if mdd > 0.0 else 0.0, 2),
        "pf": round(float(snap["profit_factor"]), 2), "wr_pct": round(float(snap["winrate_pct"]), 1),
        "trades": int(snap["total_trades"]), "funding": round(float(broker.total_funding_usd), 2),
    }
    if include_trades:
        out["trades_list"] = [
            {"entry_ts_ms": t.entry_ts_ms, "exit_ts_ms": t.exit_ts_ms, "net_pnl_usd": t.net_pnl_usd + t.funding_usd}
            for t in broker.closed_trades
        ]
    return out


class CausalDynamicPoolPlugin(BaseSignalPlugin):
    """Строго каузальная обёртка поверх MarkovPureSignalPlugin: обновляет все 32 монеты, открывает только входящие в активный OOS-пул."""

    def __init__(self, inner: BaseSignalPlugin, pool_schedule: Dict[int, set[str]], fallback_pool: Sequence[str]):
        self.inner = inner
        self.pool_days = sorted(pool_schedule.keys())
        self.pool_schedule = pool_schedule
        self.fallback = set(fallback_pool)

    def _pool_for_ts(self, close_ts_ms: int) -> set[str]:
        day_idx = (close_ts_ms - 1) // 86_400_000
        chosen: Optional[set[str]] = None
        for d in self.pool_days:
            if d <= day_idx:
                chosen = self.pool_schedule[d]
            else:
                break
        return chosen if chosen is not None else self.fallback

    def update_and_evaluate(self, symbol: str, candle: Candle) -> Optional[SignalEvent]:
        sig = self.inner.update_and_evaluate(symbol, candle)
        if sig is None:
            return None
        if symbol not in self._pool_for_ts(candle.close_ts_ms):
            return None
        return sig

    def check_exit(self, symbol: str, candle: Candle, open_pos: OpenPosition) -> Optional[ExitReasonType]:
        return self.inner.check_exit(symbol, candle, open_pos)

    def check_scale_in(self, symbol: str, candle: Candle, open_pos: OpenPosition) -> Optional[float]:
        return self.inner.check_scale_in(symbol, candle, open_pos)

    def get_atr(self, symbol: str) -> Optional[float]:
        return getattr(self.inner, "get_atr", lambda _s: None)(symbol)

    def consume_pending_scan(self, symbol: str) -> Optional[Dict[str, Any]]:
        return getattr(self.inner, "consume_pending_scan", lambda _s: None)(symbol)


def _build_causal_schedules(
    days: List[int],
    closes: Dict[str, np.ndarray],
    qvols: Dict[str, np.ndarray],
    rngs: Dict[str, np.ndarray],
    all_blocks: List[Tuple[int, int, Dict[str, Candle], np.ndarray]],
    sim_start_day: int,
    standalone_trades: Dict[str, List[Dict[str, Any]]],
    rebalance_days: int = 90,
) -> Tuple[Dict[str, Dict[int, set[str]]], Dict[str, Any]]:
    """Строит строго каузальные (без look-ahead) расписания активного пула для всех правил отбора."""
    wf_mario = WalkForwardPoolSelector(
        PoolSelectorConfig(rebalance_days, 45, 180, 14, 0.015, 5_000_000.0),
        TIER1_PLUS_TIER2_32,
    )
    for _s, _e, b_candles, _bo in all_blocks:
        for sym, c in b_candles.items():
            if sym != "BTCUSDT":
                wf_mario.update_bar(sym, c.close_ts_ms, c.high, c.low, c.close, c.volume)

    day_to_pos = {d: i for i, d in enumerate(days)}
    btc_cl = closes["BTCUSDT"]
    rebal_points = [d for d in range(sim_start_day, days[-1] + 1, rebalance_days)]
    rules = (
        "WF_MARIO_TOP14",
        "WF_CHERRY_CORR_TOP14",
        "WF_HIGH_CORR_TOP14",
        "WF_LOW_MID_CORR_TOP14",
        "WF_HIGH_ER_LOWCORR_TOP14",
        "WF_PAST_PF_180D_TOP14",
        "WF_PAST_PF_365D_TOP14",
        "WF_PAST_PF_180D_TOP19",
    )
    schedules: Dict[str, Dict[int, set[str]]] = {r: {} for r in rules}
    snapshots: Dict[str, List[Dict[str, Any]]] = {r: [] for r in rules}

    wf_step = WalkForwardPoolSelector(
        PoolSelectorConfig(rebalance_days, 45, 180, 14, 0.015, 5_000_000.0),
        TIER1_PLUS_TIER2_32,
    )
    blk_ptr = 0
    for r_day in rebal_points:
        r_ms = (r_day * 86_400_000)
        while blk_ptr < len(all_blocks):
            b_candles = all_blocks[blk_ptr][2]
            sample_c = next(iter(b_candles.values()), None)
            if sample_c is not None and sample_c.close_ts_ms > r_ms:
                break
            for sym, c in b_candles.items():
                if sym != "BTCUSDT":
                    wf_step.update_bar(sym, c.close_ts_ms, c.high, c.low, c.close, c.volume)
            blk_ptr += 1

        # 1. Mario WalkForwardPoolSelector strictly up to day < r_day
        m_scores = wf_step.score_universe()
        schedules["WF_MARIO_TOP14"][r_day] = {s.symbol for s in m_scores[:14]} if m_scores else set(TIER1_14)

        # 2. Daily rolling window [r_day - 180 .. r_day) strictly in the past!
        end_pos = max(0, day_to_pos.get(r_day, len(days)))
        s180 = max(0, end_pos - 180)
        metrics: List[Dict[str, Any]] = []
        for sym in TIER1_PLUS_TIER2_32:
            st = _btc_corr_stats(closes[sym][s180:end_pos], btc_cl[s180:end_pos], qvols[sym][s180:end_pos], rngs[sym][s180:end_pos])
            if st is None or st["days"] < 45 or st["avg_qvol_m"] < 5.0:
                continue
            st["symbol"] = sym
            metrics.append(st)

        if not metrics:
            for r in rules[1:]:
                schedules[r][r_day] = set(TIER1_14)
            continue

        # CHERRY_ROD WalkForwardScreener adapted score: Corr / (Vol% * max(0.8, Beta))
        cherry = [m for m in metrics if m["corr_btc"] >= 0.45 and 0.50 <= m["beta_btc"] <= 2.2]
        cherry_s = sorted(cherry, key=lambda x: x["corr_btc"] / (max(0.5, x["daily_vol_pct"]) * max(0.8, x["beta_btc"])), reverse=True)
        schedules["WF_CHERRY_CORR_TOP14"][r_day] = {m["symbol"] for m in (cherry_s[:14] or metrics[:14])}

        hi_corr = sorted(metrics, key=lambda x: x["corr_btc"], reverse=True)
        schedules["WF_HIGH_CORR_TOP14"][r_day] = {m["symbol"] for m in hi_corr[:14]}

        lo_corr = sorted(metrics, key=lambda x: x["corr_btc"])
        schedules["WF_LOW_MID_CORR_TOP14"][r_day] = {m["symbol"] for m in lo_corr[:14]}

        er_lc = sorted(metrics, key=lambda x: (x["avg_er"] * min(x["med_range_pct"], 10.0)) / max(0.35, x["corr_btc"]), reverse=True)
        schedules["WF_HIGH_ER_LOWCORR_TOP14"][r_day] = {m["symbol"] for m in er_lc[:14]}

        for label, win_d, top_k in [("WF_PAST_PF_180D_TOP14", 180, 14), ("WF_PAST_PF_365D_TOP14", 365, 14), ("WF_PAST_PF_180D_TOP19", 180, 19)]:
            cut_lo = r_ms - win_d * 86_400_000
            past_scores: List[Tuple[float, str]] = []
            for sym in TIER1_PLUS_TIER2_32:
                trs = [t for t in standalone_trades.get(sym, []) if cut_lo <= t["exit_ts_ms"] <= r_ms]
                if len(trs) < 3:
                    continue
                wins = sum(t["net_pnl_usd"] for t in trs if t["net_pnl_usd"] > 0)
                loss = sum(-t["net_pnl_usd"] for t in trs if t["net_pnl_usd"] < 0)
                pf = wins / max(1.0, loss)
                net = wins - loss
                past_scores.append((pf + 0.002 * net, sym))
            past_scores.sort(reverse=True)
            chosen = {s for _, s in past_scores[:top_k]}
            schedules[label][r_day] = chosen if len(chosen) >= 8 else set(TIER1_14)

        for r in rules:
            dt_iso = datetime.fromtimestamp(r_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
            t2_cnt = sum(1 for s in schedules[r][r_day] if s in TIER2_18)
            snapshots[r].append({"date": dt_iso, "t2_count": t2_cnt, "pool": sorted(schedules[r][r_day])})

    return schedules, {"rebalance_days": rebalance_days, "snapshots": snapshots}


def _factor_correlations(coin_rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    factors = ["corr_btc_5y", "corr_btc_6m", "beta_btc_5y", "daily_vol_pct", "med_range_pct", "avg_er", "avg_qvol_m", "days"]
    pfs = [r["solo_5y"]["pf"] for r in coin_rows]
    nets = [r["solo_5y"]["net_usd"] for r in coin_rows]
    out: List[Dict[str, Any]] = []
    for f in factors:
        vals = [float(r[f]) for r in coin_rows]
        out.append({
            "factor": f,
            "pearson_vs_5y_pf": round(_pearson(vals, pfs), 4),
            "spearman_vs_5y_pf": round(_spearman(vals, pfs), 4),
            "pearson_vs_5y_net": round(_pearson(vals, nets), 4),
            "spearman_vs_5y_net": round(_spearman(vals, nets), 4),
        })
    return sorted(out, key=lambda x: abs(x["spearman_vs_5y_pf"]), reverse=True)


def main() -> None:
    _enable_pure_gmm_memoization()
    bt_dir = Path(__file__).resolve().parent
    alt_1m_dir = (bt_dir.parent.parent / "MarioGrid" / "MarioGridBacktest" / "CACHE" / "alt_pool_1m").resolve()
    alt_fund_dir = (bt_dir.parent.parent / "MarioGrid" / "MarioGridBacktest" / "CACHE" / "alt_pool_funding").resolve()
    tr = TournamentRunner(bt_dir)
    if alt_1m_dir not in tr.parser.extra_cache_dirs:
        tr.parser.extra_cache_dirs.append(alt_1m_dir)

    app_cfg = tr.app_cfg
    base_slot = copy.deepcopy(app_cfg["active_strategies"]["markov_alpha_top14_main"])
    raw_a14 = StrictConfigLoader.read_json(tr.bot_dir / str(app_cfg["paths"]["strategies_dir"]) / "markov_pure_4h_gmm_conf_antichop_exit_sw_sl5_top14_r15.json")
    funding_dirs = [alt_fund_dir, bt_dir / "DATA" / "cache_funding", bt_dir / "CACHE" / "funding"]

    all_syms = sorted(set(TIER1_PLUS_TIER2_32) | {"BTCUSDT"})
    print(f"Loading 5Y dataset for {len(all_syms)} symbols...", flush=True)
    t0 = time.perf_counter()
    ds_5y = _attach_funding_multi(tr.load_dataset_for_dates(all_syms, "2021-11-01", "2026-12-07", warmup_days=220, skip_download=True), funding_dirs)
    print(f"Loaded in {time.perf_counter()-t0:.1f}s | rows={len(ds_5y.sim_ts_ms):,}", flush=True)

    tf_ms = timeframe_to_ms("4h")
    sym_to_idx = {s: i for i, s in enumerate(ds_5y.symbols)}
    all_indices = [(s, sym_to_idx[s]) for s in all_syms]
    print("Pre-aggregating 4H blocks once for all 33 symbols (5Y + 6M)...", flush=True)
    tp0 = time.perf_counter()
    w_blk_5y, s_blk_5y = tr.runner._get_blocks(ds_5y, tf_ms, all_indices)
    ds_6m = _slice_dataset(ds_5y, datetime(2026, 6, 7, 0, 0, tzinfo=timezone.utc))
    w_blk_6m, s_blk_6m = tr.runner._get_blocks(ds_6m, tf_ms, all_indices)
    print(f"Pre-aggregated 5Y+6M blocks in {time.perf_counter()-tp0:.1f}s", flush=True)

    # Part 1: Daily series + CHERRY_ROD BTC correlation + standalone Alpha14 per-coin profile
    all_blocks = w_blk_5y + s_blk_5y
    days, closes, qvols, rngs = _extract_daily_series(all_blocks, all_syms)
    sim_start_day = (int(ds_5y.sim_ts_ms[0]) - 1) // 86_400_000
    d_6m = (int(ds_6m.sim_ts_ms[0]) - 1) // 86_400_000
    pos_sim = int(np.searchsorted(days, sim_start_day))
    pos_6m = int(np.searchsorted(days, d_6m))

    out_json = tr.reports_dir / "causal_pool_btc_corr_study.json"
    print("\n=== PART 1: Standalone Alpha14 & CHERRY_ROD BTC Correlation across 32 coins ===", flush=True)
    coin_rows: List[Dict[str, Any]] = []
    standalone_trades: Dict[str, List[Dict[str, Any]]] = {}
    for sym in TIER1_PLUS_TIER2_32:
        sl = copy.deepcopy(base_slot)
        sl["symbols"] = [sym]
        sl["max_open_positions"] = 1
        pr = copy.deepcopy(raw_a14)
        pr["portfolio_risk"]["max_same_side_positions"] = 1
        pr["portfolio_risk"]["max_portfolio_risk_ratio"] = 0.25
        p_solo = StrictConfigLoader.parse_strategy_passport(pr, slot_cfg=sl, slot_id=f"SOLO_{sym}")
        r5 = _run_sim_with_blocks(tr.runner, p_solo, ds_5y, w_blk_5y, s_blk_5y, sym_to_idx, include_trades=True)
        standalone_trades[sym] = r5.pop("trades_list", [])
        r6 = _run_sim_with_blocks(tr.runner, p_solo, ds_6m, w_blk_6m, s_blk_6m, sym_to_idx)
        st_5y = _btc_corr_stats(closes[sym][pos_sim:], closes["BTCUSDT"][pos_sim:], qvols[sym][pos_sim:], rngs[sym][pos_sim:]) or {}
        st_6m = _btc_corr_stats(closes[sym][pos_6m:], closes["BTCUSDT"][pos_6m:], qvols[sym][pos_6m:], rngs[sym][pos_6m:]) or {}
        row = {
            "symbol": sym, "tier": "T1" if sym in TIER1_14 else "T2",
            "days": st_5y.get("days", 0), "corr_btc_5y": st_5y.get("corr_btc", 0.0), "corr_btc_6m": st_6m.get("corr_btc", 0.0),
            "beta_btc_5y": st_5y.get("beta_btc", 0.0), "daily_vol_pct": st_5y.get("daily_vol_pct", 0.0),
            "med_range_pct": st_5y.get("med_range_pct", 0.0), "avg_er": st_5y.get("avg_er", 0.0), "avg_qvol_m": st_5y.get("avg_qvol_m", 0.0),
            "solo_5y": {"net_usd": round(r5["end_eq"] - 1000.0, 2), **r5},
            "solo_6m": {"net_usd": round(r6["end_eq"] - 1000.0, 2), **r6},
        }
        coin_rows.append(row)
        print(
            f"  [{row['tier']}] {sym:13s} | corr5Y={row['corr_btc_5y']:+.3f} corr6M={row['corr_btc_6m']:+.3f} beta={row['beta_btc_5y']:4.2f} "
            f"ER={row['avg_er']:.3f} | 5Y Net=${row['solo_5y']['net_usd']:+8.2f} PF={row['solo_5y']['pf']:4.2f} "
            f"| 6M Net=${row['solo_6m']['net_usd']:+7.2f} PF={row['solo_6m']['pf']:4.2f}",
            flush=True,
        )

    factor_corrs = _factor_correlations(coin_rows)
    print("\n=== FACTOR CORRELATIONS vs Alpha14 5Y Profitability (32 coins) ===", flush=True)
    for fc in factor_corrs:
        print(f"  {fc['factor']:16s} | Spearman_PF={fc['spearman_vs_5y_pf']:+.4f} | Pearson_PF={fc['pearson_vs_5y_pf']:+.4f} | Spearman_Net={fc['spearman_vs_5y_net']:+.4f}", flush=True)

    # Part 2: Strict Causal Walk-Forward Backtests (Zero look-ahead)
    schedules, wf_meta = _build_causal_schedules(days, closes, qvols, rngs, all_blocks, sim_start_day, standalone_trades, rebalance_days=90)
    ReportFormatter.export_json(out_json, {
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "factor_correlations": factor_corrs,
        "coin_profiles": sorted(coin_rows, key=lambda x: x["solo_5y"]["net_usd"], reverse=True),
        "walk_forward_results": [],
        "wf_meta": wf_meta,
    })

    print("Pre-aggregating IS 3Y + OOS 2Y blocks for Part 2...", flush=True)
    tr.runner._blocks_cache.clear()
    ds_is = _slice_dataset(ds_5y, datetime(2021, 11, 1, 0, 0, tzinfo=timezone.utc), datetime(2024, 10, 31, 23, 59, tzinfo=timezone.utc))
    ds_oos = _slice_dataset(ds_5y, datetime(2024, 11, 1, 0, 0, tzinfo=timezone.utc))
    w_blk_is, s_blk_is = tr.runner._get_blocks(ds_is, tf_ms, all_indices)
    w_blk_oos, s_blk_oos = tr.runner._get_blocks(ds_oos, tf_ms, all_indices)

    static_tests = [
        ("BENCH_STATIC_T1_14", TIER1_14, 0.10, 5, None),
        ("BENCH_STATIC_ALL_32", TIER1_PLUS_TIER2_32, 0.10, 5, None),
    ]
    causal_tests = [(r, TIER1_PLUS_TIER2_32, (0.13 if "TOP19" in r else 0.10), (6 if "TOP19" in r else 5), schedules[r]) for r in schedules]
    causal_tests.append(("WF_MARIO_TOP14_PR13_ss6", TIER1_PLUS_TIER2_32, 0.13, 6, schedules["WF_MARIO_TOP14"]))
    causal_tests.append(("WF_CHERRY_CORR_TOP14_PR13_ss6", TIER1_PLUS_TIER2_32, 0.13, 6, schedules["WF_CHERRY_CORR_TOP14"]))
    causal_tests.append(("WF_HIGH_ER_LOWCORR_TOP14_PR13_ss6", TIER1_PLUS_TIER2_32, 0.13, 6, schedules["WF_HIGH_ER_LOWCORR_TOP14"]))

    print("\n=== PART 2: Strict Causal Walk-Forward Portfolio Results (Sorted 5Y later) ===", flush=True)
    wf_rows: List[Dict[str, Any]] = []
    for name, syms, pr_cap, ss_cap, sched in static_tests + causal_tests:
        sl = copy.deepcopy(base_slot)
        sl["symbols"] = list(syms)
        sl["max_open_positions"] = 10
        pr = copy.deepcopy(raw_a14)
        pr["portfolio_risk"]["max_portfolio_risk_ratio"] = pr_cap
        pr["portfolio_risk"]["max_same_side_positions"] = ss_cap
        p_obj = StrictConfigLoader.parse_strategy_passport(pr, slot_cfg=sl, slot_id=name)

        def _make_pl(pas: StrategyPassport, _sc: Any = sched) -> BaseSignalPlugin:
            inner = SignalPluginRegistry.create(pas)
            return CausalDynamicPoolPlugin(inner, _sc, TIER1_14) if _sc is not None else inner

        t_s = time.perf_counter()
        r6 = _run_sim_with_blocks(tr.runner, p_obj, ds_6m, w_blk_6m, s_blk_6m, sym_to_idx, _make_pl)
        r5 = _run_sim_with_blocks(tr.runner, p_obj, ds_5y, w_blk_5y, s_blk_5y, sym_to_idx, _make_pl)
        ris = _run_sim_with_blocks(tr.runner, p_obj, ds_is, w_blk_is, s_blk_is, sym_to_idx, _make_pl)
        roos = _run_sim_with_blocks(tr.runner, p_obj, ds_oos, w_blk_oos, s_blk_oos, sym_to_idx, _make_pl)
        wf_rows.append({"id": name, "port_risk": pr_cap, "same_side": ss_cap, "5y": r5, "is_3y": ris, "oos_2y": roos, "6m": r6})
        print(
            f"  [{name:34s}] 5Y=${r5['end_eq']:9,.2f} DD={r5['max_dd_pct']:5.2f}% Cal={r5['calmar']:4.2f} PF={r5['pf']:4.2f} "
            f"| IS=${ris['end_eq']:7,.2f} | OOS=${roos['end_eq']:7,.2f} | 6M=${r6['end_eq']:7,.2f} ({r6['roi_pct']:+6.1f}%) [{time.perf_counter()-t_s:.1f}s]",
            flush=True,
        )
        ReportFormatter.export_json(out_json, {
            "generated_utc": datetime.now(timezone.utc).isoformat(),
            "factor_correlations": factor_corrs,
            "coin_profiles": sorted(coin_rows, key=lambda x: x["solo_5y"]["net_usd"], reverse=True),
            "walk_forward_results": sorted(wf_rows, key=lambda x: x["5y"]["end_eq"], reverse=True),
            "wf_meta": wf_meta,
        })
    print(f"\nSaved -> {out_json}", flush=True)
    del ds_5y, ds_is, ds_oos, ds_6m
    gc.collect()


if __name__ == "__main__":
    main()
