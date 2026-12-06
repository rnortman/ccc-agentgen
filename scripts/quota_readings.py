#!/usr/bin/env python3
"""Read claude-usage-mqtt's poll log into quota readings, one JSON object per line.

Usage:
  scripts/quota_readings.py [--polls DIR] [--since ISO] [--until ISO]

`--polls` is the daemon's poll-log directory, by default
`$XDG_STATE_HOME/claude-usage-mqtt/polls` (else under `~/.local/state`).
Every `*.jsonl` file in it is read in name order. Each `ok` poll gives one
reading per element of its `windows[]`: the profile, the window's `key`, the
poll's `responded_at`, the value in percent and its `resets_at`.

The value is the element's `utilization` unless the poll's `body` holds a
one-decimal value for the same window whose ceiling equals the
`utilization`'s; that value is then used. `five_hour` and `seven_day` take
`<key>.utilization_precise`; any other key takes `percent_precise` from the
first `limits[]` entry with a scope whose key, built as the daemon builds
`windows[].key` (claude-usage-mqtt `crates/claude-usage-mqtt/src/usage.rs`
and `topic_key` in `crates/claude-usage-mqtt-core/src/window.rs`), equals
it. `body` is not part of the daemon's contract; when it changes shape the
reading falls back to `utilization`. A reading is `precise` when its value
came from `body` or is not a whole number; a whole number is the ceiling of
the true value, passed through unadjusted.

An `ok` poll without a profile, a `responded_at` or a `windows` list is
skipped and counted `malformed_polls`; a `windows[]` element without a key
or a numeric `utilization` is skipped and counted `malformed_windows`.

`--since`/`--until` bound `responded_at`, `[since, until)`. The counts go
to stderr. Exit 0 on success, 1 when the directory is missing or holds no
poll file, 2 on a usage error. Standard library only; Python 3.11 or newer.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from session_log import format_ts, parse_utc, parse_when  # noqa: E402
from usage_collect import _xdg  # noqa: E402

BODY_KEYS = {"five_hour": "five_hour", "seven_day": "seven_day"}
GROUP_LABELS = {"weekly": "7-day", "session": "5-hour"}


class ReadError(Exception):
    """The poll log cannot be read."""


@dataclass
class Reading:
    profile: str
    window: str
    at: datetime
    value: float
    precise: bool
    resets_at: datetime | None


@dataclass
class Counts:
    lines: int = 0
    bad_lines: int = 0
    malformed_polls: int = 0
    malformed_windows: int = 0
    polls: dict[str, int] = field(default_factory=dict)
    readings: dict[str, int] = field(default_factory=dict)
    precise: dict[str, int] = field(default_factory=dict)

    def to_json(self) -> dict:
        return asdict(self)


def default_polls_dir() -> Path:
    return _xdg("XDG_STATE_HOME", ".local/state") / "claude-usage-mqtt" / "polls"


def topic_key(group_label: str, scope_label: str) -> str:
    """The daemon's window key for a group and a scope label."""
    raw = f"{group_label}_{scope_label}"
    out = "".join(c.lower() if (c.isascii() and c.isalnum()) or c == "-" else "_" for c in raw)
    return re.sub(r"_+", "_", out).strip("_")


def _label(*candidates) -> str | None:
    for c in candidates:
        if isinstance(c, str) and c:
            return c
    return None


def limit_key(entry: dict) -> str | None:
    """The `windows[].key` the daemon gives a scoped `limits[]` entry; None when unscoped."""
    scope = entry.get("scope")
    if not isinstance(scope, dict):
        return None
    group = entry.get("group")
    kind = entry.get("kind")
    group_label = GROUP_LABELS.get(group) if isinstance(group, str) else None
    group_label = group_label or _label(group, kind) or "limit"
    model = scope.get("model")
    display = model.get("display_name") if isinstance(model, dict) else None
    scope_label = _label(display, scope.get("surface"), kind) or "scoped"
    return topic_key(group_label, scope_label)


def _number(v) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return float(v) if math.isfinite(v) else None


def precise_from_body(body: dict, key: str):
    """The one-decimal value `body` holds for window `key`, or None."""
    if key in BODY_KEYS:
        w = body.get(BODY_KEYS[key])
        return w.get("utilization_precise") if isinstance(w, dict) else None
    limits = body.get("limits")
    if not isinstance(limits, list):
        return None
    for entry in limits:
        if isinstance(entry, dict) and limit_key(entry) == key:
            return entry.get("percent_precise")
    return None


