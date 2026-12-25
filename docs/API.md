# Debugarr HTTP API

Debugarr serves a JSON API for integrations, a Seerr issue webhook, and a
health check, all on one port (`HTTP_PORT`, 8095).

- API reference in the browser: `http://<debugarr-host>:8095/api/docs`
- OpenAPI 3 document: `http://<debugarr-host>:8095/api/openapi.json`
- Health check: `http://<debugarr-host>:8095/health`
- Seerr webhook: `http://<debugarr-host>:8095/debugarr/seerr-webhook`
  (`SEERR_WEBHOOK_PATH` changes the path)

Paths and fields stay compatible within a major version; `GET /api/status`
tells which version is running.

## Keys

Send your key in either header:

```http
Authorization: Bearer <key>
X-API-Key: <key>
```

(`Authorization: <key>` without `Bearer` works too.)

There are two kinds of key:

| Setting | Who it is for | What it may call |
| --- | --- | --- |
| `API_SECRET` | You, and tools you trust with everything | Every operation |
| `API_KEYS` (`name=key,name=key`) | One key per integration | Issues, reviews and notifications **for its own source**, and `/api/status` |

An integration key's name is the `source` it reports as: with
`API_KEYS=music-app=…`, that key can report and settle `music-app` issues but
cannot read bug reports or their logs, and cannot touch another
integration's reviews. Keys are 16 characters or longer.

`/api/docs`, `/api/openapi.json` and `/health` need no key. Without any key
configured the API answers `503`.

## Errors

Every error is a JSON object with a stable `error` code and a `message` for
people:

```json
{"error": "not_found", "message": "Nothing was found at that path or with that ID."}
```

| Status | `error` | When |
| --- | --- | --- |
| `400` | `invalid_request`, `invalid_json`, `expected_json_object`, … | The request is malformed; `message` says how |
| `403` | `forbidden`, `key_scope`, `wrong_source` | No or wrong key; an integration key outside its operations or its source |
| `404` | `not_found` | Unknown path or ID |
| `409` | `conflict`, `issue_not_ready`, `review_not_decided`, … | The state doesn't allow it |
| `500` | `internal_error` | Something failed; the cause is in Debugarr's log only |
| `502` | `failed_to_send`, … | Discord could not send or delete a message |
| `503` | `api_not_configured`, `webhook_not_configured`, `bug_channel_unavailable` | A needed setting or the bug channel is missing |

