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
from session_log import TOKEN_FIELDS, Request, format_ts, parse_utc, request_from_json  # noqa: E402
from usage_extract import FORMAT  # noqa: E402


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
    if not (isinstance(m, dict) and m.get("format") == FORMAT and isinstance(m.get("hosts"), dict)):
        raise RecordsError(f"{path} is not a format {FORMAT} manifest")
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


def _call(rec: dict, label: str, where: str) -> Call:
    for key in ("session", "project", "agent", "model", "message_id"):
        if not isinstance(rec.get(key), str):
            raise RecordsError(f"{where}: {key} is not a string")
    if parse_utc(rec.get("ts")) is None:
        raise RecordsError(f"{where}: ts is not a time")
    for key in TOKEN_FIELDS:
        v = rec.get(key)
        if not isinstance(v, int) or isinstance(v, bool) or v < 0:
            raise RecordsError(f"{where}: {key} is not a non-negative integer")
    try:
        req = request_from_json(rec)
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        raise RecordsError(f"{where}: not a call record: {type(e).__name__}: {e}") from None
    return Call(host=label, session=rec["session"], project=rec["project"], agent=rec["agent"],
                subagent=rec.get("subagent") is True, request=req)


def iter_calls(records: Path, labels: list[str]) -> Iterator[Call]:
    """The call records of each host's file, hosts in the given order, lines in file order."""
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
                kind = rec.get("kind")
                if kind == "span":
                    continue
                if kind != "call":
                    raise RecordsError(f"{where}: unknown record kind {kind!r}")
                yield _call(rec, label, where)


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
    """The selected hosts, in order, and their calls."""

    dir: Path
    hosts: dict[str, HostInfo]

    def calls(self) -> Iterator[Call]:
        return iter_calls(self.dir, list(self.hosts))


def _say(line: str) -> None:
    sys.stderr.write(line + "\n")


def coverage_notes(hosts: dict[str, HostInfo], since: datetime | None, until: datetime | None,
                   prog: str) -> None:
    """What each host's records cover, and a warning where the report's window reaches outside it."""
    for h in hosts.values():
        end = h.until or h.collected
        _say(f"[{h.label}] collected {format_ts(h.collected)}, calls from "
             f"{format_ts(h.since) if h.since else 'the beginning'} to "
             f"{format_ts(h.until) if h.until else 'then'}")
        if h.since is not None and (since is None or since < h.since):
            _say(f"{prog}: warning: [{h.label}] the records start at {format_ts(h.since)}; "
                 "the report's window starts earlier")
        if until is not None and until > end:
            _say(f"{prog}: warning: [{h.label}] the records end at {format_ts(end)}; "
                 "the report's window ends later")


def extraction_notes(hosts: dict[str, HostInfo], prog: str) -> None:
    """The extractor's counts of what the selected hosts' records leave out."""
    bad = sum(h.count("bad_lines") for h in hosts.values())
    dropped = sum(h.count("dropped", "no_ts") + h.count("dropped", "no_id") for h in hosts.values())
    if bad:
        _say(f"{prog}: the hosts' extraction skipped {bad} unparseable lines "
             "(session logs and ccc audit logs)")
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
               runner: usage_collect.Runner = usage_collect.run_process) -> Iterator[Input | None]:
    """None without --hosts or --records; else the records, read or pulled.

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
        coverage_notes(hosts, since, until, prog)
        extraction_notes(hosts, prog)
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
        # The extractor's window is on response time; each script applies its own --until.
        failed = usage_collect.collect(selected, out, since, None, runner)
        if failed:
            raise PullFailed(f"no report: the pull failed on {', '.join(failed)}; "
                             "--host selects the other hosts")
        manifest = read_manifest(out)
        hosts = {label: manifest[label] for label in chosen}
        extraction_notes(hosts, prog)
        yield Input(out, hosts)
