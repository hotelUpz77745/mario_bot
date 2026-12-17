# Path: MarioBacktest/run_mario_grid_risk_parity_5y.py
# Role: 5Y + IS 3Y + OOS 2Y + 6M бэктест классического Mario (Alpha14 / Port-MA / V2_TRAIL10) при рисках и пуле MarioGrid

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

from MarioBot.CORE.config_loader import CapitalConfig, StrategyPassport, StrictConfigLoader
from MarioBot.CORE.spec_manager import SpecManager
from MarioBacktest.ENGINE.backtest_runner import BacktestRunner
from MarioBacktest.ENGINE.tournament_runner import date_str_to_utc_ms
from MarioBacktest.ENGINE.vision_parser import Aligned1mDataset, BinanceVision1mParser
from MarioBacktest.run_portfolio_ma_study import (
    CHERRY_1M_DIR,
    DEC_1M_DIR,
    FIVE_Y_1M_DIR,
    FIVE_Y_FUND_DIR,
    MARIO_DIR,
    PAPER_DIR,
    REPORTS_DIR,
    _attach_funding,
    _print_table,
    _slice_dataset,
    _summarize_result,
)
from MarioBacktest.run_trailing_and_sizing_study import _enable_pure_gmm_memoization


ALPHA14_PATH = MARIO_DIR / "CFG" / "strategies" / "markov_pure_4h_gmm_conf_antichop_exit_sw_sl5_top14_r15.json"
V2_TRAIL10_PATH = MARIO_DIR / "CFG" / "strategies" / "markov_pure_4h_gmm_conf_antichop_exit_sw_sl5_v2_profit_trail10.json"
OUT_JSON_PATH = REPORTS_DIR / "mario_grid_risk_parity_5y.json"
OUT_MD_PATH = REPORTS_DIR / "mario_grid_risk_parity_5y.md"


def _make_candidate_passport(
    raw_passports: Dict[str, Dict[str, Any]],
    base_slot_cfg: Dict[str, Any],
    name: str,
    passport_key: str,
    sizing_mode: str,
    min_notional: float,
    max_notional: float,
    port_ma_enabled: bool,
    eth_link_bch_min: Optional[float] = None,
) -> StrategyPassport:
    raw = copy.deepcopy(raw_passports[passport_key])
    raw["strategy_id"] = name
    pc = raw["portfolio_profit_closer"]
    pc["enabled"] = bool(port_ma_enabled)
    if port_ma_enabled:
        pc["mode"] = "smoothed_drawdown"
        pc["min_samples"] = 60
        pc["min_profit_equity_ratio"] = 0.15
        pc["min_locked_profit_equity_ratio"] = 0.075
        pc["ma_window_samples"] = 15
        pc["max_drawdown_ratio"] = 0.25

    slot_cfg = copy.deepcopy(base_slot_cfg)
    slot_cfg["sizing"]["mode"] = sizing_mode
    sec = slot_cfg["sizing"][sizing_mode]
    sec["risk_per_trade_usd"] = 25.0
    sec["risk_per_trade_equity_ratio"] = 0.025
    sec["min_notional_usd"] = float(min_notional)
    sec["max_notional_usd"] = float(max_notional)
    sec["apply_signal_multipliers"] = True

    sym_sizing: Dict[str, CapitalConfig] = {}
    if eth_link_bch_min is not None:
        ov_slot = copy.deepcopy(slot_cfg)
        ov_slot["sizing"][sizing_mode]["min_notional_usd"] = float(eth_link_bch_min)
        ov_cap = StrictConfigLoader._parse_sizing_cfg(
            ov_slot["sizing"],
            start_balance_usd=float(slot_cfg["start_balance_usd"]),
            max_open_positions=int(slot_cfg["max_open_positions"]),
        )
        for ov_sym in ("ETHUSDT", "LINKUSDT", "BCHUSDT"):
            sym_sizing[ov_sym] = ov_cap

    return StrictConfigLoader.parse_strategy_passport(raw, slot_cfg=slot_cfg, slot_id=name, symbol_sizing=sym_sizing)


