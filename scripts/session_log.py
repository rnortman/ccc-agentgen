#!/usr/bin/env python3
"""Read Claude Code session logs: one record per API response.

The only module that knows the session-log format. `agent_usage.py`,
`cache_ttl_model.py` and `usage_extract.py` read logs through it.

A session log is a JSONL file under `<root>/<project>/`: `<session>.jsonl`
for a top-level session, `<session>/subagents/agent-*.jsonl` (beside a
`.meta.json` naming its agentType) for an in-process subagent.

- `read_session_file(path)` reads one file in one pass and returns its
  `Request`s in file order with the file's attribution and counts.
- `iter_session_files(roots)` walks the roots in a fixed order.
- `request_to_json` / `request_from_json` convert a `Request` to and from the
  request fields of a call record.

Standard library only; Python 3.11 or newer.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

def cache_writes(usage: dict) -> tuple[int, int]:
    total = usage.get("cache_creation_input_tokens") or 0
    split = usage.get("cache_creation")
    if isinstance(split, dict):
        w5 = split.get("ephemeral_5m_input_tokens") or 0
        w1 = split.get("ephemeral_1h_input_tokens") or 0
        if w5 + w1 == total:
            return w5, w1
    # No TTL breakdown: assume the 5-minute price.
    return total, 0


def parse_ts(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def session_label(agent_setting: str | None, entrypoint: str | None) -> str:
    """The agent a top-level session's usage is attributed to."""
    if agent_setting:
        return agent_setting
    return "(interactive)" if entrypoint == "cli" else "(sdk, no agent)"


def subagent_label(path: Path) -> str:
    """The agent an in-process subagent's log is attributed to, from its .meta.json."""
    agent_type = None
    try:
        agent_type = json.loads(path.with_suffix(".meta.json").read_text()).get("agentType")
    except (OSError, ValueError):
        pass
    return f"task:{agent_type or '(unknown)'}"


def iter_projects(roots: list[Path], project_filter: str | None):
    seen: set[str] = set()
    for root in roots:
        if not root.is_dir():
            continue
        for proj in sorted(root.iterdir()):
            real = os.path.realpath(proj)
            if real in seen or not proj.is_dir():
                continue
            seen.add(real)
            if project_filter and project_filter not in proj.name:
                continue
            yield proj


CCC_RE = re.compile(r"(?:^|[\s;&|(/])ccc\s+(run|resume)\b")
TASK_TOOL_ID_RE = re.compile(r"<tool-use-id>([^<\s]+)</tool-use-id>")

TRIGGER_FIRST = "first"
TRIGGER_RETRY = "(no new input: retry, continuation)"


def tool_label(name: str, inp: dict) -> str:
    if name == "Bash":
        m = CCC_RE.search(inp.get("command") or "")
        return f"ccc {m.group(1)}" if m else "Bash"
    if name in ("Agent", "Task"):
        return f"Agent({inp.get('subagent_type') or 'default'})"
    return name


