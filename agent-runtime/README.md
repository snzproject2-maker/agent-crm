# agent-runtime — рантайм ИИ-агента «Второй мозг»

Этап 2.1: скелет рантайма + профиль **learning** (ingestion книг, модель gpt-4o-mini).
Этап 2.2: профиль **work** (знания из диалога + задачи CRM, модель gpt-4o).
Этап 2.3: **escalation** — повышение до o1/Claude по триггерам.
Этап 2.4: **mode execution** — опрос задач CRM (assigned/queue), выполнение, review.

## Структура

| Файл | Назначение |
|---|---|
| `config.yaml` | модели (learning/work/escalation), лимиты, CRM, knowledge, цены |
| `llm_client.py` | LLM-клиент: OpenAI + Anthropic по HTTP, ретраи 3× на 429/5xx, таймаут 60 с; ключи из ENV |
| `tools.py` | инструменты профиля learning: `list_knowledge`, `propose_ingestion`, `finalize_ingestion`, `ask_clarification`; шаблон знания; запись в `knowledge/books/<slug>/`, обновление INDEX.md, git-коммит `[agent]` |
| `context_builder.py` | системный промпт + INDEX + список книг (без векторного поиска) |
| `audit.py` | запись событий в таблицу `events` CRM с префиксом `[agent]` (токены, стоимость, модель) |
| `main.py` | цикл: `pending` → LLM+инструменты → `agent-reply`; подтверждения → `finalize_ingestion` |
| `state/` | `drafts.json` (ожидающие черновики), `usage.json` (дневной расход) |

## Запуск

```bash
cd agent-runtime
python3 main.py                # боевой режим (нужен OPENAI_API_KEY в ENV)
python3 main.py --mock         # заглушка LLM для разработки без ключей
python3 main.py --once         # один цикл и выход
```

Перед запуском в CRM включите режим рантайма (чтобы `/api/chat/message`
не отвечал заглушкой): настройка `chat_runtime_enabled = "1"`
(админка → или `PUT /api/settings`).

Пароль сервисной учётки CRM — из ENV `CRM_AGENT_PASSWORD` (dev-фолбэк `agent123`).

## Переменные окружения

- `OPENAI_API_KEY` — ключ OpenAI;
- `ANTHROPIC_API_KEY` — ключ Anthropic (для моделей `claude*`);
- `OPENAI_BASE_URL` / `ANTHROPIC_BASE_URL` — опционально;
- `CRM_AGENT_PASSWORD` — пароль учётки `agent` в CRM.

## Поток learning (ingestion)

1. Студент пишет в чат (например: «загрузи книгу /ingest mehanika»).
2. Рантайм видит непрочитанное через `GET /api/chat/pending?mode=learning`.
3. LLM (gpt-4o-mini) с инструментами предлагает разметку: `propose_ingestion`
   → черновик показывается в UI справа, ничего не записано.
4. Студент нажимает **Подтвердить** → система пишет `[draft:<id>]`.
5. Рантайм находит подтверждение → `finalize_ingestion`: файлы
   `knowledge/books/<slug>/NN-*.md` (frontmatter: type/slug/tags/source/date/status,
   секции: Описание, Когда применять, Входы, Выходы, Ограничения, Примеры, Связи),
   обновление `knowledge/INDEX.md`, git-коммит `[agent] ingestion: <slug>`,
   отчёт в чат.

## Лимиты и учёт

- `max_tool_calls_per_task`, `max_tokens_per_task` — на одно сообщение;
- `max_cost_per_day_usd` — дневной бюджет (считается по `pricing_usd_per_1m`),
  при исчерпании агент отвечает отказом и пишет событие `limit_exceeded`;
- все расходы и tool-calls пишутся в `events` (`[agent] … tokens_in=… tokens_out=… cost_usd=…`).

## Поток work (знания из диалога + задачи)

