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

Cost. Costs are API list prices from agent_usage.py: for a subscription
they are a proxy for quota share, not a bill. With `--cost-model [FILE]`
(default the `cost-model.json` quota_fit.py writes) the report also shows
the same comparison in quota, in percent of a seat's quota for one window
(`--window`, default seven_day), by the fitted cost model, under a caption
naming it: a second table after the list-price one, with the same rows in
the same order, a `1h saved %` column in the causes table, and six more
CSV columns. Quota compares a request only when its model has a coefficient
for 5-minute writes, 1-hour writes and reads, the categories the
counterfactual moves tokens between; other requests are in the list-price
figures only, their row's quota verdict is marked `*` and stderr lists
them by model; `--by agent,model` gives rows on which both measures cover
the same requests. Rows are ordered by list price in every run. Tokens in a
category with no coefficient (input, output) are the same under every TTL
and are in no quota figure; stderr lists them. The timing rules and the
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
class Costs:
    """One measure's sums for a group: as logged and under each TTL."""
    actual: float = 0.0
    cf_5m_lo: float = 0.0  # pessimistic 5-minute: hit up to CUT_5M_LO
    cf_5m_hi: float = 0.0  # optimistic 5-minute: hit up to CUT_5M_HI
    cf_1h: float = 0.0
    left_out: int = 0  # the group's requests this measure cannot cost

    def add(self, other: Costs | None) -> None:
        """Adds `other`'s sums, or counts one request left out when None."""
        if other is None:
            self.left_out += 1
            return
        self.actual += other.actual
        self.cf_5m_lo += other.cf_5m_lo
        self.cf_5m_hi += other.cf_5m_hi
        self.cf_1h += other.cf_1h
        self.left_out += other.left_out


@dataclass
class Row:
    requests: int = 0
    buckets: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    usd: Costs = field(default_factory=Costs)  # list price
    quota: Costs = field(default_factory=Costs)  # by the cost model; zeros without one


@dataclass
class Cause:
    n: int = 0
    gaps: list[float] = field(default_factory=list)
    # 5-minute (pessimistic) cost minus 1-hour cost, at list price and in quota
    saved_usd: float = 0.0
    saved_quota: float = 0.0
    quota_left_out: int = 0  # gaps on requests the cost model cannot compare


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


def priced(price, model: str, usages: dict[str, dict]) -> Costs | None:
    """One request's Costs, each usage costed by `price` into the field it is
    keyed by, or None when `price` cannot cost the model."""
    figures = {f: price(model, u) for f, u in usages.items()}
    return None if None in figures.values() else Costs(**figures)


def run(args, cw: CostWindow | None = None,
        records: usage_records.Input | None = None) -> tuple[dict, dict, dict]:
    """Rows, causes and stats, from the session files under args.root or,
    given `records`, from those usage records. Every row has list-price
    sums; given `cw`, quota sums as well. A cause entry is made of the gaps
    on requests list price costs. stats["left_out"] counts, by model, the
    requests the cost model cannot compare; stats["uncosted_tokens"] counts,
    by (model, category), the tokens of compared requests that it does not
    cost. Both are empty without `cw`."""
    rows: dict[tuple[str, ...], Row] = defaultdict(Row)
    causes: dict[tuple[str, str], Cause] = defaultdict(Cause)
    left_out: dict[str, int] = defaultdict(int)
    uncosted_tokens: dict[tuple[str, str], int] = defaultdict(int)
    stats = {"unanswered": 0, "files": 0, "left_out": left_out, "uncosted_tokens": uncosted_tokens}
    by_quota = None if cw is None else quota_cost(cw)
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
        usages = {"actual": req.usage,
                  "cf_5m_lo": counterfactual(req, prev, s, CUT_5M_LO, "5m"),
                  "cf_5m_hi": counterfactual(req, prev, s, CUT_5M_HI, "5m"),
                  "cf_1h": counterfactual(req, prev, s, CUT_1H, "1h")}
        usd = priced(request_cost, req.model, usages)
        quota = None if by_quota is None else priced(by_quota, req.model, usages)
        dims = {"host": host, "agent": agent, "model": req.model}
        row = rows[tuple(dims[d] for d in args.by)]
        row.requests += 1
        if prev is None:
            row.buckets["first"] += 1
            gap = None
        else:
            gap = (req.start - prev.start).total_seconds()
            row.buckets[bucket_of(gap)] += 1
        row.usd.add(usd)
        if cw is not None:
            row.quota.add(quota)
            if quota is None:
                left_out[req.model] += 1
            else:
                for category, n in cw.cost(req.model, category_tokens(req))[1].items():
                    uncosted_tokens[(req.model, category)] += n
        if usd is not None and gap is not None and CUT_5M_LO < gap <= CUT_1H:
            c = causes[(agent, req.trigger)]
            c.n += 1
            c.gaps.append(gap)
            c.saved_usd += usd.cf_5m_lo - usd.cf_1h
            if cw is not None:
                if quota is None:
                    c.quota_left_out += 1
                else:
                    c.saved_quota += quota.cf_5m_lo - quota.cf_1h
    stats["left_out"] = dict(left_out)
    stats["uncosted_tokens"] = dict(uncosted_tokens)
    return rows, causes, stats


