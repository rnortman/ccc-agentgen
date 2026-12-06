#!/usr/bin/env python3
"""Estimate what each agent type would have cost under a 5-minute vs 1-hour prompt cache TTL.

Claude Code on a subscription caches the main conversation with a 1-hour TTL.
A 1-hour cache write costs 2x the input price; a 5-minute write costs 1.25x.
1-hour caching pays only when requests that share a prefix start 5-60 minutes
apart, e.g. a lead that waits on a background `ccc run` and wakes on its
task notification. This script replays the session logs under both TTLs.

Timing. Anthropic documents that a cache entry's lifetime is measured from the
*start* of the request that writes or reads it, and that each read refreshes
it; generation time counts against the lifetime. Each request's start is its
`api-request` record's timestamp, the client's send time. The gap before a
request is start-to-start from the previous request in its chain: one log
file, one model (caches are model-scoped). How the server times a queued
request is not documented. Measured on these logs (Nov 2026, requests
written with a 5-minute TTL), every gap up to 309s hit and every gap from
313s missed, so a 5-minute entry lasts about 310s by client clocks. The
5-minute estimate is a range around that edge: gaps up to 300s count as hits
(pessimistic) or up to 315s (optimistic).

Counterfactual, per request, from the logged token counts:
  - Each request should read about as much as the previous one cached:
    min(this prefix, previous prefix). It counts as an observed hit if it
    read at least half of that, after subtracting S, the reads on the
    chain's first request. S is the part another session kept warm (the shared
    system prompt and tools), which outlives this chain's gaps.
  - Observed hit, gap over the policy's TTL: the chain's own reads become
    writes; S stays a read.
  - Observed miss caused by the TTL (gap over the TTL the previous request
    wrote with) and the gap fits the policy's TTL: the expected reads come
    back out of the writes.
  - Every other miss (compaction, a changed prompt, a resumed session)
    happens under both policies.
  - All writes are priced at the policy's rate.

Not modeled: sibling sessions keeping a prefix warm beyond S, and retries
that never logged a response (they refreshed the cache too, so gaps read
long).

Cost. By default costs are API list prices from agent_usage.py: for a
subscription they are a proxy for quota share, not a bill. With
`--cost-model [FILE]` (default the `cost-model.json` quota_fit.py writes)
every figure is instead quota, in percent of a seat's quota for one window
(`--window`, default seven_day), by the fitted cost model, and a caption
names it. A request is compared only when its model has a coefficient for
5-minute writes, 1-hour writes and reads, the categories the counterfactual
moves tokens between; other requests are counted in reqs, left out of every
cost figure, marked `*` on their row and listed on stderr. Tokens in a
category with no coefficient (input, output) are the same under every TTL
and are in no figure; stderr lists them. The timing rules and the
counterfactual are the same under either measure. An unusable cost-model
file is exit 1, before any log is read.

Several hosts: `--hosts [FILE]` runs usage_collect.py's collector on the
hosts of its hosts file into a temporary directory and replays those
records; `--records [DIR]` replays records it gathered earlier; `--host
LABEL` narrows either. `--by` then also accepts `host`. The log-file and
unanswered-request totals are then those of each host's whole extraction.
A failed host, or records that cannot be used, is exit 1 with no table; a
bad hosts file is exit 2.

Usage:
  scripts/cache_ttl_model.py [--since 2026-11-01] [--until 2026-11-27]
                             [--project SUBSTR] [--by agent,model]
                             [--causes N] [--csv] [--root DIR ...]
                             [--cost-model [FILE] [--window KEY]]
  scripts/cache_ttl_model.py (--hosts [FILE] | --records [DIR]) [--host LABEL ...]
                             [--by host,agent,model] [other options]
"""

from __future__ import annotations

import argparse
import csv
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from statistics import median
from typing import Iterator

sys.path.insert(0, str(Path(__file__).resolve().parent))
import usage_collect  # noqa: E402
import usage_records  # noqa: E402
from agent_usage import fmt_tokens, parse_date, request_cost, usage_tokens  # noqa: E402
from cost_model import DEFAULT_WINDOW, CostModelError, CostWindow, category_tokens, default_path, load  # noqa: E402
from session_log import (  # noqa: E402
    Prev,
    Request,
    iter_session_files,
    read_session_file,
    session_label,
    subagent_label,
)

