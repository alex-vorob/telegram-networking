"""Проверка записи знакомства в SQLite и имитаторе Google Sheets."""
from contextlib import closing
from datetime import date
from pathlib import Path
import sys
from unittest.mock import patch

# Этот файл находится в examples/ распакованного репозитория.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from networking.bot import Bot
from networking.store import Store
from tests.test_bot import FakeTelegram
from tests.test_sheets import MemorySheets

OWNER_ID = 10
PEER_ID = 21
CONNECTION_ID = "demo"
EVENT_NAME = "Vibe Coding Party"
SYNTHETIC_REPLY = "Пришлёшь демо?"


def owner_message(text):
    return {"message": {
        "chat": {"id": OWNER_ID, "type": "private"},
        "from": {"id": OWNER_ID},
        "message_id": 1,
        "date": 1,
        "text": text,
    }}


def business_message(sender, message_id, text, reply_to=None):
    message = {
        "business_connection_id": CONNECTION_ID,
        "message_id": message_id,
        "date": message_id,
        "chat": {"id": PEER_ID, "type": "private", "first_name": "Мира"},
        "from": {"id": sender},
        "text": text,
    }
    if reply_to is not None:
        message["reply_to_message"] = {"message_id": reply_to}
    return {"business_message": message}


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def demonstrate(store):
    telegram = FakeTelegram()
    bot = Bot(store, telegram, OWNER_ID, "example_owner", "networking_bot", Path("demo.pdf"))
    bot.handle({"business_connection": {
        "id": CONNECTION_ID, "user": {"id": OWNER_ID}, "is_enabled": True,
    }})
    for text in ("/event", EVENT_NAME, date.today().strftime("%d.%m.%Y")):
        bot.handle(owner_message(text))
    confirm = telegram.last_message()["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    bot.handle({"callback_query": {
        "id": "demo-confirm",
        "from": {"id": OWNER_ID},
        "message": {"chat": {"id": OWNER_ID, "type": "private"}},
        "data": confirm,
    }})

    event = next(item for item in store.events() if item["name"] == EVENT_NAME)
    mark = bot.link_prefix + event["code"]
    card = next(
        payload["text"] for method, payload in telegram.calls
        if method == "sendMessage" and mark in payload.get("text", "")
    )
    bot.handle(business_message(OWNER_ID, 101, card))
    first = store.meetings(PEER_ID)
    require(len(first) == 1 and first[0]["answer"] == "", "Контакт не сохранён до ответа.")

    sheets = MemorySheets()
    require(sheets.sync(store) == 1, "Первая выгрузка не создала строку.")
    meeting_id = first[0]["id"]
    row = store.location(meeting_id)["sheet_row"]
    require(set(sheets.rows) == {1, row} and sheets.rows[row][6] == "",
            "В имитаторе Google Sheets ожидалась одна строка без ответа.")

    bot.handle(business_message(PEER_ID, 102, SYNTHETIC_REPLY, reply_to=101))
    after = store.meetings(PEER_ID)
    require(len(after) == 1 and after[0]["id"] == meeting_id
            and after[0]["answer"] == SYNTHETIC_REPLY, "Ответ не добавлен в прежнюю запись.")
    require(sheets.sync(store) == 1, "Повторная выгрузка не обновила строку.")
    require(store.location(meeting_id)["sheet_row"] == row
            and set(sheets.rows) == {1, row}
            and sheets.rows[row][6] == SYNTHETIC_REPLY, "Ответ не попал в ту же строку таблицы.")


def main():
    with patch("socket.socket.connect", side_effect=AssertionError("Сеть выключена для демонстрации.")):
        with closing(Store(":memory:")) as store:
            demonstrate(store)
    print(f"Создано мероприятие «{EVENT_NAME}».")
    print("Вымышленный контакт сохранён до ответа собеседника.")
    print("Ответ добавлен в ту же запись SQLite и ту же строку имитатора Google Sheets.")


if __name__ == "__main__":
    main()
