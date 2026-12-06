"""Usage records as input for agent_usage.py and cache_ttl_model.py.

Two ways in, chosen on the command line:

- `--hosts [FILE]`: run usage_collect.py's collector on the hosts of FILE
  (default the collector's hosts file) into a temporary directory, report
  from what came back, and remove the directory. The gathered set
  usage_collect.py keeps is not touched. Any host failing fails the report.
- `--records [DIR]`: report from records usage_collect.py gathered earlier
  (default its out directory). Nothing is contacted. One line per host on
  stderr says what the records cover, and a warning says when the report's
  window reaches outside it.

`--host LABEL` (repeatable) narrows either to those hosts. Both print, on
stderr, the extractor's counts of what the records leave out.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Iterator

sys.path.insert(0, str(Path(__file__).resolve().parent))
import usage_collect  # noqa: E402
from usage_extract import is_cost  # noqa: E402
from session_log import TOKEN_FIELDS, Request, format_ts, parse_utc, request_from_json  # noqa: E402


class RecordsError(Exception):
    """A records directory that cannot be used."""


class PullFailed(RecordsError):
    """A host of a pull failed."""


@dataclass
class HostInfo:
    label: str
    collected: datetime
    since: datetime | None
    until: datetime | None
    counts: dict = field(default_factory=dict)

    def count(self, *path: str) -> int:
        """The extraction count at this key path in `counts`; 0 where it is missing or not an integer."""
        v = self.counts
        for k in path:
            v = v.get(k) if isinstance(v, dict) else None
        return v if isinstance(v, int) and not isinstance(v, bool) else 0


def _time(value, what: str, path: Path, nullable: bool) -> datetime | None:
    if value is None and nullable:
        return None
    t = parse_utc(value) if isinstance(value, str) else None
    if t is None:
        raise RecordsError(f"{path}: {what} is not a time: {value!r}")
    return t


def read_manifest(records: Path) -> dict[str, HostInfo]:
    """The hosts of `records/manifest.json`, in the file's order."""
    path = records / "manifest.json"
    if not path.is_file():
        raise RecordsError(f"no manifest: {path}")
    try:
        m = json.loads(path.read_text())
    except (OSError, UnicodeDecodeError, ValueError) as e:
        raise RecordsError(f"cannot read manifest {path}: {e}") from None
    if (problem := usage_collect.manifest_problem(m, path, reader=True)) is not None:
        raise RecordsError(problem)
    if not m["hosts"]:
        raise RecordsError(f"{path}: no host")
    hosts = {}
    for label, h in m["hosts"].items():
        if not isinstance(h, dict):
            raise RecordsError(f"{path}: host {label!r} is not an object")
        counts = h.get("counts")
        hosts[label] = HostInfo(
            label=label,
            collected=_time(h.get("collected"), f"{label}: collected", path, nullable=False),
            since=_time(h.get("since"), f"{label}: since", path, nullable=True),
            until=_time(h.get("until"), f"{label}: until", path, nullable=True),
            counts=counts if isinstance(counts, dict) else {},
        )
    return hosts


@dataclass
class Call:
    host: str
    session: str
    project: str
    agent: str
    subagent: bool
    request: Request


def _check_tokens(d: dict, where: str) -> None:
    """RecordsError at `where` unless each of `d`'s TOKEN_FIELDS is a non-negative integer."""
    for key in TOKEN_FIELDS:
        v = d.get(key)
        if not isinstance(v, int) or isinstance(v, bool) or v < 0:
            raise RecordsError(f"{where}{key} is not a non-negative integer")


def _call(rec: dict, label: str, where: str) -> Call:
    for key in ("session", "project", "agent", "model", "message_id"):
        if not isinstance(rec.get(key), str):
            raise RecordsError(f"{where}: {key} is not a string")
    if parse_utc(rec.get("ts")) is None:
        raise RecordsError(f"{where}: ts is not a time")
    _check_tokens(rec, f"{where}: ")
    try:
        req = request_from_json(rec)
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        raise RecordsError(f"{where}: not a call record: {type(e).__name__}: {e}") from None
    return Call(host=label, session=rec["session"], project=rec["project"], agent=rec["agent"],
                subagent=rec.get("subagent") is True, request=req)


@dataclass
class RunUsage:
    """One LLM model's share of a run."""

    model: str
    input: int
    cache_write_5m: int
    cache_write_1h: int
    cache_read: int
    output: int
    cost_usd: float | None


@dataclass
class Run:
    """One finished ccc run; `host` is None for this machine's audit log."""

    host: str | None
    inv: str
    ts: datetime
    session: str
    agent: str
    variant: str
    profile: str | None
    harness: str
    cwd: str | None
    usage: list[RunUsage]


