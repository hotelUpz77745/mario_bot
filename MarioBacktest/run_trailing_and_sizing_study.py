# Path: MarioBacktest/run_trailing_and_sizing_study.py
# Role: Быстрый 3-этапный турнир оптимизации трейлинга (Step-Down ATR Ratchet + HRON_3 MA) и сайзинга risk_parity_atr (26.11-07.12, 6M, 5Y)

from __future__ import annotations

import copy
import dataclasses
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

import numpy as np

os.environ["MARIO_BACKTEST"] = "1"
ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from MarioBot.ANALYTICS.report_formatter import ReportFormatter
from MarioBot.CORE.config_loader import StrategyPassport, StrictConfigLoader
from MarioBot.CORE.STRATEGY._markov_thresholds import AdaptiveThresholdFinder
from MarioBacktest.ENGINE.funding_parser import BinanceFundingRateParser
from MarioBacktest.ENGINE.tournament_runner import TournamentRunner
from MarioBacktest.ENGINE.vision_parser import Aligned1mDataset


def _enable_pure_gmm_memoization() -> None:
    """Точная детерминированная мемоизация find_gmm_thresholds по полному кортежу доходностей (0 потерь точности, 10x ускорение)."""
    orig = AdaptiveThresholdFinder.find_gmm_thresholds
    cache: Dict[Any, Any] = {}

    def _memo(returns: Any, min_thresh_ratio: float = 0.005, max_thresh_ratio: float = 0.25, max_iter: int = 25) -> Any:
        key = (tuple(returns), min_thresh_ratio, max_thresh_ratio, max_iter)
        hit = cache.get(key)
        if hit is not None:
            return hit
        res = orig(returns, min_thresh_ratio, max_thresh_ratio, max_iter)
        cache[key] = res
        return res

    AdaptiveThresholdFinder.find_gmm_thresholds = staticmethod(_memo)  # type: ignore[method-assign]


def _step_cfg(
    cadence: str,
    anchor: str,
    min_lock: float,
    stages: List[Dict[str, Any]],
    logic: str = "or",
) -> Dict[str, Any]:
    return {
        "mode": "step_atr_ratchet",
        "eval_cadence": cadence,
        "atr_anchor_mode": anchor,
        "stage_activation_logic": logic,
        "min_locked_profit_ratio": min_lock,
        "ratchet_bump_min_step_ratio": 0.005,
        "stages": stages,
    }


STAGES_3PCT = [
    {"name": "L1_ARM_3P", "activation_atr_mult": None, "min_activation_profit_ratio": 0.03, "trail_distance_atr_mult": 2.0, "min_floor_profit_ratio": 0.015},
    {"name": "L2_STEP_10P", "activation_atr_mult": 5.0, "min_activation_profit_ratio": 0.10, "trail_distance_atr_mult": 1.5, "min_floor_profit_ratio": 0.05},
    {"name": "L3_TIGHT_16P", "activation_atr_mult": 8.0, "min_activation_profit_ratio": 0.16, "trail_distance_atr_mult": 1.25, "min_floor_profit_ratio": 0.10},
    {"name": "L4_CLIMAX_22P", "activation_atr_mult": 11.0, "min_activation_profit_ratio": 0.22, "trail_distance_atr_mult": 1.0, "min_floor_profit_ratio": 0.16},
]

STAGES_5PCT = [
    {"name": "L1_ARM_5P", "activation_atr_mult": None, "min_activation_profit_ratio": 0.05, "trail_distance_atr_mult": 2.0, "min_floor_profit_ratio": 0.03},
    {"name": "L2_STEP_12P", "activation_atr_mult": 6.0, "min_activation_profit_ratio": 0.12, "trail_distance_atr_mult": 1.5, "min_floor_profit_ratio": 0.07},
    {"name": "L3_TIGHT_18P", "activation_atr_mult": 9.0, "min_activation_profit_ratio": 0.18, "trail_distance_atr_mult": 1.25, "min_floor_profit_ratio": 0.12},
    {"name": "L4_CLIMAX_24P", "activation_atr_mult": 12.0, "min_activation_profit_ratio": 0.24, "trail_distance_atr_mult": 1.0, "min_floor_profit_ratio": 0.18},
]

