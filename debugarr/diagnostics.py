"""Diagnostics for a bug report: which containers' logs to collect, the logs, Plex data."""
from __future__ import annotations

import datetime
import json
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import ai


def container_messages(known_containers: List[str], title: str, description: str, topic: str = "") -> List[Dict[str, str]]:
    """The question for the local AI: which containers does this report concern?"""
    prompt = (
        "You are triaging a bug report for a self-hosted media server. "
        f"Known Docker containers: {', '.join(known_containers)}.\n\n"
        f"Bug title: {title}\n"
        f"Bug description: {description}\n"
        + (f"The reporter says it is about: {topic}\n" if topic else "")
        + "\nReply with JSON only: {\"containers\": [\"<name>\"]} with the 1-3 container names from the list "
        "above that are most likely related to this bug, or an empty list if none seem related."
    )
    return [{"role": "user", "content": prompt}]


def containers_in_reply(text: str, known_containers: List[str]) -> List[str]:
    """Up to three known container names from the AI's reply (an object with
    `containers`, or a bare list)."""
    reply = ai.json_object(text, "containers")
    names: Any = reply["containers"] if reply else None
    if names is None:
        match = re.search(r"\[.*?\]", re.sub(r"<think>.*?</think>", "", text or "", flags=re.DOTALL), re.DOTALL)
        try:
            names = json.loads(match.group(0)) if match else []
        except ValueError:
            names = []
    known = set(known_containers)
    return [n for n in names if isinstance(n, str) and n in known][:3] if isinstance(names, list) else []


# --- What the logs show, and duplicates --------------------------------------------

TROUBLE = re.compile(r"(?i)\b(error|warn(ing)?|fail(ed|ure)?|exception|traceback|time[d ]?out|refused|denied|"
                     r"critical|fatal|unable|cannot|can't|not found|invalid|unauthori[sz]ed|forbidden)\b")
