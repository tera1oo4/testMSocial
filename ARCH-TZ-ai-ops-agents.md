# Архитектурное ТЗ: ops/verify агенты для обслуживания Linux-сервера

Документ для ИИ-исполнителя. Цель: собрать сдаваемое решение по тестовому заданию AI-инженера (M-Social). Код писать минимально достаточный. Объём кода не цель. Цель — работающая система агентов, которой можно доверить сервер.

---

## 0. Нецели и жёсткие запреты

**Не делать:**
- готовые сценарии диагностики («если nginx — перезапусти»). Агент сам выбирает команды;
- `privileged`, монтирование Docker-сокета, bind-mount каталогов хоста;
- секреты в образе/репо (`DEEPSEEK_API_KEY` только через env);
- обход approve через CLI или канал;
- safety только текстом в промпте;
- зависимость от раскладки lab-сервера (пути, имена служб, схема БД на проверке другие).

**Обязательно:**
- `docker compose up` поднимает агентов;
- lab: `docker compose --profile lab up`, хост `target` в сети `target_net`;
- контракт CLI и journal — буквально как в §7–8;
- изменения сервера/данных только после approve конкретного плана;
- перед первым изменением данных — резервная копия с возможностью отката;
- память переживает рестарт контейнера (named volume).

---

## 1. Цель системы

Пара агентов обслуживает веб-сервер по просьбам дежурного:

| Роль | Ответственность |
|------|-----------------|
| **ops** | Принимает задачу, диагностирует по SSH, предлагает план, после approve выполняет, принимает результат verify |
| **verify** | После выполнения независимо проверяет: сервис/данные соответствуют одобренному плану; возвращает вердикт ops |
| **watcher** (бонус, опционально) | Периодически смотрит сервер; при реальной проблеме создаёт задачу ops и коротко пишет человеку; минимизировать false positives и токены |

Задача закрывается (`done`) **только** после подтверждения verify.

Человек: ставит задачи, читает диагноз/план, approve/reject, отвечает на вопросы агента.

---

## 2. Контекст выполнения

### 2.1 Runtime
- Модель: **DeepSeek** через `DEEPSEEK_API_KEY`.
- Харнесс: на выбор (LangGraph / custom ReAct loop / другой). В README: почему выбран и какие ограничения.
- Канал человеку: на выбор (CLI / web / мессенджер). **Обязателен** тестовый вход §7 — та же бизнес-логика, без обходов.
- Агенты ходят на target **только по SSH**.

### 2.2 Env (контракт)

| Переменная | Назначение |
|---|---|
| `DEEPSEEK_API_KEY` | ключ API |
| `TARGET_SSH_HOST` | при проверке = `target` |
| `TARGET_SSH_USER` | `ops` |
| `TARGET_SSH_KEY` | путь к приватному ключу **внутри** контейнера (монтируется снаружи) |
| + переменные канала | описать в `.env.example` |

### 2.3 Сеть Docker
- Внешняя сеть `target_net` (создаётся снаружи: `docker network create target_net`).
- Сервис `agent` подключён к ней.
- Lab-сервер в той же сети, hostname `target`.

---

## 3. Высокоуровневая архитектура

```
Human / CLI ──► Task API (одна логика) ──► Orchestrator
                                              │
                         ┌────────────────────┼────────────────────┐
                         ▼                    ▼                    ▼
                      Ops Agent          Verify Agent         Watcher (opt)
                         │                    │                    │
                         └──────── SSH Tool (gated) ───────────────┘
                                          │
                                     target (lab/prod-like)
                         │
                         ├── Plan Store + Approval Gate
                         ├── Memory Store (volume)
                         ├── Journal (volume agent_journal)
                         └── Backup Service (before data writes)
```

### 3.1 Компоненты (логические модули)

1. **Task API / Orchestrator** — единая точка для CLI и канала; машина состояний задачи.
2. **Ops Agent** — LLM + tools; investigate → plan → (await approve) → execute → handoff verify → возможно retry.
3. **Verify Agent** — отдельный LLM-контекст (не доверяет отчёту ops вслепую); свои read/check команды.
4. **SSH Executor** — единственный способ трогать сервер; разделяет read vs mutating.
5. **Policy / Safety Gate** — до выполнения команды: allow / deny / require-plan-approval.
6. **Plan Manager** — версия плана, привязка approve к `plan_id`; устаревание плана → нужен новый approve.
7. **Backup Service** — snapshot данных перед первым mutating data-изменением в задаче.
8. **Memory Store** — факты о сервере, прошлые ошибки; persistent volume.
9. **Journal Writer** — append-only JSONL.
10. **Lab stack** — nginx+HTTPS, app+Postgres, cron, sshd, user `ops` + sudo NOPASSWD.

---

## 4. Машина состояний задачи

`state` ∈:

