"""Queue each Telegram reply in the transaction that acknowledges its incoming update."""
import json
import logging
import math
import time

from .transport import TelegramError

LOG = logging.getLogger("networking")

# A deferred message holds later replies to its chat. Callback acknowledgements
# have no chat_id and can expire independently of the message they accompany.
READY = """
    FROM telegram_outbox q WHERE due IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM telegram_outbox previous
        WHERE previous.chat_id=q.chat_id AND previous.id<q.id)
"""


class UpdateReplies:
    def __init__(self, db, update_id, connection):
        self.db = db
        self.update_id = update_id
        self.connection = connection

    def call(self, method, **params):
        if method == "getBusinessConnection":
            return self.connection
        if method not in ("sendMessage", "answerCallbackQuery"):
            raise ValueError(f"Неизвестная операция ответа: {method}")
        self._add(method, params)

    def document(self, chat_id, path):
        self._add("sendDocument", {"chat_id": chat_id, "path": str(path)})

    def _add(self, method, params):
        self.db.execute("INSERT INTO telegram_outbox(update_id,chat_id,method,params) VALUES (?,?,?,?)",
                        (self.update_id, params.get("chat_id"), method, json.dumps(params, ensure_ascii=False)))


def poll_timeout(db):
    due = db.execute("SELECT MIN(due) " + READY).fetchone()[0]
    return 15 if due is None else max(0, min(15, math.ceil(due - time.time())))


def _discard_interrupted(db):
    # Once an HTTP request may have reached Telegram we cannot safely repeat it.
    # The single sender has no request in flight between delivery passes. This
    # also releases its chat after a failed local acknowledgement following HTTP.
    if not db.execute("SELECT 1 FROM telegram_outbox WHERE due IS NULL LIMIT 1").fetchone():
        return
    LOG.warning("telegram.reply_interrupted")
    with db:
        db.execute("""DELETE FROM telegram_outbox WHERE update_id IN (
            SELECT update_id FROM telegram_outbox WHERE due IS NULL AND method<>'answerCallbackQuery')""")
        db.execute("DELETE FROM telegram_outbox WHERE due IS NULL")


def deliver_replies(db, api):
    _discard_interrupted(db)
    # A failed connection can take longer than the retry delay. Give polling a
    # turn even with several unavailable chats or a backlog after downtime.
    cutoff = time.time()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        # Commit the claim before HTTP. A crash with due=NULL means delivery is unknown.
        with db:
            item = db.execute("""UPDATE telegram_outbox SET due=NULL WHERE id=(
                SELECT q.id """ + READY + """ AND due<=? ORDER BY q.id LIMIT 1)
                RETURNING id, update_id, method, params""", (cutoff,)).fetchone()
        if item is None:
            return
        method, params = item["method"], json.loads(item["params"])
        for attempt in range(2):
            try:
                if method == "sendDocument":
                    api.document(**params)
                else:
                    api.call(method, **params)
            except TelegramError as exc:
                if attempt == 0 and exc.before_send:
                    continue
                if exc.code == 429 or exc.before_send or exc.code == 401:
                    delay = max(1, exc.retry_after) if exc.code == 429 else 3
                    db.execute("UPDATE telegram_outbox SET due=? WHERE id=?", (time.time() + delay, item["id"]))
                    if exc.code == 401:
                        raise
                    break
                LOG.warning("telegram.reply_failed %s HTTP %d", method, exc.code)
            except OSError:
                LOG.warning("telegram.file_unavailable %s", method)
            else:
                db.execute("DELETE FROM telegram_outbox WHERE id=?", (item["id"],))
                break
            # Follow-on instructions in this update can depend on the first send.
            if method == "answerCallbackQuery":
                db.execute("DELETE FROM telegram_outbox WHERE id=?", (item["id"],))
            else:
                db.execute("DELETE FROM telegram_outbox WHERE update_id=?", (item["update_id"],))
            break
