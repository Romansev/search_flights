# Flight Search (local)

Минимальный Python-скрипт для поиска авиабилетов через API Sberbank Travel (`spasibosberbank.ru`), сохранения сырого ответа и нормализованного JSON для дальнейшего анализа LLM-агентом в Cursor.

## Быстрый старт

### 1. Виртуальное окружение

```bash
cd /path/to/search_flights
python3 -m venv .venv
source .venv/bin/activate
```

### 2. Зависимости

```bash
pip install -r requirements.txt
```

### 3. Настройка `.env`

```bash
cp .env.example .env
```

Заполните переменные:

```env
FLIGHT_API_BASE_URL=https://spasibosberbank.ru/api/web/travel/avia/v2/airsearch
FLIGHT_API_TOKEN=<ваш Bearer-токен>
```

Токен берётся из авторизованной сессии на сайте (заголовок `Authorization: Bearer ...` в запросе к API).

## Single search mode

Один запрос к API по конкретным датам:

```bash
python scripts/search_flights.py \
  --origin MOW \
  --destination ZNZ \
  --departure-date 2026-08-04 \
  --return-date 2026-08-18 \
  --output data/clean/latest_search.json
```

Без обратного рейса:

```bash
python scripts/search_flights.py \
  --origin MOW \
  --destination LED \
  --departure-date 2026-07-02
```

## Bulk search mode

Массовый поиск по нескольким направлениям, окнам дат и длительностям поездки. По умолчанию запросы выполняются **параллельно** (10 одновременно, `--concurrency 10`). `--request-delay` задаёт паузу между стартом API-запросов, в том числе при параллельном режиме. Для последовательного режима: `--concurrency 1 --request-delay 0.3`.

```bash
python scripts/search_flights.py \
  --origin MOW \
  --destinations ZNZ,SEZ \
  --windows 2026-08-01:2026-08-12,2026-08-28:2026-09-10 \
  --nights 12,13,14 \
  --concurrency 10 \
  --max-duration-hours 36 \
  --top-limit 10 \
  --output data/clean/latest_bulk_search.json
```

Для каждой комбинации генерируется пара дат:

- `departure_date` — каждый день внутри окна
- `return_date` = `departure_date` + `nights`

Пример: 2 направления × 26 дат вылета × 3 длительности = **156 search combinations**.

## Web UI

Мини-сервис для запуска `scripts/search_flights.py` через браузер:

```bash
python3 scripts/web_service.py
```

Или через Makefile:

```bash
make start
make status
make stop
make restart
```

По умолчанию открывается на:

```text
http://127.0.0.1:8080
```

Порт и host можно переопределить:

```bash
python3 scripts/web_service.py --host 0.0.0.0 --port 8090
```

В веб-форме есть поля для основных параметров bulk-запуска:

- `origin`, `destinations`
- динамические окна дат через datepicker
- `nights`
- взрослые пассажиры, класс, `max-stop`
- фильтр `max-duration-hours`
- `top-limit`, `concurrency`, `request-delay`, `limit`
- `dry-run`
- повторный анализ сохранённых вариантов по коду авиакомпании без новых API-запросов

Пути результатов задаются через `.env`:

```env
FLIGHT_WEB_OUTPUT=data/clean/latest_bulk_search.json
FLIGHT_WEB_FULL_OUTPUT=data/clean/latest_bulk_options_full.json
FLIGHT_WEB_REPORT_OUTPUT=data/clean/latest_bulk_report.md
FLIGHT_WEB_AIRLINE_OUTPUT=data/clean/latest_airline_analysis.json
FLIGHT_WEB_AIRLINE_REPORT_OUTPUT=data/clean/latest_airline_report.md
```

После запуска сервис показывает статус job, stdout/stderr, сводку, топ по `score`,
топ по цене и ссылку на Markdown-отчёт. Блок «Повторный анализ по
авиакомпании» фильтрует уже сохранённый полный список вариантов и не обращается
к API.

Дополнительные страницы:

- `/help` — объяснение локального адреса и всех полей формы
- `/report` или `/report?id=<job_id>` — просмотр Markdown-отчёта как HTML-страницы

На главной странице есть кнопка **Очистить всё**. Она удаляет сгенерированные raw/clean файлы, Markdown-отчёты, `data/bulk_run.log` и очищает список запусков в веб-интерфейсе. Служебные `.gitkeep`, код проекта, `.env` и примеры не удаляются.

## Dry run

Проверить план bulk-поиска без вызова API:

```bash
python scripts/search_flights.py \
  --origin MOW \
  --destinations ZNZ,SEZ \
  --windows 2026-08-01:2026-08-12,2026-08-28:2026-09-10 \
  --nights 12,13,14 \
  --dry-run
```

Выводит JSON с числом комбинаций и примерами первых пар дат. При нескольких
направлениях комбинации чередуются по направлениям, чтобы небольшой `--limit`
не выбирал только первое направление.

## Limit for testing

Ограничить число выполняемых комбинаций (удобно для отладки). При нескольких
направлениях лимит берёт их по очереди: например, `ZNZ`, затем `SEZ`, затем
следующая дата/длительность:

```bash
python scripts/search_flights.py \
  --origin MOW \
  --destinations ZNZ,SEZ \
  --windows 2026-08-01:2026-08-12,2026-08-28:2026-09-10 \
  --nights 12,13,14 \
  --limit 5 \
  --request-delay 0.3 \
  --max-duration-hours 36 \
  --top-limit 20 \
  --output data/clean/latest_bulk_search.json
```