1. Архитектор (admin/architect) пишет в чат режима «Работа» (gpt-4o):
   - «запиши правило …» → `propose_knowledge(files=[{type, slug, content}])`
     (типы: `rule` → `knowledge/rules/`, `principle` → `knowledge/principles/`,
     `tool` → `knowledge/tools/`; frontmatter `source: dialog`);
   - черновик появляется справа; после **Подтвердить** → `finalize_knowledge`:
     запись файлов, обновление INDEX.md (блок `<!-- knowledge:start -->`),
     git-коммит `[agent] knowledge: <slug>`, отчёт в чат;
   - «/update <id> <in_progress|review>» → `update_task` (смена статуса + комментарий);
   - «/review <id>» → `request_review` (статус review + комментарий с причиной).
2. Защита: задачи в статусе `done` не изменяются; допустимые статусы только
   `in_progress` / `review`.
3. Контекст work: системный промпт (границы: не менять настройки, не трогать
   users, не выходить за knowledge.root) + INDEX + до 3 релевантных файлов
   knowledge/ (по совпадению слов) + сводка текущих задач CRM.
4. Все действия (chat_reply, update_task, request_review, knowledge_finalized)
   пишутся в `events` с тегом `[agent]`, токенами и стоимостью.

## Escalation (этап 2.3)

Триггеры (`detect_escalation` в `main.py`):
- `unsure` — ответ основной модели содержит «не уверен / затрудняюсь / uncertain / not sure»;
- `priority_high` — в сообщении пользователя «priority: high / приоритет: высокий / срочно / #high»;
- `review_rejected` — «отклонён / на доработку / /reject»;
- `long_tool_chain` — число вызовов инструментов > `escalation.max_tool_calls_without_result` (по умолчанию 3).

Модель escalation берётся из таблицы `llm_roles` CRM (роль `escalation`, например `o1`
или `claude-*`; фолбэк — `model_escalation` из `config.yaml`). Вызов — `llm_client.escalate()`
(без инструментов, по уже собранному контексту). В `events` пишется:
`[agent] escalation session=… model=<модель> tokens_in=… cost_usd=… payload={"reason": "<триггер>", "from_model": "…", "to_model": "…"}`.
Без триггера используется модель профиля по умолчанию (learning gpt-4o-mini / work gpt-4o).

## Mode execution — интеграция с задачами (этап 2.4)

```bash
python3 main.py --tasks                 # цикл: брать задачи queue → выполнять → review
python3 main.py --tasks --once          # обработать одну задачу
python3 main.py --tasks --once --dry-run  # план без реального LLM и без изменений CRM
python3 main.py --once                  # (без --tasks) один цикл чата, как раньше
```

Поток одной задачи (`execute_task`):
1. `GET /api/tasks` → первая задача в статусе `execution.assigned_status` (по умолчанию `queue`).
2. Проверка `max_cost_per_day_usd` (при превышении — задача не берётся, событие `limit_exceeded`).
3. Взятие: `queue → in_progress` + комментарий «🤖 Агент взял задачу в работу», событие `task_taken`.
4. Контекст: `build_execution_messages` — инструкция исполнителя + INDEX + до 3 релевантных
   файлов knowledge/ + описание задачи.
5. LLM (`model_work` = gpt-4o) + инструменты (`WORK_TOOLS`): `list_knowledge`, `request_review`,
   `update_task`, `ask_clarification` … цикл tool_calls до финального ответа.
6. Финальный ответ пишется комментарием к задаче; `request_review` переводит её в `review`.
7. Учёт: токены/стоимость в `state/usage.json` + событие `task_executed` (`[agent] … tokens_in=… cost_usd=…`).

`--dry-run`: LLM = mock, мутации CRM отключены — печатается план (`would_call`)
и пишется событие `task_dry_run`.

Ограничения безопасности: задача в `done` не меняется; агенту недоступны настройки,
пользователи и SSH к Windows-ВМ.

## DeepSeek (этап C) и удалённый рантайм на ноутбуке Mint

