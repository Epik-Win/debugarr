"""The Discord client: reports, closing bugs, admin DMs and slash commands."""
from __future__ import annotations

import asyncio
import datetime
import time
import json
import os
from typing import Any, Dict, List, Optional

import discord
from discord.ext import commands

from . import __version__, ai
from .admin import AdminMixin
from .api import bug_event_data, build_app, parse_api_keys
from .api_docs import DEFAULT_SEERR_WEBHOOK_PATH
from .board import BoardMixin
from .diagnostics import (
    capture_container_logs, capture_plex_data, container_messages, containers_in_reply, log_excerpt,
    triage_from_reply, triage_messages, triage_text, trim_excerpts,
)
from .events import EventSender
from .issue_work import IssueWorkMixin
from .seerr import update_seerr_issue_status
from .store import add_dm_reminder, bundles_dir, get_connection, delete_bug, get_bug, insert_bug, list_open_bugs_ordered, list_recent_closed_bugs, new_bug_id, parse_report_topics, pop_expired_dm_reminders, toggle_vote, update_bug_fields
from .telegram import TelegramMixin, parse_chat_ids
from .ui import ADMIN_ITEMS, BugReportModal, VoteButton, bug_choices, build_admin_bug_view, build_bug_embed, build_bug_view
from .util import clip, parse_iso, split_message, utcnow_iso


