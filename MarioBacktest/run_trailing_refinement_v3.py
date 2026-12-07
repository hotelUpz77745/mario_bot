# Path: MarioBacktest/run_trailing_refinement_v3.py
# Role: Таргетный раунд v3: проверка reentry_mode='on_flip_only' + entry_ATR-якорь + сжимающиеся ступени на 11d/6M/5Y + матрица risk_parity_atr

from __future__ import annotations

import copy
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
from MarioBot.CORE.config_loader import StrictConfigLoader
from MarioBacktest.ENGINE.tournament_runner import TournamentRunner
from MarioBacktest.ENGINE.vision_parser import Aligned1mDataset
from MarioBacktest.run_trailing_and_sizing_study import (
    STAGES_3PCT,
    STAGES_5PCT_BALANCED,
    _attach_funding,
    _enable_pure_gmm_memoization,
    _eval,
    _step_cfg,
)

# Ступени с сохранением жирных 5Y-хвостов + жёстким дожимом на климаксе (+20..+28% как 4-5 декабря!)
STAGES_10P_BREATHE = [
    {"name": "L1_ARM_10P", "activation_atr_mult": 5.0, "min_activation_profit_ratio": 0.10, "trail_distance_atr_mult": 3.0, "min_floor_profit_ratio": 0.05},
    {"name": "L2_STEP_18P", "activation_atr_mult": 8.0, "min_activation_profit_ratio": 0.18, "trail_distance_atr_mult": 2.25, "min_floor_profit_ratio": 0.10},
    {"name": "L3_TIGHT_24P", "activation_atr_mult": 10.5, "min_activation_profit_ratio": 0.24, "trail_distance_atr_mult": 1.5, "min_floor_profit_ratio": 0.16},
    {"name": "L4_CLIMAX_32P", "activation_atr_mult": 14.0, "min_activation_profit_ratio": 0.32, "trail_distance_atr_mult": 1.15, "min_floor_profit_ratio": 0.24},
]

STAGES_CLIMAX_16P = [
    {"name": "L1_ARM_16P", "activation_atr_mult": 8.0, "min_activation_profit_ratio": 0.16, "trail_distance_atr_mult": 3.5, "min_floor_profit_ratio": 0.05},
    {"name": "L2_STEP_22P", "activation_atr_mult": 10.0, "min_activation_profit_ratio": 0.22, "trail_distance_atr_mult": 2.5, "min_floor_profit_ratio": 0.12},
    {"name": "L3_TIGHT_27P", "activation_atr_mult": 12.0, "min_activation_profit_ratio": 0.27, "trail_distance_atr_mult": 1.75, "min_floor_profit_ratio": 0.19},
    {"name": "L4_CLIMAX_38P", "activation_atr_mult": 16.0, "min_activation_profit_ratio": 0.38, "trail_distance_atr_mult": 1.25, "min_floor_profit_ratio": 0.28},
]

STAGES_TREND_20P = [
    {"name": "L1_ARM_20P", "activation_atr_mult": 10.0, "min_activation_profit_ratio": 0.20, "trail_distance_atr_mult": 3.5, "min_floor_profit_ratio": 0.05},
    {"name": "L2_STEP_26P", "activation_atr_mult": 12.0, "min_activation_profit_ratio": 0.26, "trail_distance_atr_mult": 2.25, "min_floor_profit_ratio": 0.15},
    {"name": "L3_TIGHT_35P", "activation_atr_mult": 16.0, "min_activation_profit_ratio": 0.35, "trail_distance_atr_mult": 1.75, "min_floor_profit_ratio": 0.24},
    {"name": "L4_CLIMAX_50P", "activation_atr_mult": 22.0, "min_activation_profit_ratio": 0.50, "trail_distance_atr_mult": 1.25, "min_floor_profit_ratio": 0.38},
]

STAGES_TREND_20P_STEP = [
    {"name": "L1_ARM_18P", "activation_atr_mult": 9.0, "min_activation_profit_ratio": 0.18, "trail_distance_atr_mult": 3.0, "min_floor_profit_ratio": 0.05},
    {"name": "L2_STEP_25P", "activation_atr_mult": 11.0, "min_activation_profit_ratio": 0.25, "trail_distance_atr_mult": 2.0, "min_floor_profit_ratio": 0.16},
    {"name": "L3_TIGHT_34P", "activation_atr_mult": 15.0, "min_activation_profit_ratio": 0.34, "trail_distance_atr_mult": 1.5, "min_floor_profit_ratio": 0.24},
    {"name": "L4_CLIMAX_48P", "activation_atr_mult": 20.0, "min_activation_profit_ratio": 0.48, "trail_distance_atr_mult": 1.25, "min_floor_profit_ratio": 0.36},
]

