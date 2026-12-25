"""The bug board: posting reports, votes, closing bugs and what members see."""
import asyncio
import datetime
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer

import debugarr.bot
import debugarr.diagnostics
import debugarr.seerr
import debugarr.store
import debugarr.ui
import debugarr.util

SECRET = "test-secret"
HOOK_SECRET = "hook-secret"
UTC = datetime.timezone.utc


class Card:
    def __init__(self, ident, channel, embed=None, view=None):
        self.id, self.channel, self.embed, self.view = ident, channel, embed, view

    async def delete(self):
        self.channel.messages.remove(self)
        self.channel.deleted.append(self.id)

    async def edit(self, embed=None, view=None):
        self.embed, self.view = embed, view


class Channel:
    """A text channel that keeps its messages oldest first."""

    def __init__(self):
        self.id, self.name = 555, "bug-reports"
        self.guild = SimpleNamespace(id=1)
        self.messages, self.deleted, self.next_id = [], [], 100

    async def send(self, embed=None, view=None):
        self.next_id += 1
        card = Card(self.next_id, self, embed, view)
        self.messages.append(card)
        return card

    async def fetch_message(self, ident):
        for message in self.messages:
            if message.id == ident:
                return message
        raise LookupError(ident)

    async def _iterate(self, items):
        for item in items:
            yield item

    def history(self, limit=100):
        return self._iterate(list(reversed(self.messages))[:limit])


