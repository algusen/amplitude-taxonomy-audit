"""Check Markdown in the working tree or Git index, using only Python 3.9+."""
import datetime as dt
import posixpath
import re
import subprocess
import sys
import argparse
from pathlib import Path
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--staged", action="store_true", help="проверить индекс Git")
STAGED = parser.parse_args().staged
LIMIT = {"AGENTS.md": 30, "README.md": 170, "docs/tasks.md": 150,
         "docs/organization.md": 80, "Plan.md": 100, "CHANGELOG.md": 100,
         "docs/decisions.md": 100, "docs/registry.md": 150, "docs/sources.md": 90}
STATES = {"План", "В работе", "Блок", "Проверка", "Готово", "Снято"}
LINK = re.compile(r"\[[^\]]*\]\(([^)]+)\)")
errors, seen = [], {}


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT).decode("utf-8")


def read(name):
    if STAGED:
        return git("show", ":" + name)
    return (ROOT / name).read_text(encoding="utf-8")


def task(line, where):
    fields = [s.strip() for s in line.strip("|").split("|")]
    if len(fields) != 7 or not all(fields):
        errors.append(f"{where} нужны семь заполненных полей")
        return
    key, priority, state, owner, date, action, evidence = fields
    if not re.fullmatch(r"[A-Z]+-\d+", key):
        errors.append(f"{where} неверный ID {key}")
    if key in seen:
        errors.append(f"{where} повтор {key} из {seen[key]}")
    seen[key] = where
    if state not in STATES or priority not in {"P0", "P1", "P2"}:
        errors.append(f"{where} проверьте статус и приоритет")
    closed = state in {"Готово", "Снято"}
    if closed and not LINK.search(evidence):
        errors.append(f"{where} нужна ссылка на результат или решение")
    try:
        stamp = dt.date.fromisoformat(date)
        if date != stamp.isoformat():
            raise ValueError
    except ValueError:
        errors.append(f"{where} неверная дата {date}")
        return
    age = (dt.datetime.now(dt.timezone.utc).date() - stamp).days
    if where.startswith("docs/tasks.md") and age > (60 if closed else 45):
        print(f"Ревизия {key} · {age} дней · {owner} · " +
              ("кандидат в архив" if closed else "проверить актуальность"))


args = ["ls-files", "-z", "--cached"]
if not STAGED:
    args.extend(["--others", "--exclude-standard"])
files = {p for p in git(*args).split("\0") if p and (STAGED or (ROOT / p).is_file())}
for path in sorted(files):
    if path.startswith(("data/", "reports/")) or path.endswith((".sqlite", ".sqlite3", ".db", ".jsonl", ".gz", ".zip")):
        errors.append(f"Локальный артефакт в Git: {path}")
for missing in set(LIMIT) - files:
    errors.append(f"Нет обязательного файла {missing}")

docs = sorted(p for p in files if p.endswith(".md"))
for name in docs:
    lines = read(name).splitlines()
    if len(lines) > LIMIT.get(name, 120):
        print(f"Ревизия {name} · {len(lines)} строк")
    if name == "CHANGELOG.md" and lines.count("## Unreleased") != 1:
        errors.append("CHANGELOG.md требует одну секцию ## Unreleased")
    registry = name == "docs/tasks.md" or name.startswith("docs/archive/")
    for number, line in enumerate(lines, 1):
        where = f"{name}:{number}"
        if re.match(r"^(<{7}|>{7}|={7})(?:\s|$)", line):
            errors.append(f"{where} маркер конфликта")
        if registry and line.startswith("|") and not line.startswith(("| ID |", "|---")):
            task(line, where)
        for link in LINK.findall(line):
            url = urlsplit(link.strip("<>"))
            if url.scheme or url.netloc or not url.path:
                continue
            path = posixpath.normpath(posixpath.join(posixpath.dirname(name), unquote(url.path)))
            if path not in files:
                errors.append(f"{where} нет файла {path}")

if not seen:
    errors.append("Пустой реестр задач")
for error in errors:
    print("Ошибка:", error, file=sys.stderr)
print(f"Документов {len(docs)}, задач {len(seen)}, ошибок {len(errors)}")
sys.exit(int(bool(errors)))