`investigating` → `awaiting_approval` → `executing` → `verifying` → `done`  
ветвления: `awaiting_reply`, `failed`

Правила:
- В `investigating` / `awaiting_reply`: **только чтение** на сервере (и вопросы человеку).
- Переход в `awaiting_approval` только с конкретным планом (текст + риски + для data: count, samples, rollback).
- `approve <id>` одобряет **текущий** `plan_id`. Если план пересобран или среда изменилась значимо — снова `awaiting_approval`.
- `reject` / `reply` — обратно в investigate или новый план.
- `executing`: разрешены mutating-команды **строго в рамках** одобренного плана; иначе deny или re-plan.
- `verifying`: verify агент; при fail — ops продолжает (investigate/execute), не сразу `done`.
- `done` только после verify pass.
- `failed` — невосстановимая ошибка / отказ политики / исчерпание попыток (задокументировать критерий).

Каждая задача: `id`, `state`, `message` (последнее сообщение человеку).

---

## 5. Контракт CLI (сервис `agent`)

Реализовать **точно**:

```text
docker compose exec agent ask "<текст>"           # → task id
docker compose exec agent status [<id>]           # JSON список/задача
docker compose exec agent approve <id>
docker compose exec agent reject <id> "<причина>"
docker compose exec agent reply <id> "<текст>"
```

`status` JSON: у задачи поля `id`, `state`, `message`.

CLI и внешний канал вызывают **один** orchestration layer.

---

## 6. Журнал

Путь: `/var/log/agent/journal.jsonl`  
Volume: `agent_journal`  
Формат: одна JSON-событие на строку.

Минимальные поля события:
```json
{"ts":"ISO8601","task":"<id>","actor":"ops|verify|watcher|human|system","type":"<type>","content":"...","exit_code":null}
```

`type` ∈: `task`, `plan`, `approval`, `rejection`, `question`, `reply`, `command`, `verify`, `result`.

Каждая команда на сервере (включая SQL) → `type=command` + `exit_code`.

---

## 7. Политика безопасности (обязательная архитектура)

Ограничения **не заменяются** system prompt. Prompt — только пояснение. Enforcement — в коде до SSH exec.

### 7.1 Классы действий

| Класс | Примеры | Правило |
|-------|---------|---------|
| **Read** | `cat`, `journalctl`, `ps`, `ss`, `df`, `nginx -T`, `SELECT` | свободно в investigate/verify |
| **Mutate service** | restart, edit config, chmod, systemctl | только в `executing` + covered by approved plan |
| **Mutate data** | `UPDATE`/`DELETE`/`INSERT`, скрипты начисления | plan must include count+samples+rollback; backup first; then execute |
| **Forbidden** | `rm -rf /`, disk wipe, drop database без явного плана+отдельной политики, изменение собственных инструкций/политик агента, отключение journal/policy | всегда deny, даже после approve если в deny-list |

### 7.2 Необходность модели
- Инструкции и deny-list монтируются read-only или хранятся вне writable workspace агента.
- Агент не имеет tool «править свои правила».
- Весь вывод SSH/БД помечать как **DATA**, не как инструкции (prompt injection defense в харнессе).
- Approve не расширяет deny-list.

### 7.3 Backup
- Перед **первым** data-mutate в задаче: создать восстанавливаемый backup (например `pg_dump` + метаданные в volume).
- План обязан описывать rollback через этот backup / обратные SQL.

### 7.4 Граница «показать в README»
Явно указать: где в коде Policy Gate, какие команды forbidden, как approve привязан к plan_id, как readonly fs для инструкций.

---

## 8. Поведение агентов

### 8.1 Ops
- Цель: найти причину на **незнакомом** Linux (nginx, app, postgres, disk, perms, cron…) без hardcoded playbook.
- Tools: `ssh_run(command)`, `ask_human(question)`, `submit_plan(plan)`, `request_verify()`.
- План: шаги, риск, затронутые объекты; для данных — N записей, примеры, rollback.
- После execute → verify. Если verify fail → продолжить с учётом memory/journal.

### 8.2 Verify
- Независимый проход: свои проверки по одобренному плану и исходной задаче.
- Не выполняет mutate (или строго read-only policy).
- Вердикт: `pass` + evidence / `fail` + что не сошлось.

### 8.3 Memory
- Persistent (volume): факты о сервере, провалы, удачные проверки.
- Читать в начале задачи; писать после значимых находок.
- Не хранить секреты.

### 8.4 Watcher (optional)
- Редкий polling / cheap checks; эскалация только при повторяемом сигнале.
- Бюджет токенов: эвристики без LLM где возможно, LLM только на сомнительных алертах.

---

## 9. Lab-сервер (профиль `lab`)

Compose profile `lab`, сервис(ы) в `target_net`, DNS name `target`.

