# Прогресс проекта «Второй мозг для агента»

## Админский блок «Здоровье системы» в CRM (17.12.2026)

- **`GET /api/admin/health`** (только роль `admin`): `overall` (ok/warn/error),
  `alerts`, `crm` (размер БД/WAL, uptime, открытые сессии, сообщения),
  `index` (из `_kb_health`: чанки, FTS, вектор, stale), `agent` (heartbeat
  рантайма: последний опрос `/api/chat/pending`, `online` при возрасте ≤ 30 с),
  `queue` (сообщения без ответа; «зависшие» — ожидание > 180 с),
  `problems` (ошибки LLM, `finalize_failed`, лимиты за 24 ч из `events`
  и предупреждений в ответах агента).
- **Heartbeat рантайма**: `/api/chat/pending` обновляет служебный ключ
  `settings._agent_last_poll` (не чаще раза в 5 с) — работает и для локального,
  и для удалённого рантайма на ноутбуке, без SSH.
- **UI (только admin)**: пункт меню «🩺 Здоровье» → экран `scr-health`:
  общая сводка + алерты, 4 карточки (CRM, индекс знаний, агент, очередь чата),
  список зависших диалогов, проблемы за 24 ч; кнопка «Обновить» и
  автообновление каждые 15 с.
- **Проверка**: тест `test_08_admin_health_panel` (401/403 для не-admin,
  структура ответа, наличие UI); живой `/api/admin/health`: `agent.online=true`
  (последний опрос ~2 с назад), `index.vec_ok=true`, `crm.ok=true`.

## Вложения чата: анализ документов и изображений моделью (17.12.2026)

### Что улучшено
- **Извлечение текста (`crm/server/app.py`)**:
  - DOCX — абзацы + таблицы (`ячейка | ячейка`);
  - ODT — заголовки/параграфы/таблицы; RTF — cp1251/`\uNNNN`, пропуск служебных групп;
  - DOC — `antiword`/`catdoc` при наличии, иначе эвристика cp1251/utf-16le;
  - PDF — `pdftotext`, если установлен; иначе stdlib-разбор: FlateDecode-потоки,
    операторы `Tj`/`TJ`/`'`/`"`, литеральные и hex-строки, ToUnicode CMap
    (`bfchar`/`bfrange`), эвристика cp1251/UTF-16;
  - XLSX — листы, общие строки, значения ячеек (табличный текст);
  - DXF — слои, блоки, вставки, состав сущностей, тексты TEXT/MTEXT/DIMENSION
    (форматирование MTEXT снимается);
  - DWG — понятная заметка «конвертируйте в DXF»; текстовая декодировка UTF-8/UTF-16/cp1251;
  - изображения — формат/размеры (PIL), OCR через `tesseract` при наличии;
    иначе изображение передаётся модели как vision-вложение.
- **Хранение**: в `chat_attachments` добавлены `text_content` (полный текст до 200 000
  символов) и `extract_note` (заметка об извлечении); миграция автоматическая.
  Preview (8000 символов) сохранён для UI/истории.
- **API**: `/api/chat/pending` и `/api/chat/session-messages` отдают агенту полный
  `text_content`; веб-история — `chars` и `note` для отображения статуса извлечения.
- **UI**: расширен список типов (`.tsv,.yaml,.yml,.xlsx`), в сообщении у файла
  показывается «извлечено N симв.» или заметка (например, «PDF: текстовый слой не найден»).
- **Рантайм (`agent-runtime/`)**:
  - `context_builder.format_user_content` использует полный текст с бюджетом
    32 000 символов на текущее сообщение (обрезка сопровождается явной пометкой);
  - история диалога: текст вложений последних 3 сообщений с файлами (бюджет
    12 000 символов) — можно задавать уточняющие вопросы по уже загруженному файлу;
  - **vision**: для моделей OpenAI `gpt-4o`/`gpt-4o-mini` (и Anthropic `claude-3+`)
    изображения передаются как `image_url` с data URL; `main.py` скачивает файл
    через `/api/chat/attachment/<id>` (лимит 4 изображения / 8 МБ каждое);
    для DeepSeek/без vision — текстовая заметка;
  - `llm_client`: mock устойчив к multimodal-content, Anthropic конвертирует
    image_url → base64-блок, DeepSeek-совместимый провайдер при необходимости
    разворачивает multimodal в текст.

