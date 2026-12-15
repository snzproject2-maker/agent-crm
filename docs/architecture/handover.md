# Отчёт для архитектора: система «agent-crm» (Второй мозг для агента)

Дата: 2026-12-15 · Репозиторий: github.com/snzproject2-maker/agent-crm (private)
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
- Файлы: `crm/server/app.py` (~1200 строк), `crm/server/index.html`
  (SPA, vanilla JS, без внешних зависимостей).
- БД `crm/server/crm.db` (в git не попадает, gitignore).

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

### 3.5 «Второй мозг» агента — ФАЙЛОВЫЙ, не векторный
Локальный клон репозитория на ноутбуке (`~/agent-brain`):
- `knowledge/INDEX.md` — карта памяти (точка входа, агент читает только её и нужные файлы, никогда весь репо);
- `knowledge/student.md`, `decisions.md`, `session-log.md` — профиль ученика, правила, итоги сессий (ротация ≤20 записей, файлы ≤50 КБ);
- `crm/agent/agent_client.py` — Python-клиент CRM без внешних зависимостей (urllib+paramiko не нужен);
- `crm/agent/AGENT.md` — системный промпт агента;
- синхронизация: `scripts/sync-agent.sh` (.bat) — git pull --rebase --autostash + push, flock/lock-файл, timeout 60 с, cron/Планировщик каждые 5 минут. Принцип: инкрементально, без блокировок, раздельные зоны записи (docs — владелец, knowledge — агент, training/student — ученик, crm/board.md — CRM).
- `crm/board.md` — канбан-доска в формате Obsidian Kanban (генерируется CRM при каждом изменении задач, читается Obsidian у заказчика).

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
- CRM работает как `python3 crm/server/app.py` (dev-сервер Flask) —
  нужен systemd-юнит/WSGI.
- Kali IP по DHCP.

## 6. ЧЕГО ЕЩЁ НЕТ (для архитектора)
- **Векторной БД нет.** Семантическая память агента сейчас файловая
  (Markdown). Кандидаты для внедрения: SQLite-vec / Chroma (лёгкие,
  локальные) или Qdrant/pgvector. Сценарий: эмбеддинги конспектов и
  решений → поиск «похожие ситуации» для агента.
- Сам ИИ-агент (Claude/GPT-Astra) ещё не подключён — есть клиент и
  промпт, нет рантайма/цикла запуска.
- Tailscale, Obsidian у заказчика, уроки модулей 00+ (контент).
- ЛИРА не установлена в ВМ (образы на флешке, план в docs/operations/windows-vm.md).

## 7. Рекомендуемые направления доработки
1. Вынести CRM в сервис (systemd) + HTTPS/авторизация по токенам.
2. Миграции SQL (сейчас ALTER-патчи в init_db).
3. Векторный слой памяти агента (SQLite-vec/Chroma) + RAG-поиск.
4. Рантайм агента на ноутбуке (планировщик сессий, подключение LLM).
5. Tailscale-сеть и подключение Obsidian заказчика.
6. Тесты (tests/ пуст), CI, бэкапы (сейчас бэкап = git).

## 8. Как запустить / проверить
- CRM: `python3 crm/server/app.py` → http://127.0.0.1:8090
  (owner/owner123, agent/agent123, student1/student123).
- Клиент агента: `python3 crm/agent/agent_client.py http://<IP>:8090`.
- ВМ: профили в кабинете → Настройки; RDP 192.168.8.98:3389 (agent/Agent123456!).
