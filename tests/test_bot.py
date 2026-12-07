from pathlib import Path
import unittest

from networking.bot import Bot, greeting
from networking.store import Store


class FakeTelegram:
    def __init__(self):
        self.calls = []
        self.files = []

    def call(self, method, **kwargs):
        self.calls.append((method, kwargs))
        return True

    def document(self, chat_id, path):
        self.files.append((chat_id, path))

    def last_message(self):
        return next(params for method, params in reversed(self.calls) if method == "sendMessage")


class BotTest(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.api = FakeTelegram()
        self.pdf = Path("current.pdf")
        self.bot = Bot(self.store, self.api, 10, "@example_owner", "networking_bot", self.pdf)
        self.event = self.store.event("Example Summit", "2026-12-07")
        self.connect()

    def connect(self, active=True, owner=10, connection="c1"):
        self.bot.handle({"business_connection": {"id": connection, "user": {"id": owner},
                                                 "is_enabled": active}})

    def private(self, who, text, peer=None, **kwargs):
        msg = {"chat": {"id": who if peer is None else peer, "type": "private"},
               "from": {"id": who}, "message_id": 771, "date": 1, "text": text}
        self.bot.handle({"message": {**msg, **kwargs}})

    def click(self, who, data, peer=None):
        self.bot.handle({"callback_query": {"id": "callback", "from": {"id": who},
                        "message": {"chat": {"id": who if peer is None else peer, "type": "private"}},
                        "data": data}})

    def choice(self, index=0):
        return self.api.last_message()["reply_markup"]["inline_keyboard"][index][0]["callback_data"]

    def chat(self, sender, msgid, text, peer=20, kind="business_message", **kwargs):
        msg = {"business_connection_id": "c1", "message_id": msgid, "date": msgid,
               "chat": {"id": peer, "type": "private", "first_name": "Мира"},
               "from": {"id": sender}, "text": text}
        self.bot.handle({kind: {**msg, **kwargs}})

    def template(self, event=None):
        event = event or self.event
        return f"{greeting(event['name'])}\nМоё резюме — {self.bot.link_prefix}{event['code']}"

    def test_from_silent_recipient_to_old_explicit_reply(self):
        self.chat(20, 1, "Привет")
        self.assertEqual(self.store.meetings(), [])
        self.chat(10, 2, self.template())
        row = self.store.meetings()[0]
        self.assertEqual((row["chat_id"], row["name"], row["answer"]), (20, "Мира", ""))
        self.chat(10, 3, "Ещё пришлю пример")
        self.chat(20, 4, "Я Мира")
        self.chat(20, 5, "Продакт")
        self.chat(10, 6, "Спасибо!")
        self.chat(20, 7, "Личная беседа")
        second = self.store.event("Встреча", "2026-12-08")
        self.chat(10, 8, self.template(second))
        self.chat(20, 9, "Вторая встреча")
        self.chat(20, 10, "Позднее дополнение", reply_to_message={"message_id": 2})
        self.chat(20, 11, "О другом", reply_to_message={"message_id": 6})
        self.assertEqual(self.store.meeting(row["id"])["answer"], "Я Мира\nПродакт\nПозднее дополнение")
        self.assertEqual(self.store.meetings(20)[0]["answer"], "Вторая встреча")
        self.assertFalse(self.api.calls)

    def test_visibility_and_markers(self):
        template = self.template()
        actual_url = self.bot.link_prefix + self.event["code"]
        self.connect(owner=30, connection="someone_else")
        self.chat(10, 1, template, business_connection_id="someone_else")
        self.chat(20, 2, template)
        self.chat(10, 3, template, forward_origin={"type": "user"})
        self.chat(10, 4, template, sender_business_bot={"id": 70})
        self.chat(10, 5, template, is_from_offline=True)
        self.chat(10, 6, template, kind="edited_business_message")
        self.chat(10, 7, actual_url)
        self.chat(10, 8, template + "another")
        self.chat(10, 9, template + "\n" + self.bot.link_prefix + "wrong")
        self.chat(10, 10, "Резюме: ссылка", entities=[{"type": "text_link", "url": actual_url}])
        self.chat(10, 11, template, chat={"id": -10, "type": "group"})
        self.connect(False)
        self.chat(10, 12, template)
        self.assertEqual(self.store.meetings(), [])
        self.connect(connection="new")
        self.connect(False, connection="c1")
        self.chat(10, 13, greeting("Example Summit") + "\nРезюме", business_connection_id="new",
                  entities=[{"type": "text_link", "url": actual_url}])
        self.assertEqual(len(self.store.meetings()), 1)

    def test_public_resume_and_help_do_not_save_or_change_owner_work(self):
        self.private(10, "/event")
        self.private(20, "/event")
        self.private(20, "/status")
        self.private(20, "/start bizChat55")
        self.private(20, "/event", peer=10)
        self.assertEqual(self.bot.state()["step"], "name")
        self.private(20, "/start")
        self.assertEqual(self.api.last_message()["reply_markup"]["inline_keyboard"][1][0]["url"],
                         "https://t.me/example_owner")
        self.click(20, "resume")
        self.private(20, "/start cv_" + self.event["code"])
        self.private(20, "/privacy")
        self.assertEqual(self.api.files, [(20, self.pdf)] * 2)
        self.assertEqual(self.store.meetings(), [])

    def test_utf16_formatted_links_and_plain_text_paste(self):
        prefix = greeting("Example Summit") + "\n📄 "
        actual_url = self.bot.link_prefix + self.event["code"]
        offset = len(prefix.encode("utf-16-le")) // 2
        visible = prefix + actual_url + "."
        self.chat(10, 1, visible, entities=[{"type": "text_link", "url": "https://example.org",
                                             "offset": offset, "length": len(actual_url)}])
        self.chat(10, 2, prefix + "Резюме")
        self.assertEqual(self.store.meetings(), [])
        self.chat(10, 3, visible, entities=[{"type": "url", "offset": offset, "length": len(actual_url)}])
        self.chat(10, 4, prefix + actual_url, peer=21)
        self.assertEqual(len(self.store.meetings()), 2)

    def test_existing_connection_is_verified_after_fresh_install(self):
        self.store.set("business_connection_id", "")
        records = {"foreign": {"id": "foreign", "user": {"id": 19}, "is_enabled": True},
                   "c1": {"id": "c1", "user": {"id": 10}, "is_enabled": True}}
        self.api.call = lambda method, **params: records[params["business_connection_id"]]
        self.chat(10, 1, self.template(), business_connection_id="foreign")
        self.assertEqual(self.store.meetings(), [])
        self.chat(10, 2, self.template())
        self.assertEqual(len(self.store.meetings()), 1)

    def test_event_creation_survives_instance_change(self):
        self.private(10, "/event")
        self.private(10, "Митап")
        self.bot = Bot(self.store, self.api, 10, "example_owner", "networking_bot", self.pdf)
        self.private(10, "99.99.2026")
        self.assertEqual(self.bot.state()["step"], "date")
        self.private(10, "07.12.2026")
        self.assertIsNone(next((e for e in self.store.events() if e["name"] == "Митап"), None))
        self.click(10, self.choice())
        event = next(e for e in self.store.events() if e["name"] == "Митап")
        outputs = [args["text"] for method, args in self.api.calls if method == "sendMessage"]
        card = next(text for text in outputs if self.bot.link_prefix + event["code"] in text)
        self.chat(10, 3, card)
        self.assertEqual(self.store.meetings(20)[0]["event_code"], event["code"])

    def test_quick_reply_names_are_optional_and_readable(self):
        for name, expected in (("Example Summit", "examplesummit"), ("Проверка", "proverka")):
            with self.subTest(name=name):
                event = self.store.event(name, "2026-12-07")
                self.bot.start_card(event)
                hint = self.api.last_message()["text"]
                self.assertIn("/" + expected, hint)
                self.assertNotIn(event["code"], hint)
                self.assertIn("Быстрые ответы", hint)
                self.assertIn(event["code"], self.api.calls[-2][1]["text"])

    def test_forged_callbacks_stale_confirmation_and_manual_workflow(self):
        self.private(10, "/start bizChat35")
        pick = self.choice()
        self.click(20, pick)
        self.click(10, pick, peer=20)
        self.assertEqual(self.bot.state()["step"], "choose")
        self.click(10, pick)
        confirm = self.choice()
        self.click(20, confirm)
        self.private(10, "/start bizChat36")
        self.click(10, confirm)
        self.assertEqual(self.store.meetings(), [])
        self.click(10, self.choice())
        self.click(10, self.choice())
        row = self.store.meetings()[0]
        self.assertEqual((row["chat_id"], row["answer"]), (36, ""))
        self.private(10, "/note " + row["id"])
        self.private(10, "Уже полученный ответ")
        self.assertEqual(self.store.meeting(row["id"])["answer"], "Уже полученный ответ")
        self.store.event("Другое событие", "2026-12-09")
        self.private(10, "/correct " + row["id"])
        self.click(10, self.choice())
        self.click(10, self.choice())
        self.assertEqual(self.store.meeting(row["id"])["event_name"], "Другое событие")
        self.private(10, "/delete " + row["id"])
        confirmation = self.choice()
        self.click(20, confirmation)
        self.assertTrue(self.store.meetings())
        self.click(10, confirmation)
        self.assertEqual(self.store.meetings(), [])


if __name__ == "__main__":
    unittest.main()
