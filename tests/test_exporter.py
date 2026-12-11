import gzip
import io
import json
import tempfile
import unittest
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from audit import exporter


def utc(year, month, day, hour=0, minute=0):
    return datetime(year, month, day, hour, minute, tzinfo=timezone.utc)


def archive_bytes(entries):
    payload = io.BytesIO()
    with zipfile.ZipFile(payload, "w") as archive:
        for name, body in entries.items():
            archive.writestr(name, body)
    return payload.getvalue()


class OfflineExportTests(unittest.TestCase):
    def test_reads_raw_objects_from_plain_and_gzip_members_across_zips(self):
        raw = {"event_type": "Demo", "event_time": "2021-12-01 02:00:00", "event_properties": {"x": 1}}
        gzipped = {"event_type": "Another", "user_id": "unchanged in memory"}
        with tempfile.TemporaryDirectory() as directory:
            first, second = (Path(directory) / name for name in ("first.zip", "second.zip"))
            first.write_bytes(archive_bytes({"nested/": "", "nested/plain.jsonl": "\n" + json.dumps(raw)}))
            second.write_bytes(archive_bytes({"../fake.json.gz": gzip.compress(json.dumps(gzipped).encode())}))
            self.assertEqual(list(exporter.archive_events([first, second])), [raw, gzipped])
            self.assertEqual(sorted(path.name for path in Path(directory).iterdir()), ["first.zip", "second.zip"])

    def test_malformed_record_is_rejected_lazily_without_sensitive_context(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "sensitive-path.zip"
            archive.write_bytes(archive_bytes({"sensitive-member.json": '{}\n{"sensitive-content"\n'}))
            events = exporter.archive_events([archive])
            self.assertEqual(next(events), {})
            with self.assertRaises(exporter.ExportError) as failure:
                next(events)
            self.assertIn("2", str(failure.exception))
            self.assertNotIn("sensitive-", str(failure.exception))

    def test_corrupt_archives_and_non_objects_raise_safe_error(self):
        cases = [
            b"not a zip",
            archive_bytes({"events.json": '["payload"]'}),
            archive_bytes({"events.json": '{"value": NaN}'}),
            archive_bytes({"events.json.gz": gzip.compress(b'{}\n')[:-5]}),
        ]
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "test.zip"
            for body in cases:
                with self.subTest(body=body):
                    archive.write_bytes(body)
                    with self.assertRaises(exporter.ExportError):
                        list(exporter.archive_events([archive]))


class LiveExportTests(unittest.TestCase):
    def make_http_error(self, code, headers=None):
        return HTTPError("https://example.test", code, "", headers or {}, io.BytesIO(b"sensitive response"))

    def test_eu_windows_are_inclusive_upload_hours_and_404_is_empty(self):
        data = archive_bytes({"data.json": '{"event_type":"kept"}'})
        request_count = 0

        def open_export(request, *, timeout):
            nonlocal request_count
            self.assertEqual(request.get_method(), "GET")
            self.assertEqual(request.get_header("Authorization"), "Basic ZGVtbzpzZWNyZXQ=")
            self.assertEqual(timeout, 120)
            request_count += 1
            if request_count == 1:
                self.assertEqual(request.full_url, "https://analytics.eu.amplitude.com/api/2/export?start=20211201T03&end=20211201T04")
                raise self.make_http_error(404)
            self.assertEqual(request.full_url, "https://analytics.eu.amplitude.com/api/2/export?start=20211201T05&end=20211201T06")
            return io.BytesIO(data)

        periods = exporter.export_windows(utc(2021, 12, 1, 3, 5), utc(2021, 12, 1, 5, 1), 1, 2)
        with patch("urllib.request.OpenerDirector.open", side_effect=open_export):
            events = list(exporter.api_events(periods, region="eu", api_key="demo", secret_key="secret"))
        self.assertEqual(events, [{"event_type": "kept"}])
        self.assertEqual(request_count, 2)

    def test_incomplete_upload_window_is_rejected_upon_validation(self):
        with self.assertRaises(exporter.ExportError):
            exporter.export_windows(utc(2021, 12, 1, 8), utc(2021, 12, 1, 10), 0, 24, now=utc(2021, 12, 1, 11, 59))

    def test_exact_available_window_is_accepted(self):
        start, end = utc(2021, 12, 1, 8), utc(2021, 12, 1, 10)
        self.assertEqual(list(exporter.export_windows(start, end, 0, 24, now=utc(2021, 12, 1, 12))), [(start, end)])

    def test_transient_errors_retry_same_range_and_archive_is_cleaned(self):
        data = archive_bytes({"data.json": '{}'})
        responses = [self.make_http_error(429, {"Retry-After": "20"}), URLError("sensitive reason"), io.BytesIO(data)]
        period = [(utc(2021, 12, 1), utc(2021, 12, 1, 1))]
        with tempfile.TemporaryDirectory() as directory:
            with (
                patch("tempfile.tempdir", directory),
                patch("urllib.request.OpenerDirector.open", side_effect=responses) as open_export,
                patch("time.sleep") as sleep,
                self.assertLogs("audit.exporter", "WARNING") as logs,
            ):
                events = exporter.api_events(period, region="us", api_key="demo", secret_key="secret")
                self.assertEqual(next(events), {})
                events.close()
            self.assertEqual(list(Path(directory).iterdir()), [])
        self.assertNotIn("sensitive", "\n".join(logs.output))
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [20, 10])
        urls = [call.args[0].full_url for call in open_export.call_args_list]
        self.assertEqual(urls, ["https://amplitude.com/api/2/export?start=20211201T00&end=20211201T00"] * 3)

    def test_redirect_is_blocked_without_forwarding_authentication(self):
        request = exporter.NoRedirect().redirect_request(None, None, 302, "", {}, "https://elsewhere.test/")
        self.assertIsNone(request)

    def test_api_error_does_not_read_or_expose_response(self):
        period = [(utc(2021, 12, 1), utc(2021, 12, 1, 1))]
        with patch("urllib.request.OpenerDirector.open", side_effect=self.make_http_error(401)):
            with self.assertRaises(exporter.ExportError) as failure:
                list(exporter.api_events(period, region="us", api_key="demo", secret_key="secret"))
        self.assertIn("401", str(failure.exception))
        self.assertNotIn("sensitive", str(failure.exception))
        self.assertNotIn("secret", str(failure.exception))


if __name__ == "__main__":
    unittest.main()
