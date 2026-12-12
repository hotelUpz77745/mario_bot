# Path: MarioBacktest/run_hron6_study.py
# Role: Выгрузка 1m свечей + Funding и бэктест Mario v3 (активные настройки бумаги) на 6 монетах HRON_3 с 2026-11-17 20:03:59

from __future__ import annotations

import copy
import json
import os
import sys
import urllib.request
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
from MarioBot.CORE.spec_manager import SpecManager
from MarioBacktest.ENGINE.backtest_runner import BacktestRunner
from MarioBacktest.ENGINE.tournament_runner import TournamentRunner
from MarioBacktest.ENGINE.vision_parser import Aligned1mDataset
from MarioBacktest.run_trailing_and_sizing_study import _attach_funding

HRON_COINS = ["VVVUSDT", "BEAMXUSDT", "JUPUSDT", "NIGHTUSDT", "ZROUSDT", "LITUSDT"]
HRON_REF_PNL = {
    "VVVUSDT": 56.42,
    "BEAMXUSDT": 29.51,
    "JUPUSDT": 10.97,
    "NIGHTUSDT": -15.65,
    "ZROUSDT": -51.18,
    "LITUSDT": -92.19,
}


def _build_spec_manager_with_hron(base_specs_path: Path, extra_syms: List[str]) -> SpecManager:
    spec_mgr = SpecManager.from_cache_file(base_specs_path, ttl_sec=86400.0, auto_refresh=False)
    with urllib.request.urlopen("https://fapi.binance.com/fapi/v1/exchangeInfo", timeout=15) as r:
        info = json.loads(r.read().decode())
    by_sym = {x["symbol"]: x for x in info["symbols"]}
    for s in extra_syms:
        x = by_sym[s]
        tick, step, min_qty, min_not = "0.0001", "1", "1", 5.0
        for f in x["filters"]:
            ft = f["filterType"]
            if ft == "PRICE_FILTER":
                tick = str(f["tickSize"])
            elif ft == "LOT_SIZE":
                step = str(f["stepSize"])
                min_qty = str(f["minQty"])
            elif ft == "MIN_NOTIONAL":
                min_not = float(f.get("notional", 5.0))
        spec_mgr.upsert_spec(
            symbol=s,
            tick_size=tick,
            step_size=step,
            min_qty=min_qty,
            min_notional_usd=min_not,
        )
    return spec_mgr