def _candidates() -> List[Tuple[str, str, str, float, float, bool, Optional[float]]]:
    # (name, passport_key, sizing_mode, min_not, max_not, port_ma, eth_link_bch_min)
    return [
        ("C0_RPA_A14_m150", "alpha14", "risk_parity_atr", 150.0, 1000.0, False, None),
        ("C1_RPA_A14_m100", "alpha14", "risk_parity_atr", 100.0, 1000.0, False, None),
        ("C2_RRPG_A14_m100", "alpha14", "reinvest_risk_parity_grid", 100.0, 1000.0, False, None),
        ("C3_RRPG_A14_m100_E350", "alpha14", "reinvest_risk_parity_grid", 100.0, 1000.0, False, 350.0),
        ("C4_RRPG_A14_m150", "alpha14", "reinvest_risk_parity_grid", 150.0, 1000.0, False, None),
        ("C5_RRPG_SDD15_m100", "alpha14", "reinvest_risk_parity_grid", 100.0, 1000.0, True, None),
        ("C6_RRPG_SDD15_m100_E350", "alpha14", "reinvest_risk_parity_grid", 100.0, 1000.0, True, 350.0),
        ("C7_RRPG_V2T10_m100", "v2_trail10", "reinvest_risk_parity_grid", 100.0, 1000.0, False, None),
        ("C8_RPA_V2T10_m100", "v2_trail10", "risk_parity_atr", 100.0, 1000.0, False, None),
    ]


def _run_suite(
    title: str,
    runner: BacktestRunner,
    ds: Aligned1mDataset,
    raw_passports: Dict[str, Dict[str, Any]],
    base_slot_cfg: Dict[str, Any],
    cands: List[Tuple[str, str, str, float, float, bool, Optional[float]]],
    report: Dict[str, Any],
    section_key: str,
) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for idx, (name, p_key, sz_mode, min_n, max_n, p_ma, e_min) in enumerate(cands, start=1):
        t0 = time.perf_counter()
        p = _make_candidate_passport(raw_passports, base_slot_cfg, name, p_key, sz_mode, min_n, max_n, p_ma, e_min)
        res = runner.run_passport(p, ds, include_trades=True)
        row = _summarize_result(res, ds)
        dt = time.perf_counter() - t0
        row["elapsed_sec"] = round(dt, 2)
        rows.append(row)
        report[section_key] = list(rows)
        OUT_JSON_PATH.parent.mkdir(parents=True, exist_ok=True)
        OUT_JSON_PATH.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
        print(
            f"  [{idx:02d}/{len(cands):02d}] {name:<24} -> ${row['end_equity_usd']:>10,.2f} "
            f"({row['roi_pct']:>+8.2f}%) DD={row['max_drawdown_pct']:>5.2f}% "
            f"GeomC={row['geom_calmar']:>4.2f} PF={row['profit_factor']:>5.2f} [{dt:.1f}s]",
            flush=True,
        )
    ordered = [rows[0]] + sorted(rows[1:], key=lambda x: (x["geom_calmar"], x["end_equity_usd"]), reverse=True)
    report[section_key] = ordered
    OUT_JSON_PATH.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    _print_table(title, ordered)
    return ordered


