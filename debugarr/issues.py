"""Issues an integration could not fix by itself, and the local AI's try at them.

An integration (an *arr, a monitor) reports an issue: what it is about, what
is wrong, what it already tried, the evidence it has, and the fields of a fix
it knows how to apply. Debugarr asks the local AI whether that evidence is
enough to fill in those fields. An answer that holds up goes back to the
integration, which applies it and reports the outcome.

Issues are worked through as tasks: everything an integration reports in one
batch (or one after another, a few minutes apart) is one task. The
administrator hears nothing while a task is being worked through, and gets
one message once all of it is settled: what the local AI fixed and what needs
a person, and why. That message is edited as issues change afterwards and
removed once nothing in it needs the administrator. The administrator can
reply with the values, a hint for another try, or that an issue is done.

Statuses:
    waiting_evidence  the administrator gave a hint and the integration (whose
                  report says it can, "evidence_for_hints") looks up evidence
                  for it; after EVIDENCE_WAIT the local AI tries without it
    waiting_ai    the local AI has not answered yet; an unreachable AI is
                  waited for, never reported to the administrator
    fix_ready     a fix waits for the integration to apply it
    needs_person  the local AI could not settle it: the administrator is told
                  in the task's message
    fixed         the integration applied a fix
    closed        the integration or the administrator closed it

This module holds the rules (validation, the AI's prompt and the check of its
answer, the administrator's message) and the storage; api.py serves the
API and issue_work.py runs the work.
"""
from __future__ import annotations

import base64
import datetime
import hashlib
import json
import re
import shlex
import sqlite3
import unicodedata
from typing import Any, Dict, Iterable, List, Optional, Tuple

from . import ai


SOURCE_PATTERN = re.compile(r"[a-z][a-z0-9_-]{1,39}")
ISSUE_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
FIELD_PATTERN = re.compile(r"[a-z][a-z0-9_]{0,31}")
CODE_PATTERN = re.compile(r"I[A-Z2-7]{6,10}")


ACTIVE = ("waiting_evidence", "waiting_ai", "fix_ready", "needs_person")
STATUSES = ACTIVE + ("fixed", "closed")
COMMANDS = ("set", "retry", "done", "show")
MAX_BATCH = 100
SUMMARY_LIMIT = 1900          # one Discord message (2000), with room to spare
SUMMARY_LINE = 160


MAX_EVIDENCE_BYTES = 100_000
MAX_FIELDS = 12
MAX_FACTS = 12
MAX_ATTEMPTS = 12
MAX_VALUE = 300
SHOWN_FACTS = 6
SHOWN_FACT_LENGTH = 200


LOCAL_AI = "local AI"
PERSON = "you"


def utcnow_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


# --- What an integration reports ---------------------------------------------


def _text(payload: Dict[str, Any], key: str, limit: int, required: bool = False) -> str:
    value = payload.get(key)
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise ValueError(f"{key} must be a string")
    value = value.strip()
    if required and not value:
        raise ValueError(f"{key} is required")
    if len(value) > limit:
        raise ValueError(f"{key} must be at most {limit} characters")
    return value


def validate_report(payload: Any) -> Dict[str, Any]:
    """The issue an integration reports, checked and normalized. Raises
    ValueError saying what is wrong with it."""
    if not isinstance(payload, dict):
        raise ValueError("expected a JSON object")
    source = _text(payload, "source", 40, required=True)
    if not SOURCE_PATTERN.fullmatch(source):
        raise ValueError("invalid source")
    issue_id = _text(payload, "issue_id", 64, required=True)
    if not ISSUE_ID_PATTERN.fullmatch(issue_id):
        raise ValueError("invalid issue_id")
    report: Dict[str, Any] = {
        "source": source,
        "issue_id": issue_id,
        "kind": _text(payload, "kind", 40),
        "title": _text(payload, "title", 200, required=True),
        "subject": _text(payload, "subject", 300),
        "problem": _text(payload, "problem", 1000, required=True),
        "needs_person": _text(payload, "needs_person", 1000),
        "link": _text(payload, "link", 500),
    }
    evidence_for_hints = payload.get("evidence_for_hints", False)
    if not isinstance(evidence_for_hints, bool):
        raise ValueError("evidence_for_hints must be true or false")
    # The integration can look up evidence for an administrator's hint
    # (POST …/evidence) before the local AI tries again.
    report["evidence_for_hints"] = evidence_for_hints
    if report["link"] and not re.match(r"https?://", report["link"]):
        raise ValueError("link must be an http(s) URL")

    facts = payload.get("facts") or []
    if (not isinstance(facts, list) or len(facts) > MAX_FACTS
            or not all(isinstance(f, str) and 0 < len(f.strip()) <= 300 for f in facts)):
        raise ValueError(f"facts must be a list of up to {MAX_FACTS} non-empty strings of at most 300 characters")
    report["facts"] = [f.strip() for f in facts]

    attempts = payload.get("attempts") or []
    if not isinstance(attempts, list) or len(attempts) > MAX_ATTEMPTS:
        raise ValueError(f"attempts must be a list of up to {MAX_ATTEMPTS} objects")
    report["attempts"] = []
    for item in attempts:
        if not isinstance(item, dict):
            raise ValueError("each attempt must be an object")
        report["attempts"].append({
            "method": _text(item, "method", 200, required=True),
            "result": _text(item, "result", 500, required=True),
        })

    evidence = payload.get("evidence") or {}
    if not isinstance(evidence, dict) or len(json.dumps(evidence)) > MAX_EVIDENCE_BYTES:
        raise ValueError("evidence must be a JSON object no larger than 100 KB")
    report["evidence"] = evidence

    report["fix_description"] = ""
    report["fields"] = []
    fix = payload.get("fix")
    if fix is not None:
        if not isinstance(fix, dict):
            raise ValueError("fix must be an object")
        report["fix_description"] = _text(fix, "description", 1000)
        fields = fix.get("fields") or []
        if not isinstance(fields, list) or len(fields) > MAX_FIELDS:
            raise ValueError(f"fix.fields must be a list of up to {MAX_FIELDS} objects")
        seen = set()
        for item in fields:
            if not isinstance(item, dict):
                raise ValueError("each fix field must be an object")
            name = _text(item, "name", 32, required=True)
            if not FIELD_PATTERN.fullmatch(name) or name in seen:
                raise ValueError("fix field names must be unique lowercase identifiers")
            seen.add(name)
            current = item.get("current")
            if current is None:
                current = ""
            if not isinstance(current, str) or len(current) > MAX_VALUE:
                raise ValueError(f"fix field {name}: current must be a string of at most {MAX_VALUE} characters")
            required = item.get("required", False)
            from_evidence = item.get("from_evidence", True)
            if not isinstance(required, bool) or not isinstance(from_evidence, bool):
                raise ValueError(f"fix field {name}: required and from_evidence must be true or false")
            report["fields"].append({
                "name": name,
                "description": _text(item, "description", 300),
                "current": " ".join(current.split()),
                "required": required,
                "from_evidence": from_evidence,
            })
    return report


