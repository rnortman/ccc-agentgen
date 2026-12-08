#!/usr/bin/env python3
"""Join the gathered usage records and the quota readings into observations.

Usage:
  scripts/quota_dataset.py [--records DIR] [--polls DIR] [--out FILE]
                           [--since ISO] [--until ISO]

`--records` is `usage_collect.py`'s output directory (its default by
default): `manifest.json` and every `<label>.jsonl` it names. `--polls` is
read through `quota_readings.py`. `--out` defaults to
`$XDG_STATE_HOME/ccc-agentgen/quota-observations.jsonl` (else under
`~/.local/state`), written whole through a rename; `-` is stdout.

The period runs from the latest of the hosts' `since` and `--since` to the
earliest of each host's `collected` less ten minutes, the hosts' `until`
and `--until`. Only readings and calls in it are used; a period with no
quota reading in it is an error.

Each call is attributed to a profile by its session's `ccc` and `brenn`
spans that contain its `ts` (`from <= ts < until`, a null `until` open). A
session with such spans and none containing the call leaves it unattributed
(`outside_spans`); several profiles, `ambiguous`; a null profile,
`no_profile`. A session with only `session-owner` spans takes the profile
of its one account through the account map, else `unknown_account`; a
session with no span at all, `no_span`. The account map is derived from
the sessions that have a `session-owner` span and whose `ccc`/`brenn`
spans all name one profile; an account seen with two profiles maps to
nothing.

Each call is put in an entrypoint group by its record's `entrypoint` (the
Claude Code entrypoint label): `cli` (interactive), `sdk-cli` (one-shot
`claude -p` with no label of its own), or `other` for any other label
(`ccc`, `brenn`, ...). A call with no label is put in `sdk-cli`, the label
Claude Code gives a one-shot run when nothing sets one, and is counted in
the header's `entrypoint_missing`.

For each (profile, window), each pair of consecutive readings (r0, r1) is
one observation over (`r0.at`, `r1.at`] with the tokens of every call of
that profile in it, on any host, per entrypoint group, LLM model and
category (`tokens.<group>.<model>.<category>`; a group with no call in the
interval is absent). `flag` is the
first of `reset` (r0 has a `resets_at` and r1's is absent or more than 60 s
away), `saturated` (a value of 100 or more), `decrease` (a negative
`delta`), else null; `precise` is both readings' precision. The first line
is a `dataset` header with the period, per host the calls, the readings'
counts, the account map, the attribution counts, and per entrypoint group
the attributed calls and tokens and the labels in it (`groups`); the same
summary goes to stderr.

Exit 0 on success, 1 on an unreadable or inconsistent input, 2 on a usage
error. Standard library only; Python 3.11 or newer.
"""

from __future__ import annotations

import argparse
import bisect
import json
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from quota_readings import ReadError, Reading, default_polls_dir, read_polls  # noqa: E402
from session_log import format_ts, parse_utc, parse_when  # noqa: E402
from usage_collect import _xdg, default_out_dir, manifest_problem, write_atomic  # noqa: E402

FORMAT = 2  # this file's version, carried in its header; 2 added the entrypoint groups
CATEGORIES = ("input", "cache_write_5m", "cache_write_1h", "cache_read", "output")
COLLECT_MARGIN = timedelta(minutes=10)
RESET_TOLERANCE = timedelta(seconds=60)
FLAGS = ("reset", "saturated", "decrease")  # an observation's `flag`, in order of precedence
REASONS = ("ambiguous", "no_profile", "outside_spans", "unknown_account", "no_span")
SPAN_SOURCES = ("ccc", "brenn")
GROUPS = ("sdk-cli", "cli", "other")  # entrypoint groups; the first is the fits' baseline
MISSING_GROUP = "sdk-cli"  # the group of a call whose record has no entrypoint


def entrypoint_group(entrypoint: str | None) -> str:
    """The entrypoint group of a call's `entrypoint` label."""
    if entrypoint is None:
        return MISSING_GROUP
    return entrypoint if entrypoint in ("sdk-cli", "cli") else "other"


class DatasetError(Exception):
    """An input is unreadable or inconsistent; nothing is written."""


def default_out_file() -> Path:
    return _xdg("XDG_STATE_HOME", ".local/state") / "ccc-agentgen" / "quota-observations.jsonl"


@dataclass
class Call:
    host: str
    session: str
    ts: datetime
    model: str
    tokens: dict[str, int]
    entrypoint: str | None = None


@dataclass
class Span:
    profile: str | None
    start: datetime
    end: datetime | None

    def contains(self, ts: datetime) -> bool:
        return self.start <= ts and (self.end is None or ts < self.end)