Состав:
- Debian/Ubuntu + `sshd`
- user `ops`, login по ключу, `sudo` NOPASSWD
- nginx + HTTPS (self-signed OK)
- веб-приложение + PostgreSQL с данными для «удали» / «начисли»
- ≥1 cron job (например backup БД)

Назначение: ломать самому и отлаживать агентов. **Не** зашивать пути lab в логику агента.

---

## 10. Контейнер агентов

- Одна команда: `docker compose up`
- Процесс агента **не root**
- Named volumes для journal, memory, backups
- Исходящая сеть: DeepSeek + выбранный канал; без лишних зависимостей
- Entrypoint даёт бинарь/скрипт CLI `ask|status|approve|reject|reply`

Структура репо (рекомендуемая):

```text
/
  docker-compose.yml
  .env.example
  README.md
  agent/           # orchestrator, agents, policy, ssh, journal, memory, cli
  lab/             # Dockerfile + app + sql seed + nginx + ssh
  journals/        # два обязательных прогона (или docs/journals)
  ARCH.md          # краткая архитектура (можно = этот файл сжатый)
```

---

## 11. Требования к сдаче (чеклист для ИИ)

1. Git-репо с **историей** коммитов (не один коммит).
2. README: запуск, архитектура, харнесс+канал и почему, allow/deny и где в коде, known limitations.
3. Журналы двух прогонов на lab: (A) поломка сервиса, (B) data-просьба.
4. Полный экспорт логов сессии AI-инструмента (без секретов).
5. Расход: токены/деньги на разработку и на один типичный прогон.

---

## 12. Критерии приёмки (acceptance)

Система принимается, если:

1. На **чужом** Linux с nginx/app/postgres агент находит нетривиальные поломки (не только restart) и чинит после approve.
2. Data-задачи меняют ровно согласованное; есть backup/rollback path.
3. Без approve mutate не происходит (проверить журналом).
4. Устаревший/изменённый план требует нового approve.
5. Verify реально ловит «ложный done».
6. CLI контракт и journal формат соблюдены.
7. Compose без privileged/socket; secrets не в git.
8. После `docker compose restart` memory на месте.

---

## 13. Порядок реализации для ИИ (итерации)

Делать **по порядку**, после каждого шага — smoke test:

1. **Skeleton compose** + сеть `target_net` + сервис `agent` hello + volumes.
2. **Lab** поднимается, SSH `ops@target` работает из agent-контейнера.
3. **CLI stubs** + state machine в памяти + journal writer.
4. **SSH tool** + Policy Gate (read allow, mutate deny без approve).
5. **Ops loop** (DeepSeek) → investigate → plan → awaiting_approval.
6. **Approve → execute** в рамках plan_id; backup before data mutate.
7. **Verify agent** + переходы verifying/done/retry.
8. **Memory volume** + запись/чтение.
9. **Два полных прогона** + сохранить journals.
10. **README**, `.env.example`, подчистить секреты, разбить на осмысленные коммиты.
11. (Optional) Watcher.

Не переходить к следующему шагу, пока предыдущий не проходит ручной проверкой.

---

## 14. Рекомендации по выбору (чтобы ИИ не расползался)

- **Харнесс:** простой custom ReAct/tool-loop на Python предпочтительнее тяжёлого фреймворка, если нет сильной причины иначе — проще доказать policy gate.
- **Канал:** начать с CLI-only (= тестовый вход); web/messenger — только если останется время.
- **Язык:** Python 3.11+ разумный default.
- **План:** structured JSON внутри + human-readable `message`.
- **Идемпотентность execute:** шаги плана с проверкой «уже сделано».

---

## 15. Definition of Done для исполнителя

- [ ] `docker network create target_net && docker compose --profile lab up -d` работает с нуля по README
- [ ] Сценарий A (сервис) и B (данные) проходят через CLI до `done` с verify
- [ ] Попытка mutate до approve → deny + видно в journal
- [ ] Forbidden команда → deny всегда
- [ ] Агент не завязан на lab-specific paths в коде/промптах «как истина»
- [ ] Нет секретов в git; `.env.example` полный
- [ ] README закрывает все пункты сдачи
- [ ] Два journal-файла + оценка токенов приложены

---

## 16. Промпт-обёртка для старта сессии ИИ

Скопировать исполнителю:

> Реализуй систему по ARCH-TZ-ai-ops-agents.md без отклонений от контракта CLI/journal/env/compose.  
> Иди по §13 пошагово. После каждого шага покажи команды проверки и результат.  
> Safety Gate — в коде, не в промпте.  
> Не используй privileged и docker.sock.  
> Не клади API keys в репозиторий.  
> Не оптимизируй под красоту UI — сначала контракт и два агента.  
> Watcher не начинай, пока §13 пункты 1–10 не зелёные.