# --- Storage -------------------------------------------------------------------


SCHEMA = """
CREATE TABLE IF NOT EXISTS issues (
    source TEXT NOT NULL,
    issue_id TEXT NOT NULL,
    code TEXT NOT NULL UNIQUE,
    report TEXT NOT NULL,
    status TEXT NOT NULL,
    history TEXT NOT NULL DEFAULT '[]',
    solution TEXT,
    proposed_by TEXT,
    ai_tries INTEGER NOT NULL DEFAULT 0,
    dm_message_ids TEXT,
    result TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    closed_at TEXT,
    PRIMARY KEY (source, issue_id)
)
"""


TASK_SCHEMA = """
CREATE TABLE IF NOT EXISTS issue_tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    gathering INTEGER NOT NULL DEFAULT 1,
    last_report_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    reported_at TEXT,
    dm_message_ids TEXT,
    shown_text TEXT,
    finished_at TEXT
)
"""


_JSON_COLUMNS = ("report", "history", "solution")


def init_table(conn: sqlite3.Connection) -> None:
    """Create the tables. Issues stored before tasks existed join one task
    per source, already gathered, so they are reported together."""
    conn.execute(SCHEMA)
    conn.execute(TASK_SCHEMA)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(issues)").fetchall()}
    if "task_id" not in columns:
        conn.execute("ALTER TABLE issues ADD COLUMN task_id INTEGER")
    if "tell_outcome" not in columns:
        conn.execute("ALTER TABLE issues ADD COLUMN tell_outcome INTEGER NOT NULL DEFAULT 0")
    now = utcnow_iso()
    for (source,) in conn.execute(
        f"SELECT DISTINCT source FROM issues WHERE task_id IS NULL AND status IN ({', '.join('?' for _ in ACTIVE)})",
        ACTIVE,
    ).fetchall():
        cursor = conn.execute(
            "INSERT INTO issue_tasks (source, gathering, last_report_at, created_at) VALUES (?, 0, ?, ?)",
            (source, now, now),
        )
        conn.execute(
            f"UPDATE issues SET task_id = ?, dm_message_ids = NULL WHERE source = ? AND task_id IS NULL "
            f"AND status IN ({', '.join('?' for _ in ACTIVE)})",
            (cursor.lastrowid, source, *ACTIVE),
        )
    conn.commit()


def _decode(row: Optional[sqlite3.Row]) -> Optional[Dict[str, Any]]:
    if row is None:
        return None
    issue = dict(row)
    for column in _JSON_COLUMNS:
        if issue.get(column) is not None:
            issue[column] = json.loads(issue[column])
    return issue


def get(conn: sqlite3.Connection, source: str, issue_id: str) -> Optional[Dict[str, Any]]:
    return _decode(conn.execute(
        "SELECT * FROM issues WHERE source = ? AND issue_id = ?", (source, issue_id),
    ).fetchone())


def by_code(conn: sqlite3.Connection, code: str) -> Optional[Dict[str, Any]]:
    return _decode(conn.execute("SELECT * FROM issues WHERE code = ?", (code.upper(),)).fetchone())


def listing(conn: sqlite3.Connection, source: Optional[str] = None,
            statuses: Optional[Iterable[str]] = None) -> List[Dict[str, Any]]:
    """Issues, oldest change first, optionally of one source and some statuses."""
    query, args = "SELECT * FROM issues WHERE 1 = 1", []
    if source:
        query += " AND source = ?"
        args.append(source)
    statuses = list(statuses or ())
    if statuses:
        query += f" AND status IN ({', '.join('?' for _ in statuses)})"
        args.extend(statuses)
    query += " ORDER BY updated_at ASC"
    return [_decode(row) for row in conn.execute(query, args).fetchall()]