def verdict(requests: int, costs: Costs) -> str:
    """Which TTL one measure's sums favour; `-` when it costs none of the
    group's requests."""
    if costs.left_out == requests:
        return "-"
    if costs.cf_1h < costs.cf_5m_hi:
        return "1h"
    if costs.cf_1h > costs.cf_5m_lo:
        return "5m"
    return "unclear"


def fmt_pct(x: float, base: float) -> str:
    return f"{x / base:+.0%}" if base else "-"


QUOTA_INTRO = ("The same costs in quota, for the requests the cost model can compare; * marks a row "
               "with requests it cannot (--by agent,model keeps them apart).")


def cost_header(u: str) -> str:
    return f"{'actual ' + u:>9} {'1h ' + u:>9} {'5m ' + u + ' (range)':>19} {'5m vs 1h':>13}  best"


def cost_columns(c: Costs, requests: int, d: int, mark: bool) -> str:
    """One measure's figures for a row with `d` decimals; with `mark`, a row
    with requests the measure leaves out is marked `*` after its verdict."""
    rng = f"{c.cf_5m_hi:.{d}f}-{c.cf_5m_lo:.{d}f}"
    delta = f"{fmt_pct(c.cf_5m_hi - c.cf_1h, c.cf_1h)}..{fmt_pct(c.cf_5m_lo - c.cf_1h, c.cf_1h)}"
    star = "*" if mark and c.left_out else ""
    return (f"{c.actual:>9.{d}f} {c.cf_1h:>9.{d}f} {rng:>19} {delta:>13}  "
            f"{verdict(requests, c)}{star}")


def line(name: str, r: Row, w: int, blabels: list[str]) -> str:
    """One row of the list-price table: requests, gap buckets, dollars."""
    return (f"{name:<{w}}  {r.requests:>6} " + " ".join(f"{r.buckets.get(b, 0):>6}" for b in blabels)
            + "  " + cost_columns(r.usd, r.requests, 2, False))


def quota_line(name: str, r: Row, w: int) -> str:
    """One row of the quota table."""
    return f"{name:<{w}}  " + cost_columns(r.quota, r.requests, 3, True)