HRON_MA_CROSS = {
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
}

V3_CANDIDATES: List[Dict[str, Any]] = [
    {"id": "V2_LEGACY", "reentry": "always", "cfg": None},
    {"id": "v2_eatr_ctrl_4h", "reentry": "always", "cfg": {"mode": "legacy_atr_trail", "eval_cadence": "4h_close", "atr_anchor_mode": "entry_atr", "activation_atr_mult": 10.0, "distance_atr_mult": 3.5}},
    {"id": "v2_eatr_onflip_4h", "reentry": "on_flip_only", "cfg": {"mode": "legacy_atr_trail", "eval_cadence": "4h_close", "atr_anchor_mode": "entry_atr", "activation_atr_mult": 10.0, "distance_atr_mult": 3.5}},
    {"id": "step_3pct_1h_onflip", "reentry": "on_flip_only", "cfg": _step_cfg("1h_close", "entry_atr", 0.015, STAGES_3PCT)},
    {"id": "step_5pct_1h_onflip", "reentry": "on_flip_only", "cfg": _step_cfg("1h_close", "entry_atr", 0.03, STAGES_5PCT_BALANCED)},
    {"id": "step_10p_4h_onflip", "reentry": "on_flip_only", "cfg": _step_cfg("4h_close", "entry_atr", 0.05, STAGES_10P_BREATHE)},
    {"id": "step_climax16_4h_alw", "reentry": "always", "cfg": _step_cfg("4h_close", "entry_atr", 0.05, STAGES_CLIMAX_16P)},
    {"id": "step_climax16_4h_flip", "reentry": "on_flip_only", "cfg": _step_cfg("4h_close", "entry_atr", 0.05, STAGES_CLIMAX_16P)},
    {"id": "step_climax16_1h_flip", "reentry": "on_flip_only", "cfg": _step_cfg("1h_close", "entry_atr", 0.05, STAGES_CLIMAX_16P)},
    {"id": "step_trend18_4h_alw", "reentry": "always", "cfg": _step_cfg("4h_close", "entry_atr", 0.05, STAGES_TREND_20P_STEP)},
    {"id": "step_trend18_4h_flip", "reentry": "on_flip_only", "cfg": _step_cfg("4h_close", "entry_atr", 0.05, STAGES_TREND_20P_STEP)},
    {"id": "step_trend20_4h_alw", "reentry": "always", "cfg": _step_cfg("4h_close", "entry_atr", 0.05, STAGES_TREND_20P)},
    {"id": "step_trend20_4h_flip", "reentry": "on_flip_only", "cfg": _step_cfg("4h_close", "entry_atr", 0.05, STAGES_TREND_20P)},
    {"id": "hron_ma_cross_onflip", "reentry": "on_flip_only", "cfg": HRON_MA_CROSS},
]


