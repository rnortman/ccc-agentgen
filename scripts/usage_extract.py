#!/usr/bin/env python3
"""Turn this host's Claude Code logs into usage records, one JSON object per line.

Usage:
  scripts/usage_extract.py --root DIR [--root DIR ...]
                           [--ccc-audit DIR]
                           [--brenn-bin PATH --brenn-db PATH]
                           [--since ISO] [--until ISO]

Every path has `~` expanded here, on the host the extractor runs on.
`--since`/`--until` are ISO dates or times, UTC unless an offset is given.

Records on stdout:

- `{"kind":"call", …}`: one per API response under the roots whose time
  `ts` is in `[since, until)`, one per `message_id`. A response logged in
  two session files is the copy whose file has its `api-request` line.
- `{"kind":"span", "source":…, …}`: which account a session ran under.
  `ccc`: one per Claude `spawn` record in ccc's audit log. `brenn`: one per
  line of `brenn cc-profile-export`. `session-owner`: one per account on a
  `session-owner` line of a session file that yielded a call record; it has
  an account and no profile or times. `ccc` and `brenn` spans are kept when
  they overlap the window.
- `{"kind":"end","format":1, …}`: the last line, with counts. Written only on
  success; a stream without it is incomplete.

The extractor writes nothing but stdout and stderr; the one program it runs
is `brenn cc-profile-export`, which opens the store read-only. Exit 0 on
success, 1 when anything cannot be read (nothing on stdout then), 2 on a
usage error.

Standard library and `session_log` only; Python 3.11 or newer. It also runs
from stdin, bundled with `session_log` by `usage_collect.py`.
"""

from __future__ import annotations

import sys

if sys.version_info < (3, 11):
    sys.stderr.write("usage_extract.py: Python 3.11 or newer is required, this is %d.%d\n"
                     % sys.version_info[:2])
    sys.exit(1)

import argparse
import json
import subprocess
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from session_log import (
    Request,
    format_ts,
    iter_session_files,
    parse_utc,
    parse_when,
    read_session_file,
    request_to_json,
    session_label,
    subagent_label,
)

FORMAT = 1  # the record format's version, carried in the trailer


class ExtractError(Exception):
    """Something the extractor cannot read; the run fails."""


@dataclass
class Counts:
    files: int = 0
    vanished: int = 0
    bad_lines: int = 0
    unanswered: int = 0
    dropped: dict[str, int] = field(default_factory=lambda: dict.fromkeys(
        ("no_id", "no_ts", "out_of_window", "duplicate", "bad_spans", "no_session"), 0))


def in_window(ts: datetime, since: datetime | None, until: datetime | None) -> bool:
    return (since is None or ts >= since) and (until is None or ts < until)


def overlaps(start: datetime, end: datetime | None, since: datetime | None,
             until: datetime | None) -> bool:
    """`[start, end)` meets `[since, until)`; a None `end` is open."""
    return (until is None or start < until) and (since is None or end is None or end > since)


def span_times(start: str | None, end: str | None) -> tuple[datetime | None, datetime | None, bool]:
    """A span's parsed `from` and `until`, and whether both are usable; a null `until` is open."""
    s, e = parse_utc(start), parse_utc(end)
    return s, e, s is not None and (e is not None or end is None)


def span(source: str, session: str, *, profile=None, auth=None, account=None,
         start: datetime | None = None, end: datetime | None = None, origin=None, app=None) -> dict:
    return {"kind": "span", "source": source, "session": session, "profile": profile,
            "auth": auth, "account": account, "from": format_ts(start), "until": format_ts(end),
            "origin": origin, "app": app}


@dataclass
class _Call:
    record: dict
    paired: bool
    path: Path


