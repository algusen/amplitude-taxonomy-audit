"""Создать ZIP с синтетическими событиями Amplitude для примера аудита."""

import argparse
import gzip
import io
import json
from pathlib import Path
from zipfile import ZipFile, ZipInfo


def synthetic_events():
    devices = {
        "ios": ("iOS", "iOS", "Apple iPhone"),
        "android": ("Android", "Android", "Google Pixel"),
        "web": ("Web", "Chrome", "Windows"),
        "mobile_web": ("Web", "Mobile Safari", "Apple iPhone"),
        "unknown": (None, None, None),
    }
    cases = [
        ("2026-11-30T23:59:59Z", "DemoBeforePeriod", "ios", "1.1.0", {}),
        ("2026-12-01T00:00:00Z", "SignInOpened", "ios", "1.0.0", {"entry": "home", "elapsed_ms": 8}),
        ("2026-12-01T00:00:01Z", "SignInOpened", "ios", "1.0.0", {"entry": "home", "elapsed_ms": None}),
        ("2026-12-01T12:00:00Z", "SignInOpened", "android", "1.8.2", {"entry": "direct", "elapsed_ms": 13}),
        ("2026-12-02T03:00:00Z", "SignInOpened", "ios", "1.1.0", {"entry": "search", "elapsed_ms": 22.5}),
        ("2026-12-02T03:01:00Z", "SignInOpened", "ios", "1.1.0", {"entry": "search"}),
        ("2026-12-02T04:00:00Z", "SignInOpened", "android", "1.9.0", {"entry": "home", "elapsed_ms": 21}),
        ("2026-12-03T08:00:00Z", "SignInOpened", "web", "2026.12", {"card": "sample", "visible": True}),
        ("2026-12-03T08:01:00Z", "SignInOpened", "mobile_web", "2026.12", {"card": "sample", "visible": False}),
        ("2026-12-03T08:05:00Z", "signInOpened", "android", "1.9.0", {"entry": "home"}),
        ("2026-12-04T09:00:00Z", "sign_in_opened", "web", "2026.12", {"tags": ["sample"], "entry": {"first": True}}),
        ("2026-12-05T05:30:00Z", "DemoUnclassified", "unknown", None, {}),
        ("2026-12-06T15:00:00Z", "SignInButtonClicked", "ios", "1.0.0", {"button": "sample"}),
        ("2026-12-07T23:59:59Z", "SignInSubmitted", "ios", "1.1.0", {"automatic": True}),
        ("2026-12-08T00:00:00Z", "DemoAfterPeriod", "ios", "1.1.0", {}),
    ]
    for index, (timestamp, event_type, device, version, properties) in enumerate(cases, 1):
        platform, os_name, device_family = devices[device]
        yield {
            "app": 100000,
            "uuid": f"00000000-0000-4000-8000-{index:012d}",
            "event_type": event_type,
            "event_time": timestamp,
            "server_upload_time": timestamp,
            "platform": platform,
            "os_name": os_name,
            "device_family": device_family,
            "version_name": version,
            "event_properties": properties,
            "user_properties": {"example_flag": True},
        }


def write_demo(output: Path) -> None:
    compressed = io.BytesIO()
    with gzip.GzipFile(fileobj=compressed, mode="wb", mtime=0) as data:
        for event in synthetic_events():
            data.write((json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8"))
    output.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(output, mode="x") as archive:
        archive.writestr(ZipInfo("synthetic-demo/events.json.gz"), compressed.getvalue())


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("data/demo.zip"), help="путь к новому ZIP (data/demo.zip)")
    args = parser.parse_args()
    try:
        write_demo(args.output)
    except FileExistsError:
        parser.exit(1, "Файл уже существует. Укажите другой путь через --output.\n")
    except OSError:
        parser.exit(1, "Не удалось записать ZIP. Проверьте путь и права записи.\n")
    print(f"Синтетический архив создан: {args.output}")


if __name__ == "__main__":
    main()
