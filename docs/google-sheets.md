# Sync to Google Sheets

[Back to the README](../README.md) · [Set up the bot](setup.md) · [Русский](google-sheets.ru.md)

The bot saves meetings in SQLite. When Google Sheets sync is enabled, it adds a row for each meeting and updates that row after a reply. You can fill in the Company (`Компания`), Role (`Роль`), Conversation notes (`О чём поговорили`), and Next step (`Следующий шаг`) columns yourself.

## Connect a spreadsheet

Get the other person's permission before sharing their data with Google. Leave automatic sync off while you collect permission. [Telegram Business bot terms](https://telegram.org/tos/bot-developers#5-4-telegram-business)

1. Create a private Google spreadsheet. Enable the Google Sheets API in your Google Cloud project, create a service account, and grant it Editor access to the spreadsheet. [Google service accounts](https://cloud.google.com/iam/docs/service-account-overview)
2. Store the complete JSON key in an encrypted secret store. Before startup, retrieve it as `google.json` with mode `0600` in the same in-memory directory as the temporary Telegram token. [Set up the credentials directory](setup.md#provide-secrets-at-startup)
3. Set `SPREADSHEET_ID` in `.env` to the ID between `/spreadsheets/d/` and `/edit` in the spreadsheet URL.
4. For a new setup, set `SHEET_TITLE=Contacts` in `.env` and leave `SHEET_ID` empty. The bot creates the **Contacts** tab or reuses one with that title and the expected columns. To use an existing tab, set `SHEET_ID` to its numeric `gid` and rename the tab in Google Sheets if needed. The bot keeps using the same tab after a rename.
5. In the shell where `CREDENTIALS_DIR` is set, run `docker compose up -d` to apply the settings.

If Google is temporarily unavailable, new data stays in SQLite and the bot retries the sync. Use `/status` to see the last successful Google connection and the number of pending operations. Leave `SPREADSHEET_ID` empty to use SQLite alone.

## Test the sync in a separate spreadsheet

1. Start with a fresh local database, a separate Google spreadsheet, and fictional data. Create a test event and send the card in a private test chat the bot can access.
2. Verify that the sheet contains one row for the meeting and that the reply cell is empty. Add a note in the Next step column (`Следующий шаг`).
3. Have the other person send a regular text message. Check that the message appears in the same row and your note stays in place.
4. Find the meeting ID with `/meetings`, then run `/delete ID` and confirm. Check that the meeting data is gone from the spreadsheet.
