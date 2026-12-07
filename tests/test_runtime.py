from datetime import datetime, timezone
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from networking.__main__ import Config, handle_batch, mirror, pair_link
from networking.backup import daily, restore_copy
from networking.bot import greeting
from networking.outbox import poll_timeout
from networking.store import Store
from networking.transport import TelegramError


class RuntimeTest(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cfg = Config()
        self.cfg.secrets = self.root
        self.cfg.owner_username = "example_owner"
        self.store = Store(self.root / "contacts.sqlite")
        self.addCleanup(self.store.close)

    def test_credentials_default_to_runtime_directory_and_resume_is_separate(self):
        with patch.dict(os.environ, {}, clear=True):
            config = Config()

        self.assertEqual(config.secrets, Path("/run/credentials"))
        self.assertEqual(config.pdf, Path("resume.pdf"))

    def test_pair_link_is_private_limited_to_expected_owner_and_one_use(self):
        self.store.set("bot_username", "example_bot")
        code = pair_link(self.cfg, self.store).split("start=", 1)[1]
        def update(n, user, handle):
            return {"update_id": n, "message": {"from": {"id": user, "username": handle},
                    "chat": {"type": "private", "id": user}, "text": "/start " + code}}
        api = Mock()
        handle_batch(self.store, api, self.cfg, "example_bot", [update(7, 1, "another")])
        self.assertIsNone(self.cfg.owner(self.store))
        handle_batch(self.store, api, self.cfg, "example_bot", [update(8, 20, "example_owner")])
        self.assertEqual(self.cfg.owner(self.store), 20)
        self.assertEqual(self.store.get("pair_token"), "")
        self.assertEqual(self.store.get("offset"), "9")

    def test_pairing_requires_a_configured_owner_username(self):
        self.store.set("bot_username", "example_bot")
        code = pair_link(self.cfg, self.store).split("start=", 1)[1]
        self.cfg.owner_username = ""
        api = Mock()
        update = {"update_id": 9, "message": {
            "from": {"id": 20, "username": "example_owner"},
            "chat": {"type": "private", "id": 20}, "text": "/start " + code}}

        handle_batch(self.store, api, self.cfg, "example_bot", [update])

        self.assertIsNone(self.cfg.owner(self.store))
        api.call.assert_not_called()
        with self.assertRaisesRegex(ValueError, "OWNER_USERNAME"):
            pair_link(self.cfg, self.store)

    def test_blank_spreadsheet_id_keeps_contacts_offline_even_with_credentials(self):
        self.cfg.book = ""
        self.cfg.db = self.root / "contacts.sqlite"
        self.cfg.backups = self.root / "backups"
        (self.cfg.secrets / "google.json").write_text("{}", encoding="utf-8")
        event = self.store.event("Test conference", "2026-01-01")
        self.store.card(42, "Example attendee", None, event["code"], 1,
                        int(datetime.now(timezone.utc).timestamp()))
        stop = Mock()
        stop.is_set.side_effect = [False, True]

        with patch("networking.__main__.Sheets", side_effect=AssertionError("Sheets must stay offline")) as sheets:
            mirror(self.cfg, stop)

        sheets.assert_not_called()
        self.assertEqual(len(self.store.pending()), 1)
        self.assertTrue(list(self.cfg.backups.glob("*/contacts.sqlite")))

    def test_mirror_can_write_during_delivery_and_replay_does_not_send_again(self):
        self.store.set("owner_id", 42)
        mirror = Store(self.root / "contacts.sqlite")
        self.addCleanup(mirror.close)
        observed = []
        def send(method, **params):
            observed.append(mirror.get("offset"))
            self.assertFalse(self.store.db.in_transaction)
            mirror.set("last_google", "ok")
        api = Mock()
        api.call.side_effect = send
        update = {"update_id": 12, "message": {"from": {"id":42}, "chat":{"type":"private", "id":42},
                                               "text":"/event"}}
        handle_batch(self.store, api, self.cfg, "example_bot", [update, update])
        self.assertEqual(observed, ["13"])
        self.assertEqual(json.loads(self.store.get("owner_dialog"))["step"], "name")

    def test_failed_callback_and_ambiguous_reply_preserve_contact_and_next_update(self):
        self.store.set("owner_id", 42)
        event = self.store.event("Camp", "2026-12-07")
        self.store.set("owner_dialog", json.dumps({"step": "manual", "token": "abc",
                                                  "peer": 91, "code": event["code"]}))
        callback = {"update_id": 4, "callback_query": {"id": "q", "from": {"id": 42},
                    "message": {"chat": {"type": "private", "id": 42}}, "data": "abc:yes"}}
        later = {"update_id": 5, "message": {"from": {"id": 51},
                 "chat": {"type": "private", "id": 51}, "text": "/resume"}}
        api = Mock()
        api.call.side_effect = [TelegramError("answerCallbackQuery", 400),
                                TelegramError("sendMessage", 503)]
        handle_batch(self.store, api, self.cfg, "example_bot", [callback, later])
        self.assertEqual([m["chat_id"] for m in self.store.meetings()], [91])
        self.assertEqual(self.store.get("offset"), "6")
        self.assertEqual(api.call.call_count, 2)
        api.document.assert_called_once()

    def test_lookup_precedes_transaction_and_remote_failure_keeps_capture_for_retry(self):
        self.store.set("owner_id", 42)
        event = self.store.event("Camp", "2026-12-07")
        card = {"business_connection_id": "biz", "message_id": 1, "date": 5,
                "chat": {"type": "private", "id": 91}, "from": {"id": 42},
                "text": greeting("Camp") + "\nhttps://t.me/example_bot?start=cv_" + event["code"]}
        ignored = {"update_id": 1, "business_message": {**card, "chat": {"type": "group", "id": -1}}}
        api = Mock()
        def lookup(*args, **kwargs):
            self.assertFalse(self.store.db.in_transaction)
            return {"id": "biz", "user": {"id": 42}, "is_enabled": True}
        update = {"update_id": 2, "business_message": card}
        handle_batch(self.store, api, self.cfg, "example_bot", [ignored])
        api.call.assert_not_called()
        api.call.side_effect = TelegramError("getBusinessConnection", 503)
        with self.assertRaises(TelegramError):
            handle_batch(self.store, api, self.cfg, "example_bot", [update])
        self.assertEqual(self.store.get("offset"), "2")
        api.call.side_effect = lookup
        handle_batch(self.store, api, self.cfg, "example_bot", [update])
        self.assertEqual(self.store.meetings()[0]["chat_id"], 91)
        self.assertEqual(self.store.get("offset"), "3")

    def test_send_retries_a_definite_connection_failure_only(self):
        self.store.set("owner_id", 42)
        api = Mock()
        api.call.side_effect = [TelegramError("sendMessage", 503, before_send=True), True]
        start = {"update_id": 8, "message": {"from": {"id": 3},
                 "chat": {"type": "private", "id": 3}, "text": "/start"}}
        handle_batch(self.store, api, self.cfg, "example_bot", [start])
        self.assertEqual(api.call.call_count, 2)
        self.assertEqual(api.call.call_args_list[0], api.call.call_args_list[1])

    def test_rate_limited_document_survives_restart_without_blocking_other_chats(self):
        self.store.set("owner_id", 42)
        def command(seq, peer, text):
            return {"update_id": seq, "message": {"from": {"id": peer},
                    "chat": {"type": "private", "id": peer}, "text": text}}

        api = Mock()
        api.document.side_effect = [TelegramError("sendDocument", 429, retry_after=3), True]
        with patch("time.time", return_value=100):
            handle_batch(self.store, api, self.cfg, "example_bot", [command(37, 9, "/resume"),
                         command(38, 9, "/privacy"), command(39, 42, "/event")])
        self.assertEqual(self.store.get("offset"), "40")
        self.assertEqual([call.kwargs["chat_id"] for call in api.call.call_args_list], [42])
        self.assertEqual(json.loads(self.store.get("owner_dialog"))["step"], "name")
        self.store.close()
        reopened = Store(self.root / "contacts.sqlite")
        self.addCleanup(reopened.close)
        with patch("time.time", return_value=102):
            handle_batch(reopened, api, self.cfg, "example_bot", [])
        self.assertEqual(api.document.call_count, 1)
        with patch("time.time", return_value=103):
            handle_batch(reopened, api, self.cfg, "example_bot", [])
            handle_batch(reopened, api, self.cfg, "example_bot", [])
        self.assertEqual(api.document.call_count, 2)
        self.assertEqual(api.document.call_args_list[0], api.document.call_args_list[1])
        self.assertEqual([call.kwargs["chat_id"] for call in api.call.call_args_list], [42, 9])
        self.assertEqual(reopened.get("offset"), "40")

    def test_event_card_and_instructions_stay_in_order_after_two_rate_limits(self):
        self.store.set("owner_id", 42)
        state = {"step": "event", "token": "yes42", "name": "Camp", "date": "2026-12-07"}
        self.store.set("owner_dialog", json.dumps(state))
        callback = {"update_id": 61, "callback_query": {"id": "q", "from": {"id": 42},
                    "message": {"chat": {"type": "private", "id": 42}}, "data": "yes42:yes"}}
        api = Mock()
        api.call.side_effect = [True, TelegramError("sendMessage", 429, retry_after=3),
                                TelegramError("sendMessage", 429, retry_after=8), True, True]
        with patch("time.time", return_value=100):
            handle_batch(self.store, api, self.cfg, "example_bot", [callback])
            self.assertEqual(poll_timeout(self.store.db), 3)
        with patch("time.time", return_value=103):
            handle_batch(self.store, api, self.cfg, "example_bot", [])
            self.assertEqual(poll_timeout(self.store.db), 8)
        with patch("time.time", return_value=111):
            handle_batch(self.store, api, self.cfg, "example_bot", [callback])
            self.assertEqual(poll_timeout(self.store.db), 15)
        calls = api.call.call_args_list
        self.assertEqual([c.args[0] for c in calls], ["answerCallbackQuery"] + ["sendMessage"] * 4)
        self.assertEqual(calls[1], calls[2])
        self.assertEqual(calls[2], calls[3])
        self.assertIn(greeting("Camp"), calls[3].kwargs["text"])
        self.assertIn("Скопируйте визитку", calls[4].kwargs["text"])
        self.assertEqual(len(self.store.events()), 1)

    def test_restart_discards_only_uncertain_send_and_preserves_unstarted_update(self):
        self.store.set("owner_id", 42)
        command = {"from": {"id": 9}, "chat": {"type": "private", "id": 9}, "text": "/resume"}
        updates = [{"update_id": seq, "message": command} for seq in (50, 51)]
        api = Mock()
        api.document.side_effect = SystemExit
        with self.assertRaises(SystemExit):
            handle_batch(self.store, api, self.cfg, "example_bot", updates)
        self.assertEqual(self.store.get("offset"), "52")
        self.store.close()
        reopened = Store(self.root / "contacts.sqlite")
        self.addCleanup(reopened.close)
        api.document.side_effect = None
        handle_batch(reopened, api, self.cfg, "example_bot", [])
        self.assertEqual(api.document.call_count, 2)
        self.assertEqual(reopened.db.execute("SELECT count(*) FROM telegram_outbox").fetchone()[0], 0)

    def test_restore_filters_current_deletions_and_keeps_other_manual_notes(self):
        now = int(datetime.now(timezone.utc).timestamp())
        event = self.store.event("Тест", "2026-12-07")
        lost = self.store.card(3, "Тест А", "", event["code"], 1, now)
        kept = self.store.card(4, "Тест Б", "", event["code"], 2, now)
        sheets = Mock()
        sheets.manual_snapshot.return_value = {lost:{"Роль":"тест А"}, kept:{"Роль":"тест Б"}}
        backup = daily(self.store, self.root / "backups", sheets, now)
        self.store.delete(lost)
        restored = restore_copy(backup, self.store.journal_path, self.root / "copy", now=now)
        import json
        self.assertEqual(json.loads((restored / "manual.json").read_text()), {kept:{"Роль":"тест Б"}})
        other = Store(restored / "contacts.sqlite")
        self.addCleanup(other.close)
        self.assertIsNone(other.meeting(lost))
        self.assertEqual(other.meeting(kept)["name"], "Тест Б")
        self.assertEqual(other.location(lost)["op"], "delete")
        with self.assertRaises(FileExistsError):
            restore_copy(backup, self.store.journal_path, restored, now=now)
