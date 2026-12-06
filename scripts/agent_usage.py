#!/usr/bin/env python3
"""Tally Claude Code token usage and API-equivalent cost per agent type.

Reads the session logs under ~/.claude/projects (ccc's per-profile config
dirs symlink their projects/ there, so one root covers every account).

Attribution:
  - A top-level session started with `claude --agent <type>` (how ccc runs
    one) carries an `agent-setting` line; its usage goes to `<type>`.
  - A top-level session without one is `(interactive)` when started from the
    terminal, `(sdk, no agent)` otherwise.
  - An in-process subagent (Task/Agent tool) lives in
    <session>/subagents/agent-*.jsonl beside a .meta.json naming its
    agentType; its usage goes to `task:<agentType>`.

Cost is what the tokens would cost at Anthropic first-party API list prices.
For a subscription login it is a proxy for each agent's share of quota, not
a bill.

Quota (`--cost-model [FILE]`, default the `cost-model.json` quota_fit.py
writes): the tokens are also costed by a fitted cost model, in percent of a
seat's quota for one window (`--window`, default seven_day), on a seat of
the model's tier whatever the run's login was. The table gains `quota %`
and `uncost` (tokens the cost model does not cost: a `null` coefficient or
a model with no entry), and rows are ordered and shared by quota; a caption
names the cost model, and the uncosted tokens are listed by model and
category on stderr. An unusable cost-model file is exit 1, before any log
is read.

Model class and subscription pool:
  Every model falls in a class (fable, opus, sonnet, haiku, other; mythos
  counts as fable) and a pool, the way subscription quota splits usage:
  `fable` or `non-fable` (`other` for non-Claude models). `--by` accepts
  `class` and `pool` as grouping dimensions. Whenever each row belongs to a
  single pool (grouping includes model, class or pool), a `pool%` column
  gives the row's share of its pool's cost beside `share`, its share of the
  total. `--classes` prints a class and pool summary after the main table.

ccc runs (`--source ccc`): one row per finished ccc run's LLM model, from
the run's end record in ccc's audit log, by agent, variant, profile,
harness and model; Codex runs included. When ccc switches profile inside
one run because of a usage limit, the run is counted under the profile it
switched to and the tokens spent before the switch are not in this report;
the transcripts source counts them.

Several hosts: `--hosts [FILE]` runs usage_collect.py's collector on the
hosts of its hosts file into a temporary directory and reports from those
records; `--records [DIR]` reports from records it gathered earlier;
`--host LABEL` narrows either. Either source reads them: `--source ccc`
reads the run records. `--by` then also accepts `host`; the default
grouping sums the hosts, and a ccc run on two hosts (same invocation id)
is counted once. A failed host, or records that cannot be used, is exit 1
with no table; a bad hosts file is exit 2. `--root` and `--audit-dir` read
this machine's logs and are usage errors with them.

Usage:
  scripts/agent_usage.py [--since 2026-11-01] [--until 2026-11-27]
                         [--project SUBSTR] [--by agent,model|class|pool]
                         [--no-model] [--classes] [--csv] [--root DIR ...]
                         [--cost-model [FILE] [--window KEY]]
  scripts/agent_usage.py --source ccc [--by-variant] [--audit-dir DIR]
                         [--by agent,variant,profile,harness,model|class|pool]
                         [other options]
  scripts/agent_usage.py [--source ccc] (--hosts [FILE] | --records [DIR])
                         [--host LABEL ...] [--by host,...] [other options]
"""

from __future__ import annotations

import argparse
import csv
import os
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from cost_model import DEFAULT_WINDOW, CostModelError, CostWindow, category_tokens, default_path, load  # noqa: E402
import usage_collect  # noqa: E402
import usage_records  # noqa: E402
import usage_extract  # noqa: E402
# TODO(quality-variant-reexport-shim-for-cycle-retro): cycle_retro.py calls agent_usage.variant.
from usage_extract import variant  # noqa: E402,F401
from session_log import (  # noqa: E402
    Request,
    SessionFile,
    cache_writes,
    iter_session_files,
    parse_ts,
    read_session_file,
    session_label,
    subagent_label,
)

