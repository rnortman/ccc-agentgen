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
a bill: the logs do not record quota consumption.

Model class and subscription pool:
  Every model falls in a class (fable, opus, sonnet, haiku, other; mythos
  counts as fable) and a pool, the way subscription quota splits usage:
  `fable` or `non-fable` (`other` for non-Claude models). `--by` accepts
  `class` and `pool` as grouping dimensions. Whenever each row belongs to a
  single pool (grouping includes model, class or pool), a `pool%` column
  gives the row's share of its pool's cost beside `share`, its share of the
  total. `--classes` prints a class and pool summary after the main table.

Usage:
  scripts/agent_usage.py [--since 2026-11-01] [--until 2026-11-27]
                         [--project SUBSTR] [--source ccc [--by-variant]]
                         [--by agent,model|class|pool] [--no-model]
                         [--classes] [--csv] [--root DIR ...]
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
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


# TODO(quality-usage-dict-round-trip-through-request): price a Request or its token
# counts directly instead of an API-shaped usage dict built from one.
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


class Scanner:
    def __init__(self, since: datetime | None, until: datetime | None) -> None:
        self.since = since
        self.until = until
        # (agent, model) -> Tally
        self.tallies: dict[tuple[str, str], Tally] = defaultdict(Tally)
        self.seen: set[tuple[str, str]] = set()
        self.unpriced_models: dict[str, int] = defaultdict(int)
        self.bad_lines = 0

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

    def _record(self, agent: str, session: str, requests: list[Request]) -> None:
        for req in requests:
            if not self._in_window(req):
                continue
            # Resumed or forked sessions copy earlier responses into their own
            # file: count each response once, in the first file read.
            key = req.key
            if key[0] and key in self.seen:
                continue
            self.seen.add(key)
            t = self.tallies[(agent, req.model)]
            t.requests += 1
            t.sessions.add(session)
            t.input += req.input
            t.output += req.output
            t.cache_read += req.cache_read
            t.cache_write_5m += req.cache_write_5m
            t.cache_write_1h += req.cache_write_1h
            cost = request_cost(req.model, req.usage)
            if cost is None:
                t.unpriced_requests += 1
                self.unpriced_models[req.model] += 1
            else:
                t.cost += cost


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


def variant(agents_config: str | None) -> str:
    """configs/<variant>/<name>.toml -> "<variant>/<name>"; else the file name."""
    if not agents_config:
        return "(none)"
    p = Path(agents_config)
    if p.parent.parent.name == "configs":
        return f"{p.parent.name}/{p.stem}"
    return p.name


