"""Write the aggregated Amplitude inventory as an Excel workbook."""

import os
import sqlite3
import tempfile
from contextlib import closing
from itertools import groupby
from pathlib import Path

import xlsxwriter

from .inventory import PLATFORMS, is_pascal_case


DETAILS = (
    (
        "События по платформам",
        "Количество и даты первого и последнего наблюдений в выгрузке.",
        ("Событие", "Платформа", "Срабатывания", "Первое (UTC)", "Последнее (UTC)"),
        (48, 16, 17, 36, 36),
        """
        SELECT event_name, platform, count, first_seen, last_seen
        FROM events WHERE export_id = ?
        ORDER BY event_name COLLATE BINARY, platform
        """,
    ),
    (
        "Свойства",
        "Количество срабатываний с указанным свойством и типом значения.",
        ("Событие", "Платформа", "Имя свойства", "Тип", "Срабатывания"),
        (48, 16, 38, 17, 17),
        """
        SELECT event_name, platform, property_name, property_type, count
        FROM event_properties WHERE export_id = ?
        ORDER BY event_name COLLATE BINARY, platform, property_name, property_type
        """,
    ),
    (
        "Версии приложения",
        "Распределение срабатываний по версиям для каждой пары «событие и платформа».",
        ("Событие", "Платформа", "Версия приложения", "Срабатывания"),
        (48, 16, 26, 17),
        """
        SELECT event_name, platform, COALESCE(NULLIF(app_version, ''), '(нет версии)'), count
        FROM event_versions WHERE export_id = ?
        ORDER BY event_name COLLATE BINARY, platform, count DESC, app_version
        """,
    ),
    (
        "Сигналы платформы",
        "Сочетания исходных полей и присвоенной платформы для проверки классификации.",
        (
            "Платформа", "Исходная платформа", "ОС", "Семейство устройства",
            "Тип устройства", "Библиотека", "Срабатывания",
        ),
        (16, 25, 21, 28, 26, 36, 17),
        """
        SELECT platform, raw_platform, os_name, device_family, device_type, library, count
        FROM platform_signals WHERE export_id = ?
        ORDER BY platform, count DESC, raw_platform, os_name, device_family, device_type, library
        """,
    ),
)


class _ReportWorkbook:
    def __init__(self, workbook):
        self.workbook = workbook
        base = {"font_name": "Aptos", "font_size": 11, "valign": "vcenter", "font_color": "#102D3A"}
        self.title = workbook.add_format(
            {**base, "bg_color": "#103C4A", "font_color": "#FFFFFF", "bold": True, "font_size": 18}
        )
        self.subtitle = workbook.add_format({**base, "bg_color": "#E6F3F4"})
        self.header = workbook.add_format(
            {**base, "bg_color": "#176471", "font_color": "#FFFFFF", "bold": True, "text_wrap": True}
        )
        self.metadata = workbook.add_format({**base, "bold": True, "bg_color": "#E6F3F4"})
        self.text = workbook.add_format(base)
        self.number = workbook.add_format({**base, "num_format": "#,##0"})
        self.banded_text = workbook.add_format({**base, "bg_color": "#F1F7F9"})
        self.banded_number = workbook.add_format({**base, "bg_color": "#F1F7F9", "num_format": "#,##0"})
        self.total_text = workbook.add_format({**base, "bg_color": "#DCEFF0", "bold": True})
        self.total_number = workbook.add_format(
            {**base, "bg_color": "#DCEFF0", "bold": True, "num_format": "#,##0"}
        )
        self.nonconforming = workbook.add_format({**base, "bg_color": "#FCE7D8", "font_color": "#833612"})

    def add_sheet(self, title, subtitle, widths):
        sheet = self.workbook.add_worksheet(title)
        sheet.hide_gridlines(2)
        sheet.set_default_row(17)
        sheet.set_row(0, 34)
        sheet.set_row(1, 25)
        sheet.merge_range(0, 0, 0, len(widths) - 1, title, self.title)
        sheet.merge_range(1, 0, 1, len(widths) - 1, subtitle, self.subtitle)
        for column, width in enumerate(widths):
            sheet.set_column(column, column, width)
        return sheet

    def write_row(self, sheet, row, values, *, first_column=0, total=False, flag_nonconforming=False):
        if total:
            text_format, number_format = self.total_text, self.total_number
        elif row % 2:
            text_format, number_format = self.banded_text, self.banded_number
        else:
            text_format, number_format = self.text, self.number

        for column, value in enumerate(values, start=first_column):
            if isinstance(value, int):
                result = sheet.write_number(row, column, value, number_format)
            elif value is None:
                result = sheet.write_blank(row, column, None, text_format)
            else:
                cell_format = (
                    self.nonconforming
                    if flag_nonconforming and column == first_column + len(values) - 1
                    else text_format
                )
                result = sheet.write_string(row, column, value, cell_format)
            if result == -1:
                raise ValueError(f"Лист «{sheet.name}» превышает ограничения Excel по числу строк.")
            if result == -2:
                raise ValueError(f"На листе «{sheet.name}» значение превышает ограничение длины ячейки Excel.")

    def write_table(self, title, subtitle, headers, widths, rows):
        sheet = self.add_sheet(title, subtitle, widths)
        header_row = 3
        sheet.set_row(header_row, 30)
        sheet.write_row(header_row, 0, headers, self.header)
        sheet.freeze_panes(header_row + 1, 1)
        last_row = header_row
        for last_row, row in enumerate(rows, start=header_row + 1):
            self.write_row(
                sheet, last_row, row, flag_nonconforming=title == "Матрица событий" and row[-1] == "Нет"
            )
        sheet.autofilter(header_row, 0, last_row, len(headers) - 1)


