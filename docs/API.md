# Debugarr HTTP API

Debugarr exposes a JSON API for integrations and a separate Seerr issue
webhook.

- Interactive Swagger UI: `http://<debuggarr-host>:8095/api/docs`
- OpenAPI 3 document: `http://<debuggarr-host>:8095/api/openapi.json`
- Default Seerr webhook: `http://<debuggarr-host>:8095/debuggarr/seerr-webhook`

The HTTP port defaults to `8095` and can be changed with
`SEERR_WEBHOOK_PORT`. The webhook path can be changed with
`SEERR_WEBHOOK_PATH`; the OpenAPI document uses the configured path.

## Authentication

Set `API_SECRET` to enable the REST API. Send its raw value in either header:

```http
Authorization: <API_SECRET>
```

or:

```http
X-API-Key: <API_SECRET>
```

Do not add a `Bearer` prefix. Requests to `/api/docs` and `/api/openapi.json`
are public so the documentation can be opened without credentials; operations
shown in Swagger UI still require the API secret. If `API_SECRET` is unset,
REST operations return `503`. Missing or incorrect credentials return `403`.

The Seerr webhook uses `SEERR_WEBHOOK_SECRET` when configured. Its raw value
may be sent in `Authorization` or `X-Webhook-Secret`. If that setting is empty,
the webhook does not require a secret; restrict access to a trusted network.

## REST endpoints

All `/api/*` operations below require the API secret.

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/api/bugs` | List bug reports; optional `status` query filter |
| `GET` | `/api/bugs/{bug_id}` | Get one bug |
| `GET` | `/api/bugs/{bug_id}/bundle` | List diagnostic bundle files |
| `GET` | `/api/bugs/{bug_id}/bundle/{filename}` | Read a bundle text file |
| `POST` | `/api/bugs/{bug_id}/fixed` | Mark a bug fixed; optional JSON `description` |
| `POST` | `/api/bugs/{bug_id}/reopen` | Reopen a bug; optional JSON `reason` |
| `POST` | `/api/bugs/{bug_id}/edit` | Replace a bug's `description` |
| `DELETE` | `/api/bugs/{bug_id}` | Remove a bug and its messages |
| `POST` | `/api/notify` | Send a private administrator notification |
| `POST` | `/api/notify/{source}/{notification_id}/resolve` | Remove and resolve a notification |
| `POST` | `/api/reviews` | Create an integration decision request |
| `GET` | `/api/reviews?source={source}&status=decided` | Read integration decisions |
| `POST` | `/api/reviews/{review_id}/complete` | Complete a decided integration review |
| `POST` | `/api/reviews/{review_id}/withdraw` | Withdraw an unanswered integration review |
| `POST` | `/api/issues/batch` | Report a batch of issues as one task |
| `POST` | `/api/issues` | Report one issue the integration could not fix |
| `GET` | `/api/issues?source={source}&status={statuses}` | List issues; `status` is comma-separated |
| `GET` | `/api/issues/{source}/{issue_id}` | Get one issue |
| `POST` | `/api/issues/{source}/{issue_id}/result` | Report the outcome of applying a fix |
| `POST` | `/api/issues/{source}/{issue_id}/evidence` | Add evidence looked up for the administrator's hint |
| `POST` | `/api/issues/{source}/{issue_id}/resolve` | Close an issue the integration no longer has |
| `POST` | `/api/mediacheck/reviews` | Create a Mediacheck replacement review |
| `GET` | `/api/mediacheck/reviews` | Read confirmed or denied Mediacheck decisions |
| `POST` | `/api/mediacheck/reviews/{review_id}/complete` | Complete a decided Mediacheck review |

Error responses are JSON objects with an `error` field. Common status codes
are `400` for invalid input, `403` for failed authentication, `404` for an
unknown ID, `409` for an invalid state transition, `502` for a failed Discord
DM operation, and `503` when `API_SECRET` is not configured.

## Examples

List open bugs:

```sh
curl -H "X-API-Key: $API_SECRET" \
  "http://localhost:8095/api/bugs?status=open"