class DebugarrClient(TelegramMixin, AdminMixin, IssueWorkMixin, BoardMixin, commands.Bot):

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        intents = kwargs.pop("intents", discord.Intents.default())
        super().__init__(command_prefix="!", intents=intents, **kwargs)

        self._main_channel_ref = os.getenv("DISCORD_MAIN_CHANNEL", "bug-reports").strip()
        self._admin_user_id = os.getenv("DISCORD_ADMIN_USER_ID", "").strip()
        self._telegram_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        self._telegram_admin_chat_ids = parse_chat_ids(os.getenv("TELEGRAM_ADMIN_CHAT_IDS", ""))
        configured_chat_ids = os.getenv("TELEGRAM_ALLOWED_CHAT_IDS")
        self._telegram_allowed_chat_ids = parse_chat_ids(
            configured_chat_ids if configured_chat_ids is not None
            else os.getenv("TELEGRAM_ADMIN_CHAT_IDS", "")
        )
        self._telegram_offset = 0

        self._local_ai_base = os.getenv("LOCAL_AI_BASE", "").strip()
        self._local_ai_model = os.getenv("LOCAL_AI_MODEL", "").strip()
        self._local_ai_retry_interval = int(os.getenv("LOCAL_AI_RETRY_INTERVAL_SECONDS", "15"))
        self._local_ai_max_wait = int(os.getenv("LOCAL_AI_MAX_WAIT_SECONDS", "7200"))
        self._known_containers = [
            c.strip() for c in os.getenv("KNOWN_CONTAINERS", "").split(",") if c.strip()
        ]
        self._log_window_minutes = int(os.getenv("LOG_CAPTURE_WINDOW_MINUTES", "30"))
        self._topics = parse_report_topics(os.getenv("REPORT_TOPICS", ""))
        self._reporter_updates = os.getenv("REPORTER_UPDATES", "true").strip().lower() not in ("0", "false", "no", "off")
        # Showing log lines to the AI is a choice: they leave for wherever LOCAL_AI_BASE points.
        self._log_triage = os.getenv("AI_LOG_TRIAGE", "false").strip().lower() in ("1", "true", "yes", "on")

        self._plex_url = os.getenv("PLEX_URL", "").strip()
        self._plex_token = os.getenv("PLEX_TOKEN", "").strip()

        self._seerr_webhook_path = os.getenv("SEERR_WEBHOOK_PATH", DEFAULT_SEERR_WEBHOOK_PATH).strip()
        self._http_port = int(os.getenv("HTTP_PORT") or os.getenv("SEERR_WEBHOOK_PORT") or "8095")
        self._http_host = os.getenv("HTTP_HOST", "0.0.0.0").strip()
        self._seerr_webhook_secret = os.getenv("SEERR_WEBHOOK_SECRET", "").strip()
        self._api_secret = os.getenv("API_SECRET", "").strip()
        self._api_keys = parse_api_keys(os.getenv("API_KEYS", ""))
        self._events = EventSender(os.getenv("EVENT_WEBHOOK_URL", "").strip(),
                                   os.getenv("EVENT_WEBHOOK_SECRET", "").strip())

        self._seerr_url = os.getenv("SEERR_URL", "").strip().rstrip("/")
        self._seerr_api_key = os.getenv("SEERR_API_KEY", "").strip()

        self._bottom_check_interval = int(os.getenv("BUG_BOTTOM_CHECK_INTERVAL_SECONDS", "300"))
        self._bottom_grace = datetime.timedelta(hours=24)
        self._intro_pin_warned = False
        self._topic_warned = False
        self._was_ready = False
        self._admin_user: Optional[discord.User] = None

        # The local AI is used only when both its address and model are set:
        # without it, diagnostics skip the container choice and issues go
        # straight to the administrator.
        self._issue_ai = bool(self._local_ai_base and self._local_ai_model)
        self._issue_interval = int(os.getenv("ISSUE_CHECK_INTERVAL_SECONDS", "30"))
        self._issue_ai_tries = max(1, int(os.getenv("ISSUE_AI_ATTEMPTS", "2")))
        self._issue_ai_timeout = int(os.getenv("ISSUE_AI_TIMEOUT_SECONDS", "180"))
        self._issue_keep_days = int(os.getenv("ISSUE_KEEP_DAYS", "90"))
        # Reports a source sends one by one are one task until it goes quiet
        # this long; an integration's fix gets this long before the task's
        # message goes out without its outcome.
        self._issue_gather = int(os.getenv("ISSUE_GATHER_SECONDS", "300"))
        self._issue_apply_wait = int(os.getenv("ISSUE_APPLY_WAIT_SECONDS", "7200"))
        # How long an integration has to look up evidence for a hint.
        self._issue_evidence_wait = int(os.getenv("ISSUE_EVIDENCE_WAIT_SECONDS", "1800"))
        self._issue_wakeup = asyncio.Event()
        self._ai_waiting = False

    def _is_admin(self, interaction: discord.Interaction) -> bool:
        if interaction.guild is None:
            return False
        if self._is_admin_author(interaction.user):
            return True
        if interaction.user.id == interaction.guild.owner_id:
            return True
        perms = getattr(interaction.user, "guild_permissions", None)
        return bool(perms and perms.administrator)

    def _is_admin_author(self, author: Any) -> bool:
        """The administrator is known by Discord user ID only: names can change."""
        return bool(self._admin_user_id) and str(author.id) == self._admin_user_id

    def _ai_reached(self, reachable: bool, why: str = "") -> None:
        """One "is the local AI up" state for everything that asks it,
        logged when it changes. Nobody is messaged about an outage."""
        if not reachable and not self._ai_waiting:
            print(f"Local AI unreachable ({why}); work that needs it waits")
        elif reachable and self._ai_waiting:
            print("Local AI reachable again")
        self._ai_waiting = not reachable

    async def _ask_ai(self, messages: List[Dict[str, str]], max_tokens: int) -> Optional[str]:
        """The local AI's reply. An AI that can't be reached is asked again
        every LOCAL_AI_RETRY_INTERVAL_SECONDS for up to
        LOCAL_AI_MAX_WAIT_SECONDS; None when it stays away. An AI that is
        there but takes longer than ISSUE_AI_TIMEOUT_SECONDS is asked once
        more, then left alone: the same question would only time out again."""
        deadline = time.monotonic() + self._local_ai_max_wait
        timeouts = 0
        while True:
            reachable, text = await asyncio.to_thread(
                ai.chat, self._local_ai_base, self._local_ai_model,
                os.getenv("LOCAL_AI_API_KEY", "").strip(), messages, max_tokens, self._issue_ai_timeout,
            )
            if not reachable and "Timeout" in text:
                timeouts += 1
                if timeouts >= 2:
                    print(f"Local AI took longer than {self._issue_ai_timeout}s twice; this question is dropped")
                    return None
            else:
                self._ai_reached(reachable, text)
            if reachable:
                return text
            if time.monotonic() >= deadline:
                return None
            await asyncio.sleep(self._local_ai_retry_interval)

    NEEDED_PERMISSIONS = {
        "view_channel": "View Channel", "send_messages": "Send Messages", "embed_links": "Embed Links",
        "read_message_history": "Read Message History", "manage_messages": "Manage Messages",
        "pin_messages": "Pin Messages",
    }

    def startup_report(self) -> List[str]:
        """What is switched on, and what is missing, in a few lines for the log."""
        report = self.status_report()
        on = [name for name, value in report["features"].items() if value and name != "local_ai_reachable"]
        lines = [f"Debugarr {report['version']} is connected; on: {', '.join(on) or 'bug reports only'}"]
        channel = self._resolve_main_channel(self.home_guild())
        if channel is None:
            lines.append(f"Debugarr: the bug channel '{self._main_channel_ref}' was not found; "
                         "set DISCORD_MAIN_CHANNEL to its name or ID")
        else:
            granted = channel.permissions_for(channel.guild.me)
            missing = [label for name, label in self.NEEDED_PERMISSIONS.items() if not getattr(granted, name, True)]
            if missing:
                lines.append(f"Debugarr: missing in #{channel.name}: {', '.join(missing)}")
        if not self._api_secret and not self._api_keys:
            lines.append("Debugarr: the HTTP API is off (set API_SECRET to use it)")
        if not self._seerr_webhook_secret:
            lines.append("Debugarr: the Seerr webhook is off (set SEERR_WEBHOOK_SECRET to use it)")
        return lines

    def home_guild(self) -> Optional[discord.Guild]:
        """The server the bug board is in: DISCORD_GUILD_ID, else the only one."""
        guild_id = os.getenv("DISCORD_GUILD_ID", "").strip()
        if guild_id.isdigit():
            return self.get_guild(int(guild_id))
        return self.guilds[0] if self.guilds else None

    def status_report(self) -> Dict[str, Any]:
        """What is connected and switched on, and how much is waiting."""
        guild = self.home_guild() if self.is_ready() else None
        conn = get_connection()
        try:
            open_bugs = conn.execute("SELECT COUNT(*) FROM bugs WHERE status = 'open'").fetchone()[0]
            waiting = dict(conn.execute(
                "SELECT status, COUNT(*) FROM issues WHERE status IN ('waiting_ai', 'fix_ready', 'needs_person', "
                "'waiting_evidence') GROUP BY status").fetchall())
        finally:
            conn.close()
        return {
            "version": __version__,
            "discord": {"connected": self.is_ready(), "server_found": guild is not None,
                        "bug_channel_found": self._resolve_main_channel(guild) is not None},
            "features": {
                "local_ai": self._issue_ai, "local_ai_reachable": self._issue_ai and not self._ai_waiting,
                "seerr_webhook": bool(self._seerr_webhook_secret),
                "seerr_sync": bool(self._seerr_url and self._seerr_api_key),
                "plex_diagnostics": bool(self._plex_url and self._plex_token),
                "container_logs": bool(self._known_containers or any(self._topics.values())),
                "telegram": bool(self._telegram_token), "reporter_updates": self._reporter_updates,
                "event_webhook": self._events.enabled,
            },
            "open_bugs": open_bugs,
            "issues": {status: waiting.get(status, 0)
                       for status in ("waiting_ai", "waiting_evidence", "fix_ready", "needs_person")},
        }

    def _resolve_main_channel(self, guild: Optional[discord.Guild]) -> Optional[discord.TextChannel]:
        if guild is None:
            return None
        ref = self._main_channel_ref
        for ch in guild.text_channels:
            if str(ch.id) == ref or ch.name == ref or ch.name.replace("-", "_") == ref.replace("-", "_"):
                return ch
        return None

    async def _resolve_admin_user(self) -> Optional[discord.User]:
        if not self._admin_user_id:
            print("Debugarr: no DISCORD_ADMIN_USER_ID configured; skipping admin DM")
            return None
        if self._admin_user is not None:
            return self._admin_user
        try:
            # Looked up once: every DM after that needs no extra request to Discord.
            self._admin_user = (self.get_user(int(self._admin_user_id))
                                or await self.fetch_user(int(self._admin_user_id)))
        except Exception as exc:
            print(f"Could not fetch admin user by id: {exc}")
            return None
        return self._admin_user

    async def _dm_admin(self, text: str, view: Optional[discord.ui.View] = None) -> Optional[discord.Message]:
        """Send a DM and return its first message."""
        messages = await self._dm_admin_all(text, view)
        return messages[0] if messages else None

    async def _dm_admin_all(self, text: str, view: Optional[discord.ui.View] = None) -> List[discord.Message]:
        """Send a possibly multi-message DM and return every sent message;
        `view` (buttons) goes under the last part."""
        await self._telegram_notify_admins(text)
        user = await self._resolve_admin_user()
        if user is None:
            return []

        sent_messages: List[discord.Message] = []
        try:
            dm_channel = user.dm_channel or await user.create_dm()
            parts = split_message(text)
            for index, part in enumerate(parts):
                extra = {"view": view} if view is not None and index == len(parts) - 1 else {}
                sent_messages.append(await dm_channel.send(part, suppress_embeds=True, **extra))
        except Exception as exc:
            print(f"Failed to DM admin: {exc}")
            for sent in sent_messages:
                try:
                    await sent.delete()
                except Exception as cleanup_exc:
                    print(f"Failed to remove partial admin DM after send failure: {cleanup_exc}")
            return []
        return sent_messages

    async def _delete_admin_dm_messages(self, stored_ids: Optional[str]) -> bool:
        if not stored_ids:
            return True
        try:
            decoded = json.loads(stored_ids)
            message_ids = decoded if isinstance(decoded, list) else [decoded]
        except (json.JSONDecodeError, TypeError):
            message_ids = [stored_ids]
        if not message_ids:
            return True
        user = await self._resolve_admin_user()
        if user is None:
            return False
        try:
            dm_channel = user.dm_channel or await user.create_dm()
        except Exception as exc:
            print(f"Failed to open admin DM to clean up resolved review: {exc}")
            return False

        success = True
        for message_id in message_ids:
            try:
                message = await dm_channel.fetch_message(int(message_id))
                await message.delete()
            except discord.NotFound:
                continue
            except Exception as exc:
                print(f"Failed to delete resolved review DM {message_id}: {exc}")
                success = False
        return success

    DM_REMINDER_TTL = datetime.timedelta(days=1)

    DM_HELP_HINT = "\n\n💡 Use the buttons below, or send `!bug help` for the text commands."

    async def _send_temporary(self, destination: Any, text: str) -> Optional[discord.Message]:
        """The admin DM shows only what still needs attention: a bug's DM is
        deleted once it is fixed or removed, integration notifications when
        their service resolves them, and replies to commands (confirmations,
        the `!bug help` reference) are transient - sent through here and
        auto-deleted after DM_REMINDER_TTL by `_cleanup_expired_dm_reminders`.
        """
        try:
            msg = await destination.send(text)
            expires_at = (datetime.datetime.now(datetime.timezone.utc) + self.DM_REMINDER_TTL).isoformat()
            add_dm_reminder(str(msg.id), expires_at)
            return msg
        except Exception as exc:
            print(f"Failed to send temporary message: {exc}")
            return None

    async def _send_temporary_help(self, destination: Any, prefix: str = "") -> Optional[discord.Message]:
        text = f"{prefix}\n\n{self.BUG_COMMAND_USAGE}" if prefix else self.BUG_COMMAND_USAGE
        return await self._send_temporary(destination, text)

    async def _retire_bug_dm(self, bug: Dict[str, Any]) -> None:
        """Delete a bug's admin DM notification once it no longer needs attention."""
        if bug.get("admin_dm_message_id") and await self._delete_admin_dm_messages(bug["admin_dm_message_id"]):
            update_bug_fields(bug["id"], admin_dm_message_id=None)

    async def _cleanup_expired_dm_reminders(self) -> None:
        expired_ids = pop_expired_dm_reminders(utcnow_iso())
        if not expired_ids:
            return
        user = await self._resolve_admin_user()
        if user is None:
            return
        try:
            dm_channel = user.dm_channel or await user.create_dm()
        except Exception as exc:
            print(f"Failed to open admin DM for reminder cleanup: {exc}")
            return
        removed = 0
        for message_id in expired_ids:
            try:
                msg = await dm_channel.fetch_message(int(message_id))
                await msg.delete()
                removed += 1
            except Exception:
                pass
        if removed:
            print(f"Debugarr: removed {removed} expired command reminder(s) from admin DM")

    async def _reconcile_everything(self) -> None:
        """Run after every bug-mutating event (created, status changed,
        edited, removed) as well as on the periodic timer: keeps the
        bug-reports channel showing only currently-tracked (open) or
        recently-fixed bugs. The admin DM is kept tidy separately (see
        `_send_temporary`).
        """
        try:
            await self._scan_and_reconcile_channel()
        except Exception as exc:
            print(f"Channel reconciliation failed: {exc}")

    async def _delete_bug_message(self, bug: Dict[str, Any]) -> None:
        if not bug.get("message_id") or not bug.get("channel_id"):
            return
        try:
            channel = self.get_channel(int(bug["channel_id"])) or await self.fetch_channel(int(bug["channel_id"]))
            message = await channel.fetch_message(int(bug["message_id"]))
            await message.delete()
        except Exception as exc:
            print(f"Failed to delete message for bug {bug['id']}: {exc}")

    async def _sync_seerr_status(self, bug: Dict[str, Any], status: str) -> None:
        seerr_issue_id = bug.get("seerr_issue_id")
        if not seerr_issue_id:
            return
        ok = await asyncio.to_thread(
            update_seerr_issue_status, self._seerr_url, self._seerr_api_key, seerr_issue_id, status,
        )
        if ok:
            print(f"Debugarr: synced bug {bug['id']} status to Seerr issue {seerr_issue_id} ({status})")

    async def _close_bug(self, bug: Dict[str, Any], status: str, note: Optional[str] = None,
                         sync_to_seerr: bool = True) -> Dict[str, Any]:
        """Mark a bug fixed (a fix was made) or resolved (closed without one).
        Every way of closing a bug comes through here: the card turns green
        or grey and stays for FIXED_BUG_RETENTION, the admin's DM about it is
        removed, and a Seerr issue is resolved too."""
        if status not in ("fixed", "resolved"):
            raise ValueError("status must be fixed or resolved")
        was_open = (get_bug(bug["id"]) or bug)["status"] == "open"
        now = utcnow_iso()
        fields: Dict[str, Any] = {"status": status, "fix_description": (note or "").strip() or None,
                                  "reopen_reason": None}
        if status == "fixed":
            fields.update(fixed_at=now, resolved_at=None)
        else:
            fields.update(resolved_at=now, fixed_at=None)
        update_bug_fields(bug["id"], **fields)
        await self._refresh_embed(bug["id"])
        await self._retire_bug_dm(bug)
        if sync_to_seerr:
            asyncio.create_task(self._sync_seerr_status(bug, "resolved"))
        if was_open:
            asyncio.create_task(self._tell_reporter(bug, status, fields["fix_description"]))
        asyncio.create_task(self._reconcile_everything())
        closed = get_bug(bug["id"]) or bug
        self._bug_event(status, closed)
        return closed

    def _bug_event(self, what: str, bug: Dict[str, Any]) -> None:
        """Tell the event webhook: bug.created, .fixed, .resolved, .reopened or .removed."""
        self._events.emit(f"bug.{what}", bug_event_data(bug, self.bug_link(bug)))

    async def _tell_reporter(self, bug: Dict[str, Any], status: str, note: Optional[str]) -> None:
        """A private message to whoever reported the bug (Discord or Telegram)
        once it is fixed or closed. Seerr tells its own users."""
        reporter = str(bug.get("reporter_discord_id") or "")
        if not self._reporter_updates or not reporter or reporter == self._admin_user_id:
            return
        title = clip(bug["title"], 150)
        if status == "fixed":
            text = f"✅ Your report “{title}” was fixed" + (f": {clip(note, 900)}" if note else ".")
            text += " Thanks for reporting it!"
        else:
            text = f"Your report “{title}” was closed without a fix" + (f": {clip(note, 900)}" if note else ".")
            text += " If it still happens, report it again with /report-bug."
        try:
            if reporter.startswith("telegram:"):
                await self._telegram_send(int(reporter.split(":", 1)[1]), text)
            elif reporter.isdigit():
                user = self.get_user(int(reporter)) or await self.fetch_user(int(reporter))
                await user.send(text)
        except Exception as exc:
            print(f"Could not tell the reporter of bug {bug['id']} ({type(exc).__name__})")

    async def _remove_bug(self, bug: Dict[str, Any]) -> None:
        """Delete a bug entirely: its card, the admin's DM and its record."""
        await self._delete_bug_message(bug)
        await self._retire_bug_dm(bug)
        delete_bug(bug["id"])
        self._bug_event("removed", {**bug, "message_id": None})
        asyncio.create_task(self._reconcile_everything())

    def bug_link(self, bug: Dict[str, Any]) -> str:
        """The bug card's jump link, when it has one."""
        if not bug.get("channel_id") or not bug.get("message_id"):
            return ""
        channel = self.get_channel(int(bug["channel_id"]))
        guild_id = getattr(getattr(channel, "guild", None), "id", None) or os.getenv("DISCORD_GUILD_ID", "").strip()
        return self._jump_url(int(guild_id), bug["channel_id"], bug["message_id"]) if guild_id else ""

    async def vote(self, interaction: discord.Interaction, bug_id: str, direction: str) -> None:
        bug = get_bug(bug_id)
        if not bug or bug["status"] != "open":
            await interaction.response.send_message("Voting is closed for this report.", ephemeral=True)
            return
        toggle_vote(bug_id, str(interaction.user.id), direction)
        bug = get_bug(bug_id) or bug
        await interaction.response.edit_message(embed=build_bug_embed(bug), view=build_bug_view(bug))

    async def _reopen_bug(self, bug: Dict[str, Any], reason: Optional[str] = None, sync_to_seerr: bool = True) -> None:
        """Clear fixed-state fields, record the reason, and refresh the bug.

        Sync the reopened status to Seerr unless this call handles a Seerr
        webhook that already changed the issue there.
        """
        update_bug_fields(
            bug["id"], status="open", fix_description=None, fixed_at=None,
            resolved_at=None, reopen_reason=reason,
        )
        await self._refresh_embed(bug["id"])
        await self._reassert_bug_order()
        if sync_to_seerr:
            asyncio.create_task(self._sync_seerr_status(bug, "open"))
        self._bug_event("reopened", get_bug(bug["id"]) or bug)
        asyncio.create_task(self._reconcile_everything())

    async def create_and_post_bug(
        self,
        interaction: discord.Interaction,
        source: str,
        reporter_discord_id: Optional[str],
        reporter_label: str,
        title: str,
        description: str,
        topic: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        return await self._post_new_bug(
            interaction.guild, source=source, reporter_discord_id=reporter_discord_id,
            reporter_label=reporter_label, title=title, description=description, topic=topic,
        )

    async def post_seerr_bug(self, title: str, description: str, media_title: str, reporter_label: str,
                             guild_id: int, seerr_issue_id: str = "") -> Optional[Dict[str, Any]]:
        return await self._post_new_bug(
            self.get_guild(guild_id), source="seerr", reporter_discord_id=None,
            reporter_label=reporter_label, title=title, description=description,
            seerr_issue_id=seerr_issue_id, media_title=media_title,
        )

    async def _post_new_bug(self, guild: Optional[discord.Guild], *, source: str,
                            reporter_discord_id: Optional[str], reporter_label: str, title: str,
                            description: str, seerr_issue_id: str = "",
                            media_title: str = "", topic: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Store a new report, post its card, then collect diagnostics and
        tell the admin in the background. None when the bug channel can't be
        found: nothing is stored and the admin is told instead."""
        channel = self._resolve_main_channel(guild)
        if channel is None:
            print(f"Debugarr: could not find the bug channel '{self._main_channel_ref}'; a {source} report was not posted")
            asyncio.create_task(self._dm_admin(
                f"⚠️ A bug report ({source}) could not be posted: the bug channel "
                f"`{self._main_channel_ref}` was not found.\nTitle: {title}\nBy: {reporter_label}"))
            return None

        bug_id = new_bug_id()
        insert_bug({
            "id": bug_id,
            "source": source,
            "reporter_discord_id": reporter_discord_id,
            "reporter_label": clip(reporter_label, 200) or "—",
            "title": clip(title, 200) or "Untitled report",
            "description": clip(description, 4000) or "No description provided.",
            "created_at": utcnow_iso(),
            "topic": topic if topic in self._topics else None,
        })
        if seerr_issue_id:
            update_bug_fields(bug_id, seerr_issue_id=seerr_issue_id)

        await self._reassert_bug_order(channel)

        asyncio.create_task(self._diagnose(bug_id, media_title if source == "seerr" else None))
        asyncio.create_task(self._notify_admin_new_bug(bug_id, channel.guild.id))
        asyncio.create_task(self._reconcile_everything())
        created = get_bug(bug_id)
        self._bug_event("created", created)
        return created

    async def _diagnose(self, bug_id: str, media_title: Optional[str]) -> None:
        """Collect what can be collected for a new report (Plex data for a
        Seerr issue, container logs otherwise), then have the local AI look."""
        try:
            if media_title is not None:
                await self._collect_seerr_diagnostics(bug_id, media_title)
            else:
                await self._collect_slash_diagnostics(bug_id)
            await self._triage(bug_id)
        except Exception as exc:
            print(f"Diagnostics for bug {bug_id} failed: {type(exc).__name__}: {exc}")

    async def _triage(self, bug_id: str) -> None:
        """What the local AI sees in the collected logs (with AI_LOG_TRIAGE),
        and whether another open report is about the same problem. What holds
        up is stored and added to the administrator's message."""
        bug = get_bug(bug_id)
        if not bug or bug["status"] != "open" or not self._issue_ai:
            return
        excerpts: Dict[str, List[str]] = {}
        if self._log_triage and bundles_dir(bug_id).is_dir():
            for path in sorted(bundles_dir(bug_id).glob("*.log")):
                lines = log_excerpt(path.read_text(errors="replace"))
                if lines:
                    excerpts[path.stem] = lines
            trim_excerpts(excerpts)
        others = [other for other in list_open_bugs_ordered() if other["id"] != bug_id][-20:]
        if not excerpts and not others:
            return
        reply = await self._ask_ai(triage_messages(bug, excerpts, others), 500)
        triage = triage_from_reply(reply or "", excerpts, {other["id"] for other in others})
        if triage is None:
            return
        update_bug_fields(bug_id, triage=json.dumps(triage, ensure_ascii=False))
        await self._refresh_admin_bug_dm(bug_id)

    def _new_bug_text(self, bug: Dict[str, Any]) -> str:
        """The administrator's message about a new report."""
        jump_url = self.bug_link(bug)
        try:
            triage = json.loads(bug.get("triage") or "null")
        except ValueError:
            triage = None
        note = triage_text(triage, {other["id"]: other["title"] for other in list_open_bugs_ordered()})
        return (
            f"🐛 New bug reported ({bug['source']})\n"
            f"ID: `{bug['id']}`\n"
            f"By: {bug['reporter_label']}\n"
            + (f"About: {bug['topic']}\n" if bug.get("topic") else "")
            + f"Title: {bug['title']}\n"
            f"Description: {bug['description']}\n"
            + (f"Link: {jump_url}\n" if jump_url else "")
            + (f"\n{note}\n" if note else "")
            + self.DM_HELP_HINT
        )

    async def _refresh_admin_bug_dm(self, bug_id: str) -> None:
        """Bring the administrator's message about a bug up to date, in place
        (an edit does not notify)."""
        bug = get_bug(bug_id)
        stored = (bug or {}).get("admin_dm_message_id")
        if not stored:
            return
        try:
            decoded = json.loads(stored)
        except ValueError:
            decoded = stored
        ids = [str(i) for i in decoded] if isinstance(decoded, list) else [str(decoded)]
        parts = split_message(self._new_bug_text(bug))
        user = await self._resolve_admin_user()
        if user is None or len(parts) != len(ids):
            return
        try:
            dm_channel = user.dm_channel or await user.create_dm()
            for message_id, part in zip(ids, parts):
                message = await dm_channel.fetch_message(int(message_id))
                if message.content != part:
                    await message.edit(content=part)
        except Exception as exc:
            print(f"Could not update the admin's message about bug {bug_id}: {type(exc).__name__}")

    async def _collect_slash_diagnostics(self, bug_id: str) -> None:
        bug = get_bug(bug_id)
        if not bug:
            return

        topic_containers = self._topics.get(bug.get("topic") or "", [])
        if topic_containers:
            containers = list(topic_containers)
        elif not self._known_containers:
            update_bug_fields(bug_id, diagnostics_status="off")
            await self._refresh_embed(bug_id)
            return
        elif len(self._known_containers) <= 3:
            containers = list(self._known_containers)
        elif not self._issue_ai:
            update_bug_fields(bug_id, diagnostics_status="no_ai")
            await self._refresh_embed(bug_id)
            return
        else:
            reply = await self._ask_ai(container_messages(
                self._known_containers, bug["title"], bug["description"], bug.get("topic") or ""), 150)
            containers = containers_in_reply(reply or "", self._known_containers)

        if not containers:
            update_bug_fields(bug_id, diagnostics_status="no_logs")
            await self._refresh_embed(bug_id)
            return

        reported_at = parse_iso(bug["created_at"])
        bundle = bundles_dir(bug_id)
        captured: List[str] = []
        for container in containers:
            dest = bundle / f"{container}.log"
            ok = await asyncio.to_thread(
                capture_container_logs, container, self._log_window_minutes, dest, reported_at,
            )
            if ok:
                captured.append(container)

        update_bug_fields(
            bug_id,
            container_hint=", ".join(captured) if captured else None,
            bundle_path=str(bundle) if captured else None,
            diagnostics_status="done" if captured else "failed",
        )
        await self._refresh_embed(bug_id)

    async def _collect_seerr_diagnostics(self, bug_id: str, media_title: str) -> None:
        bug = get_bug(bug_id)
        if not bug:
            return
        if not (self._plex_url and self._plex_token):
            update_bug_fields(bug_id, diagnostics_status="off")
            await self._refresh_embed(bug_id)
            return
        bundle = bundles_dir(bug_id)
        dest = bundle / "plex_data.json"
        ok = await asyncio.to_thread(
            capture_plex_data, self._plex_url, self._plex_token, media_title, bug["reporter_label"], dest,
        )
        update_bug_fields(
            bug_id,
            bundle_path=str(bundle) if ok else None,
            diagnostics_status="done" if ok else "failed",
        )
        await self._refresh_embed(bug_id)

    async def _notify_admin_new_bug(self, bug_id: str, guild_id: int) -> None:
        bug = get_bug(bug_id)
        if not bug:
            return

        jump_url = self.bug_link(bug)
        text = self._new_bug_text(bug)
        messages = await self._dm_admin_all(text, build_admin_bug_view(bug, jump_url))
        if messages:
            update_bug_fields(bug_id, admin_dm_message_id=json.dumps([str(m.id) for m in messages]))

    def _http_app(self) -> Any:
        """The HTTP API and the Seerr webhook, as an aiohttp application."""
        return build_app(self)

    async def _start_http_api(self) -> None:
        try:
            from aiohttp import web
        except Exception:
            print("aiohttp not available; HTTP API/Seerr webhook not started")
            return
        runner = web.AppRunner(self._http_app())

        async def _run() -> None:
            try:
                await runner.setup()
                site = web.TCPSite(runner, self._http_host, self._http_port)
                await site.start()
                print(f"HTTP listener started on {self._http_host}:{self._http_port} "
                      f"(API: /api/*, docs: /api/docs, Seerr webhook: {self._seerr_webhook_path})")
            except Exception as exc:
                print(f"Failed to start HTTP API/Seerr webhook listener: {exc}")

        asyncio.create_task(_run())

    async def setup_hook(self) -> None:
        self.add_dynamic_items(VoteButton, *ADMIN_ITEMS)

        def admin_only(command: Any) -> Any:
            """Hidden from members (Manage Server) and only in the server."""
            return discord.app_commands.guild_only()(discord.app_commands.default_permissions(manage_guild=True)(command))

        # The search lists only answer the admin: closed reports are no longer public.
        async def open_bugs(interaction: discord.Interaction, typed: str) -> List[Any]:
            return bug_choices(list_open_bugs_ordered(), typed) if self._is_admin(interaction) else []

        async def closed_bugs(interaction: discord.Interaction, typed: str) -> List[Any]:
            return bug_choices(list_recent_closed_bugs(), typed) if self._is_admin(interaction) else []

        @self.tree.command(name="report-bug", description="Report a bug for the server/media admin to look into")
        @discord.app_commands.describe(about="What the problem is about (helps collect the right logs)")
        @discord.app_commands.choices(about=[discord.app_commands.Choice(name=name, value=name) for name in self._topics])
        async def report_bug(interaction: discord.Interaction,
                             about: Optional[discord.app_commands.Choice[str]] = None) -> None:
            channel = self._resolve_main_channel(interaction.guild)
            if channel is None:
                await interaction.response.send_message(
                    "The bug channel isn't set up right now; please tell the admin.", ephemeral=True)
                return
            if interaction.channel_id != channel.id:
                await interaction.response.send_message(
                    f"Please use /report-bug in {channel.mention}.", ephemeral=True,
                )
                return
            await interaction.response.send_modal(BugReportModal(self, about.value if about else None))

        @self.tree.command(name="fixed-bug", description="[Admin] Mark a bug report fixed")
        @discord.app_commands.describe(
            bug_id="The bug (type to search open reports)",
            note="What was fixed (shown on the bug's card and to the reporter)",
        )
        @discord.app_commands.autocomplete(bug_id=open_bugs)
        @admin_only
        async def fixed_bug(interaction: discord.Interaction, bug_id: str, note: Optional[str] = None) -> None:
            if not self._is_admin(interaction):
                await interaction.response.send_message("Only the admin can close bugs.", ephemeral=True)
                return
            bug = get_bug(bug_id.strip())
            if not bug:
                await interaction.response.send_message(f"No bug found with ID `{bug_id}`.", ephemeral=True)
                return
            await interaction.response.defer(ephemeral=True)
            await self._close_bug(bug, "fixed", note)
            await interaction.followup.send(f"✅ Bug `{bug['id']}` marked fixed.", ephemeral=True)

        @self.tree.command(name="resolve-bug", description="[Admin] Close a bug report without a fix")
        @discord.app_commands.describe(
            bug_id="The bug (type to search open reports)",
            reason="Why it is closed (shown on the bug's card)",
        )
        @discord.app_commands.autocomplete(bug_id=open_bugs)
        @admin_only
        async def resolve_bug(interaction: discord.Interaction, bug_id: str, reason: Optional[str] = None) -> None:
            if not self._is_admin(interaction):
                await interaction.response.send_message("Only the admin can resolve bugs.", ephemeral=True)
                return

            bug = get_bug(bug_id.strip())
            if not bug:
                await interaction.response.send_message(f"No bug found with ID `{bug_id}`.", ephemeral=True)
                return

            await interaction.response.defer(ephemeral=True)
            await self._close_bug(bug, "resolved", reason)
            await interaction.followup.send(f"Bug `{bug['id']}` marked resolved.", ephemeral=True)

        @self.tree.command(name="reopen-bug", description="[Admin] Reopen a bug, with a required reason")
        @discord.app_commands.autocomplete(bug_id=closed_bugs)
        @admin_only
        @discord.app_commands.describe(
            bug_id="The bug (type to search fixed or closed reports)",
            reason="Why this bug is being reopened (shown on the bug's card)",
        )
        async def reopen_bug(interaction: discord.Interaction, bug_id: str, reason: str) -> None:
            if not self._is_admin(interaction):
                await interaction.response.send_message("Only the admin can reopen bugs.", ephemeral=True)
                return

            reason = reason.strip()
            if not reason:
                await interaction.response.send_message("A reason is required to reopen a bug.", ephemeral=True)
                return

            bug = get_bug(bug_id.strip())
            if not bug:
                await interaction.response.send_message(f"No bug found with ID `{bug_id}`.", ephemeral=True)
                return

            await interaction.response.defer(ephemeral=True)
            await self._reopen_bug(bug, reason=reason)
            confirmation = f"🔁 Bug `{bug['id']}` reopened. Reason: {reason}"
            if bug.get("seerr_issue_id"):
                confirmation += " (also reopening the Seerr issue)"
            await interaction.followup.send(confirmation, ephemeral=True)

        try:
            guild_id = os.getenv("DISCORD_GUILD_ID", "").strip()
            if guild_id:
                guild = discord.Object(id=int(guild_id))
                self.tree.copy_global_to(guild=guild)
                synced = await self.tree.sync(guild=guild)
                print(f"Synced {len(synced)} slash commands to guild {guild_id}: {[c.name for c in synced]}")
            else:
                synced = await self.tree.sync()
                print(f"Synced {len(synced)} global slash commands")
        except Exception as exc:
            print(f"Slash command sync failed: {exc}")

        asyncio.create_task(self._start_http_api())
        asyncio.create_task(self._bottom_check_loop())
        asyncio.create_task(self._fixed_bug_cleanup_loop())
        asyncio.create_task(self._issue_loop())
        asyncio.create_task(self._reassert_bug_order())
        if self._telegram_token:
            asyncio.create_task(self._telegram_poll_loop())


async def run_bot() -> None:
    intents = discord.Intents.default()
    intents.guilds = True

    discord_app_id = os.getenv("DISCORD_CLIENT_ID", "").strip()
    client_kwargs: Dict[str, Any] = {"intents": intents}
    if discord_app_id:
        try:
            client_kwargs["application_id"] = int(discord_app_id)
        except ValueError:
            pass

    client = DebugarrClient(**client_kwargs)
    await client.start(os.environ["DISCORD_BOT_TOKEN"])