@dataclass
class Session:
    spans: list[Span] = field(default_factory=list)
    accounts: set[str] = field(default_factory=set)


@dataclass
class Gathered:
    hosts: dict[str, dict]
    calls: list[Call]
    sessions: dict[tuple[str, str], Session]


def _time(value, where: str, *, nullable: bool = False) -> datetime | None:
    if value is None and nullable:
        return None
    t = parse_utc(value) if isinstance(value, str) else None
    if t is None:
        raise DatasetError(f"{where}: not a time: {value!r}")
    return t


def read_manifest(records: Path) -> dict[str, dict]:
    """The manifest's hosts, each with parsed `collected`, `since` and `until`."""
    path = records / "manifest.json"
    try:
        m = json.loads(path.read_text())
    except FileNotFoundError:
        raise DatasetError(f"no manifest: {path}") from None
    except (OSError, ValueError) as e:
        raise DatasetError(f"cannot read manifest {path}: {e}") from None
    if (problem := manifest_problem(m, path, reader=True)) is not None:
        raise DatasetError(problem)
    if not m["hosts"]:
        raise DatasetError(f"{path} names no host")
    hosts = {}
    for label, h in m["hosts"].items():
        where = f"{path}: hosts.{label}"
        if not isinstance(h, dict):
            raise DatasetError(f"{where}: not an object")
        hosts[label] = {"collected": _time(h.get("collected"), f"{where}.collected"),
                        "since": _time(h.get("since"), f"{where}.since", nullable=True),
                        "until": _time(h.get("until"), f"{where}.until", nullable=True)}
    return hosts


