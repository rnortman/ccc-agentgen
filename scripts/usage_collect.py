#!/usr/bin/env python3
"""Run usage_extract.py on every configured host and gather the records here.

Usage:
  scripts/usage_collect.py [--hosts FILE] [--out DIR] [--since ISO] [--until ISO]
                           [--host LABEL ...]

The hosts file is TOML, by default
`$XDG_CONFIG_HOME/ccc-agentgen/usage-hosts.toml` (else under `~/.config`),
one table per host, its key the host's label:

  [hosts.alpha]                     # no `ssh`: the machine this runs on
  roots = ["~/.claude/projects"]
  ccc_audit = "~/.local/state/ccc/audit"

  [hosts.gamma]
  ssh = "svc@gamma"                 # anything `ssh` accepts as a destination
  roots = ["~/.brenn-homes/app-one/.claude/projects"]
  brenn_bin = "/home/svc/brenn/bin/brenn"
  brenn_db = "/var/lib/brenn/brenn.db"
  python = "python3"                # optional, ssh hosts only; the default

`roots` is required; `brenn_bin` and `brenn_db` go together. Paths are
expanded on the host they name.

Each host gets the extractor and `session_log.py`, bundled into one program
on stdin: `python -I -B -` locally, through `ssh -o BatchMode=yes` remotely.
Nothing is written on a remote host. The records land in `--out` (default
`$XDG_STATE_HOME/ccc-agentgen/usage-records`, else under `~/.local/state`):
`<label>.jsonl` with `"host"` added to every record, replaced whole on a
host's success and left as it was on its failure, and `manifest.json` with
each host's last successful collection and counts.

Exit 0 when every host succeeded, 1 when any failed, 2 on a usage or
hosts-file error. Standard library only; Python 3.11 or newer.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from session_log import format_ts, parse_when  # noqa: E402
from usage_extract import FORMAT  # noqa: E402

LABEL_RE = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]*")
HOST_KEYS = {"ssh", "roots", "ccc_audit", "brenn_bin", "brenn_db", "python"}
# ServerAlive*: a connection that stops answering fails the host within a
# minute instead of blocking the run until TCP gives up.
SSH_OPTS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=15",
            "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4"]


class UsageError(Exception):
    """A bad command line or hosts file; nothing has run."""


@dataclass
class Host:
    label: str
    roots: list[str]
    ssh: str | None = None
    ccc_audit: str | None = None
    brenn_bin: str | None = None
    brenn_db: str | None = None
    python: str = "python3"


def _xdg(var: str, fallback: str) -> Path:
    base = os.environ.get(var)
    return Path(base) if base else Path.home() / fallback


def default_hosts_file() -> Path:
    return _xdg("XDG_CONFIG_HOME", ".config") / "ccc-agentgen" / "usage-hosts.toml"


def default_out_dir() -> Path:
    return _xdg("XDG_STATE_HOME", ".local/state") / "ccc-agentgen" / "usage-records"


def load_hosts(path: Path) -> list[Host]:
    """The hosts of the file, in its order."""
    try:
        data = tomllib.loads(path.read_text())
    except FileNotFoundError:
        raise UsageError(f"hosts file not found: {path}") from None
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        raise UsageError(f"cannot read hosts file {path}: {e}") from None
    extra = set(data) - {"hosts"}
    if extra:
        raise UsageError(f"{path}: unknown key {sorted(extra)[0]!r}")
    tables = data.get("hosts")
    if not isinstance(tables, dict) or not tables:
        raise UsageError(f"{path}: no [hosts.<label>] tables")
    hosts = []
    for label, t in tables.items():
        where = f"{path}: hosts.{label}"
        if not LABEL_RE.fullmatch(label):
            raise UsageError(f"{where}: a label is letters, digits, '.', '_' and '-', not starting with '.'")
        if not isinstance(t, dict):
            raise UsageError(f"{where}: not a table")
        extra = set(t) - HOST_KEYS
        if extra:
            raise UsageError(f"{where}: unknown key {sorted(extra)[0]!r}")
        for key in HOST_KEYS - {"roots"}:
            if key in t and (not isinstance(t[key], str) or not t[key]):
                raise UsageError(f"{where}: {key} must be a non-empty string")
        roots = t.get("roots")
        if (not isinstance(roots, list) or not roots
                or not all(isinstance(r, str) and r for r in roots)):
            raise UsageError(f"{where}: roots must be a non-empty list of paths")
        if ("brenn_bin" in t) != ("brenn_db" in t):
            raise UsageError(f"{where}: brenn_bin and brenn_db go together")
        if "python" in t and "ssh" not in t:
            raise UsageError(f"{where}: python applies only to an ssh host")
        hosts.append(Host(label=label, **t))
    return hosts


def extractor_args(host: Host, since: datetime | None, until: datetime | None) -> list[str]:
    args = []
    for root in host.roots:
        args += ["--root", root]
    if host.ccc_audit:
        args += ["--ccc-audit", host.ccc_audit]
    if host.brenn_bin:
        args += ["--brenn-bin", host.brenn_bin, "--brenn-db", host.brenn_db]
    if since is not None:
        args += ["--since", format_ts(since)]
    if until is not None:
        args += ["--until", format_ts(until)]
    return args


def host_argv(host: Host, since: datetime | None, until: datetime | None) -> list[str]:
    """The command that runs the bundle for `host`, reading it on stdin."""
    args = extractor_args(host, since, until)
    if host.ssh is None:
        return [sys.executable, "-I", "-B", "-", *args]
    command = " ".join(shlex.quote(w) for w in [host.python, "-I", "-B", "-", *args])
    return ["ssh", *SSH_OPTS, host.ssh, command]


BOOTSTRAP = '''\
import sys
if sys.version_info < (3, 11):
    sys.stderr.write("usage_extract.py: Python 3.11 or newer is required, this is %d.%d\\n"
                     % sys.version_info[:2])
    sys.exit(1)
import types
_bundle_mod = types.ModuleType("session_log")
_bundle_mod.__file__ = "session_log.py"
sys.modules["session_log"] = _bundle_mod
exec(compile({session_log!r}, "session_log.py", "exec"), _bundle_mod.__dict__)
del _bundle_mod, types
__file__ = "usage_extract.py"
exec(compile({usage_extract!r}, "usage_extract.py", "exec"), globals())
'''


def build_bundle(scripts: Path = HERE) -> bytes:
    """One program: installs `session_log` as a module, then runs the extractor as main."""
    return BOOTSTRAP.format(
        session_log=(scripts / "session_log.py").read_text(),
        usage_extract=(scripts / "usage_extract.py").read_text(),
    ).encode()


Runner = Callable[[list[str], bytes, Path, Callable[[str], None]], int]


def run_process(argv: list[str], bundle: bytes, stdout_path: Path,
                relay: Callable[[str], None]) -> int:
    """Run `argv` with `bundle` on stdin, stdout to `stdout_path`, each stderr line to `relay`."""
    with stdout_path.open("wb") as out:
        try:
            proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=out, stderr=subprocess.PIPE)
        except OSError as e:
            relay(f"cannot run {argv[0]}: {e.strerror or e}")
            return 127

        def feed() -> None:
            try:
                proc.stdin.write(bundle)
                proc.stdin.close()
            except OSError:
                pass

        writer = threading.Thread(target=feed, daemon=True)
        writer.start()
        for raw in proc.stderr:
            relay(raw.decode(errors="replace").rstrip("\n"))
        writer.join()
        return proc.wait()


class StreamError(Exception):
    """A host's stream is not a complete extraction of this record format."""


