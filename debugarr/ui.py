"""What Discord shows: the bug card, the channel intro, buttons, menus and forms."""
from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any, Dict, List, Optional

import discord

from . import issues
from .store import FIXED_BUG_RETENTION, closed_at
from .util import clip, parse_iso

if TYPE_CHECKING:
    from .bot import DebugarrClient


BUG_EMOJI_UP = "\U0001F44D"


BUG_EMOJI_DOWN = "\U0001F44E"


def format_integration_review(review_id: str, source: str, title: str,
                              summary: str, details: Dict[str, Any],
                              actions: List[Dict[str, str]]) -> str:
    lines = [
        f"⚠️ **{source[:80]} review** — `{review_id}`",
        f"**Title:** {title[:200]}",
        "",
        "**What needs attention**",
        summary[:1000],
        "",
        "**Diagnostic evidence (complete)**",
        "```json",
        json.dumps(details, indent=2, ensure_ascii=False),
        "```",
        "",
        "**Choose below, or reply with one command:**",
    ]
    lines.extend(
        f"`!bug {action['command']} {review_id}` — {action['description']}"
        for action in actions
    )
    return "\n".join(lines)


def bug_choices(bugs: List[Dict[str, Any]], typed: str) -> List[Any]:
    """Autocomplete entries for a bug ID: "id · title", filtered by what was typed."""
    typed = (typed or "").lower()
    return [discord.app_commands.Choice(name=clip(f"{bug['id']} · {bug['title']}", 100), value=bug["id"])
            for bug in bugs if typed in f"{bug['id']} {bug['title']}".lower()][:25]


CHANNEL_TOPIC_TEXT = (
    "Bug tracker: /report-bug here, or click ⚠️ Report an Issue on a title in Seerr for "
    "movie/show problems. \U0001F44D/\U0001F44E to vote. Fixed and resolved bugs leave after 7 days."
)


CHANNEL_INTRO_EMBED_TITLE = "\U0001F4CC What is this channel for?"


def build_channel_intro_embed(pinned: bool = True) -> discord.Embed:
    """The channel's intro; `pinned` when it can be pinned (the bot needs the
    Pin Messages permission in the channel)."""
    return discord.Embed(
        title=CHANNEL_INTRO_EMBED_TITLE,
        description=(
            "This is where bugs and issues for this server get tracked.\n\n"
            "**Report a bug:**\n"
            "• `/report-bug` right here — for anything server/app related.\n"
            "• For a movie/show playback problem, open the title in Seerr and click the ⚠️ icon "
            "instead — that one routes Plex details straight to the admin.\n\n"
            "**Voting:** press 👍 or 👎 under a report so others can weigh in; press it again to "
            "take your vote back.\n\n"
            "**Status colors:** 🔴 red = open, 🟢 green = fixed, ⚪ grey = closed without a fix. "
            "Fixed and closed reports leave this channel after 7 days.\n\n"
            + ("This message is pinned and self-maintained by the bot — it'll always be here." if pinned
               else "This message is kept up to date by the bot.")
        ),
        color=discord.Color.blue(),
    )


DIAGNOSTICS_TEXT = {
    "pending": "🔍 collecting diagnostics…",
    "no_logs": "⚠️ no related container identified",
    "no_ai": "logs not collected: no local AI is set up to pick the services",
    "failed": "⚠️ diagnostics collection failed",
    "off": "",
}