def _count(value, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise DatasetError(f"{where}: not a token count: {value!r}")
    return value


def read_records(records: Path) -> Gathered:
    """Every call and span of every host the manifest names."""
    hosts = read_manifest(records)
    calls: list[Call] = []
    sessions: dict[tuple[str, str], Session] = {}
    for label in hosts:
        path = records / f"{label}.jsonl"
        try:
            fh = path.open("rb")
        except FileNotFoundError:
            raise DatasetError(f"the manifest names {label} but {path} is missing") from None
        except OSError as e:
            raise DatasetError(f"cannot read {path}: {e.strerror or e}") from None
        with fh:
            for n, raw in enumerate(fh, 1):
                if not raw.strip():
                    continue
                where = f"{path}:{n}"
                try:
                    rec = json.loads(raw)
                except ValueError:
                    raise DatasetError(f"{where}: not JSON") from None
                if isinstance(rec, dict) and rec.get("kind") == "run":
                    continue
                if not isinstance(rec, dict) or not isinstance(rec.get("session"), str):
                    raise DatasetError(f"{where}: not a record with a session")
                key = (label, rec["session"])
                if rec.get("kind") == "call":
                    if not isinstance(rec.get("model"), str):
                        raise DatasetError(f"{where}: call without a model")
                    entrypoint = rec.get("entrypoint")
                    if entrypoint is not None and not isinstance(entrypoint, str):
                        raise DatasetError(f"{where}: entrypoint is not a string")
                    calls.append(Call(label, rec["session"], _time(rec.get("ts"), f"{where}.ts"),
                                      rec["model"],
                                      {c: _count(rec.get(c), f"{where}.{c}") for c in CATEGORIES},
                                      entrypoint))
                elif rec.get("kind") == "span":
                    s = sessions.setdefault(key, Session())
                    source = rec.get("source")
                    if source in SPAN_SOURCES:
                        profile = rec.get("profile")
                        if profile is not None and not isinstance(profile, str):
                            raise DatasetError(f"{where}: profile is not a string")
                        s.spans.append(Span(profile, _time(rec.get("from"), f"{where}.from"),
                                            _time(rec.get("until"), f"{where}.until", nullable=True)))
                    elif source == "session-owner":
                        if not isinstance(rec.get("account"), str):
                            raise DatasetError(f"{where}: session-owner span without an account")
                        s.accounts.add(rec["account"])
                    else:
                        raise DatasetError(f"{where}: unknown span source {source!r}")
                else:
                    raise DatasetError(f"{where}: unknown record kind {rec.get('kind')!r}")
    return Gathered(hosts, calls, sessions)


def period(hosts: dict[str, dict], since: datetime | None,
           until: datetime | None) -> tuple[datetime | None, datetime]:
    """The dataset's `[from, until)`; `from` is None when nothing bounds it."""
    starts = [h["since"] for h in hosts.values() if h["since"] is not None]
    if since is not None:
        starts.append(since)
    ends = [h["collected"] - COLLECT_MARGIN for h in hosts.values()]
    ends += [h["until"] for h in hosts.values() if h["until"] is not None]
    if until is not None:
        ends.append(until)
    start = max(starts) if starts else None
    end = min(ends)
    if start is not None and start >= end:
        raise DatasetError(f"the period is empty: from {format_ts(start)} until {format_ts(end)}")
    return start, end


def account_map(sessions: dict[tuple[str, str], Session]) -> tuple[dict[str, str], list[str]]:
    """Account to profile, from single-profile sessions with a session-owner span; and the conflicts."""
    seen: dict[str, set[str]] = {}
    for s in sessions.values():
        if not s.accounts or not s.spans:
            continue
        profiles = {sp.profile for sp in s.spans}
        if len(profiles) != 1 or None in profiles:
            continue
        (profile,) = profiles
        for acct in s.accounts:
            seen.setdefault(acct, set()).add(profile)
    mapping = {a: next(iter(p)) for a, p in seen.items() if len(p) == 1}
    conflicting = sorted(a for a, p in seen.items() if len(p) > 1)
    return mapping, conflicting


def attribute(call: Call, session: Session | None, accounts: dict[str, str]) -> tuple[str | None, str | None]:
    """(profile, None) for an attributed call, else (None, reason)."""
    if session is None or (not session.spans and not session.accounts):
        return None, "no_span"
    if session.spans:
        profiles = {sp.profile for sp in session.spans if sp.contains(call.ts)}
        if not profiles:
            return None, "outside_spans"
        if len(profiles) > 1:
            return None, "ambiguous"
        (profile,) = profiles
        return (profile, None) if profile is not None else (None, "no_profile")
    if len(session.accounts) == 1:
        profile = accounts.get(next(iter(session.accounts)))
        if profile is not None:
            return profile, None
    return None, "unknown_account"


def flag(r0: Reading, r1: Reading) -> str | None:
    """The first of FLAGS that applies to the interval (r0, r1], else None."""
    reset, saturated, decrease = FLAGS
    if r0.resets_at is not None and (r1.resets_at is None
                                     or abs(r1.resets_at - r0.resets_at) > RESET_TOLERANCE):
        return reset
    if r0.value >= 100 or r1.value >= 100:
        return saturated
    if r1.value < r0.value:
        return decrease
    return None


def _sum_tokens(calls: list[Call]) -> dict[str, dict[str, dict[str, int]]]:
    """Tokens per entrypoint group (in GROUPS order), LLM model (sorted) and category."""
    out: dict[str, dict[str, dict[str, int]]] = {}
    for c in calls:
        t = out.setdefault(entrypoint_group(c.entrypoint), {}).setdefault(
            c.model, dict.fromkeys(CATEGORIES, 0))
        for k in CATEGORIES:
            t[k] += c.tokens[k]
    return {g: {m: out[g][m] for m in sorted(out[g])} for g in GROUPS if g in out}


def observations(readings: list[Reading], calls_by_profile: dict[str, list[Call]]) -> list[dict]:
    """One observation per consecutive pair of a (profile, window)'s readings, in reading order."""
    out = []
    times = {p: [c.ts for c in cs] for p, cs in calls_by_profile.items()}
    for prev, r1 in zip(readings, readings[1:]):
        if (prev.profile, prev.window) != (r1.profile, r1.window):
            continue
        cs = calls_by_profile.get(r1.profile, [])
        ts = times.get(r1.profile, [])
        inside = cs[bisect.bisect_right(ts, prev.at):bisect.bisect_right(ts, r1.at)]
        out.append({"kind": "observation", "profile": r1.profile, "window": r1.window,
                    "from": format_ts(prev.at), "until": format_ts(r1.at),
                    "value_from": prev.value, "value_until": r1.value,
                    "delta": round(r1.value - prev.value, 6),
                    "precise": prev.precise and r1.precise, "flag": flag(prev, r1),
                    "calls": len(inside), "tokens": _sum_tokens(inside)})
    return out


def build(records: Path, polls: Path, since: datetime | None,
          until: datetime | None) -> tuple[dict, list[dict]]:
    """The header and the observations."""
    g = read_records(records)
    start, end = period(g.hosts, since, until)
    try:
        readings, counts = read_polls(polls, start, end)
    except ReadError as e:
        raise DatasetError(str(e)) from None
    if not readings:
        raise DatasetError(f"no quota reading in {polls} between "
                           f"{format_ts(start) if start is not None else 'the start of the log'} "
                           f"and {format_ts(end)}")
    if start is None:
        start = min((r.at for r in readings), default=None)
    accounts, conflicting = account_map(g.sessions)
    host_calls = dict.fromkeys(g.hosts, 0)
    attributed: dict[str, dict] = {}
    unattributed = {r: {"calls": 0, "tokens": 0} for r in REASONS}
    calls_by_profile: dict[str, list[Call]] = {}
    groups = {gr: {"calls": 0, "tokens": 0, "labels": {}} for gr in GROUPS}
    missing = 0
    for c in g.calls:
        if (start is not None and c.ts < start) or c.ts >= end:
            continue
        host_calls[c.host] += 1
        profile, reason = attribute(c, g.sessions.get((c.host, c.session)), accounts)
        n = sum(c.tokens.values())
        if profile is None:
            unattributed[reason]["calls"] += 1
            unattributed[reason]["tokens"] += n
            continue
        a = attributed.setdefault(profile, {"calls": 0, "tokens": 0, "readings": False})
        a["calls"] += 1
        a["tokens"] += n
        calls_by_profile.setdefault(profile, []).append(c)
        gr = groups[entrypoint_group(c.entrypoint)]
        gr["calls"] += 1
        gr["tokens"] += n
        if c.entrypoint is None:
            missing += 1
        else:
            gr["labels"][c.entrypoint] = gr["labels"].get(c.entrypoint, 0) + 1
    for cs in calls_by_profile.values():
        cs.sort(key=lambda c: c.ts)
    for r in readings:
        attributed.setdefault(r.profile, {"calls": 0, "tokens": 0, "readings": False})["readings"] = True
    header = {"kind": "dataset", "format": FORMAT, "from": format_ts(start), "until": format_ts(end),
              "hosts": {label: {"collected": format_ts(h["collected"]), "calls": host_calls[label]}
                        for label, h in g.hosts.items()},
              "polls": counts.to_json(), "accounts": dict(sorted(accounts.items())),
              "accounts_conflicting": conflicting,
              "attributed": dict(sorted(attributed.items())), "unattributed": unattributed,
              "groups": {gr: {**v, "labels": dict(sorted(v["labels"].items()))} for gr, v in groups.items()},
              "entrypoint_missing": missing}
    return header, observations(readings, calls_by_profile)


def summary(header: dict, n_obs: int) -> str:
    lines = [f"period {header['from']} .. {header['until']}, {n_obs} observations"]
    lines.append("hosts: " + ", ".join(f"{k} {v['calls']} calls" for k, v in header["hosts"].items()))
    lines.append("attributed: " + ", ".join(
        f"{p} {a['calls']} calls{'' if a['readings'] else ' (no readings)'}"
        for p, a in header["attributed"].items()))
    lines.append("unattributed: " + (", ".join(
        f"{r} {u['calls']}" for r, u in header["unattributed"].items() if u["calls"]) or "none"))
    lines.append("entrypoint groups (attributed calls): " + ", ".join(
        f"{gr} {v['calls']}" + (f" ({', '.join(f'{k} {n}' for k, n in v['labels'].items())})"
                                if set(v["labels"]) - {gr} else "")
        for gr, v in header["groups"].items())
        + f"; {header['entrypoint_missing']} without an entrypoint, put in {MISSING_GROUP}")
    lines.append(f"accounts: {len(header['accounts'])} mapped, "
                 f"{len(header['accounts_conflicting'])} conflicting")
    return "".join(f"quota_dataset.py: {line}\n" for line in lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="quota_dataset.py", description=__doc__.split("\n")[0])
    ap.add_argument("--records", type=Path, help="usage_collect.py's output directory")
    ap.add_argument("--polls", type=Path, help="claude-usage-mqtt's poll-log directory")
    ap.add_argument("--out", help="observations file, '-' for stdout")
    ap.add_argument("--since", type=parse_when, help="first time included (ISO)")
    ap.add_argument("--until", type=parse_when, help="first time excluded (ISO)")
    args = ap.parse_args(argv)
    try:
        header, obs = build(args.records or default_out_dir(), args.polls or default_polls_dir(),
                            args.since, args.until)
    except DatasetError as e:
        sys.stderr.write(f"quota_dataset.py: {e}\n")
        return 1

    def write(fh) -> None:
        for line in [header, *obs]:
            fh.write(json.dumps(line, separators=(",", ":")) + "\n")

    if args.out == "-":
        write(sys.stdout)
        sys.stdout.flush()
    else:
        out = Path(args.out) if args.out else default_out_file()
        try:
            out.parent.mkdir(parents=True, exist_ok=True)
            write_atomic(out, write)
        except OSError as e:
            sys.stderr.write(f"quota_dataset.py: cannot write {out}: {e.strerror or e}\n")
            return 1
        sys.stderr.write(f"quota_dataset.py: wrote {out}\n")
    sys.stderr.write(summary(header, len(obs)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
