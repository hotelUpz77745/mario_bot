# Path: MarioBacktest/run_reinvest_rp_grid_study.py
# Role: Сравнение reinvest_risk_parity_grid vs risk_parity_atr на Alpha14 и Port-MA (Nov26, 6M, 5Y, IS 3Y, OOS 2Y)

from __future__ import annotations

import copy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

os.environ["MARIO_BACKTEST"] = "1"
ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from MarioBot.CORE.config_loader import StrategyPassport, StrictConfigLoader
from MarioBot.CORE.spec_manager import SpecManager
from MarioBacktest.ENGINE.backtest_runner import BacktestRunner
from MarioBacktest.ENGINE.tournament_runner import date_str_to_utc_ms
from MarioBacktest.ENGINE.vision_parser import Aligned1mDataset, BinanceVision1mParser
from MarioBacktest.run_portfolio_ma_study import (
    BASE_PASSPORT_PATH,
    CHERRY_1M_DIR,
    DEC_1M_DIR,
    DEC_FUND_DIR,
    FIVE_Y_1M_DIR,
    FIVE_Y_FUND_DIR,
    MARIO_DIR,
    PAPER_DIR,
    REPORTS_DIR,
    _attach_funding,
    _detect_dec_end_ms,
    _print_table,
    _slice_dataset,
    _summarize_result,
)
from MarioBacktest.run_trailing_and_sizing_study import _enable_pure_gmm_memoization


def _make_variant_passport(
    raw_base: Dict[str, Any],
    base_slot_cfg: Dict[str, Any],
    name: str,
    sizing_mode: str,
    port_ma_overrides: Dict[str, Any],
) -> StrategyPassport:
    raw = copy.deepcopy(raw_base)
    raw["strategy_id"] = name
    for k, v in port_ma_overrides.items():
        raw["portfolio_profit_closer"][k] = v
    slot_cfg = copy.deepcopy(base_slot_cfg)
    slot_cfg["sizing"]["mode"] = sizing_mode
    return StrictConfigLoader.parse_strategy_passport(raw, slot_cfg=slot_cfg, slot_id=name)


def _run_suite(
    title: str,
    runner: BacktestRunner,
    ds: Aligned1mDataset,
    raw_base: Dict[str, Any],
    base_slot_cfg: Dict[str, Any],
    variants: List[Tuple[str, str, Dict[str, Any]]],
    checkpoint: Optional[Tuple[Dict[str, Any], str, Path]] = None,
) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for idx, (name, sz_mode, ov) in enumerate(variants, start=1):
        t0 = time.perf_counter()
        p = _make_variant_passport(raw_base, base_slot_cfg, name, sz_mode, ov)
        res = runner.run_passport(p, ds, include_trades=True)
        row = _summarize_result(res, ds)
        dt = time.perf_counter() - t0
        row["elapsed_sec"] = round(dt, 2)
        rows.append(row)
        if checkpoint is not None:
            rep_dict, sec_key, out_path = checkpoint
            rep_dict[sec_key] = list(rows)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(rep_dict, indent=2, ensure_ascii=False), encoding="utf-8")
        print(
            f"  [{idx:02d}/{len(variants):02d}] {name:<20} -> ${row['end_equity_usd']:>11,.2f} "
            f"({row['roi_pct']:>+9.2f}%) DD={row['max_drawdown_pct']:>5.2f}% "
            f"MA={row['port_ma_trades']}({row['port_ma_waves']}w) [{dt:.1f}s]",
            flush=True,
        )
    ordered = [rows[0]] + sorted(rows[1:], key=lambda x: (x["roi_dd"], x["end_equity_usd"]), reverse=True)
    if checkpoint is not None:
        rep_dict, sec_key, out_path = checkpoint
        rep_dict[sec_key] = ordered
        out_path.write_text(json.dumps(rep_dict, indent=2, ensure_ascii=False), encoding="utf-8")
    _print_table(title, ordered)
    return ordered


