# КРБ · первое развёртывание на виртуальной машине организации

Сначала подтвердите владельцу ОС и версию systemd, доступ к Telegram, способ передачи секретов, место внешнего хранения и порядок возврата ВМ после перезагрузки хоста. До согласования запуска достаточно подготовить машину. Команды для чистой Ubuntu 24.04 с sudo и Bash. При наличии предыдущей установки используйте UPDATE.md.

## 1. Машина и сеть

Ориентир для старта — 1 vCPU, 1 ГБ RAM, 10–20 ГБ SSD. Проверьте запас места под БД, журнал, временные Excel и 11 снимков. Нужны работающие DNS, синхронизация времени и исходящий HTTPS к api.telegram.org:443. Для установки зависимостей нужен PyPI или внутреннее зеркало. Бот сам опрашивает Telegram. Входящие порты для него открывать не требуется. SQLite хранить на локальном постоянном диске. Настроить автозапуск ВМ на гипервизоре.

В каталоге с архивом и файлом контрольной суммы:

```bash
set -eu
systemctl --version  # требуется 254 или новее
python3.12 --version
curl -sS -o /dev/null -w '%{http_code}\n' --max-time 15 https://api.telegram.org/
sha256sum -c krb-bot.tar.gz.sha256
sudo useradd --system --user-group --home-dir /opt/krb-bot --shell /usr/sbin/nologin krbbot
sudo install -d -m 0755 /opt/krb-bot
sudo tar --no-same-owner -xzf krb-bot.tar.gz -C /opt/krb-bot
cd /opt/krb-bot
sudo install -d -m 0700 -o krbbot -g krbbot data data/backups
sudo python3.12 -m venv .venv
sudo .venv/bin/python -m pip install -r requirements.txt
sudo .venv/bin/python -m pip check
sudo install -m 0600 -o root -g root .env.example .env
sudoedit /opt/krb-bot/.env
```

Если отсутствует venv, установите пакет python3.12-venv из репозитория ОС. При существующем пользователе проверьте его группу и права, пропустите useradd. Пример .env заполните по README. Используйте формат EnvironmentFile без export и shell-подстановок. Секреты передавайте только защищённым способом. Не помещайте токен в команды или скриншоты. Код и окружение принадлежат root. Рабочие пути DATABASE_PATH=/opt/krb-bot/data/krb.sqlite3 и BACKUP_DIR=/opt/krb-bot/data/backups. Для включения контактов нужны согласованные тексты документов вне архива, читаемые krbbot, ссылки и версии. Проверьте права редакторов, темы и ADMIN_IDS. Каждый получатель оповещений предварительно открывает бота через /start. До согласования рассылок оставьте CAMPAIGN_AUTO_AUDIENCE=false и CAMPAIGN_TEST_IDS пустым.

## 2. Проверка без запуска polling

```bash
cd /opt/krb-bot
sudo systemd-run --wait --collect -p User=krbbot -p WorkingDirectory=/opt/krb-bot -p EnvironmentFile=/opt/krb-bot/.env /opt/krb-bot/.venv/bin/python -B -m app.main --check-config --production
sudo systemd-analyze verify deploy/krb-*.service deploy/krb-backup.timer
sudo install -m 0644 deploy/krb-*.service deploy/krb-backup.timer /etc/systemd/system/
sudo systemctl daemon-reload
```

## 3. Согласованный перенос

Владелец останавливает прежний процесс на Mac. Убедитесь, что отсутствуют другие экземпляры с этим токеном. Согласуйте со владельцем перенос актуальной SQLite. Если нужно сохранить пользователей, подписки и заявки, запросите свежий проверенный снимок после остановки. Передавайте его по согласованному защищённому каналу отдельно от настроек. Файл активной базы с WAL нельзя переносить обычным копированием. Для чистого запуска нужно отдельное решение владельца. При переносе копии на пустую машину укажите абсолютный путь к доступному пользователю krbbot снимку:

```bash
cd /opt/krb-bot
sudo -u krbbot .venv/bin/python -B -m app.services.backup --restore ПУТЬ_К_СНИМКУ /opt/krb-bot/data/import
sudo -u krbbot ln data/import/restored.sqlite3 data/krb.sqlite3
sudo -u krbbot unlink data/import/restored.sqlite3
```

Команда ln остановится, если база уже существует. Проверьте отсутствие старых -wal, -shm, -journal до установки базы. Сверьте доставки и отзывы согласий с момента снимка до первого запуска. Подробности в README. При ошибке прервите запуск.

## 4. Включение и приёмка

```bash
sudo systemctl enable --now krb-bot.service
sudo systemctl status krb-bot.service --no-pager
sudo systemctl start krb-backup.service
sudo journalctl -u krb-backup.service -n 5 --no-pager
sudo systemctl enable --now krb-backup.timer
sudo systemctl list-timers krb-backup.timer
```

Обе службы оповещения подключены через OnFailure. Включать их отдельно не требуется. Подтвердите владельцу стабильность PID и дату следующего резервирования. Согласуйте окно перезагрузки и проверку уведомлений с тестовыми получателями. Выгружать контакты или запускать рассылку для проверки запуска не требуется. Проверьте, как внешняя система отслеживает недоступность самой машины и возраст последней копии. Оповещение через Telegram зависит от сети, токена и работающей ВМ.

Верните владельцу версию ОС, systemd и установленного релиза, статус служб, результат восстановления на отдельной копии и имя ответственного за аварии. Данные пользователей и .env в отчёт не включать.
