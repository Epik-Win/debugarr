"""The administrator's buttons, forms and `!bug` DM commands."""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional, Tuple

import discord

from . import issues
from .store import get_bug, get_connection, notification_code, update_bug_fields
from .ui import FormModal, build_issue_view, build_review_view
from .util import clip, split_message, utcnow_iso


class AdminMixin:
    """The administrator's buttons, forms and `!bug` DM commands, for DebugarrClient."""

    async def _admin_only(self, interaction: discord.Interaction) -> bool:
        if self._is_admin_author(interaction.user):
            return True
        await interaction.response.send_message("Only the admin can use this.", ephemeral=True)
        return False

    async def on_bug_button(self, interaction: discord.Interaction, action: str, bug_id: str) -> None:
        if not await self._admin_only(interaction):
            return
        bug = get_bug(bug_id)
        if not bug:
            await interaction.response.send_message(f"Bug `{bug_id}` no longer exists.", ephemeral=True)
            return
        if action == "remove":
            confirm = discord.ui.Button(style=discord.ButtonStyle.danger, label="Yes, remove it")

            async def remove(confirmed: discord.Interaction) -> None:
                if not await self._admin_only(confirmed):
                    return
                await confirmed.response.edit_message(content=f"🗑️ Removed bug `{bug_id}`.", view=None)
                current = get_bug(bug_id)
                if current:
                    await self._remove_bug(current)

            confirm.callback = remove
            view = discord.ui.View(timeout=300)
            view.add_item(confirm)
            await interaction.response.send_message(
                f"Remove bug `{bug_id}` ({clip(bug['title'], 80)}) and its card for good?",
                view=view, ephemeral=True)
            return
        if bug["status"] != "open":
            await interaction.response.send_message(f"Bug `{bug_id}` is already {bug['status']}.", ephemeral=True)
            return
        status = "fixed" if action == "fixed" else "resolved"
        note = discord.ui.TextInput(
            label="What was fixed?" if status == "fixed" else "Why is it closed?",
            style=discord.TextStyle.paragraph, required=False, max_length=1000,
            placeholder="Shown on the bug's card" + (" and to the reporter" if self._reporter_updates else ""),
        )

        async def submit(submitted: discord.Interaction, answers: List[str]) -> None:
            await submitted.response.defer(ephemeral=True)
            current = get_bug(bug_id)
            if not current or current["status"] != "open":
                await submitted.followup.send(f"Bug `{bug_id}` was already closed.", ephemeral=True)
                return
            await self._close_bug(current, status, answers[0] or None)
            await submitted.followup.send(f"✅ Bug `{bug_id}` marked {status}.", ephemeral=True)

        title = ("Fixed: " if status == "fixed" else "Close: ") + bug["title"]
        await interaction.response.send_modal(FormModal(title, [note], submit))

    def _issue_by_code(self, code: str) -> Optional[Dict[str, Any]]:
        conn = get_connection()
        try:
            return issues.by_code(conn, code)
        finally:
            conn.close()

    async def on_issue_list(self, interaction: discord.Interaction) -> None:
        if not await self._admin_only(interaction):
            return
        await interaction.response.send_message(clip(self._open_issue_list(), 2000), ephemeral=True,
                                                suppress_embeds=True)

    async def on_issue_picked(self, interaction: discord.Interaction, code: str) -> None:
        if not await self._admin_only(interaction):
            return
        issue = self._issue_by_code(code) if issues.CODE_PATTERN.fullmatch(code or "") else None
        if issue is None:
            await interaction.response.send_message("That issue is no longer here.", ephemeral=True)
            return
        text = issues.person_message(issue, self._issue_ai, with_buttons=issue["status"] in issues.ACTIVE)
        if issue["status"] not in issues.ACTIVE:
            text += f"\n\nThis issue is already {issue['status']}."
        kwargs: Dict[str, Any] = {"ephemeral": True, "suppress_embeds": True}
        view = build_issue_view(issue, self._issue_ai)
        if view is not None:
            kwargs["view"] = view
        await interaction.response.send_message(clip(text, 2000), **kwargs)

    async def on_issue_button(self, interaction: discord.Interaction, action: str, code: str) -> None:
        if not await self._admin_only(interaction):
            return
        issue = self._issue_by_code(code)
        if issue is None or issue["status"] not in issues.ACTIVE:
            state = issue["status"] if issue else "gone"
            await interaction.response.send_message(f"Issue `{code}` is already {state}.", ephemeral=True)
            return

        async def answer(target: discord.Interaction, reply: Optional[str]) -> None:
            await target.followup.send(clip(reply or f"Issue `{code}` couldn't be found.", 2000), ephemeral=True)

        if action == "done":
            await interaction.response.defer(ephemeral=True)
            await answer(interaction, await self._issue_command("done", code, ""))
            return
        if action == "retry":
            hint = discord.ui.TextInput(label="Your hint (optional)", style=discord.TextStyle.paragraph,
                                        required=False, max_length=1000,
                                        placeholder="What the local AI should know, e.g. the right album")

            async def retry(submitted: discord.Interaction, answers: List[str]) -> None:
                await submitted.response.defer(ephemeral=True)
                await answer(submitted, await self._issue_command("retry", code, answers[0]))

            await interaction.response.send_modal(FormModal(f"Retry {code}", [hint], retry))
            return

        fields = issue["report"]["fields"]
        if len(fields) <= 5:
            inputs = [discord.ui.TextInput(
                label=clip(field["name"], 45), required=bool(field["required"]), max_length=issues.MAX_VALUE,
                default=clip(field.get("current"), issues.MAX_VALUE) or None,
                placeholder=clip(field.get("description"), 100) or None,
            ) for field in fields]

            async def set_fields(submitted: discord.Interaction, answers: List[str]) -> None:
                await submitted.response.defer(ephemeral=True)
                current = self._issue_by_code(code)
                if current is None or current["status"] not in issues.ACTIVE:
                    await answer(submitted, f"Issue `{code}` is already settled.")
                    return
                values = {field["name"]: " ".join(value.split()) for field, value in zip(fields, answers) if value}
                await answer(submitted, self._issue_set_values(current, values))
        else:
            inputs = [discord.ui.TextInput(
                label="One line per value: name=\"value\"", style=discord.TextStyle.paragraph, max_length=4000,
                default="\n".join(f'{field["name"]}="{field.get("current") or ""}"' for field in fields),
            )]

            async def set_fields(submitted: discord.Interaction, answers: List[str]) -> None:
                await submitted.response.defer(ephemeral=True)
                await answer(submitted, await self._issue_command("set", code, answers[0].replace("\n", " ")))

        await interaction.response.send_modal(FormModal(f"Values for {code}", inputs, set_fields))

    async def on_review_button(self, interaction: discord.Interaction, review_id: str, command: str) -> None:
        if not await self._admin_only(interaction):
            return
        answer, review = self._decide_review(review_id, command, str(interaction.user.id))
        if review is None:
            await interaction.response.send_message(answer, ephemeral=True)
            return
        content = clip((interaction.message.content if interaction.message else "") + f"\n\n✅ You chose `{command}`.", 2000)
        await interaction.response.edit_message(
            content=content, view=build_review_view(review_id, json.loads(review["actions"]), decided=True))

    async def on_dismiss_button(self, interaction: discord.Interaction, code: str) -> None:
        if not await self._admin_only(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        await interaction.followup.send(await self._dismiss_code(code), ephemeral=True)

    BUG_COMMAND_USAGE = (
        "**Debugarr admin commands** (send these directly to me in DM):\n"
        "`!bug fixed <id> [what was fixed]` — mark fixed (turns green); it leaves the bug channel after 7 days\n"
        "`!bug resolve <id> [why]` — close without a fix (turns grey); it leaves the bug channel after 7 days\n"
        "`!bug reopen <id> [reason]` — put a fixed/resolved bug back to open\n"
        "`!bug edit <id> <new description>` — replace the bug's description text\n"
        "`!bug remove <id>` — delete a bug entirely (message + record)\n"
        "`!bug <choice> <review-id>` — choose one of the actions listed in an integration review DM\n"
        "`!bug dismiss <code>` — remove a service notification from this DM\n"
        "`!bug issues` — list the issues that need you\n"
        "`!bug show <code>` — everything known and tried about an issue\n"
        "`!bug set <code> field=\"value\" …` — give the values for an issue the local AI couldn't fix\n"
        "`!bug retry <code> [hint]` — have the local AI try an issue again, with your hint\n"
        "`!bug done <code>` — close an issue (fixed, or fine as it is)\n\n"
        "**Slash commands** (in the server, not DM; type to search the bug):\n"
        "`/fixed-bug <bug> [note]` — mark fixed (green card)\n"
        "`/resolve-bug <bug> [reason]` — close without a fix (grey card)\n"
        "`/reopen-bug <bug> <reason>` — reopen, with the reason shown on the bug's card"
    )

    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot:
            return
        if message.guild is not None:
            return
        if not self._is_admin_author(message.author):
            return

        content = (message.content or "").strip()
        if not content.lower().startswith("!bug"):
            return

        try:
            await self._handle_admin_bug_command(message, content)
        except Exception as exc:
            print(f"Admin bug command failed: {exc}")
            await message.channel.send(f"Something went wrong: {exc}")

    async def _dismiss_notification(self, channel: Any, code: str) -> None:
        await self._send_temporary(channel, await self._dismiss_code(code))

    async def _dismiss_code(self, code: str) -> str:
        """Remove an integration notification from the DM; the answer to show."""
        conn = get_connection()
        try:
            rows = conn.execute(
                "SELECT source, notification_id, message_ids FROM integration_notifications WHERE status = 'active'"
            ).fetchall()
        finally:
            conn.close()
        row = next((r for r in rows if notification_code(r["source"], r["notification_id"]) == code), None)
        if row is None:
            return f"No active notification with code `{code}`."
        if not await self._delete_admin_dm_messages(row["message_ids"]):
            return f"Couldn't delete notification `{code}`; try again shortly."
        conn = get_connection()
        try:
            conn.execute(
                "UPDATE integration_notifications SET status = 'resolved', resolved_at = ? "
                "WHERE source = ? AND notification_id = ?",
                (utcnow_iso(), row["source"], row["notification_id"]),
            )
            conn.commit()
        finally:
            conn.close()
        return f"🧹 Dismissed {row['source']} notification `{code}`."

    def _decide_review(self, review_id: str, action: str, decided_by: str) -> Tuple[str, Optional[Dict[str, Any]]]:
        """Record the admin's choice for an integration review: (the answer
        to show, the review when the choice was recorded)."""
        conn = get_connection()
        try:
            review = conn.execute("SELECT * FROM integration_reviews WHERE review_id = ?", (review_id,)).fetchone()
            if review is None:
                return f"No integration review found with ID `{review_id}`.", None
            if review["status"] != "pending":
                return f"Review `{review_id}` was already {review['status']}.", None
            allowed = json.loads(review["actions"])
            if action not in {item.get("command") for item in allowed}:
                choices = ", ".join(f"`!bug {item['command']} {review_id}`" for item in allowed)
                return f"That action isn't available for review `{review_id}`. Use {choices}.", None
            cursor = conn.execute(
                "UPDATE integration_reviews SET status = 'decided', decision = ?, decided_by = ?, decided_at = ? "
                "WHERE review_id = ? AND status = 'pending'",
                (action, decided_by, utcnow_iso(), review_id),
            )
            conn.commit()
            if cursor.rowcount == 0:
                return f"Review `{review_id}` was already decided.", None
            return (f"✅ Recorded `{action}` for {review['source']} review `{review_id}`. "
                    "The connected service will apply the decision."), dict(review)
        finally:
            conn.close()

    async def _handle_admin_bug_command(self, message: discord.Message, content: str) -> None:
        parts = content.split(maxsplit=3)
        if len(parts) == 2 and parts[1].lower() == "issues":
            await self._send_temporary(message.channel, self._open_issue_list())
            return
        if len(parts) < 3 or parts[1].lower() == "help":
            await self._send_temporary_help(message.channel)
            return

        action = parts[1].lower()
        bug_id = parts[2].strip()
        rest = parts[3].strip() if len(parts) > 3 else ""

        if action == "dismiss":
            await self._dismiss_notification(message.channel, bug_id.upper())
            return

        if action in issues.COMMANDS and issues.CODE_PATTERN.fullmatch(bug_id.upper()):
            reply = await self._issue_command(action, bug_id.upper(), rest)
            if reply is not None:
                for part in split_message(reply):
                    await self._send_temporary(message.channel, part)
                return

        if not get_bug(bug_id):
            conn = get_connection()
            try:
                is_review = conn.execute("SELECT 1 FROM integration_reviews WHERE review_id = ?",
                                         (bug_id.upper(),)).fetchone() is not None
            finally:
                conn.close()
            if is_review:
                answer, _ = self._decide_review(bug_id.upper(), action, str(message.author.id))
                await self._send_temporary(message.channel, answer)
                return

        bug = get_bug(bug_id)
        if not bug:
            await self._send_temporary(message.channel, f"No bug found with ID `{bug_id}`.")
            return

        if action == "remove":
            await self._remove_bug(bug)
            await self._send_temporary(message.channel, f"🗑️ Removed bug `{bug_id}`.")

        elif action in ("fixed", "resolve", "resolved"):
            status = "fixed" if action == "fixed" else "resolved"
            await self._close_bug(bug, status, rest or None)
            confirmation = f"✅ Marked bug `{bug_id}` as {status}."
            if rest:
                confirmation += f" Noted: {rest}"
            confirmation += " It leaves the bug channel in 7 days (reporters can re-issue with /report-bug if it recurs)."
            if bug.get("seerr_issue_id"):
                confirmation += " Also marking the Seerr issue resolved."
            await self._send_temporary(message.channel, confirmation)

        elif action == "reopen":
            await self._reopen_bug(bug, reason=rest or None)
            confirmation = f"🔁 Reopened bug `{bug_id}`."
            if rest:
                confirmation += f" Reason noted: {rest}"
            if bug.get("seerr_issue_id"):
                confirmation += " Also reopening the Seerr issue."
            await self._send_temporary(message.channel, confirmation)

        elif action == "edit":
            if not rest:
                await self._send_temporary(message.channel, "Usage: `!bug edit <id> <new description>`")
                return
            update_bug_fields(bug_id, description=rest)
            await self._refresh_embed(bug_id)
            await self._send_temporary(message.channel, f"✏️ Updated description for bug `{bug_id}`.")

        else:
            await self._send_temporary_help(message.channel, prefix=f"Unknown action `{action}`.")