- Провайдер `deepseek` (`provider: openai_compatible`, base_url `https://api.deepseek.com/v1`,
  env_key `DEEPSEEK_API_KEY`) — вкладка DeepSeek в «Настройки → Модели и ключи».
- Рантайм берёт роли из `llm_roles` CRM (architect / student / escalation) и маршрутизирует
  модель к провайдеру из `llm_providers` (provider/base_url/env_key) — при смене роли
  в кабинете рантайм подхватывает её на следующем цикле.
- Pricing DeepSeek — в `config.yaml` (`pricing_usd_per_1m`, пиковые ставки USD/1M).
- **Запуск на другой машине (ноутбук)**: локальной БД CRM там нет — рантайм работает через API:
  - `CRM_BASE_URL=http://<IP-Kali>:8090` (override в ENV) — адрес CRM;
  - роли/провайдеры — `GET /api/agent/llm-config`;
  - аудит — `POST /api/agent/events` (fallback audit.py, если файла crm.db локально нет);
  - ключ LLM — в ENV (`source ~/.deepseek.env`, файл 0600, не в git).
- Пример: `source ~/.deepseek.env && CRM_BASE_URL=http://<IP-Kali>:8090 python3 main.py --tasks --once`.

### PDF в рабочем и учебном чате

На машине рантайма нужны команды `pdftotext` и `pdftoppm` (пакет
`poppler-utils`). Для PDF из текущего диалога рантайм загружает оригинал
через CRM и сохраняет его и текст по физическим страницам в локальном
`state/pdf/`. Кэш разделён по серверу CRM, диалогу и вложению. Он содержит
копии проектных документов и исключён из Git. Пока файлы присутствуют в
истории диалога, кэш можно восстановить из CRM.

Модель получает текст страниц либо, для длинного документа, сокращённый
обзор. Инструмент `inspect_pdf` ищет по всему извлечённому тексту, читает
страницу по номеру и смещению и передаёт изображение выбранного листа
модели с поддержкой изображений (до четырёх листов за ответ). Для сканов
без текстового слоя доступно изображение страницы; OCR не выполняется.
Номер страницы PDF и проектный номер листа могут различаться.

### Поиск вариантов КМ и АПС

В корне комплекта нужны «Реестр файлов.csv» и папка «Материалы» с разделами.
На машине с комплектом подготовьте ZIP командой
`python3 agent-runtime/revision_audit.py "папка комплекта" "альбомы.zip"`.
В CRM выберите «Новая задача» → «КМ и АПС · проверка редакций» и приложите ZIP
до 20 МиБ. На машине исполнителя нужен пакет poppler-utils. Обработчик сверяет
фактические PDF с реестром, извлекает первые страницы и группирует варианты
прачечной и гаража. Прочие здания требуют ручной идентификации. Результат ZIP
в карточке включает номера страниц приложения и вопросы для подтверждения ГИП.

### Контроль замечаний по листам

Для типа задачи «Контроль замечаний по листам» подготовьте ZIP до 20 МиБ
с оригиналом DOC, исходными PDF и файлом «Проверка.json» в корне. Имена в карте
должны совпадать с путями внутри ZIP. На машине исполнителя нужны catdoc и
poppler-utils. Пример карты:

```json
{
  "замечания": "Замечания.doc",
  "позиции": [{
    "тема": "Марка балки",
    "формулировка": "проверить маркировку балки",
    "листы": [["Гараж_КЖ.pdf", 19, ["Армирование балки БМ -1"]]],
    "запрос": "Подтвердите утверждённую редакцию листа."
  }]
}
```

Вторая позиция в каждой ссылке — номер страницы PDF с единицы. Для запроса
недостающего документа оставьте массив листов пустым. Исполнитель проверяет
цитату по DOC, каждую строку поиска по текстовому слою заданной страницы и
прикладывает копию этой страницы. Привязки, подписи и снятие замечания
подтверждает специалист. Карта задаётся для конкретной редакции исходников.