```

Send a tracked notification:

```sh
curl -X POST http://localhost:8095/api/notify \
  -H "Authorization: $API_SECRET" \
  -H "Content-Type: application/json" \
  -d '{
    "source": "mediacheck",
    "notification_id": "job-123",
    "message": "A media check needs attention."
  }'
```

Send a temporary notification that expires after 48 hours:

```sh
curl -X POST http://localhost:8095/api/notify \
  -H "X-API-Key: $API_SECRET" \
  -H "Content-Type: application/json" \
  -d '{
    "source": "speedtest-monitor",
    "message": "https://example.org is reachable again (HTTP 200).",
    "transient": true,
    "expires_in_hours": 48
  }'
```

`expires_in_hours` is an integer from 1 to 720 and requires `transient: true`.
Temporary notifications default to 24 hours when the duration is omitted. They
can also be removed earlier with the resolve endpoint when the condition clears.

Resolve it after the condition clears:

```sh
curl -X POST \
  http://localhost:8095/api/notify/mediacheck/job-123/resolve \
  -H "X-API-Key: $API_SECRET"
```

Create an integration review:

```sh
curl -X POST http://localhost:8095/api/reviews \
  -H "X-API-Key: $API_SECRET" \
  -H "Content-Type: application/json" \
  -d '{
    "source": "mediacheck",
    "review_id": "MC-12AB34CD",
    "title": "Confirm media identity",
    "summary": "Check the proposed replacement before continuing.",
    "details": {"path": "/media/example.mkv"},
    "actions": [
      {"command": "replace", "description": "Replace the file"},
      {"command": "accept", "description": "Keep the current file"}
    ]
  }'
```

The review ID is unique within Debugarr. Keep it stable when retrying a request
so clients can safely recover from a timeout. Integration decisions can be
queried with `GET /api/reviews?source=mediacheck&status=decided`; after handling
one, call the corresponding `/complete` endpoint with a non-empty `result`.
Use `/withdraw` only while the administrator has not decided yet.

## Issues

An issue is a problem an integration found and could not fix by itself.
Debugarr has the local AI try first. Issues are worked through as tasks: a
batch is one task, and so are single reports from one source until it has
been quiet for `ISSUE_GATHER_SECONDS` (300). The administrator gets one
message per task, once every issue in it has an outcome: what was fixed,
and what needs a person and why. Afterwards that message is edited, never
sent again, and it is removed once nothing in it needs the administrator.

| Status | Meaning |
| --- | --- |
| `waiting_evidence` | The administrator gave a hint and the integration (its report has `"evidence_for_hints": true`) looks up evidence for it. After `ISSUE_EVIDENCE_WAIT_SECONDS` (1800) the local AI tries without it. |
| `waiting_ai` | The local AI has not answered yet. While it can't be reached, the issue waits and nobody is messaged. |
| `fix_ready` | `solution` holds values for the integration to apply; `proposed_by` is `local-ai` or `person`. |
| `needs_person` | The local AI could not settle it; the task's message asks the administrator. |
| `fixed` | The integration applied a fix. |
| `closed` | The integration or the administrator closed it. |

Report everything at once with `POST /api/issues/batch`, a body of
`{"source": "music-app", "issues": [ ... ]}` (up to 100 issues, each as
below; `source` may be left out of each). The reply lists each issue's
`code`, `status` and `task`. One issue at a time goes to `POST /api/issues`.
`issue_id` is stable per problem: reporting an open issue again changes
nothing, so retries are safe, and reporting a fixed or closed one opens it
again in the new task.

```sh
curl -X POST http://localhost:8095/api/issues \
  -H "X-API-Key: $API_SECRET" \
  -H "Content-Type: application/json" \
  -d '{
    "source": "music-app",
    "issue_id": "song-42",
    "kind": "metadata",
    "title": "Song metadata needs a look",
    "subject": "Unknown Artist – Rain",
    "problem": "unknown artist; no catalogue or fingerprint match",
    "facts": ["File: Unknown/Rain/01 Rain.mp3 (3:05)"],
    "attempts": [{"method": "audio fingerprinting", "result": "no match"}],
    "evidence": {"fingerprints": [{"artist": "Example Band", "title": "Rain", "album": "Rain"}]},
    "fix": {
      "description": "The song'"'"'s correct names",
      "fields": [
        {"name": "artist", "current": "", "required": true},
        {"name": "album", "current": "", "required": true},
        {"name": "title", "current": "Rain", "required": true}
      ]
    },
    "link": "https://example.org/item/42"
  }'