def run_from_record(rec: dict, host: str | None, where: str) -> Run:
    """A run record as a Run; RecordsError naming `where` when it is not well formed."""
    for key in ("inv", "session", "agent", "variant", "harness"):
        if not isinstance(rec.get(key), str):
            raise RecordsError(f"{where}: {key} is not a string")
    for key in ("profile", "cwd"):
        if rec.get(key) is not None and not isinstance(rec[key], str):
            raise RecordsError(f"{where}: {key} is not a string or null")
    ts = parse_utc(rec["ts"]) if isinstance(rec.get("ts"), str) else None
    if ts is None:
        raise RecordsError(f"{where}: ts is not a time")
    entries = rec.get("usage")
    if not isinstance(entries, list):
        raise RecordsError(f"{where}: usage is not a list")
    usage = []
    for i, u in enumerate(entries):
        if not isinstance(u, dict) or not isinstance(u.get("model"), str):
            raise RecordsError(f"{where}: usage[{i}] has no model")
        _check_tokens(u, f"{where}: usage[{i}].")
        cost = u.get("cost_usd")
        if cost is not None and not is_cost(cost):
            raise RecordsError(f"{where}: usage[{i}].cost_usd is not a finite number or null")
        usage.append(RunUsage(u["model"], *(u[k] for k in TOKEN_FIELDS), cost))
    return Run(host=host, inv=rec["inv"], ts=ts, session=rec["session"], agent=rec["agent"],
               variant=rec["variant"], profile=rec.get("profile"), harness=rec["harness"],
               cwd=rec.get("cwd"), usage=usage)


def _iter_records(records: Path, labels: list[str], kind: str) -> Iterator[tuple[str, str, dict]]:
    """(label, file:line, record) of each record of `kind`, hosts in the given order, lines in
    file order; any record not of a known kind raises."""
    for label in labels:
        path = records / f"{label}.jsonl"
        try:
            fh = path.open("rb")
        except FileNotFoundError:
            raise RecordsError(f"no records file for host {label}: {path}") from None
        except OSError as e:
            raise RecordsError(f"cannot read {path}: {e.strerror or e}") from None
        with fh:
            for n, raw in enumerate(fh, 1):
                if not raw.strip():
                    continue
                where = f"{path}:{n}"
                try:
                    rec = json.loads(raw)
                except ValueError:
                    rec = None
                if not isinstance(rec, dict):
                    raise RecordsError(f"{where}: not a JSON object")
                got = rec.get("kind")
                if got not in ("call", "span", "run"):
                    raise RecordsError(f"{where}: unknown record kind {got!r}")
                if got == kind:
                    yield label, where, rec


def iter_calls(records: Path, labels: list[str]) -> Iterator[Call]:
    """The call records of each host's file, hosts in the given order, lines in file order."""
    for label, where, rec in _iter_records(records, labels, "call"):
        yield _call(rec, label, where)


def iter_runs(records: Path, labels: list[str]) -> Iterator[Run]:
    """The run records of each host's file, hosts in the given order, lines in file order."""
    for label, where, rec in _iter_records(records, labels, "run"):
        yield run_from_record(rec, label, where)


def add_arguments(ap: argparse.ArgumentParser) -> None:
    hosts_file, out_dir = usage_collect.default_hosts_file(), usage_collect.default_out_dir()
    ap.add_argument("--hosts", nargs="?", type=Path, const=hosts_file, metavar="FILE",
                    help="pull: run usage_collect.py's collector on the hosts of this file into a "
                         f"temporary directory and report from it (default file {hosts_file})")
    ap.add_argument("--records", nargs="?", type=Path, const=out_dir, metavar="DIR",
                    help="report from records usage_collect.py gathered earlier "
                         f"(default dir {out_dir})")
    ap.add_argument("--host", action="append", metavar="LABEL",
                    help="--hosts or --records only: only this host; repeatable")


def from_hosts(args: argparse.Namespace) -> bool:
    """Whether the input is usage records, by --hosts or --records."""
    return args.hosts is not None or args.records is not None


