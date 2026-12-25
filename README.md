# Debugarr

A Discord bug board for a self-hosted media server. Members report problems
with a slash command, vote on them, and hear back when they're fixed. The
administrator handles everything from buttons in a DM. Services in the stack
(an *arr helper, a monitor, a script) use an HTTP API to hand over problems
they could not fix themselves; a local AI tries those first, and only what it
can't settle reaches a person.

## What it does

- **Bug board in Discord.** `/report-bug` opens a short form; each report
  becomes a card with 👍/👎 buttons in your bug channel. Cards stay in order
  at the bottom of the channel, turn green (fixed) or grey (closed) and leave
  after 7 days. Reporters get a DM when their report is closed.
- **Admin by buttons.** Every admin message carries its actions: Fixed, Close
  without a fix, Remove, Dismiss, the choices of a review, and forms for the
  rest. The same actions exist as `!bug` text commands and, optionally, in
  Telegram.
- **Seerr issues.** An issue reported in Seerr becomes a bug report with the
  title's Plex details attached, and closing either side closes the other.
- **Diagnostics.** A report can collect the logs of the containers it
  concerns, from the minutes around the report.
- **Issue desk for integrations.** A service reports what it could not fix,
  with its evidence and the fields of a fix it knows how to apply. A local AI
  fills those in from the evidence; code checks every answer against that
  evidence before the service is allowed to apply it. You get one message per
  batch, once it is settled: what was fixed, and what needs you and why.
- **HTTP API.** Bugs, notifications, reviews and issues, with per-integration
  keys, an OpenAPI document, a health check and an optional event webhook.

Seerr, Plex, the local AI, log collection, Telegram and the API are each
optional: without their settings they are simply off.

## Quick start