STAGES_5PCT_BALANCED = [
    {"name": "L1_ARM_5P", "activation_atr_mult": None, "min_activation_profit_ratio": 0.05, "trail_distance_atr_mult": 2.5, "min_floor_profit_ratio": 0.03},
    {"name": "L2_STEP_12P", "activation_atr_mult": 6.0, "min_activation_profit_ratio": 0.12, "trail_distance_atr_mult": 2.0, "min_floor_profit_ratio": 0.07},
    {"name": "L3_TIGHT_18P", "activation_atr_mult": 9.0, "min_activation_profit_ratio": 0.18, "trail_distance_atr_mult": 1.5, "min_floor_profit_ratio": 0.12},
    {"name": "L4_CLIMAX_25P", "activation_atr_mult": 12.0, "min_activation_profit_ratio": 0.25, "trail_distance_atr_mult": 1.15, "min_floor_profit_ratio": 0.18},
]

STAGES_8PCT = [
    {"name": "L1_ARM_8P", "activation_atr_mult": 4.0, "min_activation_profit_ratio": 0.08, "trail_distance_atr_mult": 2.5, "min_floor_profit_ratio": 0.03},
    {"name": "L2_STEP_14P", "activation_atr_mult": 7.0, "min_activation_profit_ratio": 0.14, "trail_distance_atr_mult": 2.0, "min_floor_profit_ratio": 0.08},
    {"name": "L3_TIGHT_20P", "activation_atr_mult": 10.0, "min_activation_profit_ratio": 0.20, "trail_distance_atr_mult": 1.5, "min_floor_profit_ratio": 0.13},
    {"name": "L4_CLIMAX_26P", "activation_atr_mult": 13.0, "min_activation_profit_ratio": 0.26, "trail_distance_atr_mult": 1.25, "min_floor_profit_ratio": 0.19},
]

STAGES_10PCT = [
    {"name": "L1_ARM_10P", "activation_atr_mult": 5.0, "min_activation_profit_ratio": 0.10, "trail_distance_atr_mult": 2.5, "min_floor_profit_ratio": 0.05},
    {"name": "L2_STEP_16P", "activation_atr_mult": 8.0, "min_activation_profit_ratio": 0.16, "trail_distance_atr_mult": 2.0, "min_floor_profit_ratio": 0.10},
    {"name": "L3_TIGHT_22P", "activation_atr_mult": 11.0, "min_activation_profit_ratio": 0.22, "trail_distance_atr_mult": 1.5, "min_floor_profit_ratio": 0.15},
    {"name": "L4_CLIMAX_30P", "activation_atr_mult": 15.0, "min_activation_profit_ratio": 0.30, "trail_distance_atr_mult": 1.25, "min_floor_profit_ratio": 0.22},
]

STAGES_MID_TREND = [
    {"name": "L1_ARM_12P", "activation_atr_mult": 6.0, "min_activation_profit_ratio": 0.12, "trail_distance_atr_mult": 3.0, "min_floor_profit_ratio": 0.05},
    {"name": "L2_STEP_18P", "activation_atr_mult": 9.0, "min_activation_profit_ratio": 0.18, "trail_distance_atr_mult": 2.0, "min_floor_profit_ratio": 0.10},
    {"name": "L3_TIGHT_24P", "activation_atr_mult": 12.0, "min_activation_profit_ratio": 0.24, "trail_distance_atr_mult": 1.5, "min_floor_profit_ratio": 0.16},
    {"name": "L4_CLIMAX_32P", "activation_atr_mult": 16.0, "min_activation_profit_ratio": 0.32, "trail_distance_atr_mult": 1.25, "min_floor_profit_ratio": 0.24},
]

STAGES_WIDE_TREND = [
    {"name": "L1_ARM_16P", "activation_atr_mult": 8.0, "min_activation_profit_ratio": 0.16, "trail_distance_atr_mult": 3.0, "min_floor_profit_ratio": 0.05},
    {"name": "L2_STEP_22P", "activation_atr_mult": 10.0, "min_activation_profit_ratio": 0.22, "trail_distance_atr_mult": 2.25, "min_floor_profit_ratio": 0.12},
    {"name": "L3_TIGHT_28P", "activation_atr_mult": 13.0, "min_activation_profit_ratio": 0.28, "trail_distance_atr_mult": 1.75, "min_floor_profit_ratio": 0.18},
    {"name": "L4_CLIMAX_38P", "activation_atr_mult": 18.0, "min_activation_profit_ratio": 0.38, "trail_distance_atr_mult": 1.25, "min_floor_profit_ratio": 0.28},
]

