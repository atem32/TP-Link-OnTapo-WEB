# Recording discovery / Обнаружение записей

## Upstream evidence

OnTapo 0.1.0 exposes `OnTapo.cameras()`, `OnTapo.device()`, `Device.camera_now()`, `Device.search_day()`, and `Device.download()`. `search_day()` sends `searchVideoOfDay` for one camera-local calendar date. `Clip` contains the start, end and video type. It contains no finalization flag. The README shows a same-day query and upstream live tests verify recording search and relay download on the TC65. [OnTapo v0.1.0 source](https://github.com/noriellecruz/ontapo/blob/b45f04e557b04ae2c2d4c07c7f7b88b0f5642048/src/ontapo/camera.py#L372), [OnTapo README](https://github.com/noriellecruz/ontapo#what-works)

The separate tapo-sd-archiver implementation also reads the SD index and downloads through OnTapo. Its daily archive loop filters out the current camera-local day, so it does not establish same-day behavior. Tapo Cloud Bridge uses its own polling, SQLite queue, web UI and deployment. [tapo-sd-archiver archive loop](https://github.com/milkycloud-dev/tapo-sd-archiver/blob/33796a4197b343aca4ee9e642b310710418f5e86/live.py#L226)

## Правило обработки текущего дня

1. Поиск выполняется через `search_day(camera_local_date, as_utc=True)` для сегодняшнего и вчерашнего дней. Сохранённый курсор добавляет старые пропущенные дни. Даты запроса локальные, а время начала сегментов хранится в UTC.
2. Ключ записи состоит из идентификатора камеры и Unix-времени начала. Если конец меняется до постановки в очередь, подтверждение стабильности начинается заново. Исчезнувшая из индекса запись тоже требует новой проверки при появлении.
3. По умолчанию запись ставится в очередь, когда время конца одинаково в двух успешных опросах с разницей не менее 30 секунд и с момента окончания прошло не менее 90 секунд. После скачивания проверяется фактическая длительность, а выходной контейнер MP4 обрезается по запрошенному интервалу с учётом временных границ видеокадров.
4. Перезапуск или повторный импорт не создаёт дубликат для того же начала сегмента. Это соответствует идентификатору воспроизведения, который использует OnTapo. Непрерывная запись, которую конкретная прошивка держит одним растущим сегментом, будет ожидать закрытия этого сегмента.

На симуляторе проверены публикация сегмента сегодня, изменение конца, исчезновение сегмента из индекса, граница часового пояса, начальная отсечка архива и догоняющий опрос. На C520WS V2 нужно замерить задержку появления в индексе и убедиться, что для непрерывной записи и записей по движению два совпадающих ответа с паузой отражают закрытие сегмента. Если прошивка публикует индекс только после полуночи, приложение получит сегменты при запросе вчерашнего дня после смены даты. Записи, перезаписанные на microSD за время простоя, недоступны для догоняющего опроса.

## Same-day selection

The scanner asks `search_day()` for today and yesterday in the camera's calendar, with timestamps returned in UTC. A persistent cursor visits missed days. Within one camera, the segment start is the identity. An end-time change or an entry disappearing from the index resets confirmation. The default gate is two matching observations at least 30 seconds apart, at least 90 seconds after the reported end. FFprobe verifies the retrieved duration before and after remuxing. The cloud index has no finalization flag, so timing behavior remains firmware-dependent.

The automated suite exercises growing, disappearing and stable entries, camera-local dates, explicit archive approval, restart deduplication and recovery. Hardware acceptance should check real index latency and end-time stability for both continuous and event recordings on the C520WS V2. Firmware that waits until midnight to expose a day's index is handled by the next day's scan of yesterday. Footage overwritten by the microSD loop while the bridge was offline cannot be retrieved.

## Architecture / Архитектура

`cloud.py` управляет сессией через публичный API OnTapo. Опрос не ждёт выгрузку видео. Длительное воспроизведение выполняется в подпроцессе с файловым лимитом, и токен передаётся по stdin. SQLite хранит состояние камеры, наблюдения, очередь и подтверждения отдельных частей. `service.py` управляет очередью, `media.py` подготавливает файлы, `telegram.py` использует публичный Bot API, а FastAPI обслуживает панель и health check.

The cloud adapter centralizes token rotation. Operation-scoped OnTapo sessions avoid concurrent mutation of one client. A resource-bounded subprocess downloads one recording at a time without delaying metadata polls. SQLite transactions persist upload intent and part confirmations. The static web panel uses only local resources and talks to the FastAPI admin API.
