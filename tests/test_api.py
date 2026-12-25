"""Keys, errors, health, paging, creating bugs, the Seerr webhook's secret and outgoing events."""
import asyncio
import json
from types import SimpleNamespace
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer

import debugarr.api
import debugarr.events
import debugarr.store
from test_bug_board import HOOK_SECRET, SECRET, BoardSetup

SCOPED = "music-app-key-0123456789"


def issue(source="music-app", issue_id="song-1"):
    return {"source": source, "issue_id": issue_id, "title": "Song needs a look", "problem": "unknown album",
            "needs_person": "Check the album."}


class ApiTests(BoardSetup):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.bot = self.make_bot(API_KEYS=f"music-app={SCOPED}")
        self.events = []
        self.bot._events.emit = lambda event, data: self.events.append((event, data))
        self.client = TestClient(TestServer(self.bot._http_app()))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def call(self, method, path, body=None, key=SECRET, headers=None):
        headers = headers if headers is not None else {"Authorization": f"Bearer {key}"}
        response = await self.client.request(method, path, json=body, headers=headers)
        text = await response.text()
        return response.status, (json.loads(text) if text else None)

    # --- keys ----------------------------------------------------------------

    async def test_the_key_is_accepted_as_bearer_bare_or_in_its_own_header(self):
        for headers in ({"Authorization": f"Bearer {SECRET}"}, {"Authorization": SECRET}, {"X-API-Key": SECRET}):
            status, _ = await self.call("GET", "/api/bugs", headers=headers)
            self.assertEqual(status, 200, headers)
        for headers in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": "Bearer "}):
            status, body = await self.call("GET", "/api/bugs", headers=headers)
            self.assertEqual((status, body["error"]), (403, "forbidden"), headers)

    async def test_an_integration_key_only_acts_for_its_own_source(self):
        status, _ = await self.call("POST", "/api/issues", issue(), key=SCOPED)
        self.assertEqual(status, 200)
        status, body = await self.call("POST", "/api/issues", issue(source="other-app"), key=SCOPED)
        self.assertEqual((status, body["error"]), (403, "wrong_source"))
        status, body = await self.call("GET", "/api/issues/other-app/song-1", key=SCOPED)
        self.assertEqual((status, body["error"]), (403, "wrong_source"))
        status, body = await self.call("POST", "/api/notify", {"message": "hi", "source": "other-app"}, key=SCOPED)
        self.assertEqual((status, body["error"]), (403, "wrong_source"))
        # Its own list needs no source; someone else's is refused.
        await self.call("POST", "/api/issues", issue(source="other-app", issue_id="x-1"))
        status, body = await self.call("GET", "/api/issues", key=SCOPED)
        self.assertEqual([i["source"] for i in body["issues"]], ["music-app"])
        status, body = await self.call("GET", "/api/issues?source=other-app", key=SCOPED)
        self.assertEqual(status, 403)

    async def test_an_integration_key_cannot_touch_bug_reports(self):
        bug = await self.post()
        for method, path in (("GET", "/api/bugs"), ("DELETE", f"/api/bugs/{bug['id']}"),
                             ("GET", f"/api/bugs/{bug['id']}/bundle")):
            status, body = await self.call(method, path, key=SCOPED)
            self.assertEqual((status, body["error"]), (403, "key_scope"), path)
        self.assertIsNotNone(debugarr.store.get_bug(bug["id"]))

    def test_api_keys_must_be_named_and_long_enough(self):
        self.assertEqual(debugarr.api.parse_api_keys("a-b=0123456789abcdef, cd=0123456789abcdefg"),
                         {"a-b": "0123456789abcdef", "cd": "0123456789abcdefg"})
        for bad in ("music=short", "=0123456789abcdef", "Bad Name=0123456789abcdef"):
            with self.assertRaises(ValueError):
                debugarr.api.parse_api_keys(bad)

    # --- errors --------------------------------------------------------------

    async def test_every_error_has_a_code_and_a_message(self):
        cases = (("GET", "/api/bugs/nope", None, 404, "not_found"),
                 ("GET", "/api/nothing-here", None, 404, "not_found"),
                 ("PUT", "/api/bugs", None, 405, "method_not_allowed"),
                 ("GET", "/api/issues?status=bogus", None, 400, "invalid_request"),
                 ("POST", "/api/notify", {}, 400, "invalid_request"),
                 ("GET", "/api/bugs?limit=0", None, 400, "invalid_request"))
        for method, path, body, status, code in cases:
            got, answer = await self.call(method, path, body)
            self.assertEqual((got, answer["error"]), (status, code), path)
            self.assertTrue(answer["message"].strip(), path)

    async def test_an_unexpected_failure_says_nothing_about_its_cause(self):
        with mock.patch.object(debugarr.api, "get_bug", side_effect=RuntimeError("secret detail")):
            status, body = await self.call("GET", "/api/bugs/abc")
        self.assertEqual((status, body["error"]), (500, "internal_error"))
        self.assertNotIn("secret detail", json.dumps(body))

    # --- health and status ---------------------------------------------------------

    async def test_health_needs_no_key_and_tells_nothing_else(self):
        status, body = await self.call("GET", "/health", headers={})
        self.assertEqual((status, body), (503, {"status": "starting"}))
        self.bot.is_ready = lambda: True
        status, body = await self.call("GET", "/health", headers={})
        self.assertEqual((status, body), (200, {"status": "ok"}))

    async def test_status_reports_what_is_on_and_waiting(self):
        await self.post()
        await self.call("POST", "/api/issues", issue())
        status, body = await self.call("GET", "/api/status", key=SCOPED)
        self.assertEqual(status, 200)
        self.assertEqual(body["open_bugs"], 1)
        self.assertEqual(body["features"]["local_ai"], False)
        self.assertEqual(body["features"]["seerr_webhook"], True)
        self.assertEqual(set(body["issues"]), {"waiting_ai", "waiting_evidence", "fix_ready", "needs_person"})
        self.assertRegex(body["version"], r"^\d+\.\d+\.\d+$")

    # --- bugs ------------------------------------------------------------------

    async def test_a_service_can_file_and_change_a_bug(self):
        status, bug = await self.call("POST", "/api/bugs", {"title": "Disk almost full", "description": "92% used",
                                                             "reporter": "Disk monitor"})
        await asyncio.sleep(0)
        self.assertEqual((status, bug["source"], bug["reporter_label"], bug["status"]),
                         (201, "api", "Disk monitor", "open"))
        self.assertNotIn("bundle_path", bug)
        self.assertNotIn("admin_dm_message_id", bug)
        self.assertEqual(bug["has_bundle"], False)
        self.assertIn(("bug.created", mock.ANY), self.events)
        status, changed = await self.call("PATCH", f"/api/bugs/{bug['id']}", {"title": "Disk full"})
        self.assertEqual((status, changed["title"], changed["description"]), (200, "Disk full", "92% used"))
        status, _ = await self.call("PATCH", f"/api/bugs/{bug['id']}", {})
        self.assertEqual(status, 400)
        status, _ = await self.call("POST", "/api/bugs", {"title": "x", "description": "y", "topic": "Invented"})
        self.assertEqual(status, 400)

    async def test_lists_can_be_paged_and_say_how_many_there_are(self):
        for number in range(3):
            await self.post(f"Bug {number}")
        status, body = await self.call("GET", "/api/bugs?status=open,fixed&limit=2&offset=1")
        self.assertEqual((status, body["total"], [b["title"] for b in body["bugs"]]), (200, 3, ["Bug 1", "Bug 2"]))
        status, body = await self.call("GET", "/api/bugs")
        self.assertEqual(len(body["bugs"]), 3)
        for number in range(3):
            await self.call("POST", "/api/issues", issue(issue_id=f"song-{number}"))
        status, body = await self.call("GET", "/api/issues?source=music-app&limit=1&offset=2")
        self.assertEqual((body["total"], [i["issue_id"] for i in body["issues"]]), (3, ["song-2"]))

    async def test_closing_and_reopening_send_events(self):
        bug = await self.post()
        await self.call("POST", f"/api/bugs/{bug['id']}/fixed", {"description": "Restarted"})
        await self.call("POST", f"/api/bugs/{bug['id']}/reopen", {"reason": "Back again"})
        await self.call("DELETE", f"/api/bugs/{bug['id']}")
        self.assertEqual([e[0] for e in self.events], ["bug.created", "bug.fixed", "bug.reopened", "bug.removed"])
        self.assertEqual(self.events[1][1]["fix_description"], "Restarted")

    async def test_events_carry_no_log_lines_and_no_user_ids(self):
        bug = await self.post()
        debugarr.store.toggle_vote(bug["id"], "111222333", "up")
        debugarr.store.update_bug_fields(bug["id"], triage=json.dumps({
            "summary": "Disk full.", "duplicate_of": "a1b2c3d4",
            "lines": [{"container": "plex", "line": "ERROR private log line"}]}))
        await self.call("POST", f"/api/bugs/{bug['id']}/fixed", {})
        sent = json.dumps(self.events[-1][1])
        for private in ("private log line", "111222333", "reporter_discord_id", "triage", "message_id"):
            self.assertNotIn(private, sent)
        self.assertEqual((self.events[-1][1]["upvote_count"], self.events[-1][1]["duplicate_of"]), (1, "a1b2c3d4"))

    async def test_issue_status_changes_send_events(self):
        await self.call("POST", "/api/issues", issue())
        await self.bot._work_issues()
        self.assertIn("issue.needs_person", [e[0] for e in self.events])

    # --- notifications ---------------------------------------------------------

    async def test_resolving_a_notification_again_asks_discord_nothing(self):
        deleted = []

        async def dm_all(text, view=None):
            return [SimpleNamespace(id=1001)]

        async def delete(stored_ids):
            deleted.append(json.loads(stored_ids or "[]"))
            return True

        self.bot._dm_admin_all = dm_all
        self.bot._delete_admin_dm_messages = delete
        note = {"source": "library-scanner", "notification_id": "crash-scan", "message": "The scan crashed."}
        self.assertEqual((await self.call("POST", "/api/notify", note))[0], 200)
        for _ in range(3):
            status, body = await self.call("POST", "/api/notify/library-scanner/crash-scan/resolve")
            self.assertEqual((status, body), (200, {"status": "resolved"}))
        self.assertEqual(deleted, [["1001"]])
        status, body = await self.call("POST", "/api/notify/library-scanner/never-sent/resolve")
        self.assertEqual(body, {"status": "resolved", "notification_found": False})

    async def test_nothing_to_delete_needs_no_discord_and_the_admin_is_looked_up_once(self):
        bot = self.make_bot(DISCORD_ADMIN_USER_ID="42")
        looked_up = []

        async def fetch_user(ident):
            looked_up.append(ident)
            return SimpleNamespace(id=ident, dm_channel=None)

        bot.fetch_user = fetch_user
        bot.get_user = lambda ident: None
        self.assertTrue(await bot._delete_admin_dm_messages("[]"))
        self.assertTrue(await bot._delete_admin_dm_messages(None))
        self.assertEqual(looked_up, [])
        first = await bot._resolve_admin_user()
        second = await bot._resolve_admin_user()
        self.assertIs(first, second)
        self.assertEqual(looked_up, [42])

    # --- the Seerr webhook -------------------------------------------------------

    async def test_the_seerr_webhook_needs_its_secret(self):
        payload = {"notification_type": "ISSUE_COMMENT", "issue": {"issue_id": "3"}}
        response = await self.client.post("/debugarr/seerr-webhook", json=payload)
        self.assertEqual(response.status, 403)
        response = await self.client.post("/debugarr/seerr-webhook", json=payload,
                                          headers={"Authorization": f"Bearer {HOOK_SECRET}"})
        self.assertEqual(response.status, 202)
        self.bot._seerr_webhook_secret = ""
        response = await self.client.post("/debugarr/seerr-webhook", json=payload)
        self.assertEqual((response.status, (await response.json())["error"]), (503, "webhook_not_configured"))


