# Path: MarioBacktest/run_five_passports_verdict.py
# Role: Честный head-to-head турнир всех 5 паспортов MarioBot/CFG/strategies на одинаковых сайзингах

from __future__ import annotations

import argparse
import copy
import gc
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np

os.environ["MARIO_BACKTEST"] = "1"
ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from MarioBot.ANALYTICS.report_formatter import ReportFormatter
from MarioBot.CORE.config_loader import StrictConfigLoader
from MarioBacktest.ENGINE.tournament_runner import TournamentRunner
from MarioBacktest.ENGINE.vision_parser import Aligned1mDataset
from MarioBacktest.run_trailing_and_sizing_study import (
    _attach_funding,
    _enable_pure_gmm_memoization,
    _eval,
)

PASSPORTS = [
    ("Alpha14", "markov_pure_4h_gmm_conf_antichop_exit_sw_sl5_top14_r15.json"),
    ("V2_TRAIL10", "markov_pure_4h_gmm_conf_antichop_exit_sw_sl5_v2_profit_trail10.json"),
    ("V3_HRON_MA", "markov_pure_4h_gmm_conf_antichop_exit_sw_sl5_v3_hron_ma_1h.json"),
    ("V3_RATCHET3", "markov_pure_4h_gmm_conf_antichop_exit_sw_sl5_v3_ratchet3_1h.json"),
    ("V3_RATCHET5", "markov_pure_4h_gmm_conf_antichop_exit_sw_sl5_v3_ratchet5_1h.json"),
]


def _slice_dataset(
    ds_5y: Aligned1mDataset,
    start_utc: datetime,
    end_utc: Optional[datetime] = None,
    warm_days: int = 220,
) -> Aligned1mDataset:
    s_ms = int(start_utc.timestamp() * 1000)
    ts = ds_5y.sim_ts_ms
    e_i = int(np.searchsorted(ts, int(end_utc.timestamp() * 1000), side="right")) if end_utc is not None else int(ts.shape[0])
    s_i = int(np.searchsorted(ts, s_ms, side="left"))

    if s_i == 0:
        w_ts, w_o, w_v = ds_5y.warmup_ts_ms, ds_5y.warmup_ohlcv, ds_5y.warmup_valid
    else:
        w_ms = s_ms - warm_days * 86_400_000
        w_i = int(np.searchsorted(ts, w_ms, side="left"))
        w_ts, w_o, w_v = ts[w_i:s_i], ds_5y.sim_ohlcv[w_i:s_i], ds_5y.sim_valid[w_i:s_i]

    return Aligned1mDataset(
        symbols=ds_5y.symbols,
        warmup_ts_ms=w_ts,
        warmup_ohlcv=w_o,
        warmup_valid=w_v,
        sim_ts_ms=ts[s_i:e_i],
        sim_ohlcv=ds_5y.sim_ohlcv[s_i:e_i],
        sim_valid=ds_5y.sim_valid[s_i:e_i],
        sim_funding_rates=ds_5y.sim_funding_rates[s_i:e_i] if ds_5y.sim_funding_rates is not None else None,
        sim_funding_mask=ds_5y.sim_funding_mask[s_i:e_i] if ds_5y.sim_funding_mask is not None else None,
    )


def _apply_sizing(raw_p: Dict[str, Any], base_slot: Dict[str, Any], spec: Dict[str, Any]) -> tuple[Dict[str, Any], Dict[str, Any]]:
    p_copy = copy.deepcopy(raw_p)
    if spec.get("port_risk") is not None:
        p_copy["portfolio_risk"]["max_portfolio_risk_ratio"] = float(spec["port_risk"])
    slot_copy = copy.deepcopy(base_slot)
    slot_copy["sizing"].pop("leverage_display", None)
    if spec["mode"] == "reinvest":
        slot_copy["sizing"]["mode"] = "reinvest"
        slot_copy["sizing"]["reinvest"] = {
            "notional_equity_ratio": float(spec["ratio"]),
            "apply_signal_multipliers": bool(spec.get("mult", True)),
        }
    else:
        slot_copy["sizing"]["mode"] = "risk_parity_atr"
        slot_copy["sizing"]["risk_parity_atr"] = {
            "risk_per_trade_usd": float(spec["risk_usd"]),
            "risk_per_trade_equity_ratio": spec["risk_eq"],
            "min_notional_usd": 100.0,
            "max_notional_usd": float(spec.get("max_notional_usd", 700.0)),
            "apply_signal_multipliers": bool(spec.get("mult", True)),
        }
    return p_copy, slot_copy


