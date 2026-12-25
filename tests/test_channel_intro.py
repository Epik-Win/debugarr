"""The bug channel keeps one intro message: edited in place, pinned when it can be."""
import asyncio
import unittest
from types import SimpleNamespace

import discord

import debugarr.bot
import debugarr.ui

BOT = 7


class Message:
    def __init__(self, ident, channel, pinned=False, description=None, author=BOT):
        self.id, self.channel, self.pinned = ident, channel, pinned
        self.author = SimpleNamespace(id=author)
        self.type, self.reference = discord.MessageType.default, None
        embed = debugarr.ui.build_channel_intro_embed(pinned=True)
        self.embeds = [SimpleNamespace(title=embed.title, description=description or embed.description)]

    async def delete(self):
        self.channel.messages.remove(self)

    async def edit(self, embed):
        self.embeds = [SimpleNamespace(title=embed.title, description=embed.description)]
        self.channel.edited += 1

    async def pin(self, reason=None):
        self.pinned = True
        self.channel.messages.append(PinNotice(500 + len(self.channel.messages), self.channel, self.id))


class PinNotice:
    """What Discord posts in the channel when a message is pinned."""

    def __init__(self, ident, channel, pinned_id):
        self.id, self.channel, self.pinned, self.embeds = ident, channel, False, []
        self.author = SimpleNamespace(id=BOT)
        self.type, self.reference = discord.MessageType.pins_add, SimpleNamespace(message_id=pinned_id)

    async def delete(self):
        self.channel.messages.remove(self)


class Channel:
    name = "bug-reports"
    topic = debugarr.ui.CHANNEL_TOPIC_TEXT

    def __init__(self, can_pin):
        self.messages, self.sent, self.edited = [], 0, 0
        self.guild = SimpleNamespace(me=SimpleNamespace(id=BOT))
        self.can_pin = can_pin

    def permissions_for(self, member):
        return SimpleNamespace(pin_messages=self.can_pin)

    async def _iterate(self, items):
        for item in items:
            yield item

    def pins(self):
        return self._iterate([m for m in self.messages if m.pinned])

    def history(self, limit=100):
        return self._iterate(list(reversed(self.messages))[:limit])

    async def send(self, embed):
        self.sent += 1
        message = Message(100 + self.sent, self, description=embed.description)
        self.messages.append(message)
        return message


def ensure(channel, warned=False):
    client = SimpleNamespace(guilds=[object()], user=SimpleNamespace(id=BOT), _intro_pin_warned=warned,
                             _topic_warned=False, _resolve_main_channel=lambda guild: channel)
    client._delete_pin_notice = lambda *args: debugarr.bot.DebugarrClient._delete_pin_notice(client, *args)
    asyncio.run(debugarr.bot.DebugarrClient._ensure_channel_intro(client))
    return client


class ChannelIntro(unittest.TestCase):
    def test_copies_left_by_earlier_runs_go_and_no_new_one_is_sent(self):
        channel = Channel(can_pin=False)
        channel.messages = [Message(1, channel), Message(2, channel), Message(3, channel),
                            Message(4, channel, author=99)]
        for _ in range(3):
            ensure(channel)
        self.assertEqual([m.id for m in channel.messages], [3, 4])
        self.assertEqual(channel.sent, 0)

    def test_without_the_pin_permission_it_says_so_once_and_does_not_claim_to_be_pinned(self):
        channel = Channel(can_pin=False)
        channel.messages = [Message(1, channel)]
        client = ensure(channel)
        self.assertTrue(client._intro_pin_warned)
        self.assertNotIn("pinned", channel.messages[0].embeds[0].description.split("\\n")[-1])
        self.assertFalse(channel.messages[0].pinned)

    def test_with_the_permission_the_same_message_is_pinned_and_updated(self):
        channel = Channel(can_pin=True)
        channel.messages = [Message(1, channel, description="old words")]
        ensure(channel)
        ensure(channel)
        self.assertEqual(channel.sent, 0)
        self.assertEqual(channel.edited, 1)
        self.assertTrue(channel.messages[0].pinned)

    def test_the_pin_notice_discord_posts_is_removed(self):
        channel = Channel(can_pin=True)
        channel.messages = [Message(1, channel)]
        ensure(channel)
        self.assertEqual([m.id for m in channel.messages], [1])
        self.assertTrue(channel.messages[0].pinned)

    def test_a_topic_it_may_not_change_is_left_alone_and_mentioned_once(self):
        channel = Channel(can_pin=True)
        channel.topic = "Someone else's topic"
        channel.messages = [Message(1, channel)]
        client = ensure(channel)
        self.assertTrue(client._topic_warned)
        self.assertEqual(channel.topic, "Someone else's topic")

    def test_a_channel_without_one_gets_one(self):
        channel = Channel(can_pin=True)
        ensure(channel)
        ensure(channel)
        self.assertEqual(channel.sent, 1)
        self.assertTrue(channel.messages[0].pinned)


if __name__ == "__main__":
    unittest.main()
