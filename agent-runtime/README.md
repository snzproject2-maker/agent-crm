# agent-runtime — рантайм ИИ-агента «Второй мозг»

Этап 2.1: скелет рантайма + профиль **learning** (ingestion книг, модель gpt-4o-mini).
Этап 2.2: профиль **work** (знания из диалога + задачи CRM, модель gpt-4o).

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
