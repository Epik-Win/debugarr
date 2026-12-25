"""Buttons, menus and forms in the admin's DMs, reporter updates, topics and slash commands."""
import asyncio
import json
import os
from types import SimpleNamespace
from unittest import mock

import debugarr.bot
import debugarr.store
import debugarr.ui
import debugarr.util
from debugarr import issues
from test_bug_board import BoardSetup

ADMIN = 42


class Response:
    def __init__(self):
        self.sent, self.modal, self.edited, self.deferred = [], None, None, False

    async def send_message(self, content=None, **kwargs):
        self.sent.append((content, kwargs))

    async def send_modal(self, modal):
        self.modal = modal

    async def edit_message(self, **kwargs):
        self.edited = kwargs

    async def defer(self, **kwargs):
        self.deferred = True


class Followup:
    def __init__(self):
        self.sent = []

    async def send(self, content=None, **kwargs):
        self.sent.append(content)


def interaction(user_id=ADMIN, content="Review text"):
    return SimpleNamespace(user=SimpleNamespace(id=user_id, name="someone"), response=Response(),
                           followup=Followup(), message=SimpleNamespace(content=content))


async def submit(modal, *answers):
    for text_input, answer in zip(modal._inputs, answers):
        text_input._value = answer
    done = interaction()
    await modal.on_submit(done)
    await asyncio.sleep(0)
    return done


def report(**overrides):
    payload = {
        "source": "music-app", "issue_id": "song-1", "title": "Song needs a look",
        "subject": "Ilo Marsh – Harbor", "problem": "unknown album",
        "evidence": {"catalogue": [{"album": "Lantern"}]},
        "fix": {"fields": [{"name": "album", "current": "", "required": True},
                           {"name": "title", "current": "Harbor", "required": True}]},
    }
    payload.update(overrides)
    return payload