def main() -> None:
    bt_dir = Path(__file__).resolve().parent
    tr = TournamentRunner(bt_dir)
    paper_cfg = StrictConfigLoader.read_json(ROOT_DIR / "MarioPaper" / "CFG" / "app.json")
    paper_slot = copy.deepcopy(paper_cfg["active_strategies"]["markov_alpha_top14_paper"])
    paper_slot["symbols"] = list(HRON_COINS)

    strat_dir = tr.bot_dir / str(tr.app_cfg["paths"]["strategies_dir"])
    passport_path = strat_dir / str(paper_slot["passport"])
    passport_rp25 = StrictConfigLoader.load_strategy_passport(
        passport_path, slot_cfg=paper_slot, slot_id="mario_v3_hron6_rp25"
    )

    spec_mgr = _build_spec_manager_with_hron(
        ROOT_DIR / "MarioBot" / "CACHE" / "specifications.json", HRON_COINS
    )
    runner = BacktestRunner(spec_mgr, tr.bt_cfg["execution"])

    all_syms = sorted(set(HRON_COINS) | {"BTCUSDT"})
    print(f"Downloading 1m candles (220d warmup + 2026-11-17..2026-12-07) for {all_syms}...", flush=True)
    ds_raw = tr.load_dataset_for_dates(
        all_syms, "2026-11-18", "2026-12-07", warmup_days=220, skip_download=False
    )

    # Обрезаем строго на старт Хрона: 2026-11-17 20:00 UTC (220d прогрева до 2026-11-17 20:00 UTC)
    start_ms = int(datetime(2026, 11, 17, 20, 0, tzinfo=timezone.utc).timestamp() * 1000)
    warm_ms = start_ms - 220 * 86_400_000
    all_ts = np.concatenate([ds_raw.warmup_ts_ms, ds_raw.sim_ts_ms])
    all_o = np.concatenate([ds_raw.warmup_ohlcv, ds_raw.sim_ohlcv], axis=0)
    all_v = np.concatenate([ds_raw.warmup_valid, ds_raw.sim_valid], axis=0)
    i0 = int(np.searchsorted(all_ts, warm_ms, side="left"))
    i1 = int(np.searchsorted(all_ts, start_ms, side="left"))
    ds = _attach_funding(
        Aligned1mDataset(
            symbols=ds_raw.symbols,
            warmup_ts_ms=all_ts[i0:i1],
            warmup_ohlcv=all_o[i0:i1],
            warmup_valid=all_v[i0:i1],
            sim_ts_ms=all_ts[i1:],
            sim_ohlcv=all_o[i1:],
            sim_valid=all_v[i1:],
        ),
        bt_dir / "CACHE" / "funding",
    )

    t0_s = datetime.fromtimestamp(int(ds.sim_ts_ms[0]) / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    t1_s = datetime.fromtimestamp(int(ds.sim_ts_ms[-1]) / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    print(f"Dataset ready: {t0_s} -> {t1_s} | warmup_valid={ds.warmup_valid.mean()*100:.2f}% | sim_valid={ds.sim_valid.mean()*100:.2f}%", flush=True)
    for col, s in enumerate(ds.symbols):
        print(f"  {s:10s}: warm_valid={ds.warmup_valid[:, col].mean()*100:5.1f}% sim_valid={ds.sim_valid[:, col].mean()*100:5.1f}%", flush=True)

    # 1. Главный прогон: портфель из 6 монет на точных текущих настройках MarioPaper (v3_ratchet5_1h + RP $25)
    res = runner.run_passport(passport_rp25, ds, include_trades=True)
    trades = res["trades"]
    closed = [t for t in trades if t["reason"] != "END_OF_SIM"]
    opened = [t for t in trades if t["reason"] == "END_OF_SIM"]
    real_pnl = sum(t["net_pnl_usd"] for t in closed)
    float_pnl = sum(t["net_pnl_usd"] for t in opened)

    print("\n=== MARIO v3 (v3_ratchet5_1h + RISK_PARITY_ATR $25) ON 6 HRON_3 COINS (2026-11-17 20:00 .. 2026-12-07) ===", flush=True)
    print(
        f"Balance: $1000.00 -> ${res['end_equity_usd']:.2f} | Net: ${res['end_equity_usd']-1000.0:+.2f} ({(res['end_equity_usd']/10.0-100.0):+.2f}%) "
        f"| Realized: ${real_pnl:+.2f} ({len(closed)} closed) | Float: ${float_pnl:+.2f} ({len(opened)} open)",
        flush=True,
    )
    print(
        f"Peak: ${res['peak_equity_usd']:.2f} | Min: ${res['min_equity_usd']:.2f} | MaxDD: {res['max_drawdown_pct']:.2f}% "
        f"| Trades: {res['total_trades']} | WR: {res['winrate_pct']:.1f}% | PF: {res['profit_factor']:.2f} "
        f"| Ratchets: {res['total_ratchet_triggers']} | Funding: ${res['total_funding_usd']:+.2f} | Exits: {res['exit_reasons']}",
        flush=True,
    )

    print("\n--- Per-coin breakdown (Portfolio Run) vs HRON_3 ---", flush=True)
    by_coin: Dict[str, List[Dict[str, Any]]] = {c: [] for c in HRON_COINS}
    for t in trades:
        by_coin.setdefault(t["symbol"], []).append(t)
    hron_tot = sum(HRON_REF_PNL.values())
    for c in HRON_COINS:
        ct = by_coin.get(c, [])
        c_net = sum(t["net_pnl_usd"] for t in ct)
        c_wins = sum(1 for t in ct if t["net_pnl_usd"] > 0)
        c_wr = (c_wins / len(ct) * 100.0) if ct else 0.0
        c_ratch = sum(t["ratchets"] for t in ct)
        c_mfe = max((t["mfe_pct"] for t in ct), default=0.0)
        c_open = sum(1 for t in ct if t["reason"] == "END_OF_SIM")
        print(
            f"  {c:10s} | Mario: Net=${c_net:+7.2f} (tr={len(ct):2d}, open={c_open}, WR={c_wr:5.1f}%, ratch={c_ratch:2d}, maxMFE=+{c_mfe:5.1f}%) "
            f"| HRON_3: ${HRON_REF_PNL[c]:+7.2f} | Delta: ${c_net - HRON_REF_PNL[c]:+7.2f}",
            flush=True,
        )
    print(f"  TOTAL      | Mario: ${res['end_equity_usd']-1000.0:+7.2f} | HRON_3: ${hron_tot:+7.2f} | Delta: ${(res['end_equity_usd']-1000.0)-hron_tot:+7.2f}", flush=True)

    print("\n--- All Trades (Portfolio Run) ---", flush=True)
    for t in trades:
        print(
            f"  {t['symbol']:10s} {t['side']:5s} not=${t['notional_usd']:5.1f} hold={t['hold_h']:5.1f}h "
            f"in={t['entry_price']:.6g} -> out={t['exit_price']:.6g} MFE=+{t['mfe_pct']:5.2f}% MAE=-{t['mae_pct']:5.2f}% "
            f"ratch={t['ratchets']} Net=${t['net_pnl_usd']:+6.2f} ({t['net_pct_entry']:+5.1f}%) [{t['reason']}]",
            flush=True,
        )

    out_p = tr.reports_dir / "hron6_mario_v3_study.json"
    ReportFormatter.export_json(
        out_p,
        {
            "generated_utc": datetime.now(timezone.utc).isoformat(),
            "period_utc": f"{t0_s} -> {t1_s}",
            "coins": HRON_COINS,
            "hron_ref_pnl": HRON_REF_PNL,
            "mario_v3_rp25": res,
        },
    )
    print(f"\nSaved -> {out_p}", flush=True)


if __name__ == "__main__":
    main()
