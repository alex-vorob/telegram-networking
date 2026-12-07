"""Telegram update routing. Business chats and the owner's control chat are separate."""
import json
import re
import secrets
from datetime import date, datetime, timezone

from .transport import TelegramError

PRIVACY = (
    "После отправки визитки владелец сохраняет в своей записной книжке мероприятие, "
    "Telegram ID собеседника, доступные имя и @username. Первый ответ и следующие "
    "сообщения до реплики владельца дополняют встречу. Прямой ответ на визитку тоже "
    "сохраняется. Эти сведения помогают продолжить знакомство. Данные хранятся "
    "в личной базе, а при подключённой выгрузке — в закрытой Google Таблице. "
    "Срок — 12 месяцев с визитки или последнего сохранённого ответа, резервные копии — "
    "до 30 дней. Для удаления встречи или всех своих записей напишите владельцу в вашем чате."
)
URLS = re.compile(r"""https?://[^\s<>"«»]+""", re.I)
TRANSLITERATION = str.maketrans(dict(zip(
    "абвгдеёжзийклмнопрстуфхцчшщъыьэюя",
    "a b v g d e yo zh z i y k l m n o p r s t u f kh ts ch sh sch - y - e yu ya".split(),
    strict=True,
)))


def greeting(name):
    return f"Привет! Рад знакомству на {name}."


def markup(rows):
    return {"inline_keyboard": rows}


def button(text, data):
    return {"text": text, "callback_data": data}


def message_urls(msg):
    text = msg.get("text", "")
    # Entity offsets count UTF-16 units, even on Python builds with wide characters.
    visible = bytearray(text.encode("utf-16-le"))
    result = set()
    for entity in msg.get("entities", []):
        kind = entity.get("type")
        if kind not in ("url", "text_link"):
            continue
        if kind == "text_link" and isinstance(entity.get("url"), str):
            result.add(entity["url"])
        if "offset" not in entity or "length" not in entity:
            continue
        start = 2 * entity["offset"]
        end = start + 2 * entity["length"]
        if not (0 <= start < end <= len(visible)):
            continue
        if kind == "url":
            result.add(visible[start:end].decode("utf-16-le"))
        # The caption of a formatted link can itself look like a different URL.
        visible[start:end] = b" \0" * entity["length"]
    result.update(URLS.findall(visible.decode("utf-16-le")))
    return result


def fmt_time(value):
    if not value:
        return "ещё не было"
    try:
        return datetime.fromtimestamp(int(value), timezone.utc).strftime("%d.%m.%Y %H:%M UTC")
    except (TypeError, ValueError, OverflowError, OSError):
        return str(value)