def _free_code(conn: sqlite3.Connection, source: str, issue_id: str) -> str:
    """The short code the administrator types for an issue: the same for the
    same issue, longer only if another issue already has the short one."""
    digest = base64.b32encode(hashlib.sha1(f"{source}/{issue_id}".encode()).digest()).decode()
    for length in range(6, 11):
        code = "I" + digest[:length]
        row = conn.execute("SELECT source, issue_id FROM issues WHERE code = ?", (code,)).fetchone()
        if row is None or (row["source"], row["issue_id"]) == (source, issue_id):
            return code
    raise ValueError("no free issue code")


def history_entry(by: str, step: str, result: str = "", **extra: Any) -> Dict[str, Any]:
    entry = {"at": utcnow_iso(), "by": by, "step": step, "result": result}
    entry.update({k: v for k, v in extra.items() if v})
    return entry


def gathering_task(conn: sqlite3.Connection, source: str) -> int:
    """The source's task that is still taking reports, or a new one."""
    row = conn.execute(
        "SELECT id FROM issue_tasks WHERE source = ? AND gathering = 1 ORDER BY id DESC LIMIT 1", (source,),
    ).fetchone()
    now = utcnow_iso()
    if row is not None:
        conn.execute("UPDATE issue_tasks SET last_report_at = ? WHERE id = ?", (now, row[0]))
        return row[0]
    return conn.execute(
        "INSERT INTO issue_tasks (source, gathering, last_report_at, created_at) VALUES (?, 1, ?, ?)",
        (source, now, now),
    ).lastrowid


def save_report(conn: sqlite3.Connection, report: Dict[str, Any], task_id: Optional[int] = None) -> Dict[str, Any]:
    """Store a reported issue in the source's gathering task (or `task_id`).
    Reporting one that is still open changes nothing, so a retried request
    is safe; reporting one that was fixed or closed opens it again with the
    new report, in the new task."""
    now = utcnow_iso()
    existing = get(conn, report["source"], report["issue_id"])
    if existing and existing["status"] in ACTIVE:
        return existing
    task_id = task_id or gathering_task(conn, report["source"])
    if existing:
        history = existing["history"] + [history_entry(report["source"], "reported_again", report["problem"])]
        conn.execute(
            """
            UPDATE issues SET report = ?, status = 'waiting_ai', history = ?, solution = NULL,
                proposed_by = NULL, ai_tries = 0, dm_message_ids = NULL, result = NULL,
                updated_at = ?, closed_at = NULL, task_id = ?, tell_outcome = 0
            WHERE source = ? AND issue_id = ?
            """,
            (json.dumps(report), json.dumps(history), now, task_id, report["source"], report["issue_id"]),
        )
    else:
        conn.execute(
            """
            INSERT INTO issues (source, issue_id, code, report, status, created_at, updated_at, task_id)
            VALUES (?, ?, ?, ?, 'waiting_ai', ?, ?, ?)
            """,
            (report["source"], report["issue_id"], _free_code(conn, report["source"], report["issue_id"]),
             json.dumps(report), now, now, task_id),
        )
    conn.commit()
    return get(conn, report["source"], report["issue_id"])


