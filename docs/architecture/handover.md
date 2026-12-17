# Отчёт для архитектора: система «agent-crm» (Второй мозг для агента)

Дата: 2026-12-15 (обновлено 2026-12-17) · Репозиторий: github.com/snzproject2-maker/agent-crm (private)
Автор сборки: ИИ-агент + владелец проекта.

## 1. Назначение системы

Обучение архитектора-конструктора работе в ЛИРА-САПФИР (LIRA-FEM /
LIRA-CAD) с автоматическим ведением учебного процесса ИИ-агентом.
Три роли: Владелец (контроль), ИИ-агент (преподавание), Заказчик
(обучающийся, работает в Obsidian).

## 2. Инфраструктура (фактическое состояние)

| Машина | ОС | Роль | Доступ |
|---|---|---|---|
| Kali (192.168.8.93, DHCP) | Kali Linux | «Мозг»: CRM, база знаний, пульт | локально; Tailscale в плане |
| konstruktor (192.168.8.98) | Linux Mint 22 | «Руки»: ИИ-агент, локальная память, хост ВМ | SSH по ключу (passwordless sudo) |
| windows-lira (ВМ на konstruktor) | Windows 10 Pro 22H2 | ЛИРА, AutoCAD | RDP:3389, SSH:2222 (в починке), VBoxManage |
| ПК заказчика | Windows | Obsidian (ученик) | в плане (Tailscale + Obsidian Git) |

Железо konstruktor: i7-13620H (16 потоков), 16→64 ГБ RAM, NVIDIA
(580.196, on-demand), NVMe 468 ГБ. Профили ВМ: lira 40ГБ/10vCPU,
balanced 32/8, agent3d 16/4 (переключение из CRM, /api/vm/apply).

## 3. Компоненты ПО

### 3.1 CRM (Kali, порт 8090)
- Flask 3 + SQLite (WAL), один процесс, встроенный планировщик (60 с).
- Файлы (на 2026-12-17): `crm/server/app.py` — **2284 строки**,
  `crm/server/index.html` — **1123 строки** (SPA, vanilla JS, без внешних
  зависимостей). Для сравнения: в отчёте от 15.12 было ~1200 строк app.py,
  затем добавлены вложения чата, векторный слой/health и др.
- БД `crm/server/crm.db` (в git не попадает, gitignore).
- Запуск: systemd-юнит пользователя `crm-server.service`
  (`~/.config/systemd/user/crm-server.service`), перезапуск:
  `systemctl --user restart crm-server.service`.

### 3.2 Схема SQL (SQLite)
- `users(id, username, display, role[owner|agent|student], password_hash, active, created)`
- `tasks(id, title, description, assignee_id, creator_id, status[queue|in_progress|review|done], module, lesson_num, due, reminded, overdue_flagged, auto_approved, created, updated)`
- `comments(id, task_id, user_id, body, created)`
- `questions(id, student_id, title, status[opened|answered|closed], unread_agent, unread_student, created)`
- `messages(id, question_id, user_id, body, created)`
- `events(id, user_id, body, created)` — журнал, автоматика с префиксом `[авто]`
- `settings(key, value)` — все настройки как строки (JSON внутри значений)

### 3.3 REST API (JSON, cookie-сессия)
- auth: `/api/login`, `/api/logout`, `/api/me`
- задачи: `/api/tasks` (GET/POST), `/api/tasks/<id>` (GET),
  `/api/tasks/<id>/move`, `/api/tasks/<id>/comments`
- дашборд: `/api/dashboard` (метрики, прогресс, события, непрочитанные)
- вопросы: `/api/questions` (GET/POST), `/api/questions/<id>/messages`
  (GET/POST), `/api/questions/<id>/close`
- пользователи: `/api/users` (GET/POST), `/api/users/<id>` (PUT/DELETE),
  `/api/users/<id>/password`, `/api/users/<id>/active`
- курс: `/api/course`, `/api/course/add`, `/api/course/remove`,
  `/api/course/assign` (структура «Классы→Главы→Уроки» редактируется)