# $ per million tokens: input, output, cache read. Cache writes are 1.25x
# input (5-minute TTL, CACHE_WRITE_5M) and 2x input (1-hour TTL,
# CACHE_WRITE_1H) on every model.
# Matched by prefix, longest first, so "claude-opus-5-5" beats "claude-opus-5".
PRICES: dict[str, tuple[float, float, float]] = {
    "claude-fable-5-2": (8.00, 40.00, 0.20),
    "claude-mythos-5-2": (8.00, 40.00, 0.20),
    "claude-fable-5-1": (10.00, 50.00, 0.25),
    "claude-mythos-5-1": (10.00, 50.00, 0.25),
    "claude-fable-5": (10.00, 50.00, 1.00),
    "claude-mythos-5": (10.00, 50.00, 1.00),
    "claude-opus-5-5": (4.00, 20.00, 0.20),
    "claude-opus-5": (5.00, 25.00, 0.50),
    "claude-opus-4-8": (5.00, 25.00, 0.50),
    "claude-opus-4-7": (5.00, 25.00, 0.50),
    "claude-opus-4-6": (5.00, 25.00, 0.50),
    "claude-opus-4-5": (5.00, 25.00, 0.50),
    "claude-opus-4-1": (15.00, 75.00, 1.50),
    "claude-opus-4": (15.00, 75.00, 1.50),
    "claude-sonnet-5-5": (2.00, 10.00, 0.10),
    "claude-sonnet-5": (2.00, 10.00, 0.20),
    "claude-sonnet-4": (3.00, 15.00, 0.30),
    "claude-haiku-5-5": (0.10, 0.50, 0.01),
    "claude-haiku-4-5": (1.00, 5.00, 0.10),
    "claude-3-5-haiku": (0.80, 4.00, 0.08),
}
_PRICE_KEYS = sorted(PRICES, key=len, reverse=True)
CACHE_WRITE_5M = 1.25
CACHE_WRITE_1H = 2.0

# Fast mode multiplies the whole price list by 2 on the models that offer it.
FAST_MULTIPLIER = 2.0
# Haiku 5.5 charges 5x above a 100K-token prompt.
HAIKU55_LONG_PROMPT = 100_000
HAIKU55_LONG_MULTIPLIER = 5.0


def model_class(model: str) -> str:
    """fable, opus, sonnet or haiku for a Claude model; mythos is fable; else other."""
    m = model.lower()
    if "fable" in m or "mythos" in m:
        return "fable"
    for cls in ("opus", "sonnet", "haiku"):
        if cls in m:
            return cls
    return "other"


def class_pool(cls: str) -> str:
    """The subscription quota pool a model class draws on."""
    if cls == "fable":
        return "fable"
    return "other" if cls == "other" else "non-fable"


def price_for(model: str) -> tuple[float, float, float] | None:
    for key in _PRICE_KEYS:
        if model.startswith(key):
            return PRICES[key]
    return None


def category_price(model: str, category: str) -> float | None:
    """$ per million tokens of one token category (`input`, `cache_write_5m`,
    `cache_write_1h`, `cache_read`, `output`), without the fast-mode and
    long-prompt multipliers; None for a model without a price."""
    prices = price_for(model)
    if prices is None:
        return None
    p_in, p_out, p_read = prices
    return {"input": p_in, "cache_write_5m": p_in * CACHE_WRITE_5M,
            "cache_write_1h": p_in * CACHE_WRITE_1H, "cache_read": p_read,
            "output": p_out}[category]


@dataclass
class Tally:
    requests: int = 0
    input: int = 0
    cache_write_5m: int = 0
    cache_write_1h: int = 0
    cache_read: int = 0
    output: int = 0
    cost: float = 0.0
    unpriced_requests: int = 0
    sessions: set[str] = field(default_factory=set)
    quota: float = 0.0  # by a cost model, in its unit
    uncosted: int = 0  # tokens the cost model could not cost

    def add(self, other: Tally) -> None:
        self.requests += other.requests
        self.input += other.input
        self.cache_write_5m += other.cache_write_5m
        self.cache_write_1h += other.cache_write_1h
        self.cache_read += other.cache_read
        self.output += other.output
        self.cost += other.cost
        self.unpriced_requests += other.unpriced_requests
        self.sessions |= other.sessions
        self.quota += other.quota
        self.uncosted += other.uncosted


