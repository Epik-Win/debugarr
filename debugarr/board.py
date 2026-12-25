"""The bug channel: cards in order at the bottom, the intro, votes and clean-up."""
from __future__ import annotations

import asyncio
import datetime
from typing import Any, Dict, List, Optional

import discord

from .store import apply_vote, closed_at, closed_bug_visible, get_bug, get_bug_by_message_id, get_connection, list_open_bugs_ordered, remove_vote, update_bug_fields
from .ui import BUG_EMOJI_DOWN, BUG_EMOJI_UP, CHANNEL_INTRO_EMBED_TITLE, CHANNEL_TOPIC_TEXT, build_bug_embed, build_bug_view, build_channel_intro_embed


class BoardMixin:
    """Keeping the bug channel tidy, for DebugarrClient."""

    async def _fixed_bug_cleanup_loop(self) -> None:
        while True:
            try:
                await self._cleanup_expired_fixed_bugs()
            except Exception as exc:
                print(f"Fixed-bug cleanup failed: {exc}")
            await asyncio.sleep(3600)

    async def _cleanup_expired_fixed_bugs(self) -> None:
        conn = get_connection()
        try:
            rows = [dict(row) for row in conn.execute(
                "SELECT * FROM bugs WHERE status IN ('fixed', 'resolved')").fetchall()]
        finally:
            conn.close()

        now = datetime.datetime.now(datetime.timezone.utc)
        for bug in rows:
            await self._retire_bug_dm(bug)
            if closed_at(bug) is None or closed_bug_visible(bug, now):
                continue
            await self._delete_bug_message(bug)
            update_bug_fields(bug["id"], status="archived", message_id=None)
            print(f"Debugarr: archived {bug['status']} bug {bug['id']} (removed from the channel)")

        conn = get_connection()
        try:
            archived = [dict(row) for row in conn.execute(
                "SELECT * FROM bugs WHERE status = 'archived' AND admin_dm_message_id IS NOT NULL"
            ).fetchall()]
        finally:
            conn.close()
        for bug in archived:
            await self._retire_bug_dm(bug)

        if rows:
            asyncio.create_task(self._reconcile_everything())

    def _jump_url(self, guild_id: int, channel_id: str, message_id: str) -> str:
        return f"https://discord.com/channels/{guild_id}/{channel_id}/{message_id}"

    async def _refresh_embed(self, bug_id: str) -> None:
        bug = get_bug(bug_id)
        if not bug or not bug.get("message_id") or not bug.get("channel_id"):
            return
        try:
            channel = self.get_channel(int(bug["channel_id"])) or await self.fetch_channel(int(bug["channel_id"]))
            message = await channel.fetch_message(int(bug["message_id"]))
            await message.edit(embed=build_bug_embed(bug), view=build_bug_view(bug))
        except Exception as exc:
            print(f"Failed to refresh embed for bug {bug_id}: {exc}")

    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent) -> None:
        if self.user and payload.user_id == self.user.id:
            return
        emoji = str(payload.emoji)
        if emoji not in (BUG_EMOJI_UP, BUG_EMOJI_DOWN):
            return
        bug = get_bug_by_message_id(str(payload.message_id))
        if not bug:
            return
        apply_vote(bug["id"], str(payload.user_id), "up" if emoji == BUG_EMOJI_UP else "down")
        await self._refresh_embed(bug["id"])

    async def on_raw_reaction_remove(self, payload: discord.RawReactionActionEvent) -> None:
        if self.user and payload.user_id == self.user.id:
            return
        emoji = str(payload.emoji)
        if emoji not in (BUG_EMOJI_UP, BUG_EMOJI_DOWN):
            return
        bug = get_bug_by_message_id(str(payload.message_id))
        if not bug:
            return
        remove_vote(bug["id"], str(payload.user_id), "up" if emoji == BUG_EMOJI_UP else "down")
        await self._refresh_embed(bug["id"])

    async def _repost_all_open_bugs(self, channel: discord.TextChannel, open_bugs: List[Dict[str, Any]]) -> None:
        """Delete every currently-tracked message for these bugs (if any) and
        resend them fresh, back-to-back, in creation order."""
        for bug in open_bugs:
            if bug.get("message_id"):
                try:
                    old = await channel.fetch_message(int(bug["message_id"]))
                    await old.delete()
                except Exception:
                    pass

            await self._send_bug_card(channel, bug)

        print(f"Debugarr: (re)posted {len(open_bugs)} open bug(s) in order in #{channel.name}")

    async def _send_bug_card(self, channel: discord.TextChannel, bug: Dict[str, Any]) -> None:
        try:
            new_msg = await channel.send(embed=build_bug_embed(bug), view=build_bug_view(bug))
        except Exception as exc:
            print(f"Failed to post the card for bug {bug['id']}: {exc}")
            update_bug_fields(bug["id"], message_id=None)
            return
        update_bug_fields(bug["id"], message_id=str(new_msg.id), channel_id=str(channel.id))

    async def _bottom_check_loop(self) -> None:
        # This task is created (in setup_hook) before the gateway's READY
        # event necessarily fires, so self.guilds can still be empty on the
        # very first tick - wait for it, or the intro/reconcile checks below
        # would silently no-op once and then not retry for a full interval.
        await self.wait_until_ready()
        self._was_ready = True
        try:
            print("\n".join(self.startup_report()))
        except Exception as exc:
            print(f"Start-up report failed: {exc}")
        while True:
            try:
                await self._ensure_channel_intro()
            except Exception as exc:
                print(f"Channel intro check failed: {exc}")
            try:
                await self._reconcile_everything()
            except Exception as exc:
                print(f"Reconciliation pass failed: {exc}")
            try:
                await self._enforce_bottom_position()
            except Exception as exc:
                print(f"Bottom-position check failed: {exc}")
            try:
                await self._cleanup_expired_dm_reminders()
            except Exception as exc:
                print(f"DM reminder cleanup failed: {exc}")
            await asyncio.sleep(self._bottom_check_interval)

    def _extract_bug_id_from_message(self, message: discord.Message) -> Optional[str]:
        if not message.embeds:
            return None
        for field in message.embeds[0].fields:
            if field.name == "Bug ID":
                return str(field.value).strip("`")
        return None

    async def _scan_and_reconcile_channel(self) -> None:
        """Walk the ENTIRE bug channel (not just messages this process already
        knows about) so the bot self-heals from anything that leaves a stray
        message behind: a bug removed/archived by a means that didn't clean up
        its message, a fixed bug past its 7-day retention window, or multiple
        message copies of the same bug id left over from some interrupted
        repost. Anything not currently a legitimate open bug, or a fixed bug
        still within its retention window, gets deleted; if more than one
        message exists for a bug that IS legitimate, only the one the database
        already considers canonical (its recorded message_id) is kept.
        """
        if not self.guilds:
            return
        channel = self._resolve_main_channel(self.guilds[0])
        if channel is None:
            return

        messages_by_bug_id: Dict[str, List[discord.Message]] = {}
        async for msg in channel.history(limit=None):
            if self.user is None or msg.author.id != self.user.id:
                continue
            bug_id = self._extract_bug_id_from_message(msg)
            if bug_id is None:
                continue
            messages_by_bug_id.setdefault(bug_id, []).append(msg)

        removed = 0
        for bug_id, messages in messages_by_bug_id.items():
            bug = get_bug(bug_id)
            should_be_visible = bool(bug and (bug["status"] == "open" or closed_bug_visible(bug)))

            keep_id: Optional[str] = None
            if should_be_visible:
                canonical = next((m for m in messages if str(m.id) == str(bug.get("message_id"))), None)
                if canonical:
                    keep_id = str(canonical.id)
                else:
                    newest = max(messages, key=lambda m: m.id)
                    keep_id = str(newest.id)
                    update_bug_fields(bug_id, message_id=keep_id, channel_id=str(channel.id))

            for msg in messages:
                if str(msg.id) == keep_id:
                    continue
                try:
                    await msg.delete()
                    removed += 1
                except Exception as exc:
                    print(f"Failed to remove stray/duplicate bug message {msg.id} (bug {bug_id}): {exc}")

            if not should_be_visible and bug and bug.get("message_id"):
                update_bug_fields(bug_id, message_id=None)

        if removed:
            print(f"Debugarr: channel scan removed {removed} stray/expired/duplicate bug message(s) from #{channel.name}")

    async def _ensure_channel_intro(self) -> None:
        """A new member exploring channels for the first time - or returning
        after a long time away - should immediately understand what this
        channel is and how to use it, without having to scroll or ask.
        Discord has no "unremovable message" primitive, so this uses the two
        real mechanisms that get closest: the channel Topic (plain-text
        metadata shown under the channel name on every visit, not a message
        at all, so ordinary message deletion can't touch it - only someone
        with Manage Channels can change it) and a pinned embed with the fuller
        explanation, which self-heals here if it's ever missing (unpinned,
        deleted, or this is the first run).
        """
        if not self.guilds:
            return
        channel = self._resolve_main_channel(self.guilds[0])
        if channel is None:
            return

        if channel.topic != CHANNEL_TOPIC_TEXT:
            if getattr(channel.permissions_for(channel.guild.me), "manage_channels", False):
                try:
                    await channel.edit(topic=CHANNEL_TOPIC_TEXT, reason="Debugarr channel intro")
                except Exception as exc:
                    print(f"Failed to set #{channel.name} topic: {exc}")
            elif not self._topic_warned:
                print(f"Debugarr: #{channel.name} keeps its own topic; the bot sets its topic only with "
                      "the Manage Channels permission there")
                self._topic_warned = True

        def _is_intro(message: discord.Message) -> bool:
            return (
                self.user is not None
                and message.author.id == self.user.id
                and bool(message.embeds)
                and message.embeds[0].title == CHANNEL_INTRO_EMBED_TITLE
            )

        # One intro, edited in place: the pinned one, else the newest found.
        # Copies left by earlier runs are deleted.
        intros: List[discord.Message] = []
        try:
            intros = [pinned async for pinned in channel.pins() if _is_intro(pinned)]
        except Exception as exc:
            print(f"Failed to fetch pins in #{channel.name}: {exc}")
        try:
            async for msg in channel.history(limit=500):
                if _is_intro(msg) and all(msg.id != known.id for known in intros):
                    intros.append(msg)
        except Exception as exc:
            print(f"Failed to search #{channel.name} history for an existing intro message: {exc}")
        intro_message = intros[0] if intros else None
        for extra in intros[1:]:
            try:
                await extra.delete()
                print(f"Debugarr: deleted a second copy of the channel intro in #{channel.name}")
            except Exception as exc:
                print(f"Failed to delete a second copy of the channel intro in #{channel.name}: {exc}")

        can_pin = bool(getattr(channel.permissions_for(channel.guild.me), "pin_messages", False))
        pinned = bool(intro_message is not None and intro_message.pinned)
        embed = build_channel_intro_embed(pinned=pinned or can_pin)
        try:
            if intro_message is None:
                intro_message = await channel.send(embed=embed)
            elif intro_message.embeds[0].description != embed.description:
                await intro_message.edit(embed=embed)
        except Exception as exc:
            print(f"Failed to post or update the channel intro in #{channel.name}: {exc}")
            return
        if pinned:
            return
        if not can_pin:
            if not self._intro_pin_warned:
                print(f"Debugarr: the channel intro in #{channel.name} stays unpinned until the bot has the "
                      "Pin Messages permission there")
                self._intro_pin_warned = True
            return
        try:
            await intro_message.pin(reason="Debugarr channel intro")
            print(f"Debugarr: pinned the channel intro in #{channel.name}")
        except Exception as exc:
            print(f"Could not pin the channel intro in #{channel.name}: {exc}")
            return
        await self._delete_pin_notice(channel, intro_message.id)

    async def _delete_pin_notice(self, channel: Any, message_id: int) -> None:
        """Discord posts "<bot> pinned a message" when the intro is pinned;
        the channel stays a clean bug board without it."""
        try:
            async for msg in channel.history(limit=10):
                reference = getattr(msg, "reference", None)
                if (msg.type == discord.MessageType.pins_add
                        and getattr(reference, "message_id", None) == message_id):
                    await msg.delete()
                    return
        except Exception as exc:
            print(f"Could not remove the pin notice in #{channel.name}: {exc}")

    async def _enforce_bottom_position(self) -> None:
        """Periodic check: once something else has sat below the bug block
        for longer than the grace period, bump the whole block back to the
        very bottom of the channel."""
        if not self.guilds:
            return
        channel = self._resolve_main_channel(self.guilds[0])
        if channel is None:
            return

        open_bugs = list_open_bugs_ordered()
        if not open_bugs:
            return

        tracked_ids = {b["message_id"] for b in open_bugs if b.get("message_id")}

        last_message = None
        async for msg in channel.history(limit=1):
            last_message = msg
        if last_message is None:
            return

        if str(last_message.id) in tracked_ids:
            return

        age = discord.utils.utcnow() - last_message.created_at
        if age < self._bottom_grace:
            return

        await self._repost_all_open_bugs(channel, open_bugs)

    async def _reassert_bug_order(self, channel: Optional[discord.TextChannel] = None) -> bool:
        """Every open bug should have exactly one message, contiguous and in
        creation order, wherever that block currently sits in the channel.
        Run at startup and right after a new bug is reported (in addition to
        the periodic bottom-of-channel check above, which handles bumping the
        whole block back down after something else has sat below it for the
        grace period). If the order/contiguity is wrong - including a brand
        new bug that has no message yet - wipe and resend every open bug in
        order. Returns True if a repost happened.
        """
        if channel is None:
            if not self.guilds:
                return False
            channel = self._resolve_main_channel(self.guilds[0])
            if channel is None:
                return False

        open_bugs = list_open_bugs_ordered()
        if not open_bugs:
            return False

        posted = [bug for bug in open_bugs if bug.get("message_id")]
        unposted = [bug for bug in open_bugs if not bug.get("message_id")]
        if unposted and open_bugs[:len(posted)] == posted:
            # Only the newest reports lack a card: when the existing cards end
            # the channel, the new ones are simply added below them.
            last_message = None
            async for msg in channel.history(limit=1):
                last_message = msg
            at_bottom = not posted or (last_message is not None and str(last_message.id) == str(posted[-1]["message_id"]))
            if at_bottom:
                for bug in unposted:
                    await self._send_bug_card(channel, bug)
                return False
        if unposted:
            correctly_ordered = False
        else:
            expected_ids = [str(bug["message_id"]) for bug in open_bugs]
            history_limit = max(100, len(open_bugs) * 5 + 20)
            recent = [msg async for msg in channel.history(limit=history_limit)]
            recent.reverse()  # oldest -> newest
            recent_ids = [str(msg.id) for msg in recent]
            # The bug messages must appear as a contiguous, correctly-ordered
            # run somewhere in that history.
            correctly_ordered = "|".join(expected_ids) in "|".join(recent_ids)

        if correctly_ordered:
            return False

        await self._repost_all_open_bugs(channel, open_bugs)
        return True