def text_of(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(b.get("text") or "" for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


@dataclass(frozen=True)
class Prev:
    """The previous paired request of the same model in the same file."""

    start: datetime
    ttl: str | None
    cached: int  # its cache_read + cache_write_5m + cache_write_1h


@dataclass
class Request:
    """One API response, with the request that asked for it when the log has it."""

    message_id: str
    request_id: str
    ts: datetime | None
    model: str
    input: int = 0
    cache_write_5m: int = 0
    cache_write_1h: int = 0
    cache_read: int = 0
    output: int = 0
    speed: str | None = None
    entrypoint: str | None = None
    start: datetime | None = None  # the paired api-request's send time
    ttl: str | None = None  # TTL of the request's last cache breakpoint
    trigger: str | None = None  # what the request answered
    unanswered_before: int = 0
    prev: Prev | None = None
    shared_read: int = 0  # cache_read of the first paired request of this model in the file

    @property
    def key(self) -> tuple[str, str]:
        return (self.message_id, self.request_id)

    @property
    def cached(self) -> int:
        return self.cache_read + self.cache_write_5m + self.cache_write_1h

    @property
    def usage(self) -> dict:
        """The token counts in the Anthropic API's `usage` shape."""
        u = {
            "input_tokens": self.input,
            "output_tokens": self.output,
            "cache_read_input_tokens": self.cache_read,
            "cache_creation_input_tokens": self.cache_write_5m + self.cache_write_1h,
            "cache_creation": {
                "ephemeral_5m_input_tokens": self.cache_write_5m,
                "ephemeral_1h_input_tokens": self.cache_write_1h,
            },
        }
        if self.speed is not None:
            u["speed"] = self.speed
        return u


@dataclass
class SessionFile:
    requests: list[Request] = field(default_factory=list)
    agent_setting: str | None = None
    entrypoint: str | None = None
    owner_accounts: list[str] = field(default_factory=list)
    unanswered: int = 0
    bad_lines: int = 0


def _aware(ts: datetime | None) -> datetime | None:
    """A timestamp with no offset is UTC."""
    if ts is not None and ts.tzinfo is None:
        return ts.replace(tzinfo=timezone.utc)
    return ts


def parse_utc(s: str | None) -> datetime | None:
    """`parse_ts`, with a time that has no offset taken as UTC."""
    return _aware(parse_ts(s))


def parse_when(s: str) -> datetime:
    """A command-line ISO time, UTC unless it has an offset; ValueError when unparseable."""
    return _aware(datetime.fromisoformat(s))


def _int(v) -> int:
    return v if isinstance(v, int) else 0


@dataclass
class _Sent:
    """One `api-request` line: where it is in the file and whether a response took it."""
    pos: int
    id: str
    start: datetime
    ttl: str | None
    trigger: str | None
    model: str
    answered: bool = False


def read_session_file(path: Path, triggers: bool = True) -> SessionFile:
    """Read one session file, top-level or subagent, in one pass.

    A response is the first `assistant` line of a `message.id` with a
    non-empty `message.usage` and a model other than `<synthetic>`; later
    lines of the id are skipped. A line with usage and no `message.id` is a
    response each time it occurs and takes no part in pairing.

    Pairing: an `api-request` line with a parseable timestamp is a sent
    request. A response whose `requestRef` names a sent request's `id` in this
    file takes that request; one whose `requestRef` names none (a copy of
    another file's response) is unpaired. A response with no `requestRef`
    takes the most recent sent request if no response has taken it. A sent
    request no response takes is unanswered; a response's
    `unanswered_before` counts those sent since the previous paired response.
    A paired request's `prev` is the paired request of its model sent before
    it, and its `shared_read` is the `cache_read` of its model's first-sent one.

    With `triggers=False`, `user` lines and tool uses are not read and every
    request's `trigger` is None.
    """
    sf = SessionFile()
    seen_ids: set[str] = set()
    tools: dict[str, str] = {}  # tool_use id -> label
    trigger = TRIGGER_FIRST
    sent: list[_Sent] = []
    by_id: dict[str, _Sent] = {}  # api-request id -> its sent request, until taken
    resp_pos: list[int] = []  # line position of each of sf.requests
    sent_pos: list[int | None] = []  # line position of the sent request each of sf.requests took, or None

    def load(raw: bytes) -> dict | None:
        try:
            d = json.loads(raw)
        except ValueError:
            sf.bad_lines += 1
            return None
        if not isinstance(d, dict):
            sf.bad_lines += 1
            return None
        return d

    def note_entrypoint(d: dict) -> None:
        if sf.entrypoint is None and d.get("entrypoint") is not None:
            sf.entrypoint = d.get("entrypoint")

    with path.open("rb") as fh:
        for pos, raw in enumerate(fh):
            # Markers name values, not `"type":…` pairs, so a line written
            # with spaces after its separators still matches.
            marked = (b'"agent-setting"' in raw or b'"session-owner"' in raw
                      or b'"api-request"' in raw or b'"usage"' in raw)
            if not marked and triggers:
                marked = b'"assistant"' in raw or b'"user"' in raw
            if not marked:
                if sf.entrypoint is None and b'"entrypoint"' in raw:
                    d = load(raw)
                    if d is not None:
                        note_entrypoint(d)
                continue
            d = load(raw)
            if d is None:
                continue
            note_entrypoint(d)
            kind = d.get("type")
            if kind == "agent-setting":
                if d.get("agentSetting"):
                    sf.agent_setting = d["agentSetting"]
            elif kind == "session-owner":
                acct = d.get("accountUuid")
                if acct and acct not in sf.owner_accounts:
                    sf.owner_accounts.append(acct)
            elif kind == "api-request":
                ts = parse_utc(d.get("timestamp"))
                if ts is None:
                    continue
                cc = d.get("cacheControl") or []
                ttl = (cc[-1].get("value") or {}).get("ttl", "5m") if cc else None
                rid = d.get("id") if isinstance(d.get("id"), str) else ""
                sent.append(_Sent(pos, rid, ts, ttl, trigger if triggers else None,
                                  (d.get("params") or {}).get("model") or "?"))
                if rid:
                    by_id[rid] = sent[-1]
                trigger = TRIGGER_RETRY
            elif kind == "assistant":
                msg = d.get("message") or {}
                if not isinstance(msg, dict):
                    continue
                if triggers:
                    for b in msg.get("content") or []:
                        if isinstance(b, dict) and b.get("type") == "tool_use":
                            tools[b.get("id", "")] = tool_label(b.get("name", "?"), b.get("input") or {})
                usage = msg.get("usage")
                if not usage or not isinstance(usage, dict) or msg.get("model") == "<synthetic>":
                    continue
                mid = msg.get("id") or ""
                if mid:
                    if mid in seen_ids:
                        continue
                    seen_ids.add(mid)
                w5, w1 = cache_writes(usage)
                req = Request(
                    message_id=mid,
                    request_id=d.get("requestId") or d.get("uuid") or "",
                    ts=parse_utc(d.get("timestamp")),
                    model=msg.get("model") or "?",
                    input=_int(usage.get("input_tokens")),
                    cache_write_5m=_int(w5),
                    cache_write_1h=_int(w1),
                    cache_read=_int(usage.get("cache_read_input_tokens")),
                    output=_int(usage.get("output_tokens")),
                    speed=usage.get("speed"),
                    entrypoint=d.get("entrypoint"),
                )
                ref = d.get("requestRef")
                if not mid:
                    taken = None
                elif ref:
                    taken = by_id.pop(ref, None)
                else:
                    taken = sent[-1] if sent and not sent[-1].answered else None
                    if taken is not None:
                        by_id.pop(taken.id, None)
                if taken is not None:
                    taken.answered = True
                    req.model = msg.get("model") or taken.model
                    req.start, req.ttl, req.trigger = taken.start, taken.ttl, taken.trigger
                sf.requests.append(req)
                resp_pos.append(pos)
                sent_pos.append(taken.pos if taken is not None else None)
            elif kind == "user" and triggers and not d.get("isMeta"):
                content = (d.get("message") or {}).get("content")
                results = [b for b in content if isinstance(b, dict) and b.get("type") == "tool_result"] \
                    if isinstance(content, list) else []
                if results:
                    names = sorted({tools.get(b.get("tool_use_id", ""), "?") for b in results})
                    trigger = "tool: " + ", ".join(names)
                    continue
                text = text_of(content).lstrip()
                if text.startswith("<task-notification>"):
                    m = TASK_TOOL_ID_RE.search(text)
                    trigger = "bg done: " + (tools.get(m.group(1), "?") if m else "?")
                elif text.startswith(("<command-", "<local-command")):
                    continue
                elif text:
                    trigger = "user message"
    sf.unanswered = sum(not r.answered for r in sent)
    i = since_paired = 0
    for req, pos in zip(sf.requests, resp_pos):
        while i < len(sent) and sent[i].pos < pos:
            since_paired += not sent[i].answered
            i += 1
        req.unanswered_before = since_paired
        if req.start is not None:
            since_paired = 0
    last: dict[str, Request] = {}  # model -> previous paired request in send order
    shared: dict[str, int] = {}  # model -> cache_read of its first-sent paired request
    first_read: dict[str, int] = {}  # model -> earliest response position of a paired request
    paired = [(s, r, p) for s, r, p in zip(sent_pos, sf.requests, resp_pos) if s is not None]
    for _spos, req, rpos in sorted(paired, key=lambda t: t[0]):
        prev = last.get(req.model)
        if prev is None:
            shared[req.model] = req.cache_read
        else:
            req.prev = Prev(prev.start, prev.ttl, prev.cached)
        last[req.model] = req
        first_read[req.model] = min(rpos, first_read.get(req.model, rpos))
    for req, rpos, spos in zip(sf.requests, resp_pos, sent_pos):
        # An unpaired response shares its model's first-sent read only once a
        # paired response of that model has been read before it.
        if spos is not None or first_read.get(req.model, rpos) < rpos:
            req.shared_read = shared[req.model]
        else:
            req.shared_read = req.cache_read
    return sf


def _jsonl_files(directory: Path) -> list[Path]:
    return sorted(p for p in directory.iterdir() if p.name.endswith(".jsonl") and p.is_file())


def _modified_before(path: Path, since_epoch: float | None) -> bool:
    if since_epoch is None:
        return False
    try:
        return path.stat().st_mtime < since_epoch
    except FileNotFoundError:
        return False  # deleted since the listing; yielded, and opening it fails


def iter_session_files(roots: list[Path], project_filter: str | None = None,
                       since_epoch: float | None = None):
    """(path, project, session, is_subagent) for every session file under the roots.

    Projects in `iter_projects` order; within a project, top-level files and
    then subagent files, each sorted by path. A file last modified before
    `since_epoch` is skipped. A directory that cannot be listed raises. A
    file deleted after its directory was listed is still yielded.
    """
    for proj in iter_projects(roots, project_filter):
        top = _jsonl_files(proj)
        subs: list[Path] = []
        for d in sorted(p for p in proj.iterdir() if p.is_dir()):
            sub = d / "subagents"
            if sub.is_dir():
                subs += _jsonl_files(sub)
        for path in top:
            if _modified_before(path, since_epoch):
                continue
            yield path, proj.name, path.stem, False
        for path in sorted(subs):
            if _modified_before(path, since_epoch):
                continue
            yield path, proj.name, path.parent.parent.name, True


def format_ts(ts: datetime | None) -> str | None:
    """RFC 3339 UTC with a `Z`; milliseconds unless the time needs microseconds."""
    if ts is None:
        return None
    ts = _aware(ts).astimezone(timezone.utc)
    spec = "milliseconds" if ts.microsecond % 1000 == 0 else "microseconds"
    return ts.replace(tzinfo=None).isoformat(timespec=spec) + "Z"


# The token counts of a call record, in its field order.
TOKEN_FIELDS = ("input", "cache_write_5m", "cache_write_1h", "cache_read", "output")


def request_to_json(req: Request) -> dict:
    """The request fields of a call record, from `message_id` on."""
    return {
        "message_id": req.message_id,
        "request_id": req.request_id,
        "ts": format_ts(req.ts),
        "model": req.model,
        **{f: getattr(req, f) for f in TOKEN_FIELDS},
        "speed": req.speed,
        "entrypoint": req.entrypoint,
        "start": format_ts(req.start),
        "ttl": req.ttl,
        "trigger": req.trigger,
        "unanswered_before": req.unanswered_before,
        "prev": None if req.prev is None else {
            "start": format_ts(req.prev.start),
            "ttl": req.prev.ttl,
            "cached": req.prev.cached,
        },
        "shared_read": req.shared_read,
    }


def _record_time(v, what: str, nullable: bool) -> datetime | None:
    if v is None and nullable:
        return None
    t = parse_utc(v) if isinstance(v, str) else None
    if t is None:
        raise ValueError(f"{what} is not a time: {v!r}")
    return t


def _record_count(v, what: str) -> int:
    if not isinstance(v, int) or isinstance(v, bool) or v < 0:
        raise ValueError(f"{what} is not a non-negative integer: {v!r}")
    return v


def _record_ttl(v, what: str) -> str | None:
    if v is not None and not isinstance(v, str):
        raise ValueError(f"{what} is not a string or null: {v!r}")
    return v


def _record_prev(p) -> Prev | None:
    if p is None:
        return None
    if not isinstance(p, dict):
        raise ValueError(f"prev is not an object or null: {p!r}")
    return Prev(_record_time(p.get("start"), "prev.start", nullable=False),
                _record_ttl(p.get("ttl"), "prev.ttl"), _record_count(p.get("cached"), "prev.cached"))


def request_from_json(obj: dict) -> Request:
    """A `Request` from a call record's request fields; other keys are ignored.

    KeyError for a missing required key; ValueError for a `start` or `prev`
    that `request_to_json` cannot have written, or a `ttl`, `shared_read` or
    `unanswered_before` of the wrong type.
    """
    return Request(
        message_id=obj["message_id"],
        request_id=obj["request_id"],
        ts=parse_utc(obj.get("ts")),
        model=obj["model"],
        **{f: obj[f] for f in TOKEN_FIELDS},
        speed=obj.get("speed"),
        entrypoint=obj.get("entrypoint"),
        start=_record_time(obj["start"], "start", nullable=True),
        ttl=_record_ttl(obj.get("ttl"), "ttl"),
        trigger=obj.get("trigger"),
        unanswered_before=_record_count(obj.get("unanswered_before", 0), "unanswered_before"),
        prev=_record_prev(obj["prev"]),
        shared_read=_record_count(obj.get("shared_read", 0), "shared_read"),
    )