def _run_slice_list(
    tr: TournamentRunner,
    p_obj: Any,
    slice_pairs: List[tuple[str, Aligned1mDataset]],
) -> Dict[str, Dict[str, Any]]:
    res: Dict[str, Dict[str, Any]] = {}
    for sname, ds_s in slice_pairs:
        t0 = time.perf_counter()
        r = _eval(tr, p_obj, ds_s)
        res[sname] = r
        print(
            f"    {sname:6s}: ${r['end_eq']:9,.2f} ({r['roi_pct']:+7.1f}%) DD={r['max_dd_pct']:5.2f}% "
            f"Min=${r['min_eq']:6.1f} Cal={r['calmar']:4.2f} PF={r['pf']:4.2f} WR={r['wr_pct']:4.1f}% "
            f"tr={r['trades']:4d} F=${r['funding']:+7.1f} [{time.perf_counter()-t0:.1f}s]",
            flush=True,
        )
    gc.collect()
    return res


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--phase", type=int, choices=[1, 2], default=1)
    args = parser.parse_args()

    _enable_pure_gmm_memoization()
    bt_dir = Path(__file__).resolve().parent
    tr = TournamentRunner(bt_dir)
    app_cfg = tr.app_cfg
    base_slot = copy.deepcopy(app_cfg["active_strategies"]["markov_alpha_top14_main"])
    strat_dir = tr.bot_dir / str(app_cfg["paths"]["strategies_dir"])

    loaded_raw: Dict[str, Dict[str, Any]] = {}
    all_syms_set = {"BTCUSDT"}
    for pid, fname in PASSPORTS:
        p_path = strat_dir / fname
        loaded_raw[pid] = StrictConfigLoader.read_json(p_path)
        p_obj = StrictConfigLoader.load_strategy_passport(p_path, slot_cfg=base_slot, slot_id=pid)
        all_syms_set.update(p_obj.symbols)
    all_syms = sorted(all_syms_set)

    funding_dir = bt_dir / "DATA" / "cache_funding"
    if not funding_dir.exists():
        funding_dir = bt_dir / "CACHE" / "funding"
    print(f"Loading 5Y dataset (2021-11-01..2026-12-07, funding={funding_dir.name})...", flush=True)
    t_load = time.perf_counter()
    ds_5y = _attach_funding(
        tr.load_dataset_for_dates(all_syms, "2021-11-01", "2026-12-07", warmup_days=220, skip_download=True),
        funding_dir,
    )
    print(f"Loaded in {time.perf_counter() - t_load:.1f}s | sim_rows={len(ds_5y.sim_ts_ms):,}", flush=True)

    ds_6m = _slice_dataset(ds_5y, datetime(2026, 6, 7, 0, 0, tzinfo=timezone.utc))
    ds_11d = _slice_dataset(ds_5y, datetime(2026, 11, 26, 20, 0, tzinfo=timezone.utc))

    out_json = tr.reports_dir / "five_passports_equal_sizing_verdict.json"
    existing_rows: List[Dict[str, Any]] = []
    if out_json.exists() and args.phase == 2:
        existing_rows = StrictConfigLoader.read_json(out_json).get("rows", [])

    if args.phase == 1:
        slice_pairs = [("11d", ds_11d), ("6m", ds_6m), ("5y", ds_5y)]
        groups: List[Dict[str, Any]] = [
            {"tag": "RP_$25_PR18", "mode": "risk_parity_atr", "risk_usd": 25.0, "risk_eq": None, "mult": True, "port_risk": 0.18, "only": None},
            {"tag": "RP_EQ2.0_PR18", "mode": "risk_parity_atr", "risk_usd": 20.0, "risk_eq": 0.020, "mult": True, "port_risk": 0.18, "only": None},
            {"tag": "REINV12_NATIVE", "mode": "reinvest", "ratio": 0.12, "mult": True, "port_risk": None, "only": ["Alpha14", "V2_TRAIL10", "V3_RATCHET5"]},
        ]
    else:
        ds_is = _slice_dataset(ds_5y, datetime(2021, 11, 1, 0, 0, tzinfo=timezone.utc), datetime(2024, 10, 31, 23, 59, tzinfo=timezone.utc))
        ds_oos = _slice_dataset(ds_5y, datetime(2024, 11, 1, 0, 0, tzinfo=timezone.utc))
        slice_pairs = [("11d", ds_11d), ("6m", ds_6m), ("is_3y", ds_is), ("oos_2y", ds_oos), ("5y", ds_5y)]
        groups = [
            {"tag": "RP_$25_NATIVE", "mode": "risk_parity_atr", "risk_usd": 25.0, "risk_eq": None, "mult": True, "port_risk": None, "only": ["Alpha14", "V2_TRAIL10"], "slices": slice_pairs},
            {"tag": "RP_EQ2.0_PR10", "mode": "risk_parity_atr", "risk_usd": 20.0, "risk_eq": 0.020, "mult": True, "port_risk": 0.10, "only": ["Alpha14", "V2_TRAIL10"], "slices": slice_pairs},
            {"tag": "RP_EQ2.5_PR18", "mode": "risk_parity_atr", "risk_usd": 25.0, "risk_eq": 0.025, "mult": True, "port_risk": 0.18, "only": ["Alpha14", "V2_TRAIL10", "V3_RATCHET5"], "slices": [("6m", ds_6m), ("5y", ds_5y)]},
            {"tag": "IS_OOS_RPEQ20", "mode": "risk_parity_atr", "risk_usd": 20.0, "risk_eq": 0.020, "mult": True, "port_risk": 0.18, "only": ["Alpha14", "V2_TRAIL10", "V3_RATCHET5"], "slices": [("is_3y", ds_is), ("oos_2y", ds_oos)]},
        ]

    rows = list(existing_rows)
    for spec in groups:
        tag = spec["tag"]
        print(f"\n=== {tag} ===", flush=True)
        for pid, fname in PASSPORTS:
            if spec["only"] is not None and pid not in spec["only"]:
                continue
            p_raw, slot_cfg = _apply_sizing(loaded_raw[pid], base_slot, spec)
            port_r = float(p_raw["portfolio_risk"]["max_portfolio_risk_ratio"])
            p_obj = StrictConfigLoader.parse_strategy_passport(p_raw, slot_cfg=slot_cfg, slot_id=f"{pid}__{tag}")
            print(f"  -> {pid} (port_risk={port_r:.2f})", flush=True)
            s_to_run = spec.get("slices", slice_pairs)
            r_map = _run_slice_list(tr, p_obj, s_to_run)
            rows = [x for x in rows if not (x["tag"] == tag and x["passport_id"] == pid)]
            rows.append({"tag": tag, "passport_id": pid, "file": fname, "port_risk": port_r, "results": r_map})
            ReportFormatter.export_json(
                out_json,
                {"generated_utc": datetime.now(timezone.utc).isoformat(), "funding_dir": funding_dir.name, "rows": rows},
            )

    print(f"\nPhase {args.phase} complete -> {out_json}", flush=True)


if __name__ == "__main__":
    main()
