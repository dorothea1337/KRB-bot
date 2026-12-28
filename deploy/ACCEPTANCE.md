# Готовность к установке · 28 декабря 2026 года

## Последняя проверка

28 декабря 2026 года · **118 из 118 автотестов прошли**. Команда из корня проекта: `python -m pytest -q`. Для повторения только дополнительных сценариев используйте `python -m pytest -q -k "mixed_info_topic_order or rejected_input_keeps_draft_empty or moscow_midnight_export or xlsx_user_prefixes or bank_link_hidden_when_membership_api_fails"` (14 случаев).

Проверки доставки сверяют запросы к имитатору Telegram и записи SQLite. Для Excel создаются настоящие XLSX с повторным открытием в openpyxl. Результаты реальной доставки, переходов по ссылкам и проверок на машине организации указаны отдельно.

Основание — §13 SPEC.md. «Авто» означает офлайн-прогон pytest на macOS с временной SQLite и имитацией API. Ручные наблюдения приведены в [протоколе](../tests/manual_smoke.md). Метка «часть» означает, что критерий нельзя закрыть по имеющимся результатам. Проверки с предыдущим ботом сохраняют дату и контекст исходного протокола.

| ID | Проверка и источник | Результат и остаток |
|---|---|---|
| F01 | test_start_menu, test_first_start_required | Авто, личный вход и роли проверены |
| F02 | test_submit_and_deliver_text | Авто. Текст с URL сохранён, одна заявка и копирование в нужную тему. Кликабельность в клиенте Telegram отдельно не проверялась. |
| F03 | test_mixed_info_topic_order, test_single_document_is_copied_after_the_text | Авто. Одна карточка, текст, фото, PDF и видео в исходном порядке в теме инфоповодов. Проверены ID и привязка всех четырёх сообщений к карточке. |
| F04 | test_album_is_copied_as_one_operation, ручной альбом | Группировка и порядок проверены |
| F05 | test_album_is_copied_as_one_operation | Авто. Через секунду отправка отложена, через две разрешена. Позднее фото вызвало предупреждение и не попало в следующий черновик. |
| F06 | test_submit_and_deliver_text, test_rejected_input_keeps_draft_empty | Авто. Пустая заявка, геолокация и защищённое сообщение отклонены с пояснением. Очередь осталась пустой. |
| F07 | test_resume_cancel_and_deduplicate | Авто, подтверждение и очистка |
| F08 | Ручной перезапуск, test_resume_cancel_and_deduplicate | Сохранение черновика подтверждено |
| F09 | test_submit_and_deliver_text, test_resume_cancel_and_deduplicate | Авто, двойная отправка и повтор update |
| F10 | test_database_failure_stops_polling_and_rolls_back_update | Авто, смоделирован откат транзакции |
| F11 | test_rate_limit_resumes_only_unfinished_operation | Авто, проверено продолжение после 429 |
| F12 | test_restart_respects_operation_checkpoint, test_restore_interrupted_copy | Авто, неопределённые операции требуют сверки |
| F13 | test_album_is_copied_as_one_operation, partial | Авто, неполный ответ требует сверки |
| F14 | test_invalid_thread_does_not_fall_back_to_general, test_problem_pages_show_only_failures_and_keep_operation_details | Авто, отказ маршрутизации и список проблем |
| F15 | test_moscow_midnight_export, test_export_filters_and_preserves_long_text_as_text | Авто. Для обоих типов проверены начало и конец суток МСК с точностью до микросекунды, режимы с ошибками и без, даты, ссылки и отбор строк. |
| F16 | test_xlsx_user_prefixes, test_export_filters_and_preserves_long_text_as_text | Авто. В обоих листах проверены =, +, -, @, табуляция, CR, NUL и SOH. Формул нет, запрещённые XML-символы заменены на �. При чтении CR может стать LF. Длинный текст проверен со сборкой из частей. |
| F17 | test_export_part_limit_and_empty_file, test_parallel_exports_and_queue | Авто, разбиение и параллельные файлы. Контроль ресурсов повторить на конечной ВМ |
| F18 | test_direct_export_callback_checks_role, test_contact_admin_export_access | Авто и ручная проверка отказа обычному пользователю |
| F19 | test_bank_link_requires_current_editorial_membership, test_bank_link_hidden_when_membership_api_fails, test_membership_failure_prevents_opening_a_draft | Авто. После выхода из группы и при сбое API закрытая ссылка скрыта. Проверку реальных прав Telegram см. F26. |
| F20 | test_contact_menu_card_export_and_withdrawal | Авто, отзыв при выключенном сборе |
| F21 | test_voluntary_onboarding_accepts_only_own_contact_and_supports_revocation, test_revoked_contact_after_restore | Авто и ручная проверка владельцем |
| F22 | test_restart_respects_operation_checkpoint | Авто, возобновление со сверкой операций |
| F23 | test_wal_snapshot_and_retention, test_upgrade_then_rollback_before_polling | Локальное восстановление с проверкой целостности и связей прошло |
| F24 | test_outage_holds_next_submission_until_poll_recovers, test_block_return_card_and_workbook | Часть. Перед вводом проверить сеть и блокировку на целевом сервере |
| F25 | test_storage_modes_and_reopen, test_poll_recovers_without_logging_private_data | Часть. Проверить права и журналы целевой машины |
| F26 | test_export_links_to_confirmed_album_without_individual_ids | Часть. Нужна проверка перехода в закрытую группу под двумя ролями |
| F27 | test_manual_retry_requires_confirmation_and_preserves_a_delivered_header | Авто, подтверждение и сохранение ранее доставленного заголовка |
| F28 | test_parallel_exports_and_queue | Часть. 1 000 записей, две выгрузки локально. Повторить на профиле 1 ГБ с лимитами отправки |
| R01 | test_contact_menu_card_export_and_withdrawal, протокол R01 | Подписка, отмена, отзыв и выгрузка проверены. Подтвердить копирование новой карточки после изменения защиты |
| R02 | test_members_only_isolation_and_cancel, test_contact_admin_export_access | Права редакторов подтверждены. Сверить потерю доступа перед запуском на рабочей группе |
| R03 | test_edit_reopen_and_confirm_without_recipients, test_busy_revoked_cancel_expire | Авто, ручная отмена и остановка подтверждены |
| R04 | test_editor_dialog_and_one_minute_after_exit, test_admin_in_menu_waits_until_return | Авто и ручная проверка паузы |
| R05 | test_real_test_audience_repeat_skip_and_conversion | Повтор приглашения после пропуска проверен офлайн |
| R06 | test_real_test_audience_repeat_skip_and_conversion, test_unanswered_offer_replaced_and_late_signup | Расхождение. В Telegram публикация после подписки не пришла. Владелец принимает наблюдение и оставил правило прежним. Для полной приёмки нужно установить статус и срок той кампании |
| R07 | test_campaign_mixed_retry_recovery_and_timeout, test_partial_delivery_report | Авто, реальный отчёт №10 содержал один неопределённый результат. Не повторять без сверки |