TRAILING_VARIANTS: List[Dict[str, Any]] = [
    {"id": "ratchet_3pct_4h_eatr", "family": "3pct", "desc": "Step-Down ATR Ratchet (3% старт, 2.0->1.5->1.25->1.0 eATR, 4H close)", "cfg": _step_cfg("4h_close", "entry_atr", 0.015, STAGES_3PCT)},
    {"id": "ratchet_3pct_1h_eatr", "family": "3pct", "desc": "Step-Down ATR Ratchet (3% старт, 2.0->1.5->1.25->1.0 eATR, 1H close)", "cfg": _step_cfg("1h_close", "entry_atr", 0.015, STAGES_3PCT)},
    {"id": "ratchet_5pct_4h_eatr", "family": "5pct", "desc": "Step-Down ATR Ratchet (5% старт, 2.0->1.5->1.25->1.0 eATR, 4H close)", "cfg": _step_cfg("4h_close", "entry_atr", 0.03, STAGES_5PCT)},
    {"id": "ratchet_5pct_1h_eatr", "family": "5pct", "desc": "Step-Down ATR Ratchet (5% старт, 2.0->1.5->1.25->1.0 eATR, 1H close)", "cfg": _step_cfg("1h_close", "entry_atr", 0.03, STAGES_5PCT)},
    {"id": "ratchet_5pct_tick_eatr", "family": "5pct", "desc": "Step-Down ATR Ratchet (5% старт, 2.0->1.5->1.25->1.0 eATR, 1m tick)", "cfg": _step_cfg("intrabar_tick", "entry_atr", 0.03, STAGES_5PCT)},
    {"id": "ratchet_5pct_bal_4h", "family": "5pct", "desc": "Step-Down ATR Ratchet Balanced (5% старт, 2.5->2.0->1.5->1.15 eATR, 4H close)", "cfg": _step_cfg("4h_close", "entry_atr", 0.03, STAGES_5PCT_BALANCED)},
    {"id": "ratchet_5pct_bal_1h", "family": "5pct", "desc": "Step-Down ATR Ratchet Balanced (5% старт, 2.5->2.0->1.5->1.15 eATR, 1H close)", "cfg": _step_cfg("1h_close", "entry_atr", 0.03, STAGES_5PCT_BALANCED)},
    {"id": "ratchet_8pct_4h_eatr", "family": "step", "desc": "Step-Down ATR Ratchet (8% старт, 2.5->2.0->1.5->1.25 eATR, 4H close)", "cfg": _step_cfg("4h_close", "entry_atr", 0.03, STAGES_8PCT)},
    {"id": "ratchet_8pct_1h_eatr", "family": "step", "desc": "Step-Down ATR Ratchet (8% старт, 2.5->2.0->1.5->1.25 eATR, 1H close)", "cfg": _step_cfg("1h_close", "entry_atr", 0.03, STAGES_8PCT)},
    {"id": "ratchet_10pct_4h_eatr", "family": "step", "desc": "Step-Down ATR Ratchet (10% старт, 2.5->2.0->1.5->1.25 eATR, 4H close)", "cfg": _step_cfg("4h_close", "entry_atr", 0.05, STAGES_10PCT)},
    {"id": "ratchet_10pct_1h_eatr", "family": "step", "desc": "Step-Down ATR Ratchet (10% старт, 2.5->2.0->1.5->1.25 eATR, 1H close)", "cfg": _step_cfg("1h_close", "entry_atr", 0.05, STAGES_10PCT)},
    {"id": "ratchet_10pct_4h_minatr", "family": "step", "desc": "Step-Down ATR Ratchet (10% старт, min(eATR,cATR), 4H close)", "cfg": _step_cfg("4h_close", "min_entry_or_current", 0.05, STAGES_10PCT)},
    {"id": "ratchet_mid_4h_eatr", "family": "step", "desc": "Step-Down ATR Ratchet (12% старт, 3.0->2.0->1.5->1.25 eATR, 4H close)", "cfg": _step_cfg("4h_close", "entry_atr", 0.05, STAGES_MID_TREND)},
    {"id": "ratchet_mid_1h_eatr", "family": "step", "desc": "Step-Down ATR Ratchet (12% старт, 3.0->2.0->1.5->1.25 eATR, 1H close)", "cfg": _step_cfg("1h_close", "entry_atr", 0.05, STAGES_MID_TREND)},
    {"id": "ratchet_wide_4h_eatr", "family": "step", "desc": "Step-Down ATR Ratchet Wide (16% старт, 3.0->2.25->1.75->1.25 eATR, 4H close)", "cfg": _step_cfg("4h_close", "entry_atr", 0.05, STAGES_WIDE_TREND)},
    {"id": "ratchet_wide_1h_eatr", "family": "step", "desc": "Step-Down ATR Ratchet Wide (16% старт, 3.0->2.25->1.75->1.25 eATR, 1H close)", "cfg": _step_cfg("1h_close", "entry_atr", 0.05, STAGES_WIDE_TREND)},
    {
        "id": "hron_ma_smooth_dd_1h_8p",
        "family": "ma",
        "desc": "HRON_3 MA Smoothed Drawdown per-coin (1h bucket, MA4, act=8%, lock=5%, dd 28->22->16%)",
        "cfg": {
            "mode": "ma_smoothed_drawdown",
            "eval_cadence": "1h_close",
            "sample_interval_sec": 3600,
            "min_samples": 6,
            "ma_window_samples": 4,
            "activation_profit_ratio": 0.08,
            "min_locked_profit_ratio": 0.05,
            "max_drawdown_ratio": 0.28,
            "ratchet_tiers": [
                {"name": "MA_T1_15P", "peak_profit_ratio": 0.15, "max_drawdown_ratio": 0.22, "min_floor_profit_ratio": 0.08},
                {"name": "MA_T2_24P", "peak_profit_ratio": 0.24, "max_drawdown_ratio": 0.16, "min_floor_profit_ratio": 0.16},
            ],
        },
    },
    {
        "id": "hron_ma_smooth_dd_1h_14p",
        "family": "ma",
        "desc": "HRON_3 MA Smoothed Drawdown per-coin (1h bucket, MA6, act=14%, lock=5%, dd 28->22->16%)",
        "cfg": {
            "mode": "ma_smoothed_drawdown",
            "eval_cadence": "1h_close",
            "sample_interval_sec": 3600,
            "min_samples": 8,
            "ma_window_samples": 6,
            "activation_profit_ratio": 0.14,
            "min_locked_profit_ratio": 0.05,
            "max_drawdown_ratio": 0.28,
            "ratchet_tiers": [
                {"name": "MA_T1_22P", "peak_profit_ratio": 0.22, "max_drawdown_ratio": 0.22, "min_floor_profit_ratio": 0.12},
                {"name": "MA_T2_32P", "peak_profit_ratio": 0.32, "max_drawdown_ratio": 0.16, "min_floor_profit_ratio": 0.22},
            ],
        },
    },
    {
        "id": "hron_ma_crossover_1h",
        "family": "ma",
        "desc": "HRON_3 MA Crossover per-coin (1h bucket, Fast3/Slow16, act=10%, lock=5%)",
        "cfg": {
            "mode": "ma_crossover",
            "eval_cadence": "1h_close",
            "sample_interval_sec": 3600,
            "min_samples": 16,
            "fast_ma_samples": 3,
            "slow_ma_samples": 16,
            "slow_non_growing_lookback_samples": 3,
            "require_slow_ma_non_growing": True,
            "activation_profit_ratio": 0.10,
            "min_locked_profit_ratio": 0.05,
        },
    },
]