# TODO(quality-usage-dict-round-trip-through-request): price a Request or its token
# counts directly instead of an API-shaped usage dict built from one; `usage_tokens`
# turns such a dict back into token counts for cost_model.
def usage_tokens(usage: dict) -> dict[str, int]:
    """An API-shaped usage dict's token counts by cost-model category."""
    w5, w1 = cache_writes(usage)
    return {"input": usage.get("input_tokens") or 0, "cache_write_5m": w5, "cache_write_1h": w1,
            "cache_read": usage.get("cache_read_input_tokens") or 0,
            "output": usage.get("output_tokens") or 0}


def request_cost(model: str, usage: dict) -> float | None:
    prices = price_for(model)
    if prices is None:
        return None
    p_in, p_out, p_read = prices
    inp = usage.get("input_tokens") or 0
    out = usage.get("output_tokens") or 0
    read = usage.get("cache_read_input_tokens") or 0
    w5, w1 = cache_writes(usage)
    mult = 1.0
    if usage.get("speed") == "fast":
        mult *= FAST_MULTIPLIER
    if model.startswith("claude-haiku-5-5") and inp + read + w5 + w1 > HAIKU55_LONG_PROMPT:
        mult *= HAIKU55_LONG_MULTIPLIER
    dollars = (
        inp * p_in
        + w5 * p_in * CACHE_WRITE_5M
        + w1 * p_in * CACHE_WRITE_1H
        + read * p_read
        + out * p_out
    ) / 1e6
    return dollars * mult


def parse_date(s: str) -> datetime:
    d = datetime.fromisoformat(s)
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


@dataclass(slots=True)
class _Kept:
    """What a counted copy of a response adds to its tally."""

    where: tuple[str, ...]
    session: str
    model: str
    input: int
    output: int
    cache_read: int
    cache_write_5m: int
    cache_write_1h: int
    cost: float | None
    paired: bool  # the request has a request line (`start`)

    @classmethod
    def of(cls, where: tuple[str, ...], session: str, req: Request) -> "_Kept":
        return cls(where, session, req.model, req.input, req.output, req.cache_read,
                   req.cache_write_5m, req.cache_write_1h, request_cost(req.model, req.usage),
                   req.start is not None)


class Scanner:
    """Tallies of the responses scanned, each counted once.

    A response logged more than once (a resumed or forked session copies
    earlier responses into its own file, and a host's records may repeat
    another's) is counted as the first in-window copy scanned, unless that
    copy has no request line (`start`) and a later one has: then the first
    such later copy. Responses with no message id are all counted.

    `tallies` is keyed (agent, model) for session files and (host, agent,
    model) for usage records.
    """

    def __init__(self, since: datetime | None, until: datetime | None) -> None:
        self.since = since
        self.until = until
        self.bad_lines = 0
        self._kept: list[_Kept] = []
        self._index: dict[tuple[str, str], int] = {}  # key -> position in _kept
        self._unkeyed: set[tuple[str, str]] = set()  # in-window keys with no message id
        self._built: tuple[dict[tuple[str, ...], Tally], dict[str, int]] | None = None

    @property
    def seen(self) -> set[tuple[str, str]]:
        """The (message id, request id) keys of the in-window responses scanned."""
        return set(self._index) | self._unkeyed

    @property
    def tallies(self) -> dict[tuple[str, ...], Tally]:
        return self._build()[0]

    @property
    def unpriced_models(self) -> dict[str, int]:
        return self._build()[1]

    def _build(self) -> tuple[dict[tuple[str, ...], Tally], dict[str, int]]:
        if self._built is None:
            tallies: dict[tuple[str, ...], Tally] = defaultdict(Tally)
            unpriced: dict[str, int] = defaultdict(int)
            for k in self._kept:
                t = tallies[(*k.where, k.model)]
                t.requests += 1
                t.sessions.add(k.session)
                t.input += k.input
                t.output += k.output
                t.cache_read += k.cache_read
                t.cache_write_5m += k.cache_write_5m
                t.cache_write_1h += k.cache_write_1h
                if k.cost is None:
                    t.unpriced_requests += 1
                    unpriced[k.model] += 1
                else:
                    t.cost += k.cost
            self._built = (dict(tallies), dict(unpriced))
        return self._built

    def scan_session_file(self, path: Path) -> None:
        """A top-level session: attribute by its agent-setting line."""
        sf = self._read(path)
        self._record(session_label(sf.agent_setting, sf.entrypoint), path.stem, sf.requests)

    def scan_subagent_file(self, path: Path, session: str) -> None:
        self._record(subagent_label(path), session, self._read(path).requests)

    def _read(self, path: Path) -> SessionFile:
        sf = read_session_file(path, triggers=False)
        self.bad_lines += sf.bad_lines
        return sf

    def _in_window(self, req: Request) -> bool:
        """A request with no timestamp passes."""
        ts = req.ts
        if self.since and ts and ts < self.since:
            return False
        if self.until and ts and ts >= self.until:
            return False
        return True

    def scan_calls(self, calls, project_filter: str | None) -> None:
        """Usage records' calls (usage_records.Call), tallied by host, agent and model."""
        for call in calls:
            if project_filter and project_filter not in call.project:
                continue
            self._keep((call.host, call.agent), call.session, call.request)

    def _record(self, agent: str, session: str, requests: list[Request]) -> None:
        where = (agent,)
        for req in requests:
            self._keep(where, session, req)

    def _keep(self, where: tuple[str, ...], session: str, req: Request) -> None:
        if not self._in_window(req):
            return
        key = req.key
        if not key[0]:
            self._unkeyed.add(key)
            self._kept.append(_Kept.of(where, session, req))
        elif key not in self._index:
            self._index[key] = len(self._kept)
            self._kept.append(_Kept.of(where, session, req))
        else:
            i = self._index[key]
            if self._kept[i].paired or req.start is None:
                return
            # The kept copy keeps its place, so tallies sum in the order copies were first seen.
            self._kept[i] = _Kept.of(where, session, req)
        self._built = None


