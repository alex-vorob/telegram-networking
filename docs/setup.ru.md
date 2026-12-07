# Настройка Telegram Networking

[Вернуться к README](../README.ru.md) · [Подключить Google Sheets](google-sheets.ru.md) · [English](setup.md)

## Подготовить бота и настройки

1. Создайте отдельного бота в BotFather и включите **Secretary Mode** в его настройках. [Руководство Telegram](https://core.telegram.org/bots/features#business-bots)
2. Подготовьте Docker Compose из папки проекта.

   ```sh
   umask 077
   mkdir -p data backups
   if [ ! -e .env ]; then
     cp .env.example .env
   fi
   id -u
   id -g
   ```

3. В `.env` укажите свой Telegram username без `@` в `OWNER_USERNAME`. Запишите результаты `id -u` и `id -g` в `SERVICE_UID` и `SERVICE_GID`. С ними контейнер сможет читать подготовленные файлы и писать в `data/` и `backups/`.
4. Положите PDF для выдачи собеседникам в `resume.pdf` рядом с `compose.yaml` или задайте путь через `RESUME_FILE`. Для начала работы без Google Таблицы оставьте `SPREADSHEET_ID` пустым.

## Передать секреты при запуске

Храните токен бота и JSON-ключ Google в зашифрованном хранилище, например в Связке ключей macOS или системном хранилище Linux. Перед запуском создайте в памяти каталог с правами `0700` и извлеките в него секреты с правами `0600`. Compose получает путь к каталогу через `CREDENTIALS_DIR` и подключает его только для чтения.

На Linux пример ниже использует `secret-tool` и разблокированное хранилище Secret Service. Для каталога в памяти используйте `tmpfs` с отключённой для него подкачкой или с зашифрованной подкачкой на хосте. Сохраните токен один раз, введя его по приглашению команды. [Руководство secret-tool](https://manpages.debian.org/trixie/libsecret-tools/secret-tool.1.en.html) · [Документация tmpfs](https://docs.kernel.org/filesystems/tmpfs.html)

```sh
secret-tool store --label="Telegram Networking bot" service telegram-networking account bot-token
```

Подготовьте каталог в памяти и запустите сервис в той же оболочке.

```sh
umask 077
CREDENTIALS_DIR=$(mktemp -d /dev/shm/telegram-networking.XXXXXX) &&
  export CREDENTIALS_DIR &&
  secret-tool lookup service telegram-networking account bot-token > "$CREDENTIALS_DIR/bot-token" &&
  test -s "$CREDENTIALS_DIR/bot-token" &&
  docker compose up -d --build
```

На macOS извлеките токен из Связки ключей в каталог на RAM-диске. Для Docker Desktop этот каталог должен быть доступен как bind mount. При запуске через `python -m networking` передайте путь к тому же каталогу в `SECRETS_DIR`, укажите `RESUME_PATH` и передайте остальные настройки через окружение. Compose загружает `.env` автоматически.

После остановки бота удалите временный каталог с ключами. После перезагрузки хоста извлеките ключи заново. Для автоматического запуска настройте выдачу секретов в память перед запуском контейнера.

## Привязать аккаунт и проверить один чат

1. Выполните команды в той же оболочке. Когда в статусе появится время связи с Telegram, получите одноразовую ссылку.

   ```sh
   docker compose exec telegram-networking python -m networking status
   docker compose exec telegram-networking python -m networking pairing-link
   ```

2. Откройте ссылку со своего аккаунта и нажмите **Старт**. Ссылка действует 15 минут.
3. В настройках автоматизации личного Telegram подключите бота и разрешите ему доступ к одному тестовому личному чату. [Подключение бота к аккаунту](https://core.telegram.org/bots/features#business-bots)
4. Создайте тестовое мероприятие через `/event` и отправьте визитку в этом чате. Откройте `/meetings` в чате с ботом и убедитесь, что встреча появилась до ответа. Попросите тестового собеседника отправить короткий обычный текст. Если подключены Google Sheets, проверьте, что ответ появился в той же строке тестового листа.

## Данные и резервные копии

SQLite хранится в `data/`, локальные снимки — в `backups/`. Перед обработкой реальных переписок разместите обе папки на зашифрованном хранилище и держите ключ шифрования отдельно от данных. Ограничьте доступ бота нужными чатами. [Требования Telegram к хранению данных](https://telegram.org/tos/bot-developers#4-4-best-security-practices)

Локальные данные и PDF исключены из Git и контекста сборки образа. Рабочие копии ключей находятся в отдельном каталоге в памяти. Для восстановления сохраните актуальный журнал `data/contacts.sqlite.deletions` вместе с резервными копиями. По этому журналу восстановление исключает ранее удалённые встречи.

## Проверить сборку и тесты

Выполните из папки проекта. Команда `compose config` проверяет конфигурацию и не запускает контейнер.

```sh
python -m unittest discover -q
CREDENTIALS_DIR=/dev/shm/telegram-networking-check docker compose config --quiet
```
