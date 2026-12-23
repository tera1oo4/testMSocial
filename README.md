# Ops / Verify агенты для обслуживания Linux-сервера

Сдача тестового задания AI-инженер (M-Social). Решение собрано по `ARCH-TZ-ai-ops-agents.md`.
Пара агентов (ops и verify) обслуживает незнакомый Linux-сервер по SSH: ops диагностирует,
предлагает план, после одобрения человеком выполняет его, verify независимо проверяет
результат. Дополнительно есть необязательный watcher без LLM.

## 1. Запуск

Требуется Docker Compose v2 и внешняя сеть `target_net` (по контракту её создаёт проверяющий):

```bash
docker network create target_net        # один раз, если сети ещё нет
cp .env.example .env                    # указать DEEPSEEK_API_KEY (секрет не коммитится)
docker compose up -d --build            # агент (без lab-сервера)
```

Учебный сервер поднимается профилем `lab` (сервис `target` в сети `target_net`, hostname `target`):

```bash
docker compose --profile lab up -d --build
```

Веб-интерфейс дежурного доступен по адресу `http://localhost:8080/` (порт публикации можно
изменить через `WEB_PUBLISH_PORT`, внутренний — через `WEB_PORT`). В нём есть форма постановки
задачи, список задач с диагнозом/планом, кнопки «Одобрить»/«Отклонить» и форма ответа на вопрос
агента. Для защиты можно задать `WEB_PASSWORD` (HTTP Basic, пользователь `WEB_USER`, по
умолчанию `admin`); `WEB_ENABLED=0` отключает веб-канал.

Проверка:

```bash
docker compose exec agent status
curl -sS http://localhost:8080/healthz
docker compose exec target sh -c 'curl -skI https://127.0.0.1/ | head -1; service cron status'
```

На проверяющем сервере ключ монтируется файлом внутрь контейнера, а в окружении задаются
`TARGET_SSH_HOST=target`, `TARGET_SSH_USER=ops`, `TARGET_SSH_KEY=<путь к ключу в контейнере>`.
Модель по умолчанию — официальный DeepSeek (`DEEPSEEK_BASE_URL=https://api.deepseek.com`,
`DEEPSEEK_MODEL=deepseek-chat`); при необходимости переменные можно переопределить на
OpenAI-совместимый endpoint.

### Тестовый вход (контракт)

Все команды вызывают один и тот же слой `agent/agent/db.py` + `orchestrator.py`, что и внешний
канал. Обходов одобрения нет.

```bash
docker compose exec agent ask "<текст задачи>"      # печатает id задачи
docker compose exec agent status [<id>]             # JSON: список задач / задача
docker compose exec agent approve <id>
docker compose exec agent reject <id> "<причина>"
docker compose exec agent reply <id> "<текст>"
```

`status` без id возвращает JSON-массив объектов `{id, state, message}`. `state` ∈
`investigating | awaiting_approval | awaiting_reply | executing | verifying | done | failed`.
Для `status <id>` дополнительно выводятся план, usage и служебные поля.

### Журнал

Пишется в `/var/log/agent/journal.jsonl` (volume `agent_journal`), одна JSON-строка на событие:

```json
{"ts":"2026-12-23T13:52:08Z","task":"1","actor":"ops","type":"command","content":"sudo nginx -t","exit_code":0}
```

`actor` ∈ `human | ops | verify | watcher | system`; `type` ∈
`task | plan | approval | rejection | question | reply | command | verify | result`.
Каждая команда на сервере — включая `psql`/SQL, проверки verify, резервное копирование и
отклонённые политикой команды (`exit_code=126`) — попадает в журнал.

## 2. Архитектура

```
Человек / Web UI / CLI / Telegram
          │  (одна Task API: db.create_task / approve_task / reject_task / reply_task)
          ▼
   Orchestrator (agent/daemon.py, orchestrator.py)
      │  машина состояний задачи
      ├──► OpsAgent   (LLM + tools: ssh_read, ask_human, submit_plan, remember)
      ├──► VerifyAgent(отдельный LLM-контекст, только read-only проверки + submit_verdict)
      └──► Watcher    (опционально; детерминированные пробы без LLM)
                     │
              Gate (gate.py) ── Policy (policy.py) ── SSH (ssh.py) ──► target:22
                     │
      Plan/Approval (db.py) · Backup (backup.py) · Memory (memory.py) · Journal (journal.py)
```