def write_atomic(path: Path, write: Callable) -> None:
    """Write through a temporary file in `path`'s directory and rename it over `path`."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            write(fh)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _with_host(raw: bytes, label: str) -> str:
    try:
        rec = json.loads(raw)
    except ValueError:
        raise StreamError("a record line is not JSON") from None
    if not isinstance(rec, dict):
        raise StreamError("a record is not a JSON object")
    rec["host"] = label
    return json.dumps(rec, separators=(",", ":")) + "\n"


def _trailer(raw: bytes | None) -> dict:
    try:
        d = json.loads(raw) if raw is not None else None
    except ValueError:
        d = None
    if not (isinstance(d, dict) and d.get("kind") == "end"):
        raise StreamError("the stream has no trailer")
    if d.get("format") != FORMAT:
        raise StreamError(f"the stream's trailer is format {d.get('format')!r}, expected {FORMAT}")
    return d


def stamp(partial: Path, final: Path, label: str) -> dict:
    """Copy every record of `partial` to `final`, each with `host`, and return the trailer.

    The last non-blank line must be a trailer of this record format and is
    not copied. Any fault raises StreamError and leaves `final` as it was.
    """
    trailer: dict = {}

    def write(out) -> None:
        last = None
        with partial.open("rb") as src:
            for raw in src:
                if not raw.strip():
                    continue
                if last is not None:
                    out.write(_with_host(last, label))
                last = raw
        trailer.update(_trailer(last))

    write_atomic(final, write)
    return trailer


def manifest_problem(m, path: Path, *, reader: bool) -> str | None:
    """Why `m`, parsed from the manifest at `path`, is not a format FORMAT manifest with a
    `hosts` object; None when it is. `reader` words the other-format message for a script
    that reads records rather than this collector."""
    f = m.get("format") if isinstance(m, dict) else None
    if isinstance(f, int) and not isinstance(f, bool) and f != FORMAT:
        if reader:
            return (f"{path} is format {f}; this reader reads format {FORMAT}: "
                    f"remove {path.parent} and collect again with usage_collect.py")
        return (f"{path} is format {f}; this collector writes format {FORMAT}: "
                f"remove {path.parent} and collect again")
    if not (f == FORMAT and isinstance(m.get("hosts"), dict)):
        return f"{path} is not a format {FORMAT} manifest"
    return None


def read_manifest(path: Path) -> dict:
    if not path.exists():
        return {"format": FORMAT, "hosts": {}}
    try:
        m = json.loads(path.read_text())
    except (OSError, ValueError) as e:
        raise UsageError(f"cannot read manifest {path}: {e}") from None
    if (problem := manifest_problem(m, path, reader=False)) is not None:
        raise UsageError(problem)
    return m


def collect_host(host: Host, out: Path, bundle: bytes, since: datetime | None,
                 until: datetime | None, runner: Runner) -> dict | None:
    """Run one host; on success its records are in `<out>/<label>.jsonl` and its trailer returned."""
    partial = out / f"{host.label}.jsonl.partial"

    def relay(line: str) -> None:
        sys.stderr.write(f"[{host.label}] {line}\n")

    try:
        code = runner(host_argv(host, since, until), bundle, partial, relay)
        if code != 0:
            relay(f"failed: exit {code}")
            return None
        try:
            return stamp(partial, out / f"{host.label}.jsonl", host.label)
        except StreamError as e:
            relay(f"failed: {e}")
            return None
    finally:
        partial.unlink(missing_ok=True)


def collect(hosts: list[Host], out: Path, since: datetime | None, until: datetime | None,
            runner: Runner = run_process, bundle: bytes | None = None) -> list[str]:
    """Run every host in order; the labels of the hosts that failed."""
    out.mkdir(parents=True, exist_ok=True)
    manifest_path = out / "manifest.json"
    manifest = read_manifest(manifest_path)
    bundle = build_bundle() if bundle is None else bundle
    failed = []
    # TODO(efficiency-hosts-collected-sequentially): hosts run one after another.
    for host in hosts:
        began = time.monotonic()
        trailer = collect_host(host, out, bundle, since, until, runner)
        took = time.monotonic() - began
        if trailer is None:
            failed.append(host.label)
            continue
        counts = {k: v for k, v in trailer.items() if k not in ("kind", "format")}
        manifest["hosts"][host.label] = {
            "collected": format_ts(datetime.now(timezone.utc)), "since": format_ts(since),
            "until": format_ts(until), "counts": counts,
        }
        write_atomic(manifest_path, lambda fh: json.dump(manifest, fh, indent=2, sort_keys=True))
        runs = counts.get("runs")
        runs_part = f", {runs} runs" if isinstance(runs, int) else ""
        sys.stderr.write(f"[{host.label}] {counts.get('calls')} calls, {counts.get('spans')} spans"
                         f"{runs_part}, {counts.get('files')} files, {took:.1f}s\n")
    return failed


def main(argv: list[str] | None = None, runner: Runner = run_process) -> int:
    ap = argparse.ArgumentParser(prog="usage_collect.py", description=__doc__.split("\n")[0])
    ap.add_argument("--hosts", type=Path, help="hosts file (TOML)")
    ap.add_argument("--out", type=Path, help="directory of the gathered records")
    ap.add_argument("--since", type=parse_when, help="first time included (ISO)")
    ap.add_argument("--until", type=parse_when, help="first time excluded (ISO)")
    ap.add_argument("--host", action="append", metavar="LABEL", help="run only this host; repeatable")
    args = ap.parse_args(argv)
    try:
        hosts = load_hosts(args.hosts or default_hosts_file())
        if args.host:
            known = {h.label for h in hosts}
            unknown = [h for h in args.host if h not in known]
            if unknown:
                raise UsageError(f"no such host in the hosts file: {', '.join(unknown)}")
            hosts = [h for h in hosts if h.label in set(args.host)]
        out = args.out or default_out_dir()
        read_manifest(out / "manifest.json")
    except UsageError as e:
        sys.stderr.write(f"usage_collect.py: {e}\n")
        return 2
    failed = collect(hosts, out, args.since, args.until, runner)
    if failed:
        sys.stderr.write(f"usage_collect.py: failed: {', '.join(failed)}\n")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