class EventTests(BoardSetup):
    def test_events_are_signed_with_the_shared_secret(self):
        self.assertEqual(debugarr.events.sign("key", b"{}"),
                         "sha256=a777724d943eb48dc69bca8a4a6d57a04db3f9ec7e1de4e581e860265bdf3032")

    def test_only_http_addresses_are_accepted_and_none_means_off(self):
        with self.assertRaises(ValueError):
            debugarr.events.EventSender("file:///etc/passwd")
        sender = debugarr.events.EventSender("")
        self.assertFalse(sender.enabled)
        self.assertIsNone(sender.emit("bug.created", {}))

    async def test_an_event_is_posted_as_json_with_its_name_and_signature(self):
        sent = {}

        class Response:
            status = 204

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        class Session(Response):
            def __init__(self, **kwargs):
                pass

            def post(self, url, data=None, headers=None, allow_redirects=True):
                sent.update(url=url, data=data, headers=headers, redirects=allow_redirects)
                return Response()

        sender = debugarr.events.EventSender("http://receiver.invalid/hook", "key")
        with mock.patch("aiohttp.ClientSession", Session):
            await sender.emit("bug.fixed", {"id": "a1b2c3d4"})
        body = json.loads(sent["data"])
        self.assertEqual((body["event"], body["data"]), ("bug.fixed", {"id": "a1b2c3d4"}))
        self.assertEqual(sent["headers"]["X-Debugarr-Event"], "bug.fixed")
        self.assertEqual(sent["headers"]["X-Debugarr-Signature"], debugarr.events.sign("key", sent["data"]))
        self.assertFalse(sent["redirects"])