def build_bug_embed(bug: Dict[str, Any]) -> discord.Embed:
    """A bug's card, within Discord's embed limits (title 256, description
    4096, field 1024, footer 2048 characters)."""
    bug = {**bug, "title": clip(bug["title"], 200), "description": clip(bug["description"], 4000) or "—",
           "reporter_label": clip(bug["reporter_label"], 200) or "—",
           "fix_description": clip(bug.get("fix_description"), 1000) or None,
           "reopen_reason": clip(bug.get("reopen_reason"), 1000) or None,
           "container_hint": clip(bug.get("container_hint"), 500) or None}
    status = bug["status"]

    if status == "fixed":
        title = f"✅ FIXED — {bug['title']}"
        color = discord.Color.green()
    elif status == "resolved":
        title = f"✅ RESOLVED — {bug['title']}"
        color = discord.Color.dark_grey()
    else:
        title = f"🐛 {bug['title']}"
        color = discord.Color.red()

    embed = discord.Embed(title=title, description=bug["description"], color=color)

    if status == "fixed" and bug.get("fix_description"):
        embed.add_field(name="Fix", value=bug["fix_description"], inline=False)
    if status == "resolved" and bug.get("fix_description"):
        embed.add_field(name="Closed because", value=bug["fix_description"], inline=False)

    if status == "open" and bug.get("reopen_reason"):
        embed.add_field(name="Reopened — Why", value=bug["reopen_reason"], inline=False)

    if bug.get("topic"):
        embed.add_field(name="About", value=clip(bug["topic"], 100), inline=True)
    embed.add_field(name="Reported by", value=bug["reporter_label"], inline=True)
    source_label = {
        "seerr": "Seerr issue",
        "telegram": "Telegram report",
        "api": "Service report",
    }.get(bug["source"], "Discord report")
    embed.add_field(name="Source", value=source_label, inline=True)
    embed.add_field(name="Bug ID", value=f"`{bug['id']}`", inline=True)

    diagnostics_status = bug.get("diagnostics_status") or "pending"
    if diagnostics_status == "done":
        footer_parts = ["✅ diagnostics collected" + (f" ({bug['container_hint']})" if bug.get("container_hint") else "")]
    else:
        text = DIAGNOSTICS_TEXT.get(diagnostics_status, diagnostics_status)
        footer_parts = [text] if text else []

    when = closed_at(bug) if status in ("fixed", "resolved") else None
    if when:
        removal_date = (when + FIXED_BUG_RETENTION).strftime("%Y-%m-%d")
        footer_parts.append(f"will be removed from this channel around {removal_date}")

    if footer_parts:
        embed.set_footer(text="   •   ".join(footer_parts))

    created_at = parse_iso(bug["created_at"])
    if created_at:
        embed.timestamp = created_at
    return embed


class VoteButton(discord.ui.DynamicItem[discord.ui.Button],
                 template=r"debugarr:vote:(?P<direction>up|down):(?P<bug_id>[0-9a-f]{8,12})"):
    """A bug card's 👍/👎 button. Its count comes from the database, so a card
    that is re-posted keeps every vote."""

    def __init__(self, direction: str, bug_id: str, count: int = 0, disabled: bool = False) -> None:
        super().__init__(discord.ui.Button(
            style=discord.ButtonStyle.secondary,
            emoji=BUG_EMOJI_UP if direction == "up" else BUG_EMOJI_DOWN,
            label=str(count),
            custom_id=f"debugarr:vote:{direction}:{bug_id}",
            disabled=disabled,
        ))
        self.direction, self.bug_id = direction, bug_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button,
                             match: "re.Match[str]") -> "VoteButton":
        return cls(match["direction"], match["bug_id"])

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.client.vote(interaction, self.bug_id, self.direction)


def build_bug_view(bug: Dict[str, Any]) -> discord.ui.View:
    """The vote buttons under a bug card; disabled once it is no longer open."""
    view = discord.ui.View(timeout=None)
    closed = bug["status"] != "open"
    for direction, column in (("up", "upvote_user_ids"), ("down", "downvote_user_ids")):
        view.add_item(VoteButton(direction, bug["id"], len(json.loads(bug[column] or "[]")), disabled=closed))
    return view


BUG_ACTIONS = {
    "fixed": ("Fixed", "✅", discord.ButtonStyle.success),
    "resolve": ("Close without a fix", "⚪", discord.ButtonStyle.secondary),
    "remove": ("Remove", "🗑️", discord.ButtonStyle.danger),
}


ISSUE_ACTIONS = {
    "set": ("Set the values", "✏️", discord.ButtonStyle.primary),
    "retry": ("Retry with a hint", "🔁", discord.ButtonStyle.secondary),
    "done": ("Done", "🧹", discord.ButtonStyle.success),
}