TTL_SECONDS = {"5m": 300, "1h": 3600}
# The 5-minute counterfactual's hit cutoff, pessimistic and optimistic, in
# client-clock seconds (see the module docstring for the measured edge).
CUT_5M_LO = 300
CUT_5M_HI = 315
CUT_1H = 3600
# An observed read of at least this share of the expected reads is a hit.
HIT_FRACTION = 0.5

# The categories a counterfactual moves tokens between: a cost model must have
# a coefficient for each of them to compare the two TTLs on a model.
TTL_CATEGORIES = ("cache_write_5m", "cache_write_1h", "cache_read")

BUCKETS = [  # (label, upper bound in seconds, inclusive)
    ("<5m", CUT_5M_LO),
    ("~5m", CUT_5M_HI),
    ("5-60m", CUT_1H),
    (">60m", float("inf")),
]

@dataclass
class Row:
    requests: int = 0
    buckets: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    actual: float = 0.0
    cf_5m_lo: float = 0.0  # pessimistic 5-minute: hit up to CUT_5M_LO
    cf_5m_hi: float = 0.0  # optimistic 5-minute: hit up to CUT_5M_HI
    cf_1h: float = 0.0
    unpriced: int = 0


@dataclass
class Cause:
    n: int = 0
    gaps: list[float] = field(default_factory=list)
    saved_by_1h: float = 0.0  # 5-minute (pessimistic) cost minus 1-hour cost


def counterfactual(req: Request, prev: Prev | None, shared: int, cutoff: float, write_ttl: str) -> dict:
    """req's usage as it would have been under a TTL whose hit cutoff is `cutoff` seconds."""
    u = req.usage
    read = u.get("cache_read_input_tokens") or 0
    write = u.get("cache_creation_input_tokens") or 0
    if prev is not None:
        gap = (req.start - prev.start).total_seconds()
        expected = min(req.cached, prev.cached)
        own_expected = expected - shared
        hit = own_expected <= 0 or (read - shared) >= HIT_FRACTION * own_expected
        if hit and gap > cutoff:
            keep = min(read, shared)
            write += read - keep
            read = keep
        elif not hit:
            ttl_caused = gap > TTL_SECONDS.get(prev.ttl or "1h", 3600)
            if ttl_caused and gap <= cutoff:
                extra = min(write, max(0, expected - read))
                read += extra
                write -= extra
    w5, w1 = (write, 0) if write_ttl == "5m" else (0, write)
    return dict(u, cache_read_input_tokens=read, cache_creation_input_tokens=write,
                cache_creation={"ephemeral_5m_input_tokens": w5, "ephemeral_1h_input_tokens": w1})


def bucket_of(gap: float) -> str:
    for label, upper in BUCKETS:
        if gap <= upper:
            return label
    return BUCKETS[-1][0]


def quota_cost(cw: CostWindow):
    """A request costing like request_cost's, by the cost model: None when the
    model lacks a coefficient the counterfactual needs."""
    def cost(model: str, usage: dict) -> float | None:
        if any(cw.coefficient(model, c) is None for c in TTL_CATEGORIES):
            return None
        return cw.cost(model, usage_tokens(usage))[0]
    return cost


def requests(args, stats: dict,
             records: usage_records.Input | None) -> Iterator[tuple[str | None, str, Request]]:
    """(host, agent, request) for every request read: from the session files
    under args.root, host None, or from the usage records. Adds the log files
    and unanswered requests read to stats; for records, the selected hosts'
    extraction totals."""
    if records is not None:
        for h in records.hosts.values():
            stats["files"] += h.count("files")
            stats["unanswered"] += h.count("unanswered")
        for call in records.calls():
            if args.project and args.project not in call.project:
                continue
            yield call.host, call.agent, call.request
        return
    roots = args.root or [Path.home() / ".claude" / "projects"]
    since_epoch = args.since.timestamp() if args.since else None
    for path, _project, _session, is_subagent in iter_session_files(roots, args.project, since_epoch):
        sf = read_session_file(path)
        stats["files"] += 1
        stats["unanswered"] += sf.unanswered
        agent = subagent_label(path) if is_subagent else session_label(sf.agent_setting, sf.entrypoint)
        for req in sf.requests:
            yield None, agent, req