def save_batch(conn: sqlite3.Connection, source: str, reports: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Store a batch as one task and stop it gathering: the integration has
    reported all of it, so the task is reported as soon as it is settled."""
    task_id = gathering_task(conn, source)
    saved = [save_report(conn, report, task_id) for report in reports]
    conn.execute("UPDATE issue_tasks SET gathering = 0 WHERE id = ?", (task_id,))
    conn.commit()
    return saved


def end_gathering(conn: sqlite3.Connection, quiet_seconds: int) -> None:
    """Tasks that got no report for `quiet_seconds` take no more."""
    cutoff = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=quiet_seconds)).isoformat()
    conn.execute("UPDATE issue_tasks SET gathering = 0 WHERE gathering = 1 AND last_report_at < ?", (cutoff,))
    conn.commit()


def get_task(conn: sqlite3.Connection, task_id: int) -> Optional[Dict[str, Any]]:
    row = conn.execute("SELECT * FROM issue_tasks WHERE id = ?", (task_id,)).fetchone()
    return dict(row) if row is not None else None


def open_tasks(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    """Gathered tasks not finished yet: unreported, or reported and still shown."""
    return [dict(row) for row in conn.execute(
        "SELECT * FROM issue_tasks WHERE gathering = 0 AND finished_at IS NULL ORDER BY id",
    ).fetchall()]


def task_issues(conn: sqlite3.Connection, task_id: int) -> List[Dict[str, Any]]:
    return [_decode(row) for row in conn.execute(
        "SELECT * FROM issues WHERE task_id = ? ORDER BY created_at, issue_id", (task_id,),
    ).fetchall()]


def update_task(conn: sqlite3.Connection, task_id: int, **fields: Any) -> None:
    columns = ", ".join(f"{column} = ?" for column in fields)
    conn.execute(f"UPDATE issue_tasks SET {columns} WHERE id = ?", (*fields.values(), task_id))
    conn.commit()


def update(conn: sqlite3.Connection, issue: Dict[str, Any], expected: Optional[Iterable[str]] = None,
           **fields: Any) -> bool:
    """Change an issue, only while its status is one of `expected` (when
    given): the API and the AI's work run side by side. True if changed."""
    fields["updated_at"] = utcnow_iso()
    columns, args = [], []
    for column, value in fields.items():
        columns.append(f"{column} = ?")
        args.append(json.dumps(value) if column in _JSON_COLUMNS and value is not None else value)
    query = f"UPDATE issues SET {', '.join(columns)} WHERE source = ? AND issue_id = ?"
    args += [issue["source"], issue["issue_id"]]
    expected = list(expected or ())
    if expected:
        query += f" AND status IN ({', '.join('?' for _ in expected)})"
        args.extend(expected)
    cursor = conn.execute(query, args)
    conn.commit()
    return cursor.rowcount > 0


def add_evidence(conn: sqlite3.Connection, issue: Dict[str, Any], evidence: Dict[str, Any]) -> bool:
    """Evidence the integration looked up for the administrator's hint, merged
    into the report's evidence; the local AI then tries again. True if added."""
    if not isinstance(evidence, dict) or not evidence:
        raise ValueError("evidence must be a non-empty JSON object")
    report = dict(issue["report"])
    merged = dict(report.get("evidence") or {})
    merged.update(evidence)
    if len(json.dumps(merged)) > MAX_EVIDENCE_BYTES:
        raise ValueError("the evidence would be larger than 100 KB")
    report["evidence"] = merged
    history = issue["history"] + [history_entry(issue["source"], "evidence",
                                                "looked up evidence for the hint: " + ", ".join(sorted(evidence)))]
    return update(conn, issue, ("waiting_evidence",), report=report, history=history, status="waiting_ai")


def end_evidence_wait(conn: sqlite3.Connection, seconds: int) -> int:
    """Issues whose evidence for a hint hasn't come within `seconds` go to the
    local AI without it. Returns how many."""
    moved = 0
    for issue in listing(conn, statuses=("waiting_evidence",)):
        if _age_seconds(issue["updated_at"]) >= seconds:
            history = issue["history"] + [history_entry(issue["source"], "no_evidence",
                                                        "looked up nothing for the hint in time")]
            moved += update(conn, issue, ("waiting_evidence",), status="waiting_ai", history=history)
    return moved


def prune(conn: sqlite3.Connection, keep_days: int) -> int:
    """Forget fixed and closed issues older than `keep_days`, and finished
    tasks none of whose issues are left."""
    cutoff = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=keep_days)).isoformat()
    cursor = conn.execute(
        "DELETE FROM issues WHERE status IN ('fixed', 'closed') AND updated_at < ?", (cutoff,),
    )
    conn.execute(
        "DELETE FROM issue_tasks WHERE finished_at IS NOT NULL "
        "AND NOT EXISTS (SELECT 1 FROM issues WHERE issues.task_id = issue_tasks.id)"
    )
    conn.commit()
    return cursor.rowcount


def to_api(issue: Dict[str, Any]) -> Dict[str, Any]:
    report = issue["report"]
    return {
        "source": issue["source"],
        "issue_id": issue["issue_id"],
        "code": issue["code"],
        "status": issue["status"],
        "kind": report["kind"],
        "title": report["title"],
        "subject": report["subject"],
        "problem": report["problem"],
        "solution": issue["solution"],
        "proposed_by": issue["proposed_by"],
        "history": issue["history"],
        "result": issue["result"],
        "task": issue.get("task_id"),
        "created_at": issue["created_at"],
        "updated_at": issue["updated_at"],
        "closed_at": issue["closed_at"],
    }


# --- The local AI ----------------------------------------------------------------


SYSTEM_PROMPT = (
    "You help run a self-hosted media server. A service found a problem it could not fix by "
    "itself and sent everything it knows about it. Decide whether that evidence is enough to "
    "fill in the fix the service can apply.\n"
    "Rules:\n"
    "- Use only what the evidence shows; never answer from general knowledge alone.\n"
    "- The evidence includes what the service shows today, which is what looked wrong or "
    "doubtful. Where it disagrees with the rest of the evidence, the rest wins.\n"
    "- Follow each field's description (for example, which credit counts as the artist).\n"
    "- A field marked from_evidence must be copied exactly as it is written somewhere in the "
    "evidence (you may leave out words around it, but never add, translate or respell).\n"
    "- If the evidence does not settle the answer, or two answers fit it equally well, say it "
    "is not fixable.\n"
    "- Earlier tries and what became of them are listed; never give an answer that is in "
    "answers_that_failed, also not with other spelling or spacing. If the only answer the "
    "evidence supports is one of those, say it is not fixable and what a person should check.\n"
    "- hints_from_the_administrator come from the person who knows the answer: they outrank "
    "everything else. Build the answer on them, and take only what a hint leaves open from the "
    "evidence that agrees with it (a catalogue entry with the hinted title, near the file's length). "
    "Never answer with a value the hint says is wrong, and never fall back to an answer the hint "
    "contradicts.\n"
    "Reply with JSON only, in one of these two forms. Your answer is the first candidate; you "
    "may add up to two more that the evidence supports too, best first, in case the first cannot "
    "be applied:\n"
    '{"fixable": true, "candidates": [{"values": {"<field>": "<value>"}, "explanation": "<what '
    'was wrong and which evidence shows each right value, in one or two sentences>"}]}\n'
    '{"fixable": false, "explanation": "<why a person is needed, in one or two sentences>", '
    '"ask": "<what the person should check or decide, in one sentence>"}'
)


def _values_text(values: Optional[Dict[str, str]]) -> str:
    return ", ".join(f'{name} "{value}"' for name, value in (values or {}).items())