def scan(roots: list[Path], project_filter, since, until) -> Scanner:
    sc = Scanner(since, until)
    since_epoch = since.timestamp() if since else None
    # A file last written before --since holds nothing newer.
    for path, _project, session, is_subagent in iter_session_files(roots, project_filter, since_epoch):
        if is_subagent:
            sc.scan_subagent_file(path, session)
        else:
            sc.scan_session_file(path)
    return sc


def fmt_tokens(n: int) -> str:
    for unit, div in (("B", 1e9), ("M", 1e6), ("K", 1e3)):
        if n >= div:
            return f"{n / div:.1f}{unit}"
    return str(n)


# ---- ccc audit log ---------------------------------------------------------

def default_audit_dir() -> Path:
    """ccc's audit directory: `$XDG_STATE_HOME/ccc/audit`, else `~/.local/state/ccc/audit`."""
    state = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(state) / "ccc" / "audit"


def tally_runs(runs, fields: list[str], since: datetime | None, until: datetime | None,
               project_filter: str | None) -> tuple[dict[tuple[str, ...], Tally], dict[str, int]]:
    """Tallies of ccc runs (usage_records.Run), keyed by `fields`, and the unpriced entries by
    `<harness>:<model>`.

    One tally per usage entry: Claude runs carry Claude Code's own cost,
    which covers the whole subprocess including its in-process subagents;
    an entry without a cost (Codex, or a Claude entry without `costUSD`) is
    left out of cost and counted as unpriced. A run whose `inv` was already
    tallied, from an earlier host, is skipped.
    """
    grouped: dict[tuple[str, ...], Tally] = defaultdict(Tally)
    unpriced: dict[str, int] = defaultdict(int)
    seen: set[str] = set()
    for run in runs:
        if (since and run.ts < since) or (until and run.ts >= until):
            continue
        if project_filter and project_filter not in (run.cwd or ""):
            continue
        if run.inv in seen:
            continue
        seen.add(run.inv)
        base = {"host": run.host, "agent": run.agent, "variant": run.variant,
                "profile": run.profile or "(ambient)", "harness": run.harness}
        for u in run.usage:
            tl = grouped[tuple(u.model if f == "model" else base[f] for f in fields)]
            tl.requests += 1
            tl.sessions.add(run.session)
            tl.input += u.input
            tl.output += u.output
            tl.cache_read += u.cache_read
            tl.cache_write_5m += u.cache_write_5m
            tl.cache_write_1h += u.cache_write_1h
            if u.cost_usd is None:
                tl.unpriced_requests += 1
                unpriced[f"{run.harness}:{u.model}"] += 1
            else:
                tl.cost += u.cost_usd
    return dict(grouped), dict(unpriced)