def _attach_funding(dataset: Aligned1mDataset, funding_dir: Path) -> Aligned1mDataset:
    f_parser = BinanceFundingRateParser(funding_dir)
    start_ms = int(dataset.sim_ts_ms[0])
    end_ms = int(dataset.sim_ts_ms[-1]) + 60_000
    t_len = int(dataset.sim_ts_ms.shape[0])
    s_len = len(dataset.symbols)
    rates = np.zeros((t_len, s_len), dtype=np.float64)
    mask = np.zeros(t_len, dtype=bool)
    raw = f_parser.load_universe_funding(dataset.symbols, start_ms, end_ms)
    for col, sym in enumerate(dataset.symbols):
        ts_arr, rt_arr = raw.get(sym, (np.empty(0, dtype=np.int64), np.empty(0, dtype=np.float64)))
        if ts_arr.shape[0] == 0:
            continue
        idx = np.searchsorted(dataset.sim_ts_ms, ts_arr, side="left")
        valid_i = idx < t_len
        idx = idx[valid_i]
        rates[idx, col] = rt_arr[valid_i]
        mask[idx] = True
    return dataclasses.replace(dataset, sim_funding_rates=rates, sim_funding_mask=mask)


def _slice_subperiod(full_ds: Aligned1mDataset, start_iso: str, warmup_days: int = 220) -> Aligned1mDataset:
    fmt = "%Y-%m-%d %H:%M" if " " in start_iso else "%Y-%m-%d"
    sim_start_ms = int(datetime.strptime(start_iso, fmt).replace(tzinfo=timezone.utc).timestamp() * 1000)
    warm_start_ms = sim_start_ms - int(warmup_days) * 86_400_000
    ts = full_ds.sim_ts_ms
    w_i = int(np.searchsorted(ts, warm_start_ms, side="left"))
    s_i = int(np.searchsorted(ts, sim_start_ms, side="left"))
    return Aligned1mDataset(
        symbols=full_ds.symbols,
        warmup_ts_ms=ts[w_i:s_i],
        warmup_ohlcv=full_ds.sim_ohlcv[w_i:s_i],
        warmup_valid=full_ds.sim_valid[w_i:s_i],
        sim_ts_ms=ts[s_i:],
        sim_ohlcv=full_ds.sim_ohlcv[s_i:],
        sim_valid=full_ds.sim_valid[s_i:],
        sim_funding_rates=full_ds.sim_funding_rates[s_i:] if full_ds.sim_funding_rates is not None else None,
        sim_funding_mask=full_ds.sim_funding_mask[s_i:] if full_ds.sim_funding_mask is not None else None,
    )