def _render_md(report: Dict[str, Any]) -> str:
    by_6m = {r["strategy_id"]: r for r in report["six_m"]}
    by_is = {r["strategy_id"]: r for r in report["is_3y"]}
    by_oos = {r["strategy_id"]: r for r in report["oos_2y"]}
    lines = [
        "# Classic Mario (T1_14): Сравнение 5Y / IS 3Y / OOS 2Y / 6M при рисках MarioGrid (`RRPG` vs `RPA`)",
        "",
        f"- **Сгенерировано:** `{report['generated_utc']}`",
        "- **Период:** `5Y 2021-11-01 .. 2026-12-08` (`1m`), `IS 3Y 2021-11-01 .. 2024-11-01`, `OOS 2Y 2024-11-01 .. 2026-12-08`, `6M 2026-06-07 .. 2026-12-08`",
        r"- **Условия:** старт `\$1,000`, `T1_14` (14 монет), `RP 2.5% eq`, `max=\$1,000`, `same_side=5`, `PR=0.125`, реальный `8h Funding`, `min=\$100 / \$150` + тест оверрайда `ETH/LINK/BCH=\$350`",
        "",
        "| Вариант | 5Y EndEq | 5Y ROI% | MaxDD | MinEq | GeomC | PF | WR% | Сд. | Fund 5Y | IS 3Y (ROI/DD) | OOS 2Y (ROI/DD) | 6M EndEq (ROI/DD/PF) |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in report["five_y"]:
        sid = r["strategy_id"]
        ri = by_is.get(sid)
        ro = by_oos.get(sid)
        r6 = by_6m.get(sid)
        is_s = f"`{ri['roi_pct']:+.1f}%/{ri['max_drawdown_pct']:.1f}%`" if ri else "—"
        oos_s = f"`{ro['roi_pct']:+.1f}%/{ro['max_drawdown_pct']:.1f}%`" if ro else "—"
        m6_s = f"`${r6['end_equity_usd']:,.2f} ({r6['roi_pct']:+.1f}%/{r6['max_drawdown_pct']:.1f}%/PF {r6['profit_factor']:.2f})`" if r6 else "—"
        lines.append(
            f"| **{sid}** | `${r['end_equity_usd']:,.2f}` | `{r['roi_pct']:+.1f}%` | `{r['max_drawdown_pct']:.2f}%` | "
            f"`${r['min_equity_usd']:,.2f}` | `{r['geom_calmar']:.2f}` | `{r['profit_factor']:.2f}` | "
            f"`{r['winrate_pct']:.1f}%` | `{r['total_trades']}` | `${r['total_funding_usd']:+.2f}` | "
            f"{is_s} | {oos_s} | {m6_s} |"
        )
    return "\n".join(lines) + "\n"


def main() -> None:
    _enable_pure_gmm_memoization()
    paper_app = StrictConfigLoader.read_json(PAPER_DIR / "CFG" / "app.json")
    slot_cfg = copy.deepcopy(paper_app["active_strategies"]["markov_alpha_top14_paper"])
    raw_passports = {
        "alpha14": StrictConfigLoader.read_json(ALPHA14_PATH),
        "v2_trail10": StrictConfigLoader.read_json(V2_TRAIL10_PATH),
    }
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
    bench = raw_passports["alpha14"]["market_sentinel"]["benchmark_symbol"]
    all_syms = sorted(set(symbols + ([bench] if bench else [])))

    start_5y = date_str_to_utc_ms("2021-11-01")
    end_5y = date_str_to_utc_ms("2026-12-08")
    ds_5y = _attach_funding(
        BinanceVision1mParser(FIVE_Y_1M_DIR, [CHERRY_1M_DIR, DEC_1M_DIR], max_workers=8).build_aligned_dataset(
            all_syms, start_5y - warmup_days * 86_400_000, start_5y, end_5y, skip_download=True
        ),
        FIVE_Y_FUND_DIR,
    )

    cands = _candidates()
    report: Dict[str, Any] = {"generated_utc": datetime.now(timezone.utc).isoformat()}

    ds_6m = _slice_dataset(ds_5y, date_str_to_utc_ms("2026-06-07"), end_5y, warmup_days=warmup_days)
    _run_suite("6M (2026-06-07..2026-12-07)", runner, ds_6m, raw_passports, slot_cfg, cands, report, "six_m")
    del ds_6m

    _run_suite("5Y (2021-11-01..2026-12-07)", runner, ds_5y, raw_passports, slot_cfg, cands, report, "five_y")

    is_end = date_str_to_utc_ms("2024-11-01")
    ds_is = _slice_dataset(ds_5y, start_5y, is_end, warmup_days=warmup_days)
    _run_suite("IS 3Y (2021-11-01..2024-10-31)", runner, ds_is, raw_passports, slot_cfg, cands, report, "is_3y")
    del ds_is

    ds_oos = _slice_dataset(ds_5y, is_end, end_5y, warmup_days=warmup_days)
    _run_suite("OOS 2Y (2024-11-01..2026-12-07)", runner, ds_oos, raw_passports, slot_cfg, cands, report, "oos_2y")
    del ds_oos

    OUT_MD_PATH.write_text(_render_md(report), encoding="utf-8")
    print(f"\n[SAVED] {OUT_MD_PATH}", flush=True)


if __name__ == "__main__":
    main()
