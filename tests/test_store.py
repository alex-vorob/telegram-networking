from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from networking.store import Store


class StoreTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "book.sqlite"
        self.store = Store(self.path)
        self.addCleanup(lambda: self.store.close())
        self.a = self.store.event("Example Summit", "2026-12-08")["code"]
        self.b = self.store.event("Product Meetup", "2026-12-15")["code"]

    def restart(self):
        self.store.close()
        self.store = Store(self.path)

    def card(self, chat, msg, event=None):
        return self.store.card(chat, "Мира", None, event or self.a, msg, 100)

    def test_silent_recipient_duplicates_and_reply_window_survive_restart(self):
        self.assertIsNone(self.store.incoming(11, 1, "привет", None, 99))
        first = self.card(11, 2)
        self.assertEqual(self.store.meeting(first)["answer"], "")
        self.assertEqual(self.store.pending()[0]["op"], "upsert")
        self.store.outgoing(11)
        self.restart()
        self.store.incoming(11, 4, "Я Мира", None, 120)
        self.store.incoming(11, 4, "Я Мира", None, 120)
        self.store.incoming(11, 5, "Продакт", None, 121)
        self.assertEqual(self.card(11, 2), first)
        self.store.outgoing(11)
        self.assertIsNone(self.store.incoming(11, 7, "другое", None, 122))
        self.assertEqual(self.store.meeting(first)["answer"], "Я Мира\nПродакт")
        self.assertEqual(len(self.store.pending()), 1)

    def test_multichat_ids_and_explicit_reply_to_old_card(self):
        old, new = self.card(11, 1), self.card(11, 2, self.b)
        third = self.card(22, 1)
        self.store.incoming(11, 3, "второе", None, 102)
        self.store.incoming(11, 4, "первое", 1, 103)
        self.store.incoming(22, 4, "сосед", 1, 103)
        self.assertIsNone(self.store.incoming(11, 5, "чужая тема", 600, 105))
        self.assertEqual([self.store.meeting(i)["answer"] for i in (old, new, third)],
                         ["первое", "второе", "сосед"])

    def test_correct_merges_answers_and_card_links_and_orders_sheet_merge(self):
        source, target = self.card(11, 1), self.card(11, 3, self.b)
        self.store.incoming(11, 4, "первое", 1, 102)
        self.store.incoming(11, 5, "второе", 3, 103)
        self.store.manual_answer(target, "заметка", 105, "admin123")
        self.store.manual_answer(target, "заметка", 105, "admin123")
        self.assertEqual(self.store.correct(source, self.b), target)
        self.store.incoming(11, 6, "уточнение", 1, 104)
        self.assertEqual(self.store.meeting(target)["answer"], "первое\nвторое\nуточнение\nзаметка")
        self.assertIsNone(self.store.meeting(source))
        self.assertEqual([(j["op"], j["id"]) for j in self.store.pending()],
                         [("upsert", target), ("merge", source)])
        self.assertEqual(self.store.location(source)["target_id"], target)
        self.store.delete(target)
        self.assertEqual({(j["op"], j["id"]) for j in self.store.pending()},
                         {("delete", source), ("delete", target)})

    def test_old_ack_cannot_drop_new_reply_and_sort_updates_row(self):
        id = self.card(11, 1)
        self.store.incoming(11, 2, "ответ", None, 101)
        self.store.ack(id, 1, 9)
        updated = self.store.pending()[0]
        self.assertEqual((updated["revision"], updated["sheet_row"], updated["synced"]), (2, 9, 1))
        self.store.sheet_error(id, "offline")
        self.assertEqual(self.store.pending()[0]["error"], "offline")
        self.store.ack(id, 2, 9)
        self.assertEqual(self.store.pending(), [])

    def test_deletion_survives_db_restore_and_card_redelivery(self):
        id = self.card(11, 1)
        self.store.incoming(11, 2, "редактируемые данные", None, 101)
        snapshot = self.path.with_suffix(".backup")
        backup = sqlite3.connect(snapshot)
        self.store.db.backup(backup)
        self.store.delete(id)
        self.assertFalse(self.store.meetings())
        self.assertEqual(self.store.deleted_ids(), {id})
        self.store.ack(id, self.store.pending()[0]["revision"], 2)
        self.store.close()
        db = sqlite3.connect(self.path)
        backup.backup(db)
        db.close()
        backup.close()
        self.store = Store(self.path)
        self.assertFalse(self.store.meetings())
        self.assertEqual(self.store.pending()[0]["op"], "delete")
        self.assertIsNone(self.card(11, 1))
        self.assertNotEqual(self.card(11, 4), id)
        self.assertEqual(len(self.store.meetings()), 1)

    def test_atomic_with_polling_offset_and_retention(self):
        with self.assertRaises(RuntimeError):
            with self.store.db:
                self.card(11, 2)
                self.store.set("offset", 99)
                raise RuntimeError()
        self.assertIsNone(self.store.get("offset"))
        self.assertEqual(self.store.meetings(), [])
        self.card(11, 2)
        self.assertEqual(self.store.expire(366*86400), 1)
        self.assertFalse(self.store.meetings())
        self.assertEqual(self.store.pending()[0]["op"], "delete")


if __name__ == "__main__":
    unittest.main()