## Результаты стенда Linux

26 декабря, Ubuntu 24.04 ARM64, 1 ГБ, QEMU, systemd. У гостевой машины отсутствовал сетевой адаптер. Использовались учебная SQLite, подмена вызовов Telegram и временные каталоги для фиксации получателей. Реальные сообщения не отправлялись.

- systemd-analyze verify для пяти файлов завершился успешно. Таймер активен. При штатном копировании появился проверенный снимок. При ошибке пути backup перешёл в failed, для двух уникальных администраторов зафиксировано по одному запросу уведомления. Основной процесс продолжил работу.
- Второй запуск отклонён. После SIGKILL служба запустила другой процесс, дошедший до опроса API.
- В первом испытании при исчерпании лимита systemd показал exit-code, а запрос состояния из службы уведомления завершился ошибкой. Убран опрос через systemctl. С RestartMode=direct и тестовым лимитом в три старта зафиксировано по одной попытке для двух уникальных администраторов после серии падений. Для этого режима требуется systemd 254 или новее.
- После systemctl reboot изменился boot_id. Без ручного запуска служба дошла до getUpdates с новым MainPID (178 до перезагрузки и 170 после).
- Перед включением на целевой ВМ отдельно проверяются права на рабочий .env, автозапуск гипервизора, выход в сеть, фактическое получение сообщений и доступ к внешнему хранилищу. Проверку Telegram выполняйте только после согласования.

## Решения до рабочего запуска

- Админы подтверждают версию Linux, systemd, пути, права на data, лимиты памяти, автозапуск самой ВМ после перезагрузки хоста и доступ к Telegram.
- Выбрать внешнее защищённое хранилище, срок хранения и ответственного за восстановление. Отдельно согласовать независимый канал на случай потери сети или ВМ.
- Проверить рабочие согласия и их версии, доступы, темы, получателей предупреждений и согласовать реальные пробные сообщения. Принимающие администраторы должны открыть личный диалог с ботом.
- Сохранить результат приёмки на сервере и точную версию релиза. До начала работы с новым токеном остановить прежний экземпляр.

## Сценарий повторной проверки служб

Использовать отдельную одноразовую Ubuntu 24.04 с systemd 254+, без маршрута к Telegram, с пустым data и синтетическими настройками. У исходного бота и редакционной группы токены и идентификаторы для этого испытания не требуются. Создать пользователя krbbot и установить службы по README. Использовать два различных искусственных ADMIN_IDS, один вписать повторно. В учебной сборке подменить только Bot.get_updates и Bot.send_message: первый записывает свой PID при каждом входе и возвращает пустые обновления с задержкой, второй записывает получателя в выделенный службе RuntimeDirectory. После каждого шага сверить журнал и счётчики.

1. Проверить systemd-analyze verify для всех пяти файлов. Включить бота и таймер, сверить MainPID с новым вызовом getUpdates. Запустить backup вручную, проверить снимок, затем указать в учебном EnvironmentFile отсутствующую базу и повторить запуск backup. Вернуть учебный путь. Требуется один вызов на каждый из двух разных ID от службы копирования, основной бот должен продолжать работать.
2. Запустить второй app.main с тем же учебным окружением и базой. Ожидать отказ до миграций. Аварийно завершить основной процесс на стенде. Убедиться, что systemd запустил новый PID и он начал опрос. Проверить отсутствие аварийного сообщения после единственного падения.
3. Только в /run/systemd/system/krb-bot.service.d/ учебной машины добавить временное переопределение StartLimitBurst=3 в Unit, RestartSec=1 и пустой ExecStart= перед ExecStart=/usr/bin/false в Service. Выполнить daemon-reload, reset-failed и restart. Дождаться исчерпания лимита, сверить журнал и две записи уникальных получателей. Эти параметры ускоряют опыт, в поставке остаётся 10 стартов за 300 секунд.
4. Удалить старую отметку готовности учебного процесса, записать boot_id и перезагрузить гостевую ОС. После загрузки сравнить boot_id, дождаться свежей отметки с активным MainPID. Временное переопределение в /run исчезает при перезагрузке. В рабочую поставку заглушки не включать.