def local_runs(audit_dir: Path, since: datetime | None, until: datetime | None,
               counts: usage_extract.Counts) -> list[usage_records.Run]:
    """This machine's ccc runs, read by the extractor; raises usage_extract.ExtractError."""
    _spans, recs = usage_extract.extract_ccc(audit_dir, since, until, counts)
    return [usage_records.run_from_record(r, None, str(audit_dir)) for r in recs]


def regroup(base: dict[tuple[str, ...], Tally], fields: list[str], by: list[str]) -> dict[tuple[str, ...], Tally]:
    """Re-key tallies keyed by `fields` to `by`, which may also name class and pool."""
    grouped: dict[tuple[str, ...], Tally] = defaultdict(Tally)
    for key, t in base.items():
        dims = dict(zip(fields, key))
        dims["class"] = model_class(dims["model"])
        dims["pool"] = class_pool(dims["class"])
        grouped[tuple(dims[d] for d in by)].add(t)
    return grouped


def pool_resolver(by: list[str]):
    """A function from a row key to its pool, or None when a row can span pools.

    None too when grouping by pool alone, where every row is its whole pool.
    """
    if by == ["pool"]:
        return None
    for dim, to_pool in (
        ("pool", lambda v: v),
        ("class", class_pool),
        ("model", lambda m: class_pool(model_class(m))),
    ):
        if dim in by:
            i = by.index(dim)
            return lambda key: to_pool(key[i])
    return None


def apply_cost_model(base: dict[tuple[str, ...], Tally], fields: list[str],
                     cw: CostWindow) -> dict[tuple[str, str], int]:
    """Set each tally's `quota` and `uncosted` by the cost model.

    `base` is keyed by `fields`, which include the model. Returns the
    uncosted tokens by (model, category) over all tallies.
    """
    i = fields.index("model")
    uncosted: dict[tuple[str, str], int] = defaultdict(int)
    for key, t in base.items():
        model = key[i]
        t.quota, left = cw.cost(model, category_tokens(t))
        t.uncosted = sum(left.values())
        for category, n in left.items():
            uncosted[(model, category)] += n
    return dict(uncosted)


def rows(grouped: dict[tuple[str, ...], Tally], by: list[str], measure: str = "cost"):
    """(key, tally, share of the total, share of its pool or None), largest first.

    Shares and order are of the Tally attribute `measure`: `cost` or `quota`.
    """
    def val(t: Tally) -> float:
        return getattr(t, measure)

    total = sum(val(t) for t in grouped.values()) or 1.0
    pool_of = pool_resolver(by)
    pool_totals: dict[str, float] = defaultdict(float)
    if pool_of:
        for k, t in grouped.items():
            pool_totals[pool_of(k)] += val(t)
    out = []
    for k, t in sorted(grouped.items(), key=lambda kv: -val(kv[1])):
        pool_share = None
        if pool_of:
            pool_share = val(t) / (pool_totals[pool_of(k)] or 1.0)
        out.append((k, t, val(t) / total, pool_share))
    return out


def print_table(table, by: list[str], as_csv: bool, quota: bool = False) -> None:
    """The table, or CSV; with `quota`, the quota and uncosted-token columns after cost."""
    has_pool = any(ps is not None for *_, ps in table)
    if as_csv:
        w = csv.writer(sys.stdout)
        w.writerow(by + ["sessions", "requests", "input", "cache_write", "cache_read", "output", "cost_usd"]
                   + (["quota_percent", "uncosted_tokens"] if quota else []) + ["share"]
                   + (["pool_share"] if has_pool else []))
        for key, t, share, pool_share in table:
            w.writerow([*key, len(t.sessions), t.requests, t.input,
                        t.cache_write_5m + t.cache_write_1h, t.cache_read,
                        t.output, f"{t.cost:.4f}"]
                       + ([f"{t.quota:.6f}", t.uncosted] if quota else []) + [f"{share:.4f}"]
                       + ([f"{pool_share:.4f}"] if has_pool else []))
        return
    label = " / ".join(by)
    label_w = max([len(" / ".join(k)) for k, *_ in table] + [len(label), 5])
    hdr = (f"{label:<{label_w}}  {'sess':>6} {'reqs':>7} {'input':>8} {'c.write':>8} "
           f"{'c.read':>8} {'output':>8} {'cost $':>10} "
           + (f"{'quota %':>9} {'uncost':>8} " if quota else "")
           + f"{'share':>6}" + (f" {'pool%':>6}" if has_pool else ""))
    print(hdr)
    print("-" * len(hdr))
    grand = Tally()

    def line(name: str, t: Tally, mark: str, tail: str) -> str:
        return (f"{name:<{label_w}}  {len(t.sessions):>6} {t.requests:>7} "
                f"{fmt_tokens(t.input):>8} {fmt_tokens(t.cache_write_5m + t.cache_write_1h):>8} "
                f"{fmt_tokens(t.cache_read):>8} {fmt_tokens(t.output):>8} {t.cost:>10.2f}{mark}"
                + (f"{t.quota:>9.3f} {fmt_tokens(t.uncosted):>8}" if quota else "")
                + tail)

    for key, t, share, pool_share in table:
        grand.add(t)
        mark = "*" if t.unpriced_requests else " "
        tail = f"{' ' if quota else ''}{share:>6.1%}"
        if has_pool:
            tail += f" {pool_share:>6.1%}"
        print(line(" / ".join(key), t, mark, tail))
    print("-" * len(hdr))
    print(line("TOTAL", grand, " " if quota else "", ""))


