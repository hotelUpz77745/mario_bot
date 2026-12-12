# Path: MarioBacktest/run_tier1_tier2_pool_study.py
# Role: Исследование классического Маркова на расширенном пуле Tier-1+Tier-2 (32 монеты, max_open=10) и изолированном Tier-2 (18/15 монет) за 5Y, IS/OOS и 6M

from __future__ import annotations

import argparse
import copy
import dataclasses
import gc
import os
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

os.environ["MARIO_BACKTEST"] = "1"
ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from MarioBot.ANALYTICS.report_formatter import ReportFormatter
from MarioBot.CORE.config_loader import StrictConfigLoader
from MarioBacktest.ENGINE.tournament_runner import TournamentRunner
from MarioBacktest.ENGINE.vision_parser import Aligned1mDataset
from MarioBacktest.run_trailing_and_sizing_study import _enable_pure_gmm_memoization, _eval

TIER1_14: Tuple[str, ...] = (
    "ADAUSDT", "SOLUSDT", "AVAXUSDT", "DOGEUSDT", "1000SHIBUSDT", "HBARUSDT", "SUIUSDT",
    "UNIUSDT", "XRPUSDT", "BCHUSDT", "BNBUSDT", "ETHUSDT", "LINKUSDT", "XLMUSDT",
)
TIER2_18: Tuple[str, ...] = (
    "NEARUSDT", "LTCUSDT", "TAOUSDT", "QNTUSDT", "1000PEPEUSDT", "AAVEUSDT", "ENAUSDT",
    "ONDOUSDT", "DOTUSDT", "ALGOUSDT", "ICPUSDT", "WLDUSDT", "ETCUSDT", "ARBUSDT",
    "JUPUSDT", "ATOMUSDT", "INJUSDT", "FILUSDT",
)
TIER2_FILTERED15: Tuple[str, ...] = tuple(s for s in TIER2_18 if s not in ("ICPUSDT", "QNTUSDT", "JUPUSDT"))
TIER1_PLUS_TIER2_32: Tuple[str, ...] = TIER1_14 + TIER2_18
TIER1_PLUS_FILTERED29: Tuple[str, ...] = TIER1_14 + TIER2_FILTERED15
TIER2_CLASSIC9_5Y: Tuple[str, ...] = ("NEARUSDT", "LTCUSDT", "AAVEUSDT", "DOTUSDT", "ALGOUSDT", "ICPUSDT", "ETCUSDT", "ATOMUSDT", "FILUSDT")
TIER2_MOM10: Tuple[str, ...] = ("NEARUSDT", "WLDUSDT", "1000PEPEUSDT", "ARBUSDT", "INJUSDT", "ENAUSDT", "ONDOUSDT", "TAOUSDT", "FILUSDT", "ETCUSDT")
TIER1_PLUS_T2_MOM5: Tuple[str, ...] = TIER1_14 + ("NEARUSDT", "WLDUSDT", "1000PEPEUSDT", "ARBUSDT", "INJUSDT")


def _attach_funding_multi(dataset: Aligned1mDataset, funding_dirs: Sequence[Path]) -> Aligned1mDataset:
    start_ms = int(dataset.sim_ts_ms[0])
    end_ms = int(dataset.sim_ts_ms[-1]) + 60_000
    t_len = int(dataset.sim_ts_ms.shape[0])
    s_len = len(dataset.symbols)
    rates = np.zeros((t_len, s_len), dtype=np.float64)
    mask = np.zeros(t_len, dtype=bool)
    for col, sym in enumerate(dataset.symbols):
        best_ts: Optional[np.ndarray] = None
        best_rt: Optional[np.ndarray] = None
        for d in funding_dirs:
            p = d / f"{sym}_funding.npz"
            if not p.exists():
                continue
            with np.load(p, allow_pickle=False) as fz:
                ts_arr = fz["ts_ms"].astype(np.int64)
                rt_arr = fz["rate"].astype(np.float64)
            if ts_arr.shape[0] > 0 and (best_ts is None or int(ts_arr[-1]) > int(best_ts[-1])):
                best_ts, best_rt = ts_arr, rt_arr
        if best_ts is None or best_rt is None:
            continue
        in_rng = (best_ts >= start_ms) & (best_ts <= end_ms)
        ts_arr, rt_arr = best_ts[in_rng], best_rt[in_rng]
        if ts_arr.shape[0] == 0:
            continue
        idx = np.searchsorted(dataset.sim_ts_ms, ts_arr, side="left")
        valid_i = idx < t_len
        idx = idx[valid_i]
        rates[idx, col] = rt_arr[valid_i]
        mask[idx] = True
    return dataclasses.replace(dataset, sim_funding_rates=rates, sim_funding_mask=mask)


