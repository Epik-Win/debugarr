"""Working through issues: the local AI first, then one DM per task."""
from __future__ import annotations

import asyncio
import datetime
import json
import os
from typing import Any, Dict, List, Optional

import discord

from . import issues
from .store import add_dm_reminder, get_connection
from .ui import build_task_view
from .util import utcnow_iso


class IssueWorkMixin:
    """Working through reported issues, for DebugarrClient."""

    async def _issue_loop(self) -> None:
        await self.wait_until_ready()
        while True:
            try:
                await self._work_issues()
            except Exception as exc:
                print(f"Issue work failed: {exc}")
            try:
                await asyncio.wait_for(self._issue_wakeup.wait(), timeout=self._issue_interval)
            except asyncio.TimeoutError:
                pass
            self._issue_wakeup.clear()

    async def _work_issues(self) -> None:
        """Give each waiting issue to the local AI. Nobody is messaged while a
        task is worked through; once all of it is settled the administrator
        gets one message about the whole task, kept up to date afterwards."""
        conn = get_connection()
        try:
            issues.prune(conn, self._issue_keep_days)
            issues.end_gathering(conn, self._issue_gather)
            issues.end_evidence_wait(conn, self._issue_evidence_wait)
            waiting = issues.listing(conn, statuses=("waiting_ai",))
        finally:
            conn.close()
        for issue in waiting:
            if not await self._try_issue_with_ai(issue):
                break       # the local AI is unreachable: every issue waits for it
        await self._tell_outcomes()
        conn = get_connection()
        try:
            tasks = [(task, issues.task_issues(conn, task["id"])) for task in issues.open_tasks(conn)]
        finally:
            conn.close()
        for task, found in tasks:
            await self._show_task(task, found)

    def _update_task(self, task_id: int, **fields: Any) -> None:
        conn = get_connection()
        try:
            issues.update_task(conn, task_id, **fields)
        finally:
            conn.close()

    async def _show_task(self, task: Dict[str, Any], found: List[Dict[str, Any]]) -> None:
        """Send a settled task's one message, or keep a sent one current: it
        is edited (no new message) as its issues change, and removed once
        nothing in it needs the administrator."""
        if task["reported_at"] is None:
            if not issues.task_settled(found, self._issue_apply_wait):
                return
            if not issues.worth_telling(found):
                self._update_task(task["id"], finished_at=utcnow_iso())
                return
            text = issues.task_message(task["source"], found, self._issue_ai)
            messages = await self._dm_admin_all(text, build_task_view(task["id"], found))
            if not messages:
                return      # sent on the next round
            fields: Dict[str, Any] = {"reported_at": utcnow_iso(), "shown_text": text,
                                      "dm_message_ids": json.dumps([str(m.id) for m in messages])}
            if not issues.needs_admin(found):
                # Nothing to act on: it goes after a day, like a confirmation.
                expires_at = (datetime.datetime.now(datetime.timezone.utc) + self.DM_REMINDER_TTL).isoformat()
                for message in messages:
                    add_dm_reminder(str(message.id), expires_at)
                fields["finished_at"] = utcnow_iso()
            self._update_task(task["id"], **fields)
            print(f"Issue task {task['id']} ({task['source']}): {len(found)} issue(s) reported to the administrator")
            return
        if not issues.needs_admin(found):
            if await self._delete_admin_dm_messages(task["dm_message_ids"]):
                self._update_task(task["id"], finished_at=utcnow_iso(), dm_message_ids=None)
            return
        text = issues.task_message(task["source"], found, self._issue_ai)
        if text != task["shown_text"] and await self._edit_admin_dm(
                task["dm_message_ids"], text, build_task_view(task["id"], found)):
            self._update_task(task["id"], shown_text=text)

    async def _edit_admin_dm(self, stored_ids: Optional[str], text: str,
                             view: Optional[discord.ui.View] = None) -> bool:
        """Edit a sent DM in place (an edit doesn't notify). False if it
        can't be edited; it is never sent again instead."""
        try:
            message_ids = json.loads(stored_ids or "[]")
        except (json.JSONDecodeError, TypeError):
            return False
        user = await self._resolve_admin_user()
        if user is None or not message_ids:
            return False
        try:
            dm_channel = user.dm_channel or await user.create_dm()
            message = await dm_channel.fetch_message(int(message_ids[0]))
            await message.edit(content=text, suppress=True, view=view)
            return True
        except discord.NotFound:
            return True     # the administrator removed it; leave it gone
        except Exception as exc:
            print(f"Failed to update an issue task's DM: {exc}")
            return False

    async def _tell_outcomes(self) -> None:
        """One short reply per issue the administrator acted on, once it has
        an outcome."""
        conn = get_connection()
        try:
            told = issues.outcomes_to_tell(conn)
        finally:
            conn.close()
        for issue in told:
            if self._set_issue(issue, (issue["status"],), tell_outcome=0):
                await self._issue_confirmation(issues.outcome_note(issue))

    def _set_issue(self, issue: Dict[str, Any], expected: Any = None, **fields: Any) -> bool:
        conn = get_connection()
        try:
            changed = issues.update(conn, issue, expected, **fields)
        finally:
            conn.close()
        status = fields.get("status")
        if changed and status and status != issue["status"]:
            # e.g. issue.fix_ready: the integration can apply the fix without polling for it.
            self._events.emit(f"issue.{status}", {
                "source": issue["source"], "issue_id": issue["issue_id"], "code": issue["code"],
                "status": status, "solution": fields.get("solution"),
            })
        return changed

    async def _try_issue_with_ai(self, issue: Dict[str, Any]) -> bool:
        """One try of the local AI at an issue. False when the AI could not be
        reached: the issue stays waiting and nobody is told about the outage."""
        report = issue["report"]
        if not report["fields"]:
            self._set_issue(issue, ("waiting_ai",), status="needs_person")
            return True
        if not self._issue_ai:
            history = issue["history"] + [issues.history_entry("debugarr", "no_ai")]
            self._set_issue(issue, ("waiting_ai",), status="needs_person", history=history)
            return True
        reachable, text = await asyncio.to_thread(
            issues.ask_local_ai, self._local_ai_base, self._local_ai_model,
            os.getenv("LOCAL_AI_API_KEY", "").strip(), issues.SYSTEM_PROMPT,
            issues.build_prompt(issue), self._issue_ai_timeout,
        )
        self._ai_reached(reachable, text)
        if not reachable:
            return False

        tries = issue["ai_tries"] + 1
        again = "waiting_ai" if tries < self._issue_ai_tries else "needs_person"
        reply = issues.parse_ai_reply(text)
        if reply is None:
            history = issue["history"] + [issues.history_entry(issues.LOCAL_AI, "unreadable")]
            self._set_issue(issue, ("waiting_ai",), status=again, history=history, ai_tries=tries)
            print(f"Issue {issue['code']} ({issue['source']}): the local AI's answer could not be read")
            return True
        verdict = issues.check_answer(issue, reply)
        if verdict["fix"]:
            history = issue["history"] + [issues.history_entry(
                issues.LOCAL_AI, "proposed", verdict["explanation"], values=verdict["fix"])]
            self._set_issue(issue, ("waiting_ai",), status="fix_ready", solution=verdict["fix"],
                            proposed_by="local-ai", history=history, ai_tries=tries)
            print(f"Issue {issue['code']} ({issue['source']}): the local AI proposed a fix")
        elif verdict.get("rejected"):
            history = issue["history"] + [issues.history_entry(
                issues.LOCAL_AI, "rejected", verdict["why"], values=verdict.get("values"),
                repeat=verdict.get("repeat"))]
            # The same question brings the same answer: a repeat is not asked again.
            self._set_issue(issue, ("waiting_ai",), status="needs_person" if verdict.get("repeat") else again,
                            history=history, ai_tries=tries)
            print(f"Issue {issue['code']} ({issue['source']}): the local AI's answer was not used: {verdict['why']}")
        else:
            history = issue["history"] + [issues.history_entry(
                issues.LOCAL_AI, "no_fix", verdict["why"], ask=verdict["ask"])]
            self._set_issue(issue, ("waiting_ai",), status="needs_person", history=history, ai_tries=tries)
            print(f"Issue {issue['code']} ({issue['source']}): the local AI could not fix it")
        return True

    async def _issue_confirmation(self, text: str) -> None:
        user = await self._resolve_admin_user()
        if user is not None:
            await self._send_temporary(user.dm_channel or await user.create_dm(), text)

    async def _issue_command(self, action: str, code: str, rest: str) -> Optional[str]:
        """The reply to `set`, `retry`, `done` or `show` for an issue, or None
        when `code` is no issue's (the command is then someone else's)."""
        conn = get_connection()
        try:
            issue = issues.by_code(conn, code)
        finally:
            conn.close()
        if issue is None:
            return None
        report, code = issue["report"], issue["code"]
        source = report["source"]
        if action == "show":
            return issues.person_message(issue, self._issue_ai)
        if issue["status"] not in issues.ACTIVE:
            return f"Issue `{code}` is already {issue['status']}."

        if action == "done":
            history = issue["history"] + [issues.history_entry(issues.PERSON, "closed", rest)]
            self._set_issue(issue, issues.ACTIVE, status="closed", history=history, tell_outcome=0,
                            result=rest or "closed by the administrator", closed_at=utcnow_iso())
            self._issue_wakeup.set()
            return f"🧹 Closed `{code}`; {source} treats it as done."

        if action == "set":
            if not report["fields"]:
                return f"There's nothing to fill in for `{code}`; send `!bug done {code}` once it's handled."
            try:
                values = issues.parse_values(rest, report["fields"])
            except ValueError as exc:
                return str(exc)
            return self._issue_set_values(issue, values)

        if not report["fields"]:
            return f"The local AI has nothing to fill in for `{code}`."
        if not self._issue_ai:
            return "No local AI is configured."
        history = issue["history"] + ([issues.history_entry(issues.PERSON, "hint", rest)] if rest else [])
        # A hint names something the evidence may not hold yet: an integration
        # that can look it up gets the chance first.
        status = "waiting_evidence" if rest and report.get("evidence_for_hints") else "waiting_ai"
        self._set_issue(issue, issues.ACTIVE, status=status, history=history, ai_tries=0,
                        solution=None, proposed_by=None, tell_outcome=1)
        self._issue_wakeup.set()
        return (f"🔁 The local AI looks at `{code}` again" + (" with your hint" if rest else "")
                + "; I'll reply here with the outcome.")

    def _issue_set_values(self, issue: Dict[str, Any], values: Dict[str, str]) -> str:
        """The administrator's values for an issue: the integration applies them."""
        report = issue["report"]
        history = issue["history"] + [issues.history_entry(issues.PERSON, "person_values", values=values)]
        self._set_issue(issue, issues.ACTIVE, status="fix_ready",
                        solution=issues.merge_values(report["fields"], values),
                        proposed_by="person", history=history, tell_outcome=1)
        self._issue_wakeup.set()
        return f"✅ Sent to {report['source']}, which applies them; I'll reply here once it has."

    def _open_issue_list(self) -> str:
        conn = get_connection()
        try:
            return issues.open_list(issues.listing(conn, statuses=("needs_person",)))
        finally:
            conn.close()