def check_arguments(ap: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """The usage errors of the three options."""
    if args.hosts is not None and args.records is not None:
        ap.error("--hosts and --records are two inputs: give one")
    if args.root and from_hosts(args):
        ap.error("--root reads this machine's logs: not available with --hosts or --records")
    if args.host and not from_hosts(args):
        ap.error("--host needs --hosts or --records")
    if "host" in (d.strip() for d in args.by.split(",")) and not from_hosts(args):
        ap.error("--by host needs --hosts or --records")


@dataclass
class Input:
    """The selected hosts, in order, and their calls and runs."""

    dir: Path
    hosts: dict[str, HostInfo]

    def calls(self) -> Iterator[Call]:
        return iter_calls(self.dir, list(self.hosts))

    def runs(self) -> Iterator[Run]:
        return iter_runs(self.dir, list(self.hosts))


def _say(line: str) -> None:
    sys.stderr.write(line + "\n")


def coverage_notes(hosts: dict[str, HostInfo], since: datetime | None, until: datetime | None,
                   prog: str, what: str = "calls") -> None:
    """What each host's records cover, and a warning where the report's window reaches outside it.

    `what` is the kind of record reported on, `calls` or `runs`.
    """
    for h in hosts.values():
        end = h.until or h.collected
        _say(f"[{h.label}] collected {format_ts(h.collected)}, {what} from "
             f"{format_ts(h.since) if h.since else 'the beginning'} to "
             f"{format_ts(h.until) if h.until else 'then'}")
        if h.since is not None and (since is None or since < h.since):
            _say(f"{prog}: warning: [{h.label}] the records start at {format_ts(h.since)}; "
                 "the report's window starts earlier")
        if until is not None and until > end:
            _say(f"{prog}: warning: [{h.label}] the records end at {format_ts(end)}; "
                 "the report's window ends later")


def extraction_notes(hosts: dict[str, HostInfo], prog: str, what: str = "calls") -> None:
    """The extractor's counts of what the selected hosts' records leave out of `what`, `calls`
    or `runs`; for runs, also each host collected without a ccc audit directory."""
    bad = sum(h.count("bad_lines") for h in hosts.values())
    if bad:
        _say(f"{prog}: the hosts' extraction skipped {bad} unparseable lines "
             "(session logs and ccc audit logs)")
    if what == "runs":
        bad_runs = sum(h.count("dropped", "bad_runs") for h in hosts.values())
        if bad_runs:
            _say(f"{prog}: the records leave out {bad_runs} runs whose end record has no usable time or token count")
        for h in hosts.values():
            if "runs" in h.counts and h.counts["runs"] is None:
                _say(f"{prog}: [{h.label}] was collected without a ccc audit directory: no runs")
        return
    dropped = sum(h.count("dropped", "no_ts") + h.count("dropped", "no_id") for h in hosts.values())
    if dropped:
        _say(f"{prog}: the records leave out {dropped} responses with no time or no id; "
             "file input counts them")


def _select(labels: list[str], wanted: list[str] | None) -> list[str]:
    if not wanted:
        return labels
    keep = set(wanted)
    return [label for label in labels if label in keep]


@contextmanager
def open_input(args: argparse.Namespace, since: datetime | None, until: datetime | None, prog: str,
               runner: usage_collect.Runner = usage_collect.run_process, *,
               what: str = "calls") -> Iterator[Input | None]:
    """None without --hosts or --records; else the records, read or pulled.

    `what` is the kind of record the caller reports on, `calls` or `runs`,
    and words the notes on stderr.

    Raises usage_collect.UsageError for a bad hosts file or an unknown
    --host of a pull, before anything runs; RecordsError for records that
    cannot be used, PullFailed when a host of a pull failed.
    """
    if args.records is not None:
        manifest = read_manifest(args.records)
        unknown = [h for h in args.host or [] if h not in manifest]
        if unknown:
            raise RecordsError(f"no such host in {args.records / 'manifest.json'}: {', '.join(unknown)}")
        hosts = {label: manifest[label] for label in _select(sorted(manifest), args.host)}
        coverage_notes(hosts, since, until, prog, what)
        extraction_notes(hosts, prog, what)
        yield Input(args.records, hosts)
        return
    if args.hosts is None:
        yield None
        return
    configured = usage_collect.load_hosts(args.hosts)
    labels = [h.label for h in configured]
    unknown = [h for h in args.host or [] if h not in labels]
    if unknown:
        raise usage_collect.UsageError(f"no such host in the hosts file: {', '.join(unknown)}")
    chosen = _select(labels, args.host)
    selected = [h for h in configured if h.label in chosen]
    with tempfile.TemporaryDirectory(prefix="usage-records-") as tmp:
        out = Path(tmp)
        # The extractor's window is on response time (a run's end time); each script applies
        # its own --until.
        failed = usage_collect.collect(selected, out, since, None, runner)
        if failed:
            raise PullFailed(f"no report: the pull failed on {', '.join(failed)}; "
                             "--host selects the other hosts")
        manifest = read_manifest(out)
        hosts = {label: manifest[label] for label in chosen}
        extraction_notes(hosts, prog, what)
        yield Input(out, hosts)
