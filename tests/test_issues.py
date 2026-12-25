import json
import sqlite3
import unittest

from debugarr import issues


def report(**overrides):
    payload = {
        "source": "music-app",
        "issue_id": "song-42",
        "kind": "metadata",
        "title": "Song metadata needs a look",
        "subject": "Unknown Artist – Rain",
        "problem": "unknown artist; not found by the catalogue or fingerprinting",
        "facts": ["File: Unknown/Rain/01 Rain.mp3 (3:05)"],
        "attempts": [{"method": "audio fingerprinting", "result": "no match"}],
        "evidence": {"fingerprints": [{"artist": "Lakeview", "title": "Rain", "album": "Rain"}]},
        "fix": {
            "description": "The song's names",
            "fields": [
                {"name": "artist", "current": "", "required": True},
                {"name": "album", "current": "", "required": True},
                {"name": "title", "current": "Rain", "required": True},
            ],
        },
    }
    payload.update(overrides)
    return payload


def stored(conn, **overrides):
    return issues.save_report(conn, issues.validate_report(report(**overrides)))


class ValidateReportTests(unittest.TestCase):
    def test_a_complete_report_is_normalized(self):
        checked = issues.validate_report(report())
        self.assertEqual(checked["fields"][0], {
            "name": "artist", "description": "", "current": "", "required": True, "from_evidence": True,
        })
        self.assertEqual(checked["attempts"], [{"method": "audio fingerprinting", "result": "no match"}])

    def test_required_texts_and_identifiers_are_checked(self):
        for overrides, message in (
            ({"source": "Music App"}, "invalid source"),
            ({"issue_id": "../x"}, "invalid issue_id"),
            ({"problem": "  "}, "problem is required"),
            ({"link": "javascript:alert(1)"}, "http"),
            ({"facts": ["x" * 301]}, "facts"),
            ({"attempts": [{"method": "lookup"}]}, "result is required"),
            ({"evidence": {"blob": "x" * 100_001}}, "100 KB"),
        ):
            with self.subTest(overrides=overrides), self.assertRaisesRegex(ValueError, message):
                issues.validate_report(report(**overrides))

    def test_fix_fields_must_be_unique_identifiers(self):
        fix = {"fields": [{"name": "artist"}, {"name": "artist"}]}
        with self.assertRaisesRegex(ValueError, "unique"):
            issues.validate_report(report(fix=fix))
        with self.assertRaisesRegex(ValueError, "true or false"):
            issues.validate_report(report(fix={"fields": [{"name": "artist", "required": "yes"}]}))

    def test_a_report_without_a_fix_has_no_fields(self):
        checked = issues.validate_report(report(fix=None, needs_person="A cover has to be added by hand."))
        self.assertEqual(checked["fields"], [])
        self.assertEqual(checked["needs_person"], "A cover has to be added by hand.")


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        issues.init_table(self.conn)

    def test_a_new_issue_waits_for_the_ai_with_a_stable_code(self):
        issue = stored(self.conn)
        self.assertEqual(issue["status"], "waiting_ai")
        self.assertRegex(issue["code"], issues.CODE_PATTERN)
        self.assertEqual(len(issue["code"]), 7)
        self.assertEqual(issues.by_code(self.conn, issue["code"].lower())["issue_id"], "song-42")

    def test_reporting_an_open_issue_again_changes_nothing(self):
        first = stored(self.conn)
        issues.update(self.conn, first, status="needs_person", dm_message_ids='["1"]')
        again = stored(self.conn, problem="something else")
        self.assertEqual(again["status"], "needs_person")
        self.assertEqual(again["report"]["problem"], first["report"]["problem"])

    def test_reporting_a_closed_issue_opens_it_again(self):
        first = stored(self.conn)
        issues.update(self.conn, first, status="closed", closed_at="x", dm_message_ids=None)
        again = stored(self.conn, problem="it came back")
        self.assertEqual(again["status"], "waiting_ai")
        self.assertEqual(again["code"], first["code"])
        self.assertEqual(again["history"][-1]["step"], "reported_again")

    def test_an_update_only_applies_in_the_expected_status(self):
        issue = stored(self.conn)
        self.assertFalse(issues.update(self.conn, issue, ("fix_ready",), status="fixed"))
        self.assertTrue(issues.update(self.conn, issue, ("waiting_ai",), status="fix_ready",
                                      solution={"artist": "Lakeview"}))
        self.assertEqual(issues.get(self.conn, "music-app", "song-42")["solution"], {"artist": "Lakeview"})

    def test_listing_filters_by_source_and_status(self):
        stored(self.conn)
        stored(self.conn, issue_id="song-43")
        stored(self.conn, source="other-app")
        issues.update(self.conn, {"source": "music-app", "issue_id": "song-43"}, status="fix_ready")
        found = issues.listing(self.conn, "music-app", ["fix_ready"])
        self.assertEqual([i["issue_id"] for i in found], ["song-43"])
        self.assertEqual(len(issues.listing(self.conn)), 3)


class AnswerTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        issues.init_table(self.conn)
        self.issue = stored(self.conn)

    def test_the_reply_is_found_after_reasoning_and_fences(self):
        text = '<think>{"draft": 1}</think>Here:\n```json\n{"fixable": false, "explanation": "unclear"}\n```'
        self.assertEqual(issues.parse_ai_reply(text), {"fixable": False, "explanation": "unclear"})
        self.assertIsNone(issues.parse_ai_reply("no json at all"))

    def test_values_from_the_evidence_are_a_fix(self):
        verdict = issues.check_answer(self.issue, {
            "fixable": True, "values": {"artist": "lakeview", "album": "Rain"}, "explanation": "fingerprint",
        })
        self.assertEqual(verdict["fix"], {"artist": "lakeview", "album": "Rain", "title": "Rain"})

    def test_a_value_the_evidence_does_not_hold_is_rejected(self):
        verdict = issues.check_answer(self.issue, {
            "fixable": True, "values": {"artist": "Other Singer", "album": "Loud", "title": "Rain"},
        })
        self.assertIsNone(verdict["fix"])
        self.assertTrue(verdict["rejected"])
        self.assertIn('"Other Singer" for artist', verdict["why"])

    def test_unknown_fields_missing_required_values_and_no_change_are_rejected(self):
        for values, reason in (
            ({"artist": "Lakeview", "genre": "Pop"}, "doesn't have (genre)"),
            ({"title": "Rain"}, "left artist empty"),
            ({"artist": 7, "album": "Rain"}, "not a short text"),
        ):
            with self.subTest(values=values):
                verdict = issues.check_answer(self.issue, {"fixable": True, "values": values})
                self.assertIn(reason, verdict["why"])
        unchanged = stored(self.conn, issue_id="song-44", fix={"fields": [{"name": "title", "current": "Rain"}]})
        verdict = issues.check_answer(unchanged, {"fixable": True, "values": {"title": "rain"},
                                                  "explanation": "The tags match the release."})
        self.assertEqual(verdict["why"], "The local AI found nothing to change: The tags match the release.")
        self.assertNotIn("rejected", verdict)

    def test_an_answer_that_already_failed_is_rejected(self):
        fix = {"artist": "Lakeview", "album": "Rain", "title": "Rain"}
        self.issue["history"].append(issues.history_entry("music-app", "fix_failed", "no release", values=fix))
        verdict = issues.check_answer(self.issue, {"fixable": True, "values": fix})
        self.assertIn("already failed", verdict["why"])

    def test_a_hint_from_the_administrator_counts_as_evidence(self):
        values = {"fixable": True, "values": {"artist": "Second Singer", "album": "Rain"}}
        self.assertIsNone(issues.check_answer(self.issue, values)["fix"])
        self.issue["history"].append(issues.history_entry(issues.PERSON, "hint", "it is by Second Singer"))
        self.assertEqual(issues.check_answer(self.issue, values)["fix"]["artist"], "Second Singer")

    def test_not_fixable_keeps_the_explanation_and_question(self):
        verdict = issues.check_answer(self.issue, {"fixable": False, "explanation": "Two artists fit.",
                                                   "ask": "Which one sings it?"})
        self.assertEqual((verdict["fix"], verdict["why"], verdict["ask"]),
                         (None, "Two artists fit.", "Which one sings it?"))

    def test_the_prompt_carries_the_fix_fields_tries_and_evidence(self):
        self.issue["history"].append(issues.history_entry(issues.PERSON, "hint", "a cover"))
        prompt = json.loads(issues.build_prompt(self.issue))
        self.assertEqual([f["name"] for f in prompt["fix"]["fields"]], ["artist", "album", "title"])
        self.assertIn("music-app: audio fingerprinting — no match", prompt["already_tried"])
        self.assertEqual(prompt["hints_from_the_administrator"], ["a cover"])
        self.assertEqual(prompt["evidence"]["fingerprints"][0]["artist"], "Lakeview")
        # The shown values are left out, so the AI doesn't simply agree with them.
        self.assertNotIn("Rain", [v for f in prompt["fix"]["fields"] for v in f.values()])
        self.assertTrue(all("now" not in f and "current" not in f for f in prompt["fix"]["fields"]))


class AdministratorTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        issues.init_table(self.conn)
        self.issue = stored(self.conn, link="https://plex.example/details?key=42")

    def test_values_are_parsed_from_quoted_pairs(self):
        fields = self.issue["report"]["fields"]
        self.assertEqual(issues.parse_values('artist="Lakeview" Album=“Rain (Remix)”', fields),
                         {"artist": "Lakeview", "album": "Rain (Remix)"})
        with self.assertRaisesRegex(ValueError, "Unknown field `genre`"):
            issues.parse_values('genre="Pop"', fields)
        with self.assertRaisesRegex(ValueError, "quote is missing"):
            issues.parse_values('artist="Lakeview', fields)
        self.assertEqual(issues.merge_values(fields, {"artist": "Lakeview"}), {"artist": "Lakeview", "title": "Rain"})

    def test_the_message_says_what_is_wrong_what_was_tried_and_why(self):
        self.issue["history"].append(issues.history_entry(
            issues.LOCAL_AI, "no_fix", "Two artists fit.", ask="Which one sings it?"))
        text = issues.person_message(self.issue, ai_available=True)
        for expected in (
            "music-app needs you", self.issue["code"], "**What's wrong:** unknown artist",
            "artist: (missing)", "https://plex.example/details?key=42",
            "• music-app: audio fingerprinting — no match", "• Local AI: read the evidence and could not settle it",
            "**Why you're needed:** Two artists fit.", "**To check:** Which one sings it?",
            f'`!bug set {self.issue["code"]} artist="…" album="…" title="…"`',
            f"`!bug retry {self.issue['code']} <hint>`", f"`!bug done {self.issue['code']}`",
        ):
            self.assertIn(expected, text)

    def test_an_issue_without_a_fix_only_offers_done(self):
        issue = stored(self.conn, issue_id="cover-1", fix=None, needs_person="Add a cover in Plex.")
        text = issues.person_message(issue, ai_available=True)
        self.assertIn("**Why you're needed:** Add a cover in Plex.", text)
        self.assertNotIn("!bug set", text)
        self.assertNotIn("!bug retry", text)

    def test_a_failed_fix_is_why_a_person_is_needed(self):
        self.issue["history"].append(issues.history_entry(
            "music-app", "fix_failed", "no release lists it", values={"artist": "Lakeview"}))
        self.assertEqual(issues.why_needed(self.issue)[0], "music-app could not apply the fix: no release lists it")
        self.assertIn('music-app could not apply artist "Lakeview": no release lists it',
                      issues.person_message(self.issue, ai_available=False))

    def test_a_repeated_failed_fix_names_the_failure_as_the_reason(self):
        values = {"artist": "Lakeview", "album": "Rain", "title": "Rain"}
        self.issue["history"] += [
            issues.history_entry("music-app", "fix_failed", "no release lists it", values=values),
            issues.history_entry(issues.LOCAL_AI, "rejected", "it repeated an answer that already failed",
                                 values={"artist": "Lakeview"}, repeat=True),
        ]
        self.assertEqual(issues.why_needed(self.issue)[0], "music-app could not apply the fix: no release lists it")


class TaskTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        issues.init_table(self.conn)

    def test_a_batch_is_one_task_that_takes_no_more_reports(self):
        saved = issues.save_batch(self.conn, "music-app", [
            issues.validate_report(report(issue_id=f"song-{n}")) for n in range(3)])
        task = issues.get_task(self.conn, saved[0]["task_id"])
        self.assertEqual({i["task_id"] for i in saved}, {task["id"]})
        self.assertEqual(task["gathering"], 0)
        later = stored(self.conn, issue_id="song-9")
        self.assertNotEqual(later["task_id"], task["id"])

    def test_a_task_is_settled_once_nothing_waits_for_the_ai_or_the_integration(self):
        issue = stored(self.conn)
        self.assertFalse(issues.task_settled([issue], 7200))
        issue["status"] = "fix_ready"
        self.assertFalse(issues.task_settled([issue], 7200))
        self.assertTrue(issues.task_settled([issue], 0))
        issue["status"] = "needs_person"
        self.assertTrue(issues.task_settled([issue], 7200))
        self.assertFalse(issues.task_settled([], 0))

    def test_the_message_fits_one_discord_message_however_many_issues(self):
        found = []
        for n in range(60):
            issue = stored(self.conn, issue_id=f"song-{n}", subject=f"Artist {n} – A rather long song title {n}")
            issue["status"] = "needs_person"
            issue["history"].append(issues.history_entry(issues.LOCAL_AI, "no_fix", f"Reason number {n} " * 8))
            found.append(issue)
        text = issues.task_message("music-app", found, ai_available=True)
        self.assertLessEqual(len(text), issues.SUMMARY_LIMIT)
        self.assertIn("60 need you", text)
        self.assertIn("more: `!bug issues` lists them all", text)

    def test_issues_stored_before_tasks_join_one_task(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute(issues.SCHEMA)
        conn.execute(
            "INSERT INTO issues (source, issue_id, code, report, status, dm_message_ids, created_at, updated_at) "
            "VALUES ('music-app', 'song-1', 'IAAAAAA', ?, 'needs_person', '[]', 'x', 'x')",
            (json.dumps(issues.validate_report(report(issue_id="song-1"))),))
        issues.init_table(conn)
        issue = issues.get(conn, "music-app", "song-1")
        self.assertIsNotNone(issue["task_id"])
        self.assertIsNone(issue["dm_message_ids"])
        self.assertEqual(issues.get_task(conn, issue["task_id"])["gathering"], 0)
        issues.init_table(conn)                      # running it again changes nothing
        self.assertEqual(len(issues.open_tasks(conn)), 1)


if __name__ == "__main__":
    unittest.main()