def _eval(tr: TournamentRunner, passport: StrategyPassport, ds: Aligned1mDataset, include_trades: bool = False) -> Dict[str, Any]:
    s = tr.runner.run_passport(passport, ds, include_trades=include_trades)
    start_b = float(s["start_balance_usd"])
    end_eq = float(s["end_equity_usd"])
    roi = ((end_eq - start_b) / start_b) * 100.0
    max_dd = float(s["max_drawdown_pct"])
    days = max(1.0, (int(ds.sim_ts_ms[-1]) - int(ds.sim_ts_ms[0])) / 86_400_000.0)
    years = days / 365.0
    cagr = ((max(end_eq, 1.0) / start_b) ** (1.0 / years) - 1.0) * 100.0 if years >= 0.8 else roi
    geom_calmar = (cagr / max_dd) if max_dd > 0.0 else 0.0
    diag = s["trade_diagnostics"]
    out = {
        "label": passport.strategy_id,
        "end_eq": round(end_eq, 2),
        "net_pnl": round(end_eq - start_b, 2),
        "roi_pct": round(roi, 2),
        "peak_eq": round(float(s["peak_equity_usd"]), 2),
        "min_eq": round(float(s["min_equity_usd"]), 2),
        "cagr_pct": round(cagr, 1),
        "max_dd_pct": round(max_dd, 2),
        "calmar": round(geom_calmar, 2),
        "trades": int(s["total_trades"]),
        "wr_pct": round(float(s["winrate_pct"]), 1),
        "pf": round(float(s["profit_factor"]), 2),
        "avg_hold_d": round(float(diag["avg_hold_hours"]) / 24.0, 2),
        "avg_mfe_pct": float(s["avg_mfe_pct"]),
        "ratchets": int(s["total_ratchet_triggers"]),
        "funding": round(float(s["total_funding_usd"]), 2),
        "exit_reasons": s["exit_reasons"],
    }
    if include_trades:
        out["trades_list"] = s.get("trades", [])
    return out