def scan_ccc(audit_dir: Path, since, until, project_filter):
    """One row per ccc invocation that finished, from its `end` record.

    Claude runs carry Claude Code's own cost (`native.modelUsage`), which
    covers the whole subprocess including its in-process subagents. Codex
    runs carry tokens only; their cost is left at 0 and flagged.

    Tallies are keyed by FIELDS["ccc"]; `regroup` turns them into rows.
    """
    by = FIELDS["ccc"]
    variants: dict[str, str] = {}
    index = audit_dir / "traces.jsonl"
    if index.exists():
        for raw in index.open("rb"):
            try:
                d = json.loads(raw)
            except ValueError:
                continue
            variants[d.get("trace", "")] = variant(d.get("agents_config"))
    grouped: dict[tuple[str, ...], Tally] = defaultdict(Tally)
    unpriced: dict[str, int] = defaultdict(int)
    for f in audit_dir.glob("*.jsonl"):
        if f.name == "traces.jsonl":
            continue
        trace = f.stem
        spawns: dict[str, dict] = {}
        starts: dict[str, dict] = {}
        for raw in f.open("rb"):
            try:
                d = json.loads(raw)
            except ValueError:
                continue
            t = d.get("t")
            if t == "start":
                starts[d["inv"]] = d
            elif t == "spawn":
                spawns[d["inv"]] = d
            elif t == "end":
                ts = parse_ts(d.get("ts"))
                if (since and ts and ts < since) or (until and ts and ts >= until):
                    continue
                sp = spawns.get(d["inv"], {})
                if project_filter and project_filter not in (sp.get("cwd") or ""):
                    continue
                st = starts.get(d["inv"], {})
                harness = sp.get("harness") or "?"
                native = d.get("native") if isinstance(d.get("native"), dict) else {}
                agent = sp.get("agent") or st.get("agent") or f"({st.get('cmd') or '?'}, no agent)"
                base = {
                    "agent": agent,
                    "variant": variants.get(trace, "(unindexed)"),
                    "profile": sp.get("profile") or "(ambient)",
                    "harness": harness,
                }
                session = d.get("session") or sp.get("session") or d["inv"]
                model_usage = native.get("modelUsage")
                if isinstance(model_usage, dict) and model_usage:
                    for model, mu in model_usage.items():
                        dims = dict(base, model=mu.get("canonicalModel") or model)
                        tl = grouped[tuple(dims[x] for x in by)]
                        tl.requests += 1
                        tl.sessions.add(session)
                        tl.input += mu.get("inputTokens") or 0
                        tl.output += mu.get("outputTokens") or 0
                        tl.cache_read += mu.get("cacheReadInputTokens") or 0
                        tl.cache_write_5m += mu.get("cacheCreationInputTokens") or 0
                        tl.cost += mu.get("costUSD") or 0.0
                elif isinstance(native.get("usage"), dict):
                    u = native["usage"]
                    dims = dict(base, model=sp.get("model") or "?")
                    tl = grouped[tuple(dims[x] for x in by)]
                    tl.requests += 1
                    tl.sessions.add(session)
                    cached = u.get("cached_input_tokens") or 0
                    tl.input += (u.get("input_tokens") or 0) - cached
                    tl.cache_read += cached
                    tl.cache_write_5m += u.get("cache_write_input_tokens") or 0
                    tl.output += u.get("output_tokens") or 0
                    tl.unpriced_requests += 1
                    unpriced[f"{harness}:{dims['model']}"] += 1
    return grouped, unpriced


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


def rows(grouped: dict[tuple[str, ...], Tally], by: list[str]):
    """(key, tally, share of total cost, share of its pool's cost or None), costliest first."""
    total = sum(t.cost for t in grouped.values()) or 1.0
    pool_of = pool_resolver(by)
    pool_totals: dict[str, float] = defaultdict(float)
    if pool_of:
        for k, t in grouped.items():
            pool_totals[pool_of(k)] += t.cost
    out = []
    for k, t in sorted(grouped.items(), key=lambda kv: -kv[1].cost):
        pool_share = None
        if pool_of:
            pool_share = t.cost / (pool_totals[pool_of(k)] or 1.0)
        out.append((k, t, t.cost / total, pool_share))
    return out


def print_table(table, by: list[str], as_csv: bool) -> None:
    has_pool = any(ps is not None for *_, ps in table)
    if as_csv:
        w = csv.writer(sys.stdout)
        w.writerow(by + ["sessions", "requests", "input", "cache_write", "cache_read", "output", "cost_usd", "share"]
                   + (["pool_share"] if has_pool else []))
        for key, t, share, pool_share in table:
            w.writerow([*key, len(t.sessions), t.requests, t.input,
                        t.cache_write_5m + t.cache_write_1h, t.cache_read,
                        t.output, f"{t.cost:.4f}", f"{share:.4f}"]
                       + ([f"{pool_share:.4f}"] if has_pool else []))
        return
    label = " / ".join(by)
    label_w = max([len(" / ".join(k)) for k, *_ in table] + [len(label), 5])
    hdr = (f"{label:<{label_w}}  {'sess':>6} {'reqs':>7} {'input':>8} {'c.write':>8} "
           f"{'c.read':>8} {'output':>8} {'cost $':>10} {'share':>6}"
           + (f" {'pool%':>6}" if has_pool else ""))
    print(hdr)
    print("-" * len(hdr))
    grand = Tally()

    def line(name: str, t: Tally, tail: str) -> str:
        return (f"{name:<{label_w}}  {len(t.sessions):>6} {t.requests:>7} "
                f"{fmt_tokens(t.input):>8} {fmt_tokens(t.cache_write_5m + t.cache_write_1h):>8} "
                f"{fmt_tokens(t.cache_read):>8} {fmt_tokens(t.output):>8} {t.cost:>10.2f}{tail}")

    for key, t, share, pool_share in table:
        grand.add(t)
        tail = f"{'*' if t.unpriced_requests else ' '}{share:>6.1%}"
        if has_pool:
            tail += f" {pool_share:>6.1%}"
        print(line(" / ".join(key), t, tail))
    print("-" * len(hdr))
    print(line("TOTAL", grand, ""))


