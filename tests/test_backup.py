import json
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from networking.backup import daily, restore_copy
from networking.sheets import SheetsError
from networking.store import Store


class BackupGenerationTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.book = Store(self.root / "contacts.sqlite")
        self.addCleanup(self.book.close)
        self.backups = self.root / "backups"
        self.now = 1_800_000_000
        self.event = self.book.event("Митап", "2027-01-15")["code"]

    def restore(self, directory, name):
        target = restore_copy(directory, self.book.journal_path, self.root / name, now=self.now)
        db = Store(target / "contacts.sqlite")
        self.addCleanup(db.close)
        manual = target / "manual.json"
        notes = json.loads(manual.read_text()) if manual.exists() else None
        return db, notes

    def test_offline_backup_remains_usable_then_new_meeting_and_notes_restore_together(self):
        before = self.book.card(10, "Анна", None, self.event, 1, self.now)
        directory = daily(self.book, self.backups, now=self.now)
        service = Mock()
        service.manual_snapshot.side_effect = SheetsError("HTTP 403")
        with self.assertRaises(SheetsError):
            daily(self.book, self.backups, service, self.now)

        offline, no_notes = self.restore(directory, "offline")
        self.assertIsNotNone(offline.meeting(before))
        self.assertIsNone(no_notes)
        later = self.book.card(20, "Олег", None, self.event, 1, self.now + 1)
        service.manual_snapshot.side_effect = None
        expected = {later: {"Компания": "Студия"}, before: {"Роль": "Продакт"}}
        service.manual_snapshot.return_value = expected
        daily(self.book, self.backups, service, self.now + 2)
        restored, notes = self.restore(directory, "complete")
        self.assertIsNotNone(restored.meeting(later))
        self.assertEqual(notes, expected)

    def test_merge_between_snapshots_preserves_target_and_combined_notes(self):
        old = self.book.card(10, "Анна", None, self.event, 1, self.now)
        directory = daily(self.book, self.backups, now=self.now)
        corrected_event = self.book.event("Example Summit", "2027-01-16")["code"]
        target = self.book.card(10, "Анна", None, corrected_event, 4, self.now + 1)
        self.assertEqual(self.book.correct(old, corrected_event), target)
        service = Mock()
        service.manual_snapshot.return_value = {target: {"Компания": "Студия", "Роль": "Продакт"}}
        daily(self.book, self.backups, service, self.now + 2)
        restored, notes = self.restore(directory, "merged")
        self.assertIsNone(restored.meeting(old))
        self.assertIsNotNone(restored.meeting(target))
        self.assertEqual(notes, service.manual_snapshot.return_value)

    def test_backups_and_restore_never_replay_telegram_replies(self):
        command = ("INSERT INTO telegram_outbox(update_id,chat_id,method,params) "
                   "VALUES (10,11,'sendMessage','{}')")
        self.book.db.execute(command)
        service = Mock()
        service.manual_snapshot.return_value = {}
        directory = daily(self.book, self.backups, service, self.now)
        self.assertEqual(self.book.db.execute("SELECT COUNT(*) FROM telegram_outbox").fetchone()[0], 1)
        for database in (directory / "contacts.sqlite", directory / "complete" / "contacts.sqlite"):
            with closing(sqlite3.connect(database)) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM telegram_outbox").fetchone()[0], 0)
        # Even an archive made with a queued reply must restore without sending it.
        with closing(sqlite3.connect(database)) as db, db:
            db.execute(command)
        restored, _ = self.restore(directory, "outbox")
        self.assertEqual(restored.db.execute("SELECT COUNT(*) FROM telegram_outbox").fetchone()[0], 0)

    def test_legacy_notes_from_a_later_snapshot_stop_restore_without_publishing_a_copy(self):
        kept = self.book.card(10, "Анна", None, self.event, 1, self.now)
        directory = daily(self.book, self.backups, now=self.now)
        later = self.book.card(20, "Олег", None, self.event, 2, self.now + 1)
        original = {kept: {"Роль": "Продакт"}, later: {"Компания": "Студия"}}
        manual = directory / "manual.json"
        manual.write_text(json.dumps(original), encoding="utf-8")

        with self.assertRaisesRegex(ValueError, "без соответствующей встречи") as error:
            self.restore(directory, "incomplete")
        self.assertNotIn(later, str(error.exception))
        self.assertFalse((self.root / "incomplete").exists())
        self.assertEqual(json.loads(manual.read_text()), original)

    def test_legacy_restore_excludes_expired_and_confirmed_deleted_notes(self):
        kept = self.book.card(10, "Анна", None, self.event, 1, self.now)
        expired = self.book.card(20, "Олег", None, self.event, 1, self.now - 366 * 86400)
        directory = daily(self.book, self.backups, now=self.now)
        # The older database never contained this contact, but the current ledger proves deletion.
        deleted = self.book.card(30, "Елена", None, self.event, 2, self.now + 1)
        notes = {key: {"Компания": "Студия"} for key in (kept, expired, deleted)}
        (directory / "manual.json").write_text(json.dumps(notes), encoding="utf-8")
        self.book.delete(deleted)

        restored, manual = self.restore(directory, "with-deletions")
        self.assertEqual({row["id"] for row in restored.meetings()}, {kept})
        self.assertEqual(manual, {kept: notes[kept]})

    def test_change_during_sheet_read_retries_with_a_fresh_database(self):
        old = self.book.card(10, "Анна", None, self.event, 1, self.now)
        directory = daily(self.book, self.backups, now=self.now)
        service = Mock()
        other = self.book.event("Example Summit", "2027-01-16")["code"]
        key = self.book.card(10, "Анна", None, other, 2, self.now)

        def merge_while_reading_old_sheet():
            self.book.correct(old, other)
            return {old: {"Компания": "Студия"}}

        service.manual_snapshot.side_effect = merge_while_reading_old_sheet
        with self.assertRaisesRegex(ValueError, "Состав встреч"):
            daily(self.book, self.backups, service, self.now + 1)
        self.assertFalse((directory / "complete").exists())
        service.manual_snapshot.side_effect = None
        service.manual_snapshot.return_value = {key: {"Компания": "Студия"}}
        daily(self.book, self.backups, service, self.now + 2)
        restored, notes = self.restore(directory, "retried")
        self.assertEqual(set(notes), {r["id"] for r in restored.meetings()})


if __name__ == "__main__":
    unittest.main()