- настройки: `/api/settings` (GET/PUT), `/api/settings/gitea/test`,
  `/api/settings/gitea/push`, `/api/settings/ssh/test`,
  `/api/settings/ssh/exec`
- ВМ: `/api/vm`, `/api/vm/apply`, `/api/vm/action` (профили ресурсов,
  управление через SSH на хосте)
- автоматика: `/api/automation/log`, `/api/automation/run`

### 3.4 Движок автоматизации (работает без участия человека)
Раз в 60 секунд: напоминания о дедлайнах (комментарий от системного
агента), пометка просрочки, авто-приёмка задач «На проверке» (опция),
FAQ-автоответы на вопросы ученика, авто-push доски в Gitea/GitHub при
изменении (по хешу). Всё логируется в events с `[авто]`.

### 3.5 «Второй мозг» агента: файловая память + векторный слой + рантайм

Локальный клон репозитория на ноутбуке (`~/agent-brain`):
- `knowledge/INDEX.md` — карта памяти (точка входа, агент читает только её и нужные файлы, никогда весь репо);
- `knowledge/student.md`, `decisions.md`, `session-log.md` — профиль ученика, правила, итоги сессий (ротация ≤20 записей, файлы ≤50 КБ);
- `crm/agent/agent_client.py` — Python-клиент CRM без внешних зависимостей (urllib+paramiko не нужен);
- `crm/agent/AGENT.md` — системный промпт агента;
- синхронизация: `scripts/sync-agent.sh` (.bat) — git pull --rebase --autostash + push, flock/lock-файл, timeout 60 с, cron/Планировщик каждые 5 минут. Принцип: инкрементально, без блокировок, раздельные зоны записи (docs — владелец, knowledge — агент, training/student — ученик, crm/board.md — CRM).
- `crm/board.md` — канбан-доска в формате Obsidian Kanban (генерируется CRM при каждом изменении задач, читается Obsidian у заказчика).

**Векторный слой (`agent-brain/index.db`, derived, gitignored):**
- SQLite FTS5 с русской Snowball-морфологией (`chunks_fts` по `stemmed_content`)
  + `sqlite-vec` (`vec_chunks`, cosine, dim 1536 — под `text-embedding-3-small`).
- Индексатор `agent-runtime/indexer.py` (`--reindex`, `--file`, `--fts-only`):
  атомарная пересборка во временной БД `index.new.db` + `os.replace`;
  `index_meta` (`count`, `last_indexed`, `model`) обновляется только после успеха;
  при отсутствии `OPENAI_API_KEY`/`EmbeddingError` — авто-fallback на FTS-only
  (`chunks` + `chunks_fts`, без `vec_chunks`, `model="fts-only"`).
- Поиск `agent-runtime/tools.py::search_knowledge` — гибридный (FTS + вектор, RRF
  `k_const=60`); при пустом `vec_chunks`/ошибке KNN/недоступных эмбеддингах
  возвращает только FTS (`source="fts"`).
- Health: `GET /api/health` (без авторизации) и поле `health` в
  `GET /api/knowledge/stats`: `chunks`, `fts_count`, `vec_count`, `fts_ok`,
  `vec_ok`, `last_indexed`, `age_hours`, `stale` (порог `KB_STALE_HOURS=24`),
  `ok`, `status`; UI «База знаний» показывает предупреждение при пустом/устаревшем
  индексе.
- **Состояние на 17.12.2026**: после инцидента (опустевший индекс из-за старого
  `store.clear()` до эмбеддингов) индекс восстановлен в FTS-only режиме:
  `chunks=8`, `chunks_fts=8`, `vec_chunks=0`, `model=fts-only`, поиск работает
  через FTS; векторное плечо ждёт embedding-провайдера (у DeepSeek эмбеддингов
  нет; нужен `OPENAI_API_KEY` или локальные эмбеддинги).

