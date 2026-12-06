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
- `{"kind":"run", …}`: one per `end` record in ccc's audit log that carries
  usage and whose `ts` is in `[since, until)`: `inv`, `trace`, `ts`,
  `session`, `agent`, `variant`, `profile`, `harness`, `cwd`, and `usage`,
  one object per LLM model with `model`, the five token counts and
  `cost_usd` (a finite number, or null). Usage is `native.modelUsage` when it is a
  non-empty object, else `native.usage` (Codex). No prompt, message or
  error text.
- `{"kind":"end","format":2, …}`: the last line, with counts; `runs` is null
  without `--ccc-audit`. Written only on success; a stream without it is
  incomplete.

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
import math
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

FORMAT = 2  # the record format's version, carried in the trailer


class ExtractError(Exception):
    """Something the extractor cannot read; the run fails."""


@dataclass
class Counts:
    files: int = 0
    vanished: int = 0
    bad_lines: int = 0
    unanswered: int = 0
    dropped: dict[str, int] = field(default_factory=lambda: dict.fromkeys(
        ("no_id", "no_ts", "out_of_window", "duplicate", "bad_spans", "no_session", "bad_runs"), 0))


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


def variant(agents_config: str | None) -> str:
    """configs/<variant>/<name>.toml -> "<variant>/<name>"; else the file name."""
    if not agents_config:
        return "(none)"
    p = Path(agents_config)
    if p.parent.parent.name == "configs":
        return f"{p.parent.name}/{p.stem}"
    return p.name


def audit_cache_writes(mu: dict) -> tuple[int, int]:
    """(5-minute, 1-hour) cache-write tokens of a `modelUsage` entry.

    The TTL split when both keys are present and sum to the total; else the
    total, as 5-minute writes.
    """
    total = mu.get("cacheCreationInputTokens") or 0
    w5 = mu.get("cacheCreationEphemeral5mInputTokens")
    w1 = mu.get("cacheCreationEphemeral1hInputTokens")
    if isinstance(w5, int) and isinstance(w1, int) and w5 + w1 == total:
        return w5, w1
    return total, 0


def _tokens(v) -> int:
    """A token count: a non-negative integer, 0 when absent; ValueError for anything else."""
    if v is None:
        return 0
    if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
        return v
    raise ValueError(f"not a token count: {v!r}")


def is_cost(v) -> bool:
    """A run record's `cost_usd` when not null: a finite int or float, not a bool."""
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _cost(v) -> float | None:
    return v if is_cost(v) else None


def run_usage(native, spawn: dict) -> list[dict] | None:
    """The usage entries of an `end` record's `native`, or None when it carries no usage.

    ValueError when a `modelUsage` entry is not an object, a token count is
    malformed, or a Codex `input_tokens` is below its `cached_input_tokens`.
    """
    if not isinstance(native, dict):
        return None
    model_usage = native.get("modelUsage")
    if isinstance(model_usage, dict) and model_usage:
        out = []
        for key, mu in model_usage.items():
            if not isinstance(mu, dict):
                raise ValueError(f"modelUsage entry is not an object: {mu!r}")
            w5, w1 = audit_cache_writes(mu)
            model = mu.get("canonicalModel")
            out.append({"model": model if isinstance(model, str) and model else key,
                        "input": _tokens(mu.get("inputTokens")),
                        "cache_write_5m": _tokens(w5), "cache_write_1h": _tokens(w1),
                        "cache_read": _tokens(mu.get("cacheReadInputTokens")),
                        "output": _tokens(mu.get("outputTokens")),
                        "cost_usd": _cost(mu.get("costUSD"))})
        return out
    u = native.get("usage")
    if isinstance(u, dict):
        cached = _tokens(u.get("cached_input_tokens"))
        total = _tokens(u.get("input_tokens"))
        if total < cached:
            raise ValueError(f"input_tokens {total} below cached_input_tokens {cached}")
        model = spawn.get("model")
        return [{"model": model if isinstance(model, str) and model else "?",
                 "input": total - cached,
                 "cache_write_5m": _tokens(u.get("cache_write_input_tokens")), "cache_write_1h": 0,
                 "cache_read": cached, "output": _tokens(u.get("output_tokens")),
                 "cost_usd": None}]
    return None