## Operations

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/health` | `200 {"status": "ok"}` once the bot is connected; no key |
| `GET` | `/api/status` | Version, what is switched on, what is waiting |
| `GET` | `/api/bugs` | List bug reports; `status` (comma-separated), `limit`, `offset` |
| `POST` | `/api/bugs` | File a report from a service |
| `GET` | `/api/bugs/{bug_id}` | Get one bug |
| `PATCH` | `/api/bugs/{bug_id}` | Change its `title` or `description` |
| `DELETE` | `/api/bugs/{bug_id}` | Remove a bug and its messages |
| `POST` | `/api/bugs/{bug_id}/fixed` | Mark it fixed; optional `description` |
| `POST` | `/api/bugs/{bug_id}/resolve` | Close it without a fix; optional `reason` |
| `POST` | `/api/bugs/{bug_id}/reopen` | Reopen it; optional `reason` |
| `GET` | `/api/bugs/{bug_id}/bundle` | List its diagnostic files |
| `GET` | `/api/bugs/{bug_id}/bundle/{filename}` | Read one as text |
| `POST` | `/api/notify` | Send the administrator a private notification |
| `POST` | `/api/notify/{source}/{notification_id}/resolve` | Remove it again |
| `POST` | `/api/reviews` | Ask the administrator to choose between actions |
| `GET` | `/api/reviews?source={source}&status=decided` | Read the decisions |
| `POST` | `/api/reviews/{review_id}/complete` | Say a decision was carried out |
| `POST` | `/api/reviews/{review_id}/withdraw` | Take back an unanswered review |
| `POST` | `/api/issues/batch` | Report a batch of issues as one task |
| `POST` | `/api/issues` | Report one issue |
| `GET` | `/api/issues` | List issues; `source`, `status` (comma-separated), `limit`, `offset` |
| `GET` | `/api/issues/{source}/{issue_id}` | Get one issue |
| `POST` | `/api/issues/{source}/{issue_id}/result` | Report the outcome of applying a fix |
| `POST` | `/api/issues/{source}/{issue_id}/evidence` | Add evidence looked up for a hint |
| `POST` | `/api/issues/{source}/{issue_id}/resolve` | Close an issue that went away |

Lists return everything unless `limit` (1 to 500) is given, and always a
`total` of what matches.

## Bug reports

A bug looks like this:

```json
{
  "id": "a1b2c3d4", "status": "open", "source": "slash", "topic": "Movies & TV",
  "title": "Playback stops after a minute", "description": "…",
  "reporter_label": "Sam", "created_at": "2026-01-01T12:00:00+00:00",
  "fix_description": null, "fixed_at": null, "resolved_at": null, "reopen_reason": null,
  "upvotes": ["<discord user id>"], "downvotes": [],
  "diagnostics_status": "done", "container_hint": "plex", "has_bundle": true,
  "triage": {"summary": "The transcoder ran out of disk space.",
             "lines": [{"container": "plex", "line": "ERROR transcode failed: no space left on device"}],
             "duplicate_of": null},
  "card_url": "https://discord.com/channels/…"
}
```

`status` is `open`, `fixed` (a fix was made), `resolved` (closed without one)
or `archived` (its card has left the channel after 7 days). `source` is
`slash`, `seerr`, `telegram` or `api`. `triage` is what the local AI found
and code could confirm, or `null`.

List what is open, a page at a time:

```sh
curl -H "Authorization: Bearer $API_SECRET" \
  "http://localhost:8095/api/bugs?status=open&limit=50"
```

File a report from a monitor, then close it when the condition clears:

```sh
curl -X POST http://localhost:8095/api/bugs \
  -H "Authorization: Bearer $API_SECRET" -H "Content-Type: application/json" \
  -d '{"title": "Downloads disk almost full", "description": "92% used on /downloads.",
       "reporter": "Disk monitor", "topic": "Something else"}'

curl -X POST http://localhost:8095/api/bugs/a1b2c3d4/fixed \
  -H "Authorization: Bearer $API_SECRET" -H "Content-Type: application/json" \
  -d '{"description": "Old downloads cleared."}'
```

## Notifications

A notification is a private message to the administrator with a Dismiss
button. Give it a `notification_id` to be able to take it back, or make it
`transient` to have it removed by itself:

```sh
curl -X POST http://localhost:8095/api/notify \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"source": "library-scanner", "notification_id": "job-123",
       "message": "A media check needs attention."}'

curl -X POST http://localhost:8095/api/notify \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"source": "uptime-monitor", "message": "https://example.org is reachable again.",
       "transient": true, "expires_in_hours": 48}'

curl -X POST http://localhost:8095/api/notify/library-scanner/job-123/resolve \
  -H "Authorization: Bearer $KEY"
```

Sending an active `notification_id` again changes nothing, so retries are
safe. `expires_in_hours` is 1 to 720 (24 when left out) and needs
`transient: true`.

## Reviews

A review asks the administrator to choose one of two to five actions; each
becomes a button under the message.

```sh
curl -X POST http://localhost:8095/api/reviews \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{
    "source": "library-scanner",
    "review_id": "LS-12AB34CD",
    "title": "Confirm media identity",
    "summary": "Check the proposed replacement before continuing.",
    "details": {"path": "/media/example.mkv"},
    "actions": [
      {"command": "replace", "description": "Replace the file"},
      {"command": "accept", "description": "Keep the current file"}
    ]
  }'
