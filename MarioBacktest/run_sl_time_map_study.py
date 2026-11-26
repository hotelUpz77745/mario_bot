# Path: MarioBacktest/run_sl_time_map_study.py
# Role: Генерация бэктест-паспортов с картой тайм-стопов (sl_time_map) на базе V2_PROFIT_TRAIL10 и 5Y+6M прогон с реальным Funding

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
from MarioBacktest.ENGINE.funding_parser import BinanceFundingRateParser
from MarioBacktest.ENGINE.tournament_runner import TournamentRunner
from MarioBacktest.ENGINE.vision_parser import Aligned1mDataset


DAY_SEC = 86_400

VARIANT_SPECS: List[Dict[str, Any]] = [
    {
        "id": "v2_slmap_1atr_2d_hold",
        "desc": "V2 + sl_time_map (hold_age): >=1*ATR убытка после 2д",
        "mode": "hold_age",
        "sl_time_map": {"sl": {"1atr": 2 * DAY_SEC, "5atr": "inf"}},
    },
    {
        "id": "v2_slmap_1atr_4d_hold",
        "desc": "V2 + sl_time_map (hold_age): >=1*ATR убытка после 4д",
        "mode": "hold_age",
        "sl_time_map": {"sl": {"1atr": 4 * DAY_SEC, "5atr": "inf"}},
    },
    {
        "id": "v2_slmap_1atr_6d_hold",
        "desc": "V2 + sl_time_map (hold_age): >=1*ATR убытка после 6д",
        "mode": "hold_age",
        "sl_time_map": {"sl": {"1atr": 6 * DAY_SEC, "5atr": "inf"}},
    },
    {
        "id": "v2_slmap_2atr2d_1atr4d_hold",
        "desc": "V2 + лестница (hold_age): >=2*ATR после 2д, >=1*ATR после 4д",
        "mode": "hold_age",
        "sl_time_map": {"sl": {"2atr": 2 * DAY_SEC, "1atr": 4 * DAY_SEC, "5atr": "inf"}},
    },
    {
        "id": "v2_slmap_2atr3d_1atr6d_hold",
        "desc": "V2 + лестница (hold_age): >=2*ATR после 3д, >=1*ATR после 6д",
        "mode": "hold_age",
        "sl_time_map": {"sl": {"2atr": 3 * DAY_SEC, "1atr": 6 * DAY_SEC, "5atr": "inf"}},
    },
    {
        "id": "v2_slmap_1atr_2d_dwell",
        "desc": "V2 + sl_time_map (underwater_dwell): задел >=1*ATR и провисел 2д",
        "mode": "underwater_dwell",
        "sl_time_map": {"sl": {"1atr": 2 * DAY_SEC, "5atr": "inf"}},
    },
    {
        "id": "v2_slmap_1atr_4d_dwell",
        "desc": "V2 + sl_time_map (underwater_dwell): задел >=1*ATR и провисел 4д",
        "mode": "underwater_dwell",
        "sl_time_map": {"sl": {"1atr": 4 * DAY_SEC, "5atr": "inf"}},
    },
    {
        "id": "v2_slmap_2atr2d_1atr4d_dwell",
        "desc": "V2 + лестница (underwater_dwell): >=2*ATR висит 2д, >=1*ATR висит 4д",
        "mode": "underwater_dwell",
        "sl_time_map": {"sl": {"2atr": 2 * DAY_SEC, "1atr": 4 * DAY_SEC, "5atr": "inf"}},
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


def _slice_subperiod(full_ds: Aligned1mDataset, start_date: str, warmup_days: int = 220) -> Aligned1mDataset:
    sim_start_ms = int(datetime.strptime(start_date, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp() * 1000)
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


def _eval_passport(tr: TournamentRunner, passport: StrategyPassport, ds: Aligned1mDataset) -> Dict[str, Any]:
    s = tr.runner.run_passport(passport, ds)
    start_b = float(s["start_balance_usd"])
    end_eq = float(s["end_equity_usd"])
    roi = ((end_eq - start_b) / start_b) * 100.0
    max_dd = float(s["max_drawdown_pct"])
    days = max(1.0, (int(ds.sim_ts_ms[-1]) - int(ds.sim_ts_ms[0])) / 86_400_000.0)
    years = days / 365.0
    cagr = ((max(end_eq, 1.0) / start_b) ** (1.0 / years) - 1.0) * 100.0 if years >= 0.8 else roi
    geom_calmar = (cagr / max_dd) if max_dd > 0.0 else 0.0
    diag = s["trade_diagnostics"]
    by_yr: Dict[str, float] = {}
    for ym, pnl in s["monthly_pnl_usd"].items():
        yr = ym[:4]
        by_yr[yr] = round(by_yr.get(yr, 0.0) + float(pnl), 1)
    return {
        "label": passport.strategy_id,
        "end_equity_usd": round(end_eq, 2),
        "roi_pct": round(roi, 2),
        "cagr_pct": round(cagr, 1),
        "max_dd_pct": round(max_dd, 2),
        "min_equity_usd": round(float(s["min_equity_usd"]), 2),
        "geom_calmar": round(geom_calmar, 2),
        "trades": int(s["total_trades"]),
        "wr_pct": round(float(s["winrate_pct"]), 1),
        "pf": round(float(s["profit_factor"]), 2),
        "avg_hold_d": round(float(diag["avg_hold_hours"]) / 24.0, 2),
        "fees_usd": round(-abs(float(s["total_fees_usd"])), 2),
        "funding_usd": round(float(s["total_funding_usd"]), 2),
        "exit_reasons": s["exit_reasons"],
        "by_yr": by_yr,
    }


def main() -> None:
    bt_dir = Path(__file__).resolve().parent
    tr = TournamentRunner(bt_dir)
    app_cfg = tr.app_cfg
    primary_slot = app_cfg["active_strategies"]["markov_alpha_top14_main"]
    strat_dir = tr.bot_dir / str(app_cfg["paths"]["strategies_dir"])
    v2_path = strat_dir / "markov_pure_4h_gmm_conf_antichop_exit_sw_sl5_v2_profit_trail10.json"
    v2_raw = StrictConfigLoader.read_json(v2_path)

    # 1. Генерируем паспорта разновидностей в MarioBacktest/CFG/sl_map_variants/
    variants_dir = bt_dir / "CFG" / "sl_map_variants"
    variants_dir.mkdir(parents=True, exist_ok=True)
    generated_paths: List[Path] = []
    for spec in VARIANT_SPECS:
        raw = copy.deepcopy(v2_raw)
        raw["strategy_id"] = spec["id"]
        raw["_desc_strategy"] = spec["desc"]
        raw["signal"]["params"]["sl_time_map"] = spec["sl_time_map"]
        raw["signal"]["params"]["_desc_sl_time_map"] = (
            "Карта тайм-стопов в просадке: {'sl': {'1atr': секунды, '5atr': 'inf'}} (раннее признание ошибки)"
        )
        raw["signal"]["params"]["sl_time_map_mode"] = spec["mode"]
        raw["signal"]["params"]["_desc_sl_time_map_mode"] = (
            "'hold_age' (от возраста позиции) | 'underwater_dwell' (от момента захода за порог -X*ATR)"
        )
        out_p = variants_dir / f"{spec['id']}.json"
        out_p.write_text(json.dumps(raw, indent=4, ensure_ascii=False), encoding="utf-8")
        generated_paths.append(out_p)
    print(f"Generated {len(generated_paths)} backtest passports in {variants_dir}", flush=True)

    # 2. Загружаем 5Y + 6M с реальным Funding
    v2_passport = StrictConfigLoader.load_strategy_passport(v2_path, slot_cfg=primary_slot, slot_id="V2_LEADER")
    all_syms = sorted(set(v2_passport.symbols) | {"BTCUSDT"})
    print("Loading 5Y (2021-11-01..2026-11-18) 1m + real funding dataset...", flush=True)
    ds_5y = _attach_funding(
        tr.load_dataset_for_dates(all_syms, "2021-11-01", "2026-11-18", warmup_days=220, skip_download=True),
        bt_dir / "CACHE" / "funding",
    )
    ds_6m = _slice_subperiod(ds_5y, "2026-05-19", warmup_days=220)

    # 3. Прогон эталона V2 + всех 8 разновидностей
    results: List[Dict[str, Any]] = []
    v2_r5 = _eval_passport(tr, v2_passport, ds_5y)
    v2_r6 = _eval_passport(tr, v2_passport, ds_6m)
    results.append({"id": "V2_LEADER", "mode": "none", "sl_time_map": None, "5y": v2_r5, "6m": v2_r6})
    print(
        f"[V2_LEADER]             | 5Y: ${v2_r5['end_equity_usd']:9,.2f} CAGR={v2_r5['cagr_pct']:5.1f}% "
        f"DD={v2_r5['max_dd_pct']:5.2f}% MinEq=${v2_r5['min_equity_usd']:6.1f} Cal={v2_r5['geom_calmar']:4.2f} "
        f"PF={v2_r5['pf']:4.2f} WR={v2_r5['wr_pct']:4.1f}% hold={v2_r5['avg_hold_d']:4.1f}d "
        f"| 6M: ${v2_r6['end_equity_usd']:7,.2f} DD={v2_r6['max_dd_pct']:5.2f}%",
        flush=True,
    )

    for spec, p_path in zip(VARIANT_SPECS, generated_paths):
        p_obj = StrictConfigLoader.load_strategy_passport(p_path, slot_cfg=primary_slot, slot_id=spec["id"])
        r5 = _eval_passport(tr, p_obj, ds_5y)
        r6 = _eval_passport(tr, p_obj, ds_6m)
        results.append({"id": spec["id"], "mode": spec["mode"], "sl_time_map": spec["sl_time_map"], "5y": r5, "6m": r6})
        bail = r5["exit_reasons"].get("BAILOUT_EXIT", 0)
        sl_c = r5["exit_reasons"].get("STOP_LOSS", 0)
        print(
            f"[{spec['id']:28s}] | 5Y: ${r5['end_equity_usd']:9,.2f} CAGR={r5['cagr_pct']:5.1f}% "
            f"DD={r5['max_dd_pct']:5.2f}% MinEq=${r5['min_equity_usd']:6.1f} Cal={r5['geom_calmar']:4.2f} "
            f"PF={r5['pf']:4.2f} WR={r5['wr_pct']:4.1f}% hold={r5['avg_hold_d']:4.1f}d "
            f"bail={bail:3d}/sl={sl_c:3d} | 6M: ${r6['end_equity_usd']:7,.2f} DD={r6['max_dd_pct']:5.2f}%",
            flush=True,
        )

    out_report = tr.reports_dir / "sl_time_map_study.json"
    ReportFormatter.export_json(
        out_report,
        {
            "generated_utc": datetime.now(timezone.utc).isoformat(),
            "base_passport": v2_path.name,
            "results": results,
        },
    )
    print(f"\nSaved report -> {out_report}", flush=True)


if __name__ == "__main__":
    main()