# The fields each source's raw tallies are keyed by.
FIELDS = {
    "transcripts": ["agent", "model"],
    "ccc": ["agent", "variant", "profile", "harness", "model"],
}
# Grouping dimensions: the raw fields plus those derived from the model.
DIMS = {source: fields + ["class", "pool"] for source, fields in FIELDS.items()}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--source", choices=["transcripts", "ccc"], default="transcripts",
                    help="transcripts: Claude Code session logs (default); "
                         "ccc: ccc's audit log (adds variant, profile, Codex)")
    ap.add_argument("--by", default="agent,model",
                    help="comma-separated grouping: agent,model (transcripts); "
                         "agent,variant,profile,harness,model (ccc); class and pool "
                         "(either source). Default: agent,model")
    ap.add_argument("--classes", action="store_true",
                    help="after the main table, print cost by model class (share of total "
                         "and of its pool) and by pool (fable vs non-fable)")
    ap.add_argument("--by-variant", action="store_true",
                    help="--source ccc only: add variant after agent in the grouping")
    ap.add_argument("--no-model", action="store_true", help="drop model from the grouping")
    ap.add_argument("--root", action="append", type=Path,
                    help="projects dir to scan (repeatable; default ~/.claude/projects)")
    ap.add_argument("--audit-dir", type=Path,
                    default=default_audit_dir(),
                    help="ccc audit dir (default ~/.local/state/ccc/audit)")
    ap.add_argument("--since", type=parse_date, help="only usage at or after this ISO date/time (UTC unless offset given)")
    ap.add_argument("--until", type=parse_date, help="only usage before this ISO date/time")
    ap.add_argument("--project", help="transcripts: project dir name contains this; ccc: run cwd contains this")
    ap.add_argument("--csv", action="store_true", help="write CSV with raw token counts")
    args = ap.parse_args()

    by = [d.strip() for d in args.by.split(",") if d.strip()]
    if args.by_variant:
        if args.source != "ccc":
            ap.error("--by-variant needs --source ccc: session logs do not record the variant")
        if "variant" not in by:
            by.insert(by.index("agent") + 1 if "agent" in by else 0, "variant")
    if args.no_model and "model" in by:
        by.remove("model")
    bad = [d for d in by if d not in DIMS[args.source]]
    if bad:
        ap.error(f"--by {','.join(bad)} not available for --source {args.source}")
    if args.classes and args.csv:
        ap.error("--classes prints extra tables, which --csv cannot hold: use --by class or --by pool")

    if args.source == "ccc":
        base, unpriced = scan_ccc(args.audit_dir, args.since, args.until, args.project)
        bad_lines = 0
    else:
        roots = args.root or [Path.home() / ".claude" / "projects"]
        sc = scan(roots, args.project, args.since, args.until)
        base, unpriced, bad_lines = sc.tallies, sc.unpriced_models, sc.bad_lines
    fields = FIELDS[args.source]

    print_table(rows(regroup(base, fields, by), by), by, args.csv)
    if args.classes:
        for summary_by in (["class"], ["pool"]):
            print()
            print_table(rows(regroup(base, fields, summary_by), summary_by), summary_by, False)
    if unpriced:
        print("\n* rows include runs with no price, left out of cost:",
              ", ".join(f"{m} ({n})" for m, n in sorted(unpriced.items())), file=sys.stderr)
    if bad_lines:
        print(f"skipped {bad_lines} unparseable log lines", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