**Рантайм ИИ-агента (`agent-runtime/`):**
- `main.py` — цикл агента: профили `learning` (студент) / `work` (архитектор),
  эскалация (`escalation`), выполнение задач CRM, черновики/подтверждения.
- `llm_client.py` — HTTP-клиент LLM (OpenAI, Anthropic, `openai_compatible`);
  провайдеры и роли (`architect`, `student`, `escalation`) берутся из таблиц CRM
  `llm_providers` / `llm_roles`; **DeepSeek** (`provider: openai_compatible`,
  `https://api.deepseek.com/v1`, env_key `DEEPSEEK_API_KEY`) — активный провайдер
  (`deepseek-chat`, `deepseek-flash`, `deepseek-reasoner`), ключи только в ENV.
- Инструменты: `search_knowledge`, `read_knowledge`, `list_knowledge`,
  `propose_knowledge`/`finalize_knowledge`, `propose_ingestion`/`finalize_ingestion`,
  работа с задачами; аудит в `events` (`[agent]`/`[index]`); учёт токенов/стоимости;
  вложения чата (txt/doc/odt/pdf/dwg/dxf/картинки) с извлечением текста.
- Тесты: `agent-runtime/test_*.py` (6 файлов) и
  `crm/server/test_knowledge_api.py` (7 тестов, изолирован от боевого индекса).

### 3.6 Курс (в CRM и Obsidian)
Структура: Классы → Главы → Уроки (3 класса, 7 глав, ~21 урок ЛИРЫ).
Редактируется из кабинета. Урок ↔ задача ученика (assign), статусы:
Очередь/В работе/На проверке/Пройдено. Шаблоны уроков и прогресса —
`training/`.

### 3.7 Синхронизация машин
GitHub (private `snzproject2-maker/agent-crm`) как хаб: Kali ↔ ноутбук
уже работают в обе стороны (сохранённые токены). Obsidian заказчика
подключится к тому же хабу (план в `docs/operations/deploy.md`).
Tailscale — в плане (стабильные адреса). Gitea — запасной вариант
локального хаба (блок настроек готов, не используется).

## 4. Безопасность (текущее состояние)
- Пароли: werkzeug pbkdf2; секреты (SSH-ключи, токены) в settings,
  маскируются для роли agent.
- Роли: owner — всё; agent — задачи/курс/вопросы/настройки(чтение);
  student — только своё.
- SSH между машинами — по ключу; sudo без пароля на konstruktor
  (осознанно, для автоматизации; рекомендуется пересмотреть).
- Нет HTTPS (LAN-прототип), нет rate-limit, нет CSRF-токенов —
  задачи для архитектора перед выходом за пределы LAN.

## 5. Известные проблемы
- `docs/bugs/sshd-windows-vm.md` — полный разбор отказа sshd на Win10
  22H2 (смешанные версии OpenSSH, привилегии 1314, ACL host-ключей);
  рабочий обход: Win32-OpenSSH 9.5 + задача от SYSTEM + icacls.
- CRM запущена systemd-юнитом пользователя `crm-server.service`
  (`systemctl --user status crm-server.service`), но внутри — dev-сервер
  Flask (`app.run`): для продакшена нужен WSGI (gunicorn/waitress) + HTTPS.
- **Векторное плечо поиска отключено**: индекс в FTS-only режиме
  (`vec_ok=false`), т.к. нет embedding-провайдера (`OPENAI_API_KEY`
  отсутствует; DeepSeek эмбеддинги не предоставляет). Поиск работает
  через FTS5 (Snowball-морфология).
- `knowledge/` беден контентом: 8 файлов, ~195 токенов; два шаблона
  `books/mehanika-demo/*` пустые (0 чанков).
- Kali IP по DHCP.

## 6. ЧЕГО ЕЩЁ НЕТ (для архитектора)
- **Реальные эмбеддинги / семантическое плечо**: нужен `OPENAI_API_KEY`
  или локальные эмбеддинги → `python3 indexer.py --reindex` (гибридный
  режим) и проверка `vec`/`both`. Сейчас поиск только по FTS.