def _select_export(db, export_id):
    selection = "SELECT * FROM exports WHERE status = 'completed'"
    if export_id is None:
        export = db.execute(selection + " ORDER BY id DESC LIMIT 1").fetchone()
        if export is None:
            raise ValueError("В базе данных нет завершённых выгрузок.")
    else:
        export = db.execute(selection + " AND id = ?", (export_id,)).fetchone()
        if export is None:
            raise ValueError(f"Выгрузка с ID {export_id} отсутствует или не завершена.")
    return export


def _write_summary(report, sheet, export, totals, all_platforms):
    for row, (label, value) in enumerate(
        (
            ("Проект", export["project"]),
            ("Начало периода (UTC)", export["start_utc"]),
            ("Конец периода (UTC)", export["end_utc"]),
            ("ID выгрузки", export["id"]),
            ("Источник", export["source"]),
        ),
        start=3,
    ):
        sheet.write_string(row, 0, label, report.metadata)
        report.write_row(sheet, row, (value,), first_column=1)

    header_row = 9
    sheet.set_row(header_row, 37)
    sheet.write_row(
        header_row,
        0,
        ("Платформа", "Срабатывания", "Уникальные события", "Имена в PascalCase", "Имена вне PascalCase"),
        report.header,
    )
    sheet.freeze_panes(header_row + 1, 0)
    for row, (platform, counts) in enumerate(totals.items(), start=header_row + 1):
        report.write_row(sheet, row, (platform, *counts))
    report.write_row(sheet, header_row + len(totals) + 1, ("Все платформы", *all_platforms), total=True)
    sheet.set_tab_color("#176471")


def _make_workbook(db, export, output):
    totals = {platform: [0, 0, 0, 0] for platform in PLATFORMS}
    all_platforms = [0, 0, 0, 0]
    export_id = export["id"]

    def matrix_rows():
        events = db.execute(
            """
            SELECT event_name, platform, count
            FROM events WHERE export_id = ?
            ORDER BY event_name COLLATE BINARY, platform
            """,
            (export_id,),
        )
        for name, entries in groupby(events, key=lambda event: event["event_name"]):
            counts = dict.fromkeys(PLATFORMS, 0)
            for event in entries:
                counts[event["platform"]] += event["count"]

            conforming = is_pascal_case(name)
            naming_column = 2 if conforming else 3
            event_total = sum(counts.values())
            all_platforms[0] += event_total
            all_platforms[1] += 1
            all_platforms[naming_column] += 1
            for platform, count in counts.items():
                if count:
                    totals[platform][0] += count
                    totals[platform][1] += 1
                    totals[platform][naming_column] += 1
            yield name, *counts.values(), event_total, "Да" if conforming else "Нет"

    options = {
        "constant_memory": True,
        "tmpdir": str(output.parent),
        "strings_to_formulas": False,
        "strings_to_urls": False,
    }
    with xlsxwriter.Workbook(str(output), options) as workbook:
        workbook.set_properties({"title": "Инвентаризация событий Amplitude", "author": "Amplitude Taxonomy Audit"})
        report = _ReportWorkbook(workbook)
        summary = report.add_sheet(
            "Сводка",
            "Инвентаризация событий Amplitude · Уникальные имена учитываются с исходным регистром.",
            (32, 36, 22, 23, 24),
        )
        report.write_table(
            "Матрица событий",
            "Исходные имена событий и количество срабатываний на каждой платформе.",
            ("Событие", *PLATFORMS, "Всего", "PascalCase"),
            (48, *(15 for _ in PLATFORMS), 16, 16),
            matrix_rows(),
        )
        for title, subtitle, headers, widths, query in DETAILS:
            report.write_table(title, subtitle, headers, widths, db.execute(query, (export_id,)))

        _write_summary(report, summary, export, totals, all_platforms)


def write_report(db_path: Path, report_path: Path, export_id: int | None = None) -> None:
    """Atomically publish a report for a completed export."""

    database = db_path.resolve()
    destination = report_path.resolve()
    for source in (database, *(Path(f"{database}{suffix}") for suffix in ("-wal", "-shm", "-journal"))):
        if destination == source or (
            source.exists() and destination.exists() and source.samefile(destination)
        ):
            raise ValueError("Путь к отчёту совпадает с файлом базы данных.")

    with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        export = _select_export(db, export_id)
        report_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            dir=report_path.parent, prefix=f".{report_path.name}.", suffix=".tmp", delete=False
        ) as temporary:
            output = Path(temporary.name)

        try:
            _make_workbook(db, export, output)
            os.replace(output, report_path)
        finally:
            output.unlink(missing_ok=True)
