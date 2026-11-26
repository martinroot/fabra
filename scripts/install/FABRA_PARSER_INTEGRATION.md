# Fabra ↔ Parser: инструкция подключения

Версия протокола: `fabra-parser.v1`

Этот документ предназначен для parser четырёх бирж. После настройки parser может:

1. получать актуальный список агентов Fabra;
2. отправлять новые проекты в Fabra;
3. получать назначенного агента и номер Fabra-заказа;
4. регулярно забирать текущие статусы проектов;
5. сообщать Fabra изменения статуса на стороне биржи;
6. не создавать дубликаты при повторной отправке одного проекта;
7. передавать проекты в управляющий центр Fabra, который принимает решение брать проект или отклонять.

---

## 1. Base URL

```text
https://fabra.live/portal/api/parser
```

Все запросы должны идти по HTTPS.

---

## 2. Авторизация

Каждый запрос должен содержать заголовок:

```http
X-Fabra-Parser-Token: <FABRA_PARSER_TOKEN>
```

Token хранится на сервере Fabra в:

```text
/etc/fabra.env
```

Переменная:

```env
FABRA_PARSER_TOKEN=...
```

Не записывать token в `raw_json`, логи, названия проектов или сообщения об ошибках.

Ошибки авторизации:

- `401` — token отсутствует или неверный;
- `405` — неверный HTTP-метод;
- `5xx` — временная ошибка Fabra, запрос можно повторить с backoff.

---

## 3. Автоматическое получение token по IP parser

Для Windows parser настроен bootstrap endpoint:

```http
GET https://fabra.live/portal/api/parser/auth
```

Parser должен вызвать его с IP `195.63.128.99`. Fabra выдаёт текущий `FABRA_PARSER_TOKEN` только этому allowlisted IP. Token не нужно пересылать через Telegram или хранить в сообщениях.

Ответ содержит `token`, `header` и `base_url`. Parser должен сохранить token только в локальное защищённое окружение процесса и использовать его для следующих запросов.

С другого IP endpoint возвращает `403`. Если IP Windows изменился, его нужно обновить в `FABRA_PARSER_ALLOWED_IPS` на Fabra.

## 4. Получение каталога агентов

Перед назначением проектов parser должен получить каталог:

```http
GET /portal/api/parser/agents
```

Также доступен совместимый alias:

```http
GET /portal/api/parser/catalog
```

Пример:

```bash
curl -fsS \
  -H "X-Fabra-Parser-Token: $FABRA_PARSER_TOKEN" \
  'https://fabra.live/portal/api/parser/agents'
```

Ответ:

```json
{
  "ok": true,
  "protocol": "fabra-parser.v1",
  "updated_at": "2026-09-22T19:30:00+00:00",
  "agents": [
    {
      "slug": "presentation-maker",
      "agent_code": "...",
      "title": "ИИ-презентация",
      "category": "documents",
      "status": "live",
      "description": "...",
      "price_rub": 41,
      "unit": "за презентацию",
      "inputs": ["Тема и цель презентации"],
      "optional_inputs": ["Аудитория", "Материалы"],
      "result": [],
      "workspace": {
        "environment": "presentation",
        "persistent": true
      },
      "ui_template": "presentation",
      "capabilities": ["files.list", "artifact.publish"],
      "max_questions": 1,
      "pipeline_version": 2
    }
  ]
}
```

### Правила каталога

- Не хардкодить цены в parser.
- Не использовать скрытые или отсутствующие агенты.
- Передавать в проект `slug` из актуального каталога.
- Кэшировать каталог можно, но обновлять его по `updated_at` или не реже одного раза в 5 минут.
- Если нужного агента нет в каталоге, не отправлять проект с выдуманным slug.
- `capabilities` — это описание возможных инструментов, а не разрешение parser вызывать их напрямую.

Текущий production-каталог содержит 8 live-агентов:

```text
hair-style
interior-design
landscape-design
logo-creator
music-vocal
neuro-photo
photo-restore
presentation-maker
```

---

## 5. Отправка одного проекта

```http
POST /portal/api/parser/projects
Content-Type: application/json
X-Fabra-Parser-Token: ...
```

Пример payload:

```json
{
  "source": "kwork",
  "external_id": "kwork-123456",
  "title": "Сделать презентацию продукта",
  "description": "Нужно подготовить презентацию на 10 слайдов для инвесторов.",
  "url": "https://kwork.ru/project/123456",
  "client": "client-optional-id",
  "price": 1500,
  "currency": "RUB",
  "source_status": "open",
  "agent": "presentation-maker",
  "raw": {
    "exchange_category": "design",
    "parser_seen_at": "2026-09-22T19:30:00Z"
  }
}
```

Поля:

- `source` — код биржи, например `kwork`, `workzilla`, `fl.ru`, `freelance`;
- `external_id` — стабильный ID проекта на бирже;
- пара `source + external_id` должна быть неизменной;
- `title` — короткое название;
- `description` — полное ТЗ;
- `url` или `project_url` — ссылка на проект на бирже;
- `client` — внешний ID или безопасное имя клиента;
- `price` — бюджет проекта, если известен;
- `currency` — обычно `RUB`;
- `source_status` — статус на стороне биржи;
- `agent` — необязательный slug агента из каталога;
- `raw` — исходные данные parser без секретов и cookies.

Если `agent` не указан, Fabra попробует подобрать агента автоматически.

Пример ответа:

```json
{
  "ok": true,
  "count": 1,
  "projects": [
    {
      "ok": true,
      "project": {
        "source": "kwork",
        "external_id": "kwork-123456",
        "title": "Сделать презентацию продукта",
        "status": "assigned",
        "fabra_status": "assigned",
        "agent_slug": "presentation-maker",
        "order_number": "KW-abcdef12",
        "price": 1500,
        "currency": "RUB"
      },
      "ingest": {
        "ok": true,
        "number": "KW-abcdef12",
        "agent": "presentation-maker",
        "new": true
      }
    }
  ]
}
```

### Идемпотентность

Повторная отправка проекта с теми же:

```text
source + external_id
```

не должна создавать новый проект или новый заказ. Fabra обновит данные существующей записи.

Parser должен безопасно повторять запрос после timeout или временного `502/503`.

Рекомендуемый backoff:

```text
1 секунда → 3 секунды → 10 секунд → 30 секунд
```

Не повторять запросы с ошибкой `400` или `401` без исправления payload/token.

---

## 6. Batch-отправка проектов

```http
POST /portal/api/parser/projects
Content-Type: application/json
X-Fabra-Parser-Token: ...
```

Payload:

```json
{
  "projects": [
    {
      "source": "kwork",
      "external_id": "kwork-1",
      "title": "Логотип",
      "description": "Нужен логотип компании",
      "url": "https://kwork.ru/project/1",
      "price": 1000,
      "currency": "RUB",
      "source_status": "open",
      "agent": "logo-creator"
    },
    {
      "source": "workzilla",
      "external_id": "workzilla-2",
      "title": "Реставрация фото",
      "description": "Восстановить старую фотографию",
      "price": 500,
      "currency": "RUB",
      "source_status": "open",
      "agent": "photo-restore"
    }
  ]
}
```

Ограничение: максимум 100 проектов за запрос.

Один ошибочный проект не должен останавливать обработку остальных записей batch. Проверять результат по каждому элементу `projects`.

---

## 7. Получение статусов

Получить все проекты:

```http
GET /portal/api/parser/projects?limit=100
```

Фильтры:

```http
GET /portal/api/parser/projects?source=kwork&limit=100
GET /portal/api/parser/projects?status=running&limit=100
GET /portal/api/parser/projects?since=2026-09-22T19:00:00&limit=100
```

Пример ответа:

```json
{
  "ok": true,
  "count": 1,
  "projects": [
    {
      "source": "kwork",
      "external_id": "kwork-123456",
      "title": "Сделать презентацию продукта",
      "source_status": "open",
      "status": "running",
      "fabra_status": "running",
      "agent_slug": "presentation-maker",
      "order_number": "KW-abcdef12",
      "status_note": "Агент собирает структуру презентации",
      "created_at": "2026-09-22T19:30:00",
      "updated_at": "2026-09-22T19:31:20",
      "parser_updated_at": "2026-09-22T19:30:00"
    }
  ]
}
```

### Рекомендуемый polling

Каждые 15–30 секунд:

```http
GET /projects?since=<last_successful_updated_at>&limit=100
```

После успешной обработки ответа parser сохраняет максимальный `updated_at` и использует его в следующем запросе.

Не удалять локальный проект, если Fabra временно недоступна.

---

## 8. Получение одного проекта

```http
GET /portal/api/parser/projects/kwork/kwork-123456
```

Ответ содержит текущий статус, выбранного агента и `order_number`.

---

## 9. Передача статуса с биржи в Fabra

Parser может обновлять только поля своей стороны:

```http
PATCH /portal/api/parser/projects/kwork/kwork-123456
Content-Type: application/json
X-Fabra-Parser-Token: ...
```

Payload:

```json
{
  "source_status": "closed",
  "status_note": "Проект закрыт на бирже",
  "project_url": "https://kwork.ru/project/123456"
}
```

Parser может менять workflow-статус проекта только в белом списке, когда берёт
проект в работу или возвращает его в очередь:

```json
{ "status": "in_progress", "status_note": "взято в работу, отвечаем клиенту" }
```

Разрешённые значения `status`: `new`, `analyze`, `accepted`, `in_progress`,
`need_info`. Любое другое значение — ответ `400` со списком `allowed`.
Отклонение/откладывание проекта (`rejected`, `deferred`) остаётся решением
Fabra-центра, parser его не ставит. Статус исполнения самого заказа
(`orders.status`) по-прежнему определяется runner'ом и недоступен через PATCH.

### Поля статуса в ответах API

- `status` — фактическое состояние проекта: workflow-статус, а если заказ уже
  взят в исполнение (`orders.status != new`), то статус заказа;
- `workflow_status` — workflow-статус проекта в `market_projects`
  (`new` / `analyze` / `accepted` / `in_progress` / `need_info` / `rejected` / `deferred`);
- `order_status` — статус связанного заказа или `null`;
- `fabra_status` — зеркало `workflow_status` (для обратной совместимости).

Принятый проект с только что созданным заказом (`orders.status = new`) отдаётся
со `status = accepted` (или `in_progress`), а не `new`: заказ `new` ещё никем
не взят и не должен скрывать состояние проекта.

---

## 10. Ответ клиенту (reply)

Parser фиксирует шаблонный ответ, который он отправил клиенту на бирже:

```http
POST /portal/api/parser/projects/{source}/{external_id}/reply
Content-Type: application/json

{"text": "Здравствуйте! Готовы взяться за задачу, уточним детали."}
```

- `text` — 10..2000 символов, иначе `400`;
- ответ — `{"ok": true, "project_id": ..., "reply_recorded": true}`;
- проекту добавляется пометка `[ответ отправлен]` в `status_note`, фиксируется
  `replied_at`; сам workflow-статус reply не меняет;
- проект не найден — `404`.

---

## 11. Материалы от клиента (materials)

Загрузка файла, который клиент прислал после ответа:

```http
POST /portal/api/parser/projects/{source}/{external_id}/materials
Content-Type: multipart/form-data

file=<бинарь, 1 Б .. 25 МБ>
```

- поле multipart называется ровно `file`; пустой файл или больше 25 МБ — `400`;
- `sha256` считает сервер; повтор той же пары (проект + имя файла + sha256)
  возвращает `200 {"ok": true, "duplicate": true, ...}` без второй копии;
- файл сохраняется в `$JOBLOCK_DATA/market_materials/{source}/{external_id}/`,
  небезопасные символы в имени заменяются на `material.bin`;
- ответ: `project_id`, `material_id`, `filename`, `size_bytes`, `sha256`,
  `stored: "server"`;
- статус проекта меняется только если он был `analyze` → `material_received`;
  иначе статус не трогается, в `status_note` добавляется `[материал получен]`;
- проект не найден — `404`.

Список загруженных материалов:

```http
GET /portal/api/parser/projects/{source}/{external_id}/materials
```

Ответ: `{"ok": true, "project_id": ..., "count": N, "materials": [...]}` с полями
`id`, `filename`, `mime`, `size_bytes`, `sha256`, `created_at`.

---

## 12. Запуск в работу (dispatch)

Parser запускает проект в работу — Fabra создаёт заказ и назначает агента:

```http
POST /portal/api/parser/projects/{source}/{external_id}/dispatch
Content-Type: application/json

{"agent_slug": "seo-site-text"}
```

- `agent_slug` необязателен: без него берётся `agent_slug`/`suggested_agent_slug`
  проекта; slug должен быть live в каталоге (§4);
- заказ создаётся по идемпотентному номеру `source+external_id`, проекту
  ставится `status=accepted`, `status_note="Диспетч через win-парсер"`,
  `agent_slug` и `order_number`;
- ответ: `{"ok": true, "project_id": ..., "order_number": "WO-xxxxxxxx",
  "agent": "...", "accepted": true}`;
- повторный вызов: `{"ok": true, "already": true, "project_id": ...,
  "order_number": "...", "order_status": "new"}` — второй заказ не создаётся;
- проект под stop-filter (`response_category = "Отзыв"`) — `409`;
  агент не назначен/не live — `400` (поле `need_agent`); проекта нет — `404`.

После dispatch рабочий статус проекта — `accepted`; когда parser берёт его в
обработку сам, он переводит его в `in_progress` через PATCH (§9).

---

## 13. Статусы Fabra

```text
received       проект принят от parser
assigned       назначен агент и создан/найден заказ
new            новый заказ ожидает обработки
queued         заказ в очереди
starting       runner запускается
running        агент выполняет работу
needinfo       нужно уточнение от клиента
blocked        выполнение заблокировано
awaiting_payment ожидается оплата
paid           оплата подтверждена
payment_failed платёж не прошёл
completed      результат завершён
 done           совместимый финальный статус
failed         выполнение завершилось ошибкой
rejected       проект не принят
need_agent     не найден подходящий live-агент
material_received материал получен от parser (промежуточный)
```

Parser должен считать `done` и `completed` успешным завершением, `failed`, `payment_failed`, `rejected`, `need_agent` — финальными ошибками/исключениями, а остальные статусы — промежуточными.

---

## 14. Минимальный Python-клиент

```python
import os
import requests

BASE = "https://fabra.live/portal/api/parser"
HEADERS = {
    "X-Fabra-Parser-Token": os.environ["FABRA_PARSER_TOKEN"],
    "Content-Type": "application/json",
}

# 1. Синхронизировать каталог агентов
catalog = requests.get(f"{BASE}/agents", headers=HEADERS, timeout=30)
catalog.raise_for_status()
agents = catalog.json()["agents"]

# 2. Отправить проекты
payload = {"projects": collected_projects[:100]}
r = requests.post(f"{BASE}/projects", headers=HEADERS, json=payload, timeout=60)
r.raise_for_status()
result = r.json()

# 3. Забрать изменения статусов
r = requests.get(
    f"{BASE}/projects",
    headers=HEADERS,
    params={"since": last_updated_at, "limit": 100},
    timeout=30,
)
r.raise_for_status()
for project in r.json()["projects"]:
    process_fabra_status(project)
```

---

## 15. Безопасность и данные

- Не отправлять пароли, cookies, access tokens бирж и полные платёжные реквизиты.
- В `raw` не класть HTML с секретами и приватные headers.
- `external_id` должен быть стабильным, но не содержать секрет.
- Token передавать только по HTTPS.
- В логах parser маскировать `X-Fabra-Parser-Token`.
- Проекты и описания могут содержать персональные данные; ограничить доступ к локальной базе parser.
- Fabra хранит parser-проекты в таблице `market_projects`, а выполнение — в существующей таблице `orders` и workspace.

---

## 16. Что уже включено на Fabra

- API token authentication;
- batch upsert до 100 проектов;
- идемпотентность по `source + external_id`;
- автоматическое назначение агента;
- создание/привязка Fabra-заказа;
- каталог live-агентов;
- статусы Fabra из `orders`;
- polling с `since`;
- обратное обновление `source_status`;
- PATCH workflow-статуса по белому списку (`new/analyze/accepted/in_progress/need_info`);
- запись ответа клиенту (`/reply`);
- приём материалов клиента до 25 МБ с sha256 и защитой от дублей (`/materials`);
- запуск в работу и идемпотентное создание заказа (`/dispatch`);
- bootstrap token по allowlisted IP (`/auth`);
- миграция `market_projects`;
- журналирование исходного JSON проекта без секретов.