1. **Create the bot.** In the [Discord Developer Portal](https://discord.com/developers/applications)
   create an application, add a bot and copy its token. No privileged intents
   are needed. Invite it with the `bot` and `applications.commands` scopes
   and these permissions for your bug channel: View Channel, Send Messages,
   Embed Links, Read Message History, Manage Messages and Pin Messages.
   (Manage Channels is optional: with it the bot also sets the channel topic.)
2. **Configure.** Copy [.env.example](.env.example) to `.env` and fill in the
   four Discord values. Everything else can wait.
3. **Run.** Copy [docker-compose.example.yml](docker-compose.example.yml) to
   `docker-compose.yml`, then:

   ```sh
   docker compose up -d
   docker compose logs -f debugarr
   ```

   The log says what is connected, what is switched on, and any permission
   the bot is missing in the bug channel. `/report-bug` is now available in
   your server.

Images are published as `ghcr.io/epik-win/debugarr` with the tags `2`
(newest 2.x), exact versions such as `2.0.1`, and `latest` (the main
branch).

## Using it in Discord

**Members** run `/report-bug` in the bug channel, optionally choosing what the
problem is about, and fill in a short form. They get a private reply with a
link to the posted card, and a DM from the bot when it is fixed or closed
(`REPORTER_UPDATES=false` turns that off). Everyone votes with the 👍/👎
buttons under each card; pressing again takes the vote back.

**The administrator** gets a DM for every new report, with buttons: **Fixed**
and **Close without a fix** ask for an optional note (shown on the card and
to the reporter), **Remove** deletes the report after a confirmation, and
**Open card** jumps to it. In the server, `/fixed-bug`, `/resolve-bug` and
`/reopen-bug` find the bug as you type its title or ID; they are hidden from
members (Manage Server permission, adjustable in Server Settings →
Integrations). Every action also exists as a `!bug` text command in the DM
(`!bug help` lists them).

A bug is **fixed** when a fix was made (green card) and **resolved** when it
is closed without one (grey card). Either way the card stays in the channel
for 7 days, the administrator's DM about it is removed, and a linked Seerr
issue is resolved too.

The topics members can choose come from `REPORT_TOPICS`, each with the
containers whose logs it collects:

```dotenv
REPORT_TOPICS=Movies & TV=plex,sonarr,radarr;Music=lidarr;Audiobooks=audiobookshelf;Requests=seerr;Something else=
```

Without it the choices are Movies & TV, Music, Audiobooks, Requests and
Something else, and the local AI uses the choice as a hint.

## Issues: the local AI first, then you

An integration reports the issues it could not fix, all at once through
`POST /api/issues/batch` or one by one through `POST /api/issues`. Each issue
holds what is wrong, what was already tried, the evidence, and the fields of
a fix the integration knows how to apply. Debugarr asks the local AI to fill
in those fields.

The AI reads; code decides. A value marked `from_evidence` must appear in the
evidence (or in your hint) as whole words, so the AI picks from what the
integration found rather than inventing names. It may offer up to three
answers, best first, and the first one that holds up becomes `fix_ready`.
The integration applies it, checks it, and reports `fixed` or `failed`. A
failed answer goes back to the AI with the failed answers listed; an AI that
only repeats one is not asked again.

A batch is one task, and so are reports sent one by one a few minutes apart
(`ISSUE_GATHER_SECONDS`). You get no message while a task is being worked
through. Once every issue in it has an outcome, you get one private message
for the whole task: what the AI fixed, and each issue that needs you, with
why. The message is edited as issues change afterwards, so it never sends
again, and it is removed once nothing in it needs you. If a fix never comes
back from the integration, the message goes out after
`ISSUE_APPLY_WAIT_SECONDS` without it.

Choose an issue from the menu under that message to see everything known and
tried about it, with buttons to **Set the values** (a form that starts from
the current ones), **Retry with a hint**, or mark it **Done**. Or reply in
the DM with:

- `!bug show <code>` for everything known and tried about an issue
- `!bug set <code> field="value" …` to give the right values (the
  integration applies them)
- `!bug retry <code> <hint>` to have the AI try again with your hint
- `!bug done <code>` when it's fixed, or fine as it is
- `!bug issues` to list every issue that needs you

After a `set` or `retry` you get one reply with its outcome. See
[docs/API.md](docs/API.md#issues) for the request format.

Any OpenAI-compatible chat endpoint works as the local AI (LiteLLM,
llama.cpp, Ollama, vLLM). It is used only when `LOCAL_AI_BASE` and
`LOCAL_AI_MODEL` are both set; without it, each issue goes straight to the
administrator. While the AI can't be reached, work that needs it waits and
nobody is messaged about the outage.

For bug reports the AI also says whether another open report is about the
same problem. With `AI_LOG_TRIAGE=true` it is shown the collected log lines
that speak of trouble (credentials hidden first) and names the ones that
show the problem; only lines it quotes exactly are kept, and the note is
added to your message about the report. Leave this off unless the endpoint
is your own: those lines leave for wherever `LOCAL_AI_BASE` points.

## Telegram

With `TELEGRAM_BOT_TOKEN` set, admin notifications also go to Telegram, and
the bot takes commands there: `/report_bug Title | Description`, `/bugs`,
`/fixed_bug ID [what was fixed]`, `/resolve_bug ID [why]`,
`/reopen_bug ID Reason` and `/bug ACTION ID` for reviews and issues (`/start`
lists them). `TELEGRAM_ADMIN_CHAT_IDS` is the admin allow-list;
`TELEGRAM_ALLOWED_CHAT_IDS` adds people who may report and list bugs only.
The first message from an unknown chat logs its numeric ID so you can add
it. Give Debugarr a bot token of its own: two programs polling one bot take
each other's messages.

## Settings

Settings are environment variables, or lines of a dotenv-style file given
with `--env-file` (in Docker: mounted at `/run/secrets/debugarr.env`, or
passed with `env_file:`). [.env.example](.env.example) has them all with
comments.

| Setting | Default | What it is |
| --- | --- | --- |
| `DISCORD_BOT_TOKEN` | required | The bot's token |
| `DISCORD_GUILD_ID` | the only server | Your server's ID (commands appear at once there) |
| `DISCORD_MAIN_CHANNEL` | `bug-reports` | The bug channel's name or ID |
| `DISCORD_ADMIN_USER_ID` | none | Your Discord user ID: admin messages, commands and buttons |
| `REPORT_TOPICS` | five general topics | Topics for `/report-bug`, each with its containers |
| `REPORTER_UPDATES` | `true` | DM reporters when their report is fixed or closed |
| `API_SECRET` | none (API off) | Full-access API key |
| `API_KEYS` | none | `name=key` per integration, limited to its own source |
| `HTTP_PORT`, `HTTP_HOST` | `8095`, `0.0.0.0` | Where the API, webhook and health check listen |
| `EVENT_WEBHOOK_URL`, `EVENT_WEBHOOK_SECRET` | none | Where bug and issue changes are posted, and the signing secret |
| `SEERR_WEBHOOK_SECRET` | none (webhook off) | What Seerr sends as its Authorization header |
| `SEERR_WEBHOOK_PATH` | `/debugarr/seerr-webhook` | The webhook's path |
| `SEERR_URL`, `SEERR_API_KEY` | none | Lets closing or reopening a report do the same in Seerr |
| `PLEX_URL`, `PLEX_TOKEN`, `PLEX_CA_BUNDLE` | none | Plex details for Seerr-reported issues |
| `KNOWN_CONTAINERS` | none | Containers whose logs may be collected |
| `LOG_CAPTURE_WINDOW_MINUTES` | `30` | Minutes of log before a report (plus five after) |
| `DOCKER_HOST` | the mounted socket | A Docker socket proxy to read logs through |
| `LOCAL_AI_BASE`, `LOCAL_AI_MODEL`, `LOCAL_AI_API_KEY` | none (AI off) | The OpenAI-compatible endpoint and model |
| `AI_LOG_TRIAGE` | `false` | Show the AI collected log lines |
| `LOCAL_AI_RETRY_INTERVAL_SECONDS`, `LOCAL_AI_MAX_WAIT_SECONDS` | `15`, `7200` | How an unreachable AI is waited for |
| `ISSUE_AI_ATTEMPTS`, `ISSUE_AI_TIMEOUT_SECONDS` | `2`, `180` | Tries and time the AI gets per issue |
| `ISSUE_GATHER_SECONDS`, `ISSUE_APPLY_WAIT_SECONDS`, `ISSUE_EVIDENCE_WAIT_SECONDS` | `300`, `7200`, `1800` | When a task's message goes out |
| `ISSUE_KEEP_DAYS` | `90` | How long settled issues are kept |
| `BUG_BOTTOM_CHECK_INTERVAL_SECONDS`, `ISSUE_CHECK_INTERVAL_SECONDS` | `300`, `30` | How often the board is tidied and waiting issues are worked on |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_ADMIN_CHAT_IDS`, `TELEGRAM_ALLOWED_CHAT_IDS` | none | The optional Telegram bot |
| `PUID`, `PGID` | `1000`, `1000` | The user the bot runs as and that owns the data |
| `DATA_DIR` | `/data` in the image, `./data` otherwise | Database and diagnostic bundles |

How logs are chosen: a topic with containers collects those. Otherwise, with
three `KNOWN_CONTAINERS` or fewer every report collects them all; with more,
the local AI picks the related ones (without an AI, none are collected).

## HTTP API

The API reference opens in the browser at `/api/docs`; the OpenAPI document
is at `/api/openapi.json`, and [docs/API.md](docs/API.md) has the guide with
examples. In short:

- `API_SECRET` may call everything. Give each integration its own key in
  `API_KEYS` instead: it can only report and settle issues, reviews and
  notifications for its own source, and cannot read bug reports or logs.
- Send a key as `Authorization: Bearer <key>` or `X-API-Key: <key>`.
- Every error is `{"error": "<code>", "message": "<text>"}`.
- `GET /health` answers without a key for health checks; `GET /api/status`
  tells the version, what is switched on and what is waiting.
- With `EVENT_WEBHOOK_URL`, bug and issue changes are posted to you as
  signed JSON, so integrations don't have to poll.

## Security notes

- **Docker logs.** Mounting `/var/run/docker.sock` into any container gives
  it control of the host, read-only flag or not. The example compose file
  reads logs through a socket proxy instead, which passes only three GET
  requests (`/version`, `/containers/{name}/json`, `/containers/{id}/logs`)
  and sits on a private network that only Debugarr joins. Looking up a
  container shows its environment variables, so keep that proxy to Debugarr
  alone. Collecting no logs needs neither socket nor proxy.
- **Not root.** The container starts as root only to take over the data
  directory, then runs as `PUID:PGID`. `PUID=0` keeps it root.
- **Secrets.** Keep `.env` out of version control and readable by you only.
  The Seerr webhook and the API are off until their secrets are set.
- **Network.** Other containers reach the API by name; publish the port only
  if something outside Docker needs it, and then on `127.0.0.1` or behind an
  authenticating proxy.
- **What leaves the machine.** Discord gets what the board shows. The AI
  endpoint gets report texts and issue evidence, and log lines only with
  `AI_LOG_TRIAGE=true`. The event webhook gets bug and issue summaries,
  never log lines or Discord user IDs.

## Running from source

```sh
python -m venv .venv && source .venv/bin/activate
python -m pip install -r requirements.txt
python -m debugarr --env-file .env
```

Python 3.12. The database and bundles go to `./data` unless `DATA_DIR` says
otherwise. Run the tests with `python -m unittest discover -s tests`.

A settings file at `/run/secrets/debuggarr.env` and a database named
`debuggarr.db` are read as well, so a setup made with that spelling keeps
working unchanged.

## License

MIT. See [LICENSE](LICENSE).