```

The review ID is unique within Debugarr; keep it stable when retrying.
Read decisions with `GET /api/reviews?source=library-scanner&status=decided`,
carry each out, then call its `/complete` with a non-empty `result` (the
message is removed). `/withdraw` takes back a review nobody answered yet.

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
  -H "Authorization: Bearer $KEY" \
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

Poll for fixes to apply (or be told: see [Events](#events)), apply them, and
report the outcome:

```sh
curl -H "Authorization: Bearer $KEY" \
  "http://localhost:8095/api/issues?source=music-app&status=fix_ready,closed"

curl -X POST http://localhost:8095/api/issues/music-app/song-42/result \
  -H "Authorization: Bearer $KEY" \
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
  -H "Authorization: Bearer $KEY" \
  -H "Content-Type: application/json" \
  -d '{"evidence": {"for_the_hint": {"catalogue": [{"artist": "…", "title": "…", "length_seconds": 184}]}}}'
```

It is merged into the report's evidence and the local AI tries again. The AI is
told that the administrator's hints outrank everything else: it builds its
answer on them and takes only what a hint leaves open from the evidence.

`failed` requires a `detail`. A failed answer of the local AI goes back to it
while it has tries left (`ISSUE_AI_ATTEMPTS`, 2 by default), with the failed
answers listed so that it gives another; when it has none, or repeats one,
the issue needs a person, and the task's message says what failed. A fix with no
outcome after `ISSUE_APPLY_WAIT_SECONDS` (7200) is listed as still with the
integration, so the task's message isn't held back for it. A `closed` issue was closed by
the administrator (`!bug done`): treat it as handled. When the problem goes
away by itself, close the issue with
`POST /api/issues/{source}/{issue_id}/resolve` and an optional `detail`.

## Events

With `EVENT_WEBHOOK_URL` set, Debugarr posts a JSON message there whenever a
bug or an issue changes, so nothing has to poll:

```json
{"event": "bug.fixed", "at": "2026-01-01T12:00:00+00:00", "version": "2.0.0",
 "data": {"id": "a1b2c3d4", "status": "fixed", "title": "…", "fix_description": "…", "card_url": "…"}}
```

| Event | `data` |
| --- | --- |
| `bug.created`, `bug.fixed`, `bug.resolved`, `bug.reopened`, `bug.removed` | The bug: id, source, status, title, description, topic, reporter name, dates, fix note, vote counts, `duplicate_of`, `card_url`. Never log lines or Discord user ids. |
| `issue.fix_ready`, `issue.needs_person`, `issue.waiting_ai`, `issue.waiting_evidence`, `issue.fixed`, `issue.closed` | `source`, `issue_id`, `code`, `status`, and for `fix_ready` the `solution` to apply |

Each message carries `X-Debugarr-Event` and, with `EVENT_WEBHOOK_SECRET`
set, `X-Debugarr-Signature: sha256=<hex>`: the HMAC-SHA256 of the raw body
with that secret. Check it before trusting a message:

```python
expected = "sha256=" + hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
ok = hmac.compare_digest(expected, request.headers["X-Debugarr-Signature"])
```

A message is tried three times; a receiver that stays down misses it, so
keep a slow poll as a safety net for anything that must not be missed.

## Seerr webhook

In Seerr, add a Webhook notification for the webhook address above, put
`SEERR_WEBHOOK_SECRET`'s value in its Authorization Header field, and switch
on only the issue notification types. A new issue becomes a bug report with
Plex details attached; resolving or reopening it in Seerr closes or reopens
the report, and the other way round when `SEERR_URL` and `SEERR_API_KEY` are
set. The webhook is not an `/api/*` operation: it takes the webhook secret,
not an API key, and answers `503` until that secret is configured.

## Operational security

- Keep the port inside your Docker network or on `127.0.0.1`; put an
  authenticating reverse proxy in front if anything outside must reach it.
- Give each integration its own key from `API_KEYS`. `API_SECRET` can read
  diagnostic bundles, which hold raw container logs.
- Events and notifications leave for the addresses you configure: point
  them only at services you run.
