# Path: MarioBacktest/run_portfolio_ma_study.py
# Role: Исследование портфельного MA-автоклозера (5%/10%/15%/20%, smoothed_drawdown vs ma_crossover) на Nov26-Dec15 и 5Y

from __future__ import annotations

import argparse
import copy
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import sys
import time
from typing import Any, Dict, List, Optional, Tuple
import numpy as np

os.environ["MARIO_BACKTEST"] = "1"
ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from MarioBot.CORE.config_loader import StrategyPassport, StrictConfigLoader
from MarioBot.CORE.spec_manager import SpecManager
from MarioBacktest.ENGINE.backtest_runner import BacktestRunner
from MarioBacktest.ENGINE.funding_parser import BinanceFundingRateParser
from MarioBacktest.ENGINE.tournament_runner import date_str_to_utc_ms
from MarioBacktest.ENGINE.vision_parser import Aligned1mDataset, BinanceVision1mParser
from MarioBacktest.run_trailing_and_sizing_study import _enable_pure_gmm_memoization


MARIO_DIR = ROOT_DIR / "MarioBot"
PAPER_DIR = ROOT_DIR / "MarioPaper"
BT_DIR = ROOT_DIR / "MarioBacktest"
MARIOGRID_CACHE_DIR = ROOT_DIR.parent / "MarioGrid" / "MarioGridBacktest" / "CACHE"
DEC_1M_DIR = MARIOGRID_CACHE_DIR / "head2head_nov26_dec15_1m"
DEC_FUND_DIR = MARIOGRID_CACHE_DIR / "head2head_nov26_dec15_funding"
CHERRY_1M_DIR = ROOT_DIR.parent / "CHERRY_ROD" / "CherryRodBacktest" / "DATA" / "cache_1m"
FIVE_Y_1M_DIR = BT_DIR / "DATA" / "cache_1m"
FIVE_Y_FUND_DIR = BT_DIR / "DATA" / "cache_funding"
REPORTS_DIR = BT_DIR / "REPORTS"

BASE_PASSPORT_PATH = MARIO_DIR / "CFG" / "strategies" / "markov_pure_4h_gmm_conf_antichop_exit_sw_sl5_top14_r15_port_ma.json"


