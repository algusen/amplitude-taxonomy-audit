"""Aggregate Amplitude Export API records into a local SQLite inventory."""

import re
import sqlite3
from collections.abc import Iterable
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path


PLATFORMS = ("Web", "Mobile Web", "iOS", "Android", "Unknown")

_PASCAL_CASE = re.compile(r"[A-Z][A-Za-z0-9]*")
_IOS_SIGNAL = re.compile(r"\b(?:ios|ipados|iphone|ipad|ipod)\b")
_ANDROID_SIGNAL = re.compile(r"\bandroid\b")
_DESKTOP_OS = re.compile(
    r"^(?:windows(?!\s+(?:mobile|phone)\b)|macos|mac os(?: x)?|os x|linux|chrome os|chromeos)(?:\s|$)"
)
_MOBILE_DEVICE = re.compile(r"\b(?:mobile|phone|smartphone|tablet)\b")
_DESKTOP_DEVICE = re.compile(r"\b(?:macintosh|macbook|imac|desktop|laptop)\b")
_PROPERTY_TYPES = {
    type(None): "null",
    bool: "boolean",
    int: "number",
    float: "number",
    str: "string",
    list: "array",
    dict: "object",
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS exports (
    id INTEGER PRIMARY KEY,
    project TEXT NOT NULL,
    start_utc TEXT NOT NULL,
    end_utc TEXT NOT NULL,
    source TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('completed', 'failed')),
    event_count INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    export_id INTEGER NOT NULL REFERENCES exports(id),
    event_name TEXT NOT NULL,
    platform TEXT NOT NULL,
    count INTEGER NOT NULL,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    PRIMARY KEY (export_id, event_name, platform)
);
CREATE TABLE IF NOT EXISTS event_properties (
    export_id INTEGER NOT NULL,
    event_name TEXT NOT NULL,
    platform TEXT NOT NULL,
    property_name TEXT NOT NULL,
    property_type TEXT NOT NULL,
    count INTEGER NOT NULL,
    PRIMARY KEY (export_id, event_name, platform, property_name, property_type),
    FOREIGN KEY (export_id, event_name, platform)
        REFERENCES events(export_id, event_name, platform)
);
CREATE TABLE IF NOT EXISTS event_versions (
    export_id INTEGER NOT NULL,
    event_name TEXT NOT NULL,
    platform TEXT NOT NULL,
    app_version TEXT NOT NULL,
    count INTEGER NOT NULL,
    PRIMARY KEY (export_id, event_name, platform, app_version),
    FOREIGN KEY (export_id, event_name, platform)
        REFERENCES events(export_id, event_name, platform)
);
CREATE TABLE IF NOT EXISTS platform_signals (
    export_id INTEGER NOT NULL REFERENCES exports(id),
    platform TEXT NOT NULL,
    raw_platform TEXT NOT NULL,
    os_name TEXT NOT NULL,
    device_family TEXT NOT NULL,
    device_type TEXT NOT NULL,
    library TEXT NOT NULL,
    count INTEGER NOT NULL,
    PRIMARY KEY (export_id, platform, raw_platform, os_name, device_family, device_type, library)
);
"""

_COUNT_EVENT = """
INSERT INTO events (export_id, event_name, platform, count, first_seen, last_seen)
VALUES (?, ?, ?, 1, ?, ?)
ON CONFLICT (export_id, event_name, platform) DO UPDATE SET
    count = events.count + 1,
    first_seen = min(events.first_seen, excluded.first_seen),
    last_seen = max(events.last_seen, excluded.last_seen)
"""
_COUNT_PROPERTY = """
INSERT INTO event_properties
    (export_id, event_name, platform, property_name, property_type, count)
VALUES (?, ?, ?, ?, ?, 1)
ON CONFLICT (export_id, event_name, platform, property_name, property_type)
DO UPDATE SET count = event_properties.count + 1
"""
_COUNT_VERSION = """
INSERT INTO event_versions (export_id, event_name, platform, app_version, count)
VALUES (?, ?, ?, ?, 1)
ON CONFLICT (export_id, event_name, platform, app_version)
DO UPDATE SET count = event_versions.count + 1
"""
_COUNT_SIGNALS = """
INSERT INTO platform_signals
    (export_id, platform, raw_platform, os_name, device_family, device_type, library, count)