def read_trace_index(audit_dir: Path, counts: Counts) -> dict[str, str]:
    """The variant of each trace in `traces.jsonl`; the first line per trace wins."""
    variants: dict[str, str] = {}
    index = audit_dir / "traces.jsonl"
    if not index.is_file():
        return variants
    with index.open("rb") as fh:
        for raw in fh:
            if not raw.strip():
                continue
            try:
                d = json.loads(raw)
            except ValueError:
                d = None
            if not isinstance(d, dict):
                counts.bad_lines += 1
                continue
            trace = d.get("trace")
            if isinstance(trace, str) and trace not in variants:
                ac = d.get("agents_config")
                variants[trace] = variant(ac if isinstance(ac, str) else None)
    return variants


def extract_ccc(audit_dir: Path, since: datetime | None, until: datetime | None,
                counts: Counts) -> tuple[list[dict], list[dict]]:
    """One span per Claude `spawn` record in the audit log, and one run record per
    `end` record that carries usage and ends in the window."""
    if not audit_dir.is_dir():
        raise ExtractError(f"ccc audit dir is not a directory: {audit_dir}")
    spans: list[dict] = []
    runs: list[dict] = []
    try:
        variants = read_trace_index(audit_dir, counts)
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
                    if t not in ("start", "spawn", "end", "turn", "session"):
                        continue
                    inv = invs.setdefault(d["inv"], {"spawns": [], "end_ts": None, "end_session": None,
                                                     "turn_session": None, "session_session": None,
                                                     "start": None, "end": None})
                    if t == "start":
                        inv["start"] = d
                    elif t == "spawn":
                        inv["spawns"].append(d)
                    elif t == "end":
                        inv["end"] = d
                        inv["end_ts"] = d.get("ts")
                        inv["end_session"] = d.get("session")
                    elif t == "turn" and d.get("session"):
                        inv["turn_session"] = d["session"]
                    elif t == "session" and d.get("session"):
                        inv["session_session"] = d["session"]
            for inv_id, inv in invs.items():
                spans += _invocation_spans(inv, since, until, counts)
                run = _invocation_run(inv_id, path.stem, inv, variants, since, until, counts)
                if run is not None:
                    runs.append(run)
    except OSError as e:
        raise ExtractError(f"cannot read {e.filename or e}: {e.strerror or e}") from e
    return spans, runs


def _str(v) -> str | None:
    return v if isinstance(v, str) and v else None


def _invocation_run(inv_id: str, trace: str, inv: dict, variants: dict[str, str],
                    since: datetime | None, until: datetime | None, counts: Counts) -> dict | None:
    end = inv["end"]
    if end is None:
        return None
    sp = inv["spawns"][-1] if inv["spawns"] else {}
    try:
        usage, malformed = run_usage(end.get("native"), sp), False
    except ValueError:
        usage, malformed = [], True
    if usage is None:
        return None
    ts = parse_utc(end.get("ts")) if isinstance(end.get("ts"), str) else None
    if ts is None:
        counts.dropped["bad_runs"] += 1
        return None
    if not in_window(ts, since, until):
        return None
    if malformed:
        counts.dropped["bad_runs"] += 1
        return None
    st = inv["start"] or {}
    agent = _str(sp.get("agent")) or _str(st.get("agent")) or f"({_str(st.get('cmd')) or '?'}, no agent)"
    return {"kind": "run", "inv": inv_id, "trace": trace, "ts": format_ts(ts),
            "session": _str(invocation_session(inv)) or inv_id, "agent": agent,
            "variant": variants.get(trace, "(unindexed)"), "profile": _str(sp.get("profile")),
            "harness": _str(sp.get("harness")) or "?", "cwd": _str(sp.get("cwd")), "usage": usage}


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
    runs: list[dict] | None = None
    if ccc_audit is not None:
        ccc_spans, runs = extract_ccc(ccc_audit, since, until, counts)
        spans += ccc_spans
    if brenn is not None:
        spans += extract_brenn(*brenn, since, until, counts)
    spans += owner_spans
    trailer = {"kind": "end", "format": FORMAT, "calls": len(calls), "spans": len(spans),
               "runs": None if runs is None else len(runs), "files": counts.files, "vanished": counts.vanished, "bad_lines": counts.bad_lines,
               "unanswered": counts.unanswered, "dropped": counts.dropped}
    return calls + spans + (runs or []) + [trailer]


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
