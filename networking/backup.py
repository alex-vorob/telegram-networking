"""Daily local backups and offline restore into a fresh directory."""
from contextlib import closing
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile
import time
from datetime import date, datetime, timezone

from .store import Store


def copy_database(source, target):
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as db:
        snapshot(db, target)


def snapshot(connection, target):
    target = Path(target)
    fd, name = tempfile.mkstemp(dir=target.parent, prefix=".snapshot-")
    os.close(fd)
    try:
        dest = sqlite3.connect(name)
        try:
            connection.backup(dest)
            # A restored archive must not send replies from a past polling session.
            if dest.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='telegram_outbox'").fetchone():
                dest.execute("PRAGMA secure_delete=ON")
                with dest:
                    dest.execute("DELETE FROM telegram_outbox")
        finally:
            dest.close()
        os.replace(name, target)
    finally:
        Path(name).unlink(missing_ok=True)


def write_json(path, data):
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf-8") as f:
        name = f.name
        try:
            json.dump(data, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            Path(name).unlink(missing_ok=True)
            raise
    os.replace(name, path)


def daily(store, root, sheets=None, now=None):
    """Keep an offline database backup until a complete database/Sheets pair is published."""
    now = time.time() if now is None else now
    today = datetime.fromtimestamp(now, timezone.utc).date()
    root = Path(root)
    directory = root / today.isoformat()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    for child in root.iterdir():
        if child.is_symlink() or not child.is_dir() or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", child.name):
            continue
        if (today - date.fromisoformat(child.name)).days >= 30:
            shutil.rmtree(child)
    complete = directory / "complete"
    if complete.is_dir():
        return directory
    offline = directory / "contacts.sqlite"
    if not offline.exists():
        snapshot(store.db, offline)
    if sheets is not None:
        # Publish both files in one rename. A failed request or interrupted write leaves
        # the offline snapshot usable and the next attempt will take a fresh database copy.
        with tempfile.TemporaryDirectory(prefix=".generation-", dir=directory) as staging:
            generation = Path(staging)
            database = generation / "contacts.sqlite"
            notes = sheets.manual_snapshot()
            snapshot(store.db, database)
            with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                meeting_ids = {row[0] for row in db.execute("SELECT id FROM meetings")}
            if not notes.keys() <= meeting_ids:
                raise ValueError("Состав встреч изменился. Согласованный снимок будет повторён.")
            write_json(generation / "manual.json", notes)
            generation.rename(complete)
    return directory


def restore_copy(directory, ledger, destination, *, now=None):
    """Replay the *current* deletion ledger before exposing restored data or notes."""
    directory, ledger, destination = map(lambda p: Path(p).resolve(), (directory, ledger, destination))
    complete = directory / "complete"
    source = complete if complete.is_dir() else directory
    if not ledger.is_file() or not (source / "contacts.sqlite").is_file():
        raise ValueError("Нужны снимок contacts.sqlite и актуальный журнал .deletions")
    if source == complete and not (source / "manual.json").is_file():
        raise ValueError("Повреждён полный снимок: отсутствует manual.json")
    today = datetime.fromtimestamp(time.time() if now is None else now, timezone.utc).date()
    age = (today - date.fromisoformat(directory.name)).days
    if not 0 <= age < 30:
        raise ValueError("Снимок вне срока хранения")
    destination.mkdir(mode=0o700, exist_ok=False)
    try:
        copy_database(source / "contacts.sqlite", destination / "contacts.sqlite")
        copy_database(ledger, destination / "contacts.sqlite.deletions")
        restored = Store(destination / "contacts.sqlite")
        try:
            manual = source / "manual.json"
            notes = None
            if manual.exists():
                notes = json.loads(manual.read_text(encoding="utf-8"))
                if not isinstance(notes, dict):
                    raise ValueError("Повреждён manual.json: ожидались заметки по ID встреч")
                # Store has replayed the current deletion ledger. Validate before expiry
                # can remove either a meeting or its old deletion record.
                known = {row[0] for row in restored.db.execute(
                    "SELECT id FROM meetings UNION SELECT id FROM applied_deletions"
                )}
                missing = len(notes.keys() - known)
                if missing:
                    raise ValueError(
                        f"В снимке есть заметки без соответствующей встречи ({missing}). "
                        "Выберите согласованную копию contacts.sqlite и manual.json."
                    )
            restored.expire(time.time() if now is None else now)
            if notes is not None:
                allowed = {row[0] for row in restored.db.execute("SELECT id FROM meetings")}
                write_json(destination / "manual.json",
                           {key: value for key, value in notes.items() if key in allowed})
        finally:
            restored.close()
    except BaseException:
        shutil.rmtree(destination)
        raise
    return destination