def _slice_dataset(ds_5y: Aligned1mDataset, start_utc: datetime, end_utc: Optional[datetime] = None, warm_days: int = 220) -> Aligned1mDataset:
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
        warmup_ts_ms=w_ts, warmup_ohlcv=w_o, warmup_valid=w_v,
        sim_ts_ms=ts[s_i:e_i], sim_ohlcv=ds_5y.sim_ohlcv[s_i:e_i], sim_valid=ds_5y.sim_valid[s_i:e_i],
        sim_funding_rates=ds_5y.sim_funding_rates[s_i:e_i] if ds_5y.sim_funding_rates is not None else None,
        sim_funding_mask=ds_5y.sim_funding_mask[s_i:e_i] if ds_5y.sim_funding_mask is not None else None,
    )


def _coin_breakdown(trades: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    by_sym: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for t in trades:
        by_sym[str(t["symbol"])].append(t)
    rows: List[Dict[str, Any]] = []
    for sym, tlist in by_sym.items():
        net = sum(float(t["net_pnl_usd"]) for t in tlist)
        wins = [float(t["net_pnl_usd"]) for t in tlist if float(t["net_pnl_usd"]) > 0]
        losses = [-float(t["net_pnl_usd"]) for t in tlist if float(t["net_pnl_usd"]) < 0]
        pf = (sum(wins) / sum(losses)) if losses and sum(losses) > 0 else (99.0 if wins else 0.0)
        rows.append({
            "symbol": sym,
            "tier": "T1" if sym in TIER1_14 else "T2",
            "trades": len(tlist),
            "wr_pct": round(100.0 * len(wins) / len(tlist), 1) if tlist else 0.0,
            "net_pnl_usd": round(net, 2),
            "pf": round(pf, 2),
        })
    return sorted(rows, key=lambda r: r["net_pnl_usd"], reverse=True)


def _build_passport(
    raw_base: Dict[str, Any],
    base_slot: Dict[str, Any],
    spec: Dict[str, Any],
) -> Any:
    p_raw = copy.deepcopy(raw_base)
    p_raw["portfolio_risk"]["max_portfolio_risk_ratio"] = float(spec.get("port_risk", p_raw["portfolio_risk"]["max_portfolio_risk_ratio"]))
    p_raw["portfolio_risk"]["max_same_side_positions"] = int(spec.get("same_side", p_raw["portfolio_risk"]["max_same_side_positions"]))
    slot_cfg = copy.deepcopy(base_slot)
    slot_cfg["symbols"] = list(spec["symbols"])
    slot_cfg["max_open_positions"] = int(spec.get("max_open", 10))
    if spec["mode"] == "reinvest":
        slot_cfg["sizing"]["mode"] = "reinvest"
        slot_cfg["sizing"]["reinvest"] = {"notional_equity_ratio": float(spec["ratio"]), "apply_signal_multipliers": True}
    else:
        slot_cfg["sizing"]["mode"] = "risk_parity_atr"
        slot_cfg["sizing"]["risk_parity_atr"] = {
            "risk_per_trade_usd": float(spec["risk_usd"]),
            "risk_per_trade_equity_ratio": spec["risk_eq"],
            "min_notional_usd": float(spec.get("min_notional", 100.0)),
            "max_notional_usd": float(spec.get("max_notional", 700.0)),
            "apply_signal_multipliers": True,
        }
    return StrictConfigLoader.parse_strategy_passport(p_raw, slot_cfg=slot_cfg, slot_id=spec["id"])


def _run_stage(stage: str) -> None:
    _enable_pure_gmm_memoization()
    bt_dir = Path(__file__).resolve().parent
    alt_1m_dir = (bt_dir.parent.parent / "MarioGrid" / "MarioGridBacktest" / "CACHE" / "alt_pool_1m").resolve()
    alt_fund_dir = (bt_dir.parent.parent / "MarioGrid" / "MarioGridBacktest" / "CACHE" / "alt_pool_funding").resolve()

    tr = TournamentRunner(bt_dir)
    if alt_1m_dir not in tr.parser.extra_cache_dirs:
        tr.parser.extra_cache_dirs.append(alt_1m_dir)

    base_slot = copy.deepcopy(tr.app_cfg["active_strategies"]["markov_alpha_top14_main"])
    strat_dir = tr.bot_dir / str(tr.app_cfg["paths"]["strategies_dir"])
    raw_a14 = StrictConfigLoader.read_json(strat_dir / "markov_pure_4h_gmm_conf_antichop_exit_sw_sl5_top14_r15.json")
    raw_v2 = StrictConfigLoader.read_json(strat_dir / "markov_pure_4h_gmm_conf_antichop_exit_sw_sl5_v2_profit_trail10.json")
    funding_dirs = [alt_fund_dir, bt_dir / "DATA" / "cache_funding", bt_dir / "CACHE" / "funding"]

    if stage == "t1t2":
        all_syms = sorted(set(TIER1_PLUS_TIER2_32) | {"BTCUSDT"})
        specs: List[Dict[str, Any]] = [
            {"id": "T1T2_32__Alpha14__RP2.0_PR10_ss5", "raw": raw_a14, "symbols": TIER1_PLUS_TIER2_32, "max_open": 10, "port_risk": 0.10, "same_side": 5, "mode": "risk_parity_atr", "risk_usd": 20.0, "risk_eq": 0.020, "oos": True, "trades_dump": True},
            {"id": "T1T2_32__Alpha14__RP2.0_PR15_ss7", "raw": raw_a14, "symbols": TIER1_PLUS_TIER2_32, "max_open": 10, "port_risk": 0.15, "same_side": 7, "mode": "risk_parity_atr", "risk_usd": 20.0, "risk_eq": 0.020, "oos": True, "trades_dump": False},
            {"id": "T1T2_32__V2_TRAIL10__RP2.0_PR10", "raw": raw_v2, "symbols": TIER1_PLUS_TIER2_32, "max_open": 10, "port_risk": 0.10, "same_side": 5, "mode": "risk_parity_atr", "risk_usd": 20.0, "risk_eq": 0.020, "oos": False, "trades_dump": False},
            {"id": "T1T2_32__Alpha14__REINV12_PR10", "raw": raw_a14, "symbols": TIER1_PLUS_TIER2_32, "max_open": 10, "port_risk": 0.10, "same_side": 5, "mode": "reinvest", "ratio": 0.12, "oos": False, "trades_dump": False},
            {"id": "T1T2_29F__Alpha14__RP2.0_PR10", "raw": raw_a14, "symbols": TIER1_PLUS_FILTERED29, "max_open": 10, "port_risk": 0.10, "same_side": 5, "mode": "risk_parity_atr", "risk_usd": 20.0, "risk_eq": 0.020, "oos": True, "trades_dump": False},
        ]
    elif stage == "smart":
        all_syms = sorted(set(TIER1_PLUS_T2_MOM5) | set(TIER2_MOM10) | {"BTCUSDT"})
        specs = [
            {"id": "SMART_T1_14__Alpha14__RP2.0_PR10", "raw": raw_a14, "symbols": TIER1_14, "max_open": 10, "port_risk": 0.10, "same_side": 5, "mode": "risk_parity_atr", "risk_usd": 20.0, "risk_eq": 0.020, "oos": True, "trades_dump": False},
            {"id": "SMART_T1+T2M5_19__Alpha14__RP2.0_PR10", "raw": raw_a14, "symbols": TIER1_PLUS_T2_MOM5, "max_open": 10, "port_risk": 0.10, "same_side": 5, "mode": "risk_parity_atr", "risk_usd": 20.0, "risk_eq": 0.020, "oos": True, "trades_dump": False},
            {"id": "SMART_T1+T2M5_19__Alpha14__RP2.0_PR13_ss6", "raw": raw_a14, "symbols": TIER1_PLUS_T2_MOM5, "max_open": 10, "port_risk": 0.13, "same_side": 6, "mode": "risk_parity_atr", "risk_usd": 20.0, "risk_eq": 0.020, "oos": True, "trades_dump": False},
            {"id": "SMART_T2_MOM10__Alpha14__RP2.0_PR10", "raw": raw_a14, "symbols": TIER2_MOM10, "max_open": 10, "port_risk": 0.10, "same_side": 5, "mode": "risk_parity_atr", "risk_usd": 20.0, "risk_eq": 0.020, "oos": True, "trades_dump": False},
            {"id": "SMART_T2_MOM10__V2_TRAIL10__RP2.0_PR10", "raw": raw_v2, "symbols": TIER2_MOM10, "max_open": 10, "port_risk": 0.10, "same_side": 5, "mode": "risk_parity_atr", "risk_usd": 20.0, "risk_eq": 0.020, "oos": True, "trades_dump": False},
        ]
    else:
        all_syms = sorted(set(TIER2_18) | {"BTCUSDT"})
        specs = [
            {"id": "T2_18__Alpha14__RP2.0_PR10_ss5", "raw": raw_a14, "symbols": TIER2_18, "max_open": 10, "port_risk": 0.10, "same_side": 5, "mode": "risk_parity_atr", "risk_usd": 20.0, "risk_eq": 0.020, "oos": True, "trades_dump": True},
            {"id": "T2_18__Alpha14__RP1.5_PR10_m60", "raw": raw_a14, "symbols": TIER2_18, "max_open": 10, "port_risk": 0.10, "same_side": 5, "mode": "risk_parity_atr", "risk_usd": 15.0, "risk_eq": 0.015, "min_notional": 60.0, "oos": True, "trades_dump": False},
            {"id": "T2_18__Alpha14__RP1.2_PR10_m60", "raw": raw_a14, "symbols": TIER2_18, "max_open": 10, "port_risk": 0.10, "same_side": 5, "mode": "risk_parity_atr", "risk_usd": 12.0, "risk_eq": 0.012, "min_notional": 60.0, "oos": False, "trades_dump": False},
            {"id": "T2_18__Alpha14__RP2.0_PR15_ss6", "raw": raw_a14, "symbols": TIER2_18, "max_open": 10, "port_risk": 0.15, "same_side": 6, "mode": "risk_parity_atr", "risk_usd": 20.0, "risk_eq": 0.020, "oos": True, "trades_dump": False},
            {"id": "T2_18__V2_TRAIL10__RP2.0_PR10", "raw": raw_v2, "symbols": TIER2_18, "max_open": 10, "port_risk": 0.10, "same_side": 5, "mode": "risk_parity_atr", "risk_usd": 20.0, "risk_eq": 0.020, "oos": True, "trades_dump": False},
            {"id": "T2_18__Alpha14__REINV12_PR10", "raw": raw_a14, "symbols": TIER2_18, "max_open": 10, "port_risk": 0.10, "same_side": 5, "mode": "reinvest", "ratio": 0.12, "oos": False, "trades_dump": False},
            {"id": "T2_15F__Alpha14__RP2.0_PR10_ss5", "raw": raw_a14, "symbols": TIER2_FILTERED15, "max_open": 10, "port_risk": 0.10, "same_side": 5, "mode": "risk_parity_atr", "risk_usd": 20.0, "risk_eq": 0.020, "oos": True, "trades_dump": False},
            {"id": "T2_CL9__Alpha14__RP2.0_PR10_ss5", "raw": raw_a14, "symbols": TIER2_CLASSIC9_5Y, "max_open": 10, "port_risk": 0.10, "same_side": 5, "mode": "risk_parity_atr", "risk_usd": 20.0, "risk_eq": 0.020, "oos": True, "trades_dump": False},
        ]

    print(f"[{stage}] Loading 5Y dataset for {len(all_syms)} symbols (skip_download=True)...", flush=True)
    t0 = time.perf_counter()
    ds_5y = _attach_funding_multi(
        tr.load_dataset_for_dates(all_syms, "2021-11-01", "2026-12-07", warmup_days=220, skip_download=True),
        funding_dirs,
    )
    print(f"[{stage}] Loaded in {time.perf_counter()-t0:.1f}s | rows={len(ds_5y.sim_ts_ms):,}", flush=True)

    ds_is = _slice_dataset(ds_5y, datetime(2021, 11, 1, 0, 0, tzinfo=timezone.utc), datetime(2024, 10, 31, 23, 59, tzinfo=timezone.utc))
    ds_oos = _slice_dataset(ds_5y, datetime(2024, 11, 1, 0, 0, tzinfo=timezone.utc))
    ds_6m = _slice_dataset(ds_5y, datetime(2026, 6, 7, 0, 0, tzinfo=timezone.utc))

    out_json = tr.reports_dir / "tier1_tier2_pool_study.json"
    saved: Dict[str, Any] = StrictConfigLoader.read_json(out_json) if out_json.exists() else {"stages": {}}
    stage_rows: List[Dict[str, Any]] = []
    breakdowns: Dict[str, Any] = {}

    for sp in specs:
        sid = sp["id"]
        p_obj = _build_passport(sp["raw"], base_slot, sp)
        inc_tr = bool(sp["trades_dump"])
        print(f"\n-> [{sid}] ({len(sp['symbols'])} syms)", flush=True)
        row: Dict[str, Any] = {"id": sid, "syms_n": len(sp["symbols"]), "6m": None, "5y": None, "is_3y": None, "oos_2y": None}
        for key, ds_s, dump_flag in [
            ("6m", ds_6m, inc_tr),
            ("5y", ds_5y, inc_tr),
            ("is_3y", ds_is, False),
            ("oos_2y", ds_oos, False),
        ]:
            if key in ("is_3y", "oos_2y") and not sp["oos"]:
                continue
            t_s = time.perf_counter()
            r = _eval(tr, p_obj, ds_s, include_trades=dump_flag)
            if dump_flag:
                breakdowns[f"{sid}__{key}"] = _coin_breakdown(r.pop("trades_list", []))
            row[key] = r
            print(
                f"   {key:6s}: ${r['end_eq']:9,.2f} ({r['roi_pct']:+7.1f}%) DD={r['max_dd_pct']:5.2f}% "
                f"Cal={r['calmar']:4.2f} PF={r['pf']:4.2f} WR={r['wr_pct']:4.1f}% tr={r['trades']:4d} [{time.perf_counter()-t_s:.1f}s]",
                flush=True,
            )
            saved["stages"][stage] = {"rows": stage_rows + [row], "breakdowns": breakdowns}
            saved["generated_utc"] = datetime.now(timezone.utc).isoformat()
            ReportFormatter.export_json(out_json, saved)
        stage_rows.append(row)
        gc.collect()

    del ds_5y, ds_is, ds_oos, ds_6m
    gc.collect()
    print(f"[{stage}] Complete -> {out_json}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--stage", choices=["t1t2", "t2", "smart"], required=True)
    args = parser.parse_args()
    _run_stage(args.stage)


if __name__ == "__main__":
    main()
