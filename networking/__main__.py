"""Entrypoints for the bot, its owner setup and offline recovery."""
import argparse
from datetime import datetime, timezone
import hmac
import logging
import os
from pathlib import Path
import secrets
import signal
import sqlite3
import threading
import time

from .backup import daily, restore_copy
from .bot import Bot
from .outbox import UpdateReplies, deliver_replies, poll_timeout
from .sheets import Sheets, SheetsError, TITLE
from .store import Store
from .transport import Telegram, TelegramError

LOG = logging.getLogger("networking")
UPDATES = ["message", "callback_query", "business_connection", "business_message"]


class Config:
    def __init__(self):
        self.state = Path(os.getenv("STATE_DIR", "data"))
        self.db = self.state / "contacts.sqlite"
        self.secrets = Path(os.getenv("SECRETS_DIR", "/run/credentials"))
        self.backups = Path(os.getenv("BACKUP_DIR", "backups"))
        self.pdf = Path(os.getenv("RESUME_PATH", "resume.pdf"))
        self.owner_username = os.getenv("OWNER_USERNAME", "").strip().lstrip("@")
        self.book = os.getenv("SPREADSHEET_ID", "").strip()
        self.sheet_id = os.getenv("SHEET_ID") or None
        self.sheet_title = os.getenv("SHEET_TITLE", "").strip() or TITLE

    def secret(self, name):
        p = self.secrets / name
        return p.read_text(encoding="utf-8").strip() if p.is_file() else ""

    def owner(self, store):
        explicit = self.secret("owner-id")
        paired = store.get("owner_id")
        if explicit and paired and explicit != paired:
            raise ValueError("owner-id отличается от ранее привязанного владельца")
        value = explicit or paired
        if not value:
            return None
        if not value.isdecimal() or int(value) < 1:
            raise ValueError("owner-id должен содержать числовой Telegram ID")
        return int(value)


def pair_link(cfg, store):
    if cfg.owner(store):
        raise ValueError("Владелец уже задан")
    if not cfg.owner_username:
        raise ValueError("Укажите OWNER_USERNAME перед привязкой владельца")
    username = store.get("bot_username")
    if not username:
        raise ValueError("Сначала запустите сервис с токеном отдельного бота")
    token = secrets.token_urlsafe(24)
    with store.db:
        store.set("pair_token", token)
        store.set("pair_until", int(time.time()) + 900)
    return f"https://t.me/{username}?start=pair_{token}"


def try_pair(store, msg, cfg):
    peer = msg.get("chat", {})
    sender = msg.get("from", {})
    text = msg.get("text", "")
    if (peer.get("type") != "private" or sender.get("id") != peer.get("id")
            or sender.get("is_bot") or not text.startswith("/start pair_")):
        return False
    if not cfg.owner_username or (sender.get("username") or "").casefold() != cfg.owner_username.casefold():
        return False
    token = store.get("pair_token", "")
    if not token or int(store.get("pair_until", "0")) <= time.time():
        return False
    if not hmac.compare_digest(token.encode(), text[len("/start pair_"):].encode()):
        return False
    with store.db:
        store.set("owner_id", sender["id"])
        store.set("pair_token", "")
        store.set("pair_until", 0)
    return True


def lookup_connection(store, api, owner, update):
    msg = update.get("business_message", {})
    chat = msg.get("chat", {})
    sender = msg.get("from", {})
    connection = msg.get("business_connection_id")
    if (not owner or not connection or store.get("business_connection_id")
            or chat.get("type") != "private" or not chat.get("id") or chat["id"] == owner
            or sender.get("is_bot") or sender.get("id") not in (owner, chat["id"])
            or not msg.get("message_id") or msg.get("sender_business_bot") or msg.get("sender_chat")
            or msg.get("is_from_offline") or msg.get("is_automatic_forward")):
        return {}
    try:
        info = api.call("getBusinessConnection", business_connection_id=connection)
    except TelegramError as exc:
        if exc.code not in (400, 403):
            raise
        return {}
    return info if info.get("id") == connection and info.get("user", {}).get("id") == owner else {}


def handle_batch(store, api, cfg, me, updates):
    for update in updates:
        offset = update["update_id"] + 1
        if store.get("offset") == str(offset):
            continue
        owner = cfg.owner(store)
        connection = lookup_connection(store, api, owner, update)
        replies = UpdateReplies(store.db, update["update_id"], connection)
        with store.db:
            # Acquire the SQLite writer lock before taking the handler's first
            # read snapshot. Nested mutations and the offset commit together.
            store.set("offset", offset)
            if not owner and try_pair(store, update.get("message", {}), cfg):
                owner = cfg.owner(store)
                replies.call("sendMessage", chat_id=owner, text="Аккаунт привязан. Для создания мероприятия напишите /event.")
            elif owner:
                Bot(store, replies, owner, cfg.owner_username, me, cfg.pdf).handle(update)
    deliver_replies(store.db, api)