def main() -> None:
    _enable_pure_gmm_memoization()
    bt_dir = Path(__file__).resolve().parent
    tr = TournamentRunner(bt_dir)
    app_cfg = tr.app_cfg
    base_slot = copy.deepcopy(app_cfg["active_strategies"]["markov_alpha_top14_main"])
    strat_dir = tr.bot_dir / str(app_cfg["paths"]["strategies_dir"])
    v2_path = strat_dir / "markov_pure_4h_gmm_conf_antichop_exit_sw_sl5_v2_profit_trail10.json"
    v2_raw = StrictConfigLoader.read_json(v2_path)

    variants_dir = bt_dir / "CFG" / "trailing_variants"
    variants_dir.mkdir(parents=True, exist_ok=True)
    gen_paths: List[Path] = []
    for spec in TRAILING_VARIANTS:
        raw = copy.deepcopy(v2_raw)
        raw["strategy_id"] = spec["id"]
        raw["_desc_strategy"] = spec["desc"]
        raw["signal"]["params"]["profit_trailing"] = spec["cfg"]
        p_out = variants_dir / f"{spec['id']}.json"
        p_out.write_text(json.dumps(raw, indent=4, ensure_ascii=False), encoding="utf-8")
        gen_paths.append(p_out)

    v2_passport = StrictConfigLoader.load_strategy_passport(v2_path, slot_cfg=base_slot, slot_id="V2_LEGACY")
    all_syms = sorted(set(v2_passport.symbols) | {"BTCUSDT"})

    print("Loading 6M + LIVE(26.11-07.12) 1m + funding...", flush=True)
    ds_6m = _attach_funding(
        tr.load_dataset_for_dates(all_syms, "2026-06-07", "2026-12-07", warmup_days=220, skip_download=True),
        bt_dir / "CACHE" / "funding",
    )
    ds_live_raw = tr.load_dataset_for_dates(all_syms, "2026-11-27", "2026-12-07", warmup_days=220, skip_download=True)
    # Точное окно 220д прогрева до старта бумажного бота 2026-11-26 20:00 UTC (1-в-1 с MarioPaper!)
    live_cut_ms = int(datetime(2026, 11, 26, 20, 0, tzinfo=timezone.utc).timestamp() * 1000)
    warm_start_ms = live_cut_ms - 220 * 86_400_000
    all_ts = np.concatenate([ds_live_raw.warmup_ts_ms, ds_live_raw.sim_ts_ms])
    all_o = np.concatenate([ds_live_raw.warmup_ohlcv, ds_live_raw.sim_ohlcv], axis=0)
    all_v = np.concatenate([ds_live_raw.warmup_valid, ds_live_raw.sim_valid], axis=0)
    i0 = int(np.searchsorted(all_ts, warm_start_ms, side="left"))
    i1 = int(np.searchsorted(all_ts, live_cut_ms, side="left"))
    ds_live = _attach_funding(
        Aligned1mDataset(
            symbols=ds_live_raw.symbols,
            warmup_ts_ms=all_ts[i0:i1],
            warmup_ohlcv=all_o[i0:i1],
            warmup_valid=all_v[i0:i1],
            sim_ts_ms=all_ts[i1:],
            sim_ohlcv=all_o[i1:],
            sim_valid=all_v[i1:],
        ),
        bt_dir / "CACHE" / "funding",
    )

    print("\n=== STAGE 1: ALL 18 TRAILING VARIANTS ON LIVE (26.11-07.12) + 6M (Base Reinvest 12%, $1,000) ===", flush=True)
    all_items = [("V2_LEGACY", "base", v2_path)] + [
        (s["id"], s["family"], p) for s, p in zip(TRAILING_VARIANTS, gen_paths)
    ]
    stage1: List[Dict[str, Any]] = []
    for vid, fam, p_path in all_items:
        p_obj = StrictConfigLoader.load_strategy_passport(p_path, slot_cfg=base_slot, slot_id=vid)
        r_live = _eval(tr, p_obj, ds_live, include_trades=True)
        r_6m = _eval(tr, p_obj, ds_6m)
        stage1.append({"id": vid, "family": fam, "path": str(p_path), "live_11d": r_live, "6m": r_6m})
        tr_cnt = r_live["exit_reasons"].get("PROFIT_TRAIL", 0) + r_live["exit_reasons"].get("MA_TRAIL_EXIT", 0)
        print(
            f"[{vid:24s}] | 11d: ${r_live['end_eq']:7.2f} (Net={r_live['net_pnl']:+6.2f} Pk=${r_live['peak_eq']:7.2f} "
            f"DD={r_live['max_dd_pct']:4.1f}% tr={r_live['trades']:2d} trail={tr_cnt} ratch={r_live['ratchets']:2d}) "
            f"| 6M: ${r_6m['end_eq']:7.2f} ({r_6m['roi_pct']:+6.1f}%) DD={r_6m['max_dd_pct']:5.2f}% WR={r_6m['wr_pct']:4.1f}% PF={r_6m['pf']:4.2f}",
            flush=True,
        )

    # Печатаем детальные сделки V2_LEGACY и лучшего на 11d для сверки со скрином
    print("\n--- V2_LEGACY 11d trades ---", flush=True)
    for t in stage1[0]["live_11d"]["trades_list"]:
        print(f"  {t['symbol']:12s} {t['side']:5s} not=${t['notional_usd']:5.1f} in={t['entry_price']} out={t['exit_price']} MFE=+{t['mfe_pct']}% Net=${t['net_pnl_usd']:+.2f} ({t['net_pct_entry']:+.1f}%) [{t['reason']}]", flush=True)

    # Выбираем финалистов для полной 5Y-валидации: база + лучший из каждого семейства (3pct, 5pct, step, ma) + топ-6 общих (итого до 10)
    def _s1_score(row: Dict[str, Any]) -> float:
        return (row["live_11d"]["net_pnl"] * 0.55) + (row["6m"]["net_pnl"] * 0.25) - (row["6m"]["max_dd_pct"] * 3.0)

    finalist_ids: List[str] = ["V2_LEGACY"]
    for fam in ("3pct", "5pct", "step", "ma"):
        fam_rows = [r for r in stage1 if r["family"] == fam]
        if fam_rows:
            best_f = max(fam_rows, key=_s1_score)
            if best_f["id"] not in finalist_ids:
                finalist_ids.append(best_f["id"])
    for r in sorted(stage1, key=_s1_score, reverse=True):
        if len(finalist_ids) >= 10:
            break
        if r["id"] not in finalist_ids:
            finalist_ids.append(r["id"])

    print(f"\n=== STAGE 2: 5Y FULL VALIDATION (2021-11-01..2026-12-07) FOR {len(finalist_ids)} FINALISTS ===", flush=True)
    ds_5y = _attach_funding(
        tr.load_dataset_for_dates(all_syms, "2021-11-01", "2026-12-07", warmup_days=220, skip_download=True),
        bt_dir / "CACHE" / "funding",
    )
    row_by_id = {r["id"]: r for r in stage1}
    finalists_5y: List[Dict[str, Any]] = []
    for fid in finalist_ids:
        row = row_by_id[fid]
        p_obj = StrictConfigLoader.load_strategy_passport(Path(row["path"]), slot_cfg=base_slot, slot_id=fid)
        r_5y = _eval(tr, p_obj, ds_5y)
        entry = {"id": fid, "family": row["family"], "live_11d": row["live_11d"], "6m": row["6m"], "5y": r_5y}
        finalists_5y.append(entry)
        print(
            f"[{fid:24s}] | 11d: ${row['live_11d']['end_eq']:7.2f} (DD={row['live_11d']['max_dd_pct']:4.1f}%) "
            f"| 6M: ${row['6m']['end_eq']:7.2f} (DD={row['6m']['max_dd_pct']:5.2f}%) "
            f"| 5Y: ${r_5y['end_eq']:9,.2f} CAGR={r_5y['cagr_pct']:5.1f}% DD={r_5y['max_dd_pct']:5.2f}% "
            f"Min=${r_5y['min_eq']:6.1f} Cal={r_5y['calmar']:4.2f} PF={r_5y['pf']:4.2f} WR={r_5y['wr_pct']:4.1f}% hold={r_5y['avg_hold_d']:4.1f}d",
            flush=True,
        )

    # Определяем лучшего кандидата с балансом (11d + 6M + 5Y Calmar) среди новых моделей
    non_base = [f for f in finalists_5y if f["id"] != "V2_LEGACY"]
    best_trailing = max(
        non_base,
        key=lambda f: (
            (f["live_11d"]["net_pnl"] / 100.0) * 0.40
            + (f["5y"]["calmar"]) * 0.40
            + (f["6m"]["roi_pct"] / 100.0) * 0.20
        ),
    )
    winner_id = best_trailing["id"]
    print(f"\n=== STAGE 3: RISK_PARITY_ATR SIZING MATRIX ON WINNER [{winner_id}] (min=$100, max=$700) ===", flush=True)
    for t in best_trailing["live_11d"]["trades_list"]:
        print(f"  WINNER 11d: {t['symbol']:12s} {t['side']:5s} not=${t['notional_usd']:5.1f} in={t['entry_price']} out={t['exit_price']} MFE=+{t['mfe_pct']}% ratch={t['ratchets']} Net=${t['net_pnl_usd']:+.2f} ({t['net_pct_entry']:+.1f}%) [{t['reason']}]", flush=True)

    sizing_specs = [
        {"name": "REINV_12%", "mode": "reinvest", "ratio": 0.12, "port_risk": 0.10},
        {"name": "RP_FIX_$20_m1", "mode": "risk_parity_atr", "risk_usd": 20.0, "risk_eq": None, "mult": True, "port_risk": 0.15},
        {"name": "RP_FIX_$25_m1", "mode": "risk_parity_atr", "risk_usd": 25.0, "risk_eq": None, "mult": True, "port_risk": 0.18},
        {"name": "RP_FIX_$30_m1", "mode": "risk_parity_atr", "risk_usd": 30.0, "risk_eq": None, "mult": True, "port_risk": 0.20},
        {"name": "RP_FIX_$35_m1", "mode": "risk_parity_atr", "risk_usd": 35.0, "risk_eq": None, "mult": True, "port_risk": 0.22},
        {"name": "RP_FIX_$40_m1", "mode": "risk_parity_atr", "risk_usd": 40.0, "risk_eq": None, "mult": True, "port_risk": 0.25},
        {"name": "RP_FIX_$30_m0", "mode": "risk_parity_atr", "risk_usd": 30.0, "risk_eq": None, "mult": False, "port_risk": 0.20},
        {"name": "RP_EQ_2.5%_m1", "mode": "risk_parity_atr", "risk_usd": 25.0, "risk_eq": 0.025, "mult": True, "port_risk": 0.18},
        {"name": "RP_EQ_3.0%_m1", "mode": "risk_parity_atr", "risk_usd": 30.0, "risk_eq": 0.030, "mult": True, "port_risk": 0.20},
        {"name": "RP_EQ_3.5%_m1", "mode": "risk_parity_atr", "risk_usd": 35.0, "risk_eq": 0.035, "mult": True, "port_risk": 0.22},
    ]

    raw_win = StrictConfigLoader.read_json(Path(row_by_id[winner_id]["path"]))
    sizing_results: List[Dict[str, Any]] = []
    for sspec in sizing_specs:
        p_copy = copy.deepcopy(raw_win)
        p_copy["portfolio_risk"]["max_portfolio_risk_ratio"] = sspec["port_risk"]
        slot_copy = copy.deepcopy(base_slot)
        slot_copy["sizing"].pop("leverage_display", None)
        if sspec["mode"] == "reinvest":
            slot_copy["sizing"]["mode"] = "reinvest"
            slot_copy["sizing"]["reinvest"]["notional_equity_ratio"] = sspec["ratio"]
        else:
            slot_copy["sizing"]["mode"] = "risk_parity_atr"
            slot_copy["sizing"]["risk_parity_atr"] = {
                "risk_per_trade_usd": sspec["risk_usd"],
                "risk_per_trade_equity_ratio": sspec["risk_eq"],
                "min_notional_usd": 100.0,
                "max_notional_usd": 700.0,
                "apply_signal_multipliers": sspec["mult"],
            }
        p_obj = StrictConfigLoader.parse_strategy_passport(p_copy, slot_cfg=slot_copy, slot_id=f"{winner_id}__{sspec['name']}")
        r_live = _eval(tr, p_obj, ds_live, include_trades=True)
        r_6m = _eval(tr, p_obj, ds_6m)
        r_5y = _eval(tr, p_obj, ds_5y)
        sizing_results.append({"passport": winner_id, "sizing": sspec["name"], "spec": sspec, "live_11d": r_live, "6m": r_6m, "5y": r_5y})
        print(
            f"[{sspec['name']:14s}] | 11d: ${r_live['end_eq']:7.2f} (Net={r_live['net_pnl']:+7.2f} Pk=${r_live['peak_eq']:7.2f} DD={r_live['max_dd_pct']:4.1f}%) "
            f"| 6M: ${r_6m['end_eq']:8,.2f} DD={r_6m['max_dd_pct']:5.2f}% Min=${r_6m['min_eq']:6.1f} "
            f"| 5Y: ${r_5y['end_eq']:10,.2f} DD={r_5y['max_dd_pct']:5.2f}% Min=${r_5y['min_eq']:6.1f} Cal={r_5y['calmar']:4.2f}",
            flush=True,
        )

    out_report = tr.reports_dir / "trailing_and_sizing_study.json"
    ReportFormatter.export_json(
        out_report,
        {
            "generated_utc": datetime.now(timezone.utc).isoformat(),
            "winner_trailing_id": winner_id,
            "stage1_11d_6m": stage1,
            "stage2_5y_finalists": finalists_5y,
            "stage3_sizing_matrix": sizing_results,
        },
    )
    print(f"\nSaved study -> {out_report}", flush=True)


if __name__ == "__main__":
    main()