def extract_calls(roots: list[Path], since: datetime | None, until: datetime | None,
                  counts: Counts) -> tuple[list[dict], list[dict]]:
    """Call records in walk order, and the session-owner spans of the files they came from."""
    calls: dict[str, _Call] = {}
    owners: dict[Path, tuple[str, list[str]]] = {}
    since_epoch = since.timestamp() if since is not None else None
    try:
        for path, project, session, is_sub in iter_session_files(roots, since_epoch=since_epoch):
            try:
                sf = read_session_file(path)
            except FileNotFoundError:
                counts.vanished += 1  # listed, then deleted: nothing left to read
                continue
            counts.files += 1
            counts.bad_lines += sf.bad_lines
            # TODO(extraction-unanswered-requests-unexplained): what an unanswered request is, and whether it cost quota, is not known.
            counts.unanswered += sf.unanswered
            if sf.owner_accounts:
                owners[path] = (session, sf.owner_accounts)
            agent = subagent_label(path) if is_sub else session_label(sf.agent_setting, sf.entrypoint)
            for req in sf.requests:
                if not req.message_id:
                    counts.dropped["no_id"] += 1
                    continue
                if req.ts is None:
                    counts.dropped["no_ts"] += 1
                    continue
                if not in_window(req.ts, since, until):
                    counts.dropped["out_of_window"] += 1
                    continue
                kept = calls.get(req.message_id)
                if kept is not None:
                    counts.dropped["duplicate"] += 1
                    if kept.paired or req.start is None:
                        continue
                calls[req.message_id] = _Call(
                    call_record(req, session, path, project, agent, is_sub),
                    req.start is not None, path)
    except OSError as e:
        raise ExtractError(f"cannot read {e.filename or e}: {e.strerror or e}") from e
    contributing = {c.path for c in calls.values()}
    spans: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for path, (session, accounts) in owners.items():
        if path not in contributing:
            continue
        for acct in accounts:
            if (session, acct) not in seen:
                seen.add((session, acct))
                spans.append(span("session-owner", session, account=acct))
    return [c.record for c in calls.values()], spans


def call_record(req: Request, session: str, path: Path, project: str, agent: str,
                is_sub: bool) -> dict:
    rec = {"kind": "call", "session": session, "file": str(path), "project": project,
           "agent": agent, "subagent": is_sub}
    rec.update(request_to_json(req))
    return rec


def invocation_session(inv: dict) -> str | None:
    """The session an invocation ran under.

    The `end` record's session, else the last `turn` record's, else the last
    `session` record's, else the last spawn's. Ending with the last spawn,
    not the first, keeps a first spawn with none (a fork resume) from leaving
    the invocation without a session when a later spawn has one.
    """
    for s in (inv["end_session"], inv["turn_session"], inv["session_session"]):
        if s:
            return s
    return inv["spawns"][-1].get("session") if inv["spawns"] else None


def extract_ccc(audit_dir: Path, since: datetime | None, until: datetime | None,
                counts: Counts) -> list[dict]:
    """One span per Claude `spawn` record in the audit log."""
    if not audit_dir.is_dir():
        raise ExtractError(f"ccc audit dir is not a directory: {audit_dir}")
    spans: list[dict] = []
    try:
        files = sorted(p for p in audit_dir.iterdir()
                       if p.name.endswith(".jsonl") and p.name != "traces.jsonl" and p.is_file())
        for path in files:
            invs: dict[str, dict] = {}
            with path.open("rb") as fh:
                for raw in fh:
                    try:
                        d = json.loads(raw)
                    except ValueError:
                        counts.bad_lines += 1
                        continue
                    if not isinstance(d, dict):
                        counts.bad_lines += 1
                        continue
                    if not isinstance(d.get("inv"), str):
                        continue
                    t = d.get("t")
                    if t not in ("spawn", "end", "turn", "session"):
                        continue
                    inv = invs.setdefault(d["inv"], {"spawns": [], "end_ts": None, "end_session": None,
                                                     "turn_session": None, "session_session": None})
                    if t == "spawn":
                        inv["spawns"].append(d)
                    elif t == "end":
                        inv["end_ts"] = d.get("ts")
                        inv["end_session"] = d.get("session")
                    elif t == "turn" and d.get("session"):
                        inv["turn_session"] = d["session"]
                    elif t == "session" and d.get("session"):
                        inv["session_session"] = d["session"]
            for inv in invs.values():
                spans += _invocation_spans(inv, since, until, counts)
    except OSError as e:
        raise ExtractError(f"cannot read {e.filename or e}: {e.strerror or e}") from e
    return spans