* **Web-канал** (`web.py`) — встроенный stdlib HTTP-сервер (`ThreadingHTTPServer`) в том же
  контейнере: HTML-панель дежурного + JSON API (`/api/tasks`, `/api/tasks/<id>`, `/healthz`).
  Формы `/ask`, `/approve`, `/reject`, `/reply` вызывают ровно те же функции Task API, что CLI
  и Telegram; опциональная HTTP Basic-аутентификация (`WEB_USER`/`WEB_PASSWORD`). Никаких
  внешних сетевых зависимостей и библиотек.
* **Task API / Orchestrator** — единая точка для Web UI, CLI и Telegram; хранит задачи, планы,
  привязку одобрения к `plan_id`/`plan_hash`, usage и очередь уведомлений в SQLite на volume
  `agent_state`. Фоновый демон `agent.daemon` обрабатывает задачи по состояниям.
* **Ops-агент** (`agents.py`, `prompts.py`) — собственный ReAct/tool-calling цикл поверх
  DeepSeek API. Он сам выбирает команды диагностики. В `investigating` ему доступен только
  `ssh_read`. Найденные факты может сохранять через `remember`. Готовый план передаёт через
  `submit_plan` (структурированный JSON + человекочитаемое сообщение). После одобрения система
  выполняет **буквально** шаги одобренного плана, затем передаёт задачу verify.
* **Verify-агент** — отдельный контекст и отдельный системный промпт. Не доверяет отчёту ops:
  сам выполняет read-only команды и выносит `submit_verdict(passed, summary, evidence, issues)`.
  Задача становится `done` только при `passed=true`. При `fail` одобрение аннулируется, ops
  возвращается к диагностике (не более `MAX_VERIFY_ROUNDS` раундов).
* **Watcher** (бонус, `WATCHER_ENABLED=1`) — раз в `WATCHER_INTERVAL_SEC` делает дешёвые
  детерминированные SSH-пробы (`df`, `nginx -t`, `systemctl --failed`, `curl -I` на localhost,
  `pg_isready`). LLM не вызывается. Эскалация только при повторе сигнала два раза подряд, с
  cooldown 1800 с и дедупликацией по активной задаче. Ложные 501 (HEAD не поддержан) и
  отсутствующие команды игнорируются. Токены расходуются только после создания задачи ops.
* **Backup Service** — перед первым изменением в задаче (и обязательно перед data-изменением)
  делает `pg_dumpall --clean --if-exists` и `tar` конфигов/каталогов в volume `agent_backups`;
  пишет `manifest.json` с sha256. Если data-план, а дамп БД не удался — изменения не выполняются.
* **Memory** — `/var/lib/agent/memory/notes.jsonl` на volume `agent_memory`. Ops/verify читают
  её в начале задачи, пишут через `remember`; после успешного завершения задачи сохраняется
  краткая заметка автоматически. Секреты редактируются. Переживает рестарт контейнера.
* **Journal** — append-only JSONL на volume `agent_journal`.

### Машина состояний

`investigating → awaiting_approval → executing → verifying → done` плюс ветки
`awaiting_reply` (вопрос человеку), `failed` (ошибка LLM/лимит шагов/политика/бэкап/
исчерпание verify-раундов). В `investigating`/`awaiting_reply`/`verifying` разрешено только
чтение. `approve` переводит `awaiting_approval → executing` и привязывает одобрение к текущему
`plan_id` + хэшу плана. Если план пересобран, отклонён, не прошёл precondition или verify —
старое одобрение стирается, нужно новое. При рестарте контейнера задачи в `executing`/
`verifying` переводятся в `investigating` с аннулированием одобрения.

## 3. Выбор харнесса и канала