## Post-processing

После сбора raw options скрипт автоматически:

- **Deduplication** — удаляет дубли по маршрутной сигнатуре (направление, даты, цена, авиакомпании, пересадки outbound/inbound, длительность, багаж)
- **Scoring** — считает `score` и `score_reasons` (цена + штрафы за пересадки, длительность, багаж, риски)
- **Filtering** — отсеивает явный мусор в `discarded_options_summary` (без полного списка discarded)
- **top_by_price** — самые дешёвые варианты после dedup и фильтрации
- **top_by_score** — лучшие варианты по score
- **best_by_destination** — топ-5 по score на каждое направление
- **cheapest_by_destination** — топ-5 по цене на каждое направление
- **best_by_window** — топ-5 по score на каждое окно дат

Параметры фильтрации:

```bash
--max-duration-hours 36
--require-price true
--top-limit 10
```

Пересадки считаются **внутри каждого плеча** (outbound/inbound), без ошибочного включения пункта назначения (`ZNZ`, `MOW`, `SEZ`).

## Output files

### Single mode

| Файл | Описание |
|------|----------|
| `data/raw/latest_raw.json` | Полный ответ API |
| `data/clean/latest_search.json` | Нормализованный JSON с `options`, `score`, `top_by_price`, `top_by_score` |

Пути можно переопределить флагами `--raw-output` и `--output`.

### Bulk mode

| Файл | Описание |
|------|----------|
| `data/raw/MOW_ZNZ_2026-08-04_2026-08-18.json` | Raw-ответ для каждой комбинации |
| `data/clean/latest_bulk_search.json` | Компактный JSON для LLM (топы, без полного списка options) |
| `data/clean/latest_bulk_options_full.json` | Полный deduplicated список options |
| `data/clean/latest_airline_analysis.json` | Последний анализ с фильтром по авиакомпании |
| `data/clean/latest_airline_report.md` | Markdown-отчёт по выбранной авиакомпании |

Компактный bulk JSON содержит:

- `search_meta` — параметры bulk-поиска и счётчики (`raw_options_count`, `deduplicated_options_count`, `ranked_options_count`)
- `deduplication` — статистика dedup
- `top_by_price`, `top_by_score`, `best_by_destination`, `cheapest_by_destination`, `best_by_window`
- `discarded_options_summary` — статистика отброшенных вариантов
- `errors[]` — ошибки отдельных запросов (не останавливают весь bulk)
- `warnings[]` — общие предупреждения по полям API

## Структура нормализованного варианта

Каждый элемент `options` содержит:

- `origin`, `destination`, `departure_date`, `return_date`
- `nights`, `window` — в bulk mode
- `price`, `airlines`, `segments_count`
- `outbound_transfers`, `inbound_transfers`, `total_transfers_count`, `transfers`
- `duration_minutes`, `baggage_included`, `airport_change`
- `self_transfer`, `booking_url`, `raw_ref`
- `score`, `score_reasons`, `quality_flags` — после post-processing

## Known limitations

- Запросы в bulk mode по умолчанию параллельные (`--concurrency 10`). Последовательно: `--concurrency 1`.
- Пересадки локально не отбрасываются фильтром: они учитываются штрафом в `score` и `quality_flags`.
- `self_transfer` в API не представлен — поле всегда `null`.
- `booking_url` доступен не у всех провайдеров (где `key` — UUID, а не URL).
- Ошибка одной комбинации не прерывает bulk-поиск — она попадает в `errors[]`.
- Полный bulk на 156 комбинаций занимает заметное время из-за `--request-delay`.
- Компактный bulk JSON не содержит все options — полный список в `latest_bulk_options_full.json`.
- `self_transfer` в API не представлен — поле всегда `null`, в score добавляется штраф `+3000`.

## Обработка ошибок

Код `1` — критическая ошибка (нет `.env`, неверные аргументы, все запросы упали).

Код `2` — поиск завершился, но вариантов не найдено.

В bulk mode частичные ошибки сохраняются в `errors[]`, поиск продолжается.

## Cursor Chat usage

В Cursor Chat можно задать запрос на естественном языке. Агент применяет rule `.cursor/rules/flight-analyst.mdc` и промпт `prompts/flight_analysis.md`.

Пример запроса:

```text
Проанализируй билеты:
меня интересует Занзибар и Сейшелы. Из Москвы.
Сейшелы Маэ или Праслин.
Даты вылета: с 1 по 12 августа 2026.
Длительность: 12–14 ночей.
Альтернативное окно: с 28 августа по 10 сентября.
```

Ожидаемый workflow:

1. Cursor применяет `.cursor/rules/flight-analyst.mdc`
2. Формирует search plan (MOW → ZNZ,SEZ; окна; nights 12,13,14)
3. Запускает `--dry-run` и проверяет 156 комбинаций
4. Запускает bulk search с дефолтными фильтрами
5. Читает `data/clean/latest_bulk_search.json`
6. Выдаёт аналитику на русском (только данные из JSON)

Праслин в таком запросе **не** добавляется в `--destinations` — только SEZ; Праслин описывается как SEZ + трансфер.

### Markdown-отчёт

После bulk search можно сгенерировать отчёт:

```bash
python scripts/render_flight_report.py \
  --input data/clean/latest_bulk_search.json \
  --output data/clean/latest_bulk_report.md \
  --mention-praslin
```

## Примеры в репозитории

- `example_airsearch_request.txt` — curl-запрос к API
- `example_response.json` — пример ответа API