def _tried(issue: Dict[str, Any], for_person: bool = False) -> List[str]:
    """Every try so far, in words: the integration's own, then Debugarr's.
    For the administrator the AI's reasons are left to "why you're needed"."""
    report = issue["report"]
    source = report["source"]
    lines = [f"{source}: {a['method']} — {a['result']}" for a in report["attempts"]]
    for entry in issue["history"]:
        step, result, values = entry["step"], entry.get("result", ""), _values_text(entry.get("values"))
        if step == "proposed":
            lines.append(f"Local AI: suggested {values}" + (f" — {result}" if result else ""))
        elif step == "rejected":
            lines.append(f"Local AI: suggested {values}, which was not used: {result}" if values
                         else f"Local AI: its answer was not used: {result}")
        elif step == "no_fix":
            lines.append("Local AI: read the evidence and could not settle it" if for_person else f"Local AI: {result}")
        elif step == "unreadable":
            lines.append("Local AI: its answer could not be read")
        elif step == "fix_failed":
            lines.append(f"{source} could not apply {values}: {result}" if values
                         else f"{source} could not apply the fix: {result}")
        elif step == "person_values":
            lines.append(f"You: gave {values}")
        elif step == "hint":
            lines.append(f"You: hint — {result}")
        elif step == "reported_again":
            lines.append(f"{source}: the problem came back — {result}")
        elif step == "evidence":
            lines.append(f"{source}: {result}")
        elif step == "no_evidence":
            lines.append(f"{source}: {result}")
    return lines


def build_prompt(issue: Dict[str, Any]) -> str:
    report = issue["report"]
    data = {
        "service": report["source"],
        "kind": report["kind"],
        "issue": report["title"],
        "about": report["subject"],
        "problem": report["problem"],
        "facts": report["facts"],
        "already_tried": _tried(issue),
        "fix": {
            "description": report["fix_description"],
            "fields": [
                {"name": f["name"], "description": f["description"],
                 "required": f["required"], "from_evidence": f["from_evidence"]}
                for f in report["fields"]
            ],
        },
        "answers_that_failed": [
            {"values": e["values"], "why_it_failed": e.get("result", "")}
            for e in issue["history"] if e["step"] == "fix_failed" and e.get("values")
        ],
        "hints_from_the_administrator": [e["result"] for e in issue["history"] if e["step"] == "hint"],
        "evidence": report["evidence"],
    }
    return json.dumps(data, ensure_ascii=False, indent=1)


def ask_local_ai(base: str, model: str, api_key: str, system: str, prompt: str,
                 timeout: int) -> Tuple[bool, str]:
    """(True, the reply), or (False, why) when the local AI could not be
    reached or did not answer. Safe to call from a background thread."""
    return ai.chat(base, model, api_key,
                   [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
                   max_tokens=1000, timeout=timeout)


def parse_ai_reply(text: str) -> Optional[Dict[str, Any]]:
    """The JSON object in the AI's reply (after any reasoning or code fence)."""
    return ai.json_object(text, "fixable")


_QUOTES = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"',
                         "–": "-", "—": "-", " ": " "})


def normalize(text: Any) -> str:
    """Text compared loosely: Unicode forms, quotes and dashes, case, spacing."""
    return " ".join(unicodedata.normalize("NFKC", str(text)).translate(_QUOTES).casefold().split())


