# Обновления OnTapo / OnTapo updates

## Управление из панели

В **Настройки → Библиотека OnTapo** показаны активная версия, версия Tapo Cloud Bridge, зафиксированный выбор и история установки. Нажмите **Проверить PyPI**, выберите версию и откройте **Посмотреть изменения**. Для установки нажмите **Установить выбранную версию** и подтвердите перезапуск. Текущую версию можно переустановить вручную. Если предыдущая версия доступна и проходит проверку, её можно выбрать тем же способом.

Список версий берётся из официального индекса PyPI. Отозванные версии, выпуски без универсального Python 3 wheel и варианты с несовместимым Python или диапазоном Bridge видны с причиной ограничения. Разрешение предварительных выпусков добавляет их в список для ручного выбора. Виджет показывает изменения между тегами OnTapo из журнала изменений. Если соответствующего раздела нет, доступно описание PyPI с явной пометкой. [Индекс PyPI](https://pypi.org/project/ontapo/#history) · [Changelog OnTapo](https://github.com/noriellecruz/ontapo/blob/main/CHANGELOG.md)

- **Ручное подтверждение** включено по умолчанию.
- **Только патчи** ежедневно проверяет новые стабильные версии в той же ветке major.minor.
- **Все стабильные версии** ежедневно проверяет более новые стабильные выпуски. Автоматические режимы не выполняют откат на более раннюю версию и не устанавливают предварительные выпуски. Версия, завершившаяся ошибкой совместимости или запуска, ожидает ручного повтора.

Переключение может прервать открытый видеопоток и потребовать заново войти администратором. Сессия TP-Link, конфигурация, очередь и квитанции доставки остаются в рабочем каталоге. Установщик ждёт завершения выполняющихся доставок перед перезапуском. Если очередь занята дольше контрольного интервала, он завершает попытку без переключения. После запуска заново опрашиваются компоненты обнаруженных камер. Когда аккаунт недоступен, опрос ожидает восстановления сессии.

## Переход с 0.2.2 и последующие обновления Bridge

Для первого обновления с 0.2.2 или более ранней версии используйте `deploy/update.sh` **из распакованного нового выпуска**, а не копию старого скрипта из `/opt`. Он разворачивает новые systemd-юниты и аккаунт staging. Укажите оригинальный архив и его SHA-256 из `SHA256SUMS`.

```bash
sudo bash deploy/update.sh /path/to/tapo-cloud-bridge-v0.3.0.tar.gz "$EXPECTED_SHA256"
```

При последующих обновлениях подходит `/opt/tapo-bridge/current/deploy/update.sh`. Выбор OnTapo сохраняется отдельно от папок релизов Bridge. Если новый Bridge не может использовать выбранную версию, обновление останавливается до переключения приложения. Выберите совместимую версию в панели, затем повторите обновление.

## Изоляция

Веб-сервис передаёт ограниченный JSON-запрос через Unix-сокет, доступный пользователю `tapo-bridge`. Запрос содержит только версию и тип запуска. Помощник независимо загружает wheel с PyPI по HTTPS без перенаправлений и сверяет SHA-256. Установка проверенного wheel, `pip check` и автономный тест API выполняются отдельным системным пользователем под контролем systemd. Установка отключает сеть для Python-процессов staging и использует подготовленный локальный артефакт. Сервис камеры не получает sudo-права или доступ к произвольным командам помощника.

После проверок помощник заменяет ссылку на окружение атомарной операцией и перезапускает только `tapo-bridge.service`. Для активации проверяются HTTP health check и фактически загруженная версия. При ошибке восстанавливается предыдущая ссылка. Boot recovery завершает прерванное переключение. История и фаза операции хранятся в `/var/lib/tapo-ontapo`. [Проверка хешей в pip](https://pip.pypa.io/en/stable/topics/secure-installs/)

Проверка совместимости включает зависимости, импорт, сигнатуры используемых методов и операции сессии без обращения к камере. Эта проверка не заменяет проверку с реальным аккаунтом и прошивкой.

## English

Open **Settings → OnTapo library** to see the running version, the Bridge version, the preserved selection and update history. **Check PyPI** refreshes the official catalog. Select a version to view changes or explicitly confirm an installation, including an older version or a reinstall. The panel marks withdrawn releases, incompatible Python versions and releases without an eligible pure Python wheel. Enable prereleases to make them selectable manually.

The default mode requires confirmation. Automatic patch mode applies newer stable versions from the same major/minor series. Stable mode applies newer compatible stable releases. Both check daily and leave previous unsuccessful candidates for manual review. The version notes show the upstream tagged changelog when available and label any PyPI description as such.

To upgrade from 0.2.2 or earlier, extract the new release and run its `deploy/update.sh` with the original archive and its SHA-256. The extracted script provisions the helper units. Subsequent application upgrades can use the installed updater. The selected OnTapo version is preserved. If the new Bridge cannot use it, the application upgrade stops before activation.

The web service sends a version-only request over a group-restricted Unix socket. A separate system user installs the official SHA-256-verified wheel offline in a candidate environment, then runs `pip check` and an offline API contract test. The controller switches the environment atomically, restarts the single Bridge unit and verifies the version served by its health endpoint. Failed activation restores the prior environment. Camera credentials, the delivery queue, settings and receipts keep their existing storage. The new environment schedules camera capability discovery again. Browser sessions and open live streams can be affected by the restart.