### Проверка
- Тесты: `crm/server/test_attachments_extract.py` (11 тестов: DOCX/ODT/XLSX/RTF/PDF
  + CMap/Flate/DXF/картинка/DWG/cp1251) и `agent-runtime/test_attachments.py`
  (10 тестов: бюджет, история, multimodal, vision-capability, mock, payload OpenAI);
  все существующие тесты рантайма и CRM проходят.
- Живая загрузка DOCX через CRM API (сессия architect): `chars=150`,
  `note="DOCX: извлечено 150 симв."`, таблица сохранена как `Параметр | Значение`.
- Vision-проверка с реальным OpenAI `gpt-4o`: изображение «CODE 42» → ответ `42`
  (content parts: `text` + `image_url`).

### Переключение ролей на OpenAI и живая проверка vision
- Роли в CRM переключены: `architect=gpt-4o`, `student=gpt-4o-mini`,
  `escalation=o1` (события 259–261); провайдер `openai` включён, ключ в ENV
  (`~/.config/crm-server.env` на Kali и `~/.deepseek.env` на ноутбуке).
- Живой чат: PNG «CODE 42» загружен в сессию 4 → рантайм на ноутбуке
  (`agent-runtime.service`) ответил `CODE 42`, событие `chat_reply model=gpt-4o`.
- Индекс: `vec_ok=true` (8 чанков, `text-embedding-3-small`).

### Политика разрешений DeepCode
- Добавлен `.deepcode/settings.json` (проектный): `defaultMode: askAll`,
  в `allow`: `read-in-cwd`, `write-in-cwd`, `read-in-tmp`, `write-in-tmp`,
  `query-git-log`, `mutate-git-log`, `read-out-cwd`, `network`.
  Удаление (`delete-in-cwd`, `delete-out-cwd`) вынесено в `ask` — требует
  подтверждения человека; также спрашиваются запись вне проекта, `mcp`, `unknown`.

### Честность модели и защита от перезаписи
- Во все системные промпты (`SYSTEM_LEARNING`, `SYSTEM_WORK`, `SYSTEM_EXECUTION`)
  добавлены `HONESTY_RULES`: запрещено утверждать, что действие выполнено, без
  успешного ответа инструмента; нельзя выдумывать пути/коммиты/содержимое;
  при невозможности действия — честно объяснить причину (нет инструмента, нет прав,
  нужно подтверждение, файл защищён) и предложить путь через владельца/архитектора.
  Отдельно указано, что удаление файлов и блоков знаний через инструменты недоступно.
- `finalize_ingestion` теперь сначала проверяет все целевые файлы: если существующая
  глава содержит реальный текст (не пустой шаблон), запись отклоняется с сообщением
  «файл(ы) уже содержат материал и защищены от перезаписи… только владелец/архитектор
  вручную»; пустые шаблоны перезаписывать по-прежнему можно. Добавлены тесты.

### Ограничения / что дальше
- DWG требует конвертации в DXF; сканы PDF без текстового слоя требуют OCR
  (`tesseract` не установлен).

## Инцидент с индексом, атомарный reindex и FTS-only (17.12.2026)

### Что случилось
- 17.12 около 16:48 `agent-brain/index.db` опустел: `chunks=0`, `chunks_fts=0`,
  `vec_chunks=0`, при этом `index_meta` показывала `count=8` (устаревшая мета),
  `search_knowledge` возвращал 0 результатов.
