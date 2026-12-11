import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree
from zipfile import ZipFile


XML = {"x": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
START = "2026-01-01T00:00:00Z"
END = "2026-01-31T23:59:59Z"


class ReportTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.database = self.directory / "inventory #1.sqlite"
        self.report = self.directory / "inventory.xlsx"
        with closing(sqlite3.connect(self.database)) as db, db:
            db.executescript(
                """
                CREATE TABLE exports (
                    id, project, start_utc, end_utc, source, status, event_count, created_at
                );
                CREATE TABLE events (
                    export_id, event_name COLLATE NOCASE, platform, count, first_seen, last_seen
                );
                CREATE TABLE event_properties (
                    export_id, event_name, platform, property_name, property_type, count
                );
                CREATE TABLE event_versions (
                    export_id, event_name, platform, app_version, count
                );
                CREATE TABLE platform_signals (
                    export_id, platform, raw_platform, os_name, device_family, device_type, library, count
                );
                """
            )
            db.executemany(
                "INSERT INTO exports VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (1, "Archived", START, END, "api", "completed", 0, START),
                    (2, "Каталог", START, END, "local", "completed", 14, START),
                    (3, "Failed", START, END, "api", "failed", 0, END),
                ],
            )
            db.executemany(
                "INSERT INTO events VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (2, "OpenCatalog", "Web", 5, START, END),
                    (2, "OpenCatalog", "iOS", 3, START, END),
                    (2, "opencatalog", "Web", 3, START, END),
                    (2, "=1+1", "Android", 1, START, END),
                    (2, "https://example.test/event", "Unknown", 1, START, END),
                    (2, "{=1+1}", "Mobile Web", 1, START, END),
                ],
            )
            db.executemany(
                "INSERT INTO event_properties VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (2, "OpenCatalog", "iOS", "catalogId", "number", 2),
                    (2, "OpenCatalog", "iOS", "catalogId", "null", 1),
                ],
            )
            db.execute("INSERT INTO event_versions VALUES (2, 'OpenCatalog', 'iOS', '1.2.3', 3)")
            db.execute("INSERT INTO event_versions VALUES (2, 'OpenCatalog', 'Web', '', 5)")
            db.execute(
                "INSERT INTO platform_signals VALUES "
                "(2, 'iOS', 'iOS', 'iOS', 'Apple', 'iPhone', 'amplitude-ios', 3)"
            )

    def read_workbook(self):
        with ZipFile(self.report) as workbook:
            manifest = ElementTree.fromstring(workbook.read("xl/workbook.xml"))
            shared_strings = []
            if "xl/sharedStrings.xml" in workbook.namelist():
                shared = ElementTree.fromstring(workbook.read("xl/sharedStrings.xml"))
                for item in shared.findall("x:si", XML):
                    shared_strings.append("".join(item.itertext()))
            sheets = {}
            for index, info in enumerate(manifest.findall("x:sheets/x:sheet", XML), start=1):
                content = ElementTree.fromstring(workbook.read(f"xl/worksheets/sheet{index}.xml"))
                rows = {}
                for row in content.findall("x:sheetData/x:row", XML):
                    for cell in row.findall("x:c", XML):
                        value = cell.findtext("x:v", namespaces=XML)
                        if cell.get("t") == "inlineStr":
                            value = "".join(cell.find("x:is", XML).itertext())
                        elif cell.get("t") == "s":
                            value = shared_strings[int(value)]
                        elif value is not None:
                            value = int(value)
                        if value is not None:
                            rows.setdefault(int(row.get("r")), []).append(value)
                sheets[info.get("name")] = (list(rows.values()), content)
        return sheets

    def test_latest_completed_export_preserves_exact_event_names_and_counts(self):
        from audit.report import write_report

        write_report(self.database, self.report)
        sheets = self.read_workbook()
        summary, _ = sheets["Сводка"]
        for metadata in (
            ["Проект", "Каталог"],
            ["Начало периода (UTC)", START],
            ["Конец периода (UTC)", END],
            ["ID выгрузки", 2],
            ["Источник", "local"],
        ):
            self.assertIn(metadata, summary)
        self.assertIn(["Web", 8, 2, 1, 1], summary)
        self.assertIn(["iOS", 3, 1, 1, 0], summary)
        self.assertIn(["Все платформы", 14, 5, 1, 4], summary)

        matrix, _ = sheets["Матрица событий"]
        self.assertIn(["OpenCatalog", 5, 0, 3, 0, 0, 8, "Да"], matrix)
        self.assertIn(["opencatalog", 3, 0, 0, 0, 0, 3, "Нет"], matrix)

    def test_report_contains_drilldown_with_frozen_and_filterable_headers(self):
        from audit.report import write_report

        write_report(self.database, self.report, 2)
        sheets = self.read_workbook()
        expected_rows = {
            "События по платформам": [["OpenCatalog", "iOS", 3, START, END]],
            "Свойства": [
                ["OpenCatalog", "iOS", "catalogId", "number", 2],
                ["OpenCatalog", "iOS", "catalogId", "null", 1],
            ],
            "Версии приложения": [
                ["OpenCatalog", "iOS", "1.2.3", 3],
                ["OpenCatalog", "Web", "(нет версии)", 5],
            ],
            "Сигналы платформы": [["iOS", "iOS", "iOS", "Apple", "iPhone", "amplitude-ios", 3]],
        }
        for sheet_name, expected in expected_rows.items():
            with self.subTest(sheet=sheet_name):
                rows, content = sheets[sheet_name]
                for row in expected:
                    self.assertIn(row, rows)
                self.assertIsNotNone(content.find("x:sheetViews/x:sheetView/x:pane", XML))
                self.assertIsNotNone(content.find("x:autoFilter", XML))

    def test_dynamic_values_are_literal_text(self):
        from audit.report import write_report

        write_report(self.database, self.report)
        matrix, xml = self.read_workbook()["Матрица событий"]
        self.assertIn(["=1+1", 0, 0, 0, 1, 0, 1, "Нет"], matrix)
        self.assertIn(["{=1+1}", 0, 1, 0, 0, 0, 1, "Нет"], matrix)
        self.assertIn(["https://example.test/event", 0, 0, 0, 0, 1, 1, "Нет"], matrix)
        self.assertEqual(xml.findall(".//x:f", XML), [])
        self.assertIsNone(xml.find("x:hyperlinks", XML))

    def test_empty_completed_export_has_zero_counts(self):
        from audit.report import write_report

        write_report(self.database, self.report, 1)
        sheets = self.read_workbook()
        self.assertIn(["Все платформы", 0, 0, 0, 0], sheets["Сводка"][0])
        self.assertEqual(len(sheets["Матрица событий"][0]), 3)

    def test_incomplete_or_missing_export_preserves_existing_report(self):
        from audit.report import write_report

        self.report.write_bytes(b"previous")
        for export_id in (3, 9):
            with self.subTest(export_id=export_id), self.assertRaises(ValueError):
                write_report(self.database, self.report, export_id)
        self.assertEqual(self.report.read_bytes(), b"previous")

    def test_source_database_and_its_aliases_are_protected(self):
        from audit.report import write_report

        original = self.database.read_bytes()
        os.link(self.database, self.report)
        with self.assertRaises(ValueError):
            write_report(self.database, self.report)
        with self.assertRaises(ValueError):
            write_report(self.database, self.database)
        self.assertEqual(self.database.read_bytes(), original)
        self.assertTrue(self.database.samefile(self.report))

    def test_failed_publication_leaves_existing_report_and_removes_temporary_file(self):
        from audit.report import write_report

        self.report.write_bytes(b"previous")
        with patch("audit.report.os.replace", side_effect=PermissionError("locked")):
            with self.assertRaises(PermissionError):
                write_report(self.database, self.report)
        self.assertEqual(self.report.read_bytes(), b"previous")
        self.assertEqual(set(self.directory.iterdir()), {self.database, self.report})
