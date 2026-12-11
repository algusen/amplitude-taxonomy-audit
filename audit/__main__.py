"""Сбор инвентаризации событий Amplitude и создание отчёта Excel."""

import argparse
import getpass
import logging
import os
import sqlite3
import sys
import warnings
from collections.abc import Callable, Sequence
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from . import exporter

LOG = logging.getLogger(__name__)
DEFAULT_DB = Path("data/audit.sqlite")
DEFAULT_REPORT = Path("reports/inventory.xlsx")
ReportWriter = Callable[[Path, Path, int | None], None]


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        self.print_usage(sys.stderr)
        self.exit(2, f"{self.prog}: неверные параметры. Для справки используйте --help.\n")


def _parse_time(value: str) -> datetime:
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.utcoffset() is not None:
            return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        pass
    raise exporter.ExportError("Укажите дату и время по ISO 8601 с часовым поясом, например 2026-12-01T00:00:00Z.")


def _parser() -> argparse.ArgumentParser:
    parser = _ArgumentParser(prog="python3 -m audit", description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True, title="команды")
    collect = commands.add_parser("collect", help="собрать данные и записать отчёт", allow_abbrev=False)
    collect.add_argument("--project", required=True, metavar="LABEL", help="метка проекта в базе и отчёте")
    collect.add_argument("--from", dest="start", required=True, metavar="ISO", help="начало периода событий (включительно)")
    collect.add_argument("--to", dest="end", required=True, metavar="ISO", help="конец периода событий (исключая границу)")
    collect.add_argument("--region", choices=exporter.ENDPOINTS, default="us", help="регион Export API (по умолчанию us)")
    collect.add_argument("--archive", type=Path, action="append", default=[], metavar="PATH",
                         help="локальный ZIP вместо Export API (можно повторять)")
    collect.add_argument("--late-arrival-hours", type=int, default=48, metavar="N",
                         help="дополнительные часы выгрузки для запоздавших событий (по умолчанию 48)")
    collect.add_argument("--window-hours", type=int, default=24, metavar="N",
                         help="часов на запрос Export API, от 1 до 24 (по умолчанию 24)")

    report = commands.add_parser("report", help="создать отчёт из базы", allow_abbrev=False)
    report.add_argument("--export-id", type=int, metavar="N", help="номер выгрузки (по умолчанию последняя завершённая)")
    for command in (collect, report):
        command.add_argument("--db", type=Path, default=DEFAULT_DB, metavar="PATH",
                             help=f"база SQLite (по умолчанию {DEFAULT_DB})")
        command.add_argument("--report", type=Path, default=DEFAULT_REPORT, metavar="PATH",
                             help=f"файл Excel (по умолчанию {DEFAULT_REPORT})")
    return parser


def _same_file(left: Path, right: Path) -> bool:
    if left.resolve() == right.resolve():
        return True
    try:
        return left.samefile(right)
    except FileNotFoundError:
        return False


def _check_paths(db: Path, report: Path, archives: Sequence[Path] = ()) -> None:
    db_files = [db, db.resolve()]
    for base in db_files[:]:
        db_files.extend(base.with_name(base.name + suffix) for suffix in ("-journal", "-wal", "-shm"))
    outputs = [report, *db_files]
    if any(_same_file(report, db_file) for db_file in db_files):
        raise exporter.ExportError("Отчёт и файлы базы SQLite должны находиться по разным путям.")
    if any(_same_file(archive, output) for archive in archives for output in outputs):
        raise exporter.ExportError("Архивы должны храниться отдельно от базы SQLite и отчёта.")


def _credential(variable: str, prompt: str) -> str:
    value = os.getenv(variable)
    if value:
        return value
    if sys.stdin.isatty():
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            try:
                value = getpass.getpass(prompt)
            except (EOFError, getpass.GetPassWarning):
                value = None
        if value:
            return value
    raise exporter.ExportError(f"Укажите {variable} в окружении или введите ключ в интерактивном терминале.")


def _collect(args: argparse.Namespace, write_report: ReportWriter) -> None:
    from .inventory import collect

    start, end = _parse_time(args.start), _parse_time(args.end)
    if start >= end:
        raise exporter.ExportError("--from должен быть раньше --to.")
    project = args.project.strip()
    if not project:
        raise exporter.ExportError("--project должен содержать метку проекта.")
    if args.archive:
        events = exporter.archive_events(args.archive)
        source = "archive"
    else:
        windows = exporter.export_windows(start, end, args.late_arrival_hours, args.window_hours)
        api_key = _credential("AMPLITUDE_SOURCE_API_KEY", "API-ключ Amplitude: ")
        secret_key = _credential("AMPLITUDE_SOURCE_SECRET_KEY", "Секретный ключ Amplitude: ")
        events = exporter.api_events(windows, region=args.region, api_key=api_key, secret_key=secret_key)
        source = f"api-{args.region}"

    args.db.parent.mkdir(parents=True, exist_ok=True)
    with closing(events):
        export_id = collect(args.db, events, project=project, start=start, end=end, source=source)
    with closing(sqlite3.connect(f"{args.db.resolve().as_uri()}?mode=ro", uri=True)) as connection:
        count = connection.execute("SELECT event_count FROM exports WHERE id = ?", (export_id,)).fetchone()[0]
        names = connection.execute(
            "SELECT COUNT(DISTINCT event_name) FROM events WHERE export_id = ?", (export_id,)
        ).fetchone()[0]
    LOG.info("Инвентаризация №%d сохранена. Событий: %d, уникальных названий: %d.", export_id, count, names)
    _report(args.db, args.report, export_id, write_report)


def _report(db_path: Path, report_path: Path, export_id: int | None, write_report: ReportWriter) -> None:
    if not db_path.is_file():
        raise exporter.ExportError("Файл базы SQLite отсутствует.")
    if export_id is not None and not 1 <= export_id < 2**63:
        raise exporter.ExportError("--export-id должен быть положительным целым числом в диапазоне SQLite.")
    report_path.parent.mkdir(parents=True, exist_ok=True)
    write_report(db_path, report_path, export_id)
    LOG.info("Отчёт Excel сохранён в %s", report_path)


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        _check_paths(args.db, args.report, getattr(args, "archive", ()))
        try:
            from .report import write_report
        except ModuleNotFoundError as error:
            if error.name != "xlsxwriter":
                raise
            raise exporter.ExportError(
                "Установите зависимости для отчёта командой python3 -m pip install -r requirements.txt."
            ) from None
        if args.command == "collect":
            _collect(args, write_report)
        else:
            _report(args.db, args.report, args.export_id, write_report)
        return 0
    except exporter.ExportError as error:
        LOG.error("%s", error)
    except KeyboardInterrupt:
        LOG.error("Операция прервана.")
        return 130
    except (OSError, OverflowError, RuntimeError, ValueError, sqlite3.Error):
        LOG.error("Не удалось завершить операцию. Проверьте входные файлы, права записи и номер выгрузки.")
    return 1


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    sys.exit(main())
