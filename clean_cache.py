# Path: clean_cache.py
# Role: Сервис безопасной очистки логов, кэша, рантайма и аналитики MarioBot / MarioPaper (по образцу NVDA)

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional

TargetScope = Literal["paper", "prod", "all"]

_PROTECTED_MARKET_DATA = frozenset({"funding"})


def format_bytes(num_bytes: int) -> str:
    """Форматирует байты в удобные единицы (B, KB, MB, GB)."""
    val = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if abs(val) < 1024.0:
            return f"{val:3.1f} {unit}"
        val /= 1024.0
    return f"{val:.1f} TB"


class MarioCacheCleaner:
    """
    Сервис инспекции и очистки логов, рантайма, IPC-кэша и аналитики кластера Mario (MarioPaper / MarioBot).

    По умолчанию ЖЁСТКО защищает:
      - MarioBot/CACHE/specifications.json (биржевые фильтры Binance Futures);
      - MarioBacktest/DATA/, CACHE/funding/ и REPORTS/ (исторические данные и отчёты бэктеста);
      - .gitkeep.
    """

    def __init__(
        self,
        project_root: Optional[Path] = None,
        target: TargetScope = "all",
        keep_specs: bool = True,
        keep_market_data: bool = True,
        include_backtest_cache: bool = False,
        include_reports: bool = False,
        dry_run: bool = False,
    ):
        self.root: Path = Path(project_root or Path(__file__).resolve().parent).resolve()
        self.target: TargetScope = target
        self.keep_specs: bool = bool(keep_specs)
        self.keep_market_data: bool = bool(keep_market_data)
        self.include_backtest_cache: bool = bool(include_backtest_cache)
        self.include_reports: bool = bool(include_reports)
        self.dry_run: bool = bool(dry_run)
        self.target_dirs: List[Path] = self._build_target_dirs()

    def _build_target_dirs(self) -> List[Path]:
        dirs: List[Path] = []
        if self.target in ("paper", "all"):
            dirs.extend(
                [
                    self.root / "MarioPaper" / "CFG" / "runtime",
                    self.root / "MarioPaper" / "ANALYTICS" / "LEDGERS",
                    self.root / "MarioPaper" / "ANALYTICS" / "STATS",
                    self.root / "MarioPaper" / "ANALYTICS" / "images",
                    self.root / "MarioPaper" / "logs",
                ]
            )
        if self.target in ("prod", "all"):
            dirs.extend(
                [
                    self.root / "MarioBot" / "CFG" / "runtime",
                    self.root / "MarioBot" / "CACHE",
                    self.root / "MarioBot" / "ANALYTICS" / "LEDGERS",
                    self.root / "MarioBot" / "ANALYTICS" / "STATS",
                    self.root / "MarioBot" / "ANALYTICS" / "images",
                    self.root / "MarioBot" / "logs",
                ]
            )
        if self.target == "all":
            if self.include_backtest_cache:
                dirs.append(self.root / "MarioBacktest" / "CACHE")
            if self.include_reports:
                dirs.append(self.root / "MarioBacktest" / "REPORTS")
        return dirs

    def _skip_reason(self, item: Path) -> Optional[str]:
        name_low = item.name.lower()
        if name_low == ".gitkeep":
            return ".gitkeep"
        if self.keep_specs and name_low == "specifications.json":
            return "keep_specs"
        if self.keep_market_data and name_low in _PROTECTED_MARKET_DATA:
            return "keep_market_data"
        return None

    def clean_all(self) -> Dict[str, Any]:
        """Очищает все целевые зоны и возвращает детальную сводку (файлы, папки, байты, пропуски, ошибки)."""
        stats: Dict[str, Any] = {
            "files_removed": 0,
            "dirs_removed": 0,
            "bytes_freed": 0,
            "skipped": 0,
            "errors": [],
            "details": [],
        }

        for d in self.target_dirs:
            if not d.exists():
                if not self.dry_run:
                    d.mkdir(parents=True, exist_ok=True)
                continue

            for item in sorted(d.iterdir()):
                rel = item.relative_to(self.root)
                skip_why = self._skip_reason(item)
                if skip_why is not None:
                    stats["skipped"] += 1
                    stats["details"].append(f"[SKIP]     {rel} ({skip_why})")
                    continue

                try:
                    if item.is_file() or item.is_symlink():
                        size = item.stat().st_size if item.exists() else 0
                        if not self.dry_run:
                            item.unlink(missing_ok=True)
                        stats["files_removed"] += 1
                        stats["bytes_freed"] += size
                        stats["details"].append(f"[DEL FILE] {rel} ({format_bytes(size)})")
                    elif item.is_dir():
                        dir_files = [f for f in item.rglob("*") if f.is_file()]
                        dir_size = sum(f.stat().st_size for f in dir_files)
                        if not self.dry_run:
                            shutil.rmtree(item)
                        stats["dirs_removed"] += 1
                        stats["files_removed"] += len(dir_files)
                        stats["bytes_freed"] += dir_size
                        stats["details"].append(
                            f"[DEL DIR]  {rel}/ ({format_bytes(dir_size)}, {len(dir_files)} files)"
                        )
                except Exception as exc:
                    stats["errors"].append(f"{rel}: {type(exc).__name__}: {exc}")

            if not self.dry_run:
                d.mkdir(parents=True, exist_ok=True)

        return stats


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Сервис безопасной очистки логов, кэша, рантайма и аналитики MarioBot / MarioPaper."
    )
    parser.add_argument(
        "--target",
        choices=("paper", "prod", "all"),
        default="all",
        help="Контур очистки: 'paper' (только MarioPaper), 'prod' (только MarioBot), 'all' (весь кластер).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Показать список удаляемых и сохранённых файлов без фактического удаления.",
    )
    parser.add_argument(
        "--drop-specs",
        action="store_true",
        help="Также удалить MarioBot/CACHE/specifications.json (по умолчанию СОХРАНЯЕТСЯ).",
    )
    parser.add_argument(
        "--include-backtest-cache",
        action="store_true",
        help="Также очистить временные кэши в MarioBacktest/CACHE (funding/ и DATA/ ЗАЩИЩЕНЫ).",
    )
    parser.add_argument(
        "--include-reports",
        action="store_true",
        help="Также очистить MarioBacktest/REPORTS/ (сохранённые отчёты бэктеста).",
    )
    parser.add_argument("-q", "--quiet", action="store_true", help="Выводить только итоговую сводку.")
    parser.add_argument("-y", "--yes", action="store_true", help="Не запрашивать интерактивное подтверждение.")

    args = parser.parse_args(argv)

    if not args.yes and not args.dry_run and sys.stdin.isatty():
        prompt = (
            f"ВНИМАНИЕ: Будут очищены логи, рантайм и аналитика Mario для target='{args.target}' "
            "(specifications.json и архивы бэктеста ЗАЩИЩЕНЫ). Продолжить? [y/N]: "
        )
        try:
            choice = input(prompt).strip().lower()
            if choice not in ("y", "yes"):
                print("Операция отменена пользователем.")
                return 0
        except (KeyboardInterrupt, EOFError):
            print("\nОперация отменена пользователем.")
            return 1

    cleaner = MarioCacheCleaner(
        target=args.target,
        keep_specs=not args.drop_specs,
        keep_market_data=True,
        include_backtest_cache=args.include_backtest_cache,
        include_reports=args.include_reports,
        dry_run=args.dry_run,
    )
    prefix = "[DRY-RUN] " if args.dry_run else ""
    print(f"\n{prefix}Запуск очистки кэшей Mario (target={args.target})...")

    stats = cleaner.clean_all()
    if not args.quiet:
        for detail in stats["details"]:
            print(f"  {detail}")

    print("\n" + "=" * 64)
    print(f"{prefix}ИТОГИ ОЧИСТКИ КЭША Mario (target={args.target}):")
    print(f"  ├ Удалено файлов:      {stats['files_removed']}")
    print(f"  ├ Удалено директорий:  {stats['dirs_removed']}")
    print(f"  ├ Сохранено (защита):  {stats['skipped']}")
    print(f"  ├ Освобождено места:   {format_bytes(stats['bytes_freed'])}")
    if stats["errors"]:
        print(f"  └ Ошибок:              {len(stats['errors'])}")
        for err in stats["errors"]:
            print(f"     - {err}")
    else:
        print("  └ Статус:              УСПЕШНО")
    print("=" * 64 + "\n")
    return 0 if not stats["errors"] else 1


if __name__ == "__main__":
    sys.exit(main())

# Примеры запуска (перед очисткой остановите сервис):
# python clean_cache.py --target paper --dry-run
# python clean_cache.py --target paper -y
# python clean_cache.py --target prod -y
# python clean_cache.py --target all -y
