# Telegram Bot API Server

Bridge supports the public Bot API up to 50 MB and the official self-hosted server with `--local` up to 2000 MB. The configured byte ceilings use decimal MB. Both modes use streaming multipart upload with known content length. Camera-specific chat IDs and topics use the same persistent queue and per-part delivery confirmations. [Bot API limits](https://core.telegram.org/bots/api#using-a-local-bot-api-server), [official server](https://github.com/tdlib/telegram-bot-api)

## Установка на Debian 13

1. Авторизуйтесь на [my.telegram.org](https://my.telegram.org/) и откройте **API development tools**. Создайте приложение для получения API ID и API Hash. Это учётные данные приложения Telegram. Токен бота выдаёт BotFather отдельно. [Получение API ID](https://core.telegram.org/api/obtaining_api_id)
2. По желанию установите официальный сервер в том же LXC.

   ```bash
   sudo bash deploy/install-telegram-bot-api.sh
   ```

   Скрипт собирает зафиксированный исходный код Telegram Bot API и соответствующий подмодуль TDLib. По умолчанию сборка использует один поток. `TELEGRAM_BUILD_JOBS` регулирует параллельность сборки. Скрипт запросит API ID и API Hash и сохранит их в закрытом файле `/etc/telegram-bot-api/credentials`. Сервис слушает `http://127.0.0.1:8081` с флагом `--local`.

3. Проверьте endpoint кнопкой **Проверить сервер** до переключения. Для другого хоста введите HTTPS-адрес за доверенным обратным прокси. HTTP разрешён только на loopback. Удалённый HTTPS-прокси должен принимать тело до 2000 MB плюс multipart-заголовки, пропускать поток без буферизации и поддерживать длительный тайм-аут ответа. Отключите журналирование URL запросов Telegram у прокси, поскольку токен присутствует в пути запроса.
4. На текущем API выберите **Выйти из текущего Bot API** и подтвердите вызов `logOut`. Bridge приостанавливает доставку до сохранения следующего сервера и не вызывает `logOut` при обычном редактировании настроек. Если бот применяется другими программами, согласуйте их остановку и перенос вебхука или обработчика. После выхода из публичного API локальный сервер доступен сразу, а вход обратно в публичный API может быть недоступен 10 минут. [Telegram logOut](https://core.telegram.org/bots/api#logout), [перенос бота](https://github.com/tdlib/telegram-bot-api#moving-a-bot-to-a-local-server)
5. Выберите локальный режим, сохраните адрес и лимит, подтвердив смену API. Проверьте имя бота через **Проверить токен бота**, затем отправьте тестовое сообщение и видео. Для возврата выполните явный выход с текущего сервера и сохраните публичный режим. При использовании официальной команды `close` для переноса данных между локальными серверами выполните процедуру из документации сервера.

Чтобы готовить ролики около 2 GB, выделите около 5 GiB временного места плюс свободный резерв. При ремультиплексировании исходный TS и выходной MP4 некоторое время лежат рядом. Установка локального сервера не меняет заданный лимит диска Bridge. Уже подтверждённые части при смене API не пересылаются. Если подготовленная часть больше нового лимита, она остаётся в истории с явной ошибкой. В публичном режиме её можно подготовить повторно с меньшим лимитом, если ни одна часть этого задания ещё не подтверждена.

## Debian 13 installation and migration

1. Create a Telegram application under **API development tools** at [my.telegram.org](https://my.telegram.org/) and obtain an API ID and API Hash. The bot token comes separately from BotFather. [Official API ID instructions](https://core.telegram.org/api/obtaining_api_id)
2. Run `sudo bash deploy/install-telegram-bot-api.sh` if you want to host the upstream server in the same container. It builds a pinned upstream revision and TDLib with one build job by default, prompts for the API credentials and starts a systemd service bound to `http://127.0.0.1:8081` with `--local`. `TELEGRAM_BUILD_JOBS` sets build parallelism. API credentials live in a root-only environment file. Application logs for this server are disabled in the provided unit to avoid exposing token-bearing request URLs.
3. Use **Check server** before switching. HTTP is accepted on loopback. Use a trusted HTTPS proxy for a server on another host. Configure the reverse proxy to stream the request body, allow more than 2000 MB including multipart headers, allow long responses and omit raw Telegram request URLs from access logs.
4. On the active Bot API, choose **Log out of current Bot API** and confirm. This pauses Bridge delivery, then calls `logOut` on the old endpoint only. Coordinate the webhook or updates consumer if other applications share the bot. Telegram allows immediate login on a local server after cloud logout and blocks a return to the cloud for 10 minutes. [Telegram logOut](https://core.telegram.org/bots/api#logout), [official bot migration](https://github.com/tdlib/telegram-bot-api#moving-a-bot-to-a-local-server)
5. Select the local endpoint, set its size limit and confirm the switch. **Check bot token** invokes `getMe` on the active endpoint. Send a test message and a short test video. Switching back also requires an explicit logout and confirmation. Consult the official `close` procedure if migrating bot state between two local servers.

To prepare files approaching 2 GB, allocate about 5 GiB of spool space plus free reserve on the volume. The relay TS and remuxed MP4 briefly coexist. The installer does not change Bridge disk quotas. Confirmed parts persist across API switches. If an already prepared part exceeds the new limit, the job is marked oversize. A job with no confirmed parts can be prepared again at the smaller limit.