def now_string():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def mirror(cfg, stopping):
    store = Store(cfg.db)
    sheets = None
    next_maintenance = next_backup = 0.0
    delay = 2
    try:
        while not stopping.is_set():
            try:
                now = time.time()
                if now >= next_maintenance:
                    store.expire(now)
                    daily(store, cfg.backups)
                    next_maintenance = now + 900
                if not cfg.book or not (cfg.secrets / "google.json").is_file():
                    store.set("google_error", "Для выгрузки укажите SPREADSHEET_ID и файл google.json")
                    stopping.wait(15)
                    continue
                if sheets is None:
                    pinned = cfg.sheet_id or store.get("sheet_id")
                    sheets = Sheets(cfg.secrets / "google.json", cfg.book, pinned,
                                    sheet_title=cfg.sheet_title)
                if not sheets.ready:
                    sheet_id = sheets.setup()
                    store.set("sheet_id", sheet_id)
                    store.set("last_google", now_string())
                if sheets.sync(store):
                    store.set("last_google", now_string())
                if now >= next_backup:
                    daily(store, cfg.backups, sheets)
                    next_backup = now + 900
                if store.get("google_error"):
                    store.set("google_error", "")
                delay = 2
            except (SheetsError, sqlite3.Error, OSError, ValueError) as exc:
                # SheetsError messages are sanitized by our adapter.
                label = str(exc) if isinstance(exc, SheetsError) else type(exc).__name__
                LOG.warning("mirror.retry %s", label)
                try:
                    store.set("google_error", label)
                except sqlite3.Error:
                    pass
                delay = min(delay * 2, 60)
            stopping.wait(delay)
    finally:
        store.close()


def configure_profile(api):
    api.call("setMyDescription", description="Визитка участника мероприятия и актуальное резюме. "
             "После отправки визитки из личного чата владелец сохраняет контакт, мероприятие и ответ "
             "для продолжения знакомства. Сроки хранения и удаление — /privacy.")
    api.call("setMyCommands", commands=[{"command": "start", "description": "Визитка и резюме"},
             {"command": "resume", "description": "Скачать резюме"},
             {"command": "privacy", "description": "Сведения о данных"}])


def serve(cfg, store, stop):
    if not cfg.owner_username and not cfg.owner(store):
        raise ValueError("Укажите OWNER_USERNAME перед первым запуском")
    token = cfg.secret("bot-token")
    if not token:
        raise ValueError("Перед запуском загрузите bot-token во временный каталог SECRETS_DIR")
    if not cfg.pdf.is_file():
        raise ValueError("Укажите путь к PDF резюме в RESUME_PATH")
    api = Telegram(token)
    thread = threading.Thread(target=mirror, args=(cfg, stop), name="google-sync")
    thread.start()
    try:
        username = None
        delay = 2
        while not stop.is_set():
            try:
                if username is None:
                    info = api.call("getMe")
                    if api.call("getWebhookInfo").get("url"):
                        raise ValueError("На этом боте уже активен webhook. Нужен отдельный бот")
                    configure_profile(api)
                    username = info["username"]
                    store.set("bot_username", username)
                updates = api.call("getUpdates", offset=int(store.get("offset", "0")),
                                   timeout=poll_timeout(store.db),
                                   allowed_updates=UPDATES)
                handle_batch(store, api, cfg, username, updates)
                store.set("last_telegram", now_string())
                delay = 2
            except (TelegramError, sqlite3.OperationalError) as exc:
                if isinstance(exc, TelegramError) and exc.code in (401, 404, 409):
                    raise
                LOG.warning("telegram.retry %s", type(exc).__name__)
                stop.wait(max(delay, getattr(exc, "retry_after", 0)))
                delay = min(delay * 2, 60)
    finally:
        stop.set()
        thread.join()


def main():
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser()
    subs = parser.add_subparsers(dest="action")
    subs.add_parser("serve")
    subs.add_parser("pairing-link")
    subs.add_parser("status")
    restore = subs.add_parser("restore-copy")
    restore.add_argument("backup_dir")
    restore.add_argument("new_dir")
    args = parser.parse_args()
    cfg = Config()
    if args.action == "restore-copy":
        print(restore_copy(args.backup_dir, str(cfg.db) + ".deletions", args.new_dir))
        return
    store = Store(cfg.db)
    try:
        if args.action == "status":
            print("Telegram:", store.get("last_telegram", "ещё не было связи"))
            print("Google:", store.get("last_google", "ещё не было связи"))
            print("Очередь:", len(store.pending()), "Причина:", store.get("google_error", "—"))
        elif args.action == "pairing-link":
            print(pair_link(cfg, store))
        else:
            stop = threading.Event()
            for sig in (signal.SIGINT, signal.SIGTERM):
                signal.signal(sig, lambda *_: stop.set())
            serve(cfg, store, stop)
    except (ValueError, TelegramError) as exc:
        parser.exit(1, str(exc) + "\n")
    finally:
        store.close()


if __name__ == "__main__":
    main()