class BoardSetup(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.env = {"API_SECRET": SECRET, "DISCORD_GUILD_ID": "1", "SEERR_WEBHOOK_SECRET": HOOK_SECRET}
        for patch in (
            mock.patch.object(debugarr.store, "DEFAULT_DATA_DIR", Path(folder.name)),
            mock.patch.dict(os.environ, self.env),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        for name in ("LOCAL_AI_BASE", "LOCAL_AI_MODEL"):
            os.environ.pop(name, None)
        debugarr.store.init_db()
        self.channel = Channel()
        self.dms, self.seerr, self.retired, self.told = [], [], [], []
        self.bot = self.make_bot()

    def make_bot(self, **env):
        with mock.patch.dict(os.environ, env):
            bot = debugarr.bot.DebugarrClient()
        bot._resolve_main_channel = lambda guild: self.channel if guild is not None else None
        bot.get_guild = lambda ident: SimpleNamespace(id=ident)
        bot.get_channel = lambda ident: self.channel

        async def dm(text):
            self.dms.append(text)
            return SimpleNamespace(id=900 + len(self.dms))

        async def seerr(bug, status):
            self.seerr.append((bug["id"], status))

        async def retire(bug):
            self.retired.append(bug["id"])

        async def nothing(*args, **kwargs):
            return None

        async def tell(bug, status, note):
            self.told.append((bug["id"], status, note))

        bot._dm_admin = dm
        bot._tell_reporter = tell
        bot._sync_seerr_status = seerr
        bot._retire_bug_dm = retire
        bot._reconcile_everything = nothing
        bot._notify_admin_new_bug = nothing
        bot._diagnose = nothing
        return bot

    async def post(self, title="Plex stops", **kwargs):
        bug = await self.bot._post_new_bug(
            SimpleNamespace(id=1), source="slash", reporter_discord_id="42",
            reporter_label="Sora Vale", title=title, description="It stops after a minute.", **kwargs)
        await asyncio.sleep(0)
        return bug


class BoardTests(BoardSetup):
    # --- posting -----------------------------------------------------------

    async def test_new_reports_are_added_below_without_re_posting_the_others(self):
        first = await self.post("First")
        second = await self.post("Second")
        self.assertEqual(self.channel.deleted, [])
        self.assertEqual([m.id for m in self.channel.messages],
                         [int(debugarr.store.get_bug(first["id"])["message_id"]),
                          int(debugarr.store.get_bug(second["id"])["message_id"])])

    async def test_when_other_messages_sit_below_the_cards_they_are_posted_again_in_order(self):
        first = await self.post("First")
        await self.channel.send()          # a member's message below the board
        second = await self.post("Second")
        cards = [m for m in self.channel.messages if m.embed is not None]
        self.assertEqual([c.embed.title for c in cards], ["🐛 First", "🐛 Second"])
        self.assertEqual(self.channel.messages[-1].embed.title, "🐛 Second")
        self.assertIn(int(first["message_id"]), self.channel.deleted)
        self.assertNotEqual(debugarr.store.get_bug(second["id"])["message_id"], None)

    async def test_without_the_bug_channel_nothing_is_stored_and_the_admin_is_told(self):
        bug = await self.bot._post_new_bug(None, source="slash", reporter_discord_id="42",
                                           reporter_label="Sora Vale", title="Lost", description="x")
        await asyncio.sleep(0)
        self.assertIsNone(bug)
        self.assertEqual(debugarr.store.list_open_bugs_ordered(), [])
        self.assertEqual(len(self.dms), 1)
        self.assertIn("could not be posted", self.dms[0])

    async def test_a_very_long_report_still_gets_a_card_within_discord_limits(self):
        bug = await self.post("T" * 500)
        embed = self.channel.messages[-1].embed
        self.assertLessEqual(len(embed.title), 256)
        self.assertTrue(embed.title.endswith("…"))
        self.assertEqual(len(debugarr.store.get_bug(bug["id"])["title"]), 200)

    async def test_a_card_that_fails_to_post_does_not_stop_the_next_one(self):
        failing = self.channel.send

        async def refuse_once(embed=None, view=None):
            self.channel.send = failing
            raise RuntimeError("Discord said no")

        self.channel.send = refuse_once
        first = await self.post("First")
        self.assertIsNone(debugarr.store.get_bug(first["id"])["message_id"])
        await self.post("Second")           # the first card is tried again, in order
        titles = [m.embed.title for m in self.channel.messages]
        self.assertEqual(titles, ["🐛 First", "🐛 Second"])

    # --- votes -----------------------------------------------------------------

    async def test_vote_buttons_count_from_the_database_and_survive_a_repost(self):
        bug = await self.post()
        debugarr.store.toggle_vote(bug["id"], "1", "up")
        debugarr.store.toggle_vote(bug["id"], "2", "up")
        debugarr.store.toggle_vote(bug["id"], "3", "down")
        debugarr.store.toggle_vote(bug["id"], "3", "up")      # switches
        debugarr.store.toggle_vote(bug["id"], "2", "up")      # takes it back
        view = debugarr.ui.build_bug_view(debugarr.store.get_bug(bug["id"]))
        self.assertEqual([item.item.label for item in view.children], ["2", "0"])
        await self.bot._repost_all_open_bugs(self.channel, debugarr.store.list_open_bugs_ordered())
        reposted = self.channel.messages[-1].view
        self.assertEqual([item.item.label for item in reposted.children], ["2", "0"])

    async def test_closed_bugs_cannot_be_voted_on(self):
        bug = await self.post()
        closed = await self.bot._close_bug(bug, "fixed", "Restarted the transcoder")
        view = debugarr.ui.build_bug_view(closed)
        self.assertTrue(all(item.item.disabled for item in view.children))

    def test_a_vote_button_is_found_again_after_a_restart(self):
        match = debugarr.ui.VoteButton.__discord_ui_compiled_template__.fullmatch("debugarr:vote:down:a1b2c3d4")
        self.assertEqual((match["direction"], match["bug_id"]), ("down", "a1b2c3d4"))

    # --- closing -----------------------------------------------------------

    async def test_resolved_bugs_are_handled_like_fixed_ones(self):
        bug = await self.post()
        debugarr.store.update_bug_fields(bug["id"], seerr_issue_id="7")
        closed = await self.bot._close_bug(debugarr.store.get_bug(bug["id"]), "resolved", "Not a bug")
        await asyncio.sleep(0)
        self.assertEqual(closed["status"], "resolved")
        self.assertEqual(self.retired, [bug["id"]])
        self.assertEqual(self.seerr, [(bug["id"], "resolved")])
        embed = debugarr.ui.build_bug_embed(closed)
        self.assertEqual(embed.fields[0].name, "Closed because")
        self.assertIn("will be removed from this channel", embed.footer.text)
        self.assertTrue(debugarr.store.closed_bug_visible(closed))
        later = datetime.datetime.now(UTC) + datetime.timedelta(days=8)
        self.assertFalse(debugarr.store.closed_bug_visible(closed, later))

    async def test_closed_bugs_are_archived_after_seven_days(self):
        bug = await self.post()
        await self.bot._close_bug(bug, "resolved")
        old = (datetime.datetime.now(UTC) - datetime.timedelta(days=8)).isoformat()
        debugarr.store.update_bug_fields(bug["id"], resolved_at=old)
        await self.bot._cleanup_expired_fixed_bugs()
        self.assertEqual(debugarr.store.get_bug(bug["id"])["status"], "archived")
        self.assertEqual(self.channel.messages, [])

    # --- diagnostics -------------------------------------------------------

    async def test_without_a_local_ai_diagnostics_never_wait_for_one(self):
        bot = self.make_bot(KNOWN_CONTAINERS="plex,sonarr,radarr,seerr")
        self.assertFalse(bot._issue_ai)
        bug = await self.post()
        bot._ask_ai = mock.AsyncMock()
        await debugarr.bot.DebugarrClient._collect_slash_diagnostics(bot, bug["id"])
        bot._ask_ai.assert_not_awaited()
        self.assertEqual(debugarr.store.get_bug(bug["id"])["diagnostics_status"], "no_ai")

    async def test_no_containers_means_diagnostics_are_off(self):
        bot = self.make_bot(KNOWN_CONTAINERS="")
        bug = await self.post()
        await debugarr.bot.DebugarrClient._collect_slash_diagnostics(bot, bug["id"])
        self.assertEqual(debugarr.store.get_bug(bug["id"])["diagnostics_status"], "off")
        self.assertIsNone(debugarr.ui.build_bug_embed(debugarr.store.get_bug(bug["id"])).footer.text)

    async def test_a_few_containers_are_all_captured_around_the_report_time(self):
        bot = self.make_bot(KNOWN_CONTAINERS="plex,seerr")
        bug = await self.post()
        calls = []
        with mock.patch.object(debugarr.bot, "capture_container_logs",
                               side_effect=lambda *args: calls.append(args) or True):
            await debugarr.bot.DebugarrClient._collect_slash_diagnostics(bot, bug["id"])
        self.assertEqual([c[0] for c in calls], ["plex", "seerr"])
        self.assertEqual(calls[0][3], debugarr.util.parse_iso(bug["created_at"]))
        self.assertEqual(debugarr.store.get_bug(bug["id"])["diagnostics_status"], "done")

    def test_the_log_window_is_anchored_to_the_report(self):
        reported = datetime.datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
        since, until = debugarr.diagnostics.log_window(reported, 30, now=reported + datetime.timedelta(hours=2))
        self.assertEqual(since, int((reported - datetime.timedelta(minutes=30)).timestamp()))
        self.assertEqual(until, int((reported + debugarr.diagnostics.LOG_CAPTURE_AFTER).timestamp()))

    # --- privacy -------------------------------------------------------------

    def test_an_email_is_never_kept_as_a_reporter_name(self):
        debugarr.store.insert_bug({"id": "abcdef12", "source": "seerr", "reporter_label": "person@example.com",
                              "title": "t", "description": "d", "created_at": debugarr.util.utcnow_iso()})
        debugarr.store.init_db()
        self.assertEqual(debugarr.store.get_bug("abcdef12")["reporter_label"], "Seerr user")


class SeerrAndApiTests(BoardSetup):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.posted = []

        async def post_seerr(*args):
            self.posted.append(args)

        self.bot.post_seerr_bug = post_seerr
        self.client = TestClient(TestServer(self.bot._http_app()))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def test_a_seerr_report_with_only_an_email_shows_no_email(self):
        payload = {"notification_type": "ISSUE_CREATED", "subject": "Movie",
                   "media": {"title": "Movie"},
                   "issue": {"issue_id": "9", "reportedBy_email": "person@example.com"}}
        response = await self.client.post("/debugarr/seerr-webhook", json=payload,
                                          headers={"Authorization": HOOK_SECRET})
        self.assertEqual(response.status, 200)
        await asyncio.sleep(0)
        self.assertEqual(self.posted[0][3], "Seerr user")

    async def test_a_seerr_issue_id_must_be_a_number(self):
        payload = {"notification_type": "ISSUE_CREATED", "subject": "Movie",
                   "issue": {"issue_id": "1/../../user", "reportedBy_username": "Ilo Marsh"}}
        response = await self.client.post("/debugarr/seerr-webhook", json=payload,
                                          headers={"X-Webhook-Secret": HOOK_SECRET})
        self.assertEqual(response.status, 400)
        self.assertEqual(self.posted, [])
        self.assertFalse(debugarr.seerr.update_seerr_issue_status("http://seerr.invalid", "key", "1/../x", "resolved"))

    async def test_the_api_resolves_a_bug(self):
        bug = await self.post()
        response = await self.client.post(f"/api/bugs/{bug['id']}/resolve", json={"reason": "Duplicate"},
                                          headers={"X-API-Key": SECRET})
        self.assertEqual(response.status, 200)
        body = await response.json()
        self.assertEqual((body["status"], body["fix_description"]), ("resolved", "Duplicate"))

    async def test_every_route_is_documented_and_every_documented_path_exists(self):
        from debugarr.api_docs import load_openapi_document
        documented = {(path, method.upper())
                      for path, item in load_openapi_document(self.bot._seerr_webhook_path)["paths"].items()
                      for method in item if method != "parameters"}
        served = {(route.resource.canonical, route.method) for route in self.client.server.app.router.routes()
                  if route.method != "HEAD"}
        # The same operation as PATCH /api/bugs/{bug_id}, for clients that send a POST.
        undocumented = {("/api/bugs/{bug_id}/edit", "POST")}
        self.assertEqual(documented, served - undocumented)

if __name__ == "__main__":
    unittest.main()
