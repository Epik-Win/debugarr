"""The Telegram bot's commands: who may do what, and that they do the same as Discord's."""
import asyncio

import debugarr.store
from debugarr import issues
from test_bug_board import BoardSetup

ADMIN_CHAT, MEMBER_CHAT = 5, 6


def message(chat_id, text):
    return {"chat": {"id": chat_id}, "from": {"id": chat_id, "username": f"user{chat_id}"}, "text": text}


class TelegramTests(BoardSetup):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.bot = self.make_bot(TELEGRAM_BOT_TOKEN="token", TELEGRAM_ADMIN_CHAT_IDS=str(ADMIN_CHAT),
                                 TELEGRAM_ALLOWED_CHAT_IDS=f"{ADMIN_CHAT},{MEMBER_CHAT}")
        self.replies = []

        async def send(chat_id, text):
            self.replies.append((chat_id, text))

        self.bot._telegram_send = send

    async def say(self, chat_id, text):
        await self.bot._handle_telegram_message(message(chat_id, text))
        await asyncio.sleep(0)
        return self.replies[-1][1] if self.replies else None

    async def test_a_member_can_report_and_list_but_not_close(self):
        reply = await self.say(MEMBER_CHAT, "/report_bug Plex stops | It stops after a minute.")
        bug = debugarr.store.list_open_bugs_ordered()[0]
        self.assertIn(f"Report `{bug['id']}` was added", reply)
        self.assertEqual((bug["source"], bug["reporter_label"], bug["reporter_discord_id"]),
                         ("telegram", f"user{MEMBER_CHAT}", f"telegram:{MEMBER_CHAT}"))
        self.assertIn(bug["id"], await self.say(MEMBER_CHAT, "/bugs"))
        self.assertIn("limited to configured Telegram administrators", await self.say(MEMBER_CHAT, f"/fixed_bug {bug['id']}"))
        self.assertEqual(debugarr.store.get_bug(bug["id"])["status"], "open")

    async def test_a_report_needs_a_title_and_a_description(self):
        self.assertIn("Usage: /report_bug", await self.say(MEMBER_CHAT, "/report_bug only a title"))
        self.assertEqual(debugarr.store.list_open_bugs_ordered(), [])

    async def test_the_admin_closes_and_reopens_with_either_spelling(self):
        bug = await self.post()
        self.assertIn("marked fixed", await self.say(ADMIN_CHAT, f"/fixed_bug {bug['id']} Restarted the transcoder"))
        fixed = debugarr.store.get_bug(bug["id"])
        self.assertEqual((fixed["status"], fixed["fix_description"]), ("fixed", "Restarted the transcoder"))
        self.assertEqual(self.told, [(bug["id"], "fixed", "Restarted the transcoder")])
        self.assertIn("reopened", await self.say(ADMIN_CHAT, f"/reopen-bug {bug['id']} It is back"))
        self.assertEqual(debugarr.store.get_bug(bug["id"])["reopen_reason"], "It is back")
        self.assertIn("marked resolved", await self.say(ADMIN_CHAT, f"/resolve-bug@SomeBot {bug['id']} Not a bug"))
        self.assertEqual(debugarr.store.get_bug(bug["id"])["status"], "resolved")
        self.assertIn("No bug found", await self.say(ADMIN_CHAT, "/fixed_bug nope"))

    async def test_the_admin_answers_issues(self):
        conn = debugarr.store.get_connection()
        try:
            issue = issues.save_report(conn, issues.validate_report({
                "source": "music-app", "issue_id": "song-1", "title": "Song needs a look", "problem": "unknown album",
                "fix": {"fields": [{"name": "album", "current": "", "required": True}]}}))
            issues.update(conn, issue, None, status="needs_person")
        finally:
            conn.close()
        self.assertIn(issue["code"], await self.say(ADMIN_CHAT, "/bug issues"))
        self.assertIn("Sent to music-app", await self.say(ADMIN_CHAT, f'/bug set {issue["code"]} album="Lantern"'))
        self.assertEqual(self.bot._issue_by_code(issue["code"])["status"], "fix_ready")
        self.assertIn("limited to configured", await self.say(MEMBER_CHAT, f"/bug done {issue['code']}"))

    async def test_help_lists_the_commands_and_unknown_ones_say_so(self):
        self.assertIn("/report_bug Title | Description", await self.say(MEMBER_CHAT, "/start"))
        self.assertIn("Unknown command", await self.say(ADMIN_CHAT, "/dance"))
