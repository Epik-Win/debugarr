"""The HTTP API and the Seerr webhook (aiohttp)."""
from __future__ import annotations

import asyncio
import datetime
import json
import re
import uuid
import hmac
from typing import Any, Dict, Optional, Tuple

from .api_docs import load_openapi_document, swagger_ui_html
from . import issues
from .store import add_dm_reminder, bundles_dir, get_bug, get_bug_by_seerr_issue_id, get_connection, notification_code, notification_reminder_ttl, update_bug_fields
from .ui import build_admin_bug_view, build_dismiss_view, build_review_view, format_integration_review
from .util import is_email, utcnow_iso


BUG_STATUSES = ("open", "fixed", "resolved", "archived")
SOURCE_NAME = re.compile(r"[a-z][a-z0-9_-]{1,39}")
# What a key from API_KEYS may call; everything else needs API_SECRET.
INTEGRATION_PATHS = ("/api/issues", "/api/reviews", "/api/notify", "/api/status")

ERROR_CODES = {400: "invalid_request", 401: "unauthorized", 403: "forbidden", 404: "not_found",
               405: "method_not_allowed", 409: "conflict", 413: "too_large", 500: "internal_error",
               502: "discord_unavailable", 503: "unavailable"}
ERROR_MESSAGES = {
    "forbidden": "The API key is missing or wrong.",
    "not_found": "Nothing was found at that path or with that ID.",
    "invalid_json": "The body is not valid JSON.",
    "expected_json_object": "The body must be a JSON object.",
    "failed_to_send": "The Discord message could not be sent.",
    "wrong_source": "This key may only act for its own source.",
    "key_scope": "This key is limited to its own issues, reviews and notifications.",
    "api_not_configured": "Set API_SECRET (or API_KEYS) to use the API.",
    "webhook_not_configured": "Set SEERR_WEBHOOK_SECRET to use the Seerr webhook.",
    "bug_channel_unavailable": "The bug channel could not be found.",
    "internal_error": "The request failed; see the Debugarr log.",
}


def parse_api_keys(value: str) -> Dict[str, str]:
    """API_KEYS, e.g. "music-app=key1,library-scanner=key2": one key per
    integration, named after the `source` it reports as."""
    keys: Dict[str, str] = {}
    for part in (value or "").split(","):
        name, _, key = part.partition("=")
        name, key = name.strip(), key.strip()
        if not name and not key:
            continue
        if not SOURCE_NAME.fullmatch(name) or len(key) < 16:
            raise ValueError("API_KEYS entries are name=key, with a source-style name and a key of 16+ characters")
        keys[name] = key
    return keys


def presented_key(headers: Any) -> str:
    """The key a request carries: `Authorization: Bearer <key>`, a bare
    `Authorization` value, or `X-API-Key`."""
    value = (headers.get("Authorization") or headers.get("X-API-Key") or "").strip()
    if value[:7].lower() == "bearer ":
        value = value[7:].strip()
    return value


def same_key(given: str, expected: str) -> bool:
    """Compared in constant time; an empty key never matches."""
    return bool(given) and bool(expected) and hmac.compare_digest(given.encode(), expected.encode())