def print_tables(rows, causes, stats, by: list[str], n_causes: int, cw: CostWindow | None = None,
                 from_records: bool = False) -> None:
    """The tables to stdout, the closing notes to stderr: the list-price
    table, then with `cw` the quota table on the same rows in the same
    order, then the causes. `from_records`: stats' file and unanswered
    totals are the hosts' whole extractions."""
    order = sorted(rows.items(), key=lambda kv: -kv[1].usd.actual)
    label = " / ".join(by)
    w = max([len(" / ".join(k)) for k in rows] + [len(label), 5])
    blabels = ["first"] + [b for b, _ in BUCKETS]
    hdr = (f"{label:<{w}}  {'reqs':>6} " + " ".join(f"{b:>6}" for b in blabels)
           + "  " + cost_header("$"))
    print("Requests by start-to-start gap; cost actual and under each TTL for every request.\n")
    print(hdr)
    print("-" * len(hdr))
    tot = Row()
    for key, r in order:
        tot.requests += r.requests
        for b in blabels:
            tot.buckets[b] += r.buckets.get(b, 0)
        tot.usd.add(r.usd)
        tot.quota.add(r.quota)
        print(line(" / ".join(key), r, w, blabels))
    print("-" * len(hdr))
    print(line("TOTAL", tot, w, blabels))

    if cw is not None:
        print("\n" + cw.caption())
        print(QUOTA_INTRO + "\n")
        qhdr = f"{label:<{w}}  " + cost_header("%")
        print(qhdr)
        print("-" * len(qhdr))
        for key, r in order:
            print(quota_line(" / ".join(key), r, w))
        print("-" * len(qhdr))
        print(quota_line("TOTAL", tot, w))

    if n_causes:
        print(f"\nWhat ended the 5-60 minute gaps (where the TTL decides hit or miss), "
              f"top {n_causes} per agent by what 1h saved:\n")
        by_agent: dict[str, list[tuple[str, Cause]]] = defaultdict(list)
        for (agent, trig), c in causes.items():
            by_agent[agent].append((trig, c))
        aw = max([len(a) for a in by_agent] + [5])
        tw = max([len(t) for (_, t) in causes] + [7])
        h2 = f"{'agent':<{aw}}  {'trigger':<{tw}}  {'gaps':>6} {'median':>7}  {'1h saved $':>10}"
        if cw is not None:
            h2 += f"  {'1h saved %':>10}"
        print(h2)
        print("-" * len(h2))
        agents = sorted(by_agent, key=lambda a: -sum(c.saved_usd for _, c in by_agent[a]))
        for agent in agents:
            for trig, c in sorted(by_agent[agent], key=lambda tc: -tc[1].saved_usd)[:n_causes]:
                cells = f"{agent:<{aw}}  {trig:<{tw}}  {c.n:>6} {median(c.gaps) / 60:>6.1f}m  {c.saved_usd:>10.2f}"
                if cw is not None:
                    cells += f"  {c.saved_quota:>10.3f}" + ("*" if c.quota_left_out else "")
                print(cells)

    files = (f"{stats['files']} log files in the hosts' extraction (all projects). "
             f"{stats['unanswered']} requests there logged no response" if from_records
             else f"{stats['files']} log files. {stats['unanswered']} requests logged no response")
    print(f"\n{files} (failed or interrupted) and are left out; each still refreshed the cache, "
          "so some gaps read long.", file=sys.stderr)
    if tot.usd.left_out:
        print(f"{tot.usd.left_out} requests on unpriced models are counted in reqs but not in cost.",
              file=sys.stderr)
    if cw is not None:
        print_cost_model_notes(stats)


def print_cost_model_notes(stats) -> None:
    """To stderr: the requests the cost model cannot compare by model and the
    tokens no quota figure includes by model and category."""
    left_out = stats["left_out"]
    if left_out:
        print(f"{sum(left_out.values())} requests on models the cost model cannot compare "
              "(no coefficient for 5-minute writes, 1-hour writes or reads) are counted in reqs "
              "but not in the quota figures: " + ", ".join(f"{m} ({n})" for m, n in sorted(left_out.items())),
              file=sys.stderr)
    uncosted = stats["uncosted_tokens"]
    if uncosted:
        print("tokens in categories the cost model does not cost are in no quota figure and are the same "
              "under every TTL: " + ", ".join(f"{m} {c} {fmt_tokens(n)}" for (m, c), n in sorted(uncosted.items())),
              file=sys.stderr)


def csv_costs(c: Costs, requests: int) -> list:
    return [f"{c.actual:.4f}", f"{c.cf_1h:.4f}", f"{c.cf_5m_hi:.4f}", f"{c.cf_5m_lo:.4f}", verdict(requests, c)]


def write_csv(rows, by: list[str], cw: CostWindow | None = None) -> None:
    """The per-group table as CSV: list price, then with `cw` quota and the
    requests it leaves out."""
    w = csv.writer(sys.stdout)
    blabels = ["first"] + [b for b, _ in BUCKETS]
    if cw is not None:
        print(cw.caption(), file=sys.stderr)
    w.writerow(by + ["requests"] + [f"gap_{b}" for b in blabels]
               + ["actual_usd", "ttl_1h_usd", "ttl_5m_optimistic_usd", "ttl_5m_pessimistic_usd", "best"]
               + ([] if cw is None else ["actual_percent", "ttl_1h_percent", "ttl_5m_optimistic_percent",
                                         "ttl_5m_pessimistic_percent", "best_percent", "left_out_requests"]))
    for key, r in sorted(rows.items(), key=lambda kv: -kv[1].usd.actual):
        w.writerow([*key, r.requests] + [r.buckets.get(b, 0) for b in blabels] + csv_costs(r.usd, r.requests)
                   + ([] if cw is None else csv_costs(r.quota, r.requests) + [r.quota.left_out]))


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
                    help="also cost in quota by this cost model, beside list price "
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
