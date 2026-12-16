# Прогресс проекта «Второй мозг для агента»

## Векторный слой — живой диалог с `search_knowledge` (проверка 16.12.2026)

### Итог коротко
- ✅ Живой диалог DeepSeek с инструментом `search_knowledge` работает в обоих профилях:
  **architect (work)** и **student (learning)** — tool вызывается, `tool_calls` парсятся,
  аудит пишется в `events`, ответ LLM опирается на найденный файл.
- ⚠️ Реальные эмбеддинги **не включены**: на Kali нет `OPENAI_API_KEY`; DeepSeek API
  эмбеддингов не предоставляет (`POST /v1/embeddings` → 404). Поиск фактически работает
  через **FTS-fallback** (штатный путь деградации, реализован в `tools.search_knowledge`).
- [ПРОБЕЛ] **Этап 2** (переиндексация реальными векторами) и **Этап 3**
  (`source: vec|both` на семантических запросах) — отложены до появления ключа
  эмбеддингов (`OPENAI_API_KEY` или иной embedding-провайдер).

### Ключи (значения не хранятся в репозитории/БД, только ENV)
| Ключ | Где | Статус |
|---|---|---|
| `DEEPSEEK_API_KEY` | `~/.deepseek.env` (совпадает с `~/Документы/srm/f.txt`) | валиден: `GET https://api.deepseek.com/v1/models` → 200 (`deepseek-flash`, `deepseek-v4-pro`). Эмбеддингов нет: `POST /v1/embeddings` → 404 `not_found_error` |
| `OPENAI_API_KEY` | отсутствует (нет в env, `~/.deepseek.env`, `~/.openai.env`, профилях) | нужен для эмбеддингов `text-embedding-3-small` (1536) |

### [ПРОБЕЛ] Этап 2 — переиндексация реальными эмбеддингами
- Не выполнена: нет `OPENAI_API_KEY`.
- Индекс `agent-brain/index.db` без изменений: **count=8**, `model=text-embedding-3-small`,
  `dim=1536`, `stemmer=russian`, `last_indexed=2026-12-16 04:09:43`, размер 0.535 МБ.
  Векторы в нём — синтетика от стаба `/tmp/embed_stub.py` → семантическое плечо недостоверно.
- Как закрыть: добавить `OPENAI_API_KEY` в ENV, затем
  `cd agent-runtime && source ~/.deepseek.env && python3 indexer.py --reindex`
  Проверить: exit 0, свежий `last_indexed`, рост размера `index.db`, count = число чанков.
- Ключ также нужен процессу CRM (страница «База знаний» / `/api/knowledge/search`,
  кнопка «Переиндексировать»): после добавления — перезапустить CRM.

### [ПРОБЕЛ] Этап 3 — гибридный поиск на реальных векторах
- `source: vec|both` пока не наблюдался: без ключа эмбеддингов `search_knowledge` уходит
  в FTS-fallback (в логах: «эмбеддинг запроса не получен … fallback на FTS»).
- Прогон 5 запросов 16.12.2026 (`tools.search_knowledge`, k=3, реальный индекс):

| # | Запрос | source | path | chapter | score | Вердикт |
|---|---|---|---|---|---|---|
| a | деформационные швы | fts | `rules/seysmicheskiy-shov.md` | Описание | 3.349 | ок (FTS) |
| b | подбор арматуры для плиты перекрытия | — | — | — | 0 | [ПРОБЕЛ] нужны векторы/контент |
| c | сейсмические нагрузки | — | — | — | 0 | [ПРОБЕЛ] нужны векторы/контент |
| d | СП 20.13330 | — | — | — | 0 | [ПРОБЕЛ] нужны векторы/контент |
| e | как назначить жёсткости | — | — | — | 0 | [ПРОБЕЛ] нужны векторы/контент |

- Причина «0» на b–e: в `knowledge/` нет соответствующих документов (сейчас 8 файлов,
  ~190 строк, 8 чанков; большинство разделов шаблонов пустые) + нет семантического плеча.
  После добавления ключа — повторить и убедиться, что появляется `vec`/`both`.

### ✅ Этап 4 — живой диалог architect (work, DeepSeek)
- Сессия 4 (work, user=architect), запрос:
  «Найди в базе знаний правило про сейсмические швы и кратко перескажи».
- Рантайм: `python3 main.py --once` (DEEPSEEK_API_KEY в ENV; роль architect → `deepseek-chat`).
- Лог: `[tools] search_knowledge: … fallback на FTS` → `[runtime] tool search_knowledge -> ok`
  → `[runtime] work reply session=4 tokens=5756/120 cost=$0.001871 tools=1`.
- Аудит (`events`):
  - `[agent] search_knowledge session=4 payload={"query":"сейсмический шов деформационный шов армирование герметизация","k":5,"returned_count":1,"duration_ms":7}`
  - `[agent] chat_reply session=4 model=deepseek-chat tokens_in=5756 tokens_out=120 cost_usd=0.001871 tool_calls=1`
- Ответ LLM (msg #41): «Правило `rules/seysmicheskiy-shov.md`: деформационные (сейсмические)
  швы должны быть армированы и герметизированы …» — ссылается на найденный файл.
- Вердикт: **ок**.

### ✅ Этап 5 — живой диалог student (learning, DeepSeek)
- Сессия 3 (learning, user=student1), запрос:
  «Найди в базе знаний, что такое деформационный шов».
- Роль student → `deepseek-flash`; модель вызвала `search_knowledge` ×2
  («деформационный шов» → `returned_count=1`, `duration_ms=11`; «шов» → 0),
  `read_knowledge`, `list_knowledge` (`tool_calls=4`) → сработал триггер эскалации
  `long_tool_chain` → `deepseek-reasoner`.
- Аудит (`events`):
  - `[agent] search_knowledge session=3 payload={"query":"деформационный шов","k":5,"returned_count":1,"duration_ms":11}`
  - `[agent] search_knowledge session=3 payload={"query":"шов","k":5,"returned_count":0,"duration_ms":7}`
  - `[agent] escalation session=3 payload={"reason":"long_tool_chain","from_model":"deepseek-flash","to_model":"deepseek-reasoner"}`
  - `[agent] chat_reply session=3 model=deepseek-flash tokens_in=9348 tokens_out=892 cost_usd=0.003875 tool_calls=4`
- Ответ LLM (msg #43): «В базе знаний определения “деформационный шов” нет… нашлось
  `rules/seysmicheskiy-shov.md` (status: draft) — одна строка “деформационные швы должны
  быть армированы и герметизированы”, остальные разделы пустые» + варианты дополнить
  правило / загрузить материал. Ничего не выдумано, ссылка на файл есть.
- Вердикт: **ок**.

### Что осталось
- [ПРОБЕЛ] Добавить `OPENAI_API_KEY` (или иной embedding-провайдер) в ENV → Этап 2
  (reindex) → Этап 3 (проверить `vec`/`both` на b–e) → повторить живые диалоги уже на
  гибридном поиске.
- Наполнить `knowledge/` реальным контентом (сейчас 8 файлов / ~190 строк / 8 чанков).
- После добавления ключа — перезапустить CRM, чтобы страница «База знаний» и
  `/api/knowledge/search` использовали векторное плечо.