def print_uncosted(uncosted: dict[tuple[str, str], int], cw: CostWindow) -> None:
    """On stderr, the tokens the cost model does not cost, by model and category."""
    by_model: dict[str, dict[str, int]] = defaultdict(dict)
    for (model, category), n in uncosted.items():
        if n:
            by_model[model][category] = n
    if not by_model:
        return
    print("\ntokens the cost model does not cost:", file=sys.stderr)
    for model in sorted(by_model):
        cats = by_model[model]
        if model not in cw.models:
            print(f"  {model} (no entry) {fmt_tokens(sum(cats.values()))}", file=sys.stderr)
        else:
            print(f"  {model} " + ", ".join(f"{c} {fmt_tokens(n)}" for c, n in sorted(cats.items())),
                  file=sys.stderr)


# The fields each source's raw tallies are keyed by; "records" is session logs
# and "ccc-records" ccc runs, read through usage records (--hosts, --records).
FIELDS = {
    "transcripts": ["agent", "model"],
    "ccc": ["agent", "variant", "profile", "harness", "model"],
    "records": ["host", "agent", "model"],
    "ccc-records": ["host", "agent", "variant", "profile", "harness", "model"],
}
# Grouping dimensions: the raw fields plus those derived from the model.
DIMS = {source: fields + ["class", "pool"] for source, fields in FIELDS.items()}