def _invocation_spans(inv: dict, since: datetime | None, until: datetime | None,
                      counts: Counts) -> list[dict]:
    spawns = inv["spawns"]
    whole = invocation_session(inv)
    out = []
    for i, sp in enumerate(spawns):
        if sp.get("harness") != "claude":
            continue
        last = i == len(spawns) - 1
        session = whole if last else (sp.get("session") or whole)
        if not session:
            counts.dropped["no_session"] += 1
            continue
        start, end, ok = span_times(sp.get("ts"), inv["end_ts"] if last else spawns[i + 1].get("ts"))
        if not ok:
            counts.dropped["bad_spans"] += 1
            continue
        if not overlaps(start, end, since, until):
            continue
        out.append(span("ccc", session, profile=sp.get("profile"), auth=sp.get("auth"),
                        start=start, end=end))
    return out


def extract_brenn(brenn_bin: Path, brenn_db: Path, since: datetime | None,
                  until: datetime | None, counts: Counts) -> list[dict]:
    """One span per line of `brenn cc-profile-export`; any malformed line fails the run."""
    argv = [str(brenn_bin), "cc-profile-export", "--db", str(brenn_db)]
    try:
        proc = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, check=False)
    except OSError as e:
        raise ExtractError(f"cannot run {brenn_bin}: {e.strerror or e}") from e
    if proc.returncode != 0:
        raise ExtractError(f"{brenn_bin} cc-profile-export exited {proc.returncode}")
    spans = []
    for n, raw in enumerate(proc.stdout.splitlines(), 1):
        if not raw.strip():
            continue
        try:
            d = json.loads(raw)
        except ValueError:
            d = None
        if not isinstance(d, dict) or not d.get("session_id") or "from" not in d:
            raise ExtractError(f"brenn cc-profile-export line {n} is not a span with session_id and from")
        start, end, ok = span_times(d.get("from"), d.get("until"))
        if not ok:
            counts.dropped["bad_spans"] += 1
            continue
        if not overlaps(start, end, since, until):
            continue
        spans.append(span("brenn", d["session_id"], profile=d.get("profile"), start=start, end=end,
                          origin=d.get("origin"), app=d.get("app_slug")))
    return spans


def extract(roots: list[Path], ccc_audit: Path | None, brenn: tuple[Path, Path] | None,
            since: datetime | None, until: datetime | None) -> list[dict]:
    """Every record of a run, trailer last."""
    for root in roots:
        if not root.is_dir():
            raise ExtractError(f"root is not a directory: {root}")
    counts = Counts()
    calls, owner_spans = extract_calls(roots, since, until, counts)
    spans = []
    if ccc_audit is not None:
        spans += extract_ccc(ccc_audit, since, until, counts)
    if brenn is not None:
        spans += extract_brenn(*brenn, since, until, counts)
    spans += owner_spans
    trailer = {"kind": "end", "format": FORMAT, "calls": len(calls), "spans": len(spans),
               "files": counts.files, "vanished": counts.vanished, "bad_lines": counts.bad_lines,
               "unanswered": counts.unanswered, "dropped": counts.dropped}
    return calls + spans + [trailer]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="usage_extract.py", description=__doc__.split("\n")[0])
    ap.add_argument("--root", action="append", required=True, help="a session-log root; repeatable")
    ap.add_argument("--ccc-audit", help="ccc's audit directory")
    ap.add_argument("--brenn-bin", help="brenn's executable")
    ap.add_argument("--brenn-db", help="brenn's store")
    ap.add_argument("--since", type=parse_when, help="first time included (ISO)")
    ap.add_argument("--until", type=parse_when, help="first time excluded (ISO)")
    args = ap.parse_args(argv)
    if (args.brenn_bin is None) != (args.brenn_db is None):
        ap.error("--brenn-bin and --brenn-db go together")

    def path(s: str) -> Path:
        return Path(s).expanduser()

    brenn = (path(args.brenn_bin), path(args.brenn_db)) if args.brenn_bin else None
    try:
        records = extract([path(r) for r in args.root],
                          path(args.ccc_audit) if args.ccc_audit else None,
                          brenn, args.since, args.until)
    except ExtractError as e:
        sys.stderr.write(f"usage_extract.py: {e}\n")
        return 1
    out = sys.stdout
    for rec in records:
        out.write(json.dumps(rec, separators=(",", ":")) + "\n")
    out.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