class AdminButtonTests(BoardSetup):
    async def asyncSetUp(self):
        os.environ["DISCORD_ADMIN_USER_ID"] = str(ADMIN)
        self.addCleanup(os.environ.pop, "DISCORD_ADMIN_USER_ID", None)
        await super().asyncSetUp()

    # --- custom ids ----------------------------------------------------------

    def test_every_custom_id_fits_discord_and_is_found_again(self):
        review_id, command = "R" + "X" * 63, "c" * 24
        for item, custom_id in (
            (debugarr.ui.ReviewButton, f"dbg:rv:{review_id}:{command}"),
            (debugarr.ui.BugActionButton, "dbg:bug:remove:a1b2c3d4e5f6"),
            (debugarr.ui.IssueActionButton, "dbg:issue:retry:IABCDEFGHIJ"),
            (debugarr.ui.DismissButton, "dbg:note:N0A1B2C"),
            (debugarr.ui.TaskPicker, "dbg:task:123456789012"),
        ):
            self.assertLessEqual(len(custom_id), 100)
            self.assertIsNotNone(item.__discord_ui_compiled_template__.fullmatch(custom_id), custom_id)

    # --- bugs ------------------------------------------------------------------

    async def test_only_the_admin_can_press_a_bug_button(self):
        bug = await self.post()
        stranger = interaction(user_id=7)
        await self.bot.on_bug_button(stranger, "fixed", bug["id"])
        self.assertIsNone(stranger.response.modal)
        self.assertIn("Only the admin", stranger.response.sent[0][0])

    async def test_fixed_asks_what_was_fixed_and_closes_the_bug(self):
        bug = await self.post()
        pressed = interaction()
        await self.bot.on_bug_button(pressed, "fixed", bug["id"])
        done = await submit(pressed.response.modal, "Restarted the transcoder")
        closed = debugarr.store.get_bug(bug["id"])
        self.assertEqual((closed["status"], closed["fix_description"]), ("fixed", "Restarted the transcoder"))
        self.assertIn("marked fixed", done.followup.sent[0])
        self.assertEqual(self.told, [(bug["id"], "fixed", "Restarted the transcoder")])

    async def test_remove_asks_first(self):
        bug = await self.post()
        pressed = interaction()
        await self.bot.on_bug_button(pressed, "remove", bug["id"])
        content, kwargs = pressed.response.sent[0]
        self.assertIn("for good?", content)
        self.assertIsNotNone(debugarr.store.get_bug(bug["id"]))
        confirmed = interaction()
        await kwargs["view"].children[0].callback(confirmed)
        self.assertIsNone(debugarr.store.get_bug(bug["id"]))

    def test_the_admin_dm_has_the_bug_buttons_and_a_link(self):
        view = debugarr.ui.build_admin_bug_view({"id": "a1b2c3d4", "status": "open"}, "https://discord.com/x")
        labels = [getattr(item, "item", item).label for item in view.children]
        self.assertEqual(labels, ["Fixed", "Close without a fix", "Remove", "Open card"])

    # --- reporter updates ----------------------------------------------------

    async def test_the_reporter_is_told_once_and_never_the_admin_or_seerr(self):
        sent = []
        bot = self.make_bot()
        del bot._tell_reporter      # the real one
        user = SimpleNamespace(send=lambda text: _record(sent, ("discord", text)))
        bot.get_user = lambda ident: user

        async def telegram(chat_id, text):
            sent.append(("telegram", chat_id, text))

        bot._telegram_send = telegram
        await bot._tell_reporter({"id": "a", "title": "Plex stops", "reporter_discord_id": "77"}, "fixed", "Done")
        await bot._tell_reporter({"id": "b", "title": "Late", "reporter_discord_id": "telegram:55"}, "resolved", None)
        await bot._tell_reporter({"id": "c", "title": "Seerr", "reporter_discord_id": None}, "fixed", None)
        await bot._tell_reporter({"id": "d", "title": "Mine", "reporter_discord_id": str(ADMIN)}, "fixed", None)
        self.assertEqual(sent[0], ("discord", "✅ Your report “Plex stops” was fixed: Done Thanks for reporting it!"))
        self.assertEqual(sent[1][:2], ("telegram", 55))
        self.assertIn("closed without a fix", sent[1][2])
        self.assertEqual(len(sent), 2)

    async def test_reporter_updates_can_be_turned_off(self):
        bot = self.make_bot(REPORTER_UPDATES="false")
        del bot._tell_reporter
        bot.get_user = lambda ident: self.fail("no message expected")
        await bot._tell_reporter({"id": "a", "title": "t", "reporter_discord_id": "77"}, "fixed", None)

    async def test_closing_twice_tells_the_reporter_once(self):
        bug = await self.post()
        await self.bot._close_bug(bug, "fixed")
        await self.bot._close_bug(debugarr.store.get_bug(bug["id"]), "resolved")
        await asyncio.sleep(0)
        self.assertEqual([t[1] for t in self.told], ["fixed"])

    # --- topics --------------------------------------------------------------

    def test_topics_come_from_the_setting_or_a_default_list(self):
        self.assertEqual(list(debugarr.store.parse_report_topics("")), list(debugarr.store.DEFAULT_REPORT_TOPICS))
        self.assertEqual(debugarr.store.parse_report_topics("Movies & TV=plex, sonarr;Music=lidarr;Other="),
                         {"Movies & TV": ["plex", "sonarr"], "Music": ["lidarr"], "Other": []})

    async def test_a_topic_with_containers_collects_their_logs_without_the_ai(self):
        bot = self.make_bot(REPORT_TOPICS="Music=lidarr,navidrome;Other=",
                            KNOWN_CONTAINERS="a,b,c,d,e", LOCAL_AI_BASE="http://ai.invalid/v1", LOCAL_AI_MODEL="m")
        bug = await bot._post_new_bug(SimpleNamespace(id=1), source="slash", reporter_discord_id="5",
                                      reporter_label="Nuri Teal", title="No sound", description="x", topic="Music")
        calls = []
        bot._ask_ai = mock.AsyncMock()
        with mock.patch.object(debugarr.bot, "capture_container_logs",
                               side_effect=lambda *args: calls.append(args[0]) or True):
            await debugarr.bot.DebugarrClient._collect_slash_diagnostics(bot, bug["id"])
        bot._ask_ai.assert_not_awaited()
        self.assertEqual(calls, ["lidarr", "navidrome"])
        self.assertEqual(debugarr.ui.build_bug_embed(debugarr.store.get_bug(bug["id"])).fields[0].name, "About")

    async def test_an_unknown_topic_is_not_stored(self):
        bug = await self.post(topic="Something invented")
        self.assertIsNone(bug["topic"])

    # --- reviews and notifications ---------------------------------------------

    async def test_a_review_button_records_the_choice_and_disables_the_buttons(self):
        conn = debugarr.store.get_connection()
        actions = [{"command": "replace", "description": "Replace"}, {"command": "keep", "description": "Keep"}]
        conn.execute("INSERT INTO integration_reviews (review_id, source, title, summary, details, actions, created_at) "
                     "VALUES ('LS-1234', 'library-scanner', 't', 's', '{}', ?, ?)",
                     (json.dumps(actions), debugarr.util.utcnow_iso()))
        conn.commit()
        conn.close()
        pressed = interaction()
        await self.bot.on_review_button(pressed, "LS-1234", "keep")
        self.assertTrue(pressed.response.edited["content"].endswith("✅ You chose `keep`."))
        self.assertTrue(all(item.item.disabled for item in pressed.response.edited["view"].children))
        again = interaction()
        await self.bot.on_review_button(again, "LS-1234", "replace")
        self.assertIn("already decided", again.response.sent[0][0])

    async def test_dismiss_removes_the_notification(self):
        self.bot._dismiss_code = mock.AsyncMock(return_value="🧹 Dismissed")
        pressed = interaction()
        await self.bot.on_dismiss_button(pressed, "N0A1B2C")
        self.bot._dismiss_code.assert_awaited_once_with("N0A1B2C")
        self.assertEqual(pressed.followup.sent, ["🧹 Dismissed"])

    # --- issues ----------------------------------------------------------------

    def save_issue(self, status="needs_person", **overrides):
        conn = debugarr.store.get_connection()
        try:
            issue = issues.save_report(conn, issues.validate_report(report(**overrides)))
            issues.update(conn, issue, None, status=status)
            return issues.get(conn, issue["source"], issue["issue_id"])
        finally:
            conn.close()

    async def test_the_menu_lists_only_what_needs_the_admin(self):
        waiting = self.save_issue()
        fixed = self.save_issue(status="fixed", issue_id="song-2")
        view = debugarr.ui.build_task_view(waiting["task_id"], [waiting, fixed])
        options = view.children[0].item.options
        self.assertEqual([o.value for o in options], [waiting["code"]])
        self.assertLessEqual(len(options[0].label), 100)
        self.assertIsNone(debugarr.ui.build_task_view(1, [fixed]))

    async def test_picking_an_issue_shows_it_with_its_buttons(self):
        issue = self.save_issue()
        picked = interaction()
        await self.bot.on_issue_picked(picked, issue["code"])
        content, kwargs = picked.response.sent[0]
        self.assertIn("Use the buttons below", content)
        self.assertEqual([i.item.label for i in kwargs["view"].children], ["Set the values", "Done"])

    async def test_the_values_form_starts_from_the_current_values_and_sends_them(self):
        issue = self.save_issue()
        pressed = interaction()
        await self.bot.on_issue_button(pressed, "set", issue["code"])
        modal = pressed.response.modal
        self.assertEqual([i.label for i in modal._inputs], ["album", "title"])
        self.assertEqual(modal._inputs[1].default, "Harbor")
        done = await submit(modal, "Lantern", "Harbor")
        saved = self.bot._issue_by_code(issue["code"])
        self.assertEqual((saved["status"], saved["solution"]), ("fix_ready", {"album": "Lantern", "title": "Harbor"}))
        self.assertIn("Sent to music-app", done.followup.sent[0])

    async def test_done_closes_the_issue(self):
        issue = self.save_issue()
        pressed = interaction()
        await self.bot.on_issue_button(pressed, "done", issue["code"])
        self.assertEqual(self.bot._issue_by_code(issue["code"])["status"], "closed")

    # --- slash commands --------------------------------------------------------

    async def test_admin_commands_are_hidden_from_members_and_search_bugs(self):
        bot = self.make_bot()
        bot.tree.sync = mock.AsyncMock(return_value=[])
        with mock.patch.object(asyncio, "create_task", side_effect=lambda coro: coro.close()):
            await bot.setup_hook()
        commands = {c.name: c for c in bot.tree.get_commands()}
        self.assertEqual(set(commands), {"report-bug", "fixed-bug", "resolve-bug", "reopen-bug"})
        for name in ("fixed-bug", "resolve-bug", "reopen-bug"):
            self.assertTrue(commands[name].default_permissions.manage_guild, name)
            self.assertTrue(commands[name]._params["bug_id"].autocomplete, name)
            self.assertTrue(commands[name].guild_only, name)
        self.assertIsNone(commands["report-bug"].default_permissions)
        search = commands["resolve-bug"]._params["bug_id"].autocomplete
        await self.post("Plex buffers")
        member = SimpleNamespace(guild=SimpleNamespace(owner_id=1), user=SimpleNamespace(
            id=7, name="member", guild_permissions=SimpleNamespace(administrator=False)))
        self.assertEqual(await search(member, ""), [])
        admin = SimpleNamespace(guild=SimpleNamespace(owner_id=1), user=SimpleNamespace(
            id=ADMIN, name="admin", guild_permissions=SimpleNamespace(administrator=True)))
        self.assertEqual(len(await search(admin, "plex")), 1)
        about = commands["report-bug"]._params["about"]
        self.assertEqual([c.name for c in about.choices], list(debugarr.store.DEFAULT_REPORT_TOPICS))
        self.assertFalse(about.required)

    async def test_autocomplete_finds_bugs_by_id_or_title(self):
        first = await self.post("Plex buffers")
        await self.post("Seerr search fails")
        found = debugarr.ui.bug_choices(debugarr.store.list_open_bugs_ordered(), "plex")
        self.assertEqual([c.value for c in found], [first["id"]])


async def _record(sent, item):
    sent.append(item)
