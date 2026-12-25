import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path


class StagingTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)
        self.database = self.folder / "data" / "taxonomy.sqlite"

    def capture(self, timestamp, *, event="CheckoutOpened", flow="checkout"):
        return {
            "source_id": "test-sheet",
            "sheet_id": 0,
            "sheet_title": "Checkout",
            "flow": flow,
            "captured_at": timestamp,
            "rows": [
                {
                    "row": 4,
                    "event_name": event,
                    "cells": {"A": {"value": event, "style": {"bold": True}}},
                    "flags": ["review"],
                    "statuses": {"B": True, "C": False, "D": None},
                    "extra": ["примечание", {"color": "#007F5F"}],
                },
                {
                    "row": 5,
                    "event_name": "",
                    "cells": {"B": {"value": "product_id"}},
                    "flags": [],
                    "statuses": {},
                },
            ],
        }

    def run_staging(self, *captures):
        args = [sys.executable, "-S", "-m", "audit.staging", "--db", str(self.database)]
        for position, capture in enumerate(captures):
            path = self.folder / f"capture-{position}.json"
            path.write_text(json.dumps(capture), encoding="utf-8")
            args += ["--input", str(path)]
        return subprocess.run(
            args, capture_output=True, text=True, cwd=Path(__file__).resolve().parents[1]
        )

    def snapshots(self):
        with closing(sqlite3.connect(self.database)) as database:
            return database.execute(
                "SELECT id, captured_at, content_hash, row_count FROM staging_snapshots ORDER BY id"
            ).fetchall()

    def test_import_preserves_rows_and_metadata(self):
        capture = self.capture("2026-12-01T10:00:00Z")
        result = self.run_staging(capture, self.capture("2026-12-01T10:00:00Z", flow="search"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("snapshot_id=1 rows=2", result.stdout)
        self.assertIn("snapshot_id=2 rows=2", result.stdout)
        with closing(sqlite3.connect(self.database)) as database:
            self.assertEqual(
                database.execute(
                    "SELECT source_id, sheet_id, sheet_title, flow FROM staging_snapshots ORDER BY id"
                ).fetchall(),
                [("test-sheet", 0, "Checkout", "checkout"), ("test-sheet", 0, "Checkout", "search")],
            )
            rows = database.execute(
                "SELECT row_number, event_name, row_json FROM staging_rows WHERE snapshot_id = 1 ORDER BY row_number"
            ).fetchall()
            self.assertEqual(
                [(number, name, json.loads(row)) for number, name, row in rows],
                [(4, "CheckoutOpened", capture["rows"][0]), (5, "", capture["rows"][1])],
            )
        self.assertEqual(
            json.loads((self.folder / "capture-0.json").read_text(encoding="utf-8")), capture
        )

    def test_identical_retries_and_reversion_preserve_history(self):
        first = self.capture("2026-12-01T10:00:00Z")
        duplicate = self.capture("2026-12-01T10:00:01+00:00")
        duplicate["rows"][0] = dict(reversed(list(duplicate["rows"][0].items())))
        changed = self.capture("2026-12-01T10:00:02Z", event="CheckoutStarted")
        reverted = self.capture("2026-12-01T10:00:03Z")
        result = self.run_staging(first, duplicate, changed, reverted)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.count("snapshot_id=1 rows=2"), 2)
        snapshots = self.snapshots()
        self.assertEqual([entry[0] for entry in snapshots], [1, 2, 3])
        self.assertEqual(snapshots[0][2], snapshots[2][2])
        self.assertNotEqual(snapshots[0][2], snapshots[1][2])
        with closing(sqlite3.connect(self.database)) as database:
            self.assertEqual(
                database.execute(
                    "SELECT event_name FROM staging_rows WHERE row_number = 4 ORDER BY snapshot_id"
                ).fetchall(),
                [("CheckoutOpened",), ("CheckoutStarted",), ("CheckoutOpened",)],
            )

    def test_conflicting_old_capture_rolls_back_whole_batch(self):
        result = self.run_staging(self.capture("2026-12-01T10:00:00Z"))
        self.assertEqual(result.returncode, 0, result.stderr)
        before = self.snapshots()
        for timestamp in ("2026-12-01T09:59:59Z", "2026-12-01T10:00:00+00:00"):
            with self.subTest(timestamp=timestamp):
                result = self.run_staging(
                    self.capture("2026-12-01T11:00:00Z", flow="search"),
                    self.capture(timestamp, event="CheckoutStarted"),
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("captured_at", result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertEqual(self.snapshots(), before)

    def test_invalid_input_leaves_database_uncreated(self):
        invalid_values = (
            ("source_id", ""),
            ("sheet_id", True),
            ("captured_at", "2026-12-01T10:00:00+03:00"),
            ("captured_at", "2026-12-01"),
            ("rows", [{"row": 0, "event_name": "", "cells": {}, "flags": [], "statuses": {}}]),
            ("rows", [{"row": 4, "event_name": "", "cells": {}, "flags": [], "statuses": {"D": 1}}]),
        )
        for field, value in invalid_values:
            with self.subTest(field=field, value=value):
                capture = self.capture("2026-12-01T10:00:00Z")
                capture[field] = value
                result = self.run_staging(capture)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(field, result.stderr)
                self.assertFalse(self.database.exists())

    def test_refuses_inventory_database(self):
        self.database.parent.mkdir()
        with closing(sqlite3.connect(self.database)) as database:
            database.execute("CREATE TABLE exports (id INTEGER PRIMARY KEY)")
        before = self.database.read_bytes()
        result = self.run_staging(self.capture("2026-12-01T10:00:00Z"))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("inventory", result.stderr)
        self.assertEqual(self.database.read_bytes(), before)

    def test_refuses_input_at_database_sidecar_path(self):
        self.database.parent.mkdir()
        source = self.database.with_name(self.database.name + "-journal")
        original = json.dumps(self.capture("2026-12-01T10:00:00Z"))
        source.write_text(original, encoding="utf-8")
        result = subprocess.run(
            [sys.executable, "-S", "-m", "audit.staging",
             "--db", str(self.database), "--input", str(source)],
            capture_output=True, text=True, cwd=Path(__file__).resolve().parents[1],
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("sidecar", result.stderr)
        self.assertEqual(source.read_text(encoding="utf-8"), original)
        self.assertFalse(self.database.exists())
