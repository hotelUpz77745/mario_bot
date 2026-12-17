# Path: MarioBot/CORE/EXECUTION/sizing_bootstrap.py
# Role: Одноразовый bootstrap и загрузчик пер-символьных блоков sizing (CFG/sizing/template.json + symbols/*.json) по образцу HRON_3

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any, Dict, List, Sequence

from MarioBot.c_log import UnifiedLogger
from MarioBot.CORE.config_loader import (
    CapitalConfig,
    PerSymbolSizingConfig,
    StrategyPassport,
    StrictConfigLoader,
)
from MarioBot.CORE.EXECUTION.runtime_state_store import atomic_write_json


class PerSymbolSizingBootstrap:
    """
    Управляет субдоменом пер-символьного сайзинга по образцу HRON_3 / MarioGrid:
    - читает шаблон `template.json` (если отсутствует при create_missing=True — создаёт из `slot_cfg["sizing"]`);
    - однократно создаёт `symbols/{SYMBOL}.json` (общий блок для LONG и SHORT) только если файла ещё нет;
    - существующие `symbols/{SYMBOL}.json` НИКОГДА не перезаписываются — ручные правки сохраняются навсегда.
    """

    @staticmethod
    def _build_symbol_payload(template_raw: Dict[str, Any], symbol: str) -> Dict[str, Any]:
        payload = copy.deepcopy(template_raw)
        out: Dict[str, Any] = {
            "_symbol": symbol,
            "_role": f"Индивидуальный блок sizing для {symbol} (LONG и SHORT); правится вручную, повторно не перезаписывается",
        }
        for k, v in payload.items():
            if k not in ("_file", "_role", "_symbol"):
                out[k] = v
        return out

    @classmethod
    def bootstrap_and_load_for_slot(
        cls,
        sizing_dir: Path,
        slot_cfg: Dict[str, Any],
        symbols: Sequence[str],
        create_missing: bool = True,
    ) -> Dict[str, CapitalConfig]:
        per_cfg = PerSymbolSizingConfig.from_dict(slot_cfg["per_symbol_sizing"])
        if not per_cfg.enabled:
            return {}

        base_dir = Path(sizing_dir).resolve()
        template_path = base_dir / per_cfg.template_file
        sym_folder = base_dir / per_cfg.symbols_dir
        logger = UnifiedLogger("PerSymbolSizingBootstrap")

        if create_missing:
            base_dir.mkdir(parents=True, exist_ok=True)
            sym_folder.mkdir(parents=True, exist_ok=True)
            if not template_path.exists():
                tpl = copy.deepcopy(slot_cfg["sizing"])
                atomic_write_json(template_path, tpl)
                logger.info(f"Created sizing template -> {template_path}")

        if not template_path.exists():
            raise FileNotFoundError(f"Sizing template not found: {template_path}")
        template_raw = StrictConfigLoader.read_json(template_path)

        sb = float(slot_cfg["start_balance_usd"])
        max_pos_raw = slot_cfg["max_open_positions"]
        max_pos = int(max_pos_raw) if max_pos_raw is not None else None
        out: Dict[str, CapitalConfig] = {}
        created_syms: List[str] = []

        for raw_sym in symbols:
            sym = str(raw_sym).upper().strip()
            if not sym:
                continue
            sym_file = sym_folder / f"{sym}.json"
            if not sym_file.exists():
                if not create_missing:
                    raise FileNotFoundError(f"Missing per-symbol sizing config: {sym_file}")
                atomic_write_json(sym_file, cls._build_symbol_payload(template_raw, sym))
                created_syms.append(sym)
            raw_sym_cfg = StrictConfigLoader.read_json(sym_file)
            cap = StrictConfigLoader._parse_sizing_cfg(raw_sym_cfg, start_balance_usd=sb, max_open_positions=max_pos)
            StrictConfigLoader._validate_capital_cfg(cap, label=f"sizing.symbols.{sym}")
            out[sym] = cap

        if created_syms:
            logger.info(f"Bootstrapped {len(created_syms)} per-symbol sizing configs: {created_syms}")
        return out

    @classmethod
    def load_slot_passport(
        cls,
        strategies_dir: Path,
        sizing_dir: Path,
        slot_id: str,
        slot_cfg: Dict[str, Any],
        passport_override: str | None = None,
        create_missing: bool = True,
    ) -> StrategyPassport:
        syms = [str(s).upper().strip() for s in slot_cfg["symbols"] if str(s).strip()]
        sym_sizing = cls.bootstrap_and_load_for_slot(
            sizing_dir=sizing_dir,
            slot_cfg=slot_cfg,
            symbols=syms,
            create_missing=create_missing,
        )
        p_name = str(passport_override) if passport_override is not None else str(slot_cfg["passport"])
        return StrictConfigLoader.load_strategy_passport(
            strategies_dir / p_name,
            slot_cfg=slot_cfg,
            slot_id=str(slot_id),
            symbol_sizing=sym_sizing,
        )

    @classmethod
    def load_enabled_slots_with_sizing(
        cls,
        app_dir: Path,
        bot_root_dir: Path,
        app_cfg: Dict[str, Any],
        create_missing: bool = True,
    ) -> List[StrategyPassport]:
        a_dir = Path(app_dir).resolve()
        b_dir = Path(bot_root_dir).resolve()
        paths_cfg = app_cfg["paths"]
        strategies_dir = (b_dir / str(paths_cfg["strategies_dir"])).resolve()
        sizing_dir = (a_dir / str(paths_cfg["sizing_dir"])).resolve()
        active_map: Dict[str, Any] = app_cfg["active_strategies"]

        passports: List[StrategyPassport] = []
        for slot_id, s_cfg in active_map.items():
            if not isinstance(s_cfg, dict) or not bool(s_cfg["enabled"]):
                continue
            passports.append(
                cls.load_slot_passport(
                    strategies_dir=strategies_dir,
                    sizing_dir=sizing_dir,
                    slot_id=str(slot_id),
                    slot_cfg=s_cfg,
                    create_missing=create_missing,
                )
            )
        if not passports:
            raise ValueError("No enabled slots found in app.json['active_strategies']")
        return passports
