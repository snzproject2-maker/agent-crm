# INDEX — карта памяти агента

Точка входа: прочитай этот файл первым. НЕ читай репозиторий целиком.

## Где что лежит

| Что нужно | Где смотреть |
|---|---|
| Задачи, проверки, вопросы ученика | CRM API (`agent_client.py`), не файлы |
| Профиль ученика, что усвоено/не усвоено | `knowledge/student.md` |
| СПДС, ГОСТ Р 21.101, проверка ПД и РД | [Свод и выбор редакции](rules/spds/guide.md) |
| Мои прошлые решения и правила | `knowledge/decisions.md` |
| Итоги последних сессий | `knowledge/session-log.md` |
| Текущий урок курса | `training/module-NN-*/` (только нужный файл) |
| Правила работы (обязательно) | `crm/agent/AGENT.md` |

## Рабочий цикл (коротко)

1. CRM: `dashboard()`, `questions()`, задачи «На проверке».
2. Открыть нужные файлы памяти (не более 2–3 за цикл).
3. Выполнить действия через CRM API.
4. Записать дельту в память (5–15 строк).
5. `scripts/sync-agent.sh` (или .bat) — отправить изменения.

## Ограничения

- Не читай `media/`, не грузи картинки.
- `session-log.md` держи ≤ 20 записей (старые вырезай).
- Не пиши в `docs/` и `training/student/` — это чужие зоны.

<!-- books:start -->
## Книги (загружено агентом)

- `mehanika-demo` — глав: 2
  - [mehanika-demo/01-glava-1-vvedenie.md](books/mehanika-demo/01-glava-1-vvedenie.md)
  - [mehanika-demo/02-glava-2-osnovy-rasceta.md](books/mehanika-demo/02-glava-2-osnovy-rasceta.md)
<!-- books:end -->

<!-- knowledge:start -->
## Правила, принципы, инструменты (из диалога)

- `rules` — 1: rules/seysmicheskiy-shov.md
- `principles` — 1: principles/minimal-uzly.md
<!-- knowledge:end -->