def error_body(status: int, error: Any = None, extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Every error has the same shape: a stable `error` code and a `message`
    for people. `error` may come in as a code or as a sentence."""
    text = str(error or "").strip()
    if re.fullmatch(r"[a-z][a-z0-9_]*", text):
        code = text
        message = (extra or {}).get("message") or ERROR_MESSAGES.get(code) or code.replace("_", " ").capitalize() + "."
    else:
        code = ERROR_CODES.get(status, "error")
        message = text or ERROR_MESSAGES.get(code) or code.replace("_", " ").capitalize() + "."
    return {**(extra or {}), "error": code, "message": message}


def page_of(query: Any) -> Tuple[Optional[int], int]:
    """(limit, offset) from the query; no limit means everything."""
    limit, offset = query.get("limit"), query.get("offset", "0")
    if not str(offset).isdigit() or (limit is not None and not (str(limit).isdigit() and 1 <= int(limit) <= 500)):
        raise ValueError("limit must be 1 to 500 and offset 0 or more")
    return (int(limit) if limit is not None else None), int(offset)


# All an event says about a bug: no log lines, no Discord user ids.
EVENT_BUG_FIELDS = ("id", "source", "status", "title", "description", "topic", "reporter_label", "created_at",
                    "fixed_at", "resolved_at", "fix_description", "reopen_reason", "seerr_issue_id", "card_url")


def bug_event_data(bug: Dict[str, Any], card_url: str = "") -> Dict[str, Any]:
    """A bug as the event webhook is told about it: the fields listed in
    EVENT_BUG_FIELDS, the vote counts, and which open report it may repeat."""
    shown = bug_to_api_dict(bug, card_url)
    data = {name: shown.get(name) for name in EVENT_BUG_FIELDS}
    data["upvote_count"], data["downvote_count"] = len(shown["upvotes"]), len(shown["downvotes"])
    data["duplicate_of"] = (shown.get("triage") or {}).get("duplicate_of")
    return data


def bug_to_api_dict(bug: Dict[str, Any], card_url: str = "") -> Dict[str, Any]:
    """A bug as the API shows it: no paths or message ids of the bot's own."""
    result = dict(bug)
    for column, name in (("upvote_user_ids", "upvotes"), ("downvote_user_ids", "downvotes")):
        try:
            result[name] = json.loads(result.pop(column, None) or "[]")
        except ValueError:
            result[name] = []
    try:
        result["triage"] = json.loads(result.get("triage") or "null")
    except ValueError:
        result["triage"] = None
    result["has_bundle"] = bool(result.pop("bundle_path", None))
    result.pop("admin_dm_message_id", None)
    result["card_url"] = card_url or None
    return result


def build_app(bot: Any) -> Any:
    """The HTTP API and the Seerr webhook, as an aiohttp application."""
    from aiohttp import web

    async def seerr_handle(request: "web.Request") -> "web.Response":
        print(f"Seerr webhook: received request from {request.remote}")
        if not bot._seerr_webhook_secret:
            return web.json_response({"error": "webhook_not_configured"}, status=503)
        given = presented_key({"Authorization": request.headers.get("Authorization")
                               or request.headers.get("X-Webhook-Secret")})
        if not same_key(given, bot._seerr_webhook_secret):
            print("Seerr webhook: rejected (missing/incorrect Authorization header)")
            return web.json_response({"error": "forbidden"}, status=403)
        try:
            payload = await request.json()
        except Exception as exc:
            print(f"Seerr webhook: invalid JSON body: {exc}")
            return web.json_response({"error": "invalid_json"}, status=400)

        if not isinstance(payload, dict):
            print("Seerr webhook: ignored (payload is not a JSON object)")
            return web.json_response({"status": "ignored"}, status=202)

        notification_type = str(payload.get("notification_type", "")).upper()
        print(f"Seerr webhook: notification_type={notification_type or '<none>'} payload_keys={list(payload.keys())}")
        if notification_type and "ISSUE" not in notification_type:
            print(f"Seerr webhook: ignored (notification_type '{notification_type}' is not an issue event)")
            return web.json_response({"status": "ignored"}, status=202)

        media = payload.get("media") or {}
        issue = payload.get("issue") or {}
        seerr_issue_id = str(issue.get("issue_id") or "").strip()
        if seerr_issue_id and not re.fullmatch(r"[0-9]{1,12}", seerr_issue_id):
            print("Seerr webhook: rejected (issue_id is not a number)")
            return web.json_response({"error": "invalid_issue_id"}, status=400)

        # Seerr fires a separate webhook event for every lifecycle change on
        # the SAME issue (created, resolved, reopened, commented, ...), not
        # just when it's first reported. Only ISSUE_CREATED should create a
        # new bug here - anything else is an update to one already posted,
        # matched by Seerr's own issue id, and must never spawn a duplicate.
        if notification_type and notification_type != "ISSUE_CREATED":
            existing = get_bug_by_seerr_issue_id(seerr_issue_id) if seerr_issue_id else None
            if not existing:
                print(f"Seerr webhook: ignored ({notification_type} for an issue Debugarr never posted)")
                return web.json_response({"status": "ignored"}, status=202)
            if notification_type == "ISSUE_RESOLVED" and existing["status"] == "open":
                await bot._close_bug(existing, "fixed", "Marked resolved in Seerr.", sync_to_seerr=False)
                print(f"Seerr webhook: bug {existing['id']} marked fixed (resolved in Seerr)")
                # This branch only runs on the actual open->fixed transition
                # (guarded above), so a repeat ISSUE_RESOLVED for an
                # already-fixed bug takes the "else" path below and never
                # re-sends this - one notification per real status delta.
                user = await bot._resolve_admin_user()
                if user is not None:
                    await bot._send_temporary(
                        user.dm_channel or await user.create_dm(),
                        f"✅ Bug `{existing['id']}` ({existing['title']}) was automatically marked fixed — resolved in Seerr.",
                    )
            elif notification_type == "ISSUE_REOPENED" and existing["status"] != "open":
                await bot._reopen_bug(existing, reason="Reopened in Seerr.", sync_to_seerr=False)
                print(f"Seerr webhook: bug {existing['id']} reopened (reopened in Seerr)")
                # Same delta guard as above, mirrored: only the actual
                # transition back to open notifies, never a repeat
                # ISSUE_REOPENED on an already-open bug.
                reopened_dm = await bot._dm_admin(
                    f"🔁 Bug `{existing['id']}` ({existing['title']}) was automatically reopened — reopened in Seerr."
                    f"{bot.DM_HELP_HINT}", build_admin_bug_view(existing, bot.bug_link(existing)))
                if reopened_dm is not None:
                    update_bug_fields(existing["id"], admin_dm_message_id=str(reopened_dm.id))
            else:
                print(f"Seerr webhook: ignored ({notification_type} on bug {existing['id']}, no action needed)")
            return web.json_response({"status": "updated"})

        if seerr_issue_id and get_bug_by_seerr_issue_id(seerr_issue_id):
            print(f"Seerr webhook: ignored (duplicate ISSUE_CREATED for issue {seerr_issue_id})")
            return web.json_response({"status": "duplicate"}, status=202)

        title = str(payload.get("subject") or media.get("title") or "Seerr issue reported")
        description = str(
            payload.get("message")
            or issue.get("issue_type")
            or "No description provided."
        )
        media_title = str(media.get("title") or payload.get("subject") or "")
        # The label is shown on the public card: never an email address.
        reporter_label = str(issue.get("reportedBy_username") or "").strip()
        if not reporter_label or is_email(reporter_label):
            reporter_label = "Seerr user"

        guild = bot.home_guild()
        guild_id = guild.id if guild is not None else 0

        if not guild_id:
            print("Seerr webhook: no guild resolved; dropping event")
            return web.json_response({"status": "no_guild"}, status=202)

        print(f"Seerr webhook: accepted issue '{title}' reported by {reporter_label}")
        asyncio.create_task(bot.post_seerr_bug(title, description, media_title, reporter_label, guild_id, seerr_issue_id))
        return web.json_response({"status": "accepted"})

    # --- REST API: everything the "!bug" DM commands can do, plus a
    # one-way channel for a local AI helper to notify the admin, so an
    # external process (no Discord client of its own) can drive this bot.

    @web.middleware
    async def error_middleware(request: "web.Request", handler):
        """Every failure leaves as JSON in one shape (see error_body)."""
        try:
            response = await handler(request)
        except web.HTTPException as exc:
            if exc.status < 400:
                raise
            return web.json_response(error_body(exc.status), status=exc.status)
        except Exception as exc:
            print(f"HTTP API: {request.method} {request.path} failed: {type(exc).__name__}: {exc}")
            return web.json_response(error_body(500, "internal_error"), status=500)
        if response.status < 400 or not isinstance(response, web.Response):
            return response
        body: Any = None
        if response.content_type == "application/json":
            try:
                body = json.loads(response.text or "null")
            except ValueError:
                body = None
        if isinstance(body, dict) and "error" not in body:
            return response         # an answer with its own shape, such as /health while starting
        if isinstance(body, dict):
            extra = {k: v for k, v in body.items() if k != "error"}
            return web.json_response(error_body(response.status, body.get("error"), extra), status=response.status)
        return web.json_response(error_body(response.status, None), status=response.status)

    @web.middleware
    async def api_auth_middleware(request: "web.Request", handler):
        """API_SECRET may call everything. A key from API_KEYS may only
        report and settle its own issues, reviews and notifications."""
        if request.path.startswith("/api/") and request.path not in ("/api/docs", "/api/openapi.json"):
            if not bot._api_secret and not bot._api_keys:
                return web.json_response({"error": "api_not_configured"}, status=503)
            given = presented_key(request.headers)
            if same_key(given, bot._api_secret):
                request["caller"] = None
            else:
                caller = next((name for name, key in bot._api_keys.items() if same_key(given, key)), None)
                if caller is None:
                    return web.json_response({"error": "forbidden"}, status=403)
                if not request.path.startswith(INTEGRATION_PATHS):
                    return web.json_response({"error": "key_scope"}, status=403)
                path_source = request.match_info.get("source")
                if path_source is not None and path_source != caller:
                    return web.json_response({"error": "wrong_source"}, status=403)
                request["caller"] = caller
        return await handler(request)

    def may_act_for(request: "web.Request", source: str) -> bool:
        """Whether the request's key may act for `source`."""
        return request.get("caller") is None or request["caller"] == source

    def wrong_source() -> "web.Response":
        return web.json_response({"error": "wrong_source"}, status=403)

    def shown(bug: Dict[str, Any]) -> Dict[str, Any]:
        return bug_to_api_dict(bug, bot.bug_link(bug))

    async def health(request: "web.Request") -> "web.Response":
        """For a container health check: no key, no details. Once the bot
        has connected it stays "ok" through Discord's own reconnects."""
        ready = bot.is_ready() or (bot._was_ready and not bot.is_closed())
        return web.json_response({"status": "ok" if ready else "starting"}, status=200 if ready else 503)

    async def api_status(request: "web.Request") -> "web.Response":
        return web.json_response(bot.status_report())

    async def api_list_bugs(request: "web.Request") -> "web.Response":
        statuses = [s.strip() for s in request.query.get("status", "").split(",") if s.strip()]
        if any(s not in BUG_STATUSES for s in statuses):
            return web.json_response({"error": f"status must be among {', '.join(BUG_STATUSES)}"}, status=400)
        try:
            limit, offset = page_of(request.query)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        where = f"WHERE status IN ({', '.join('?' * len(statuses))})" if statuses else ""
        conn = get_connection()
        try:
            total = conn.execute(f"SELECT COUNT(*) FROM bugs {where}", statuses).fetchone()[0]
            rows = conn.execute(
                f"SELECT * FROM bugs {where} ORDER BY created_at ASC LIMIT ? OFFSET ?",
                [*statuses, -1 if limit is None else limit, offset],
            ).fetchall()
        finally:
            conn.close()
        return web.json_response({"bugs": [shown(dict(row)) for row in rows], "total": total})

    async def api_create_bug(request: "web.Request") -> "web.Response":
        """A report filed by a service: it gets a card like any other."""
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"error": "invalid_json"}, status=400)
        if not isinstance(payload, dict):
            return web.json_response({"error": "expected_json_object"}, status=400)
        title = str(payload.get("title") or "").strip()
        description = str(payload.get("description") or "").strip()
        reporter = str(payload.get("reporter") or "").strip() or "A service"
        topic = str(payload.get("topic") or "").strip() or None
        if not title or len(title) > 200 or not description or len(description) > 4000 or len(reporter) > 100:
            return web.json_response(
                {"error": "title (up to 200 characters) and description (up to 4000) are required"}, status=400)
        if topic is not None and topic not in bot._topics:
            return web.json_response({"error": f"topic must be among {', '.join(bot._topics)}"}, status=400)
        bug = await bot._post_new_bug(bot.home_guild(), source="api", reporter_discord_id=None,
                                      reporter_label=reporter, title=title, description=description, topic=topic)
        if bug is None:
            return web.json_response({"error": "bug_channel_unavailable"}, status=503)
        return web.json_response(shown(bug), status=201)

    async def api_docs(request: "web.Request") -> "web.Response":
        try:
            document = load_openapi_document(bot._seerr_webhook_path)
        except (OSError, ValueError, KeyError) as exc:
            print(f"Could not load the OpenAPI document: {exc}")
            return web.json_response({"error": "openapi_document_unavailable"}, status=500)
        return web.Response(text=swagger_ui_html(document), content_type="text/html")

    async def api_openapi(request: "web.Request") -> "web.Response":
        try:
            document = load_openapi_document(bot._seerr_webhook_path)
        except (OSError, ValueError, KeyError) as exc:
            print(f"Could not load the OpenAPI document: {exc}")
            return web.json_response({"error": "openapi_document_unavailable"}, status=500)
        return web.json_response(document)

    async def api_get_bug(request: "web.Request") -> "web.Response":
        bug = get_bug(request.match_info["bug_id"])
        if not bug:
            return web.json_response({"error": "not_found"}, status=404)
        return web.json_response(shown(bug))

    async def api_list_bundle(request: "web.Request") -> "web.Response":
        bug_id = request.match_info["bug_id"]
        bug = get_bug(bug_id)
        if not bug:
            return web.json_response({"error": "not_found"}, status=404)
        bundle = bundles_dir(bug_id)
        if not bundle.exists():
            return web.json_response({"files": []})
        files = [{"name": p.name, "size": p.stat().st_size} for p in sorted(bundle.iterdir()) if p.is_file()]
        return web.json_response({"files": files})

    async def api_get_bundle_file(request: "web.Request") -> "web.Response":
        bug_id = request.match_info["bug_id"]
        filename = request.match_info["filename"]
        if "/" in filename or "\\" in filename or ".." in filename:
            return web.json_response({"error": "invalid_filename"}, status=400)
        bug = get_bug(bug_id)
        if not bug:
            return web.json_response({"error": "not_found"}, status=404)
        file_path = bundles_dir(bug_id) / filename
        if not file_path.is_file():
            return web.json_response({"error": "not_found"}, status=404)
        try:
            content = file_path.read_text(errors="replace")
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=500)
        return web.Response(text=content, content_type="text/plain")

    async def api_mark_fixed(request: "web.Request") -> "web.Response":
        bug_id = request.match_info["bug_id"]
        bug = get_bug(bug_id)
        if not bug:
            return web.json_response({"error": "not_found"}, status=404)
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        description = str((payload or {}).get("description") or "").strip() or None
        return web.json_response(shown(await bot._close_bug(bug, "fixed", description)))

    async def api_resolve_bug(request: "web.Request") -> "web.Response":
        """Close a bug without a fix; body {"reason": "..."} is optional."""
        bug = get_bug(request.match_info["bug_id"])
        if not bug:
            return web.json_response({"error": "not_found"}, status=404)
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        reason = str(payload.get("reason") or "").strip() or None
        return web.json_response(shown(await bot._close_bug(bug, "resolved", reason)))

    async def api_reopen(request: "web.Request") -> "web.Response":
        bug_id = request.match_info["bug_id"]
        bug = get_bug(bug_id)
        if not bug:
            return web.json_response({"error": "not_found"}, status=404)
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        reason = str((payload or {}).get("reason") or "").strip() or None
        await bot._reopen_bug(bug, reason=reason)
        return web.json_response(shown(get_bug(bug_id)))

    async def api_edit(request: "web.Request") -> "web.Response":
        """Change a bug's title, description or both."""
        bug_id = request.match_info["bug_id"]
        if not get_bug(bug_id):
            return web.json_response({"error": "not_found"}, status=404)
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"error": "invalid_json"}, status=400)
        if not isinstance(payload, dict):
            return web.json_response({"error": "expected_json_object"}, status=400)
        fields = {name: str(payload[name]).strip() for name in ("title", "description")
                  if isinstance(payload.get(name), str) and payload[name].strip()}
        if not fields or len(fields.get("title", "")) > 200 or len(fields.get("description", "")) > 4000:
            return web.json_response(
                {"error": "give a title (up to 200 characters), a description (up to 4000), or both"}, status=400)
        update_bug_fields(bug_id, **fields)
        await bot._refresh_embed(bug_id)
        return web.json_response(shown(get_bug(bug_id)))

    async def api_remove(request: "web.Request") -> "web.Response":
        bug_id = request.match_info["bug_id"]
        bug = get_bug(bug_id)
        if not bug:
            return web.json_response({"error": "not_found"}, status=404)
        await bot._remove_bug(bug)
        return web.json_response({"status": "removed"})

    async def api_notify(request: "web.Request") -> "web.Response":
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"error": "invalid_json"}, status=400)
        if not isinstance(payload, dict):
            return web.json_response({"error": "expected_json_object"}, status=400)
        text = str((payload or {}).get("message") or "").strip()
        if not text:
            return web.json_response({"error": "message is required"}, status=400)
        # Optional "source" labels the sending service; without it the message is from the local AI.
        source = str((payload or {}).get("source") or "").strip()
        if not may_act_for(request, source):
            return wrong_source()
        notification_id = str((payload or {}).get("notification_id") or "").strip()
        try:
            reminder_ttl = notification_reminder_ttl(payload)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        transient = reminder_ttl is not None
        if notification_id and (
            not source or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", notification_id)
        ):
            return web.json_response(
                {"error": "notification_id requires a source and a valid identifier"},
                status=400,
            )
        # Every notification is tracked so the admin can `!bug dismiss` it;
        # callers that never resolve their own get a one-off id.
        explicit_id = bool(notification_id)
        store_source = source or "local-ai"
        if not notification_id:
            notification_id = f"auto-{uuid.uuid4().hex[:12]}"
        if explicit_id:
            conn = get_connection()
            try:
                row = conn.execute(
                    "SELECT status, message_ids FROM integration_notifications "
                    "WHERE source = ? AND notification_id = ?",
                    (store_source, notification_id),
                ).fetchone()
                if (row and row["status"] == "active"
                        and json.loads(row["message_ids"] or "[]")):
                    return web.json_response({
                        "status": "sent", "notification_id": notification_id,
                    })
            finally:
                conn.close()
        conn = get_connection()
        try:
            conn.execute(
                """
                INSERT INTO integration_notifications
                    (source, notification_id, status, created_at)
                VALUES (?, ?, 'active', ?)
                ON CONFLICT(source, notification_id) DO UPDATE SET
                    message_ids = '[]', status = 'active',
                    created_at = excluded.created_at, resolved_at = NULL
                """,
                (store_source, notification_id, utcnow_iso()),
            )
            conn.commit()
        finally:
            conn.close()
        label = f"🛠️ **{source}:**" if source else "🤖 **Local AI:**"
        code = notification_code(store_source, notification_id)
        dismiss = f"\n\n🧹 Dismiss removes this message (or send `!bug dismiss {code}`)."
        dm_messages = await bot._dm_admin_all(f"{label} {text}{dismiss}", build_dismiss_view(code))
        if not dm_messages:
            return web.json_response({"error": "failed_to_send"}, status=502)
        message_ids = [str(message.id) for message in dm_messages]
        if transient:
            expires_at = (datetime.datetime.now(datetime.timezone.utc) + reminder_ttl).isoformat()
            for message_id in message_ids:
                add_dm_reminder(message_id, expires_at)
        conn = get_connection()
        try:
            conn.execute(
                """
                UPDATE integration_notifications SET message_ids = ?
                WHERE source = ? AND notification_id = ? AND status = 'active'
                """,
                (json.dumps(message_ids), store_source, notification_id),
            )
            conn.commit()
        finally:
            conn.close()
        result = {"status": "sent", "message_id": message_ids[0]}
        if explicit_id:
            result["notification_id"] = notification_id
        return web.json_response(result)

    async def api_resolve_notification(request: "web.Request") -> "web.Response":
        source = request.match_info["source"]
        notification_id = request.match_info["notification_id"]
        conn = get_connection()
        try:
            row = conn.execute(
                "SELECT status, message_ids FROM integration_notifications "
                "WHERE source = ? AND notification_id = ?",
                (source, notification_id),
            ).fetchone()
        finally:
            conn.close()
        if not row:
            return web.json_response({
                "status": "resolved", "notification_found": False,
            })
        if row["status"] == "resolved":
            # A service may resolve after every healthy run: once the message
            # is gone there is nothing to delete and nothing to ask Discord.
            return web.json_response({"status": "resolved"})
        if not await bot._delete_admin_dm_messages(row["message_ids"]):
            return web.json_response({"error": "failed_to_delete_notification"}, status=502)
        conn = get_connection()
        try:
            conn.execute(
                """
                UPDATE integration_notifications
                SET status = 'resolved', resolved_at = ?, message_ids = '[]'
                WHERE source = ? AND notification_id = ?
                """,
                (utcnow_iso(), source, notification_id),
            )
            conn.commit()
        finally:
            conn.close()
        return web.json_response({"status": "resolved"})

    async def api_create_integration_review(request: "web.Request") -> "web.Response":
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"error": "invalid_json"}, status=400)
        if not isinstance(payload, dict):
            return web.json_response({"error": "expected_json_object"}, status=400)

        source = str(payload.get("source") or "").strip()
        if not may_act_for(request, source):
            return wrong_source()
        review_id = str(payload.get("review_id") or "").strip().upper()
        title = str(payload.get("title") or "").strip()
        summary = str(payload.get("summary") or "").strip()
        details = payload.get("details")
        actions = payload.get("actions")
        if not re.fullmatch(r"[a-z][a-z0-9_-]{1,39}", source):
            return web.json_response({"error": "invalid_source"}, status=400)
        if not re.fullmatch(r"[A-Z0-9][A-Z0-9_-]{2,63}", review_id):
            return web.json_response({"error": "invalid_review_id"}, status=400)
        if not title or len(title) > 300 or not summary or len(summary) > 2000:
            return web.json_response(
                {"error": "title and summary are required and must be within limits"},
                status=400,
            )
        if not isinstance(details, dict) or len(json.dumps(details)) > 100_000:
            return web.json_response(
                {"error": "details must be a JSON object no larger than 100 KB"},
                status=400,
            )
        if not isinstance(actions, list) or not 2 <= len(actions) <= 5:
            return web.json_response(
                {"error": "actions must contain between two and five choices"},
                status=400,
            )
        normalized_actions = []
        for item in actions:
            if not isinstance(item, dict):
                return web.json_response({"error": "each action must be an object"}, status=400)
            command = str(item.get("command") or "").strip().lower()
            description = str(item.get("description") or "").strip()
            if (not re.fullmatch(r"[a-z][a-z0-9_-]{0,23}", command)
                    or command == "help"
                    or not description or len(description) > 300):
                return web.json_response({"error": "invalid action command or description"}, status=400)
            normalized_actions.append({"command": command, "description": description})
        commands = [item["command"] for item in normalized_actions]
        if len(set(commands)) != len(commands):
            return web.json_response({"error": "action commands must be unique"}, status=400)

        conn = get_connection()
        try:
            row = conn.execute(
                "SELECT * FROM integration_reviews WHERE review_id = ?", (review_id,)
            ).fetchone()
            if row:
                if row["source"] != source:
                    return web.json_response({"error": "review_id_conflict"}, status=409)
                if row["status"] != "pending" or row["dm_message_id"]:
                    return web.json_response({"status": row["status"], "review_id": review_id})
            else:
                conn.execute(
                    """
                    INSERT INTO integration_reviews
                        (review_id, source, title, summary, details, actions, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (review_id, source, title, summary, json.dumps(details),
                     json.dumps(normalized_actions), utcnow_iso()),
                )
                conn.commit()
        finally:
            conn.close()

        text = format_integration_review(
            review_id, source, title, summary, details, normalized_actions,
        )
        dm_messages = await bot._dm_admin_all(text, build_review_view(review_id, normalized_actions))
        if not dm_messages:
            return web.json_response({"error": "failed_to_send"}, status=502)

        conn = get_connection()
        try:
            conn.execute(
                "UPDATE integration_reviews SET dm_message_id = ? "
                "WHERE review_id = ? AND status = 'pending'",
                (json.dumps([str(message.id) for message in dm_messages]), review_id),
            )
            conn.commit()
        finally:
            conn.close()
        return web.json_response({
            "status": "pending", "review_id": review_id, "source": source,
        })

    async def api_list_integration_reviews(request: "web.Request") -> "web.Response":
        source = request.query.get("source", "").strip() or (request.get("caller") or "")
        if not may_act_for(request, source):
            return wrong_source()
        status = request.query.get("status", "decided").strip()
        if not re.fullmatch(r"[a-z][a-z0-9_-]{1,39}", source):
            return web.json_response({"error": "valid source is required"}, status=400)
        if status not in ("decided", "completed"):
            return web.json_response({"error": "status must be decided or completed"}, status=400)
        conn = get_connection()
        try:
            rows = conn.execute(
                """
                SELECT review_id, source, title, summary, details, actions, status,
                       decision, decided_by, created_at, decided_at, result
                FROM integration_reviews
                WHERE source = ? AND status = ?
                ORDER BY created_at ASC
                """,
                (source, status),
            ).fetchall()
        finally:
            conn.close()
        reviews = []
        for row in rows:
            item = dict(row)
            item["details"] = json.loads(item["details"])
            item["actions"] = json.loads(item["actions"])
            reviews.append(item)
        return web.json_response({"reviews": reviews})

    async def api_complete_integration_review(request: "web.Request") -> "web.Response":
        review_id = request.match_info["review_id"].upper()
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"error": "invalid_json"}, status=400)
        result = str((payload or {}).get("result") or "").strip()
        if not result:
            return web.json_response({"error": "result is required"}, status=400)
        conn = get_connection()
        try:
            row = conn.execute(
                "SELECT status, dm_message_id, source FROM integration_reviews WHERE review_id = ?",
                (review_id,),
            ).fetchone()
        finally:
            conn.close()
        if not row:
            return web.json_response({"error": "not_found"}, status=404)
        if not may_act_for(request, row["source"]):
            return wrong_source()
        if row["status"] not in ("decided", "completed"):
            return web.json_response({"error": "review_not_decided"}, status=409)
        if not await bot._delete_admin_dm_messages(row["dm_message_id"]):
            return web.json_response({"error": "failed_to_delete_review_dm"}, status=502)
        if row["status"] == "decided":
            conn = get_connection()
            try:
                conn.execute(
                    """
                    UPDATE integration_reviews SET status = 'completed', result = ?
                    WHERE review_id = ? AND status = 'decided'
                    """,
                    (result[:1500], review_id),
                )
                conn.commit()
            finally:
                conn.close()
        return web.json_response({"status": "completed"})

    async def api_withdraw_integration_review(request: "web.Request") -> "web.Response":
        """The sender retracts a review the admin hasn't answered yet
        (e.g. it was raised by an outage, not a real finding): delete its
        DM and close it."""
        review_id = request.match_info["review_id"].upper()
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"error": "invalid_json"}, status=400)
        result = str((payload or {}).get("result") or "").strip()
        if not result:
            return web.json_response({"error": "result is required"}, status=400)
        conn = get_connection()
        try:
            row = conn.execute(
                "SELECT status, dm_message_id, source FROM integration_reviews WHERE review_id = ?",
                (review_id,),
            ).fetchone()
        finally:
            conn.close()
        if not row:
            return web.json_response({"error": "not_found"}, status=404)
        if not may_act_for(request, row["source"]):
            return wrong_source()
        if row["status"] == "completed":
            return web.json_response({"status": "completed"})
        if row["status"] != "pending":
            return web.json_response({"error": "review_already_decided"}, status=409)
        if not await bot._delete_admin_dm_messages(row["dm_message_id"]):
            return web.json_response({"error": "failed_to_delete_review_dm"}, status=502)
        conn = get_connection()
        try:
            conn.execute(
                "UPDATE integration_reviews SET status = 'completed', result = ? "
                "WHERE review_id = ? AND status = 'pending'",
                (result[:1500], review_id),
            )
            conn.commit()
        finally:
            conn.close()
        return web.json_response({"status": "completed"})

    # --- Issues: an integration reports what it could not fix; the local
    # AI tries first, the administrator is messaged when it can't
    # (issues.py). The integration applies a fix and reports the outcome.

    async def api_report_issue(request: "web.Request") -> "web.Response":
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"error": "invalid_json"}, status=400)
        try:
            report = issues.validate_report(payload)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        if not may_act_for(request, report["source"]):
            return wrong_source()
        conn = get_connection()
        try:
            issue = issues.save_report(conn, report)
        finally:
            conn.close()
        bot._issue_wakeup.set()
        return web.json_response({
            "status": issue["status"], "code": issue["code"],
            "source": issue["source"], "issue_id": issue["issue_id"], "task": issue["task_id"],
        })

    async def api_report_batch(request: "web.Request") -> "web.Response":
        """Everything an integration has to report, as one task: the
        administrator hears about it once, when all of it is settled."""
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"error": "invalid_json"}, status=400)
        if not isinstance(payload, dict):
            return web.json_response({"error": "expected_json_object"}, status=400)
        source = str(payload.get("source") or "").strip()
        if not issues.SOURCE_PATTERN.fullmatch(source):
            return web.json_response({"error": "invalid source"}, status=400)
        if not may_act_for(request, source):
            return wrong_source()
        items = payload.get("issues")
        if not isinstance(items, list) or not 0 < len(items) <= issues.MAX_BATCH:
            return web.json_response(
                {"error": f"issues must be a list of 1 to {issues.MAX_BATCH} issues"}, status=400)
        reports = []
        for index, item in enumerate(items):
            if isinstance(item, dict):
                item = {**item, "source": item.get("source") or source}
            try:
                report = issues.validate_report(item)
            except ValueError as exc:
                return web.json_response({"error": f"issues[{index}]: {exc}"}, status=400)
            if report["source"] != source:
                return web.json_response({"error": f"issues[{index}]: source must be {source}"}, status=400)
            reports.append(report)
        conn = get_connection()
        try:
            saved = issues.save_batch(conn, source, reports)
        finally:
            conn.close()
        bot._issue_wakeup.set()
        return web.json_response({
            "source": source,
            "issues": [{"issue_id": i["issue_id"], "code": i["code"], "status": i["status"],
                        "task": i["task_id"]} for i in saved],
        })

    async def api_list_issues(request: "web.Request") -> "web.Response":
        source = request.query.get("source", "").strip() or (request.get("caller") or "")
        if source and not issues.SOURCE_PATTERN.fullmatch(source):
            return web.json_response({"error": "invalid source"}, status=400)
        if not may_act_for(request, source):
            return wrong_source()
        try:
            limit, offset = page_of(request.query)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        statuses = [s.strip() for s in request.query.get("status", "").split(",") if s.strip()]
        if any(s not in issues.STATUSES for s in statuses):
            return web.json_response(
                {"error": f"status must be among {', '.join(issues.STATUSES)}"}, status=400,
            )
        conn = get_connection()
        try:
            found = issues.listing(conn, source or None, statuses or None)
        finally:
            conn.close()
        page = found[offset:offset + limit] if limit is not None else found[offset:]
        return web.json_response({"issues": [issues.to_api(i) for i in page], "total": len(found)})

    def _issue_of(request: "web.Request") -> Optional[Dict[str, Any]]:
        conn = get_connection()
        try:
            return issues.get(conn, request.match_info["source"], request.match_info["issue_id"])
        finally:
            conn.close()

    async def api_get_issue(request: "web.Request") -> "web.Response":
        issue = _issue_of(request)
        if issue is None:
            return web.json_response({"error": "not_found"}, status=404)
        return web.json_response(issues.to_api(issue))

    async def api_issue_evidence(request: "web.Request") -> "web.Response":
        """Evidence the integration looked up for the administrator's hint
        ({"evidence": {...}}, merged into the report's); the local AI then
        tries again."""
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"error": "invalid_json"}, status=400)
        if not isinstance(payload, dict):
            return web.json_response({"error": "expected_json_object"}, status=400)
        issue = _issue_of(request)
        if issue is None:
            return web.json_response({"error": "not_found"}, status=404)
        if issue["status"] != "waiting_evidence":
            return web.json_response({"error": "issue_not_waiting_for_evidence"}, status=409)
        conn = get_connection()
        try:
            added = issues.add_evidence(conn, issue, payload.get("evidence"))
            issue = issues.get(conn, issue["source"], issue["issue_id"])
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        finally:
            conn.close()
        if not added:
            return web.json_response({"error": "issue_not_waiting_for_evidence"}, status=409)
        print(f"Issue {issue['code']} ({issue['source']}): evidence for the hint added")
        bot._issue_wakeup.set()
        return web.json_response(issues.to_api(issue))

    async def api_issue_result(request: "web.Request") -> "web.Response":
        """The integration applied a fix (outcome "fixed") or could not
        (outcome "failed", with why). A failed answer of the local AI goes
        back to it while it has tries left; otherwise the issue needs a
        person, which the task's message says."""
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"error": "invalid_json"}, status=400)
        if not isinstance(payload, dict):
            return web.json_response({"error": "expected_json_object"}, status=400)
        outcome = str(payload.get("outcome") or "").strip()
        detail = str(payload.get("detail") or "").strip()[:1000]
        if outcome not in ("fixed", "failed"):
            return web.json_response({"error": "outcome must be fixed or failed"}, status=400)
        if outcome == "failed" and not detail:
            return web.json_response({"error": "detail is required for a failed fix"}, status=400)
        issue = _issue_of(request)
        if issue is None:
            return web.json_response({"error": "not_found"}, status=404)
        if outcome == "fixed" and issue["status"] == "fixed":
            return web.json_response(issues.to_api(issue))
        if issue["status"] != "fix_ready":
            return web.json_response({"error": "issue_not_ready"}, status=409)
        source = issue["source"]
        if outcome == "fixed":
            history = issue["history"] + [issues.history_entry(source, "fixed", detail)]
            bot._set_issue(issue, ("fix_ready",), status="fixed", history=history,
                            result=detail or "fixed", closed_at=utcnow_iso())
            print(f"Issue {issue['code']} ({source}): fixed")
        else:
            history = issue["history"] + [issues.history_entry(
                source, "fix_failed", detail, values=issue["solution"])]
            retry_ai = (issue["proposed_by"] == "local-ai" and bot._issue_ai
                        and issue["ai_tries"] < bot._issue_ai_tries)
            bot._set_issue(issue, ("fix_ready",), status="waiting_ai" if retry_ai else "needs_person",
                            history=history, solution=None, proposed_by=None)
            print(f"Issue {issue['code']} ({source}): the fix could not be applied: {detail}")
        bot._issue_wakeup.set()
        return web.json_response(issues.to_api(_issue_of(request)))

    async def api_resolve_issue(request: "web.Request") -> "web.Response":
        """The integration no longer has the problem (it went away, or was
        fixed another way): the issue is closed and its task's message
        updated."""
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        detail = str((payload or {}).get("detail") or "").strip()[:1000] if isinstance(payload, dict) else ""
        issue = _issue_of(request)
        if issue is None:
            return web.json_response({"status": "closed", "issue_found": False})
        if issue["status"] not in issues.ACTIVE:
            return web.json_response(issues.to_api(issue))
        history = issue["history"] + [issues.history_entry(issue["source"], "closed", detail)]
        bot._set_issue(issue, issues.ACTIVE, status="closed", history=history, tell_outcome=0,
                        result=detail or f"closed by {issue['source']}", closed_at=utcnow_iso())
        bot._issue_wakeup.set()
        return web.json_response(issues.to_api(_issue_of(request)))

    # Large enough for a full batch of issues, each with its evidence.
    app = web.Application(middlewares=[error_middleware, api_auth_middleware],
                          client_max_size=12 * 1024 * 1024)
    app.router.add_get("/health", health)
    app.router.add_get("/api/status", api_status)
    app.router.add_post("/api/bugs", api_create_bug)
    app.router.add_patch("/api/bugs/{bug_id}", api_edit)
    app.router.add_post(bot._seerr_webhook_path, seerr_handle)
    app.router.add_get("/api/docs", api_docs)
    app.router.add_get("/api/openapi.json", api_openapi)
    app.router.add_get("/api/bugs", api_list_bugs)
    app.router.add_get("/api/bugs/{bug_id}", api_get_bug)
    app.router.add_get("/api/bugs/{bug_id}/bundle", api_list_bundle)
    app.router.add_get("/api/bugs/{bug_id}/bundle/{filename}", api_get_bundle_file)
    app.router.add_post("/api/bugs/{bug_id}/fixed", api_mark_fixed)
    app.router.add_post("/api/bugs/{bug_id}/resolve", api_resolve_bug)
    app.router.add_post("/api/bugs/{bug_id}/reopen", api_reopen)
    app.router.add_post("/api/bugs/{bug_id}/edit", api_edit)
    app.router.add_delete("/api/bugs/{bug_id}", api_remove)
    app.router.add_post("/api/notify", api_notify)
    app.router.add_post(
        "/api/notify/{source}/{notification_id}/resolve", api_resolve_notification,
    )
    app.router.add_post("/api/reviews", api_create_integration_review)
    app.router.add_get("/api/reviews", api_list_integration_reviews)
    app.router.add_post(
        "/api/reviews/{review_id}/complete", api_complete_integration_review,
    )
    app.router.add_post(
        "/api/reviews/{review_id}/withdraw", api_withdraw_integration_review,
    )
    app.router.add_post("/api/issues", api_report_issue)
    app.router.add_post("/api/issues/batch", api_report_batch)
    app.router.add_get("/api/issues", api_list_issues)
    app.router.add_get("/api/issues/{source}/{issue_id}", api_get_issue)
    app.router.add_post("/api/issues/{source}/{issue_id}/result", api_issue_result)
    app.router.add_post("/api/issues/{source}/{issue_id}/evidence", api_issue_evidence)
    app.router.add_post("/api/issues/{source}/{issue_id}/resolve", api_resolve_issue)
    return app