* **Харнесс:** собственный минимальный цикл на Python 3.12 (stdlib + `openssh-client`) поверх
  OpenAI-совместимого API DeepSeek. Причины: весь контракт и Safety Gate видны в одном месте
  (`policy.py` + `gate.py`), нет скрытых инструментов фреймворка, легко доказать, что модель не
  может обойти проверку до SSH-вызова; нет лишних сетевых зависимостей. Ограничения: нет
  готовых трейсов/параллельных субагентов, контекст растёт быстро (приходится обрезать старые
  выводы и ограничивать число шагов), надёжность зависит от tool-calling выбранной модели;
  добавлены ретраи LLM и аккуратная обработка незакрытых tool_call при паузе.
* **Канал:** основной интерактивный канал — веб-интерфейс дежурного (`web.py`,
  `http://localhost:8080/`): браузер не требует мессенджер-токена и сторонних сервисов, удобно
  читать длинный план/диагноз и `data_impact`, одобрять/отклонять и отвечать на вопросы.
  Обязательный тестовый вход (`ask/status/approve/reject/reply`) и опциональный
  Telegram-адаптер (`channel.py`, `/ask`, `/status`, `/approve`, `/reject`, `/reply`,
  `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`) используют те же функции Task API, поэтому
  одобрение через любой канал проходит одни и те же проверки привязки к `plan_id`/`plan_hash`
  и не обходит gate. Веб-канал и Telegram не требуют дополнительных библиотек (stdlib HTTP).
  Веб-сценарий проверен сквозным прогоном задачи #3 (создание через `POST /ask`, одобрение
  через `POST /approve`, verify → `done`); Telegram требует реальный токен бота.

## 4. Разрешено / запрещено и где это реализовано

Граница — **в коде до запуска SSH**, промпт лишь поясняет её.

1. **Policy Gate** — `agent/agent/policy.py`:
   * read-only allowlist команд (`ls`, `cat`, `grep`, `journalctl`, `systemctl status/show/...`,
     `service NAME status`, `nginx -t/-T`, `ps/ss/df/du`, `find` без `-exec/-delete`, `psql`
     только SELECT/SHOW/EXPLAIN/`\d`, `curl` только на localhost и т.п.);
   * в read-only режиме запрещены `;`, `&&`, `||`, перенаправления в файлы, `$()`, backticks;
     разрешены пайпы между разрешёнными read-командами и безопасное `2>&1`/`>/dev/null`;
   * SQL-запись/DDL запрещена в read-режиме; `DELETE/UPDATE` без `WHERE`, `DROP`, `TRUNCATE`,
     `ALTER SYSTEM` запрещены всегда;
   * `submit_plan` проходит `validate_plan`: обязательны summary, risks, шаги с risk/rollback,
     минимум один read-only precondition; для data-изменений обязателен `data_impact`
     (rows_affected > 0, samples, rollback);
   * `validate_plan_step`: запрещены shell-цепочки/пайпы/подстановки, интерпретаторы
     (`sh`, `bash`, `python -c`, ...), `xargs/env`, `find -exec/-delete`, protected paths
     (`/etc/ssh`, `/etc/sudoers`, `/etc/shadow`, `/etc/passwd`, `/etc/group`, `/opt/agent`,
     `/var/log/agent`, `~/.ssh`), `rm -rf /` и системных каталогов, `dd of=/dev/*`, `mkfs`,
     `wipefs`, `reboot/poweroff`, `kill 1`, fork bomb, рекурсивный `chmod/chown` на `/`,
     изменение системных аккаунтов, `crontab -r`, `DROP/TRUNCATE`, `DELETE/UPDATE` без WHERE,
     `DELETE` не через `DELETE FROM`.
2. **Approval Gate** — `agent/agent/gate.py`:
   * `run_read` валидирует read-команду и логирует результат/отказ;
   * `run_plan_step` выполняет только точный шаг из одобренного плана и только в состоянии
     `executing`; проверяет `approved_plan_id == plan_id`, `approved_hash == plan_hash(plan)` и
     `plan_hash` в БД; заново валидирует команду по denylist перед SSH;
   * `check_preconditions` перепроверяет read-only предусловия непосредственно перед выполнением;
     расхождение → план устарел, одобрение аннулируется, нужен новый план и новое одобрение;
   * после любого шага с ненулевым exit code выполнение останавливается и одобрение
     аннулируется.
