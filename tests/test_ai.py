"""The local AI: its client, ranked answers, evidence as whole words, and triage of bug reports."""
import json
import unittest
from unittest import mock

import debugarr.ai
import debugarr.diagnostics
import debugarr.store
from debugarr import issues
from test_bug_board import BoardSetup


def issue(history=(), **overrides):
    payload = {
        "source": "music-app", "issue_id": "song-1", "title": "Song needs a look",
        "subject": "Ilo Marsh – Harbor", "problem": "unknown album",
        "evidence": {"catalogue": [{"album": "Lantern Tides"}, {"album": "Harbor Lights"}, {"album": "夜明けの港"}]},
        "fix": {"fields": [{"name": "album", "current": "Old Album", "required": True, "from_evidence": True}]},
    }
    payload.update(overrides)
    return {"report": issues.validate_report(payload), "history": list(history)}


def answer(*albums):
    return {"fixable": True, "candidates": [{"values": {"album": a}, "explanation": f"{a} fits"} for a in albums]}


class Reply:
    def __init__(self, status, content="{}"):
        self.status_code, self._content = status, content

    def json(self):
        return {"choices": [{"message": {"content": self._content}}]}


class ClientTests(unittest.TestCase):
    def setUp(self):
        debugarr.ai._NO_JSON_MODE.clear()

    def test_json_is_asked_for_and_dropped_for_an_endpoint_that_refuses_it(self):
        sent = []

        def post(url, headers=None, json=None, timeout=None):
            sent.append(dict(json))
            return Reply(400) if "response_format" in json else Reply(200, '{"ok": true}')

        with mock.patch("requests.post", post):
            first = debugarr.ai.chat("http://ai.invalid/v1", "m", "", [{"role": "user", "content": "hi"}])
            second = debugarr.ai.chat("http://ai.invalid/v1", "m", "", [{"role": "user", "content": "hi"}])
        self.assertEqual((first, second), ((True, '{"ok": true}'), (True, '{"ok": true}')))
        self.assertEqual(["response_format" in body for body in sent], [True, False, False])

    def test_an_ai_that_does_not_answer_is_unreachable_not_wrong(self):
        import requests
        with mock.patch("requests.post", side_effect=requests.exceptions.ConnectionError()):
            self.assertEqual(debugarr.ai.chat("http://ai.invalid/v1", "m", "", []), (False, "ConnectionError"))
        with mock.patch("requests.post", return_value=Reply(503)):
            self.assertEqual(debugarr.ai.chat("http://ai.invalid/v1", "m", "", [], json_mode=False), (False, "HTTP 503"))

    def test_the_object_is_found_after_reasoning_and_fences(self):
        text = '<think>{"fixable": "maybe"}</think> Sure:\n```json\n{"note": 1}\n{"fixable": false}\n```'
        self.assertEqual(debugarr.ai.json_object(text, "fixable"), {"fixable": False})
        self.assertIsNone(debugarr.ai.json_object("no json here"))


class AnswerTests(unittest.TestCase):
    def test_the_first_answer_that_holds_up_is_used(self):
        failed = [{"by": "music-app", "step": "fix_failed", "result": "no such release", "values": {"album": "Lantern Tides"}}]
        verdict = issues.check_answer(issue(failed), answer("lantern  tides", "Invented Album", "Harbor Lights"))
        self.assertEqual(verdict["fix"], {"album": "Harbor Lights"})
        self.assertEqual(verdict["explanation"], "Harbor Lights fits")

    def test_when_none_holds_up_the_first_reason_is_given(self):
        failed = [{"by": "music-app", "step": "fix_failed", "result": "no", "values": {"album": "Lantern Tides"}}]
        verdict = issues.check_answer(issue(failed), answer("Lantern Tides", "Invented Album"))
        self.assertIsNone(verdict["fix"])
        self.assertEqual((verdict["rejected"], verdict["repeat"]), (True, True))

    def test_a_single_answer_in_the_short_form_still_works(self):
        verdict = issues.check_answer(issue(), {"fixable": True, "values": {"album": "Harbor Lights"}, "explanation": "x"})
        self.assertEqual(verdict["fix"], {"album": "Harbor Lights"})

    def test_a_value_must_be_in_the_evidence_as_whole_words(self):
        for value, expected in (("Lantern Tide", False), ("Lantern Tides", True), ("antern Tides", False),
                                ("Harbor", True), ("夜明け", True), ("Lights", True)):
            verdict = issues.check_answer(issue(), answer(value))
            self.assertEqual(verdict["fix"] is not None, expected, value)

    def test_the_prompt_lists_failed_answers_and_never_the_current_values(self):
        failed = [{"by": "music-app", "step": "fix_failed", "result": "no such release", "values": {"album": "Lantern Tides"}}]
        prompt = json.loads(issues.build_prompt(issue(failed)))
        self.assertEqual(prompt["answers_that_failed"], [{"values": {"album": "Lantern Tides"}, "why_it_failed": "no such release"}])
        self.assertNotIn("Old Album", json.dumps(prompt))
        self.assertIn("candidates", issues.SYSTEM_PROMPT)


