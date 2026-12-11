import contextlib
import gzip
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from audit import __main__ as cli
from audit.inventory import classify_platform


class CliTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)
        self.archive = self.folder / "confidential-fixture.zip"
        self.db = self.folder / "db" / "audit.sqlite"
        self.xlsx = self.folder / "reports" / "inventory.xlsx"
        self.start = "2021-12-01T10:00:00+03:00"
        self.end = "2021-12-01T09:00:00Z"

    def collect_args(self, *, offline=True):
        args = [
            "collect", "--project", "test", "--from", self.start, "--to", self.end,
            "--db", str(self.db), "--report", str(self.xlsx),
        ]
        if offline:
            args += ["--archive", str(self.archive)]
        return args

    def run_cli(self, args):
        output = io.StringIO()
        with (
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(output),
            self.assertLogs("audit", "INFO") as logs,
        ):
            result = cli.main(args)
        output.write("\n".join(logs.output))
        return result, output.getvalue()

    def test_collect_then_report_again_scans_raw_event_time(self):
        events = [
            {"event_type": "CLI Demo", "event_time": "2021-12-01 07:00:00", "platform": "iOS", "version_name": "1.0", "uuid": "fixture-a"},
            {"event_type": "CLI Excluded", "event_time": "2021-12-01 09:00:00", "platform": "iOS", "version_name": "1.0", "uuid": "fixture-b"},
        ]
        with zipfile.ZipFile(self.archive, "w") as archive:
            archive.writestr("events.json.gz", gzip.compress("\n".join(map(json.dumps, events)).encode()))

        with patch("getpass.getpass", side_effect=AssertionError("offline must not request credentials")):
            status, log = self.run_cli(self.collect_args())
        self.assertEqual(status, 0, log)
        self.assertNotIn(self.archive.name, log)
        self.assertIn("Событий: 1", log)
        self.assertIn("уникальных названий: 1", log)
        self.assertIn(str(self.xlsx), log)
        with sqlite3.connect(self.db) as db:
            export_id, project, source, status, event_count = db.execute(
                "SELECT id, project, source, status, event_count FROM exports"
            ).fetchone()
        self.assertEqual((project, source, status, event_count), ("test", "archive", "completed", 1))
        self.assertTrue(zipfile.is_zipfile(self.xlsx))

        self.xlsx.unlink()
        args = ["report", "--db", str(self.db), "--report", str(self.xlsx), "--export-id", str(export_id)]
        status, log = self.run_cli(args)
        self.assertEqual(status, 0, log)
        self.assertTrue(zipfile.is_zipfile(self.xlsx))

    def test_report_and_db_cannot_overwrite_archive_via_link(self):
        self.archive.write_bytes(b"private archive")
        self.xlsx.parent.mkdir()
        os.link(self.archive, self.xlsx)
        status, log = self.run_cli(self.collect_args())
        self.assertNotEqual(status, 0, log)
        self.assertNotIn(self.archive.name, log)
        self.assertEqual(self.archive.read_bytes(), b"private archive")
        self.assertFalse(self.db.exists())

    def test_sqlite_sidecar_must_not_overwrite_archive(self):
        self.archive = self.db.with_name(self.db.name + "-journal")
        self.archive.parent.mkdir()
        self.archive.write_bytes(b"private archive")
        status, log = self.run_cli(self.collect_args())
        self.assertNotEqual(status, 0, log)
        self.assertEqual(self.archive.read_bytes(), b"private archive")
        self.assertFalse(self.db.exists())

    def test_report_cannot_overwrite_its_database_or_sidecars(self):
        self.db.parent.mkdir()
        self.db.write_bytes(b"existing DB")
        for report in (self.db, self.db.with_name(self.db.name + "-journal")):
            with self.subTest(report=report):
                status, log = self.run_cli(["report", "--db", str(self.db), "--report", str(report)])
                self.assertNotEqual(status, 0, log)
                self.assertEqual(self.db.read_bytes(), b"existing DB")

    def test_report_rejects_export_id_outside_sqlite_integer_range(self):
        self.db.parent.mkdir()
        with sqlite3.connect(self.db) as db:
            db.execute("CREATE TABLE exports (id INTEGER PRIMARY KEY, status TEXT)")
        args = ["report", "--db", str(self.db), "--report", str(self.xlsx), "--export-id", str(2**63)]
        status, log = self.run_cli(args)
        self.assertNotEqual(status, 0, log)
        self.assertIn("--export-id", log)
        self.assertFalse(self.xlsx.exists())

    def test_cli_rejects_utc_conversion_underflow(self):
        self.start = "0001-01-01T00:00:00+01:00"
        status, log = self.run_cli(self.collect_args())
        self.assertNotEqual(status, 0, log)
        self.assertIn("ISO 8601", log)
        self.assertFalse(self.db.exists())

    def test_missing_live_credentials_fail_without_interactive_echo(self):
        args = self.collect_args(offline=False)
        with patch.dict(os.environ, {}, clear=True), patch("getpass.getpass") as prompt:
            status, log = self.run_cli(args)
        self.assertNotEqual(status, 0, log)
        self.assertIn("AMPLITUDE_SOURCE_API_KEY", log)
        prompt.assert_not_called()
        self.assertFalse(self.db.exists())

    def test_missing_xlsxwriter_does_not_create_database(self):
        result = subprocess.run(
            [sys.executable, "-S", "-m", "audit", *self.collect_args()],
            capture_output=True, text=True,
            cwd=Path(__file__).resolve().parents[1],
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("pip install -r requirements.txt", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertFalse(self.db.exists())

    def test_live_cli_collects_from_selected_region_with_environment_credentials(self):
        body = io.BytesIO()
        with zipfile.ZipFile(body, "w") as archive:
            archive.writestr("events.json", '{"event_type":"LiveTest","event_time":"2021-12-01 07:00:00"}')
        body.seek(0)
        args = self.collect_args(offline=False) + ["--region", "eu", "--late-arrival-hours", "0"]
        environment = {"AMPLITUDE_SOURCE_API_KEY": "example-live-key", "AMPLITUDE_SOURCE_SECRET_KEY": "secret-live-key"}
        with (
            patch.dict(os.environ, environment, clear=True),
            patch("urllib.request.OpenerDirector.open", return_value=body) as open_export,
            patch("getpass.getpass", side_effect=AssertionError("environment credentials should be used")),
        ):
            status, log = self.run_cli(args)
        self.assertEqual(status, 0, log)
        self.assertNotIn("example-live-key", log)
        self.assertNotIn("secret-live-key", log)
        with sqlite3.connect(self.db) as db:
            self.assertEqual(db.execute("SELECT source, event_count FROM exports").fetchall(), [("api-eu", 1)])
        request = open_export.call_args.args[0]
        self.assertEqual(
            request.full_url, "https://analytics.eu.amplitude.com/api/2/export?start=20211201T07&end=20211201T08"
        )

    def test_rejects_credentials_on_command_line_without_echo(self):
        output = io.StringIO()
        args = self.collect_args(offline=False) + ["--source-api-key", "do-not-echo-this"]
        with contextlib.redirect_stderr(output), self.assertRaises(SystemExit) as failure:
            cli.main(args)
        self.assertNotEqual(failure.exception.code, 0)
        self.assertNotIn("do-not-echo-this", output.getvalue())

    def test_corrupt_archive_rolls_back_aggregate_and_preserves_report(self):
        with zipfile.ZipFile(self.archive, "w") as archive:
            archive.writestr("events.json", '{"event_type":"Demo","event_time":"2021-12-01 07:00:00"}\ninvalid')
        self.xlsx.parent.mkdir()
        self.xlsx.write_bytes(b"previous report")
        status, log = self.run_cli(self.collect_args())
        self.assertNotEqual(status, 0, log)
        self.assertNotIn(self.archive.name, log)
        with sqlite3.connect(self.db) as db:
            self.assertEqual(db.execute("SELECT status, event_count FROM exports").fetchall(), [("failed", 0)])
            self.assertEqual(db.execute("SELECT count(*) FROM events").fetchone()[0], 0)
        self.assertEqual(self.xlsx.read_bytes(), b"previous report")

    def test_demo_archive_is_deterministic_and_matches_supported_format(self):
        script = Path(__file__).resolve().parents[1] / "examples" / "make_demo.py"
        for target in ("first.zip", "second.zip"):
            subprocess.run(
                [sys.executable, str(script), "--output", str(self.folder / target)],
                check=True, capture_output=True,
            )
        first = self.folder / "first.zip"
        self.assertEqual(first.read_bytes(), (self.folder / "second.zip").read_bytes())
        with zipfile.ZipFile(first) as archive:
            with gzip.GzipFile(fileobj=archive.open(archive.namelist()[0])) as data:
                rows = [json.loads(line) for line in data]
        self.assertGreater(len(rows), 4)
        same_event = [row for row in rows if row["event_type"] == "SignInOpened"]
        self.assertEqual({classify_platform(row) for row in same_event}, {"iOS", "Android", "Web", "Mobile Web"})
        self.assertEqual(len({row["version_name"] for row in same_event if row["platform"] == "iOS"}), 2)
        self.assertIn("Unknown", {classify_platform(row) for row in rows})
        self.assertTrue({"SignInOpened", "signInOpened", "sign_in_opened", "SignInButtonClicked"} <= {row["event_type"] for row in rows})
        self.assertIn("2026-12-01T00:00:00Z", {row["event_time"] for row in rows})
        self.assertIn("2026-12-08T00:00:00Z", {row["event_time"] for row in rows})


if __name__ == "__main__":
    unittest.main()