def main() -> None:
    _enable_pure_gmm_memoization()
    bt_dir = Path(__file__).resolve().parent
    tr = TournamentRunner(bt_dir)
    app_cfg = tr.app_cfg
    base_slot = copy.deepcopy(app_cfg["active_strategies"]["markov_alpha_top14_main"])
    v2_path = tr.bot_dir / str(app_cfg["paths"]["strategies_dir"]) / "markov_pure_4h_gmm_conf_antichop_exit_sw_sl5_v2_profit_trail10.json"
    v2_raw = StrictConfigLoader.read_json(v2_path)
    v2_passport = StrictConfigLoader.load_strategy_passport(v2_path, slot_cfg=base_slot, slot_id="V2_LEGACY")
    all_syms = sorted(set(v2_passport.symbols) | {"BTCUSDT"})

    print("Loading single 5Y dataset (slicing 6M + 11d views in RAM)...", flush=True)
    ds_5y = _attach_funding(
        tr.load_dataset_for_dates(all_syms, "2021-11-01", "2026-12-07", warmup_days=220, skip_download=True),
        bt_dir / "CACHE" / "funding",
    )

    def _view(start_utc: datetime, warm_days: int = 220) -> Aligned1mDataset:
        s_ms = int(start_utc.timestamp() * 1000)
        w_ms = s_ms - warm_days * 86_400_000
        ts = ds_5y.sim_ts_ms
        w_i = int(np.searchsorted(ts, w_ms, side="left"))
        s_i = int(np.searchsorted(ts, s_ms, side="left"))
        return Aligned1mDataset(
            symbols=ds_5y.symbols,
            warmup_ts_ms=ts[w_i:s_i],
            warmup_ohlcv=ds_5y.sim_ohlcv[w_i:s_i],
            warmup_valid=ds_5y.sim_valid[w_i:s_i],
            sim_ts_ms=ts[s_i:],
            sim_ohlcv=ds_5y.sim_ohlcv[s_i:],
            sim_valid=ds_5y.sim_valid[s_i:],
            sim_funding_rates=ds_5y.sim_funding_rates[s_i:] if ds_5y.sim_funding_rates is not None else None,
            sim_funding_mask=ds_5y.sim_funding_mask[s_i:] if ds_5y.sim_funding_mask is not None else None,
        )

    ds_6m = _view(datetime(2026, 6, 7, 0, 0, tzinfo=timezone.utc), warm_days=220)
    ds_live = _view(datetime(2026, 11, 26, 20, 0, tzinfo=timezone.utc), warm_days=220)

    print("\n=== V3 REFINEMENT: 11d + 6M + 5Y (Reinvest 12%, $1,000) ===", flush=True)
    v3_rows: List[Dict[str, Any]] = []
    raw_by_id: Dict[str, Dict[str, Any]] = {}
    for cand in V3_CANDIDATES:
        cid = cand["id"]
        raw = copy.deepcopy(v2_raw)
        raw["strategy_id"] = cid
        raw["signal"]["params"]["reentry_mode"] = cand["reentry"]
        if cand["cfg"] is not None:
            raw["signal"]["params"]["profit_trailing"] = cand["cfg"]
        raw_by_id[cid] = raw
        p_obj = StrictConfigLoader.parse_strategy_passport(raw, slot_cfg=base_slot, slot_id=cid)
        r_live = _eval(tr, p_obj, ds_live, include_trades=True)
        r_6m = _eval(tr, p_obj, ds_6m)
        r_5y = _eval(tr, p_obj, ds_5y)
        tr_c = r_live["exit_reasons"].get("PROFIT_TRAIL", 0) + r_live["exit_reasons"].get("MA_TRAIL_EXIT", 0)
        v3_rows.append({"id": cid, "reentry": cand["reentry"], "live_11d": r_live, "6m": r_6m, "5y": r_5y})
        print(
            f"[{cid:22s}] | 11d: ${r_live['end_eq']:7.2f} (Net={r_live['net_pnl']:+6.2f} DD={r_live['max_dd_pct']:4.1f}% tr={r_live['trades']:2d} trail={tr_c}) "
            f"| 6M: ${r_6m['end_eq']:7.2f} (DD={r_6m['max_dd_pct']:5.2f}%) "
            f"| 5Y: ${r_5y['end_eq']:9,.2f} CAGR={r_5y['cagr_pct']:5.1f}% DD={r_5y['max_dd_pct']:5.2f}% Min=${r_5y['min_eq']:6.1f} Cal={r_5y['calmar']:4.2f} PF={r_5y['pf']:4.2f} WR={r_5y['wr_pct']:4.1f}%",
            flush=True,
        )

    # Выбираем лучшего среди новых с жёстким приоритетом: не уронить 5Y Calmar + выжать максимум на 11d и 6M!
    non_base = [r for r in v3_rows if r["id"] != "V2_LEGACY"]
    best = max(
        non_base,
        key=lambda r: (
            r["5y"]["calmar"] * 1.2
            + (r["live_11d"]["net_pnl"] / 100.0) * 0.7
            + (r["6m"]["roi_pct"] / 100.0) * 0.4
            - (r["live_11d"]["max_dd_pct"] / 20.0) * 0.2
        ),
    )
    win_id = best["id"]
    print(f"\n=== WINNER V3: [{win_id}] — 11d Trades ===", flush=True)
    for t in best["live_11d"]["trades_list"]:
        print(f"  {t['symbol']:12s} {t['side']:5s} not=${t['notional_usd']:5.1f} in={t['entry_price']} out={t['exit_price']} MFE=+{t['mfe_pct']}% ratch={t['ratchets']} Net=${t['net_pnl_usd']:+.2f} ({t['net_pct_entry']:+.1f}%) [{t['reason']}]", flush=True)

    print(f"\n=== RISK_PARITY_ATR SIZING MATRIX ON V3 WINNER [{win_id}] (min=$100, max=$700) ===", flush=True)
    sizing_specs = [
        {"name": "REINV_12%", "mode": "reinvest", "ratio": 0.12, "port_risk": 0.10},
        {"name": "RP_FIX_$20_m1", "mode": "risk_parity_atr", "risk_usd": 20.0, "risk_eq": None, "mult": True, "port_risk": 0.15},
        {"name": "RP_FIX_$25_m1", "mode": "risk_parity_atr", "risk_usd": 25.0, "risk_eq": None, "mult": True, "port_risk": 0.18},
        {"name": "RP_FIX_$30_m1", "mode": "risk_parity_atr", "risk_usd": 30.0, "risk_eq": None, "mult": True, "port_risk": 0.20},
        {"name": "RP_FIX_$35_m1", "mode": "risk_parity_atr", "risk_usd": 35.0, "risk_eq": None, "mult": True, "port_risk": 0.22},
        {"name": "RP_FIX_$40_m1", "mode": "risk_parity_atr", "risk_usd": 40.0, "risk_eq": None, "mult": True, "port_risk": 0.25},
        {"name": "RP_FIX_$30_m0", "mode": "risk_parity_atr", "risk_usd": 30.0, "risk_eq": None, "mult": False, "port_risk": 0.20},
        {"name": "RP_EQ_2.0%_m1", "mode": "risk_parity_atr", "risk_usd": 20.0, "risk_eq": 0.020, "mult": True, "port_risk": 0.15},
        {"name": "RP_EQ_2.5%_m1", "mode": "risk_parity_atr", "risk_usd": 25.0, "risk_eq": 0.025, "mult": True, "port_risk": 0.18},
        {"name": "RP_EQ_3.0%_m1", "mode": "risk_parity_atr", "risk_usd": 30.0, "risk_eq": 0.030, "mult": True, "port_risk": 0.20},
    ]
    sizing_rows: List[Dict[str, Any]] = []
    for sspec in sizing_specs:
        p_copy = copy.deepcopy(raw_by_id[win_id])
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
        p_obj = StrictConfigLoader.parse_strategy_passport(p_copy, slot_cfg=slot_copy, slot_id=f"{win_id}__{sspec['name']}")
        r_live = _eval(tr, p_obj, ds_live, include_trades=True)
        r_6m = _eval(tr, p_obj, ds_6m)
        r_5y = _eval(tr, p_obj, ds_5y)
        sizing_rows.append({"sizing": sspec["name"], "spec": sspec, "live_11d": r_live, "6m": r_6m, "5y": r_5y})
        print(
            f"[{sspec['name']:14s}] | 11d: ${r_live['end_eq']:7.2f} (Net={r_live['net_pnl']:+7.2f} Pk=${r_live['peak_eq']:7.2f} DD={r_live['max_dd_pct']:4.1f}%) "
            f"| 6M: ${r_6m['end_eq']:8,.2f} DD={r_6m['max_dd_pct']:5.2f}% Min=${r_6m['min_eq']:6.1f} "
            f"| 5Y: ${r_5y['end_eq']:10,.2f} DD={r_5y['max_dd_pct']:5.2f}% Min=${r_5y['min_eq']:6.1f} Cal={r_5y['calmar']:4.2f}",
            flush=True,
        )

    out_p = tr.reports_dir / "trailing_refinement_v3.json"
    ReportFormatter.export_json(
        out_p,
        {
            "generated_utc": datetime.now(timezone.utc).isoformat(),
            "winner_v3": win_id,
            "candidates": v3_rows,
            "sizing_matrix": sizing_rows,
        },
    )
    print(f"\nSaved v3 study -> {out_p}", flush=True)


if __name__ == "__main__":
    main()