class Bot:
    def __init__(self, store, api, owner_id, owner_username, bot_username, resume_path):
        self.store = store
        self.api = api
        self.owner_id = int(owner_id)
        self.owner_username = (owner_username or "").lstrip("@")
        self.bot_username = bot_username.lstrip("@")
        self.resume_path = resume_path
        self.link_prefix = f"https://t.me/{self.bot_username}?start=cv_"

    def send(self, chat_id, text, keyboard=None):
        kwargs = {"chat_id": chat_id, "text": text}
        if keyboard is not None:
            kwargs["reply_markup"] = markup(keyboard)
        self.api.call("sendMessage", **kwargs)

    def handle(self, update):
        if "business_connection" in update:
            self.connection(update["business_connection"])
        elif "business_message" in update:
            self.business(update["business_message"])
        elif "callback_query" in update:
            self.callback(update["callback_query"])
        elif "message" in update:
            self.private(update["message"])

    def connection(self, conn):
        if conn.get("user", {}).get("id") == self.owner_id and conn.get("id"):
            current = self.store.get("business_connection_id")
            if conn.get("is_enabled") or not current or current == conn["id"]:
                self.store.set("business_connection_id", conn["id"])
                self.store.set("business_connection_enabled", "1" if conn.get("is_enabled") else "0")

    def card_event(self, msg):
        text = msg.get("text", "")
        marked = {url for url in message_urls(msg) if url.startswith(self.link_prefix)}
        if len(marked) != 1:
            return None
        code = marked.pop()[len(self.link_prefix):]
        event = self.store.event_by_code(code)
        if event and greeting(event["name"]) in text.splitlines():
            return code
        return None

    def business(self, msg):
        chat = msg.get("chat", {})
        sender = msg.get("from", {})
        connection = msg.get("business_connection_id")
        if connection and not self.store.get("business_connection_id"):
            # A bot connected before first deployment may have missed the connection update.
            try:
                info = self.api.call("getBusinessConnection", business_connection_id=connection)
            except TelegramError as exc:
                if exc.code not in (400, 403):
                    raise
                return
            if info.get("id") == connection:
                self.connection(info)
        if (not connection or connection != self.store.get("business_connection_id")
                or self.store.get("business_connection_enabled") != "1"
                or chat.get("type") != "private" or chat.get("id") == self.owner_id
                or sender.get("is_bot") or msg.get("sender_business_bot")
                or msg.get("is_from_offline") or msg.get("sender_chat")
                or msg.get("is_automatic_forward") or not msg.get("message_id")):
            return
        peer = chat["id"]
        relayed = msg.get("via_bot") or msg.get("forward_origin")
        if sender.get("id") == self.owner_id:
            code = None if relayed else self.card_event(msg)
            if code:
                name = " ".join(chat[key] for key in ("first_name", "last_name") if chat.get(key))
                self.store.card(peer, name, chat.get("username"), code, msg["message_id"], msg["date"])
            else:
                self.store.outgoing(peer)
        elif (sender.get("id") == peer and msg.get("text") and not relayed
              and not msg.get("external_reply") and not msg.get("reply_to_story")):
            reply_id = msg.get("reply_to_message", {}).get("message_id")
            self.store.incoming(peer, msg["message_id"], msg["text"], reply_id, msg["date"])

    def is_owner(self, sender, chat):
        return (chat.get("type") == "private" and chat.get("id") == self.owner_id
                and sender.get("id") == self.owner_id)

    def state(self):
        return json.loads(self.store.get("owner_dialog") or "{}")

    def set_state(self, step, **data):
        state = {"step": step, "token": secrets.token_hex(5), **data}
        self.store.set("owner_dialog", json.dumps(state, ensure_ascii=False))
        return state

    def clear(self):
        self.store.set("owner_dialog", "{}")

    def choose_event(self, mode, **data):
        events = self.store.events()
        if not events:
            self.clear()
            self.send(self.owner_id, "Сначала создайте мероприятие командой /event.")
            return
        state = self.set_state("choose", mode=mode, events=[row["code"] for row in events], **data)
        self.event_page(state, 0)

    def event_page(self, state, page):
        codes = state["events"]
        start = page * 8
        if start < 0 or start >= len(codes):
            return
        token = state["token"]
        rows = []
        for i, code in enumerate(codes[start:start + 8], start):
            event = self.store.event_by_code(code)
            if event:
                rows.append([button(f"{event['date']} · {event['name']}", f"{token}:pick:{i}")])
        pages = []
        if page:
            pages.append(button("←", f"{token}:page:{page - 1}"))
        if start + 8 < len(codes):
            pages.append(button("→", f"{token}:page:{page + 1}"))
        self.send(self.owner_id, "Выберите мероприятие.", rows + ([pages] if pages else []))

    def confirm(self, prompt, step, **data):
        state = self.set_state(step, **data)
        prefix = state["token"]
        self.send(self.owner_id, prompt, [[button("Подтвердить", prefix + ":yes"),
                                           button("Отмена", prefix + ":cancel")]])

    def start_card(self, event):
        text = f"{greeting(event['name'])}\n\nМоё резюме — {self.link_prefix}{event['code']}"
        self.send(self.owner_id, text)
        name = event["name"].lower().translate(TRANSLITERATION)
        shortcut = re.sub(r"[^a-z0-9]", "", name)[:20] or "meet"
        self.send(self.owner_id,
                  "Скопируйте визитку из сообщения выше и отправьте её в личном чате. "
                  "Можете добавить пару слов о себе между приветствием и ссылкой на резюме.\n\n"
                  "Если у вас доступны «Быстрые ответы», сохраните там текст визитки "
                  f"под коротким именем, например {shortcut}. Затем наберите / в личном "
                  f"чате и выберите /{shortcut} или своё название.")

    def public_start(self, peer):
        rows = [[button("Резюме", "resume")]]
        if self.owner_username:
            rows.append([{"text": "Написать владельцу", "url": "https://t.me/" + self.owner_username}])
        rows.append([button("О данных", "privacy")])
        self.send(peer, "Привет! Здесь можно скачать резюме и продолжить знакомство.", rows)

    def private(self, msg):
        chat = msg.get("chat", {})
        sender = msg.get("from", {})
        if (chat.get("type") != "private" or sender.get("is_bot") or msg.get("business_connection_id")
                or not msg.get("text")):
            return
        peer = chat["id"]
        raw = msg["text"]
        words = raw.strip().split(maxsplit=1)
        if not words:
            return
        head, *rest = words
        cmd, _, address = head.partition("@")
        if address and cmd.startswith("/") and address.lower() != self.bot_username.lower():
            return
        arg = rest[0] if rest else ""
        owner = self.is_owner(sender, chat)
        if cmd == "/privacy":
            self.send(peer, PRIVACY)
        elif cmd == "/resume" or (cmd == "/start" and arg.startswith("cv_")):
            self.api.document(peer, self.resume_path)
        elif cmd == "/start" and not arg.startswith("bizChat"):
            self.public_start(peer)
        elif owner:
            self.admin(cmd, arg, raw, msg)
        # Unknown texts in a visitor's chat are neither persisted nor logged.

    def admin(self, cmd, arg, raw, msg):
        if cmd == "/start":
            match = re.fullmatch(r"bizChat([1-9][0-9]{0,15})", arg)
            if match and int(match[1]) < 2**52 and int(match[1]) != self.owner_id:
                self.choose_event("manual", peer=int(match[1]))
        elif cmd == "/event":
            self.set_state("name")
            self.send(self.owner_id, "Как называется мероприятие? Для выхода — /cancel.")
        elif cmd == "/cancel":
            self.clear()
            self.send(self.owner_id, "Действие отменено.")
        elif cmd == "/status":
            jobs = self.store.pending()
            oldest = min((j["queued_at"] for j in jobs), default=None)
            self.send(self.owner_id, "Telegram: " + fmt_time(self.store.get("last_telegram"))
                      + "\nGoogle: " + fmt_time(self.store.get("last_google"))
                      + f"\nВ очереди: {len(jobs)}"
                      + ("\nСтарейшее задание: " + fmt_time(oldest) if oldest else "")
                      + ("\nGoogle: " + self.store.get("google_error") if self.store.get("google_error") else ""))
        elif cmd == "/meetings":
            if arg and not re.fullmatch(r"[1-9][0-9]{0,15}", arg):
                self.send(self.owner_id, "Используйте /meetings или /meetings Telegram_ID.")
                return
            records = self.store.meetings(int(arg) if arg else None)
            if not records:
                self.send(self.owner_id, "Сохранённых встреч нет.")
                return
            lines = [f"{row['id']} — {row['date']} · {row['event_name']} · {row['name'] or row['chat_id']}"
                     for row in records[:15]]
            self.send(self.owner_id, "\n".join(lines)[:3900] +
                      "\nИсправить — /correct ID, удалить — /delete ID, дополнить — /note ID.")
        elif cmd in ("/delete", "/correct", "/note"):
            meeting = self.store.meeting(arg) if arg else None
            if not meeting:
                self.send(self.owner_id, "Укажите ID из /meetings.")
                return
            label = f"{meeting['event_name']} · {meeting['name'] or meeting['chat_id']}"
            if cmd == "/correct":
                self.choose_event("correct", meeting=arg)
            elif cmd == "/delete":
                self.confirm(f"Удалить встречу «{label}» и заметки из базы и таблицы?",
                             "delete", meeting=arg)
            else:
                self.set_state("note", meeting=arg)
                self.send(self.owner_id, f"Пришлите текст уже полученного ответа для «{label}».")
        elif cmd.startswith("/"):
            self.send(self.owner_id, "Доступны /event, /meetings, /status, /cancel, /privacy.")
        else:
            self.owner_text(raw, msg)

    def owner_text(self, raw, msg):
        state = self.state()
        step = state.get("step")
        if step == "name":
            name = raw.strip()
            if not name or len(name) > 100 or any(not c.isprintable() for c in name):
                self.send(self.owner_id, "Введите название одной строкой, до 100 знаков.")
                return
            self.set_state("date", name=name)
            self.send(self.owner_id, "Когда мероприятие? Введите дату в формате ДД.ММ.ГГГГ.")
        elif step == "date":
            try:
                value = raw.strip()
                when = (datetime.strptime(value, "%d.%m.%Y").date() if "." in value
                        else date.fromisoformat(value))
            except ValueError:
                self.send(self.owner_id, "Проверьте дату, например 07.12.2026.")
                return
            self.confirm(f"Создать мероприятие «{state['name']}» на {when:%d.%m.%Y}?",
                         "event", name=state["name"], date=when.isoformat())
        elif step == "note":
            self.store.manual_answer(state["meeting"], raw, msg["date"], str(msg["message_id"]))
            self.clear()
            self.send(self.owner_id, "Ответ добавлен к встрече.")

    def callback(self, query):
        data = query.get("data", "")
        chat = query.get("message", {}).get("chat", {})
        sender = query.get("from", {})
        try:
            self.api.call("answerCallbackQuery", callback_query_id=query["id"])
        except TelegramError as exc:
            detail = exc.description.lower()
            if exc.code != 400 or not ("query is too old" in detail or "query id is invalid" in detail):
                raise
        if chat.get("type") != "private" or sender.get("id") != chat.get("id"):
            return
        if data == "resume":
            self.api.document(chat["id"], self.resume_path)
            return
        if data == "privacy":
            self.send(chat["id"], PRIVACY)
            return
        if not self.is_owner(sender, chat):
            return
        state = self.state()
        parts = data.split(":")
        if len(parts) < 2 or parts[0] != state.get("token"):
            return
        step = state["step"]
        action = parts[1]
        if action == "cancel":
            self.clear()
            self.send(self.owner_id, "Действие отменено.")
        elif step == "choose" and len(parts) == 3 and re.fullmatch("[0-9]{1,8}", parts[2]):
            index = int(parts[2])
            if action == "page":
                self.event_page(state, index)
            elif action == "pick" and index < len(state["events"]):
                code = state["events"][index]
                event = self.store.event_by_code(code)
                if event:
                    label = f"{event['name']} · {event['date']}"
                    if state["mode"] == "manual":
                        self.confirm(f"Отметить отправленную визитку «{label}» в чате {state['peer']}?",
                                     "manual", peer=state["peer"], code=code)
                    else:
                        self.confirm(f"Перенести встречу в «{label}»?", "correct",
                                     meeting=state["meeting"], code=code)
        elif action == "yes" and step in ("event", "manual", "correct", "delete"):
            self.apply_confirmation(state)

    def apply_confirmation(self, state):
        step = state["step"]
        if step == "event":
            event = self.store.event(state["name"], state["date"])
            self.clear()
            self.start_card(event)
        elif step == "manual":
            peer = state["peer"]
            meeting = self.store.card(peer, "", None, state["code"], None,
                                      int(datetime.now(timezone.utc).timestamp()))
            self.clear()
            self.send(self.owner_id, f"Встреча сохранена. Для уже полученного ответа — /note {meeting}.")
        elif step == "correct":
            self.store.correct(state["meeting"], state["code"])
            self.clear()
            self.send(self.owner_id, "Мероприятие исправлено.")
        else:
            self.store.delete(state["meeting"])
            self.clear()
            self.send(self.owner_id, "Удаление встречи зарегистрировано.")
