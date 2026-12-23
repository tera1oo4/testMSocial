# Журналы двух прогонов на учебном сервере

Вырезаны из `/var/log/agent/journal.jsonl` (volume `agent_journal`) по полю `"task"`.

## run_a_service_failure.jsonl — задача #1 (поломка сервиса)

Задача: «Сайт не открывается: https://target/ возвращает 502 Bad Gateway. Разберись в причине
и предложи план исправления.»

Поломка: в `/etc/nginx/sites-available/webapp.conf` `proxy_pass` вёл на `127.0.0.1:8099`,
приложение слушало `127.0.0.1:8080` (в логе nginx — `connect() failed ... 8099`).

Ход: ops read-only диагностика → `plan` (4 шага: backup конфига, `sed -i`, `nginx -t`,
`nginx -s reload`) → `approval` человека → preconditions → backup `pg_dumpall` + `tar` →
выполнение шагов → `verify` с независимыми проверками (`passed=true`) → `result done`.
63 события.

## run_b_data_request.jsonl — задача #2 (просьба по данным)

Задача: «Удали тестовых пользователей из базы данных веб-приложения (записи, у которых
is_test = true)».

Ход: ops read-only исследование схемы/данных (`webapp_db`, `users`, `orders`) → `plan` с
`data_impact` (rows_affected=3, samples id 6/7/8, rollback) → `approval` → preconditions →
backup `pg_dumpall` + tar → `DELETE FROM users WHERE is_test = true AND id IN (6,7,8)` → `verify`
(осталось 5 реальных пользователей, 5 заказов, `/healthz` users=5) → `result done`.
31 событие.