def _attach_funding(ds: Aligned1mDataset, funding_dir: Path) -> Aligned1mDataset:
    parser = BinanceFundingRateParser(cache_dir=funding_dir, max_workers=8)
    start_ms = int(ds.sim_ts_ms[0])
    end_ms = int(ds.sim_ts_ms[-1]) + 60_000
    f_map = parser.load_universe_funding(ds.symbols, start_ms, end_ms)
    t_len = int(ds.sim_ts_ms.shape[0])
    s_len = len(ds.symbols)
    rates = np.zeros((t_len, s_len), dtype=np.float64)
    mask = np.zeros(t_len, dtype=bool)
    for col, sym in enumerate(ds.symbols):
        f_ts, f_rt = f_map.get(sym, (np.empty(0, dtype=np.int64), np.empty(0, dtype=np.float64)))
        if f_ts.shape[0] == 0:
            continue
        minute_ts = ((f_ts + 30_000) // 60_000) * 60_000
        idx = np.searchsorted(ds.sim_ts_ms, minute_ts)
        in_bounds = (idx >= 0) & (idx < t_len)
        clipped = np.minimum(np.maximum(idx, 0), t_len - 1)
        exact = in_bounds & (ds.sim_ts_ms[clipped] == minute_ts)
        if np.any(exact):
            vi = clipped[exact]
            rates[vi, col] = f_rt[exact]
            mask[vi] = True
    return Aligned1mDataset(
        symbols=ds.symbols,
        warmup_ts_ms=ds.warmup_ts_ms,
        warmup_ohlcv=ds.warmup_ohlcv,
        warmup_valid=ds.warmup_valid,
        sim_ts_ms=ds.sim_ts_ms,
        sim_ohlcv=ds.sim_ohlcv,
        sim_valid=ds.sim_valid,
        sim_funding_rates=rates,
        sim_funding_mask=mask,
    )


def _slice_dataset(
    ds: Aligned1mDataset,
    start_ms: int,
    end_exclusive_ms: int,
    warmup_days: int = 220,
) -> Aligned1mDataset:
    w_start = start_ms - (int(warmup_days) * 86_400_000)

    w0_a = int(np.searchsorted(ds.warmup_ts_ms, w_start, side="left"))
    w0_b = int(np.searchsorted(ds.warmup_ts_ms, start_ms, side="left"))
    w1_a = int(np.searchsorted(ds.sim_ts_ms, w_start, side="left"))
    w1_b = int(np.searchsorted(ds.sim_ts_ms, start_ms, side="left"))

    w_ts = (
        ds.warmup_ts_ms[w0_a:w0_b]
        if w1_b <= w1_a
        else (ds.sim_ts_ms[w1_a:w1_b] if w0_b <= w0_a else np.concatenate([ds.warmup_ts_ms[w0_a:w0_b], ds.sim_ts_ms[w1_a:w1_b]]))
    )
    w_oh = (
        ds.warmup_ohlcv[w0_a:w0_b]
        if w1_b <= w1_a
        else (ds.sim_ohlcv[w1_a:w1_b] if w0_b <= w0_a else np.concatenate([ds.warmup_ohlcv[w0_a:w0_b], ds.sim_ohlcv[w1_a:w1_b]], axis=0))
    )
    w_val = (
        ds.warmup_valid[w0_a:w0_b]
        if w1_b <= w1_a
        else (ds.sim_valid[w1_a:w1_b] if w0_b <= w0_a else np.concatenate([ds.warmup_valid[w0_a:w0_b], ds.sim_valid[w1_a:w1_b]], axis=0))
    )

    s_i0 = int(np.searchsorted(ds.sim_ts_ms, start_ms, side="left"))
    s_i1 = int(np.searchsorted(ds.sim_ts_ms, end_exclusive_ms, side="left"))

    f_rates = ds.sim_funding_rates[s_i0:s_i1] if ds.sim_funding_rates is not None else None
    f_mask = ds.sim_funding_mask[s_i0:s_i1] if ds.sim_funding_mask is not None else None

    return Aligned1mDataset(
        symbols=ds.symbols,
        warmup_ts_ms=w_ts,
        warmup_ohlcv=w_oh,
        warmup_valid=w_val,
        sim_ts_ms=ds.sim_ts_ms[s_i0:s_i1],
        sim_ohlcv=ds.sim_ohlcv[s_i0:s_i1],
        sim_valid=ds.sim_valid[s_i0:s_i1],
        sim_funding_rates=f_rates,
        sim_funding_mask=f_mask,
    )


def _build_variants(thresholds: List[float]) -> List[Tuple[str, Dict[str, Any]]]:
    variants: List[Tuple[str, Dict[str, Any]]] = [
        ("BASELINE_ALPHA14", {"enabled": False}),
    ]
    # 1. smoothed_drawdown (MA15, dd=25%, floor=0.5*thr + neighbor MA15 dd=20% & MA30 dd=25%)
    for thr in thresholds:
        pct = int(round(thr * 100))
        variants.append(
            (
                f"SDD_{pct:02d}_MA15_DD25_F50",
                {
                    "enabled": True,
                    "mode": "smoothed_drawdown",
                    "min_samples": 60,
                    "min_profit_equity_ratio": thr,
                    "min_locked_profit_equity_ratio": round(thr * 0.5, 4),
                    "ma_window_samples": 15,
                    "max_drawdown_ratio": 0.25,
                },
            )
        )
    variants.append(
        (
            "SDD_10_MA15_DD20_F50",
            {
                "enabled": True,
                "mode": "smoothed_drawdown",
                "min_samples": 60,
                "min_profit_equity_ratio": 0.10,
                "min_locked_profit_equity_ratio": 0.05,
                "ma_window_samples": 15,
                "max_drawdown_ratio": 0.20,
            },
        )
    )
    variants.append(
        (
            "SDD_10_MA30_DD25_F50",
            {
                "enabled": True,
                "mode": "smoothed_drawdown",
                "min_samples": 60,
                "min_profit_equity_ratio": 0.10,
                "min_locked_profit_equity_ratio": 0.05,
                "ma_window_samples": 30,
                "max_drawdown_ratio": 0.25,
            },
        )
    )
    # 2. ma_crossover 15m / 2h (floor = 0.5 * thr and strict floor = thr with slow non-growing)
    for thr in thresholds:
        pct = int(round(thr * 100))
        variants.append(
            (
                f"XOV_{pct:02d}_15_120_F50",
                {
                    "enabled": True,
                    "mode": "ma_crossover",
                    "min_samples": 120,
                    "min_profit_equity_ratio": thr,
                    "min_locked_profit_equity_ratio": round(thr * 0.5, 4),
                    "fast_ma_samples": 15,
                    "slow_ma_samples": 120,
                    "require_slow_ma_non_growing": False,
                },
            )
        )
    for thr in thresholds:
        pct = int(round(thr * 100))
        variants.append(
            (
                f"XOV_{pct:02d}_15_120_STRICT",
                {
                    "enabled": True,
                    "mode": "ma_crossover",
                    "min_samples": 120,
                    "min_profit_equity_ratio": thr,
                    "min_locked_profit_equity_ratio": thr,
                    "fast_ma_samples": 15,
                    "slow_ma_samples": 120,
                    "require_slow_ma_non_growing": True,
                },
            )
        )
    # 3. ma_crossover 15m / 1h faster variant across thresholds
    for thr in thresholds:
        pct = int(round(thr * 100))
        variants.append(
            (
                f"XOV_{pct:02d}_15_60_F50",
                {
                    "enabled": True,
                    "mode": "ma_crossover",
                    "min_samples": 60,
                    "min_profit_equity_ratio": thr,
                    "min_locked_profit_equity_ratio": round(thr * 0.5, 4),
                    "fast_ma_samples": 15,
                    "slow_ma_samples": 60,
                    "require_slow_ma_non_growing": False,
                },
            )
        )
    return variants


def _make_passport(
    raw_base: Dict[str, Any],
    slot_cfg: Dict[str, Any],
    name: str,
    overrides: Dict[str, Any],
) -> StrategyPassport:
    raw = copy.deepcopy(raw_base)
    raw["strategy_id"] = name
    pc = raw["portfolio_profit_closer"]
    for k, v in overrides.items():
        pc[k] = v
    return StrictConfigLoader.parse_strategy_passport(raw, slot_cfg=slot_cfg, slot_id=name)


def _summarize_result(res: Dict[str, Any], ds: Aligned1mDataset) -> Dict[str, Any]:
    start_eq = float(res["start_balance_usd"])
    end_eq = float(res["end_equity_usd"])
    max_dd = float(res["max_drawdown_pct"])
    roi = float(res["roi_pct"])
    days = max(1.0, (int(ds.sim_ts_ms[-1]) + 60_000 - int(ds.sim_ts_ms[0])) / 86_400_000.0)
    years = days / 365.0
    cagr = ((max(1e-9, end_eq) / max(1e-9, start_eq)) ** (1.0 / years) - 1.0) * 100.0 if years > 0.25 else roi
    geom_calmar = (cagr / max_dd) if max_dd > 0.0 else 0.0
    roi_dd = (roi / max_dd) if max_dd > 0.0 else 0.0

    trades = res.get("trades") or []
    exit_reasons = dict(res.get("exit_reasons") or {})
    port_ma_trades = int(exit_reasons.get("PORTFOLIO_MA_TP", 0))
    port_ma_waves = len({str(t.get("detail", "")) for t in trades if t.get("reason") == "PORTFOLIO_MA_TP"})
    realized_trades = [t for t in trades if t.get("reason") != "END_OF_SIM"]
    open_trades = [t for t in trades if t.get("reason") == "END_OF_SIM"]

    return {
        "strategy_id": res["strategy_id"],
        "end_equity_usd": end_eq,
        "roi_pct": roi,
        "cagr_pct": round(cagr, 2),
        "max_drawdown_pct": max_dd,
        "min_equity_usd": float(res["min_equity_usd"]),
        "geom_calmar": round(geom_calmar, 2),
        "roi_dd": round(roi_dd, 2),
        "profit_factor": float(res["profit_factor"]),
        "winrate_pct": float(res["winrate_pct"]),
        "total_trades": int(res["total_trades"]),
        "closed_mid_trades": len(realized_trades),
        "open_end_trades": len(open_trades),
        "closed_mid_pnl_usd": round(sum(float(t["net_pnl_usd"]) for t in realized_trades), 2),
        "open_end_pnl_usd": round(sum(float(t["net_pnl_usd"]) for t in open_trades), 2),
        "port_ma_trades": port_ma_trades,
        "port_ma_waves": port_ma_waves,
        "total_fees_usd": float(res["total_fees_usd"]),
        "total_funding_usd": float(res["total_funding_usd"]),
        "exit_reasons": exit_reasons,
    }


def _print_table(title: str, rows: List[Dict[str, Any]]) -> None:
    print(f"\n=== {title} ===")
    hdr = (
        f"{'Variant':<24} | {'EndEq$':>9} | {'ROI%':>8} | {'MaxDD%':>7} | {'MinEq$':>8} | "
        f"{'ROI/DD':>6} | {'GeomC':>5} | {'PF':>6} | {'WR%':>5} | {'Trd':>4} | {'MA_T(W)':>7} | {'Fee$':>7} | {'Fund$':>7}"
    )
    print(hdr)
    print("-" * len(hdr))
    for r in rows:
        ma_tw = f"{r['port_ma_trades']}({r['port_ma_waves']})"
        print(
            f"{r['strategy_id']:<24} | "
            f"${r['end_equity_usd']:>8,.2f} | "
            f"{r['roi_pct']:>+7.2f}% | "
            f"{r['max_drawdown_pct']:>6.2f}% | "
            f"${r['min_equity_usd']:>7,.2f} | "
            f"{r['roi_dd']:>6.2f} | "
            f"{r['geom_calmar']:>5.2f} | "
            f"{r['profit_factor']:>6.2f} | "
            f"{r['winrate_pct']:>4.1f}% | "
            f"{r['total_trades']:>4d} | "
            f"{ma_tw:>7} | "
            f"{-r['total_fees_usd']:>+7.2f} | "
            f"{r['total_funding_usd']:>+7.2f}"
        )


def _run_suite(
    title: str,
    runner: BacktestRunner,
    ds: Aligned1mDataset,
    raw_base: Dict[str, Any],
    slot_cfg: Dict[str, Any],
    variants: List[Tuple[str, Dict[str, Any]]],
    checkpoint_report: Optional[Tuple[Dict[str, Any], str, Path]] = None,
) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for idx, (name, ov) in enumerate(variants, start=1):
        t0 = time.perf_counter()
        p = _make_passport(raw_base, slot_cfg, name, ov)
        res = runner.run_passport(p, ds, include_trades=True)
        row = _summarize_result(res, ds)
        dt = time.perf_counter() - t0
        row["elapsed_sec"] = round(dt, 2)
        rows.append(row)
        if checkpoint_report is not None:
            rep_dict, sec_key, out_path = checkpoint_report
            rep_dict[sec_key] = list(rows)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(rep_dict, indent=2, ensure_ascii=False), encoding="utf-8")
        print(
            f"  [{idx:02d}/{len(variants):02d}] {name:<24} -> ${row['end_equity_usd']:>9,.2f} "
            f"({row['roi_pct']:>+7.2f}%) DD={row['max_drawdown_pct']:>5.2f}% "
            f"MA={row['port_ma_trades']}({row['port_ma_waves']}w) [{dt:.1f}s]",
            flush=True,
        )
    rows_sorted = [rows[0]] + sorted(rows[1:], key=lambda x: (x["roi_dd"], x["end_equity_usd"]), reverse=True)
    if checkpoint_report is not None:
        rep_dict, sec_key, out_path = checkpoint_report
        rep_dict[sec_key] = rows_sorted
        out_path.write_text(json.dumps(rep_dict, indent=2, ensure_ascii=False), encoding="utf-8")
    _print_table(title, rows_sorted)
    return rows_sorted


