"""SQLite state for the owner's private networking notebook."""

from datetime import date as calendar_date, datetime, timezone
import hashlib
from pathlib import Path
import secrets
import sqlite3
import time
import uuid


class Connection(sqlite3.Connection):
    """Allow a Telegram offset and several Store operations to commit together."""

    depth = 0

    def __enter__(self):
        self.execute(f"SAVEPOINT txn_{self.depth}")
        self.depth += 1
        return self

    def __exit__(self, exc_type, value, traceback):
        self.depth -= 1
        if exc_type is not None:
            self.execute(f"ROLLBACK TO txn_{self.depth}")
        self.execute(f"RELEASE txn_{self.depth}")
        return False


SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS events (
    code TEXT PRIMARY KEY, name TEXT NOT NULL, date TEXT NOT NULL, UNIQUE(name, date)
);
CREATE TABLE IF NOT EXISTS contacts (
    chat_id INTEGER PRIMARY KEY, name TEXT NOT NULL, username TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS meetings (
    id TEXT PRIMARY KEY, chat_id INTEGER NOT NULL REFERENCES contacts,
    event_code TEXT NOT NULL REFERENCES events, last_activity INTEGER NOT NULL,
    UNIQUE(chat_id, event_code)
);
CREATE TABLE IF NOT EXISTS cards (
    chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
    meeting_id TEXT NOT NULL REFERENCES meetings ON DELETE CASCADE,
    PRIMARY KEY(chat_id, message_id)
);
CREATE TABLE IF NOT EXISTS exchanges (
    chat_id INTEGER PRIMARY KEY, meeting_id TEXT NOT NULL REFERENCES meetings ON DELETE CASCADE,
    has_reply INTEGER NOT NULL, first_message_id INTEGER, opened_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS answers (
    seq INTEGER PRIMARY KEY, chat_id INTEGER NOT NULL, message_id INTEGER, request_id TEXT,
    meeting_id TEXT NOT NULL REFERENCES meetings ON DELETE CASCADE, ts INTEGER NOT NULL,
    text TEXT NOT NULL, UNIQUE(chat_id, message_id), UNIQUE(chat_id, request_id)
);
CREATE INDEX IF NOT EXISTS answers_meeting ON answers(meeting_id, ts);
CREATE INDEX IF NOT EXISTS cards_meeting ON cards(meeting_id);
CREATE TABLE IF NOT EXISTS sheet (
    id TEXT PRIMARY KEY, sheet_row INTEGER NOT NULL, synced INTEGER NOT NULL DEFAULT 0,
    revision INTEGER NOT NULL DEFAULT 1, op TEXT, target_id TEXT,
    queued_at INTEGER NOT NULL, error TEXT
);
CREATE TABLE IF NOT EXISTS telegram_outbox (
    id INTEGER PRIMARY KEY, update_id INTEGER NOT NULL, chat_id INTEGER, method TEXT NOT NULL,
    params TEXT NOT NULL, due REAL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS telegram_outbox_chat ON telegram_outbox(chat_id, id);
CREATE TABLE IF NOT EXISTS applied_deletions (id TEXT PRIMARY KEY);
CREATE INDEX IF NOT EXISTS sheet_pending ON sheet(queued_at, sheet_row) WHERE op IS NOT NULL;
CREATE INDEX IF NOT EXISTS sheet_rows ON sheet(sheet_row);
"""

MEETING = """
    SELECT m.*, e.name AS event_name, e.date, c.name, c.username, s.sheet_row, s.synced,
           COALESCE((SELECT group_concat(text, char(10)) FROM (
               SELECT text FROM answers WHERE meeting_id=m.id
               ORDER BY ts, COALESCE(message_id, 9223372036854775807), seq
           )), '') AS answer
    FROM meetings m JOIN events e ON m.event_code=e.code
    JOIN contacts c ON m.chat_id=c.chat_id JOIN sheet s ON s.id=m.id
"""


def _dict(row):
    return dict(row) if row is not None else None


class Store:
    def __init__(self, db_path):
        memory = str(db_path) == ":memory:"
        if not memory:
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(db_path, factory=Connection, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA secure_delete=ON")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        self.journal_path = ":memory:" if memory else str(db_path) + ".deletions"
        self.journal = sqlite3.connect(self.journal_path)
        self.journal.row_factory = sqlite3.Row
        self.journal.execute("PRAGMA synchronous=FULL")
        self.journal.executescript("""
            CREATE TABLE IF NOT EXISTS deleted (
                id TEXT PRIMARY KEY, sheet_row INTEGER NOT NULL,
                synced INTEGER NOT NULL, deleted_at INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS ignored (
                fingerprint BLOB PRIMARY KEY, id TEXT NOT NULL);
        """)
        self.replay_deletions()

    def close(self):
        self.db.close()
        self.journal.close()

    def get(self, key, default=None):
        row = self.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    def set(self, key, value):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)", (key, str(value)))

    def event(self, name, date):
        name = name.strip()
        date = calendar_date.fromisoformat(str(date)).isoformat()
        if not name:
            raise ValueError("Укажите название мероприятия")
        with self.db:
            self.db.execute("INSERT INTO events VALUES (?,?,?) ON CONFLICT(name,date) DO NOTHING",
                            (secrets.token_hex(6), name, date))
            return dict(self.db.execute("SELECT * FROM events WHERE name=? AND date=?",
                                        (name, date)).fetchone())

    def events(self):
        return [dict(row) for row in self.db.execute("SELECT * FROM events ORDER BY date DESC, name")]

    def event_by_code(self, code):
        return _dict(self.db.execute("SELECT * FROM events WHERE code=?", (code,)).fetchone())

    def meetings(self, chat_id=None):
        query = MEETING
        args = ()
        if chat_id is not None:
            query += " WHERE m.chat_id=?"
            args = (chat_id,)
        return [dict(row) for row in self.db.execute(query + " ORDER BY e.date DESC, m.id", args)]

    def meeting(self, id):
        return _dict(self.db.execute(MEETING + " WHERE m.id=?", (id,)).fetchone())

    def location(self, id):
        return _dict(self.db.execute("SELECT * FROM sheet WHERE id=?", (id,)).fetchone())

    def _queue(self, id, op="upsert", target=None):
        self.db.execute("""
            INSERT INTO sheet(id,sheet_row,op,target_id,queued_at)
            VALUES (?,(SELECT COALESCE(MAX(sheet_row),1)+1 FROM sheet),?,?,?)
            ON CONFLICT(id) DO UPDATE SET op=excluded.op, target_id=excluded.target_id,
                revision=sheet.revision+1, error=NULL,
                queued_at=CASE WHEN sheet.op IS NULL THEN excluded.queued_at ELSE sheet.queued_at END
        """, (id, op, target, int(time.time())))

    def _fingerprint(self, chat_id, message_id):
        return hashlib.sha256(f"card:{chat_id}:{message_id}".encode()).digest()

    def card(self, chat_id, name, username, event_code, message_id, ts):
        with self.db:
            if message_id is not None:
                old = self.db.execute("SELECT meeting_id FROM cards WHERE chat_id=? AND message_id=?",
                                      (chat_id, message_id)).fetchone()
                if old:
                    return old[0]
                tombstone = self.journal.execute("SELECT id FROM ignored WHERE fingerprint=?",
                                                 (self._fingerprint(chat_id, message_id),)).fetchone()
                if tombstone:
                    return None
            profile = self.db.execute("SELECT name, username FROM contacts WHERE chat_id=?",
                                      (chat_id,)).fetchone()
            if message_id is None and profile:
                name, username = profile
            name, username = name or "", username or ""
            self.db.execute("""
                INSERT INTO contacts VALUES (?,?,?) ON CONFLICT(chat_id) DO UPDATE SET
                    name=excluded.name, username=excluded.username
            """, (chat_id, name, username))
            if profile and tuple(profile) != (name, username):
                for other in self.db.execute("SELECT id FROM meetings WHERE chat_id=? AND event_code<>?",
                                             (chat_id, event_code)):
                    self._queue(other[0])
            old = self.db.execute("SELECT id FROM meetings WHERE chat_id=? AND event_code=?",
                                  (chat_id, event_code)).fetchone()
            id = old[0] if old else uuid.uuid4().hex
            self.db.execute("""
                INSERT INTO meetings VALUES (?,?,?,?) ON CONFLICT(id) DO UPDATE SET
                    last_activity=MAX(meetings.last_activity,excluded.last_activity)
            """, (id, chat_id, event_code, ts))
            if message_id is not None:
                self.db.execute("INSERT INTO cards VALUES (?,?,?)", (chat_id, message_id, id))
            if message_id is not None or not old:
                self.db.execute("INSERT OR REPLACE INTO exchanges VALUES (?,?,0,?,?)",
                                (chat_id, id, message_id, ts))
            self._queue(id)
            return id

    def incoming(self, chat_id, message_id, text, reply_id, ts):
        if not text:
            return None
        with self.db:
            if reply_id is not None:
                row = self.db.execute("SELECT meeting_id FROM cards WHERE chat_id=? AND message_id=?",
                                      (chat_id, reply_id)).fetchone()
            else:
                row = self.db.execute("""
                    SELECT meeting_id FROM exchanges WHERE chat_id=?
                        AND opened_at<=? AND (first_message_id IS NULL OR first_message_id<?)
                """, (chat_id, ts, message_id)).fetchone()
            if not row:
                return None
            id = row[0]
            result = self.db.execute("""
                INSERT INTO answers(chat_id, message_id, meeting_id, ts, text) VALUES (?,?,?,?,?)
                ON CONFLICT(chat_id,message_id) DO NOTHING
            """, (chat_id, message_id, id, ts, text))
            if result.rowcount:
                self.db.execute("UPDATE exchanges SET has_reply=1 WHERE chat_id=? AND meeting_id=?",
                                (chat_id, id))
                self._answer_changed(id, ts)
            return id

    def outgoing(self, chat_id):
        with self.db:
            self.db.execute("DELETE FROM exchanges WHERE chat_id=? AND has_reply=1", (chat_id,))

    def manual_answer(self, meeting_id, text, ts, request_id=None):
        with self.db:
            meeting = self.meeting(meeting_id)
            if not meeting or not text:
                return None
            result = self.db.execute("""
                INSERT INTO answers(chat_id,request_id,meeting_id,ts,text) VALUES (?,?,?,?,?)
                    ON CONFLICT(chat_id,request_id) DO NOTHING
            """, (meeting["chat_id"], request_id, meeting_id, ts, text))
            if result.rowcount:
                self._answer_changed(meeting_id, ts)
            return meeting_id

    def _answer_changed(self, id, ts):
        self.db.execute("UPDATE meetings SET last_activity=MAX(last_activity,?) WHERE id=?", (ts, id))
        self._queue(id)

    def correct(self, meeting_id, event_code):
        with self.db:
            meeting = self.meeting(meeting_id)
            if not meeting:
                raise KeyError(meeting_id)
            if not self.event_by_code(event_code):
                raise KeyError(event_code)
            if meeting["event_code"] == event_code:
                return meeting_id
            target = self.db.execute("SELECT id FROM meetings WHERE chat_id=? AND event_code=?",
                                     (meeting["chat_id"], event_code)).fetchone()
            if not target:
                self.db.execute("UPDATE meetings SET event_code=? WHERE id=?", (event_code, meeting_id))
                self._queue(meeting_id)
                return meeting_id
            id = target[0]
            for table in ("answers", "cards", "exchanges"):
                self.db.execute(f"UPDATE {table} SET meeting_id=? WHERE meeting_id=?", (id, meeting_id))
            self.db.execute("UPDATE meetings SET last_activity=MAX(last_activity,?) WHERE id=?",
                            (meeting["last_activity"], id))
            self.db.execute("DELETE FROM meetings WHERE id=?", (meeting_id,))
            self.db.execute("UPDATE sheet SET target_id=?, revision=revision+1 WHERE target_id=?",
                            (id, meeting_id))
            self._queue(id)
            self._queue(meeting_id, "merge", id)
            return id

    def pending(self):
        return [dict(r) for r in self.db.execute("""
            SELECT *, queued_at AS created_at FROM sheet WHERE op IS NOT NULL
            ORDER BY CASE op WHEN 'delete' THEN 0 WHEN 'upsert' THEN 1 ELSE 2 END, queued_at, sheet_row
        """)]

    def ack(self, id, revision, actual_row):
        with self.db:
            self.db.execute("""
                UPDATE sheet SET sheet_row=COALESCE(?, sheet_row), synced=1,
                    op=CASE WHEN revision=? THEN NULL ELSE op END, error=NULL
                WHERE id=? AND revision>=?
            """, (actual_row, revision, id, revision))

    def sheet_error(self, id, error):
        with self.db:
            self.db.execute("UPDATE sheet SET error=? WHERE id=? AND op IS NOT NULL", (str(error), id))

    def _apply_deletion(self, record):
        id = record["id"]
        meeting = self.db.execute("SELECT chat_id FROM meetings WHERE id=?", (id,)).fetchone()
        self.db.execute("DELETE FROM meetings WHERE id=?", (id,))
        if meeting:
            self.db.execute("DELETE FROM contacts WHERE chat_id=? AND NOT EXISTS "
                            "(SELECT 1 FROM meetings WHERE chat_id=contacts.chat_id)", (meeting[0],))
        self.db.execute("""
            INSERT INTO sheet(id,sheet_row,synced,op,queued_at) VALUES (?,?,?,'delete',?)
            ON CONFLICT(id) DO UPDATE SET op='delete', target_id=NULL,
                revision=sheet.revision+1, error=NULL, queued_at=excluded.queued_at
        """, (id, record["sheet_row"], record["synced"], record["deleted_at"]))
        self.db.execute("INSERT OR IGNORE INTO applied_deletions VALUES (?)", (id,))

    def delete(self, meeting_id):
        with self.db:
            if not self.meeting(meeting_id):
                return False
            # A merged source may still contain manual fields in Sheets. Erase it as well.
            rows = self.db.execute("SELECT * FROM sheet WHERE id=? OR target_id=?",
                                   (meeting_id, meeting_id)).fetchall()
            now = int(time.time())
            with self.journal:
                for row in rows:
                    self.journal.execute("INSERT OR IGNORE INTO deleted VALUES (?,?,?,?)",
                                         (row["id"], row["sheet_row"], row["synced"], now))
                for card in self.db.execute("SELECT chat_id,message_id FROM cards WHERE meeting_id=?",
                                            (meeting_id,)):
                    self.journal.execute("INSERT OR IGNORE INTO ignored VALUES (?,?)",
                                         (self._fingerprint(*card), meeting_id))
            for row in rows:
                self._apply_deletion(dict(row, deleted_at=now))
            return True

    def replay_deletions(self):
        with self.db:
            for record in self.journal.execute("SELECT * FROM deleted"):
                if not self.db.execute("SELECT 1 FROM applied_deletions WHERE id=?",
                                       (record["id"],)).fetchone():
                    self._apply_deletion(record)

    def deleted_ids(self):
        return {row[0] for row in self.journal.execute("SELECT id FROM deleted")}

    def expire(self, now):
        today = datetime.fromtimestamp(now, timezone.utc)
        try:
            threshold = today.replace(year=today.year-1)
        except ValueError:  # 29 February
            threshold = today.replace(year=today.year-1, day=28)
        expired = self.db.execute("SELECT id FROM meetings WHERE last_activity<=?",
                                  (int(threshold.timestamp()),)).fetchall()
        for row in expired:
            self.delete(row[0])
        # All supported backups are at most 30 days old. Keep tombstones until
        # the remote removal has succeeded and a full extra day has passed.
        for row in self.journal.execute("SELECT id FROM deleted WHERE deleted_at<?",
                                        (now - 31*86400,)).fetchall():
            state = self.location(row[0])
            if state and state["op"] is None:
                with self.journal:
                    self.journal.execute("DELETE FROM ignored WHERE id=?", (row[0],))
                    self.journal.execute("DELETE FROM deleted WHERE id=?", (row[0],))
                with self.db:
                    self.db.execute("DELETE FROM applied_deletions WHERE id=?", (row[0],))
        return len(expired)