# What is hidden in a log line before the AI sees it, in this order: whole
# credential headers, auth schemes, values of anything named like a secret
# (name: "quoted value", name=value, name value), passwords in URLs, signed
# tokens, and any long random-looking string. It errs on the side of hiding
# too much; it is still a best effort, which is why AI_LOG_TRIAGE is a choice.
HIDDEN = "[hidden]"
_NAME = r"[\w-]*(?:token|key|secret|password|passwd|pwd|credential)[\w-]*"
_VALUE = r"(?:[^\s\"'&,;\\]|\\(?![\"']))"      # one character of an unquoted value
REDACTIONS = (
    (re.compile(r"(?i)\b((?:proxy-)?authorization|(?:set-)?cookie|x-[\w-]*(?:token|key|secret)[\w-]*)\b"
                r"(\\?[\"']?\s*[:=]).*$"),
     lambda m: f"{m.group(1)}{m.group(2)} {HIDDEN}"),
    (re.compile(r"(?i)\b(bearer|basic|digest)\s+[A-Za-z0-9._~+/=-]{6,}"), lambda m: f"{m.group(1)} {HIDDEN}"),
    (re.compile(r"(?i)(" + _NAME + r")(\\?[\"']?\s*[:=]\s*\\?)([\"'])((?:\\.|[^\"'\\])*)"),
     lambda m: f"{m.group(1)}{m.group(2)}{m.group(3)}{HIDDEN}"),
    (re.compile(r"(?i)(" + _NAME + r")(\\?[\"']?\s*[:=]\s*)(?!\[hidden\])(" + _VALUE + r"+)"),
     lambda m: f"{m.group(1)}{m.group(2)}{HIDDEN}"),
    (re.compile(r"(?i)\b(" + _NAME + r"|authorization|cookie)(\s+\\?[\"']?)(?!\[hidden\])(" + _VALUE + r"{6,})"),
     lambda m: f"{m.group(1)}{m.group(2)}{HIDDEN}"),
    (re.compile(r"://[^/\s:@]*:[^/\s@]+@"), lambda m: f"://{HIDDEN}@"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"), lambda m: HIDDEN),
    (re.compile(r"(?<![A-Za-z0-9_-])[A-Za-z0-9_+/=-]{32,}(?![A-Za-z0-9_-])"), lambda m: HIDDEN),
)


def redact(line: str) -> str:
    """A log line with everything that looks like a credential hidden."""
    for pattern, replacement in REDACTIONS:
        line = pattern.sub(replacement, line)
    return line

TRIAGE_PROMPT = (
    "You help triage a bug report for a self-hosted media server. You get the report, lines from "
    "the logs of related services from around the time of the report, and the titles of other "
    "open reports. Use only what is given.\n"
    "Reply with JSON only:\n"
    '{"summary": "<one or two sentences on what the log lines show about this problem; empty if '
    'they show nothing related>", "lines": ["<up to 3 of the given log lines, copied exactly, that '
    'show it>"], "duplicate_of": "<the id of an open report about the same problem, or null>"}\n'
    "A report is a duplicate only when it describes the same fault, not merely the same app."
)


EXCERPT_BUDGET = 6000      # characters of log shown to the AI for one report


def trim_excerpts(excerpts: Dict[str, List[str]], budget: int = EXCERPT_BUDGET) -> None:
    """Keep the question small enough to be answered quickly: the oldest
    line of the longest excerpt goes until all of them fit the budget."""
    def size(lines: List[str]) -> int:
        return sum(len(line) + 1 for line in lines)

    while excerpts and sum(size(lines) for lines in excerpts.values()) > budget:
        longest = max(excerpts, key=lambda name: size(excerpts[name]))
        excerpts[longest].pop(0)
        if not excerpts[longest]:
            del excerpts[longest]


def log_excerpt(text: str, limit: int = 30, line_length: int = 240) -> List[str]:
    """The last lines of a log that speak of trouble, with anything that looks
    like a credential hidden. These are all the AI is shown."""
    lines = [" ".join(line.split())[:line_length] for line in text.splitlines() if TROUBLE.search(line)]
    return [redact(line) for line in lines[-limit:]]


def triage_messages(bug: Dict[str, Any], excerpts: Dict[str, List[str]],
                    open_bugs: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    data = {
        "report": {"title": bug["title"], "description": bug["description"], "about": bug.get("topic") or ""},
        "log_lines": excerpts,
        "other_open_reports": [{"id": other["id"], "title": other["title"]} for other in open_bugs],
    }
    return [{"role": "system", "content": TRIAGE_PROMPT},
            {"role": "user", "content": json.dumps(data, ensure_ascii=False, indent=1)}]


def triage_from_reply(text: str, excerpts: Dict[str, List[str]], open_ids: Any) -> Optional[Dict[str, Any]]:
    """What holds up of the AI's triage: log lines it quoted that really are
    in the excerpts (the summary is kept only with one), and a duplicate that
    is an open report. None when nothing holds up."""
    reply = ai.json_object(text, "summary")
    if reply is None:
        return None
    lines: List[Dict[str, str]] = []
    quoted = reply.get("lines") if isinstance(reply.get("lines"), list) else []
    for quote in quoted:
        quote = " ".join(str(quote).split())
        if len(quote) < 12:
            continue
        for container, shown in excerpts.items():
            line = next((line for line in shown if quote in line), None)
            if line and all(found["line"] != line for found in lines):
                lines.append({"container": container, "line": line[:200]})
                break
    summary = " ".join(str(reply.get("summary") or "").split())[:400] if lines else ""
    duplicate = reply.get("duplicate_of")
    duplicate = duplicate if isinstance(duplicate, str) and duplicate in open_ids else None
    if not lines and not duplicate:
        return None
    return {"summary": summary, "lines": lines[:3], "duplicate_of": duplicate}


def triage_text(triage: Optional[Dict[str, Any]], titles: Dict[str, str]) -> str:
    """The triage as lines for the administrator's message."""
    if not triage:
        return ""
    parts: List[str] = []
    if triage.get("lines"):
        parts.append(f"🔎 **What the logs show:** {triage.get('summary') or 'these lines look related.'}")
        parts += [f"> `{item['container']}` {item['line'].replace('`', chr(39))}" for item in triage["lines"]]
    duplicate = triage.get("duplicate_of")
    if duplicate:
        title = titles.get(duplicate)
        parts.append(f"♻️ Possibly the same as `{duplicate}`" + (f" ({title[:80]})" if title else ""))
    return "\n".join(parts)


LOG_CAPTURE_AFTER = datetime.timedelta(minutes=5)


def log_window(reported_at: datetime.datetime, minutes_before: int,
               now: Optional[datetime.datetime] = None) -> tuple[int, int]:
    """(since, until) as Unix times: the minutes before the report and a few
    after it, however long diagnostics waited to start."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    since = reported_at - datetime.timedelta(minutes=minutes_before)
    until = min(reported_at + LOG_CAPTURE_AFTER, now)
    return int(since.timestamp()), int(until.timestamp())


def capture_container_logs(container_name: str, since_minutes: int, dest_path: Path,
                           reported_at: Optional[datetime.datetime] = None) -> bool:
    try:
        import docker
    except Exception:
        print("docker SDK not available; skipping log capture")
        return False

    client = None
    try:
        # DOCKER_HOST points at a socket proxy; without it the mounted socket is used.
        client = (docker.from_env() if os.getenv("DOCKER_HOST")
                  else docker.DockerClient(base_url="unix://var/run/docker.sock"))
        container = client.containers.get(container_name)
        since, until = log_window(reported_at or datetime.datetime.now(datetime.timezone.utc), since_minutes)
        raw = container.logs(since=since, until=until, timestamps=True, tail=5000)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        dest_path.write_text(raw.decode("utf-8", errors="replace"))
        return True
    except Exception as exc:
        print(f"Failed to capture logs for container '{container_name}': {exc}")
        return False
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass


def capture_plex_data(plex_url: str, plex_token: str, media_title: str, reporter_label: str, dest_path: Path) -> bool:
    if not plex_url or not plex_token or not media_title:
        return False
    try:
        from plexapi.server import PlexServer
        import requests as req
    except Exception:
        print("plexapi not available; skipping Plex data capture")
        return False

    try:
        session = req.Session()
        session.verify = os.getenv("PLEX_CA_BUNDLE") or os.getenv(
            "PLEX_VERIFY_TLS", "true",
        ).lower() not in ("0", "false", "no", "off")
        server = PlexServer(plex_url, plex_token, session=session)

        data: Dict[str, Any] = {"query_title": media_title, "reporter": reporter_label, "matches": []}
        for section in server.library.sections():
            if section.type not in ("movie", "show"):
                continue
            try:
                results = section.search(title=media_title)
            except Exception:
                results = []
            for item in results:
                match: Dict[str, Any] = {
                    "title": item.title,
                    "type": item.type,
                    "ratingKey": item.ratingKey,
                    "media": [],
                }
                for media in getattr(item, "media", []) or []:
                    for part in getattr(media, "parts", []) or []:
                        match["media"].append({
                            "file": getattr(part, "file", None),
                            "container": getattr(media, "container", None),
                            "videoCodec": getattr(media, "videoCodec", None),
                            "audioCodec": getattr(media, "audioCodec", None),
                            "resolution": getattr(media, "videoResolution", None),
                            "bitrate": getattr(media, "bitrate", None),
                            "duration": getattr(media, "duration", None),
                        })
                data["matches"].append(match)

        try:
            data["active_sessions"] = [
                {
                    "title": getattr(s, "title", None),
                    "usernames": getattr(s, "usernames", None),
                    "player_state": getattr(s.players[0], "state", None) if getattr(s, "players", None) else None,
                }
                for s in server.sessions()
            ]
        except Exception:
            data["active_sessions"] = []

        dest_path.parent.mkdir(parents=True, exist_ok=True)
        dest_path.write_text(json.dumps(data, indent=2, default=str))
        return True
    except Exception as exc:
        print(f"Failed to capture Plex data for '{media_title}': {exc}")
        return False
