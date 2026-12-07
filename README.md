# Telegram Networking

**Share your CV in Telegram and keep track of the people you meet.**

**English** · [Русский](README.ru.md)

Send a business card in a private chat. The bot saves the contact and the event as soon as you send it. If the person replies, the bot adds their message to the same record. See your contacts in Telegram or in a connected Google spreadsheet.

[See an example](#how-it-works) · [Run the demo](#demo-without-credentials) · [Set up your bot](#run-your-own-bot) · [FAQ](#faq)

## How it works

You meet Mira at Vibe Coding Party and talk about a tool you built for reviewing user interviews. She scans the QR code for your Telegram profile. You send your card in the chat, and she asks for the demo.

![Mira asks for the demo after receiving a business card with a CV link.](docs/images/telegram-chat.en.png)

With Google Sheets connected, Mira gets a row in the **Contacts** tab as soon as you send your card. When she replies, the bot fills in the reply cell and keeps your note to send the demo.

![The same row before and after Mira replies. The note “Send the demo” stays in place.](docs/images/sheets-row.en.png)

*The conversation is fictional. The illustration uses English labels. The bot's messages and spreadsheet column headers are in Russian.*

### Save your first contact

1. Send `/event` to the bot. Enter the event name and date, then confirm.
2. Copy the card the bot sends you. Add a line about what you do or what you offered to share. Keep the greeting and CV link from the template so the bot can identify the event.
3. Send the card as a regular message in a private chat the bot can access. To reuse the card, save it as a Telegram Quick Reply and select it by typing `/`. [Telegram Quick Replies](https://core.telegram.org/api/business#quick-reply-shortcuts)
4. Send `/meetings` to the bot or open the **Contacts** tab if you followed the English Google Sheets setup.

| Command | What it does |
| --- | --- |
| `/event` | Creates an event and generates a card |
| `/meetings` | Lists your most recent saved meetings |
| `/note ID` | Adds text to a meeting record |
| `/correct ID` | Changes the event associated with a meeting |
| `/delete ID` | Deletes a meeting after confirmation |
| `/status` | Shows Telegram connectivity and sync status |
| `/resume`, `/privacy` | Let visitors download your CV or find out how their data is handled |

## Demo without credentials

The offline demo saves a meeting in SQLite, copies it to a simulated Google spreadsheet, then updates the same row after a reply. Once the dependencies are installed, the demo runs without a network connection.

Run these commands from the project directory on Linux or macOS with Python 3.14.

```sh
python3.14 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python examples/offline_demo.py
```

## Run your own bot

You need Docker with Compose, a bot registered with BotFather, access to Telegram's chat automation settings, and a CV as a PDF. Start by testing the setup in one private chat.

- [Setup, credentials, and backups](docs/setup.md) covers deployment, account pairing, and data storage.
- [Connect Google Sheets](docs/google-sheets.md) covers worksheet setup and how to test adding, updating, and deleting a row.

Keep the Telegram token and Google service account JSON key in an encrypted secret store. At startup, Compose mounts temporary copies from an in-memory directory as read-only.

## FAQ

**Where does the QR code take people?**

To your personal Telegram profile. The link in the card opens the bot, where people can download your CV.

**When is a contact saved?**

As soon as you send the card in a private chat the bot can access. The reply field is empty at that point.

**Does the other person need to tap Reply or send `+`?**

A regular text message in the same chat after the card is enough for the first reply. A direct reply to the card also works later.

**Can I use it without Google Sheets?**

Yes. The bot stores meetings in SQLite and lists them in Telegram through `/meetings`. Google Sheets gives you a spreadsheet view and space for your own notes.

**Why isn't a meeting showing up?**

Check that the bot can access the private chat and that the card contains the original greeting and link. If the meeting already appears in `/meetings`, use `/status` to check the sync queue.
