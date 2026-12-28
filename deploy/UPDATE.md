# Обновление и откат КРБ на Linux

Для администратора с sudo. Команды рассчитаны на Bash, стандартный путь базы /opt/krb-bot/data/krb.sqlite3, пользователя krbbot и службы из deploy. Проверьте путь у владельца до остановки. Если он другой, адаптируйте команды. Секреты остаются в закрытом EnvironmentFile. Не печатайте его содержимое и не загружайте его через shell.

### Контрольные точки

- До переключения проверьте свободное место под окружение, снимок и две восстановленные базы. На время обновления запретите одновременную выкладку другим оператором. Убедитесь, что никто не запускает polling вручную.
- Пока новый релиз работает только с учебной копией, для отмены достаточно запустить прежнюю службу и таймер. При ошибке до создания снимка проверьте журнал и оставьте исправную рабочую БД на месте.
- После переключения кода и до первого запуска очереди можно вернуть прежнюю версию с предрелизным снимком. После запуска требуется сверка изменений с момента снимка. Если их нельзя восстановить, сохраните более новую БД и привлеките разработчика для исправления схемы.
- Остановите обновление при ошибках миграции, повторных рестартах или неверной маршрутизации. Старое окружение и копии остаются до приёмки.

### Как проверить результат и передать смене

В журнал обслуживания заносите время МСК, номер предыдущего и нового релиза, версию схемы, путь к закрытой копии, результат проверки и решение о запуске. Телефоны, токены и тексты заявок в журнал не переносите. Если новая версия остановилась после серии ошибок, сначала проверьте состояние всех служб:

```bash
sudo systemctl show krb-bot.service -p ActiveState -p Result -p NRestarts
sudo systemctl list-timers krb-backup.timer
sudo journalctl -u krb-bot.service -u krb-bot-alert.service -u krb-backup.service -u krb-backup-alert.service --no-pager -n 40
```

Если автоматические перезапуски продолжаются, остановите службу на время исправления. При штатном обновлении и исправной базе команда остановки не должна вызывать аварийное оповещение.

### Подготовить релиз

Получите проверенную версию кода с миграциями и requirements.txt. Храните предыдущие app и .venv вместе. Зависимости устанавливайте в окончательный путь окружения, поскольку исполняемые скрипты venv содержат абсолютные пути. Перед первым обновлением подготовьте каталог releases с доступом на чтение и исполнение для krbbot. Пример для новой версии в отдельной директории с проверенным исходным кодом, без данных и .env:

```bash
set -eu
root=/opt/krb-bot
release="$root/releases/$(date -u +%Y%m%dT%H%M%SZ)"
sudo install -d -m 0755 "$root/releases" "$release"
sudo cp -R app "$release/app"
sudo cp requirements.txt "$release/"
sudo python3.12 -m venv "$release/.venv"
sudo "$release/.venv/bin/python" -m pip install -r "$release/requirements.txt"
sudo -u krbbot "$release/.venv/bin/python" -B -c 'import aiogram, aiosqlite, openpyxl'
cd "$root"
```

Проверьте доступность каталога для krbbot и права на миграции. Сохраните путь release в журнале обслуживания. При смене переменных или unit-файлов сохраните их предыдущие версии отдельно с исходными правами. Пакеты устанавливать из доверенного источника.

### Снять копию и проверить миграции до запуска

В согласованное окно остановите приём. Сначала дождитесь окончания операций, проверьте очередь и статусы с неопределённым исходом. Остановите таймер и бота. Если служба копирования ещё работает, дождитесь её завершения. При ошибке любой команды остановитесь и проверьте состояние.

```bash
sudo systemctl stop krb-backup.timer krb-bot.service
sudo systemctl start krb-backup.service
sudo systemctl show krb-backup.service -p Result
sudo journalctl -u krb-backup.service -n 5 --no-pager
```

Сверьте время успешного завершения и имя снимка в журнале. Укажите его вместо ПУТЬ_СНИМКА. Оставьте снимок отдельно от ротации. Проверка миграции выполняется только на восстановленной копии.

