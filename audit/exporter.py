"""Read raw Amplitude events from ZIP archives or the Export API."""

import base64
import gzip
import json
import logging
import shutil
import tempfile
import time
import zlib
from collections.abc import Iterable, Iterator
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zipfile import BadZipFile, ZipFile

LOG = logging.getLogger(__name__)
UTC = timezone.utc
HOUR = timedelta(hours=1)
ENDPOINTS = {
    "us": "https://amplitude.com/api/2/export",
    "eu": "https://analytics.eu.amplitude.com/api/2/export",
}
RETRYABLE_STATUS = {429, 500, 502, 503, 504}
ATTEMPTS = 6


class ExportError(RuntimeError):
    """Export failure with a message suitable for CLI output."""


def _floor_hour(value: datetime) -> datetime:
    return value.replace(minute=0, second=0, microsecond=0)


def export_windows(
    start: datetime,
    end: datetime,
    late_arrival_hours: int,
    window_hours: int,
    *,
    now: datetime | None = None,
) -> Iterator[tuple[datetime, datetime]]:
    """Validate the event range and return half-open UTC upload windows."""
    if start.utcoffset() is None or end.utcoffset() is None:
        raise ExportError("Границы периода должны включать часовой пояс.")
    if not 1 <= window_hours <= 24:
        raise ExportError("--window-hours должен быть от 1 до 24.")
    if late_arrival_hours < 0:
        raise ExportError("--late-arrival-hours должен быть неотрицательным.")
    try:
        start, end = start.astimezone(UTC), end.astimezone(UTC)
        if start >= end:
            raise ExportError("--from должен быть раньше --to.")
        upload_start = _floor_hour(start)
        padded_end = end + timedelta(hours=late_arrival_hours)
        upload_end = _floor_hour(padded_end)
        if upload_end < padded_end:
            upload_end += HOUR
    except OverflowError:
        raise ExportError("Период экспорта выходит за допустимые границы дат.") from None
    latest_available = _floor_hour((now or datetime.now(UTC)).astimezone(UTC) - 2 * HOUR)
    if upload_end > latest_available:
        raise ExportError(
            "Последние часы экспорта ещё недоступны. Уменьшите период или "
            "--late-arrival-hours либо дождитесь данных."
        )

    def windows():
        current = upload_start
        while current < upload_end:
            window_end = current + min(window_hours * HOUR, upload_end - current)
            yield current, window_end
            current = window_end

    return windows()


def _reject_json_constant(_: str):
    raise ValueError("JSON numbers must be finite")


def _archive_events(path: Path, archive_index: int) -> Iterator[dict]:
    try:
        with ZipFile(path) as archive:
            for member_index, entry in enumerate(archive.infolist(), 1):
                if entry.is_dir():
                    continue
                with archive.open(entry) as member:
                    stream = gzip.GzipFile(fileobj=member) if entry.filename.lower().endswith(".gz") else member
                    with stream:
                        for line_number, line in enumerate(stream, 1):
                            if not line.strip():
                                continue
                            try:
                                raw = json.loads(line, parse_constant=_reject_json_constant)
                            except (ValueError, RecursionError):
                                raw = None
                            if not isinstance(raw, dict):
                                raise ExportError(
                                    f"Ожидался JSON-объект. Архив {archive_index}, "
                                    f"файл {member_index}, строка {line_number}."
                                )
                            yield raw
    except ExportError:
        raise
    except (OSError, EOFError, BadZipFile, RuntimeError, NotImplementedError, ValueError, zlib.error):
        raise ExportError(f"Архив {archive_index} недоступен или повреждён.") from None


def archive_events(paths: Iterable[Path]) -> Iterator[dict]:
    """Stream plain and gzipped JSONL members without extracting ZIP entries."""
    for index, path in enumerate(paths, 1):
        LOG.info("Чтение архива %d", index)
        yield from _archive_events(path, index)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _retry_delay(attempt: int, header: str | None) -> float:
    fallback = min(5 * 2 ** attempt, 60)
    if not header:
        return fallback
    try:
        seconds = int(header)
    except ValueError:
        try:
            retry_at = parsedate_to_datetime(header)
        except (ValueError, TypeError, OverflowError):
            return fallback
        if retry_at.tzinfo is None:
            return fallback
        seconds = (retry_at - datetime.now(UTC)).total_seconds()
    return min(max(seconds, fallback), 120)


def _download(opener, request: Request, path: Path) -> bool:
    for attempt in range(ATTEMPTS):
        retry_after = None
        try:
            with opener.open(request, timeout=120) as response, path.open("wb") as target:
                shutil.copyfileobj(response, target, length=1024 * 1024)
                remaining = getattr(response, "length", None)
                if remaining is not None and remaining > 0:
                    raise HTTPException
            return True
        except HTTPError as error:
            status = error.code
            if error.headers is not None:
                retry_after = error.headers.get("Retry-After")
            error.close()
            if status == 404:
                return False
            if status not in RETRYABLE_STATUS or attempt == ATTEMPTS - 1:
                raise ExportError(f"Amplitude Export API вернул HTTP {status}.") from None
            reason = f"HTTP {status}"
        except (URLError, TimeoutError, ConnectionError, HTTPException):
            if attempt == ATTEMPTS - 1:
                raise ExportError("Не удалось скачать экспорт Amplitude после нескольких попыток.") from None
            reason = "сетевая ошибка"
        delay = _retry_delay(attempt, retry_after)
        LOG.warning("%s. Повтор через %g сек.", reason, delay)
        time.sleep(delay)
    raise AssertionError("The final failed attempt must raise")


def api_events(
    windows: Iterable[tuple[datetime, datetime]],
    *,
    region: str,
    api_key: str,
    secret_key: str,
) -> Iterator[dict]:
    """Download only one window ahead of parsing, then delete its archive."""
    authorization = base64.b64encode(f"{api_key}:{secret_key}".encode()).decode("ascii")
    opener = build_opener(NoRedirect())
    for index, (start, end) in enumerate(windows, 1):
        last_hour = end - HOUR
        LOG.info("Окно выгрузки %d: %s — %s UTC (включительно)", index, start, last_hour)
        query = urlencode({"start": start.strftime("%Y%m%dT%H"), "end": last_hour.strftime("%Y%m%dT%H")})
        request = Request(f"{ENDPOINTS[region]}?{query}", headers={"Authorization": f"Basic {authorization}"})
        with tempfile.TemporaryDirectory(prefix="amplitude-audit-") as directory:
            path = Path(directory) / "export.zip"
            if _download(opener, request, path):
                yield from _archive_events(path, index)
            else:
                LOG.info("Нет данных для окна %d (HTTP 404)", index)
