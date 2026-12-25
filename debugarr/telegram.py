"""The optional Telegram bot: admin notifications and commands."""
from __future__ import annotations

import asyncio
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict

from . import issues
from .store import get_bug, list_open_bugs_ordered


def telegram_api_call(token: str, method: str, payload: Dict[str, Any]) -> Any:
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/{method}",
        data=urllib.parse.urlencode(payload).encode(),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        with urllib.request.urlopen(request, timeout=35) as response:
            result = json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Telegram {method} request failed with HTTP {exc.code}") from None
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Telegram {method} request failed: {exc.reason}") from None
    if not result.get("ok"):
        raise RuntimeError(f"Telegram {method} request failed: {result}")
    return result.get("result")


def parse_chat_ids(value: str) -> set[int]:
    chat_ids = set()
    for item in value.split(","):
        item = item.strip()
        if item:
            try:
                chat_ids.add(int(item))
            except ValueError as exc:
                raise ValueError(f"Invalid Telegram chat ID: {item}") from exc
    return chat_ids


class TelegramMixin:
    """Telegram for DebugarrClient: sending, polling and commands."""

    async def _telegram_send(self, chat_id: int, text: str) -> None:
        if not self._telegram_token:
            return
        for start in range(0, len(text), 4000):
            await asyncio.to_thread(
                telegram_api_call,
                self._telegram_token,
                "sendMessage",
                {"chat_id": chat_id, "text": text[start:start + 4000]},
            )

    async def _telegram_notify_admins(self, text: str) -> None:
        if not self._telegram_token:
            return
        for chat_id in self._telegram_admin_chat_ids:
            try:
                await self._telegram_send(chat_id, text)
            except Exception as exc:
                print(f"Failed to send Telegram admin notification: {exc}")

    async def _telegram_poll_loop(self) -> None:
        if not self._telegram_token:
            return
        await self.wait_until_ready()

        print("Telegram bot polling enabled")
        observed_chat_ids = set()
        while True:
            try:
                updates = await asyncio.to_thread(
                    telegram_api_call,
                    self._telegram_token,
                    "getUpdates",
                    {"offset": self._telegram_offset, "timeout": 25},
                )
                for update in updates or []:
                    self._telegram_offset = max(
                        self._telegram_offset, int(update.get("update_id", 0)) + 1,
                    )
                    message = update.get("message") or update.get("edited_message")
                    if not message or not message.get("text"):
                        continue
                    chat_id = int(message.get("chat", {}).get("id", 0))
                    if chat_id not in self._telegram_allowed_chat_ids:
                        if chat_id not in observed_chat_ids:
                            print(f"Telegram chat ID observed: {chat_id}; authorize it in TELEGRAM_ADMIN_CHAT_IDS or TELEGRAM_ALLOWED_CHAT_IDS")
                            observed_chat_ids.add(chat_id)
                        continue
                    try:
                        await self._handle_telegram_message(message)
                    except Exception as exc:
                        print(f"Telegram command failed: {exc}")
                        await self._telegram_send(chat_id, "The command failed. Check the Debugarr logs.")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                print(f"Telegram polling failed: {exc}")
                await asyncio.sleep(10)

    async def _handle_telegram_message(self, message: Dict[str, Any]) -> None:
        chat_id = int(message["chat"]["id"])
        parts = message["text"].strip().split(maxsplit=1)
        if not parts:
            return
        # Telegram's command menu allows only underscores: /report_bug and
        # /report-bug are the same command.
        command = parts[0].split("@", 1)[0].lower().replace("_", "-")
        argument = parts[1].strip() if len(parts) > 1 else ""

        if command in ("/start", "/help"):
            await self._telegram_send(chat_id, (
                "Debugarr commands:\n"
                "/report_bug Title | Description\n"
                "/bugs — list open reports\n"
                "/fixed_bug ID [what was fixed] — admin only\n"
                "/resolve_bug ID [why] — close without a fix (admin only)\n"
                "/reopen_bug ID Reason — admin only\n"
                "/bug ACTION REVIEW_ID — decide an integration review (admin only)\n"
                "/bug set CODE field=\"value\" … — give the values for an issue (admin only)\n"
                "/bug retry CODE [hint] — the local AI tries an issue again (admin only)\n"
                "/bug done CODE — close an issue (admin only)"
            ))
            return

        if command == "/report-bug":
            if chat_id not in self._telegram_allowed_chat_ids:
                return
            if "|" not in argument:
                await self._telegram_send(chat_id, "Usage: /report_bug Title | Description")
                return
            title, description = (part.strip() for part in argument.split("|", 1))
            if not title or not description or len(title) > 100 or len(description) > 1000:
                await self._telegram_send(chat_id, "Add a title (up to 100 characters) and description (up to 1000 characters).")
                return
            guild_id = int(os.getenv("DISCORD_GUILD_ID", "0") or 0)
            bug = await self._post_new_bug(
                self.get_guild(guild_id) if guild_id else None,
                source="telegram",
                reporter_discord_id=f"telegram:{message.get('from', {}).get('id', chat_id)}",
                reporter_label=message.get("from", {}).get("username") or f"Telegram user {chat_id}",
                title=title, description=description,
            )
            if bug is None:
                await self._telegram_send(chat_id, "Debugarr could not post the report: the Discord bug channel isn't available.")
                return
            await self._telegram_send(chat_id, f"Report `{bug['id']}` was added to the bug board.")
            return

        if command == "/bugs":
            bugs = list_open_bugs_ordered()[:10]
            if not bugs:
                await self._telegram_send(chat_id, "There are no open bug reports.")
                return
            await self._telegram_send(chat_id, "\n".join(
                f"{bug['id']} — {bug['title']}" for bug in bugs
            ))
            return

        if chat_id not in self._telegram_admin_chat_ids:
            await self._telegram_send(chat_id, "This command is limited to configured Telegram administrators.")
            return

        if command in ("/resolve-bug", "/fixed-bug"):
            status = "resolved" if command == "/resolve-bug" else "fixed"
            bug_args = argument.split(maxsplit=1)
            if not bug_args:
                await self._telegram_send(chat_id, f"Usage: {command.replace('-', '_')} ID [note]")
                return
            bug = get_bug(bug_args[0])
            if not bug:
                await self._telegram_send(chat_id, f"No bug found with ID `{bug_args[0]}`.")
                return
            await self._close_bug(bug, status, bug_args[1] if len(bug_args) > 1 else None)
            await self._telegram_send(chat_id, f"Bug `{bug['id']}` marked {status}.")
            return

        if command == "/reopen-bug":
            reopen_args = argument.split(maxsplit=1)
            if len(reopen_args) != 2 or not reopen_args[1].strip():
                await self._telegram_send(chat_id, "Usage: /reopen_bug ID Reason")
                return
            bug = get_bug(reopen_args[0])
            if not bug:
                await self._telegram_send(chat_id, f"No bug found with ID `{reopen_args[0]}`.")
                return
            await self._reopen_bug(bug, reason=reopen_args[1].strip())
            await self._telegram_send(chat_id, f"Bug `{bug['id']}` reopened.")
            return

        if command == "/bug":
            bug_args = argument.split(maxsplit=2)
            if bug_args == ["issues"]:
                await self._telegram_send(chat_id, self._open_issue_list())
                return
            if len(bug_args) < 2:
                await self._telegram_send(chat_id, "Usage: /bug ACTION REVIEW_ID")
                return
            if bug_args[0].lower() in issues.COMMANDS and issues.CODE_PATTERN.fullmatch(bug_args[1].upper()):
                reply = await self._issue_command(
                    bug_args[0].lower(), bug_args[1].upper(), bug_args[2] if len(bug_args) > 2 else "",
                )
                if reply is not None:
                    await self._telegram_send(chat_id, reply)
                    return
            await self._telegram_decide_review(chat_id, bug_args[0].lower(), bug_args[1].upper())
            return

        await self._telegram_send(chat_id, "Unknown command. Send /help for available commands.")

    async def _telegram_decide_review(self, chat_id: int, action: str, review_id: str) -> None:
        answer, _ = self._decide_review(review_id, action, f"telegram:{chat_id}")
        await self._telegram_send(chat_id, answer.replace("`", ""))