def run(args, cw: CostWindow | None = None,
        records: usage_records.Input | None = None) -> tuple[dict, dict, dict]:
    """Rows, causes and stats, from the session files under args.root or,
    given `records`, from those usage records. stats["left_out"] counts
    requests left out of cost by model; stats["uncosted_tokens"] counts, by
    (model, category), the tokens of costed requests that the cost model
    does not cost."""
    rows: dict[tuple[str, ...], Row] = defaultdict(Row)
    causes: dict[tuple[str, str], Cause] = defaultdict(Cause)
    left_out: dict[str, int] = defaultdict(int)
    uncosted_tokens: dict[tuple[str, str], int] = defaultdict(int)
    stats = {"unanswered": 0, "files": 0, "left_out": left_out, "uncosted_tokens": uncosted_tokens}
    price = request_cost if cw is None else quota_cost(cw)
    seen: set[tuple[str, str]] = set()
    for host, agent, req in requests(args, stats, records):
        if req.start is None:
            continue  # its api-request is not in this file: no send time, not in a chain
        prev = req.prev
        if req.key[0] and req.key in seen:
            continue  # a resumed session's copy of a response counted elsewhere
        seen.add(req.key)
        if (args.since and req.start < args.since) or (args.until and req.start >= args.until):
            continue
        s = req.shared_read
        actual = price(req.model, req.usage)
        lo = price(req.model, counterfactual(req, prev, s, CUT_5M_LO, "5m"))
        hi = price(req.model, counterfactual(req, prev, s, CUT_5M_HI, "5m"))
        h1 = price(req.model, counterfactual(req, prev, s, CUT_1H, "1h"))
        dims = {"host": host, "agent": agent, "model": req.model}
        row = rows[tuple(dims[d] for d in args.by)]
        row.requests += 1
        if prev is None:
            row.buckets["first"] += 1
            gap = None
        else:
            gap = (req.start - prev.start).total_seconds()
            row.buckets[bucket_of(gap)] += 1
        if None in (actual, lo, hi, h1):
            row.unpriced += 1
            left_out[req.model] += 1
            continue
        if cw is not None:
            for category, n in cw.cost(req.model, category_tokens(req))[1].items():
                uncosted_tokens[(req.model, category)] += n
        row.actual += actual
        row.cf_5m_lo += lo
        row.cf_5m_hi += hi
        row.cf_1h += h1
        if gap is not None and CUT_5M_LO < gap <= CUT_1H:
            c = causes[(agent, req.trigger)]
            c.n += 1
            c.gaps.append(gap)
            c.saved_by_1h += lo - h1
    stats["left_out"] = dict(left_out)
    stats["uncosted_tokens"] = dict(uncosted_tokens)
    return rows, causes, stats


def verdict(row: Row) -> str:
    if row.requests == row.unpriced:
        return "-"
    if row.cf_1h < row.cf_5m_hi:
        return "1h"
    if row.cf_1h > row.cf_5m_lo:
        return "5m"
    return "unclear"


def fmt_pct(x: float, base: float) -> str:
    return f"{x / base:+.0%}" if base else "-"