VALUES (?, ?, ?, ?, ?, ?, ?, 1)
ON CONFLICT (export_id, platform, raw_platform, os_name, device_family, device_type, library)
DO UPDATE SET count = platform_signals.count + 1
"""


def is_pascal_case(name: str) -> bool:
    """Return whether the exact name follows the ASCII PascalCase convention."""
    return _PASCAL_CASE.fullmatch(name) is not None


def _text_metadata(event: dict, key: str) -> str:
    value = event.get(key)
    return value if isinstance(value, str) else ""


def classify_platform(event: dict) -> str:
    """Classify native events and distinguish mobile from desktop browser events."""
    platform = _text_metadata(event, "platform").strip().casefold()
    os_name = _text_metadata(event, "os_name").strip().casefold()
    devices = tuple(
        _text_metadata(event, field).strip().casefold()
        for field in ("device_family", "device_type")
    )
    os_and_devices = (os_name, *devices)
    signals = " ".join(os_and_devices)
    ios = bool(_IOS_SIGNAL.search(signals))
    android = bool(_ANDROID_SIGNAL.search(signals))
    desktop = (
        any(_DESKTOP_OS.match(signal) for signal in os_and_devices)
        or bool(_DESKTOP_DEVICE.search(" ".join(devices)))
    )
    mobile = ios or android or bool(_MOBILE_DEVICE.search(signals))
    if (ios and android) or (desktop and mobile):
        return "Unknown"
    if platform == "ios" and not (android or desktop):
        return "iOS"
    if platform == "android" and not (ios or desktop):
        return "Android"
    if platform == "mobile web" and not desktop:
        return "Mobile Web"
    if platform == "web":
        if mobile:
            return "Mobile Web"
        if desktop:
            return "Web"
    return "Unknown"


def _event_time(event: dict) -> datetime:
    value = event.get("event_time")
    if not isinstance(value, str) or value[10:11] not in ("T", " "):
        raise ValueError("Expected an Amplitude event_time timestamp")
    # Python 3.10 does not accept a trailing Z in fromisoformat.
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError("Expected an Amplitude event_time timestamp") from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _iso_utc(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _count_event(
    conn: sqlite3.Connection, export_id: int, event: dict, event_time: datetime
) -> None:
    event_name = event.get("event_type")
    if not isinstance(event_name, str) or not event_name:
        raise ValueError("Expected a non-empty Amplitude event_type")
    platform = classify_platform(event)
    key = (export_id, event_name, platform)
    timestamp = _iso_utc(event_time)
    conn.execute(_COUNT_EVENT, (*key, timestamp, timestamp))

    properties = event.get("event_properties")
    if properties is not None:
        if not isinstance(properties, dict):
            raise ValueError("Expected an object for Amplitude event_properties")
        conn.executemany(
            _COUNT_PROPERTY,
            ((*key, name, _PROPERTY_TYPES[type(value)]) for name, value in properties.items()),
        )

    app_version = _text_metadata(event, "version_name")
    conn.execute(_COUNT_VERSION, (*key, app_version if app_version.strip() else ""))
    signals = tuple(
        _text_metadata(event, field)
        for field in ("platform", "os_name", "device_family", "device_type", "library")
    )
    conn.execute(_COUNT_SIGNALS, (export_id, platform, *signals))


def collect(
    db_path: Path,
    events: Iterable[dict],
    *,
    project: str,
    start: datetime,
    end: datetime,
    source: str,
) -> int:
    """Record an export for the half-open event-time interval [start, end).

    If the stream fails, keep the export record with failed status and discard
    its aggregates before re-raising the error.
    """
    if start.utcoffset() is None or end.utcoffset() is None:
        raise ValueError("Export bounds must have time zones")
    start = start.astimezone(timezone.utc)
    end = end.astimezone(timezone.utc)
    if start >= end:
        raise ValueError("Export start must precede export end")

    with closing(sqlite3.connect(db_path, timeout=60)) as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.executescript(_SCHEMA)
        with conn:
            export_id = conn.execute(
                """
                INSERT INTO exports (project, start_utc, end_utc, source, status, event_count, created_at)
                VALUES (?, ?, ?, ?, 'failed', 0, ?)
                """,
                (project, _iso_utc(start), _iso_utc(end), source, _iso_utc(datetime.now(timezone.utc))),
            ).lastrowid
            conn.execute("SAVEPOINT aggregate")
            try:
                count = 0
                for event in events:
                    event_time = _event_time(event)
                    if start <= event_time < end:
                        _count_event(conn, export_id, event, event_time)
                        count += 1
                conn.execute(
                    "UPDATE exports SET status = 'completed', event_count = ? WHERE id = ?",
                    (count, export_id),
                )
            except BaseException:
                conn.execute("ROLLBACK TO aggregate")
                conn.commit()
                raise
            conn.execute("RELEASE aggregate")
        return export_id
