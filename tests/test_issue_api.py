"""The issue endpoints and the work behind them, with Discord and the local AI stubbed."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer

import debugarr.bot
import debugarr.store
from debugarr import issues

SECRET = "test-secret"


class FakeMessage:
    def __init__(self, message_id):
        self.id = message_id


def report(**overrides):
    payload = {
        "source": "music-app",
        "issue_id": "song-42",
        "title": "Song metadata needs a look",
        "subject": "Unknown Artist – Rain",
        "problem": "unknown artist",
        "attempts": [{"method": "audio fingerprinting", "result": "no match"}],
        "evidence": {"fingerprints": [{"artist": "Lakeview", "title": "Rain", "album": "Rain"}]},
        "fix": {"fields": [
            {"name": "artist", "current": "", "required": True},
            {"name": "album", "current": "", "required": True},
            {"name": "title", "current": "Rain", "required": True},
        ]},
    }
    payload.update(overrides)
    return payload


def ai_reply(**reply):
    return mock.patch.object(issues, "ask_local_ai", return_value=(True, json.dumps(reply)))


class IssueApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        for patch in (
            mock.patch.object(debugarr.store, "DEFAULT_DATA_DIR", Path(folder.name)),
            mock.patch.dict(os.environ, {"API_SECRET": SECRET, "LOCAL_AI_BASE": "http://ai.invalid/v1",
                                         "LOCAL_AI_MODEL": "test-model", "ISSUE_AI_ATTEMPTS": "2"}),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        debugarr.store.init_db()
        self.bot = debugarr.bot.DebugarrClient()
        self.bot._issue_gather = 0          # single reports end their task right away, unless a test says so
        self.sent, self.deleted, self.confirmed, self.edited = [], [], [], []

        async def dm_all(text, view=None):
            self.sent.append(text)
            return [FakeMessage(1000 + len(self.sent))]

        async def delete(ids):
            if ids:
                self.deleted.append(json.loads(ids))
            return True

        async def edit(ids, text, view=None):
            self.edited.append((json.loads(ids), text))
            return True

        async def confirm(text):
            self.confirmed.append(text)

        self.bot._dm_admin_all = dm_all
        self.bot._delete_admin_dm_messages = delete
        self.bot._edit_admin_dm = edit
        self.bot._issue_confirmation = confirm
        self.client = TestClient(TestServer(self.bot._http_app()))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def call(self, method, path, body=None, status=200):
        response = await self.client.request(method, path, json=body, headers={"X-API-Key": SECRET})
        self.assertEqual(response.status, status, await response.text())
        return await response.json()

    async def issue(self, issue_id="song-42"):
        return await self.call("GET", f"/api/issues/music-app/{issue_id}")

    async def work(self, times=1, **reply):
        with ai_reply(**reply):
            for _ in range(times):
                await self.bot._work_issues()

    async def test_the_api_needs_the_secret(self):
        response = await self.client.post("/api/issues", json=report())
        self.assertEqual(response.status, 403)

    async def test_a_batch_is_one_task_and_gets_one_message_once_settled(self):
        batch = {"source": "music-app", "issues": [
            report(), report(issue_id="song-43", subject="Other – Song"),
            report(issue_id="cover-1", subject="Some Album", title="Album cover missing", fix=None,
                   needs_person="Add a cover in Plex."),
        ]}
        saved = await self.call("POST", "/api/issues/batch", batch)
        self.assertEqual(len({i["task"] for i in saved["issues"]}), 1)

        answers = iter([
            (True, json.dumps({"fixable": True, "values": {"artist": "Lakeview", "album": "Rain"}})),
            (True, json.dumps({"fixable": False, "explanation": "Two artists fit.", "ask": "Which?"})),
        ])
        with mock.patch.object(issues, "ask_local_ai", side_effect=lambda *a: next(answers)):
            await self.bot._work_issues()
        # One fix is still with the integration: nothing is sent yet.
        self.assertEqual(self.sent, [])
        await self.call("POST", "/api/issues/music-app/song-42/result", {"outcome": "fixed", "detail": "tags written"})
        await self.work(times=3, fixable=False, explanation="unused")

        self.assertEqual(len(self.sent), 1)
        text = self.sent[0]
        self.assertIn("music-app: 3 issues worked through** — 1 fixed · 2 need you", text)
        self.assertIn('Unknown Artist – Rain: artist "Lakeview", album "Rain" (local AI)', text)
        self.assertIn("**Album cover missing** (1): Add a cover in Plex.", text)
        self.assertIn("**Song metadata needs a look** (1): the AI asks: Which?", text)
        self.assertIn("`!bug show <code>`", text)
        self.assertLessEqual(len(text), 2000)

    async def test_reports_sent_one_by_one_are_gathered_into_one_task(self):
        self.bot._issue_gather = 300
        await self.call("POST", "/api/issues", report())
        await self.call("POST", "/api/issues", report(issue_id="song-43"))
        await self.work(times=2, fixable=False, explanation="Unclear.")
        self.assertEqual(self.sent, [])              # still gathering
        self.bot._issue_gather = 0
        await self.work(fixable=False, explanation="Unclear.")
        self.assertEqual(len(self.sent), 1)
        self.assertIn("2 issues worked through", self.sent[0])

    async def test_an_unreachable_ai_is_waited_for_and_nobody_is_told(self):
        await self.call("POST", "/api/issues", report())
        with mock.patch.object(issues, "ask_local_ai", return_value=(False, "ConnectionError")):
            await self.bot._work_issues()
            await self.bot._work_issues()
        self.assertEqual((await self.issue())["status"], "waiting_ai")
        self.assertEqual(self.sent, [])

    async def test_the_message_is_edited_as_issues_change_and_removed_when_none_needs_you(self):
        await self.call("POST", "/api/issues/batch", {"source": "music-app", "issues": [
            report(), report(issue_id="song-43", subject="Other – Song")]})
        await self.work(times=2, fixable=False, explanation="Unclear.")
        self.assertEqual(len(self.sent), 1)
        first, second = (await self.issue())["code"], (await self.issue("song-43"))["code"]
        self.assertIn(first, self.sent[0])

        await self.bot._issue_command("done", first, "")
        await self.work(fixable=False, explanation="Unclear.")
        self.assertEqual(len(self.sent), 1)          # edited, never sent again
        self.assertEqual(self.edited[-1][0], ["1001"])
        self.assertNotIn(first, self.edited[-1][1])
        self.assertIn(second, self.edited[-1][1])
        edits = len(self.edited)
        await self.work(fixable=False, explanation="Unclear.")
        self.assertEqual(len(self.edited), edits)    # unchanged text is not edited again

        await self.call("POST", "/api/issues/music-app/song-43/resolve", {"detail": "the song was deleted"})
        await self.work(fixable=False, explanation="Unclear.")
        self.assertEqual(self.deleted, [["1001"]])
        self.assertEqual(len(self.sent), 1)

    async def test_a_task_the_ai_fixed_completely_is_told_once_and_needs_nothing(self):
        await self.call("POST", "/api/issues", report())
        await self.work(fixable=True, values={"artist": "Lakeview", "album": "Rain"})
        await self.call("POST", "/api/issues/music-app/song-42/result", {"outcome": "fixed", "detail": "tags written"})
        await self.work(times=2, fixable=False, explanation="unused")
        self.assertEqual(len(self.sent), 1)
        self.assertIn("1 fixed", self.sent[0])
        self.assertIn("Nothing needs you.", self.sent[0])

    async def test_a_task_closed_before_any_outcome_is_not_told(self):
        await self.call("POST", "/api/issues", report())
        await self.call("POST", "/api/issues/music-app/song-42/resolve", {"detail": "it went away"})
        await self.work(fixable=False, explanation="unused")
        self.assertEqual(self.sent, [])

    async def test_a_fix_the_integration_never_reports_is_told_after_the_wait(self):
        await self.call("POST", "/api/issues", report())
        await self.work(fixable=True, values={"artist": "Lakeview", "album": "Rain"})
        self.assertEqual(self.sent, [])
        self.bot._issue_apply_wait = 0
        await self.work(fixable=False, explanation="unused")
        self.assertEqual(len(self.sent), 1)
        self.assertIn("1 still with music-app", self.sent[0])

    async def test_a_rejected_answer_gets_one_more_try_then_a_person(self):
        await self.call("POST", "/api/issues", report())
        await self.work(fixable=True, values={"artist": "Other Singer", "album": "Loud"})
        self.assertEqual((await self.issue())["status"], "waiting_ai")
        await self.work(fixable=True, values={"artist": "Other Singer", "album": "Loud"})
        self.assertEqual((await self.issue())["status"], "needs_person")
        self.assertIn("appears nowhere in the evidence", self.sent[0])

    async def test_a_failed_ai_fix_goes_back_to_the_ai_then_to_a_person(self):
        await self.call("POST", "/api/issues", report())
        await self.work(fixable=True, values={"artist": "Lakeview", "album": "Rain"})
        failed = await self.call("POST", "/api/issues/music-app/song-42/result",
                                 {"outcome": "failed", "detail": "no release lists it"})
        self.assertEqual(failed["status"], "waiting_ai")
        await self.work(fixable=True, values={"artist": "Lakeview", "album": "Rain"})
        self.assertEqual((await self.issue())["status"], "needs_person")
        self.assertIn('artist "Lakeview", album "Rain" failed: no release lists it', self.sent[0])

    async def test_a_repeated_answer_is_not_asked_for_again(self):
        self.bot._issue_ai_tries = 5
        await self.call("POST", "/api/issues", report())
        await self.work(fixable=True, values={"artist": "Lakeview", "album": "Rain"})
        await self.call("POST", "/api/issues/music-app/song-42/result", {"outcome": "failed", "detail": "no release"})
        asked = []
        with mock.patch.object(issues, "ask_local_ai", side_effect=lambda *a: asked.append(1) or (True, json.dumps(
                {"fixable": True, "candidates": [{"values": {"artist": "lakeview", "album": "Rain"}}]}))):
            for _ in range(3):
                await self.bot._work_issues()
        self.assertEqual((len(asked), (await self.issue())["status"]), (1, "needs_person"))

    async def test_the_administrators_values_get_one_reply_with_the_outcome(self):
        await self.call("POST", "/api/issues", report())
        await self.work(fixable=False, explanation="Unclear.")
        code = (await self.issue())["code"]
        reply = await self.bot._issue_command("set", code, 'artist="Second Singer" album="Rain"')
        self.assertIn("I'll reply here once it has", reply)
        issue = await self.issue()
        self.assertEqual((issue["status"], issue["proposed_by"]), ("fix_ready", "person"))
        self.assertEqual(issue["solution"], {"artist": "Second Singer", "album": "Rain", "title": "Rain"})

        await self.call("POST", "/api/issues/music-app/song-42/result", {"outcome": "failed", "detail": "the file is gone"})
        await self.work(times=2, fixable=False, explanation="unused")
        self.assertEqual(len(self.confirmed), 1)
        self.assertIn('still needs you: artist "Second Singer", album "Rain" failed: the file is gone', self.confirmed[0])

        await self.bot._issue_command("set", code, 'album="Rain"')
        await self.call("POST", "/api/issues/music-app/song-42/result", {"outcome": "fixed", "detail": "tags written"})
        await self.work(times=2, fixable=False, explanation="unused")
        self.assertEqual(len(self.confirmed), 2)
        self.assertIn("fixed", self.confirmed[1])
        self.assertIn("tags written", self.confirmed[1])
        self.assertEqual(len(self.sent), 1)          # the task's message, nothing more

    async def test_retry_show_and_done(self):
        await self.call("POST", "/api/issues", report())
        await self.work(fixable=False, explanation="Unclear.")
        code = (await self.issue())["code"]
        self.assertIn("**What's wrong:** unknown artist", await self.bot._issue_command("show", code, ""))
        self.assertIn("with your hint", await self.bot._issue_command("retry", code, "it is by Second Singer"))
        issue = await self.issue()
        self.assertEqual((issue["status"], issue["history"][-1]["result"]), ("waiting_ai", "it is by Second Singer"))
        await self.work(fixable=True, values={"artist": "Second Singer", "album": "Rain"})
        self.assertEqual((await self.issue())["solution"]["artist"], "Second Singer")

        self.assertIn("Closed", await self.bot._issue_command("done", code, ""))
        self.assertEqual((await self.issue())["status"], "closed")
        self.assertIn("already closed", await self.bot._issue_command("done", code, ""))
        self.assertIsNone(await self.bot._issue_command("done", "IAAAAAA", ""))
        self.assertIn("No issue needs you", self.bot._open_issue_list())

    async def test_a_hint_waits_for_the_integrations_evidence_then_the_ai_uses_it(self):
        await self.call("POST", "/api/issues", report(evidence_for_hints=True))
        await self.work(fixable=False, explanation="Unclear.")
        code = (await self.issue())["code"]
        await self.bot._issue_command("retry", code, 'this song is called "Hold Fast"')
        self.assertEqual((await self.issue())["status"], "waiting_evidence")
        prompts = []

        def ask(base, model, key, system, prompt, timeout):
            prompts.append((system, prompt))
            return True, json.dumps({"fixable": True, "values": {"artist": "Lakeview", "album": "Echoes",
                                                                 "title": "Hold Fast"}})
        with mock.patch.object(issues, "ask_local_ai", side_effect=ask):
            await self.bot._work_issues()                          # the AI waits for the evidence
            self.assertEqual(prompts, [])
            found = {"for_the_hint": {"hint": "Hold Fast", "catalogue": [
                {"artist": "Lakeview", "title": "Hold Fast", "album": "Echoes", "length_seconds": 184}]}}
            issue = await self.call("POST", "/api/issues/music-app/song-42/evidence", {"evidence": found})
            self.assertEqual(issue["status"], "waiting_ai")
            await self.bot._work_issues()
        self.assertIn("hints_from_the_administrator come from the person who knows", prompts[0][0])
        self.assertIn('"Echoes"', prompts[0][1])
        issue = await self.issue()
        self.assertEqual((issue["status"], issue["solution"]["title"], issue["solution"]["album"]),
                         ("fix_ready", "Hold Fast", "Echoes"))
        self.assertIn("looked up evidence for the hint", [e for e in issue["history"] if e["step"] == "evidence"][0]["result"])
        # Evidence only fits an issue waiting for it.
        await self.call("POST", "/api/issues/music-app/song-42/evidence", {"evidence": found}, status=409)

    async def test_a_hint_whose_evidence_never_comes_goes_to_the_ai_after_the_wait(self):
        await self.call("POST", "/api/issues", report(evidence_for_hints=True))
        await self.work(fixable=False, explanation="Unclear.")
        code = (await self.issue())["code"]
        await self.bot._issue_command("retry", code, "it is by Second Singer")
        self.bot._issue_evidence_wait = 0
        await self.work(fixable=True, values={"artist": "Second Singer", "album": "Rain"})
        issue = await self.issue()
        self.assertEqual((issue["status"], issue["solution"]["artist"]), ("fix_ready", "Second Singer"))
        self.assertTrue(any(e["step"] == "no_evidence" for e in issue["history"]))

    async def test_an_integration_that_cannot_look_up_evidence_goes_straight_to_the_ai(self):
        await self.call("POST", "/api/issues", report())
        await self.work(fixable=False, explanation="Unclear.")
        await self.bot._issue_command("retry", (await self.issue())["code"], "it is by Second Singer")
        self.assertEqual((await self.issue())["status"], "waiting_ai")
        await self.call("POST", "/api/issues/music-app/song-42/evidence", {"evidence": {"x": 1}}, status=409)

    async def test_an_issue_without_a_fix_goes_straight_to_a_person(self):
        await self.call("POST", "/api/issues", report(fix=None, needs_person="Add a cover in Plex."))
        with mock.patch.object(issues, "ask_local_ai") as ask:
            await self.bot._work_issues()
            await self.bot._work_issues()
        ask.assert_not_called()
        self.assertEqual(len(self.sent), 1)
        self.assertIn("Add a cover in Plex.", self.sent[0])

    async def test_invalid_requests_are_refused(self):
        await self.call("POST", "/api/issues", {"source": "music-app"}, status=400)
        await self.call("POST", "/api/issues/batch", {"source": "music-app", "issues": []}, status=400)
        await self.call("POST", "/api/issues/batch", {"source": "music-app", "issues": [
            report(source="other-app")]}, status=400)
        await self.call("GET", "/api/issues?status=open", status=400)
        await self.call("POST", "/api/issues", report())
        await self.call("POST", "/api/issues/music-app/song-42/result", {"outcome": "fixed"}, status=409)
        await self.call("POST", "/api/issues/music-app/song-42/result", {"outcome": "failed"}, status=400)
        await self.call("GET", "/api/issues/music-app/other", status=404)
        unknown = await self.call("POST", "/api/issues/music-app/nothing/resolve")
        self.assertFalse(unknown["issue_found"])


if __name__ == "__main__":
    unittest.main()
