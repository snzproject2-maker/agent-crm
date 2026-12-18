# Состояние проекта — сводка исходных данных

Дата сборки: 2026-12-18 · Репозиторий: `snzproject2-maker/agent-crm` (private)

Этот документ — единая точка входа: что за система, из чего состоит,
как запускается и в каком состоянии находится на 18.12.2026.
Детали — в профильных документах (`docs/`, `README.md`).

---

## 1. Что это за система

«Второй мозг для агента» — платформа для обучения архитектора-конструктора
работе в ЛИРА-САПФИР (LIRA-CAD → LIRA-FEM) с автоматическим ведением
учебного процесса ИИ-агентом.

Компоненты, которые работают вместе:

- **Веб-CRM** (Flask + SQLite, порт 8090) — задачи, курс, вопросы,
  чат с ИИ-агентом (режимы «Обучение» / «Работа»), база знаний,
  админка (пользователи, настройки LLM, здоровье системы).
- **Рантайм агента** (`agent-runtime/`) — цикл ИИ-агента: профили
  `learning`/`work`/`escalation`, инструменты поиска по базе знаний,
  чтение/запись глав, вложения (текст + vision), учёт токенов и стоимости.
- **База знаний** (`knowledge/`, `agent-brain/index.db`) — Markdown-правила,
  книги; индекс: SQLite FTS5 (русская морфология) + sqlite-vec
  (векторный поиск, гибридный RRF).
- **Windows-ВМ** `windows-lira` (VirtualBox) — ЛИРА и AutoCAD; управление
  с хоста-ноутбука: RDP/VRDE, проброс SSH, скрипт `scripts/vm-win.sh`.
- **Сеть** — Tailscale между Kali-«мозгом», ноутбуком и Windows-ВМ.

Три роли: Владелец (контроль), ИИ-агент (преподавание), Обучающийся
(Obsidian + CRM).

---

## 2. Структура репозитория

```text
docs/
  STATUS.md          ← этот файл: сводка всего
  progress.md        журнал сделанного (новое сверху)
  architecture/      архитектура, взаимодействие компонентов, отчёт handover
  bugs/              баг-карточки (sshd на Windows-ВМ и др.)
  operations/        эксплуатация: deploy, tailscale, windows-vm
  optimization/      железо, профили ВМ, планы развития
config/              примеры конфигурации (без секретов)
scripts/             vm-win.sh, sync-agent.sh/.bat
tests/               описание тестовых сценариев
training/            курс обучения: модули, шаблоны, прогресс ученика
crm/                 правила агента, клиент агента, доска задач
  server/            Flask-сервер CRM: app.py, index.html, тесты
agent-runtime/       рантайм ИИ-агента: main, context_builder, tools,
                     llm_client, indexer, embeddings, vector_store, audit,
                     morphology, тесты
agent-brain/         производный индекс знаний (index.db, в git не коммитится)
knowledge/           база знаний агента (Markdown)
```

В git не попадают (в `.gitignore`): `.env*`, `crm/server/crm.db*`,
`crm/server/secret.key`, `crm/server/uploads/`, `agent-brain/index.db*`,
`agent-runtime/state/`, логи и `__pycache__`.

---

## 3. Как запустить и проверить

### CRM
```bash
# сервис пользователя systemd
systemctl --user restart crm-server.service
# или вручную
python3 crm/server/app.py        # порт 8090
curl -s http://127.0.0.1:8090/api/health
```
Учётные записи: `owner`, `agent`, `student1…3` (пароли — в приватных
заметках владельца; сменить при первой возможности).

### Индекс знаний
```bash
cd agent-runtime && python3 indexer.py --reindex   # атомарная пересборка
# при недоступности эмбеддингов — авто-fallback на FTS-only
```
Проверка: `GET /api/health` (`chunks`, `fts_ok`, `vec_ok`, `last_indexed`, `stale`).

### Тесты
```bash
cd agent-runtime && for f in test_*.py; do python3 "$f"; done
cd crm/server && python3 test_attachments_extract.py && python3 test_knowledge_api.py
```
Тест `test_knowledge_api.py` изолирован от боевого индекса (временная БД).

### Windows-ВМ (на ноутбуке)
```bash
./scripts/vm-win.sh {start|start-gui|stop|save|status|ssh|snapshot|restore}
```

---

## 4. Что сделано (последние изменения)

| Дата | Что |
|---|---|
| 17.12 | Вложения чата: извлечение текста PDF/DOCX/ODT/RTF/DOC/XLSX/DXF/изображения, полный `text_content`, история вложений, OpenAI vision |
| 17.12 | Роли LLM переведены на OpenAI (`architect=gpt-4o`, `student=gpt-4o-mini`, `escalation=o1`); live vision проверен |
| 17.12 | DeepCode: удаление файлов только через подтверждение (`ask: delete-in-cwd/delete-out-cwd`) |
| 17.12 | `HONESTY_RULES` во всех промптах + защита существующих глав от перезаписи в `finalize_ingestion` |
| 17.12 | Админский блок «Здоровье системы»: `GET /api/admin/health`, heartbeat рантайма, экран `scr-health` (только admin) |
| 16.12 | Атомарный `reindex_all` + FTS-only fallback; health-проверка; восстановление индекса |

Полный журнал — `docs/progress.md`.

---

## 5. Что известно/открыто

- **Индекс** на 18.12: 8 чанков, `fts_ok=true`, `vec_ok=true`, модель
  `text-embedding-3-small`; после суток без переиндексации помечается `stale`.
- **Рантайм** работает на ноутбуке (systemd `agent-runtime.service`),
  опрашивает CRM каждые 3 с.
- **AutoCAD 2025** установлен в Windows-ВМ, но не запускается:
  `Autodesk CER - System Error: cer_dialog.exe is missing` — проблема
  модуля отчётов об ошибках Autodesk (диагностика приостановлена по
  запросу владельца).
- Открытые направления: наполнение базы знаний, fallback/эскалация моделей,
  чистка тестовых данных, бэкапы `crm.db`, WSGI/HTTPS, смена дефолтных
  паролей, CI, мониторинг, контент курса, локальная LLM, LIRA/AutoCAD.

---

## 6. Правила работы с репозиторием

- Никаких ключей, токенов и паролей в репозитории; конкретные адреса
  узлов и учётные данные — только в приватных заметках.
- Никаких локальных абсолютных путей конкретного компьютера.
- Секреты не коммитятся; `.env`, `crm.db`, `secret.key`, `index.db`,
  `uploads/` — в `.gitignore`.
- Синхронизация: `scripts/sync-agent.sh` (ноутбук, cron 5 мин):
  `git add/commit/pull --rebase/push`.