def print_tables(rows, causes, stats, by: list[str], n_causes: int, cw: CostWindow | None = None,
                 from_records: bool = False) -> None:
    """The tables to stdout, the closing notes to stderr. `from_records`:
    stats' file and unanswered totals are the hosts' whole extractions."""
    order = sorted(rows.items(), key=lambda kv: -kv[1].actual)
    label = " / ".join(by)
    w = max([len(" / ".join(k)) for k in rows] + [len(label), 5])
    blabels = ["first"] + [b for b, _ in BUCKETS]
    u = "$" if cw is None else "%"
    hdr = (f"{label:<{w}}  {'reqs':>6} " + " ".join(f"{b:>6}" for b in blabels)
           + f"  {'actual ' + u:>9} {'1h ' + u:>9} {'5m ' + u + ' (range)':>19} {'5m vs 1h':>13}  best")
    if cw is not None:
        print(cw.caption())
    print("Requests by start-to-start gap; cost actual and under each TTL for every request.\n")
    print(hdr)
    print("-" * len(hdr))
    tot = Row()
    for key, r in order:
        tot.requests += r.requests
        for b in blabels:
            tot.buckets[b] += r.buckets.get(b, 0)
        tot.actual += r.actual
        tot.cf_1h += r.cf_1h
        tot.cf_5m_lo += r.cf_5m_lo
        tot.cf_5m_hi += r.cf_5m_hi
        tot.unpriced += r.unpriced
        print(line(" / ".join(key), r, w, blabels, cw is not None))
    print("-" * len(hdr))
    print(line("TOTAL", tot, w, blabels, cw is not None))

    if n_causes:
        print(f"\nWhat ended the 5-60 minute gaps (where the TTL decides hit or miss), "
              f"top {n_causes} per agent by what 1h saved:\n")
        by_agent: dict[str, list[tuple[str, Cause]]] = defaultdict(list)
        for (agent, trig), c in causes.items():
            by_agent[agent].append((trig, c))
        aw = max([len(a) for a in by_agent] + [5])
        tw = max([len(t) for (_, t) in causes] + [7])
        h2 = f"{'agent':<{aw}}  {'trigger':<{tw}}  {'gaps':>6} {'median':>7}  {'1h saved ' + u:>10}"
        print(h2)
        print("-" * len(h2))
        agents = sorted(by_agent, key=lambda a: -sum(c.saved_by_1h for _, c in by_agent[a]))
        for agent in agents:
            for trig, c in sorted(by_agent[agent], key=lambda tc: -tc[1].saved_by_1h)[:n_causes]:
                print(f"{agent:<{aw}}  {trig:<{tw}}  {c.n:>6} {median(c.gaps) / 60:>6.1f}m  "
                      f"{c.saved_by_1h:>10.{3 if cw else 2}f}")

    files = (f"{stats['files']} log files in the hosts' extraction (all projects). "
             f"{stats['unanswered']} requests there logged no response" if from_records
             else f"{stats['files']} log files. {stats['unanswered']} requests logged no response")
    print(f"\n{files} (failed or interrupted) and are left out; each still refreshed the cache, "
          "so some gaps read long.", file=sys.stderr)
    if cw is None:
        if tot.unpriced:
            print(f"{tot.unpriced} requests on unpriced models are counted in reqs but not in cost.",
                  file=sys.stderr)
        return
    print_cost_model_notes(stats)


def print_cost_model_notes(stats) -> None:
    """To stderr: the requests left out of cost by model and the tokens no
    figure includes by model and category."""
    left_out = stats["left_out"]
    if left_out:
        print(f"{sum(left_out.values())} requests on models the cost model cannot compare "
              "(no coefficient for 5-minute writes, 1-hour writes or reads) are counted in reqs "
              "but not in cost: " + ", ".join(f"{m} ({n})" for m, n in sorted(left_out.items())),
              file=sys.stderr)
    uncosted = stats["uncosted_tokens"]
    if uncosted:
        print("tokens in categories the cost model does not cost are in no figure and are the same "
              "under every TTL: " + ", ".join(f"{m} {c} {fmt_tokens(n)}" for (m, c), n in sorted(uncosted.items())),
              file=sys.stderr)


def line(name: str, r: Row, w: int, blabels: list[str], quota: bool = False) -> str:
    """One table row; with `quota`, figures have three decimals and a row with
    requests left out of cost is marked `*` after its verdict."""
    d = 3 if quota else 2
    lo_d = r.cf_5m_lo - r.cf_1h
    hi_d = r.cf_5m_hi - r.cf_1h
    rng = f"{r.cf_5m_hi:.{d}f}-{r.cf_5m_lo:.{d}f}"
    delta = f"{fmt_pct(hi_d, r.cf_1h)}..{fmt_pct(lo_d, r.cf_1h)}"
    mark = "*" if quota and r.unpriced else ""
    return (f"{name:<{w}}  {r.requests:>6} " + " ".join(f"{r.buckets.get(b, 0):>6}" for b in blabels)
            + f"  {r.actual:>9.{d}f} {r.cf_1h:>9.{d}f} {rng:>19} {delta:>13}  {verdict(r)}{mark}")