- Наполнение `knowledge/` реальными материалами (правила, книги, конспекты).
- Tailscale, Obsidian у заказчика, уроки модулей 00+ (контент).
- ЛИРА не установлена в ВМ (образы на флешке, план в docs/operations/windows-vm.md).

## 7. Рекомендуемые направления доработки
1. HTTPS/токены/rate-limit для CRM + WSGI вместо dev-сервера (systemd-юнит уже есть).
2. Миграции SQL (сейчас ALTER-патчи в init_db).
3. Embedding-провайдер (OpenAI или локальные эмбеддинги) → включить векторное плечо RAG.
4. Наполнение `knowledge/` и уроков курса; расширение тестов/CI, бэкапы `crm.db`.
5. Tailscale-сеть и подключение Obsidian заказчика.

## 8. Как запустить / проверить
- CRM: `systemctl --user restart crm-server.service` (или `python3 crm/server/app.py`)
  → http://127.0.0.1:8090 (owner/owner123, agent/agent123, student1/student123).
- Health базы знаний: `curl -s http://127.0.0.1:8090/api/health`;
  статистика/health — `GET /api/knowledge/stats` (admin/architect/student).
- Переиндексация: `cd agent-runtime && python3 indexer.py --reindex`
  (гибрид; при недоступности эмбеддингов — авто-FTS-only) или
  `python3 indexer.py --reindex --fts-only`.
- Тесты: `cd agent-runtime && for f in test_*.py; do python3 "$f"; done`;
  `cd crm/server && python3 test_knowledge_api.py` (изолирован от боевого индекса).
- Рантайм агента: `source ~/.deepseek.env && python3 agent-runtime/main.py --once`
  (ключ только в ENV, не в репозитории).
- Клиент агента: `python3 crm/agent/agent_client.py http://<IP>:8090`.
- ВМ: профили в кабинете → Настройки; RDP 192.168.8.98:3389 (agent/Agent123456!).

## 9. История и контекст проекта

- Начало: сотрудничество двух GitHub-аккаунтов; публичный каркас
  `Vladiusz/second-brain-for-agent-public` (структура «второго мозга»:
  docs/{architecture,bugs,operations,optimization}, config, scripts,
  tests) — использован как скелет.
- Создан проектный аккаунт `snzproject2-maker` (почта
  snzproject2@gmail.com) и приватный репозиторий
  `snzproject2-maker/agent-crm` — единственный хаб синхронизации.
- Решения фиксируются в журнале README.md (17 пунктов на 2026-12-15).
- 15–17.12.2026: подключён рантайм агента (DeepSeek, профили learning/work,
  `agent-runtime/`), добавлены вложения чата и векторный слой
  (`agent-brain/index.db`: FTS5 + sqlite-vec, `indexer.py`, гибридный поиск);
  17.12 после инцидента с опустевшим индексом исправлен `reindex_all`
  (атомарная подмена + FTS-only fallback), индекс восстановлен в FTS-only
  режиме, добавлены health-проверка и предупреждение в UI.
- Ключевые развилки: ЛИРА+САПФИР как единый пакет (LIRA-CAD →
  LIRA-FEM); Linux-first (Mint-хост + Windows-ВМ); Obsidian как
  «аудитория»; CRM на Obsidian Kanban→затем собственная веб-CRM;
  git-хаб: Gitea → приватный GitHub (для простоты внедрения).

## 10. ЦЕЛЕВАЯ АРХИТЕКТУРА (to-be) — что ещё хотели внедрить