def main(argv: list[str] | None = None, runner: usage_collect.Runner = usage_collect.run_process) -> int:
    prog = "agent_usage.py"
    ap = argparse.ArgumentParser(prog=prog, description=__doc__.split("\n\n")[0])
    ap.add_argument("--source", choices=["transcripts", "ccc"], default="transcripts",
                    help="transcripts: Claude Code session logs (default); "
                         "ccc: ccc's audit log, or the run records with --hosts or --records "
                         "(adds variant, profile, Codex)")
    ap.add_argument("--by", default="agent,model",
                    help="comma-separated grouping: agent,model (transcripts); "
                         "agent,variant,profile,harness,model (ccc); host with --hosts or "
                         "--records (either source); class and pool (either source). "
                         "Default: agent,model")
    ap.add_argument("--classes", action="store_true",
                    help="after the main table, print cost by model class (share of total "
                         "and of its pool) and by pool (fable vs non-fable)")
    ap.add_argument("--by-variant", action="store_true",
                    help="--source ccc only: add variant after agent in the grouping")
    ap.add_argument("--no-model", action="store_true", help="drop model from the grouping")
    ap.add_argument("--root", action="append", type=Path,
                    help="projects dir to scan (repeatable; default ~/.claude/projects)")
    ap.add_argument("--audit-dir", type=Path,
                    help="--source ccc: this machine's ccc audit dir "
                         "(default ~/.local/state/ccc/audit)")
    ap.add_argument("--since", type=parse_date, help="only usage at or after this ISO date/time (UTC unless offset given)")
    ap.add_argument("--until", type=parse_date, help="only usage before this ISO date/time")
    ap.add_argument("--project", help="transcripts: project dir name contains this; ccc: run cwd contains this")
    ap.add_argument("--csv", action="store_true", help="write CSV with raw token counts")
    ap.add_argument("--cost-model", nargs="?", type=Path, const=default_path(), metavar="FILE",
                    help="also cost by this quota cost model, and order and share rows by it "
                         f"(default file {default_path()})")
    ap.add_argument("--window", metavar="KEY",
                    help=f"--cost-model only: the cost model's quota window (default {DEFAULT_WINDOW})")
    usage_records.add_arguments(ap)
    args = ap.parse_args(argv)

    by = [d.strip() for d in args.by.split(",") if d.strip()]
    if args.by_variant:
        if args.source != "ccc":
            ap.error("--by-variant needs --source ccc: session logs do not record the variant")
        if "variant" not in by:
            by.insert(by.index("agent") + 1 if "agent" in by else 0, "variant")
    multi = usage_records.from_hosts(args)
    if args.audit_dir is not None and multi:
        ap.error("--audit-dir reads this machine's audit log: not available with --hosts or --records")
    usage_records.check_arguments(ap, args)
    if multi:
        source = "ccc-records" if args.source == "ccc" else "records"
    else:
        source = args.source
    if args.no_model and "model" in by:
        by.remove("model")
    bad = [d for d in by if d not in DIMS[source]]
    if bad:
        ap.error(f"--by {','.join(bad)} not available for --source {args.source}")
    if args.classes and args.csv:
        ap.error("--classes prints extra tables, which --csv cannot hold: use --by class or --by pool")
    if args.window is not None and args.cost_model is None:
        ap.error("--window needs --cost-model")

    cw = None
    if args.cost_model is not None:
        try:
            cw = load(args.cost_model, args.window or DEFAULT_WINDOW)
        except CostModelError as e:
            print(f"{prog}: {e}", file=sys.stderr)
            return 1

    bad_runs = 0
    if source == "ccc":
        counts = usage_extract.Counts()
        try:
            runs = local_runs(args.audit_dir or default_audit_dir(), args.since, args.until, counts)
        except usage_extract.ExtractError as e:
            print(f"{prog}: {e}", file=sys.stderr)
            return 1
        base, unpriced = tally_runs(runs, FIELDS["ccc"], args.since, args.until, args.project)
        bad_lines, bad_runs = counts.bad_lines, counts.dropped["bad_runs"]
    else:
        what = "runs" if args.source == "ccc" else "calls"
        try:
            with usage_records.open_input(args, args.since, args.until, prog, runner, what=what) as records:
                if source == "ccc-records":
                    # The extraction's skipped-line and left-out-run counts are on stderr already.
                    base, unpriced = tally_runs(records.runs(), FIELDS[source], args.since,
                                                args.until, args.project)
                    bad_lines = 0
                else:
                    if records is None:
                        roots = args.root or [Path.home() / ".claude" / "projects"]
                        sc = scan(roots, args.project, args.since, args.until)
                    else:
                        sc = Scanner(args.since, args.until)
                        sc.scan_calls(records.calls(), args.project)
                    base, unpriced, bad_lines = sc.tallies, sc.unpriced_models, sc.bad_lines
        except usage_collect.UsageError as e:
            print(f"{prog}: {e}", file=sys.stderr)
            return 2
        except usage_records.RecordsError as e:
            print(f"{prog}: {e}", file=sys.stderr)
            return 1
    fields = FIELDS[source]
    measure = "cost"
    uncosted: dict[tuple[str, str], int] = {}
    if cw is not None:
        measure = "quota"
        uncosted = apply_cost_model(base, fields, cw)
        if args.csv:
            print(cw.caption(), file=sys.stderr)
        else:
            print(cw.caption())
            print()

    quota = cw is not None
    print_table(rows(regroup(base, fields, by), by, measure), by, args.csv, quota)
    if args.classes:
        for summary_by in (["class"], ["pool"]):
            print()
            print_table(rows(regroup(base, fields, summary_by), summary_by, measure), summary_by, False, quota)
    if unpriced:
        print("\n* rows include runs with no price, left out of cost:",
              ", ".join(f"{m} ({n})" for m, n in sorted(unpriced.items())), file=sys.stderr)
    if cw is not None:
        print_uncosted(uncosted, cw)
    if bad_lines:
        print(f"skipped {bad_lines} unparseable log lines", file=sys.stderr)
    if bad_runs:
        print(f"skipped {bad_runs} runs whose end record has no usable time or token count", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