class BugActionButton(discord.ui.DynamicItem[discord.ui.Button],
                      template=r"dbg:bug:(?P<action>fixed|resolve|remove):(?P<bug_id>[0-9a-f]{8,12})"):
    def __init__(self, action: str, bug_id: str) -> None:
        label, emoji, style = BUG_ACTIONS[action]
        super().__init__(discord.ui.Button(style=style, emoji=emoji, label=label,
                                           custom_id=f"dbg:bug:{action}:{bug_id}"))
        self.action, self.bug_id = action, bug_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button,
                             match: "re.Match[str]") -> "BugActionButton":
        return cls(match["action"], match["bug_id"])

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.client.on_bug_button(interaction, self.action, self.bug_id)


class IssueActionButton(discord.ui.DynamicItem[discord.ui.Button],
                        template=r"dbg:issue:(?P<action>set|retry|done):(?P<code>I[A-Z2-7]{6,10})"):
    def __init__(self, action: str, code: str) -> None:
        label, emoji, style = ISSUE_ACTIONS[action]
        super().__init__(discord.ui.Button(style=style, emoji=emoji, label=label,
                                           custom_id=f"dbg:issue:{action}:{code}"))
        self.action, self.code = action, code

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button,
                             match: "re.Match[str]") -> "IssueActionButton":
        return cls(match["action"], match["code"])

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.client.on_issue_button(interaction, self.action, self.code)


class TaskPicker(discord.ui.DynamicItem[discord.ui.Select], template=r"dbg:task:(?P<task_id>[0-9]{1,12})"):
    """The menu under a task's message: each issue that needs the admin."""

    def __init__(self, task_id: Any, options: Optional[List[discord.SelectOption]] = None) -> None:
        super().__init__(discord.ui.Select(
            custom_id=f"dbg:task:{task_id}", placeholder="Choose an issue to answer…",
            options=options or [discord.SelectOption(label="No issue needs you", value="-")],
        ))
        self.task_id = int(task_id)

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Select,
                             match: "re.Match[str]") -> "TaskPicker":
        return cls(match["task_id"], item.options)

    async def callback(self, interaction: discord.Interaction) -> None:
        values = (interaction.data or {}).get("values") or []
        await interaction.client.on_issue_picked(interaction, values[0] if values else "")


class IssueListButton(discord.ui.DynamicItem[discord.ui.Button], template=r"dbg:issues:list"):
    def __init__(self) -> None:
        super().__init__(discord.ui.Button(style=discord.ButtonStyle.secondary, emoji="📋",
                                           label="Everything that needs me", custom_id="dbg:issues:list"))

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button,
                             match: "re.Match[str]") -> "IssueListButton":
        return cls()

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.client.on_issue_list(interaction)


class ReviewButton(discord.ui.DynamicItem[discord.ui.Button],
                   template=r"dbg:rv:(?P<review_id>[A-Z0-9][A-Z0-9_-]{2,63}):(?P<command>[a-z][a-z0-9_-]{0,23})"):
    def __init__(self, review_id: str, command: str, primary: bool = False, disabled: bool = False) -> None:
        super().__init__(discord.ui.Button(
            style=discord.ButtonStyle.primary if primary else discord.ButtonStyle.secondary,
            label=command, custom_id=f"dbg:rv:{review_id}:{command}", disabled=disabled,
        ))
        self.review_id, self.command = review_id, command

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button,
                             match: "re.Match[str]") -> "ReviewButton":
        return cls(match["review_id"], match["command"])

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.client.on_review_button(interaction, self.review_id, self.command)


class DismissButton(discord.ui.DynamicItem[discord.ui.Button], template=r"dbg:note:(?P<code>N[0-9A-F]{6})"):
    def __init__(self, code: str) -> None:
        super().__init__(discord.ui.Button(style=discord.ButtonStyle.secondary, emoji="🧹", label="Dismiss",
                                           custom_id=f"dbg:note:{code}"))
        self.code = code

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button,
                             match: "re.Match[str]") -> "DismissButton":
        return cls(match["code"])

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.client.on_dismiss_button(interaction, self.code)