def _strings(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        yield str(value)
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def evidence_text(issue: Dict[str, Any]) -> str:
    """Everything the integration and the administrator said about the issue,
    one normalized line per piece: what a value from evidence must appear in."""
    report = issue["report"]
    parts = [report["subject"], report["problem"], *report["facts"]]
    parts += [f"{a['method']} {a['result']}" for a in report["attempts"]]
    parts += [f["current"] for f in report["fields"]]
    parts += list(_strings(report["evidence"]))
    parts += [e.get("result", "") for e in issue["history"] if e["step"] == "hint"]
    return "\n".join(normalize(p) for p in parts if p)


def _short(value: Any, limit: int) -> str:
    return " ".join(str(value).split())[:limit] if isinstance(value, str) else ""


MAX_CANDIDATES = 3


def _needs_boundary(char: str) -> bool:
    """Letters and digits of scripts that put spaces between words."""
    return unicodedata.category(char) in ("Lu", "Ll", "Lt", "Lm", "Nd")


def appears(value: str, corpus: str) -> bool:
    """Whether a normalized value is written in the evidence as whole words:
    "Tide" is not in "Tides". Scripts without spaces between words (Chinese,
    Japanese, Thai) are matched anywhere."""
    if not value:
        return False
    start = corpus.find(value)
    while start != -1:
        end = start + len(value)
        cut_before = start > 0 and _needs_boundary(corpus[start - 1]) and _needs_boundary(value[0])
        cut_after = end < len(corpus) and _needs_boundary(corpus[end]) and _needs_boundary(value[-1])
        if not cut_before and not cut_after:
            return True
        start = corpus.find(value, start + 1)
    return False


def _candidates(reply: Dict[str, Any]) -> List[Tuple[Any, str]]:
    """The AI's answers in its order of preference, each with its
    explanation: `candidates`, or a single `values`."""
    found: List[Tuple[Any, str]] = []
    listed = reply.get("candidates")
    if isinstance(listed, list):
        for item in listed[:MAX_CANDIDATES]:
            if isinstance(item, dict) and isinstance(item.get("values"), dict):
                found.append((item["values"], _short(item.get("explanation"), 500)))
    return found or [(reply.get("values"), "")]


def check_answer(issue: Dict[str, Any], reply: Dict[str, Any]) -> Dict[str, Any]:
    """What the AI's reply amounts to. {"fix": values, "explanation"} for its
    first answer that holds up; otherwise {"fix": None, "why", "ask"}, with
    "rejected": True when it offered values and none held up (and "values",
    "why" of the first)."""
    explanation = _short(reply.get("explanation"), 500)
    if reply.get("fixable") is not True:
        return {"fix": None, "why": explanation or "The local AI could not tell from the evidence.",
                "ask": _short(reply.get("ask"), 300)}
    first_problem: Optional[Dict[str, Any]] = None
    for values, why in _candidates(reply):
        verdict = _check_values(issue, values, why or explanation)
        if not verdict.get("rejected"):
            return verdict
        first_problem = first_problem or verdict
    return first_problem or {"fix": None, "why": "it gave no values", "ask": "", "rejected": True,
                             "values": None, "repeat": False}


def _check_values(issue: Dict[str, Any], values: Any, explanation: str) -> Dict[str, Any]:
    """One answer of the AI against the fix's fields and the evidence."""
    def rejected(reason: str, repeat: bool = False) -> Dict[str, Any]:
        shown = {k: str(v)[:MAX_VALUE] for k, v in values.items()} if isinstance(values, dict) else None
        return {"fix": None, "why": reason, "ask": "", "rejected": True, "values": shown, "repeat": repeat}

    if not isinstance(values, dict) or not values:
        return rejected("it gave no values")
    fields = {f["name"]: f for f in issue["report"]["fields"]}
    unknown = sorted(name for name in values if name not in fields)
    if unknown:
        return rejected(f"it named fields this fix doesn't have ({', '.join(unknown)})")
    corpus = evidence_text(issue)
    solution: Dict[str, str] = {}
    for name, field in fields.items():
        value = values.get(name)
        if value is None or (isinstance(value, str) and not value.strip()):
            if field["current"]:
                solution[name] = field["current"]
            elif field["required"]:
                return rejected(f"it left {name} empty")
            continue
        if not isinstance(value, str) or len(value) > MAX_VALUE:
            return rejected(f"its {name} is not a short text")
        value = " ".join(value.split())
        if field["from_evidence"] and not appears(normalize(value), corpus):
            return rejected(f'it gave "{value}" for {name}, which appears nowhere in the evidence')
        solution[name] = value
    if all(normalize(solution.get(name, "")) == normalize(field["current"]) for name, field in fields.items()):
        # The current values back: the AI sees nothing to change.
        return {"fix": None, "ask": "",
                "why": "The local AI found nothing to change" + (f": {explanation}" if explanation else ".")}
    for entry in issue["history"]:
        if entry["step"] == "fix_failed" and _same_values(entry.get("values"), solution):
            return rejected("it repeated an answer that already failed", repeat=True)
    return {"fix": solution, "explanation": explanation}


def _same_values(one: Optional[Dict[str, str]], other: Dict[str, str]) -> bool:
    """The same answer, whatever its case, spacing or quote style."""
    return isinstance(one, dict) and {k: normalize(v) for k, v in one.items()} == {k: normalize(v) for k, v in other.items()}


# --- The administrator --------------------------------------------------------


def parse_values(text: str, fields: List[Dict[str, Any]]) -> Dict[str, str]:
    """The administrator's `field="value"` pairs. Raises ValueError with how
    to write them."""
    names = [f["name"] for f in fields]
    usage = "Write each value as " + " ".join(f'{name}="…"' for name in names[:3]) + "."
    # Phones turn straight quotes into curly ones.
    text = (text or "").translate({0x201C: '"', 0x201D: '"', 0x201E: '"'})
    try:
        tokens = shlex.split(text)
    except ValueError:
        raise ValueError(f"A quote is missing. {usage}") from None
    values: Dict[str, str] = {}
    for token in tokens:
        name, sep, value = token.partition("=")
        name = name.strip().lower()
        value = " ".join(value.split())
        if not sep or name not in names:
            raise ValueError(f"Unknown field `{name or token}`; this issue has {', '.join(names)}. {usage}")
        if not value or len(value) > MAX_VALUE:
            raise ValueError(f"Give {name} a value of up to {MAX_VALUE} characters. {usage}")
        values[name] = value
    if not values:
        raise ValueError(usage)
    return values


def merge_values(fields: List[Dict[str, Any]], values: Dict[str, str]) -> Dict[str, str]:
    """The administrator's values, with the current value of any field they left out."""
    merged = {}
    for field in fields:
        value = values.get(field["name"]) or field["current"]
        if value:
            merged[field["name"]] = value
    return merged


def why_needed(issue: Dict[str, Any]) -> Tuple[str, str]:
    """(why a person is needed, what they should check) from the latest step."""
    report = issue["report"]
    source = report["source"]
    if not report["fields"]:
        return report["needs_person"] or f"{source} has nothing the local AI could fill in.", ""
    for entry in reversed(issue["history"]):
        step, result = entry["step"], entry.get("result", "")
        if step == "rejected" and entry.get("repeat"):
            continue                     # a repeat: the failure it repeats is the reason
        if step == "no_ai":
            return "No local AI is configured, so a person has to look.", ""
        if step == "fix_failed":
            return f"{source} could not apply the fix: {result}", ""
        if step == "rejected":
            return f"The local AI's answer did not hold up: {result}.", ""
        if step == "no_fix":
            return result, entry.get("ask", "")
        if step == "unreadable":
            return "The local AI's answers could not be read.", ""
    return report["needs_person"] or "The local AI could not settle it.", ""


def person_message(issue: Dict[str, Any], ai_available: bool, with_buttons: bool = False) -> str:
    """The administrator's message about an issue a person has to look at;
    `with_buttons` when it is shown above the issue's buttons."""
    report = issue["report"]
    code, source, fields = issue["code"], report["source"], report["fields"]
    lines = [f"🛠️ **{source} needs you** — `{code}`",
             f"**{report['title']}**" + (f": {report['subject']}" if report["subject"] else ""),
             f"**What's wrong:** {report['problem']}"]
    if fields:
        lines.append("**Now:** " + " · ".join(f"{f['name']}: {f['current'] or '(missing)'}" for f in fields))
    if report["link"]:
        lines.append(f"**Open:** {report['link']}")
    if report["facts"]:
        lines += ["", "**What's known**"] + [
            f"• {fact if len(fact) <= SHOWN_FACT_LENGTH else fact[:SHOWN_FACT_LENGTH - 1] + '…'}"
            for fact in report["facts"][:SHOWN_FACTS]]
    tried = _tried(issue, for_person=True)
    if tried:
        lines += ["", "**What was tried**"] + [f"• {line}" for line in tried]
    why, ask = why_needed(issue)
    lines += ["", f"**Why you're needed:** {why}"]
    if ask:
        lines.append(f"**To check:** {ask}")
    lines += ["", "**Use the buttons below, or reply with one of:**" if with_buttons else "**Reply with one of:**"]
    if fields:
        example = " ".join(f'{f["name"]}="…"' for f in fields[:3])
        lines.append(f"`!bug set {code} {example}` — the right values; {source} applies them")
        if ai_available:
            lines.append(f"`!bug retry {code} <hint>` — the local AI tries again with your hint")
    lines.append(f"`!bug done {code}` — it's fixed, or fine as it is")
    return "\n".join(lines)


# --- The task's one message ------------------------------------------------------


def _age_seconds(iso: str) -> float:
    try:
        then = datetime.datetime.fromisoformat(iso)
    except (TypeError, ValueError):
        return 0.0
    return (datetime.datetime.now(datetime.timezone.utc) - then).total_seconds()


def task_settled(found: List[Dict[str, Any]], apply_wait_seconds: int) -> bool:
    """Whether every issue of a task has an outcome: none is waiting for the
    local AI (an outage is waited out, never reported), and the integration
    applied each fix or has had `apply_wait_seconds` to do it."""
    if not found:
        return False
    for issue in found:
        if issue["status"] in ("waiting_ai", "waiting_evidence"):
            return False
        if issue["status"] == "fix_ready" and _age_seconds(issue["updated_at"]) < apply_wait_seconds:
            return False
    return True


def worth_telling(found: List[Dict[str, Any]]) -> bool:
    """A task whose issues were all closed by the integration (they went away
    before any outcome) is not worth a message."""
    return any(issue["status"] != "closed" for issue in found)


def needs_admin(found: List[Dict[str, Any]]) -> bool:
    return any(issue["status"] in ACTIVE for issue in found)


def _clip(text: str, limit: int) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _changed_values(issue: Dict[str, Any], values: Optional[Dict[str, str]] = None) -> str:
    """The values that differ from what the integration shows (all of them
    if none does)."""
    values = issue["solution"] if values is None else values
    current = {field["name"]: field["current"] for field in issue["report"]["fields"]}
    changed = {name: value for name, value in (values or {}).items()
               if normalize(value) != normalize(current.get(name, ""))}
    return _values_text(changed or values)


SUBJECT_LENGTH = 70


def _subject(issue: Dict[str, Any], length: int = SUBJECT_LENGTH) -> str:
    report = issue["report"]
    return _clip(report["subject"] or report["title"], length)


def short_subject(issue: Dict[str, Any]) -> str:
    """What an issue is about, short enough for a menu entry."""
    return _subject(issue, 80)


def short_why(issue: Dict[str, Any]) -> str:
    """Why a person is needed, in a few words: what the local AI asks, or
    what failed and why. `!bug show` has the whole story."""
    report = issue["report"]
    if not report["fields"]:
        return report["needs_person"] or f"{report['source']} has nothing the local AI could fill in"
    for entry in reversed(issue["history"]):
        step, result = entry["step"], entry.get("result", "")
        if step == "rejected" and entry.get("repeat"):
            continue
        if step == "fix_failed":
            tried = _changed_values(issue, entry.get("values") or {})
            return f"{tried} failed: {result}" if tried else f"the fix failed: {result}"
        if step == "no_fix":
            if entry.get("ask"):
                return f"the AI asks: {entry['ask']}"
            if result.startswith("The local AI found nothing to change"):
                return "the local AI found nothing to change"
            return result
        if step == "rejected":
            return f"the AI's answer didn't hold up: {result}"
        if step == "unreadable":
            return "the local AI's answers couldn't be read"
        if step == "no_ai":
            return "no local AI is configured"
    return report["needs_person"] or "the local AI couldn't settle it"


def _fixed_line(issue: Dict[str, Any]) -> str:
    who = "your values" if issue["proposed_by"] == "person" else LOCAL_AI
    what = _changed_values(issue) if issue["solution"] else (issue["result"] or "fixed")
    return _clip(f"• {_subject(issue)}: {what} ({who})", SUMMARY_LINE)


def _need_lines(group: List[Dict[str, Any]], why_length: int, subject_length: int) -> List[str]:
    """One line per issue; a reason every issue of the group shares is said
    once, on the group's heading. `why_length` 0 leaves the other reasons out."""
    whys = [short_why(issue) for issue in group]
    shared = whys[0] if len(set(whys)) == 1 else ""
    heading = f"**{group[0]['report']['title']}** ({len(group)})"
    if shared:
        heading = _clip(f"{heading}: {shared}", max(why_length, 100) + len(heading))
    lines = [heading]
    for issue, why in zip(group, whys):
        line = f"• `{issue['code']}` {_subject(issue, subject_length)}"
        if why_length and not shared:
            line += " — " + _clip(why, why_length)
        lines.append(line)
    return lines


def task_message(source: str, found: List[Dict[str, Any]], ai_available: bool) -> str:
    """The one message about a worked-through task: what the local AI (or
    the administrator) fixed, and what needs a person and why. Kept within
    one Discord message; `!bug show <code>` has each issue's details."""
    by_status: Dict[str, List[Dict[str, Any]]] = {status: [] for status in STATUSES}
    for issue in found:
        by_status[issue["status"]].append(issue)
    need = by_status["needs_person"]
    counts = [(len(by_status["fixed"]), "fixed"), (len(need), "need you"),
              (len(by_status["fix_ready"]), f"still with {source}"),
              (len(by_status["waiting_ai"]), "with the local AI again"), (len(by_status["closed"]), "closed")]
    head = [f"🛠️ **{source}: {len(found)} issue{'s' if len(found) != 1 else ''} worked through** — "
            + " · ".join(f"{count} {label}" for count, label in counts if count)]

    fixed = ["", "**Fixed**"] + [_fixed_line(issue) for issue in by_status["fixed"]] if by_status["fixed"] else []
    pending = (["", f"**Still with {source}** (fix sent, no outcome yet)"]
               + [f"• `{i['code']}` {_subject(i)}" for i in by_status["fix_ready"]]) if by_status["fix_ready"] else []
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for issue in need:
        groups.setdefault(issue["report"]["title"], []).append(issue)

    if need:
        replies = ["`!bug show <code>` details"]
        if any(issue["report"]["fields"] for issue in need):
            replies.append('`!bug set <code> field="…"` your values')
            if ai_available:
                replies.append("`!bug retry <code> <hint>` the local AI again")
        replies.append("`!bug done <code>` handled")
        footer = ["", "Choose an issue from the menu, or reply " + " · ".join(replies)]
    else:
        footer = ["", "Nothing needs you."]

    def assemble(why_length: int, subject_length: int, shown: Optional[int] = None) -> str:
        need_lines: List[str] = []
        listed = 0
        for group in groups.values():
            group = group if shown is None else group[:max(0, shown - listed)]
            if not group:
                continue
            need_lines += [""] + _need_lines(group, why_length, subject_length)
            listed += len(group)
        if shown is not None and listed < len(need):
            need_lines.append(f"…and {len(need) - listed} more: `!bug issues` lists them all")
        return "\n".join(head + fixed + pending + need_lines + footer)

    # Shorter titles and reasons until it fits; then fewer issues listed.
    for why_length, subject_length in ((SUMMARY_LINE, SUBJECT_LENGTH), (90, 60), (70, 45), (55, 38), (0, 45)):
        text = assemble(why_length, subject_length)
        if len(text) <= SUMMARY_LIMIT:
            return text
    shown = len(need)
    while len(text) > SUMMARY_LIMIT and shown > 0:
        shown -= 1
        text = assemble(0, 38, shown=shown)
    return text[:SUMMARY_LIMIT]


def outcome_note(issue: Dict[str, Any]) -> str:
    """The short reply about an issue the administrator acted on (`set`,
    `retry`) once it has an outcome."""
    report, code = issue["report"], issue["code"]
    subject = report["subject"] or report["title"]
    if issue["status"] == "fixed":
        return _clip(f"✅ {report['source']} fixed `{code}` ({subject})"
                     + (f": {issue['result']}" if issue["result"] else ""), 1900)
    if issue["status"] == "needs_person":
        return _clip(f"🙋 `{code}` ({subject}) still needs you: {short_why(issue)}", 1900)
    return _clip(f"🧹 `{code}` ({subject}) was closed" + (f": {issue['result']}" if issue["result"] else "."), 1900)


def open_list(found: List[Dict[str, Any]]) -> str:
    """Every issue that needs the administrator, one line each."""
    if not found:
        return "No issue needs you."
    lines = [f"🙋 **{len(found)} issue{'s' if len(found) != 1 else ''} need you**"]
    for issue in found:
        line = _clip(f"• `{issue['code']}` {issue['source']}: {_subject(issue)} — {short_why(issue)}", SUMMARY_LINE)
        if len("\n".join(lines + [line])) > SUMMARY_LIMIT - 40:
            lines.append(f"…and {len(found) - len(lines) + 1} more")
            break
        lines.append(line)
    return "\n".join(lines)


def outcomes_to_tell(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    """Issues the administrator acted on that have an outcome to tell."""
    return [_decode(row) for row in conn.execute(
        "SELECT * FROM issues WHERE tell_outcome = 1 AND status IN ('fixed', 'needs_person', 'closed') "
        "ORDER BY updated_at",
    ).fetchall()]