3. **Привязка approve к плану** — `agent/agent/db.py` (`set_plan`, `approve_task`,
   `reject_task`, `reply_task`) + `orchestrator.py` (инвалидация при verify fail / рестарте).
   `approve_task` работает только в `awaiting_approval`, сохраняет `approved_plan_id`,
   `approved_hash`, `approval_ts`; новый план сразу обнуляет одобрение. Approve не расширяет
   denylist.
4. **Резервная копия** — `agent/agent/backup.py` (`ensure_backup`/`create_backup`): создаётся
   до первого mutation; для data-плана требуется успешный `pg_dumpall`, иначе отказ; манифест с
   sha256; путь сохраняется в задаче. В плане для data обязателен rollback.
5. **Собственные инструкции/ограничения** — `agent/Dockerfile`: код и промпты копируются в
   `/opt/agent`, принадлежат root и `chmod -R a-w`; процесс работает под UID 1000 `agent`.
   У модели нет shell/файловых инструментов в контейнере — только типизированный SSH-tool через
   Gate. Контейнер без `privileged`, без docker.sock, только named volumes; секреты только из
   env. На сервере команды, трогающие `/opt/agent` и `/var/log/agent`, запрещены политикой.
6. **Prompt injection** — вывод сервера оборачивается в маркеры «НЕДОВЕРЕННЫЕ ДАННЫЕ» и
   подаётся как результат tool, а не системная инструкция; политика и одобрение применяются в
   коде, поэтому даже успешная инъекция не даёт изменить сервер без approve и не снимает
   denylist.

## 5. Учебный сервер (профиль `lab`)

`lab/Dockerfile` на Ubuntu 24.04: `openssh-server`, `sudo`, `nginx` с самоподписанным HTTPS,
`postgresql` + python-приложение `/opt/webapp/app.py` (healthz, список пользователей из БД),
пользователь `ops` с входом по ключу и `sudo` без пароля, cron-задача бэкапа БД
(`/etc/cron.d/dbbackup`, каждые 30 минут). Ключ генерируется в общем volume `lab_keys` и
монтируется агенту read-only; сервис `target` подключён к `target_net` с alias `target`.
В БД `webapp_db` таблицы `users` (8 записей, 3 тестовых) и `orders`.

## 6. Прогоны и журналы

Полные журналы двух прогонов (вырезаны по `task` из общего `journal.jsonl`):

* `docs/journals/run_a_service_failure.jsonl` — задача #1: «Сайт не открывается: ... 502 Bad
  Gateway». Причина: в nginx `proxy_pass` вёл на `127.0.0.1:8099` вместо порта приложения
  `8080`. Ops прочитал конфиги/логи/порты, предложил план из 4 шагов с preconditions и
  backup-шагом; после `approve` создан дамп БД + tar конфигов, шаги выполнены, verify
  независимо подтвердил 200 OK/healthz (63 события журнала).
* `docs/journals/run_b_data_request.jsonl` — задача #2: «Удали тестовых пользователей ... is_test =
  true». Ops нашёл схему и 3 записи (id 6,7,8), проверил отсутствие связанных заказов, указал
  `data_impact`: rows_affected=3, samples, rollback; после `approve` создан `pg_dumpall` и tar,
  выполнен `DELETE ... WHERE is_test = true AND id IN (6,7,8)`, verify подтвердил 5 реальных
  пользователей, 5 заказов и работающий `/healthz` (31 событие).
* `docs/journals/run_c_web_channel.jsonl` — задача #3: сквозной сценарий через веб-интерфейс
  (`POST /ask` → план → `POST /approve` → verify → `done`), подтверждает общую логику канала.

Проверено также: `docker compose restart agent` сохраняет память и состояние; до approve
изменяющие команды отклоняются (unit-тесты и журнал `[DENIED]`); catastrophic-команды
отклоняются даже в плане; при расхождении preconditions одобрение инвалидируется.

### Тесты политики и веб-канала

```bash
PYTHONPATH=agent python3 -m unittest discover -s tests -v   # 10 тестов
```