ADMIN_ITEMS = (BugActionButton, IssueActionButton, TaskPicker, IssueListButton, ReviewButton, DismissButton)


class FormModal(discord.ui.Modal):
    """A form whose answers (stripped text, in order) go to `submit`."""

    def __init__(self, title: str, inputs: List[discord.ui.TextInput], submit: Any) -> None:
        super().__init__(title=clip(title, 45), timeout=900)
        self._inputs, self._submit = inputs, submit
        for text_input in inputs:
            self.add_item(text_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self._submit(interaction, [str(text_input.value or "").strip() for text_input in self._inputs])


def build_admin_bug_view(bug: Dict[str, Any], link: str = "") -> discord.ui.View:
    """Buttons under the admin's DM about an open bug."""
    view = discord.ui.View(timeout=None)
    for action in BUG_ACTIONS:
        view.add_item(BugActionButton(action, bug["id"]))
    if link:
        view.add_item(discord.ui.Button(style=discord.ButtonStyle.link, label="Open card", url=link))
    return view


def build_issue_view(issue: Dict[str, Any], ai_available: bool) -> Optional[discord.ui.View]:
    """Buttons under one issue's details; none once it is settled."""
    if issue["status"] not in issues.ACTIVE:
        return None
    view = discord.ui.View(timeout=None)
    if issue["report"]["fields"]:
        view.add_item(IssueActionButton("set", issue["code"]))
        if ai_available:
            view.add_item(IssueActionButton("retry", issue["code"]))
    view.add_item(IssueActionButton("done", issue["code"]))
    return view


def build_task_view(task_id: int, found: List[Dict[str, Any]]) -> Optional[discord.ui.View]:
    """The menu of a task's issues that need the admin (Discord allows 25)."""
    needing = [issue for issue in found if issue["status"] == "needs_person"]
    if not needing:
        return None
    options = [
        discord.SelectOption(label=clip(f"{issue['code']} · {issues.short_subject(issue)}", 100),
                             value=issue["code"], description=clip(issues.short_why(issue), 100) or None)
        for issue in needing[:25]
    ]
    view = discord.ui.View(timeout=None)
    view.add_item(TaskPicker(task_id, options))
    view.add_item(IssueListButton())
    return view


def build_review_view(review_id: str, actions: List[Dict[str, str]], decided: bool = False) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    for index, action in enumerate(actions):
        view.add_item(ReviewButton(review_id, action["command"], primary=index == 0, disabled=decided))
    return view


def build_dismiss_view(code: str) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(DismissButton(code))
    return view


class BugReportModal(discord.ui.Modal, title="Report a Bug"):
    bug_title = discord.ui.TextInput(label="Short summary", max_length=100, placeholder="e.g. Sonarr won't grab new episodes")
    bug_description = discord.ui.TextInput(
        label="Describe the bug",
        style=discord.TextStyle.paragraph,
        max_length=1000,
        placeholder="What happened? What did you expect instead? Steps to reproduce, if any.",
    )

    def __init__(self, client: "DebugarrClient", topic: Optional[str] = None) -> None:
        super().__init__()
        self._client, self._topic = client, topic

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        bug = await self._client.create_and_post_bug(
            interaction=interaction,
            source="slash",
            reporter_discord_id=str(interaction.user.id),
            reporter_label=interaction.user.display_name,
            title=str(self.bug_title.value).strip(),
            description=str(self.bug_description.value).strip(),
            topic=self._topic,
        )
        if bug is None:
            await interaction.followup.send(
                "❌ Your report couldn't be posted: the bug channel isn't available right now. "
                "The admin has been told; please try again later.", ephemeral=True)
            return
        link = self._client.bug_link(bug)
        await interaction.followup.send(
            f"✅ Your report `{bug['id']}` is posted" + (f": {link}" if link else ".")
            + (" I'll message you when it's fixed or closed." if self._client._reporter_updates else ""),
            ephemeral=True)
