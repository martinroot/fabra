# Fabra ↔ parser API

Base URL: `https://fabra.live/portal/api/parser`

Authentication is server-side. The parser sends the value of `FABRA_PARSER_TOKEN` from its environment as:

```http
X-Fabra-Parser-Token: <token>
```

## Agent catalog

The parser must refresh the current Fabra agent catalog before assigning projects:

```http
GET /agents
GET /catalog
```

Both endpoints return the same JSON and require the parser token. The response contains `protocol: fabra-parser.v1` and, for every live catalog agent, `slug`, `agent_code`, `title`, `category`, `description`, authoritative `price_rub`/`unit`, required `inputs`, `optional_inputs`, `result`, `workspace`, `ui_template`, `capabilities` (allowed tools), `max_questions`, and `pipeline_version`.

Use the returned `slug` as the `agent` field when submitting a project. Do not hard-code prices or capabilities in the parser; refresh this list periodically and cache it with `updated_at`.

## Send projects

```http
POST /projects
Content-Type: application/json
```

One project or a batch of up to 100:

```json
{
  "source": "kwork",
  "external_id": "123456",
  "title": "Сделать лендинг",
  "description": "Подробное ТЗ клиента",
  "url": "https://example.test/project/123456",
  "client": "optional client label",
  "price": 1500,
  "currency": "RUB",
  "source_status": "open",
  "agent": "promo-landing",
  "raw": {"any": "source payload"}
}
```

For a batch use `{"projects":[...]}`. The response contains the saved project, `order_number`, selected `agent_slug`, and current `status` when an agent was assigned.

## Poll statuses

```http
GET /projects?source=kwork&status=running&since=2026-09-22T12:00:00&limit=100
GET /projects/{source}/{external_id}
```

Every project carries four status fields: `status` (effective: the workflow status, overridden by the order status only once the order left `new`), `workflow_status` (row in `market_projects`), `order_status` (status of the linked order or `null`) and `fabra_status` (mirror of `workflow_status`). Typical values: `received`, `assigned`, `new`, `analyze`, `accepted`, `in_progress`, `material_received`, `queued`, `starting`, `running`, `needinfo`, `blocked`, `done`, `failed`, `payment_failed`.

## Update source-side status

The parser may update its own fields, and — when it takes a project into work —
the workflow `status` from a fixed whitelist:

```http
PATCH /projects/{source}/{external_id}
Content-Type: application/json

{"source_status":"closed","status_note":"Removed from source","status":"in_progress"}
```

Allowed `status` values: `new`, `analyze`, `accepted`, `in_progress`, `need_info`.
Anything else returns `400` with the `allowed` list; `rejected`/`deferred` stay
Fabra-side decisions. The parser can never overwrite the order status — that one
belongs to the runner. The database is `market_projects`; the migration is
`migrations/20260922_parser_projects.sql`. Customer orders and project status
remain in the existing `orders` table and are joined by `order_number`.

## Bootstrap auth

```http
GET /auth
```

Returns `{token, header, base_url}` only when the request comes from an IP in
`FABRA_PARSER_ALLOWED_IPS` (the Windows parser host); any other IP gets `403`.
Use the token as `X-Fabra-Parser-Token` and keep it in the process environment.

## Record customer reply

```http
POST /projects/{source}/{external_id}/reply
Content-Type: application/json

{"text": "Здравствуйте! Готовы взяться за задачу."}
```

`text` must be 10..2000 chars. Answer: `{ok, project_id, reply_recorded}`; the
project gets a `[ответ отправлен]` note and `replied_at`. The workflow status is
not changed by this call. `404` when the project is unknown.

## Customer materials (file upload)

```http
POST /projects/{source}/{external_id}/materials
Content-Type: multipart/form-data

file=<1 B .. 25 MB>
```

The multipart field name is exactly `file`; empty or >25 MB returns `400`.
The server computes `sha256` and stores the blob under
`$JOBLOCK_DATA/market_materials/{source}/{external_id}/`; re-uploading the same
project + filename + sha256 answers `200 {"duplicate": true, ...}` without a
second copy. Response: `project_id`, `material_id`, `filename`, `size_bytes`,
`sha256`, `stored: "server"`. A project sitting in `analyze` moves to
`material_received`, otherwise only `status_note` gets `[материал получен]`.

List the uploaded files:

```http
GET /projects/{source}/{external_id}/materials
```

→ `{ok, project_id, count, materials: [{id, filename, mime, size_bytes,
sha256, created_at}]}`.

## Dispatch to work

```http
POST /projects/{source}/{external_id}/dispatch
Content-Type: application/json

{"agent_slug": "seo-site-text"}
```

Creates (or reuses, idempotently, by `source + external_id`) the Fabra order and
sets the project to `accepted` with `agent_slug` and `order_number`. Answers
`{ok, project_id, order_number, agent, accepted}`; a second call answers
`{ok, already: true, ...}` instead of creating a duplicate order. `agent_slug`
is optional and falls back to the project's own agent suggestion. Stop-filtered
projects answer `409`, an unknown/agentless project `400` (with `need_agent`),
an unknown project `404`.