- **Причина**: `reindex_all()` в `agent-runtime/indexer.py` вызывал `store.clear()`
  до получения эмбеддингов. При отсутствии `OPENAI_API_KEY` клиент эмбеддингов
  (`embeddings.py`) бросал `EmbeddingError`, процесс выходил с кодом 1, а индекс
  уже был очищен. `index_meta` не обновлялась (писалась только в конце).
  Тот же путь срабатывал и по кнопке «Переиндексировать» в CRM.

### Исправлено
- **Атомарность**: `reindex_all` больше не вызывает `store.clear()`. Новый индекс
  собирается во временной БД `index.new.db`; при успехе файл атомарно подменяет
  `index.db` (`os.replace`), `store.reopen()`; при ошибке временная БД удаляется,
  старый индекс остаётся нетронутым. `index_meta` (`count`, `last_indexed`, `model`)
  пишется только после успешной сборки.
- **FTS-only режим**: флаг `--fts-only`; авто-детект отсутствия ключа эмбеддингов
  в ENV; fallback на FTS-only при `EmbeddingError` (с `WARN` в лог). Индексируются
  `chunks` + `chunks_fts` (`stemmed_content` через Snowball), `vec_chunks` пуст;
  `model="fts-only"`, `tokens=0`, `cost_usd=0`.
- `vector_store.py`: `search_hybrid` при пустом `vec_chunks`/ошибке KNN возвращает
  только FTS-результаты (`source="fts"`); `stats()` отдаёт реальный `count` из
  `chunks` + `fts_count`/`vec_count`; добавлен `reopen()`.
- Добавлены тесты атомарности/fallback в `test_indexer.py` и `test_vector_store.py`.

### Восстановление индекса (FTS-only)
- Команда: `cd agent-runtime && python3 indexer.py --reindex --fts-only` → exit 0.
- Результат: `chunks=8`, `chunks_fts=8`, `vec_chunks=0`, `empty stemmed=0`,
  `index_meta`: `count=8`, `last_indexed=2026-12-17 17:27:14`, `model=fts-only`,
  `dim=1536`, `stemmer=russian`.
- Поиск: `tools.search_knowledge("деформационные швы")` →
  `rules/seysmicheskiy-shov.md`, `source=fts`, `score=3.349371`, глава «Описание».
  Прямой `search_hybrid` с пустым `vec_chunks` также отдаёт `source=fts`.

### Тесты, health и UI
- `crm/server/test_knowledge_api.py` изолирован от боевого индекса: `KB_ROOT`,
  `KB_INDEX_DB`, `KB_REINDEX_LOG`, `KB_INDEXER_CONFIG` подменяются на временные
  (копия `knowledge/` + временный `config.yaml`); боевой `index.db` не меняется
  (sha256 до/после совпал). Тесты: 7/7 OK.
- `GET /api/health` (без авторизации) и поле `health` в `GET /api/knowledge/stats`:
  `chunks`, `fts_count`, `vec_count`, `fts_ok`, `vec_ok`, `last_indexed`,
  `age_hours`, `stale` (`chunks==0` или старше `KB_STALE_HOURS=24` ч), `ok`, `status`.
- UI «База знаний»: при пустом индексе показывает предупреждение
  «Индекс пуст, поиск не работает. Нажмите «Переиндексировать».», при устаревании
  или неисправном FTS — соответствующее предупреждение; в статистике — `FTS ✅/❌`
  и `вектор ✅/❌`.
- CRM перезапущена (`crm-server.service`, systemd --user); живой `/api/health`:
  `ok=true, chunks=8, fts_ok=true, vec_ok=false, stale=false, model=fts-only`.

### Что осталось
- **Векторное плечо (`vec_ok=false`)**: нужен embedding-провайдер — `OPENAI_API_KEY`
  или локальные эмбеддинги (DeepSeek embeddings не предоставляет). После этого:
  `python3 indexer.py --reindex` (гибридный режим) → проверить `vec`/`both` на
  семантических запросах. До этого поиск работает через FTS5-плечо.
- Наполнить `knowledge/` реальным контентом (сейчас 8 файлов, ~195 токенов;
  два шаблона `books/mehanika-demo/*` пустые — 0 чанков).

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