def _parse_body(raw) -> dict | None:
    if not isinstance(raw, str):
        return None
    try:
        body = json.loads(raw)
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def poll_readings(poll: dict, counts: Counts | None = None) -> list[Reading]:
    """The readings of one `ok` poll.

    A poll without a string `profile`, a parseable `responded_at` or a `windows` list
    gives nothing and counts in `counts.malformed_polls`; an element without a string
    `key` or a numeric `utilization` is skipped and counts in `counts.malformed_windows`.
    """
    profile = poll.get("profile")
    at = parse_utc(poll.get("responded_at")) if isinstance(poll.get("responded_at"), str) else None
    windows = poll.get("windows")
    if not isinstance(profile, str) or at is None or not isinstance(windows, list):
        if counts is not None:
            counts.malformed_polls += 1
        return []
    body = _parse_body(poll.get("body"))
    out = []
    for w in windows:
        value = _number(w.get("utilization")) if isinstance(w, dict) else None
        if value is None or not isinstance(w.get("key"), str):
            if counts is not None:
                counts.malformed_windows += 1
            continue
        precise = value != math.floor(value)
        if body is not None:
            p = _number(precise_from_body(body, w["key"]))
            if p is not None and math.ceil(p) == math.ceil(value):
                value, precise = p, True
        ra = w.get("resets_at")
        out.append(Reading(profile, w["key"], at, value, precise,
                           parse_utc(ra) if isinstance(ra, str) else None))
    return out


def read_polls(directory: Path, since: datetime | None = None,
               until: datetime | None = None) -> tuple[list[Reading], Counts]:
    """Every reading in the log within `[since, until)`, sorted by (profile, window, at)."""
    if not directory.is_dir():
        raise ReadError(f"poll log directory not found: {directory}")
    files = sorted(p for p in directory.iterdir() if p.name.endswith(".jsonl") and p.is_file())
    if not files:
        raise ReadError(f"no poll file in {directory}")
    counts = Counts()
    readings: list[Reading] = []
    try:
        for path in files:
            with path.open("rb") as fh:
                for raw in fh:
                    if not raw.strip():
                        continue
                    counts.lines += 1
                    try:
                        poll = json.loads(raw)
                    except ValueError:
                        poll = None
                    if not isinstance(poll, dict):
                        counts.bad_lines += 1
                        continue
                    outcome = poll.get("outcome")
                    outcome = outcome if isinstance(outcome, str) else "unknown"
                    counts.polls[outcome] = counts.polls.get(outcome, 0) + 1
                    if outcome != "ok":
                        continue
                    for r in poll_readings(poll, counts):
                        if (since is not None and r.at < since) or (until is not None and r.at >= until):
                            continue
                        readings.append(r)
                        counts.readings[r.window] = counts.readings.get(r.window, 0) + 1
                        if r.precise:
                            counts.precise[r.window] = counts.precise.get(r.window, 0) + 1
    except OSError as e:
        raise ReadError(f"cannot read {e.filename or e}: {e.strerror or e}") from e
    readings.sort(key=lambda r: (r.profile, r.window, r.at))
    return readings, counts


def reading_to_json(r: Reading) -> dict:
    return {"profile": r.profile, "window": r.window, "at": format_ts(r.at), "value": r.value,
            "precise": r.precise, "resets_at": format_ts(r.resets_at)}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="quota_readings.py", description=__doc__.split("\n")[0])
    ap.add_argument("--polls", type=Path, help="claude-usage-mqtt's poll-log directory")
    ap.add_argument("--since", type=parse_when, help="first time included (ISO)")
    ap.add_argument("--until", type=parse_when, help="first time excluded (ISO)")
    args = ap.parse_args(argv)
    try:
        readings, counts = read_polls(args.polls or default_polls_dir(), args.since, args.until)
    except ReadError as e:
        sys.stderr.write(f"quota_readings.py: {e}\n")
        return 1
    out = sys.stdout
    for r in readings:
        out.write(json.dumps(reading_to_json(r), separators=(",", ":")) + "\n")
    out.flush()
    sys.stderr.write(f"quota_readings.py: {json.dumps(counts.to_json(), sort_keys=True)}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
