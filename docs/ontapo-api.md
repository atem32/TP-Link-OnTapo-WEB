# OnTapo 0.1.0 / Карта API

Проверены публичные методы `OnTapo` и `Device` в опубликованной версии 0.1.0 и изменения на актуальной ветке OnTapo. В Bridge используются документированные методы и обработчики его медиаформата. Облачные результаты upstream относятся к C216 и TC65. Права общего доступа, модель, регион и версия прошивки могут изменять результат вызова. [OnTapo 0.1.0 camera source](https://github.com/noriellecruz/ontapo/blob/bfcf5a4abbf9014dcd59c761f9da7cb5a3bc6e25/src/ontapo/camera.py), [verified upstream capabilities](https://github.com/noriellecruz/ontapo#what-works)

| Public functions | Веб-интерфейс / Integration |
| --- | --- |
| `OnTapo.login`, `send_mfa_code`, `submit_mfa` | TP-Link account, вход и MFA по почте. |
| `OnTapo.to_dict`, `from_dict`, `refresh`, `aclose` | Закрытое хранилище сессии, сериализованное продление и освобождение сетевых ресурсов. |
| `OnTapo.from_token` | Хранимая сессия восстанавливается через `from_dict`. Отдельного ввода облачного токена в панели нет. |
| `OnTapo.cameras`, `device`, `devices` | Обнаружение через `cameras`, привязка типизированного `device` к региональному шлюзу. `devices` дублирует этот сценарий и не даёт выбора шлюза для каждой камеры. |
| `OnTapo.multi_request`, `request`, `Device.call` | Используются внутри типизированных обёрток. Панель не предоставляет произвольный passthrough. |
| `Device.device_info`, `summary`, `capabilities` | Полная прошивка, аппаратная ревизия, модель, компоненты и время последнего успешного чтения. Запросы сохраняются независимо. |
| `Device.supports`, `supports_ptz` | Управление ориентируется на уже прочитанный набор компонентов, включая заявленный `ptz`. |
| `Device.orientation`, `is_flipped` | Переворот, поворот и коррекция оптики из `orientation`. `is_flipped` сокращает тот же результат до булева значения. |
| `Device.timezone`, `camera_now`, `camera_today`, `use_timezone` | Часовой пояс и локальное время через `camera_now`/`timezone`. Текущий день и смена суток вычисляются по этому значению. Индивидуальный часовой пояс IANA применяется только к календарю Bridge. |
| `Device.live_preview` | Непрерывный просмотр через браузерный HLS по запросу, HD/VGA, звук при обнаружении дорожки. Короткий ролик захватывается тем же методом независимо от окна HLS. |
| `Device.snapshot` | Снимок JPEG через облачный HD-просмотр и FFmpeg. |
| `Device.sd_card_status` | Состояние, ёмкость, свободное и занятое место, заполненность, защита от записи, цикл и дата начала записей. |
| `Device.recent_recording_dates`, `recording_dates` | Календарь запрашивает явно выбранный диапазон через `recording_dates`. `recent_recording_dates` формирует диапазон относительно текущего дня и не требует отдельной кнопки. |
| `Device.search_day`, `download` | Просмотр и скачивание MP4 независимо от истории Telegram, фильтр непрерывных записей и событий, ручная доставка через прежнюю очередь. Ручная и фоновая выгрузки используют общий замок камеры. |
| `Device.move_motor`, `pan`, `tilt` | Движения PTZ по осям и шаг 1–150. Интерфейс вызывает `pan`/`tilt`, а API использует `move_motor` для движения по обеим осям. |
| `Device.presets`, `move_to_preset` | Чтение списка позиций и переход к позиции по её ID. |
| `Device.get_patrol_status`, `get_patrol_info`, `get_patrol_action`, `get_target_track` | Состояние, настройки и действие патруля, параметры автосопровождения. Запись этих параметров публичным API не подтверждена. |
| `Device.get_privacy_mode`, `get_day_night_mode` | Текущие параметры приватности и ночного режима. |
| `Device.get_motion_detection`, `get_person_detection`, `get_tamper_detection`, `get_linecrossing_detection`, `get_intrusion_detection` | Конфигурация детекторов и зон по доступности прошивки и аккаунта. |
| `Device.get_notifications`, `get_alert_config` | Push и параметры тревоги. |
| `Device.get_last_alarm` | Последнее событие с отметкой времени. Bridge сохраняет увиденные события отдельно для каждой камеры, показывает последнее на странице камеры и добавляет тип в архив и подписи Telegram при однозначном совпадении. |
| `Device.get_whitelamp_status`, `get_whitelamp_config` | Состояние и параметры прожектора. |
| `Device.get_stream_capability`, `get_circular_recording`, `get_firmware_status` | Характеристики видеопотока, перезапись карты и состояние обновления прошивки. |
| `Device.set_privacy_mode`, `set_day_night_mode`, `set_motion_detection`, `set_notifications` | Изменение блокируется облачным шлюзом в проверенных upstream конфигурациях. Панель показывает значения только для чтения. |
| `Device.reboot` | Обёртка перенесена из Go. Подтверждённой облачной проверки upstream нет. Панель показывает статус «Не проверено» без команды перезагрузки. |
| `Device.get_media_encrypt_key` | Технический getter возвращает секрет медиаканала. Этот ключ не нужен для воспроизведения через OnTapo и не передаётся в браузер. |
| `ontapo.tsdemux.extract_g711_audio` | Декодирование дорожки G.711 по ограниченным блокам TS для HLS, роликов и архива. |
| `relay.request_relay`, `stream.stream_preview`, `stream.download_clip`, `stream.PTSTracker` | Внутренние медиаоперации upstream вызываются через `live_preview` и `download`. Настройки адреса ретранслятора или протокольные команды в панели не выставляются. |

## Ограничения облака / Cloud restrictions

- Фактические ответы модели и аккаунта отображаются как «Работает», «Не проверено», «Не поддерживается», «Ограничено облаком или аккаунтом», «Временно недоступно» или «Нет реализации в OnTapo». Проверка доступных возможностей только читает данные. Первый PTZ-вызов выполняется по явной команде пользователя.
- В текущем OnTapo нет двустороннего аудио, записи параметров патруля, управления обновлением прошивки или подтверждённого управления прожектором. `get_firmware_status` сообщает состояние, а `get_whitelamp_status` читает прожектор.
- `get_last_alarm` предоставляет только последнее событие. Если между опросами произошло несколько событий, предыдущие могут быть пропущены. Готовность записи по-прежнему определяется по индексу microSD. Для события без записи отдельное уведомление Telegram не создаётся.
- Список компонентов не удостоверяет права пользователя с общим доступом. Bridge проверяет конкретный запрос, оставляя живой просмотр и архив доступными для попытки даже при отказе чтения настроек. Компонент PTZ должен быть заявлен камерой, после чего первый выбранный оператором вызов показывает реальное ограничение шлюза или аккаунта.

## Типы событий / Alarm types

| Категория / Category | Подтверждение в OnTapo 0.1.0 / Evidence |
| --- | --- |
| Движение / Motion | Подтверждено опубликованным примером `getLastAlarmInfo` с `last_alarm_type = motion` и временем в Unix-секундах. |
| Человек, животное, автомобиль / Person, animal, vehicle | Переводы подготовлены. Публичный пример OnTapo 0.1.0 не подтверждает значения для этих категорий. |
| Другие типы / Other categories | Код из ответа отображается как неизвестный до подтверждения его значения. Настройки детекторов и тип записи microSD сами по себе не определяют тип события. |

[Пример ответа OnTapo](https://github.com/noriellecruz/ontapo/blob/a387f6abddb72f7e6eea72b374df5ad189da1f5f/docs/research/captured-catalog.json#L454-L471)

## C520WS V2 acceptance

Check the owner and shared accounts separately. Verify discovery, MFA and token rotation, hardware and firmware fields, component flags, HD and VGA decoding, live AAC or private G.711 audio, snapshot and short capture, camera-local midnight, same-day SD index completion, playback and byte-range seeking, account-limited settings, motor direction and preset recall. Test continuous footage, disk-state changes, offline and recovery notifications, manual delivery while the automatic queue is active, and restoring a local Bot API connection. Actual reboot support requires separate model/firmware and cloud verification before the control can be enabled.

Для приёмки на C520WS V2 отдельно проверьте владельца и пользователя с общим доступом, MFA, ротацию сессии, данные прошивки и компонентов, HD/VGA и звук, снимки, PTZ и позиции, живой и архивный просмотр, доступность сегодняшних записей и переключение даты. Необходима проверка оповещений при сбое microSD и отключении камеры, ручной и фоновой доставки, а также реальной отправки через локальный Bot API в назначенную тему.

Для событий C520WS V2 проверьте доступность `get_last_alarm()` для владельца и общего доступа, фактическое время события и его совпадение с границами записи. По возможности отдельно вызовите детекции человека, животного и автомобиля, чтобы подтвердить значения, возвращаемые этой моделью и прошивкой.
