"""Append read-only source captures to the local taxonomy staging database."""

import argparse
import hashlib
import json
import re
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path


CREATE_SNAPSHOTS = """
CREATE TABLE IF NOT EXISTS staging_snapshots (
    id INTEGER PRIMARY KEY,
    source_id TEXT NOT NULL,
    sheet_id INTEGER NOT NULL,
    sheet_title TEXT NOT NULL,
    flow TEXT NOT NULL,
    captured_at TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    row_count INTEGER NOT NULL
)
"""
CREATE_ROWS = """
CREATE TABLE IF NOT EXISTS staging_rows (
    snapshot_id INTEGER NOT NULL REFERENCES staging_snapshots(id),
    row_number INTEGER NOT NULL,
    event_name TEXT NOT NULL,
    row_json TEXT NOT NULL,
    PRIMARY KEY (snapshot_id, row_number)
)
"""
INVENTORY_TABLES = {"exports", "events", "event_properties", "event_versions", "platform_signals"}
UTC_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)"
)


def _json_text(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("JSON object has duplicate keys")
        result[key] = value
    return result


def _captured_at(value):
    if isinstance(value, str) and UTC_TIMESTAMP.fullmatch(value):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            pass
    raise ValueError("captured_at must be an ISO 8601 UTC timestamp")


def _load_capture(path):
    try:
        capture = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_keys)
        if not isinstance(capture, dict):
            raise ValueError("expected a JSON object")
        for field in ("source_id", "sheet_title", "flow"):
            if not isinstance(capture.get(field), str) or not capture[field].strip():
                raise ValueError(f"{field} must be a non-empty string")
        sheet_id = capture.get("sheet_id")
        if type(sheet_id) is not int or not 0 <= sheet_id < 2**63:
            raise ValueError("sheet_id must be a non-negative SQLite integer")
        _captured_at(capture.get("captured_at"))
        if not isinstance(capture.get("rows"), list):
            raise ValueError("rows must be an array")

        rows = []
        row_numbers = set()
        for index, row in enumerate(capture["rows"]):
            if not isinstance(row, dict):
                raise ValueError(f"rows[{index}] must be an object")
            number = row.get("row")
            if type(number) is not int or not 0 < number < 2**63 or number in row_numbers:
                raise ValueError(f"rows[{index}].row must be a unique positive SQLite integer")
            event_name = row.get("event_name")
            if not isinstance(event_name, str):
                raise ValueError(f"rows[{index}].event_name must be a string")
            if not isinstance(row.get("cells"), dict):
                raise ValueError(f"rows[{index}].cells must be an object")
            flags, statuses = row.get("flags"), row.get("statuses")
            if not isinstance(flags, list) or not all(isinstance(flag, str) for flag in flags):
                raise ValueError(f"rows[{index}].flags must be an array of strings")
            if not isinstance(statuses, dict) or not all(
                status is None or type(status) is bool for status in statuses.values()
            ):
                raise ValueError(f"rows[{index}].statuses must map columns to booleans or null")
            row_numbers.add(number)
            rows.append((number, event_name, _json_text(row)))
        content = {key: value for key, value in capture.items() if key != "captured_at"}
        content_hash = hashlib.sha256(_json_text(content).encode("ascii")).hexdigest()
    except (OSError, ValueError) as error:
        raise ValueError(f"{path}: {error}") from error
    return capture, content_hash, rows


def _append_snapshot(database, capture, content_hash, rows):
    latest = database.execute(
        """SELECT id, captured_at, content_hash FROM staging_snapshots
           WHERE source_id = ? AND flow = ? ORDER BY id DESC LIMIT 1""",
        (capture["source_id"], capture["flow"]),
    ).fetchone()
    if latest is not None:
        snapshot_id, captured_at, previous_hash = latest
        if previous_hash == content_hash:
            return snapshot_id, len(rows), False
        if _captured_at(capture["captured_at"]) <= _captured_at(captured_at):
            raise ValueError("conflicting captured_at must be later than the latest snapshot")
    cursor = database.execute(
        """INSERT INTO staging_snapshots
           (source_id, sheet_id, sheet_title, flow, captured_at, content_hash, row_count)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (
            capture["source_id"], capture["sheet_id"], capture["sheet_title"], capture["flow"],
            capture["captured_at"], content_hash, len(rows),
        ),
    )
    snapshot_id = cursor.lastrowid
    database.executemany(
        """INSERT INTO staging_rows (snapshot_id, row_number, event_name, row_json)
           VALUES (?, ?, ?, ?)""",
        ((snapshot_id, *row) for row in rows),
    )
    return snapshot_id, len(rows), True


def _stage(database_path, input_paths):
    database_path = database_path.resolve()
    outputs = [
        database_path.with_name(database_path.name + suffix)
        for suffix in ("", "-journal", "-wal", "-shm")
    ]
    for source in input_paths:
        for output in outputs:
            if source.resolve() == output.resolve() or (output.exists() and source.samefile(output)):
                raise ValueError("an input file overlaps the database or a SQLite sidecar")
    captures = [(path, _load_capture(path)) for path in input_paths]
    database_path.parent.mkdir(parents=True, exist_ok=True)
    results = []
    with closing(sqlite3.connect(database_path)) as database, database:
        database.execute("PRAGMA foreign_keys = ON")
        database.execute("BEGIN IMMEDIATE")
        tables = {
            name for (name,) in database.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        if tables & INVENTORY_TABLES:
            raise ValueError("select a staging database separate from the inventory database")
        database.execute(CREATE_SNAPSHOTS)
        database.execute(CREATE_ROWS)
        database.execute(
            "CREATE INDEX IF NOT EXISTS staging_stream ON staging_snapshots (source_id, flow, id)"
        )
        for path, capture in captures:
            try:
                results.append(_append_snapshot(database, *capture))
            except ValueError as error:
                raise ValueError(f"{path}: {error}") from error
    return results


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True, help="Local staging SQLite database")
    parser.add_argument("--input", type=Path, action="append", required=True, help="Read-only capture JSON")
    args = parser.parse_args(argv)
    try:
        results = _stage(args.db, args.input)
    except (OSError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f"staging: {error}\n")
    for snapshot_id, rows, inserted in results:
        status = "inserted" if inserted else "unchanged"
        print(f"snapshot_id={snapshot_id} rows={rows} {status}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