def _detect_dec_end_ms(fallback_date: str) -> int:
    btc_dec = DEC_1M_DIR / "BTCUSDT_1m_M_2026-12.npz"
    if btc_dec.exists():
        npz = np.load(btc_dec)
        ts = npz["ts_ms"].astype(np.int64)
        if ts.shape[0] > 0:
            return int(ts[-1]) + 60_000
    return int(
        (datetime.strptime(fallback_date, "%Y-%m-%d").replace(tzinfo=timezone.utc) + timedelta(days=1)).timestamp()
        * 1000
    )


def main() -> None:
    _enable_pure_gmm_memoization()
    ap = argparse.ArgumentParser(description="Mario Portfolio MA Profit Closer study")
    ap.add_argument("--stage", choices=["recent", "five_y", "all"], default="all")
    args = ap.parse_args()

    paper_app = StrictConfigLoader.read_json(PAPER_DIR / "CFG" / "app.json")
    slot_cfg = copy.deepcopy(paper_app["active_strategies"]["markov_alpha_top14_paper"])
    raw_base = StrictConfigLoader.read_json(BASE_PASSPORT_PATH)
    specs = SpecManager.from_app_config(MARIO_DIR, paper_app)

    pe = paper_app["paper_execution"]
    exec_cfg = {
        "taker_fee_rate": float(pe["taker_fee_rate"]),
        "maker_fee_rate": 0.0002,
        "slippage_rate": float(pe["slippage_rate"]),
        "tp_slippage_rate": 0.0,
        "annualization_days": int(paper_app["analytics"]["annualization_days"]),
        "equity_sample_interval_minutes": 240,
    }
    runner = BacktestRunner(specs, exec_cfg)
    warmup_days = int(paper_app["binance_futures"]["warmup_days"])

    symbols = list(slot_cfg["symbols"])
    bench = raw_base["market_sentinel"]["benchmark_symbol"]
    all_syms = sorted(set(symbols + ([bench] if bench else [])))
    thresholds = [0.05, 0.10, 0.15, 0.20]
    variants = _build_variants(thresholds)

    report: Dict[str, Any] = {
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "base_passport": raw_base["strategy_id"],
        "sizing": {
            "start_balance_usd": slot_cfg["start_balance_usd"],
            "risk_per_trade_equity_ratio": slot_cfg["sizing"]["risk_parity_atr"]["risk_per_trade_equity_ratio"],
            "min_notional_usd": slot_cfg["sizing"]["risk_parity_atr"]["min_notional_usd"],
            "max_notional_usd": slot_cfg["sizing"]["risk_parity_atr"]["max_notional_usd"],
            "max_same_side": raw_base["portfolio_risk"]["max_same_side_positions"],
            "max_portfolio_risk_ratio": raw_base["portfolio_risk"]["max_portfolio_risk_ratio"],
        },
    }

    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    out_path = REPORTS_DIR / f"portfolio_ma_study_{args.stage}.json"

    if args.stage in ("recent", "all"):
        start_ms = date_str_to_utc_ms("2026-11-26")
        end_ms = _detect_dec_end_ms("2026-12-15")
        warm_ms = start_ms - warmup_days * 86_400_000
        parser_dec = BinanceVision1mParser(
            cache_dir=DEC_1M_DIR,
            extra_cache_dirs=[FIVE_Y_1M_DIR, CHERRY_1M_DIR],
            max_workers=8,
        )
        print(
            f"[LOAD] NOV26..DEC15 ({datetime.fromtimestamp(start_ms/1000, tz=timezone.utc).strftime('%Y-%m-%d %H:%M')} .. "
            f"{datetime.fromtimestamp((end_ms-60_000)/1000, tz=timezone.utc).strftime('%Y-%m-%d %H:%M UTC')})...",
            flush=True,
        )
        ds_dec = _attach_funding(
            parser_dec.build_aligned_dataset(all_syms, warm_ms, start_ms, end_ms, skip_download=True),
            DEC_FUND_DIR,
        )
        report["recent_window_utc"] = {
            "start": datetime.fromtimestamp(int(ds_dec.sim_ts_ms[0]) / 1000.0, tz=timezone.utc).isoformat(),
            "end_bar": datetime.fromtimestamp(int(ds_dec.sim_ts_ms[-1]) / 1000.0, tz=timezone.utc).isoformat(),
        }
        report["nov26_dec15"] = _run_suite(
            "NOV26..DEC15 (Live Paper Comparison)",
            runner,
            ds_dec,
            raw_base,
            slot_cfg,
            variants,
            checkpoint_report=(report, "nov26_dec15", out_path),
        )

        dec13_ms = date_str_to_utc_ms("2026-12-13")
        ds_dec13 = _slice_dataset(ds_dec, dec13_ms, end_ms, warmup_days=warmup_days)
        report["dec13_dec15"] = _run_suite(
            "DEC13..DEC15 (Screenshot Wave Window)",
            runner,
            ds_dec13,
            raw_base,
            slot_cfg,
            variants,
            checkpoint_report=(report, "dec13_dec15", out_path),
        )
        del ds_dec, ds_dec13

    if args.stage in ("five_y", "all"):
        start_5y = date_str_to_utc_ms("2021-11-01")
        end_5y = date_str_to_utc_ms("2026-12-08")  # inclusive 2026-12-07
        warm_5y = start_5y - warmup_days * 86_400_000
        parser_5y = BinanceVision1mParser(
            cache_dir=FIVE_Y_1M_DIR,
            extra_cache_dirs=[CHERRY_1M_DIR, DEC_1M_DIR],
            max_workers=8,
        )
        print("[LOAD] 5Y 2021-11-01..2026-12-07...", flush=True)
        ds_5y = _attach_funding(
            parser_5y.build_aligned_dataset(all_syms, warm_5y, start_5y, end_5y, skip_download=True),
            FIVE_Y_FUND_DIR,
        )
        is_end = date_str_to_utc_ms("2024-11-01")
        six_m_start = date_str_to_utc_ms("2026-06-07")

        # Сначала 6M на всех 19 вариациях
        ds_6m = _slice_dataset(ds_5y, six_m_start, end_5y, warmup_days=warmup_days)
        report["six_m"] = _run_suite(
            "6M (2026-06-07..2026-12-07)",
            runner,
            ds_6m,
            raw_base,
            slot_cfg,
            variants,
            checkpoint_report=(report, "six_m", out_path),
        )
        del ds_6m

        core_names = {
            "BASELINE_ALPHA14",
            "SDD_05_MA15_DD25_F50",
            "SDD_10_MA15_DD25_F50",
            "SDD_15_MA15_DD25_F50",
            "SDD_20_MA15_DD25_F50",
            "SDD_10_MA15_DD20_F50",
            "SDD_10_MA30_DD25_F50",
            "XOV_05_15_120_F50",
            "XOV_10_15_120_F50",
            "XOV_15_15_120_F50",
            "XOV_20_15_120_F50",
            "XOV_10_15_120_STRICT",
            "XOV_15_15_120_STRICT",
            "XOV_20_15_120_STRICT",
            "XOV_10_15_60_F50",
            "XOV_15_15_60_F50",
            "XOV_20_15_60_F50",
        }
        core_variants = [(n, ov) for (n, ov) in variants if n in core_names]
        report["five_y"] = _run_suite(
            "5Y (2021-11-01..2026-12-07)",
            runner,
            ds_5y,
            raw_base,
            slot_cfg,
            core_variants,
            checkpoint_report=(report, "five_y", out_path),
        )

        # IS 3Y и OOS 2Y для baseline + top по 5Y ROI/DD + SDD/XOV 5-20%
        top_names = {r["strategy_id"] for r in report["five_y"][:6]} | {
            "BASELINE_ALPHA14",
            "SDD_10_MA15_DD25_F50",
            "SDD_15_MA15_DD25_F50",
            "SDD_20_MA15_DD25_F50",
            "XOV_10_15_120_F50",
            "XOV_15_15_120_F50",
            "XOV_20_15_120_F50",
        }
        split_variants = [(n, ov) for (n, ov) in core_variants if n in top_names]
        ds_is = _slice_dataset(ds_5y, start_5y, is_end, warmup_days=warmup_days)
        report["is_3y"] = _run_suite(
            "IS 3Y (2021-11-01..2024-10-31)",
            runner,
            ds_is,
            raw_base,
            slot_cfg,
            split_variants,
            checkpoint_report=(report, "is_3y", out_path),
        )
        del ds_is

        ds_oos = _slice_dataset(ds_5y, is_end, end_5y, warmup_days=warmup_days)
        report["oos_2y"] = _run_suite(
            "OOS 2Y (2024-11-01..2026-12-07)",
            runner,
            ds_oos,
            raw_base,
            slot_cfg,
            split_variants,
            checkpoint_report=(report, "oos_2y", out_path),
        )
        del ds_oos

    out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\n[SAVED] {out_path}", flush=True)


if __name__ == "__main__":
    main()
