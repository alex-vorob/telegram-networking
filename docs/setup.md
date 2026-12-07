# Set up Telegram Networking

[Back to the README](../README.md) · [Connect Google Sheets](google-sheets.md) · [Русский](setup.ru.md)

## Prepare the bot and configuration

1. Create a dedicated bot in BotFather and enable **Secretary Mode** in its settings. [Telegram's bot guide](https://core.telegram.org/bots/features#business-bots)
2. From the project directory, prepare the folders and configuration for Docker Compose.

   ```sh
   umask 077
   mkdir -p data backups
   if [ ! -e .env ]; then
     cp .env.example .env
   fi
   id -u
   id -g
   ```

3. Set `OWNER_USERNAME` in `.env` to your Telegram username without the `@`. Set `SERVICE_UID` and `SERVICE_GID` to the results of `id -u` and `id -g` so the container can read the files and write to `data/` and `backups/`.
4. Save the CV you want to share as `resume.pdf` alongside `compose.yaml`, or set `RESUME_FILE` to its path. Leave `SPREADSHEET_ID` empty to start without Google Sheets.

## Provide secrets at startup

Store the bot token and Google JSON key in an encrypted secret store such as macOS Keychain or your Linux keyring. Before startup, create an in-memory directory with mode `0700` and retrieve the secrets as files with mode `0600`. Compose takes the directory path from `CREDENTIALS_DIR` and mounts it read-only.

The Linux example uses `secret-tool` with an unlocked Secret Service keyring. Use a `tmpfs` mount with swap disabled for that mount, or use encrypted swap on the host. Run this command once and enter the token when prompted. [secret-tool manual](https://manpages.debian.org/trixie/libsecret-tools/secret-tool.1.en.html) · [tmpfs documentation](https://docs.kernel.org/filesystems/tmpfs.html)

```sh
secret-tool store --label="Telegram Networking bot" service telegram-networking account bot-token
```

Prepare the in-memory directory and start the service in the same shell.

```sh
umask 077
CREDENTIALS_DIR=$(mktemp -d /dev/shm/telegram-networking.XXXXXX) &&
  export CREDENTIALS_DIR &&
  secret-tool lookup service telegram-networking account bot-token > "$CREDENTIALS_DIR/bot-token" &&
  test -s "$CREDENTIALS_DIR/bot-token" &&
  docker compose up -d --build
```

On macOS, retrieve the token from Keychain into a directory on a RAM disk. If you use Docker Desktop, make the directory available as a bind mount. To run `python -m networking` directly, set `SECRETS_DIR` to that directory and set `RESUME_PATH`. Pass the other settings through the environment. Compose loads `.env` automatically.

After stopping the bot, remove the temporary directory. Retrieve the secrets again after a host reboot. For unattended startup, configure the host to retrieve them into memory before starting the container.

## Pair your account and test one chat

1. Run these commands in the same shell. Wait until the status shows a Telegram connection timestamp before generating the one-time pairing link.

   ```sh
   docker compose exec telegram-networking python -m networking status
   docker compose exec telegram-networking python -m networking pairing-link
   ```

2. Open the link from your account and tap **Start**. The link expires after 15 minutes.
3. In your Telegram account's chat automation settings, connect the bot and grant it access to one private test chat. [Connect a bot to your Telegram account](https://core.telegram.org/bots/features#business-bots)
4. Create a test event with `/event` and send the card in that chat. Send `/meetings` to the bot to check that the meeting appears before any reply. Have the other person send a short text message. If Google Sheets is connected, check that the reply appears in the same row of the test sheet.

## Data and backups

The SQLite database lives in `data/`, and local snapshots are stored in `backups/`. Put both directories on encrypted storage before handling real conversations. Keep the encryption key separate from the data and give the bot access only to the chats it needs. [Telegram's data storage requirements](https://telegram.org/tos/bot-developers#4-4-best-security-practices)

Git and the Docker build context exclude local data and PDFs. Temporary copies of credentials live in a separate in-memory directory. Keep the current deletion log at `data/contacts.sqlite.deletions` with your backups so restoring a snapshot excludes previously deleted meetings.

## Run the checks

Run the commands from the project directory. The `compose config` command validates the configuration without starting a container.

```sh
python -m unittest discover -q
CREDENTIALS_DIR=/dev/shm/telegram-networking-check docker compose config --quiet
```