class TriageTests(BoardSetup):
    def test_the_container_choice_reads_an_object_or_a_list_and_drops_unknown_names(self):
        known = ["plex", "sonarr", "radarr"]
        self.assertEqual(debugarr.diagnostics.containers_in_reply('{"containers": ["plex", "nginx"]}', known), ["plex"])
        self.assertEqual(debugarr.diagnostics.containers_in_reply('I think ["sonarr", "radarr"]', known), ["sonarr", "radarr"])
        self.assertEqual(debugarr.diagnostics.containers_in_reply("", known), [])

    def test_only_trouble_lines_are_shown_and_credentials_are_hidden(self):
        log = "\n".join(["12:00 started fine", "12:01 ERROR transcode failed token=abc123secretvalue",
                         "12:02 request ok", '12:03 warning: {"api_key": "0123456789abcdef"} rejected'])
        lines = debugarr.diagnostics.log_excerpt(log)
        self.assertEqual(len(lines), 2)
        self.assertNotIn("abc123secretvalue", " ".join(lines))
        self.assertNotIn("0123456789abcdef", " ".join(lines))
        self.assertIn("[hidden]", lines[0])

    def test_credentials_of_every_common_shape_are_hidden(self):
        secret = "s3cr3tV4lue9"
        for line in (f"ERROR Authorization: Bearer {secret}", f"ERROR Authorization: Basic {secret}==",
                     f"error access_token={secret}&page=2", f"error client_secret: {secret}",
                     f'error {{"X-Plex-Token": "{secret}"}}', f"error Cookie: session={secret}; theme=dark",
                     f"failed GET http://user:{secret}@host/path", f"error using bearer {secret}",
                     f"failed GET redis://:{secret}@cache:6379/0", f"error: wrong password {secret} for admin",
                     f"error api_key {secret} rejected", f'error body "{{\\"token\\": \\"{secret}\\"}}"',
                     f"error config token = '{secret}'", f"error access_token {secret} expired",
                     f"error client_secret {secret} refused", f"error: password '{secret}' rejected",
                     f"error db_password=ab\\cd{secret}", f'error {{"password": "two words {secret}"}}',
                     f"error password: 'it\\'s {secret}' denied",
                     "error jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6y",
                     "error key 9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08 refused"):
            shown = debugarr.diagnostics.log_excerpt(line)[0]
            self.assertIn("[hidden]", shown, line)
            for leaked in (secret, "two words", "ab\\cd", "SflKxwRJSMeKKF2QT4fwpMeJf36POk6y", "9f86d081884c7d659a2f"):
                self.assertNotIn(leaked, shown, line)
        self.assertEqual(debugarr.diagnostics.redact("ERROR transcode failed: no space left on device"),
                         "ERROR transcode failed: no space left on device")

    def test_excerpts_are_cut_to_a_budget_oldest_lines_first(self):
        excerpts = {"plex": [f"ERROR plex line {n} " + "x" * 80 for n in range(30)],
                    "seerr": [f"ERROR seerr line {n}" for n in range(5)]}
        debugarr.diagnostics.trim_excerpts(excerpts, budget=1000)
        total = sum(len(line) + 1 for lines in excerpts.values() for line in lines)
        self.assertLessEqual(total, 1000)
        self.assertEqual(len(excerpts["seerr"]), 5)
        self.assertIn("plex line 29", excerpts["plex"][-1])
        self.assertNotIn("plex line 0 ", " ".join(excerpts["plex"]))

    def test_only_quoted_lines_that_exist_and_open_duplicates_are_kept(self):
        excerpts = {"plex": ["12:01 ERROR transcode failed: no space left on device"]}
        reply = json.dumps({"summary": "The disk is full.", "duplicate_of": "ffffffff",
                            "lines": ["ERROR transcode failed: no space left on device", "ERROR invented line here"]})
        triage = debugarr.diagnostics.triage_from_reply(reply, excerpts, {"a1b2c3d4"})
        self.assertEqual(triage, {"summary": "The disk is full.", "duplicate_of": None,
                                  "lines": [{"container": "plex", "line": excerpts["plex"][0]}]})
        only_duplicate = json.dumps({"summary": "Looks related.", "lines": ["made up entirely"], "duplicate_of": "a1b2c3d4"})
        triage = debugarr.diagnostics.triage_from_reply(only_duplicate, excerpts, {"a1b2c3d4"})
        self.assertEqual(triage, {"summary": "", "lines": [], "duplicate_of": "a1b2c3d4"})
        self.assertIsNone(debugarr.diagnostics.triage_from_reply('{"summary": "x", "lines": []}', excerpts, set()))

    async def test_triage_is_stored_and_shown_to_the_admin_and_logs_only_with_the_setting(self):
        for setting, expect_logs in (("false", False), ("true", True)):
            bot = self.make_bot(LOCAL_AI_BASE="http://ai.invalid/v1", LOCAL_AI_MODEL="m", AI_LOG_TRIAGE=setting)
            first = await self.post("Plex stops")
            second = await self.post("Playback stops")
            bundle = debugarr.store.bundles_dir(second["id"])
            bundle.mkdir(parents=True, exist_ok=True)
            (bundle / "plex.log").write_text("12:01 ERROR transcode failed: no space left on device\n")
            asked = []

            async def ask(messages, max_tokens):
                asked.append(json.loads(messages[1]["content"]))
                return json.dumps({"summary": "The disk is full.", "duplicate_of": first["id"],
                                   "lines": ["ERROR transcode failed: no space left on device"]})

            bot._ask_ai = ask
            bot._refresh_admin_bug_dm = mock.AsyncMock()
            await debugarr.bot.DebugarrClient._triage(bot, second["id"])
            self.assertEqual(bool(asked[0]["log_lines"]), expect_logs, setting)
            stored = json.loads(debugarr.store.get_bug(second["id"])["triage"])
            self.assertEqual(stored["duplicate_of"], first["id"])
            self.assertEqual(bool(stored["lines"]), expect_logs)
            bot._refresh_admin_bug_dm.assert_awaited_once_with(second["id"])
            text = bot._new_bug_text(debugarr.store.get_bug(second["id"]))
            self.assertIn(f"♻️ Possibly the same as `{first['id']}` (Plex stops)", text)
            self.assertEqual("What the logs show" in text, expect_logs)
            for bug in (first, second):
                debugarr.store.delete_bug(bug["id"])
            self.channel.messages.clear()

    async def test_the_ai_is_waited_for_and_nobody_is_told(self):
        bot = self.make_bot(LOCAL_AI_BASE="http://ai.invalid/v1", LOCAL_AI_MODEL="m",
                            LOCAL_AI_RETRY_INTERVAL_SECONDS="0", LOCAL_AI_MAX_WAIT_SECONDS="60")
        replies = iter([(False, "ConnectionError"), (False, "HTTP 503"), (True, "hello")])
        with mock.patch.object(debugarr.ai, "chat", side_effect=lambda *args: next(replies)):
            self.assertEqual(await debugarr.bot.DebugarrClient._ask_ai(bot, [], 10), "hello")
        self.assertFalse(bot._ai_waiting)
        self.assertEqual(self.dms, [])
        bot._local_ai_max_wait = 0
        with mock.patch.object(debugarr.ai, "chat", return_value=(False, "ConnectionError")):
            self.assertIsNone(await debugarr.bot.DebugarrClient._ask_ai(bot, [], 10))
        self.assertTrue(bot._ai_waiting)

    async def test_a_slow_ai_is_asked_twice_then_left_alone(self):
        bot = self.make_bot(LOCAL_AI_BASE="http://ai.invalid/v1", LOCAL_AI_MODEL="m",
                            LOCAL_AI_RETRY_INTERVAL_SECONDS="0", LOCAL_AI_MAX_WAIT_SECONDS="3600")
        asked = []
        with mock.patch.object(debugarr.ai, "chat", side_effect=lambda *args: asked.append(args[-1]) or (False, "ReadTimeout")):
            self.assertIsNone(await debugarr.bot.DebugarrClient._ask_ai(bot, [], 10))
        self.assertEqual(asked, [180, 180])
        self.assertFalse(bot._ai_waiting)


if __name__ == "__main__":
    unittest.main()