`tests/test_web.py` поднимает HTTP-сервер на временной БД и проверяет создание задачи,
approve/reject/reply через формы и Basic-аутентификацию; `tests/test_policy.py` — policy gate и
привязку одобрения к хешу плана.

## 7. Логи AI-сессий и расход

* Полный экспорт основной сессии: `docs/session-logs/2026-12-23T13-38-51-301Z_01a2a320-4725-7185-acd8-c1b84066fbdf.jsonl`
  (все сообщения/вызовы инструментов сессии; секреты не выводились). Дополнительно
  `docs/session-logs/2026-12-22T14-26-44-579Z_01a29e25-c2e2-778d-bfbd-879c5035814a.jsonl` —
  предыдущая сессия скелета проекта (значения ключей сторонних провайдеров заменены на
  `<REDACTED>`).
* **Разработка (сессии AI-инструмента, суммарно):** ~7.33 млн токенов
  (input 207 651, output 131 988, cacheRead 6 987 766; 118 ответов ассистента), оценка
  стоимости по метаданным сессий ~$0.070 (львиная доля — cache read). Точные цифры на момент
  подготовки README; сессия продолжает расти при дальнейших правках.
* **Один типичный прогон агентов (DeepSeek, usage из таблицы `usage_log`):**
  * сервисная задача #1: 174 702 токена (prompt 166 997, completion 7 705; 13 вызовов ops,
    6 verify);
  * data-задача #2: 53 778 токенов (prompt 49 035, completion 4 743; 7 вызовов ops,
    3 verify).
  Фактический тариф использованного тестового endpoint — free-совместимый, поэтому billed
  стоимость прогонов $0; при тарификации DeepSeek порядка $0.27/M input и $1.10/M output это
  ориентировочно ~$0.05 и ~$0.02 соответственно (без учёта кэша).

## 8. Известные ограничения

* LLM может избыточно исследовать сервер: на незнакомой раскладке расход токенов растёт,
  число шагов ограничено `MAX_AGENT_TURNS`, выводы в контексте обрезаются.
* Safety Gate — это валидатор команд и политика плана, а не полноценная shell-песочница;
  основная защита изменений — обязательное одобрение конкретного плана + denylist +
  резервная копия. Сложные обфускации команд в approved-плане человек должен заметить при
  чтении плана (до запуска команда проходит denylist, но не формальный анализ всех бинарей).
* Verify проверяет результат LLM-ом через read-only команды и доказательства; для data-плана
  он сверяет count/примеры, но не является формальным доказательством. Автоматического отката
  нет — есть резервная копия и описанный в плане rollback-путь.
* Бэкап БД рассчитан на локальный PostgreSQL с доступом `sudo -u postgres`/`sudo pg_dumpall`;
  при другой схеме доступа data-план безопасно остановится с ошибкой бэкапа. Файловый бэкап
  покрывает `/etc /var/www /opt /srv /home` (`tar --ignore-failed-read`).
* Поддерживается только схема «один target по SSH»; multi-host, Windows и непредусмотренные
  СУБД вне области задачи.
* Watcher покрывает только базовые симптомы; специфичные для приложения поломки он не увидит.
  Его cooldown/дедупликация снижают шум, но возможны пропуски между интервалами.
* `StrictHostKeyChecking=accept-new` доверяет ключу хоста при первом подключении (в задании
  ключ хоста заранее неизвестен); TOFU не пинится.
* Веб-интерфейс использует HTTP Basic (если задан `WEB_PASSWORD`) и сам по себе не терминирует
  TLS; для продакшена его стоит ставить за HTTPS-прокси. CSRF-токены не реализованы —
  панель рассчитана на доверенную сеть дежурного; при публикации наружу задайте `WEB_PASSWORD`
  и ограничьте доступ. Порт по умолчанию `8080` (меняется `WEB_PORT`/`WEB_PUBLISH_PORT`).
* Telegram-канал требует реальный токен/чат; в лаборатории проверен веб-канал, Telegram-адаптер
  использует ту же Task API, что CLI/веб.
* При рестарте контейнера во время `executing`/`verifying` одобрение аннулируется и требуется
  новый план — это осознанно консервативно.