```bash
snap=ПУТЬ_СНИМКА
case_dir=$(sudo -u krbbot mktemp -d "$root/data/upgrade-XXXXXXXX")
sudo -u krbbot install -m 0600 "$snap" "$case_dir/before.sqlite3"
sudo -u krbbot .venv/bin/python -B -m app.services.backup --restore "$case_dir/before.sqlite3" "$case_dir/check"
cd "$release"
sudo -u krbbot env DATABASE_PATH="$case_dir/check/restored.sqlite3" BACKUP_DIR="$case_dir/check/backups" BOT_TOKEN=123:offline ADMIN_IDS=10 ACCESS_MODE=open STORAGE_CHAT_ID=-100123 NEWS_TOPIC_ID=1 INFO_TOPIC_ID=2 SYSTEM_TOPIC_ID=3 .venv/bin/python -B -m app.main --init-db
cd "$root"
```

Проверьте новую версию с рабочими параметрами через отдельный запуск systemd. Убедитесь, что команду выполняете на сервере с systemd и корневым доступом. Если конфигурация не прошла, прежние файлы ещё на месте.

```bash
sudo systemd-run --wait --collect -p User=krbbot -p WorkingDirectory="$release" -p EnvironmentFile="$root/.env" "$release/.venv/bin/python" -B -m app.main --check-config --production
sudo install -d -m 0755 "$release/previous"
sudo mv app "$release/previous/app"
sudo mv .venv "$release/previous/.venv"
sudo ln -s "$release/app" app
sudo ln -s "$release/.venv" .venv
```

При первом обновлении старое окружение, созданное под /opt/krb-bot/.venv, снова заработает по этому пути после возврата. При следующих обновлениях mv сохраняет ссылки на старый релиз. При частичном сбое верните только фактически перемещённые файлы. Сверьте установленные службы с deploy, при изменении обновите их и выполните sudo systemctl daemon-reload.

```bash
sudo systemctl start krb-bot.service
sudo systemctl show krb-bot.service -p ActiveState -p MainPID -p NRestarts
sudo journalctl -u krb-bot.service -n 15 --no-pager
sudo systemctl start krb-backup.timer
```

Проверьте стабильность PID через минуту, отсутствие конфликтов polling и статус очереди. Проверьте /menu с тестового аккаунта при приёмке. Учитывайте, что после старта бот сразу может принять обновления или начать доставку.

### Вернуть прошлую версию

Остановите службы и сохраните текущее состояние базы с WAL и SHM по инструкции README. Если после обновления могли поступить заявки, отзывы согласий или начаться отправки, сначала выполните сверку из раздела восстановления README. Откат старой базы без сверки может вернуть удалённые контакты и вызвать повторную отправку. При совместимой схеме и подтверждённой совместимости можно оставить более свежую базу. Для 011 → 010 требуется снимок до миграции. Команды ниже рассчитаны на тот же сеанс с переменными root, release и case_dir. Если сеанс прерван, восстановите пути по журналу обслуживания и проверьте их.

```bash
cd "$root"
sudo systemctl stop krb-backup.timer krb-bot.service
sudo -u krbbot .venv/bin/python -B -m app.services.backup --restore "$case_dir/before.sqlite3" "$case_dir/rollback"
sudo -u krbbot mkdir -m 0700 "$case_dir/failed"
```

После разрешения на замену базы, сверки и проверки отсутствия открытых соединений, включая службу backup:

```bash
for suffix in "" -wal -shm -journal; do
    file="data/krb.sqlite3$suffix"
    if sudo test -e "$file"; then sudo mv "$file" "$case_dir/failed/"; fi
done
sudo mv "$case_dir/rollback/restored.sqlite3" data/krb.sqlite3
sudo test "$(readlink app)" = "$release/app"
sudo test "$(readlink .venv)" = "$release/.venv"
sudo mv app "$release/failed-app-link"
sudo mv .venv "$release/failed-venv-link"
sudo mv "$release/previous/app" app
sudo mv "$release/previous/.venv" .venv
sudo systemctl reset-failed krb-bot.service
sudo systemctl start krb-bot.service
sudo systemctl status krb-bot.service --no-pager
sudo systemctl start krb-backup.timer
```

Если менялись конфигурация или службы, восстановите их до запуска и перечитайте настройки systemd. После проверки назначьте срок удаления защищённых снимков и учебных каталогов с учётом правил хранения данных.