```

`facts` (up to 12 short lines) are shown to the administrator and the AI;
`evidence` (JSON up to 100 KB) is for the AI. A field's `current` value is
what the integration shows today. The AI is not shown it, so that it doesn't
just agree with it: put what is shown in the evidence too, next to the
sources that may disagree. `current` tells whether an answer changes
anything, and the administrator sees it. A field's value must appear in the
evidence, facts, current values or the administrator's hints unless the
field sets `"from_evidence": false`. Without `fix.fields` the issue goes
straight to the administrator; say why in `needs_person`.

Poll for fixes to apply, apply them, and report the outcome:

```sh
curl -H "X-API-Key: $API_SECRET" \
  "http://localhost:8095/api/issues?source=music-app&status=fix_ready,closed"

curl -X POST http://localhost:8095/api/issues/music-app/song-42/result \
  -H "X-API-Key: $API_SECRET" \
  -H "Content-Type: application/json" \
  -d '{"outcome": "failed", "detail": "No release lists that song at this length."}'
```

An administrator's hint (`!bug retry <code> <hint>`) can name something the
evidence doesn't hold yet ("this song is called …"). An integration that can
look things up says so with `"evidence_for_hints": true` in its report; after a
hint the issue then waits in `waiting_evidence`. Poll for it with the other
statuses (`status=fix_ready,closed,waiting_evidence`), read the hint in the
issue's `history` (step `hint`), and send what you found:

```sh
curl -X POST http://localhost:8095/api/issues/music-app/song-42/evidence \
  -H "X-API-Key: $API_SECRET" \
  -H "Content-Type: application/json" \
  -d '{"evidence": {"for_the_hint": {"catalogue": [{"artist": "…", "title": "…", "length_seconds": 184}]}}}'
```

It is merged into the report's evidence and the local AI tries again. The AI is
told that the administrator's hints outrank everything else: it builds its
answer on them and takes only what a hint leaves open from the evidence.

`failed` requires a `detail`. A failed answer of the local AI goes back to it
while it has tries left (`ISSUE_AI_ATTEMPTS`, 2 by default); otherwise the
issue needs a person, and the task's message says what failed. A fix with no
outcome after `ISSUE_APPLY_WAIT_SECONDS` (7200) is listed as still with the
integration, so the task's message isn't held back for it. A `closed` issue was closed by
the administrator (`!bug done`): treat it as handled. When the problem goes
away by itself, close the issue with
`POST /api/issues/{source}/{issue_id}/resolve` and an optional `detail`.

## Seerr webhook

Configure Seerr to send issue notifications to the configured webhook path.
When `SEERR_WEBHOOK_SECRET` is set, include it as the raw `Authorization` or
`X-Webhook-Secret` header value. The endpoint accepts Seerr's JSON issue
payload and returns an accepted/ignored status; it is not an `/api/*` endpoint
and uses the webhook secret rather than `API_SECRET`.

## Operational security

Keep both secrets private. Do not expose the API or webhook directly to the
public internet; use a trusted network, firewall, or authenticated reverse
proxy. Diagnostic bundle endpoints may contain private logs and configuration
details. Access to Debugarr's Docker socket can grant effective host control,
so keep its container allow-list narrow.