def write_csv(rows, by: list[str], cw: CostWindow | None = None) -> None:
    w = csv.writer(sys.stdout)
    blabels = ["first"] + [b for b, _ in BUCKETS]
    u = "usd" if cw is None else "percent"
    if cw is not None:
        print(cw.caption(), file=sys.stderr)
    w.writerow(by + ["requests"] + [f"gap_{b}" for b in blabels]
               + [f"actual_{u}", f"ttl_1h_{u}", f"ttl_5m_optimistic_{u}", f"ttl_5m_pessimistic_{u}", "best"]
               + ([] if cw is None else ["left_out_requests"]))
    for key, r in sorted(rows.items(), key=lambda kv: -kv[1].actual):
        w.writerow([*key, r.requests] + [r.buckets.get(b, 0) for b in blabels]
                   + [f"{r.actual:.4f}", f"{r.cf_1h:.4f}", f"{r.cf_5m_hi:.4f}", f"{r.cf_5m_lo:.4f}", verdict(r)]
                   + ([] if cw is None else [r.unpriced]))


def main(argv: list[str] | None = None, runner: usage_collect.Runner = usage_collect.run_process) -> int:
    prog = "cache_ttl_model.py"
    ap = argparse.ArgumentParser(prog=prog, description=__doc__.split("\n\n")[0])
    ap.add_argument("--by", default="agent",
                    help="comma-separated grouping: agent,model; host with --hosts or --records. "
                         "Default: agent")
    ap.add_argument("--root", action="append", type=Path,
                    help="projects dir to scan (repeatable; default ~/.claude/projects)")
    ap.add_argument("--since", type=parse_date, help="only requests starting at or after this ISO date/time")
    ap.add_argument("--until", type=parse_date, help="only requests starting before this ISO date/time")
    ap.add_argument("--project", help="project dir name contains this")
    ap.add_argument("--causes", type=int, default=5, metavar="N",
                    help="show the top N gap triggers per agent (0 to hide). Default: 5")
    ap.add_argument("--csv", action="store_true", help="write the per-group table as CSV")
    ap.add_argument("--cost-model", nargs="?", type=Path, const=default_path(), metavar="FILE",
                    help="cost in quota by this cost model instead of list price "
                         f"(default file {default_path()})")
    ap.add_argument("--window", metavar="KEY",
                    help=f"--cost-model only: the cost model's quota window (default {DEFAULT_WINDOW})")
    usage_records.add_arguments(ap)
    args = ap.parse_args(argv)
    usage_records.check_arguments(ap, args)
    multi = usage_records.from_hosts(args)
    args.by = [d.strip() for d in args.by.split(",") if d.strip()]
    dims = ("host", "agent", "model") if multi else ("agent", "model")
    bad = [d for d in args.by if d not in dims]
    if bad:
        ap.error(f"--by {','.join(bad)}: choose from {', '.join(dims)}")
    if args.window is not None and args.cost_model is None:
        ap.error("--window needs --cost-model")
    cw = None
    if args.cost_model is not None:
        try:
            cw = load(args.cost_model, args.window or DEFAULT_WINDOW)
        except CostModelError as e:
            print(f"{prog}: {e}", file=sys.stderr)
            return 1
    try:
        with usage_records.open_input(args, args.since, args.until, prog, runner) as records:
            rows, causes, stats = run(args, cw, records)
    except usage_collect.UsageError as e:
        print(f"{prog}: {e}", file=sys.stderr)
        return 2
    except usage_records.RecordsError as e:
        print(f"{prog}: {e}", file=sys.stderr)
        return 1
    if args.csv:
        write_csv(rows, args.by, cw)
        if cw is not None:
            print_cost_model_notes(stats)
    else:
        print_tables(rows, causes, stats, args.by, args.causes, cw, multi)
    return 0


if __name__ == "__main__":
    sys.exit(main())