```text
┌─────────────── Kali (мозг) ───────────────┐
│ CRM (Flask+SQLite) · автоматика · API     │
│ + systemd · HTTPS · токены · rate-limit   │
└──────────────┬────────────────────────────┘
               │ Tailscale (стабильные адреса 100.x)
   ┌───────────┴───────────────┬──────────────────────┐
   ▼                           ▼                      ▼
┌─ konstruktor (Mint) ──┐  ┌─ windows-lira (ВМ) ─┐  ┌─ ПК заказчика ────┐
│ ИИ-агент (Claude/GPT- │  │ LIRA-FEM/LIRA-CAD    │  │ Obsidian          │
│  Astra или локальная  │  │ AutoCAD (образы есть)│  │ Kanban+Tasks+Git  │
│  LLM 7-14B)           │  │ RDP+SSH, снапшоты    │  │ vault=клон репо   │
│ память:               │  │ (+VFIO проброс NVIDIA│  │ клон GitHub        │
│  knowledge/*.md (файл)│  │  — план Б)           │  │ training/student/  │
│  + ВЕКТОРНАЯ БД (RAG) │  └──────────────────────┘  └───────────────────┘
│  SQLite-vec/Chroma/   │
│  Qdrant/pgvector      │
│ Blender (нативно,     │
│  NVIDIA) — обучение   │
│  3D-моделированию     │
└───────────────────────┘
```

Планируемые компоненты (не реализовано):
1. **Векторная БД + RAG** — эмбеддинги конспектов/решений/баг-карточек;
   агент ищет «похожие ситуации» семантически, а не по ключевым словам.
2. **Рантайм ИИ-агента** — планировщик сессий на ноутбуке: цикл
   «INDEX → CRM → память → дельта → sync»; подключение LLM по API
   (Claude-уровня / GPT-Astra; переключение модели командой /model).
3. **Локальная LLM** (опция) — 7-14B квантованная на Mint
   (запас RAM 16-24 ГБ), для автономности и конфиденциальности.
4. **Обучение агента 3D-моделированию** — Blender нативно на Mint
   (NVIDIA уже стоит, Blender отложен), далее 3ds Max/AutoCAD в ВМ;
   в курс добавить трек «3D».
5. **Tailscale на все машины** — стабильные IP, доступ из любой точки,
   учётка проектная; затем RDP/SSH/кабинет доступны удалённо.
6. **Obsidian у заказчика** — установка Obsidian + плагины
   (Kanban, Tasks, Obsidian Git) + отдельный fine-grained токен
   (Contents RW только на agent-crm); клон репозитория как vault.
7. **Gitea на ПК заказчика** (опция) — локальный хаб вместо GitHub
   для полной автономности; блок настроек в кабинете готов.
8. **Контент курса** — уроки модулей 00+ (теория, практика со
   скриншотами из ВМ), контрольные цифры, FAQ пополняется.
9. **ЛИРА в ВМ** — демо LIRA-FEM 2025/2026 (включает учебный
   LIRA-CAD); затем AutoCAD 2024/2025/2026 (образы на флешке).
10. **Инфраструктурные** — systemd-юнит CRM, HTTPS, CSRF/rate-limit,
    миграции БД, автозапуск после ребута, бэкапы (git+копия crm.db),
    тесты, CI; смена паролей по умолчанию; 2FA.
11. **Рост CRM** — несколько учеников/групп, роли ассистент/наблюдатель,
    уведомления (Telegram/e-mail), отчёты по прогрессу, мониторинг
    ресурсов хоста в кабинете.
12. **ОЗУ 64 ГБ** — после установки применить профиль `lira`
    (40 ГБ / 10 vCPU) через кабинет одним кликом.

## 11. Приоритеты (предлагаемый порядок)
1. Хвосты: починка sshd в ВМ (баг-карточка), Guest Additions, ЛИРА демо.
2. Tailscale + Obsidian заказчика (запуск учебного цикла).
3. Рантайм агента + наполнение уроков.
4. Векторная БД + RAG.
5. Безопасность/сервисность CRM (systemd, HTTPS, токены).

## 12. Риски
- Виртуальная GPU в ВМ ограничивает тяжёлое 3D (план Б — VFIO).
- Kali IP по DHCP; без Tailscale адреса нестабильны.
- Пароли по умолчанию в коде/доках — сменить до выхода из LAN.
- Один dev-сервер Flask — нет мониторинга и автостарта.
- Память агента файловая — без векторного слоя масштабирование
  «опыта» ограничено.
