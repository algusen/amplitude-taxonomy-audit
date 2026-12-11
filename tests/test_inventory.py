import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from audit.inventory import classify_platform, collect, is_pascal_case


START = datetime(2026, 9, 1, tzinfo=timezone.utc)
END = datetime(2026, 9, 2, tzinfo=timezone.utc)


class PlatformTest(unittest.TestCase):
    def test_platform_classification_requires_platform_and_device_evidence(self):
        examples = (
            ({"platform": "iOS", "os_name": "iOS"}, "iOS"),
            ({"platform": " Android ", "os_name": "Android"}, "Android"),
            ({"platform": "Web", "os_name": "Android 15"}, "Mobile Web"),
            ({"platform": "Web", "os_name": "iPadOS"}, "Mobile Web"),
            ({"platform": "Web", "os_name": "Mobile Safari"}, "Mobile Web"),
            ({"platform": "Web", "device_family": "Apple iPhone"}, "Mobile Web"),
            ({"platform": "Web", "device_family": "Samsung Galaxy Phone"}, "Mobile Web"),
            ({"platform": "Web", "device_type": "Tablet"}, "Mobile Web"),
            ({"platform": "Mobile Web"}, "Mobile Web"),
            ({"platform": "Web", "os_name": "Mac OS X"}, "Web"),
            ({"platform": "Web", "os_name": "Windows 11"}, "Web"),
            ({"platform": "Web", "os_name": "Chrome OS"}, "Web"),
            ({"platform": "Web", "os_name": "Chrome", "device_family": "Windows"}, "Web"),
            ({"platform": "Web", "os_name": "Chrome", "device_family": "Mac OS X"}, "Web"),
            ({"platform": "Web", "os_name": "Windows Phone"}, "Mobile Web"),
            ({"platform": "Web", "os_name": "Chrome"}, "Unknown"),
            ({"platform": "Web"}, "Unknown"),
            ({"os_name": "iOS", "device_family": "Apple iPhone"}, "Unknown"),
            ({"platform": "Web", "os_name": "Windows", "device_family": "iPhone"}, "Unknown"),
            ({"platform": "Android", "os_name": "iOS"}, "Unknown"),
            ({"platform": "Windows"}, "Unknown"),
            ({}, "Unknown"),
        )
        for event, expected in examples:
            with self.subTest(event=event):
                self.assertEqual(classify_platform(event), expected)

    def test_pascal_case_keeps_acronyms_and_digits(self):
        for name in ("Purchase", "APIKeyUsed", "Auth2FAEnabled"):
            self.assertTrue(is_pascal_case(name))
        for name in ("purchase", "Purchase recorded", "Purchase_Recorded", "[Amplitude] Page Viewed", ""):
            self.assertFalse(is_pascal_case(name))

    def test_native_platform_conflicts_with_device_evidence(self):
        examples = (
            {"platform": "Android", "device_family": "Apple iPhone"},
            {"platform": "iOS", "device_type": "Android Phone"},
            {"platform": "Web", "os_name": "Android", "device_family": "Apple iPad"},
        )
        for event in examples:
            with self.subTest(event=event):
                self.assertEqual(classify_platform(event), "Unknown")

    def test_mobile_os_in_device_family_marks_browser_as_mobile_web(self):
        for device_family in ("iOS", "iPadOS"):
            with self.subTest(device_family=device_family):
                self.assertEqual(
                    classify_platform({
                        "platform": "Web", "os_name": "Safari", "device_family": device_family,
                    }),
                    "Mobile Web",
                )


class InventoryTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "inventory.sqlite3"

    def collect(self, events):
        return collect(
            self.path, events, project="test", start=START, end=END, source="fixture"
        )

    def rows(self, query):
        with closing(sqlite3.connect(self.path)) as conn:
            return conn.execute(query).fetchall()

    def test_filters_by_event_time_and_preserves_name_and_time_boundaries(self):
        def dated_event(event_time, event_type="OrderPlaced"):
            return {"event_type": event_type, "event_time": event_time, "platform": "iOS"}

        export_id = self.collect(iter((
            dated_event("2026-09-01 02:51:00.001"),
            dated_event("2026-09-01T04:00:00+04:00"),
            dated_event("2026-09-01T05:30:00Z", "orderPlaced"),
            dated_event("2026-08-31T23:59:59.999999Z"),
            dated_event("2026-09-02T00:00:00Z"),
            dated_event("2026-09-01 02:51:00"),
        )))
        self.assertEqual(self.rows("SELECT id, project, source, status, event_count FROM exports"),
                         [(export_id, "test", "fixture", "completed", 4)])
        self.assertEqual(
            self.rows("SELECT event_name, platform, count, first_seen, last_seen FROM events ORDER BY event_name"),
            [
                ("OrderPlaced", "iOS", 3, "2026-09-01T00:00:00.000000+00:00", "2026-09-01T02:51:00.001000+00:00"),
                ("orderPlaced", "iOS", 1, "2026-09-01T05:30:00.000000+00:00", "2026-09-01T05:30:00.000000+00:00"),
            ],
        )

    def test_aggregates_inventory_fields_without_storing_properties_or_identifiers(self):
        event = {
            "event_type": "CheckoutOpened",
            "event_time": "2026-09-01 00:01:00",
            "platform": "Web",
            "os_name": "iOS",
            "device_family": "Apple iPhone",
            "device_type": "Apple iPhone 15",
            "library": "amplitude-ts/2.0.0",
            "version_name": "1.2.3",
            "user_id": "pii_user_124",
            "device_id": "pii_device_124",
            "user_properties": {"ignored": "pii_userprop_124"},
            "event_properties": {
                "status": "pii_string_124",
                "active": True,
                "optional": None,
                "nested": {"ignored_key": "pii_nested_124"},
                "list": ["pii_list_124"],
                "quantity": 3,
            },
        }
        self.collect([event, dict(event, event_properties={"status": 3.2})])
        self.assertEqual(self.rows(
            "SELECT property_name, property_type, count FROM event_properties ORDER BY property_name, property_type"
        ), [
            ("active", "boolean", 1),
            ("list", "array", 1),
            ("nested", "object", 1),
            ("optional", "null", 1),
            ("quantity", "number", 1),
            ("status", "number", 1),
            ("status", "string", 1),
        ])
        self.assertEqual(self.rows("SELECT platform, app_version, count FROM event_versions"),
                         [("Mobile Web", "1.2.3", 2)])
        self.assertEqual(self.rows(
            """
            SELECT platform, raw_platform, os_name, device_family, device_type, library, count
            FROM platform_signals
            """
        ), [("Mobile Web", "Web", "iOS", "Apple iPhone", "Apple iPhone 15", "amplitude-ts/2.0.0", 2)])
        self.assertNotIn(b"pii_", self.path.read_bytes())

    def test_missing_app_versions_still_count_toward_version_totals(self):
        event = {"event_type": "PageViewed", "event_time": "2026-09-01 03:00:00"}
        self.collect([event, dict(event, version_name=" "), dict(event, version_name="2.0")])
        self.assertEqual(
            self.rows("SELECT app_version, count FROM event_versions ORDER BY app_version"),
            [("", 2), ("2.0", 1)],
        )

    def test_failed_stream_rolls_back_aggregate_tables_and_rerun_is_independent(self):
        event = {
            "event_type": "PageViewed",
            "event_time": "2026-09-01 00:01:00",
            "event_properties": {"page": "example"},
            "version_name": "2.0",
        }

        def broken():
            yield event
            raise RuntimeError("interrupted export")

        first_id = self.collect([event])
        with self.assertRaises(RuntimeError):
            self.collect(broken())
        last_id = self.collect([event])
        self.assertEqual(
            self.rows("SELECT status, event_count FROM exports ORDER BY id"),
            [("completed", 1), ("failed", 0), ("completed", 1)],
        )
        for table in ("events", "event_properties", "event_versions", "platform_signals"):
            self.assertEqual(self.rows(f"SELECT export_id, count FROM {table} ORDER BY export_id"),
                             [(first_id, 1), (last_id, 1)])

    def test_rejects_malformed_event_time(self):
        with self.assertRaises(ValueError):
            self.collect([{"event_type": "PageViewed", "event_time": "2026-09-01"}])
        self.assertEqual(self.rows("SELECT status, event_count FROM exports"), [("failed", 0)])

    def test_empty_export_is_completed(self):
        self.collect([])
        self.assertEqual(self.rows("SELECT status, event_count FROM exports"), [("completed", 0)])