def _build_candidates() -> List[Tuple[str, str, Dict[str, Any]]]:
    return [
        ("RPA_ALPHA14", "risk_parity_atr", {"enabled": False}),
        ("RRPG_ALPHA14", "reinvest_risk_parity_grid", {"enabled": False}),
        (
            "RRPG_SDD_10",
            "reinvest_risk_parity_grid",
            {
                "enabled": True,
                "mode": "smoothed_drawdown",
                "min_samples": 60,
                "min_profit_equity_ratio": 0.10,
                "min_locked_profit_equity_ratio": 0.05,
                "ma_window_samples": 15,
                "max_drawdown_ratio": 0.25,
            },
        ),
        (
            "RRPG_SDD_15",
            "reinvest_risk_parity_grid",
            {
                "enabled": True,
                "mode": "smoothed_drawdown",
                "min_samples": 60,
                "min_profit_equity_ratio": 0.15,
                "min_locked_profit_equity_ratio": 0.075,
                "ma_window_samples": 15,
                "max_drawdown_ratio": 0.25,
            },
        ),
        (
            "RRPG_SDD_20",
            "reinvest_risk_parity_grid",
            {
                "enabled": True,
                "mode": "smoothed_drawdown",
                "min_samples": 60,
                "min_profit_equity_ratio": 0.20,
                "min_locked_profit_equity_ratio": 0.10,
                "ma_window_samples": 15,
                "max_drawdown_ratio": 0.25,
            },
        ),
        (
            "RRPG_XOV_15_60",
            "reinvest_risk_parity_grid",
            {
                "enabled": True,
                "mode": "ma_crossover",
                "min_samples": 60,
                "min_profit_equity_ratio": 0.15,
                "min_locked_profit_equity_ratio": 0.075,
                "fast_ma_samples": 15,
                "slow_ma_samples": 60,
                "require_slow_ma_non_growing": False,
            },
        ),
        (
            "RRPG_XOV_15_120",
            "reinvest_risk_parity_grid",
            {
                "enabled": True,
                "mode": "ma_crossover",
                "min_samples": 120,
                "min_profit_equity_ratio": 0.15,
                "min_locked_profit_equity_ratio": 0.075,
                "fast_ma_samples": 15,
                "slow_ma_samples": 120,
                "require_slow_ma_non_growing": False,
            },
        ),
    ]


def main() -> None:
    _enable_pure_gmm_memoization()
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

    variants = _build_candidates()
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    out_path = REPORTS_DIR / "reinvest_rp_grid_study.json"
    report: Dict[str, Any] = {
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "reinvest_risk_parity_grid": slot_cfg["sizing"]["reinvest_risk_parity_grid"],
    }

    # 1. NOV26..DEC15
    start_dec = date_str_to_utc_ms("2026-11-26")
    end_dec = _detect_dec_end_ms("2026-12-15")
    ds_dec = _attach_funding(
        BinanceVision1mParser(DEC_1M_DIR, [FIVE_Y_1M_DIR, CHERRY_1M_DIR], max_workers=8).build_aligned_dataset(
            all_syms, start_dec - warmup_days * 86_400_000, start_dec, end_dec, skip_download=True
        ),
        DEC_FUND_DIR,
    )
    report["nov26_dec15"] = _run_suite(
        "NOV26..DEC15 (reinvest_risk_parity_grid vs risk_parity_atr)",
        runner,
        ds_dec,
        raw_base,
        slot_cfg,
        variants,
        checkpoint=(report, "nov26_dec15", out_path),
    )
    del ds_dec

    # 2. 5Y + 6M + IS 3Y + OOS 2Y
    start_5y = date_str_to_utc_ms("2021-11-01")
    end_5y = date_str_to_utc_ms("2026-12-08")
    ds_5y = _attach_funding(
        BinanceVision1mParser(FIVE_Y_1M_DIR, [CHERRY_1M_DIR, DEC_1M_DIR], max_workers=8).build_aligned_dataset(
            all_syms, start_5y - warmup_days * 86_400_000, start_5y, end_5y, skip_download=True
        ),
        FIVE_Y_FUND_DIR,
    )

    ds_6m = _slice_dataset(ds_5y, date_str_to_utc_ms("2026-06-07"), end_5y, warmup_days=warmup_days)
    report["six_m"] = _run_suite(
        "6M (2026-06-07..2026-12-07)",
        runner,
        ds_6m,
        raw_base,
        slot_cfg,
        variants,
        checkpoint=(report, "six_m", out_path),
    )
    del ds_6m

    report["five_y"] = _run_suite(
        "5Y (2021-11-01..2026-12-07)",
        runner,
        ds_5y,
        raw_base,
        slot_cfg,
        variants,
        checkpoint=(report, "five_y", out_path),
    )

    split_names = {"RPA_ALPHA14", "RRPG_ALPHA14", "RRPG_SDD_15", "RRPG_SDD_20", "RRPG_XOV_15_60"}
    split_vars = [v for v in variants if v[0] in split_names]
    is_end = date_str_to_utc_ms("2024-11-01")

    ds_is = _slice_dataset(ds_5y, start_5y, is_end, warmup_days=warmup_days)
    report["is_3y"] = _run_suite(
        "IS 3Y (2021-11-01..2024-10-31)",
        runner,
        ds_is,
        raw_base,
        slot_cfg,
        split_vars,
        checkpoint=(report, "is_3y", out_path),
    )
    del ds_is

    ds_oos = _slice_dataset(ds_5y, is_end, end_5y, warmup_days=warmup_days)
    report["oos_2y"] = _run_suite(
        "OOS 2Y (2024-11-01..2026-12-07)",
        runner,
        ds_oos,
        raw_base,
        slot_cfg,
        split_vars,
        checkpoint=(report, "oos_2y", out_path),
    )
    del ds_oos

    out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\n[SAVED] {out_path}", flush=True)


if __name__ == "__main__":
    main()
