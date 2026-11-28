#!/usr/bin/env python3
"""Pull each finished review-chain cycle's ccc audit records into its working dir.

For every cycle directory (one holding a `request.md`) under the given roots,
finds the ccc invocations that make up the cycle, copies a projection of
their audit records to `<cycle>/retro/runs.jsonl`, prices each run, and
writes a cost timeline to `<cycle>/retro/timeline.md`.

Which invocations are a cycle's:
  - roots: the orchestrator invocations named in `<cycle>/audit-link.txt`;
    without a usable link, every orchestrator invocation whose descendants'
    closing status lines put the most `out=` paths in this directory; and
    every invocation continuing a root's session (`ccc resume`,
    `ccc launch --resume`), across traces;
  - members: the roots and all their descendants.

A cycle is finished when its newest member record is older than
--quiet-hours. Unless --no-agent, each selected cycle then gets one
`cycle-retrospective` run (`ccc run`, agents config from --agents-config or
`<ccc-dir>/configs/cycle-retro/`), which writes `retro/retrospective.md` and
`retro/episodes.jsonl`; the script checks and completes the episode records
and writes `retro/meta.json` last. The script runs no git command;
committing `retro/` is the user's.

`rollup` totals every run of every cycle that has a `retro/meta.json`, each
run counted once with its own cost and joined to the episode that names it,
grouped by run keys (agent, step, model, variant, month) and episode keys
(cause, role, template_ref, trigger, value, cheaper_model); a run in no
episode reads `(unexamined)` under the episode keys.

Usage:
  scripts/cycle_retro.py run ROOT... [--only DIR] [--since DATE] [--limit N]
                             [--redo | --stale] [--quiet-hours H] [--no-agent]
                             [--dry-run] [--audit-dir DIR] [--agents-config FILE]
  scripts/cycle_retro.py rollup ROOT... [--by agent,step,...] [--since DATE] [--csv]
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import agent_usage  # noqa: E402

LINK_FILE = "audit-link.txt"
REQUEST_FILE = "request.md"
RETRO_DIR = "retro"
RUNS_FILE = "runs.jsonl"
TIMELINE_FILE = "timeline.md"
META_FILE = "meta.json"
NARRATIVE_FILE = "retrospective.md"
EPISODES_FILE = "episodes.jsonl"
REJECTED_FILE = "episodes.rejected.jsonl"
PREVIOUS_DIR = "previous"
ROLE = "cycle-retrospective"
RETRO_VARIANT = "cycle-retro"
LINEAGE_VARS = ("CCC_TRACE_ID", "CCC_PARENT_INVOCATION_ID")
USAGE_LIMIT_EXIT = 4
ORCHESTRATOR = "orchestrator"
FAMILIES = ("fable", "opus", "sonnet", "haiku")
PROMPT_CUT = 160

# The closing status line every workflow agent ends its reply with.
STATUS_LINE_RE = re.compile(r"^\[[^\]\s]+\]\s+status=")
STATUS_FIELD_RE = re.compile(r"(\w+)=(\S+)")
# Trailing counter segments of an artifact name: `-r1`, `-a1`, `-k2`, `-3`.
COUNTER_RE = re.compile(r"(?:-[a-z]{0,2}\d+)+$")


def ccc_dir() -> Path:
    """ccc's config dir, by ccc's rule (mirrored in `agentgen.deploy.ccc_config_dir`)."""
    for var, sub in (("XDG_CONFIG_HOME", ""), ("HOME", ".config")):
        value = os.environ.get(var)
        if value:
            if not value.startswith("/"):
                raise Stop(f"{var} must be an absolute path, got '{value}'")
            return Path(value) / sub / "ccc"
    return Path("/.config/ccc")


def now() -> datetime:
    return datetime.now(timezone.utc)


def status_fields(result: str | None) -> dict[str, str]:
    """The key=value fields of the last closing status line in a run's result."""
    if not isinstance(result, str):
        return {}
    for line in reversed(result.strip().splitlines()):
        line = line.strip()
        if STATUS_LINE_RE.match(line):
            return dict(STATUS_FIELD_RE.findall(line))
    return {}


def out_path(result: str | None) -> str | None:
    out = status_fields(result).get("out")
    return None if out in (None, "-") else out


def step_of(out: str | None) -> str | None:
    """The workflow step an `out=` path names: its base name, no extension, no counters."""
    if not out:
        return None
    p = Path(out.rstrip("/"))
    name = p.name if out.endswith("/") or p.is_dir() else p.stem
    stripped = COUNTER_RE.sub("", name)
    return stripped or name or None


def out_dir(out: str) -> Path:
    """The directory an `out=` path puts a run's output in."""
    p = Path(out.rstrip("/"))
    return p if out.endswith("/") or p.is_dir() else p.parent


def agent_label(o: dict) -> str:
    """A run's agent type, or its ccc command for a run with no agent."""
    return o.get("agent") or f"({o.get('cmd')})"


def cycle_dirs(roots: list[Path]) -> list[Path]:
    """Every directory under the roots that holds a `request.md`."""
    return sorted({p.parent.resolve() for r in roots for p in r.rglob(REQUEST_FILE)})


def family(model: str | None) -> str:
    m = (model or "").lower()
    for fam in FAMILIES:
        if fam in m:
            return fam
    return "other"


@dataclass
class Inv:
    inv: str
    trace: str
    start: dict | None = None
    spawn: dict | None = None
    end: dict | None = None
    transcript: str | None = None
    newest: str = ""

    @property
    def agent(self) -> str | None:
        return (self.spawn or {}).get("agent") or (self.start or {}).get("agent")

    @property
    def parent(self) -> str | None:
        return (self.start or {}).get("parent")

    @property
    def sessions(self) -> set[str]:
        return {s for s in ((self.start or {}).get("session"), (self.spawn or {}).get("session"),
                            (self.end or {}).get("session")) if s}

    @property
    def session(self) -> str | None:
        return ((self.spawn or {}).get("session") or (self.end or {}).get("session")
                or (self.start or {}).get("session"))

    @property
    def start_ts(self) -> str:
        return (self.start or self.spawn or {}).get("ts") or ""


@dataclass
class Audit:
    invs: dict[str, Inv] = field(default_factory=dict)
    children: dict[str, list[str]] = field(default_factory=lambda: defaultdict(list))
    by_session: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    agents_config: dict[str, str] = field(default_factory=dict)

    @classmethod
    def load(cls, audit_dir: Path) -> Audit:
        a = cls()
        if not audit_dir.is_dir():
            return a
        index = audit_dir / "traces.jsonl"
        if index.exists():
            for d in _jsonl(index):
                if d.get("trace") and d.get("agents_config"):
                    a.agents_config.setdefault(d["trace"], d["agents_config"])
        for f in sorted(audit_dir.glob("*.jsonl")):
            if f.name == "traces.jsonl":
                continue
            for d in _jsonl(f):
                inv_id = d.get("inv")
                if not inv_id:
                    continue
                inv = a.invs.get(inv_id) or a.invs.setdefault(inv_id, Inv(inv_id, f.stem))
                t = d.get("t")
                if t in ("start", "spawn", "end"):
                    setattr(inv, t, d)
                elif t == "turn" and d.get("transcript"):
                    inv.transcript = d["transcript"]
                inv.newest = max(inv.newest, d.get("ts") or "")
        for inv in a.invs.values():
            if inv.parent:
                a.children[inv.parent].append(inv.inv)
            for s in inv.sessions:
                a.by_session[s].add(inv.inv)
        return a

    def descendants(self, inv_id: str) -> set[str]:
        out: set[str] = set()
        todo = [inv_id]
        while todo:
            for c in self.children.get(todo.pop(), []):
                if c not in out:
                    out.add(c)
                    todo.append(c)
        return out

    def session_closure(self, roots: set[str]) -> set[str]:
        """The roots plus every invocation sharing a session with one of them."""
        result = set(roots)
        todo = list(roots)
        while todo:
            inv = self.invs.get(todo.pop())
            if inv is None:
                continue
            for s in inv.sessions:
                for other in self.by_session.get(s, ()):
                    if other not in result:
                        result.add(other)
                        todo.append(other)
        return result

    def orchestrator_dirs(self) -> dict[str, Path]:
        """Each orchestrator invocation's working dir by the output-path rule."""
        owned: dict[str, Path] = {}
        for inv in self.invs.values():
            if (inv.spawn or {}).get("agent") != ORCHESTRATOR:
                continue
            counts: Counter[Path] = Counter()
            for d in self.descendants(inv.inv):
                out = out_path((self.invs[d].end or {}).get("result"))
                if out:
                    counts[out_dir(out)] += 1
            if counts:
                best = max(counts.items(), key=lambda kv: (kv[1], str(kv[0])))[0]
                if (best / REQUEST_FILE).is_file():
                    owned[inv.inv] = best.resolve()
        return owned

    def next_start_in_session(self, inv: Inv) -> str | None:
        later = [o.start_ts for o in (self.invs[i] for i in self.by_session.get(inv.session or "", ()))
                 if o.start_ts > inv.start_ts]
        return min(later) if later else None


def _jsonl(path: Path):
    try:
        fh = path.open("rb")
    except OSError:
        return
    with fh:
        for raw in fh:
            try:
                d = json.loads(raw)
            except ValueError:
                continue
            if isinstance(d, dict):
                yield d


@dataclass
class Cycle:
    dir: Path
    roots: dict[str, str] = field(default_factory=dict)  # inv -> root_source
    members: set[str] = field(default_factory=set)
    prior: dict[str, dict] = field(default_factory=dict)  # runs.jsonl objects
    conflict: bool = False

    @property
    def retro(self) -> Path:
        return self.dir / RETRO_DIR


def link_ids(cycle_dir: Path) -> list[str]:
    """The distinct invocation ids in a cycle's audit link, in file order."""
    ids: list[str] = []
    try:
        lines = (cycle_dir / LINK_FILE).read_text().splitlines()
    except OSError:
        return ids
    for line in lines:
        parts = line.split()
        if len(parts) >= 3 and parts[2] != "-" and parts[2] not in ids:
            ids.append(parts[2])
    return ids


def read_prior(cycle_dir: Path) -> dict[str, dict]:
    return {d["inv"]: d for d in _jsonl(cycle_dir / RETRO_DIR / RUNS_FILE) if d.get("inv")}


def find_cycles(roots: list[Path], audit: Audit) -> list[Cycle]:
    """Every cycle dir under the roots, with its roots and members resolved."""
    dirs = cycle_dirs(roots)
    owned = audit.orchestrator_dirs()
    by_dir: dict[Path, list[str]] = defaultdict(list)
    for inv_id, d in owned.items():
        by_dir[d].append(inv_id)
    cycles = []
    for d in dirs:
        c = Cycle(d, prior=read_prior(d))
        linked = link_ids(d)
        if linked:
            seeds = {i: "link" for i in linked if i in audit.invs}
        else:
            seeds = {i: "output-paths" for i in by_dir.get(d, [])}
        for i in audit.session_closure(set(seeds)):
            c.roots[i] = seeds.get(i, "session")
        for r in c.roots:
            c.members.add(r)
            c.members |= audit.descendants(r)
        cycles.append(c)
    claims: dict[str, list[Cycle]] = defaultdict(list)
    for c in cycles:
        for r in c.roots:
            claims[r].append(c)
    for cs in claims.values():
        if len(cs) > 1:
            for c in cs:
                c.conflict = True
    return cycles


def cycle_state(c: Cycle, audit: Audit, quiet_hours: float) -> tuple[str, bool]:
    """("finished" | "running" | "no-records", unfinished member present)."""
    if not c.members:
        return ("finished", False) if c.prior else ("no-records", False)
    newest = max(audit.invs[m].newest for m in c.members)
    unfinished = any(audit.invs[m].end is None for m in c.members)
    ts = agent_usage.parse_ts(newest)
    if ts is None or now() - ts < timedelta(hours=quiet_hours):
        return "running", unfinished
    return "finished", unfinished


def project(inv: Inv, audit: Audit, root_source: str | None) -> dict:
    """One run's durable record: a projection of its audit records, priced."""
    st, sp, en = inv.start or {}, inv.spawn or {}, inv.end or {}
    o = {
        "inv": inv.inv,
        "parent": st.get("parent"),
        "cmd": st.get("cmd"),
        "agent": inv.agent,
        "prompt": st.get("prompt"),
        "prompt_file": st.get("prompt_file"),
        "session": inv.session,
        "fork": st.get("fork"),
        "ts": inv.start_ts,
        "harness": sp.get("harness"),
        "model": sp.get("model"),
        "effort": sp.get("effort"),
        "cache_ttl": sp.get("cache_ttl"),
        "cwd": sp.get("cwd"),
        "end_ts": en.get("ts"),
        "duration_ms": en.get("duration_ms"),
        "exit": en.get("exit"),
        "signal": en.get("signal"),
        "error": public_error(en.get("error")),
        "result": en.get("result"),
        "native": public_native(en.get("native")),
        "turns": en.get("turns"),
        "transcript": inv.transcript,
        "trace": inv.trace,
        "agents_config": audit.agents_config.get(inv.trace),
        "step": step_of(out_path(en.get("result"))),
    }
    if root_source:
        o["root_source"] = root_source
    o.update(price(inv, audit))
    return o


NATIVE_KEYS = ("modelUsage", "total_cost_usd", "turn_cost_usd", "num_turns", "duration_ms", "usage")
RUN_CONTEXT_RE = re.compile(r"(?:^|;\s*)agent=")


def public_native(native):
    """The cost, token and turn fields of a `native` payload; account usage and API errors left out."""
    if not isinstance(native, dict):
        return native
    return {k: native[k] for k in NATIVE_KEYS if k in native}


def public_error(error):
    """ccc's error text without the run context it appends (`agent=… profile=… argv=…`)."""
    if not isinstance(error, str):
        return error
    m = RUN_CONTEXT_RE.search(error)
    return error[:m.start()] if m else error


def native_cost(native) -> dict[str, float] | None:
    """Claude Code's own cost by model family from a `native` payload, or None without `modelUsage`."""
    usage = native.get("modelUsage") if isinstance(native, dict) else None
    if not isinstance(usage, dict):
        return None
    by_fam: dict[str, float] = defaultdict(float)
    for model, mu in usage.items():
        if isinstance(mu, dict):
            by_fam[family(mu.get("canonicalModel") or model)] += mu.get("costUSD") or 0.0
    return dict(by_fam)


def price(inv: Inv, audit: Audit) -> dict:
    """cost_usd, cost_by_family and cost_source for one run."""
    by_fam = native_cost((inv.end or {}).get("native"))
    if by_fam is not None:
        return _cost(by_fam, "audit")
    if (inv.start or {}).get("cmd") == "launch" and inv.transcript:
        by_fam = transcript_cost(inv, audit)
        if by_fam is not None:
            return _cost(by_fam, "transcript")
    return {"cost_usd": None, "cost_by_family": None, "cost_source": "none"}


def _cost(by_fam: dict[str, float], source: str) -> dict:
    return {"cost_usd": sum(by_fam.values()), "cost_by_family": by_fam, "cost_source": source}


def transcript_cost(inv: Inv, audit: Audit) -> dict[str, float] | None:
    """A launch's cost from its transcript, over its own window only."""
    path = Path(inv.transcript or "")
    if not path.is_file():
        return None
    since = agent_usage.parse_ts(inv.start_ts)
    until = agent_usage.parse_ts((inv.end or {}).get("ts") or audit.next_start_in_session(inv))
    sc = agent_usage.Scanner(since, until)
    sc.scan_session_file(path)
    for sub in sorted(path.with_suffix("").glob("subagents/*.jsonl")):
        sc.scan_subagent_file(sub, path.stem)
    by_fam: dict[str, float] = defaultdict(float)
    for (_agent, model), t in sc.tallies.items():
        by_fam[family(model)] += t.cost
    return dict(by_fam)


def pull(c: Cycle, audit: Audit) -> list[dict]:
    """The cycle's runs: fresh projections, plus prior objects whose audit records are gone."""
    runs = {k: v for k, v in c.prior.items() if k not in audit.invs}
    for m in c.members:
        fresh = project(audit.invs[m], audit, c.roots.get(m))
        old = c.prior.get(m)
        if old and fresh["cost_usd"] is None and old.get("cost_usd") is not None:
            for k in ("cost_usd", "cost_by_family", "cost_source"):
                fresh[k] = old.get(k)
        runs[m] = fresh
    return sorted(runs.values(), key=lambda o: (o.get("ts") or "", o["inv"]))


def write_runs(c: Cycle, runs: list[dict]) -> None:
    c.retro.mkdir(exist_ok=True)
    with (c.retro / RUNS_FILE).open("w") as fh:
        for o in runs:
            fh.write(json.dumps(o, sort_keys=True) + "\n")


def depths(runs: list[dict]) -> dict[str, int]:
    ids = {o["inv"]: o for o in runs}
    out: dict[str, int] = {}

    def depth(i: str, seen: frozenset[str] = frozenset()) -> int:
        if i in out:
            return out[i]
        p = ids[i].get("parent")
        d = 0 if p not in ids or p in seen else depth(p, seen | {i}) + 1
        out[i] = d
        return d

    for i in ids:
        depth(i)
    return out


def named_files(prompt: str | None, cycle_dir: Path) -> list[str]:
    """Basenames of the working-dir paths a prompt names, in order."""
    if not prompt:
        return []
    names: list[str] = []
    pat = re.compile(re.escape(str(cycle_dir)) + r"/([^\s'\"`)\]<>,;]+)")
    for m in pat.finditer(prompt):
        if prompt[m.end():m.end() + 1] == "<":
            continue  # a placeholder such as `probe-<name>.md`, not a file
        name = Path(m.group(1).rstrip(".:")).name
        if name and name not in names:
            names.append(name)
    return names


def variant_of(runs: list[dict]) -> str:
    for o in runs:
        if o.get("root_source") and o.get("agents_config"):
            return agent_usage.variant(o["agents_config"])
    configs = [o["agents_config"] for o in runs if o.get("agents_config")]
    return agent_usage.variant(configs[0]) if configs else "(none)"


def fmt_usd(x: float | None) -> str:
    return "?" if x is None else f"{x:.2f}"


def fmt_duration(ms) -> str:
    if not isinstance(ms, (int, float)):
        return "-"
    s = int(ms // 1000)
    return f"{s // 3600}h{s % 3600 // 60:02d}m" if s >= 3600 else f"{s // 60}m{s % 60:02d}s"


def cell(x) -> str:
    s = "-" if x is None or x == "" else str(x)
    return s.replace("|", "\\|").replace("\n", " ")


def timeline(c: Cycle, runs: list[dict], unfinished: bool) -> str:
    total, by_fam, by_agent, unknown = sums([o["inv"] for o in runs], {o["inv"]: o for o in runs})
    stamps = [t for o in runs for t in (o.get("ts"), o.get("end_ts")) if t]
    lines = [
        f"# Cost timeline: {c.dir.name}",
        "",
        "All dollars are API list prices, a stand-in for share of quota.",
        "",
        f"- Working dir: `{c.dir}`",
        f"- Variant: {variant_of(runs)}",
        f"- First record: {min(stamps) if stamps else '-'}",
        f"- Last record: {max(stamps) if stamps else '-'}",
        f"- Runs: {len(runs)}; runs with unknown cost: {unknown}",
        f"- Total: ${total:.2f}; by model family: "
        + (", ".join(f"{k} ${v:.2f}" for k, v in sorted(by_fam.items(), key=lambda kv: -kv[1])) or "-"),
        "- By agent: "
        + (", ".join(f"{k} ${v:.2f}" for k, v in sorted(by_agent.items(), key=lambda kv: -kv[1])) or "-"),
    ]
    if unfinished:
        lines.append("- unfinished: a member run has no `end` record")
    lines += [
        "",
        "| # | inv | start | duration | launched by | agent | step | cmd | model | effort "
        "| cost | Fable | exit | prompt | files | status | result | out |",
        "|" + "---|" * 18,
    ]
    agents = {o["inv"]: agent_label(o) for o in runs}
    dep = depths(runs)
    for n, o in enumerate(runs, 1):
        st = status_fields(o.get("result"))
        fam = o.get("cost_by_family") or {}
        prompt = (o.get("prompt") or "").strip().splitlines()
        exit_ = o.get("error") or (o.get("exit") if o.get("end_ts") else "no end")
        lines.append("| " + " | ".join(cell(x) for x in (
            n,
            o["inv"][:8],
            (o.get("ts") or "")[:19],
            fmt_duration(o.get("duration_ms")),
            agents.get(o.get("parent") or "", None),
            "· " * dep[o["inv"]] + agents[o["inv"]],
            o.get("step"),
            o.get("cmd"),
            o.get("model"),
            o.get("effort"),
            fmt_usd(o.get("cost_usd")),
            None if o.get("cost_usd") is None else fmt_usd(fam.get("fable", 0.0)),
            exit_,
            prompt[0][:PROMPT_CUT] if prompt else None,
            ", ".join(named_files(o.get("prompt"), c.dir)),
            st.get("status"),
            st.get("result"),
            Path(st["out"]).name if st.get("out") not in (None, "-") else st.get("out"),
        )) + " |")
    return "\n".join(lines) + "\n"


def first_ts(c: Cycle, audit: Audit) -> str:
    stamps = [audit.invs[m].start_ts for m in c.members] + [o.get("ts") or "" for o in c.prior.values()]
    stamps = [s for s in stamps if s]
    return min(stamps) if stamps else ""


class Stop(Exception):
    """A condition that ends the whole batch, with the exit code it ends with."""

    def __init__(self, msg: str, code: int = 1):
        super().__init__(msg)
        self.code = code


@dataclass
class Rubric:
    """The deployed `cycle-retrospective` definition the retrospectives run on."""
    agents_config: Path
    path: Path
    sha256: str
    causes: tuple[str, ...]


def pick_agents_config(explicit: Path | None) -> Path:
    if explicit:
        if not explicit.is_file():
            raise Stop(f"--agents-config {explicit}: no such file")
        return explicit.resolve()
    d = ccc_dir() / "configs" / RETRO_VARIANT
    files = sorted(d.glob("*.toml"))
    if (d / "default.toml") in files:
        return (d / "default.toml").resolve()
    if len(files) == 1:
        return files[0].resolve()
    if not files:
        raise Stop(f"no agents config in {d}: deploy the {RETRO_VARIANT} variant or pass --agents-config")
    raise Stop(f"several agents configs in {d} and none is default.toml: pass --agents-config")


def agents_dir_of(config: Path) -> Path:
    """The `agents_dir` an agents config names; Stop when it cannot be read."""
    try:
        agents_dir = tomllib.loads(config.read_text()).get("agents_dir")
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise Stop(f"{config}: {e}") from e
    if not isinstance(agents_dir, str) or not agents_dir:
        raise Stop(f"{config}: no agents_dir")
    return Path(agents_dir)


def load_rubric(explicit: Path | None) -> Rubric:
    config = pick_agents_config(explicit)
    path = agents_dir_of(config) / f"{ROLE}.md"
    try:
        text = path.read_bytes()
    except OSError as e:
        raise Stop(f"{path}: {e}") from e
    causes = causes_of(text.decode())
    if not causes:
        raise Stop(f"{path}: no cause list under '## Causes'")
    return Rubric(config, path, hashlib.sha256(text).hexdigest(), causes)


def causes_of(rubric_text: str) -> tuple[str, ...]:
    """The cause names listed under the definition's **Causes** heading."""
    m = re.search(r"^## Causes\s*$(.*?)(?=^## |\Z)", rubric_text, re.M | re.S)
    return tuple(re.findall(r"^- `([^`]+)`:", m.group(1), re.M)) if m else ()


def definitions_dir(runs: list[dict]) -> Path | None:
    """The `agents_dir` of the agents config the cycle ran under, a root's first; None if unreadable."""
    for o in sorted(runs, key=lambda o: not o.get("root_source")):
        cfg = o.get("agents_config")
        if cfg:
            try:
                return agents_dir_of(Path(cfg))
            except Stop:
                return None
    return None


def run_set_hash(c: Cycle, audit: Audit) -> str:
    """SHA-256 over the sorted `<inv> <end ts>` of the runs `pull` returns, without pricing them."""
    ends = {k: v.get("end_ts") for k, v in c.prior.items() if k not in audit.invs}
    ends |= {m: (audit.invs[m].end or {}).get("ts") for m in c.members}
    lines = sorted(f"{i} {e or '-'}" for i, e in ends.items())
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()


def read_meta(c: Cycle) -> dict | None:
    try:
        d = json.loads((c.retro / META_FILE).read_text())
    except (OSError, ValueError):
        return None
    return d if isinstance(d, dict) else None


def is_stale(meta: dict, run_set: str, rubric: Rubric | None) -> bool:
    if rubric is not None and meta.get("rubric") != rubric.sha256:
        return True
    return meta.get("run_set") != run_set


EPISODE_FIELDS = ("id", "title", "runs", "trigger", "trigger_ref", "value", "avoidable",
                  "avoidable_runs", "cause", "role", "template_ref", "model_fit",
                  "cheaper_model", "evidence", "confidence", "note")
TRIGGERS = {"scheduled", "reviewer-finding", "responder-escalation", "judge-dispute",
            "gate-revision", "post-freeze-stop", "user-change", "launch-failure", "other"}
VALUES = {"deliverable", "changed-outcome", "no-change", "overhead"}
AVOIDABLE = {"none", "part", "all"}
MODEL_FITS = {"needed", "cheaper-would-do", "cannot-tell"}
CHEAPER = {"opus", "sonnet", "haiku"}
CONFIDENCE = {"high", "medium", "low"}
SHORT_ID = 8
DOLLAR_RE = re.compile(r"\$\s?\d")
OTHER_CAUSE_RE = re.compile(r"other: \S.*")
OWN_WORDS = ("title", "note", "cause")


def resolve_run(ref, inv_ids: list[str]) -> str | None:
    """The one run id an episode's 8-character (or longer) reference names."""
    if not isinstance(ref, str) or len(ref) < SHORT_ID:
        return None
    hits = [i for i in inv_ids if i.startswith(ref)]
    return hits[0] if len(hits) == 1 else None


def check_episodes(path: Path, runs: list[dict], causes: tuple[str, ...]) -> tuple[list[dict], list[str]]:
    """The episode records in `path` and every way they break the record rules."""
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return [], [f"{path.name} was not written"]
    inv_ids = [o["inv"] for o in runs]
    episodes: list[dict] = []
    errors: list[str] = []
    seen_ids: set[str] = set()
    owner: dict[str, str] = {}
    for n, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            e = json.loads(line)
        except ValueError:
            errors.append(f"line {n}: not JSON")
            continue
        if not isinstance(e, dict):
            errors.append(f"line {n}: not a JSON object")
            continue
        episodes.append(e)
        name = e.get("id") if isinstance(e.get("id"), str) else f"line {n}"
        err = lambda msg: errors.append(f"{name}: {msg}")  # noqa: E731
        missing = [f for f in EPISODE_FIELDS if f not in e]
        extra = sorted(set(e) - set(EPISODE_FIELDS))
        if missing:
            err("missing " + ", ".join(missing))
        if extra:
            err("fields not in the record: " + ", ".join(extra))
        if not re.fullmatch(r"e\d+", str(e.get("id"))):
            err("`id` is not e1, e2, …")
        elif e["id"] in seen_ids:
            err("`id` is used twice")
        else:
            seen_ids.add(e["id"])
        if not isinstance(e.get("title"), str) or not e.get("title"):
            err("`title` is not a non-empty string")
        refs = e.get("runs")
        resolved: list[str] = []
        if not isinstance(refs, list) or not refs:
            err("`runs` is not a non-empty list")
            refs = []
        for r in refs:
            inv = resolve_run(r, inv_ids)
            if inv is None:
                err(f"`runs` entry {r!r} does not name exactly one run of the cycle")
            elif inv in owner:
                err(f"run {r} is also in {owner[inv]}")
            else:
                owner[inv] = name
                resolved.append(inv)
        for f, allowed in (("trigger", TRIGGERS), ("value", VALUES), ("avoidable", AVOIDABLE),
                           ("model_fit", MODEL_FITS), ("confidence", CONFIDENCE)):
            if e.get(f) not in allowed:
                err(f"`{f}` is {e.get(f)!r}, not one of {', '.join(sorted(allowed))}")
        if e.get("trigger_ref") is not None and not isinstance(e.get("trigger_ref"), str):
            err("`trigger_ref` is not a string or null")
        av_refs = e.get("avoidable_runs")
        if not isinstance(av_refs, list):
            err("`avoidable_runs` is not a list")
            av_refs = []
        av = {resolve_run(r, inv_ids) for r in av_refs}
        if None in av or not av <= set(resolved):
            err("`avoidable_runs` is not a subset of `runs`")
        avoidable = e.get("avoidable")
        if avoidable == "none" and av_refs:
            err("`avoidable_runs` is not empty for `avoidable: none`")
        if avoidable == "all" and av != set(resolved):
            err("`avoidable_runs` is not all of `runs` for `avoidable: all`")
        if avoidable == "part" and not (av and av < set(resolved)):
            err("`avoidable_runs` is not a part of `runs` for `avoidable: part`")
        if avoidable in ("part", "all"):
            cause = e.get("cause")
            if not (cause in causes or (isinstance(cause, str) and OTHER_CAUSE_RE.fullmatch(cause))):
                err(f"`cause` {cause!r} is not in the cause list or `other: <words>`")
            for f in ("role", "template_ref"):
                if not isinstance(e.get(f), str) or not e.get(f):
                    err(f"`{f}` is not a non-empty string for an avoidable episode")
        elif avoidable == "none":
            for f in ("cause", "role", "template_ref"):
                if e.get(f) is not None:
                    err(f"`{f}` is not null for `avoidable: none`")
        if e.get("model_fit") == "cheaper-would-do":
            if e.get("cheaper_model") not in CHEAPER:
                err("`cheaper_model` is not opus, sonnet or haiku for `cheaper-would-do`")
        elif e.get("cheaper_model") is not None:
            err("`cheaper_model` is not null")
        ev = e.get("evidence")
        if not isinstance(ev, list) or not all(
                isinstance(x, dict) and set(x) == {"path", "quote"}
                and all(isinstance(v, str) for v in x.values()) for x in ev):
            err("`evidence` is not a list of {path, quote}")
        if not isinstance(e.get("note"), str):
            err("`note` is not a string")
        for f in OWN_WORDS:
            m = DOLLAR_RE.search(e[f]) if isinstance(e.get(f), str) else None
            if m:
                err(f"`{f}` holds a dollar figure ({m.group()}…)")
    if not episodes and not errors:
        errors.append(f"{path.name} holds no episode")
    return episodes, errors


def _add(into: dict[str, float], fams: dict | None) -> None:
    for k, v in (fams or {}).items():
        into[k] = into.get(k, 0.0) + v


def sums(ids: list[str], by_inv: dict[str, dict]) -> tuple[float, dict[str, float], dict[str, float], int]:
    """Known cost, by family, by spending agent, and the count of runs of unknown cost."""
    total, fams, agents, unknown = 0.0, {}, {}, 0
    for i in ids:
        o = by_inv[i]
        if o.get("cost_usd") is None:
            unknown += 1
            continue
        total += o["cost_usd"]
        _add(fams, o.get("cost_by_family"))
        a = agent_label(o)
        agents[a] = agents.get(a, 0.0) + o["cost_usd"]
    return total, fams, agents, unknown


def complete_episodes(episodes: list[dict], c: Cycle, runs: list[dict], by_inv: dict[str, dict],
                      rubric: Rubric) -> list[dict]:
    """The agent's records with the script's cycle, variant, time and dollar fields added."""
    inv_ids = list(by_inv)
    variant = variant_of(runs)
    out = []
    for e in episodes:
        ids = [resolve_run(r, inv_ids) for r in e["runs"]]
        av = list(dict.fromkeys(resolve_run(r, inv_ids) for r in e["avoidable_runs"]))
        cost, fams, agents, unknown = sums(ids, by_inv)
        av_cost, av_fams, _, av_unknown = sums(av, by_inv)
        out.append(e | {
            "cycle": str(c.dir),
            "variant": variant,
            "first_ts": min((by_inv[i].get("ts") or "" for i in ids), default=""),
            "cost_usd": cost,
            "cost_by_family": fams,
            "cost_by_agent": agents,
            "unknown_cost_runs": unknown,
            "avoidable_usd": av_cost,
            "avoidable_by_family": av_fams,
            "avoidable_unknown_cost_runs": av_unknown,
            "rubric": rubric.sha256,
        })
    return out


def retro_prompt(c: Cycle, runs: list[dict]) -> str:
    defs = definitions_dir(runs)
    return "\n".join([
        f"Working dir: {c.dir}",
        f"Runs: {c.retro / RUNS_FILE}",
        f"Timeline: {c.retro / TIMELINE_FILE}",
        f"Agent definitions: {defs or 'unknown: the agents config the cycle ran under is gone or names no agents_dir'}",
        f"Narrative target: {c.retro / NARRATIVE_FILE}",
        f"Episode records target: {c.retro / EPISODES_FILE}",
    ]) + "\n"


def repair_prompt(c: Cycle, runs: list[dict], errors: list[str]) -> str:
    return (retro_prompt(c, runs) + "\nThe episode records you wrote break these rules:\n"
            + "".join(f"- {e}\n" for e in errors))


def child_env(rubric: Rubric) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in LINEAGE_VARS}
    env["CCC_AGENTS_CONFIG"] = str(rubric.agents_config)
    return env


def ccc(argv: list[str], prompt: str, cwd: Path, rubric: Rubric) -> tuple[int, dict | None, str]:
    """Run one `ccc` command with `--json`; (exit code, the JSON reply, stderr)."""
    try:
        p = subprocess.run(["ccc", *argv, "--json", "--prompt-file", "-"], input=prompt, text=True,
                           capture_output=True, env=child_env(rubric), cwd=cwd)
    except OSError as e:
        raise Stop(f"cannot run ccc: {e}") from e
    try:
        reply = json.loads(p.stdout)
    except ValueError:
        reply = None
    return p.returncode, reply if isinstance(reply, dict) else None, p.stderr.strip()


def launch_failure(code: int, reply: dict | None, stderr: str) -> str | None:
    """Why a `ccc` reply is not a written retrospective, or None when it is."""
    if code == USAGE_LIMIT_EXIT:
        raise Stop(f"ccc hit a usage limit (exit {code}): {stderr.splitlines()[-1] if stderr else ''}",
                   USAGE_LIMIT_EXIT)
    if code != 0:
        return f"ccc exit {code}" + (f": {stderr.splitlines()[-1]}" if stderr else "")
    st = status_fields((reply or {}).get("result"))
    if st.get("status") != "OK" or st.get("result") != "written":
        return "the agent's status line is not status=OK result=written"
    return None


def reply_cost(reply: dict | None) -> float | None:
    by_fam = native_cost((reply or {}).get("native"))
    return None if by_fam is None else sum(by_fam.values())


def set_aside_outputs(c: Cycle) -> None:
    """Move a finished retrospective into retro/previous/ and clear the agent's targets."""
    prev = c.retro / PREVIOUS_DIR
    if (c.retro / META_FILE).exists():
        shutil.rmtree(prev, ignore_errors=True)
        prev.mkdir()
        for name in (META_FILE, NARRATIVE_FILE, EPISODES_FILE):
            if (c.retro / name).exists():
                (c.retro / name).replace(prev / name)
    for name in (META_FILE, NARRATIVE_FILE, EPISODES_FILE, REJECTED_FILE):
        (c.retro / name).unlink(missing_ok=True)


def retrospect(c: Cycle, runs: list[dict], run_set: str, unfinished: bool, rubric: Rubric) -> str | None:
    """Launch the agent, check and complete its records, write meta.json; None or why it failed."""
    code, reply, err = ccc(["run", ROLE, "--cwd", str(c.dir)], retro_prompt(c, runs), c.dir, rubric)
    why = launch_failure(code, reply, err)
    if why:
        return why
    cost = reply_cost(reply)
    episodes_path = c.retro / EPISODES_FILE
    episodes, errors = check_episodes(episodes_path, runs, rubric.causes)
    if errors:
        session = reply.get("session")
        if not session:
            why = "the ccc reply names no session to resume for the repair"
        else:
            code, again, err = ccc(["resume", str(session)], repair_prompt(c, runs, errors), c.dir, rubric)
            why = launch_failure(code, again, err)
        if why is None:
            extra = reply_cost(again)
            cost = None if cost is None or extra is None else cost + extra
            episodes, errors = check_episodes(episodes_path, runs, rubric.causes)
        if why or errors:
            if episodes_path.exists():
                episodes_path.replace(c.retro / REJECTED_FILE)
            if why:
                return f"repair resume failed: {why}; first-pass errors: " + "; ".join(errors)
            return "episode records rejected after one repair: " + "; ".join(errors)
    inv_ids = [o["inv"] for o in runs]
    by_inv = {o["inv"]: o for o in runs}
    episodes = complete_episodes(episodes, c, runs, by_inv, rubric)
    with episodes_path.open("w") as fh:
        for e in episodes:
            fh.write(json.dumps(e, sort_keys=True) + "\n")
    examined = {resolve_run(r, inv_ids) for e in episodes for r in e["runs"]}
    total, fams, _, unknown = sums(inv_ids, by_inv)
    unexamined, _, _, _ = sums([i for i in inv_ids if i not in examined], by_inv)
    meta = {
        "rubric": rubric.sha256,
        "rubric_path": str(rubric.path),
        "agents_config": str(rubric.agents_config),
        "run_set": run_set,
        "runs": len(runs),
        "unfinished": unfinished,
        "cost_usd": total,
        "cost_by_family": fams,
        "unknown_cost_runs": unknown,
        "episodes": len(episodes),
        "avoidable_usd": sum(e["avoidable_usd"] for e in episodes),
        "unexamined_usd": unexamined,
        "retrospective": {"session": reply.get("session"), "model": reply.get("model"), "cost_usd": cost},
        "written": now().strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    (c.retro / META_FILE).write_text(json.dumps(meta, indent=2, sort_keys=True) + "\n")
    return None


def cmd_run(args) -> int:
    try:
        return _cmd_run(args)
    except Stop as e:
        print(f"stopped: {e}", file=sys.stderr)
        return e.code


def _cmd_run(args) -> int:
    rubric: Rubric | None = None
    if not args.no_agent and not args.dry_run or args.stale:
        rubric = load_rubric(args.agents_config)
    elif args.dry_run:
        try:
            rubric = load_rubric(args.agents_config)
        except Stop:
            rubric = None
    audit = Audit.load(args.audit_dir)
    cycles = find_cycles(args.roots, audit)
    only = args.only.resolve() if args.only else None
    picked = 0
    failed = 0
    for c in cycles:
        if only and c.dir != only:
            continue
        if c.conflict:
            print(f"conflict   {c.dir}: an orchestrator invocation is claimed by another cycle")
            continue
        state, unfinished = cycle_state(c, audit, args.quiet_hours)
        if state == "no-records":
            print(f"no audit records  {c.dir}")
            continue
        if state == "running":
            print(f"running    {c.dir}")
            continue
        if args.since:
            first = agent_usage.parse_ts(first_ts(c, audit) or None)
            if first is None or first < args.since:
                continue
        meta = read_meta(c)
        if meta is not None and not args.redo:
            if not (args.stale or args.dry_run):
                continue
            if not is_stale(meta, run_set_hash(c, audit), rubric):
                continue
            if not args.stale:
                print(f"stale      {c.dir}")
                continue
        if args.limit is not None and picked >= args.limit:
            break
        picked += 1
        runs = pull(c, audit)
        costs = [o["cost_usd"] for o in runs if o.get("cost_usd") is not None]
        mark = " unfinished" if unfinished else ""
        print(f"{'would run' if args.dry_run else 'pulled'}  {c.dir}: {len(runs)} runs, "
              f"${sum(costs):.2f} ({len(runs) - len(costs)} unknown){mark}")
        if args.dry_run:
            continue
        if not args.no_agent:
            c.retro.mkdir(exist_ok=True)
            set_aside_outputs(c)
        write_runs(c, runs)
        (c.retro / TIMELINE_FILE).write_text(timeline(c, runs, unfinished))
        if args.no_agent:
            continue
        try:
            why = retrospect(c, runs, run_set_hash(c, audit), unfinished, rubric)
        except Stop as e:
            print(f"failed     {c.dir}: {e}")
            raise
        if why:
            failed += 1
            print(f"failed     {c.dir}: {why}")
        else:
            shutil.rmtree(c.retro / PREVIOUS_DIR, ignore_errors=True)
            print(f"done       {c.dir}")
    return 1 if failed else 0


RUN_KEYS = ("agent", "step", "model", "variant", "month")
EPISODE_KEYS = ("cause", "role", "template_ref", "trigger", "value", "cheaper_model")
UNEXAMINED = "(unexamined)"


@dataclass
class RollupRun:
    """One member run of a retrospected cycle, joined to the episode that names it."""
    cycle: str
    run: dict
    episode: dict | None
    avoidable: bool
    keys: dict[str, str | None]


def parse_by(text: str) -> tuple[str, ...]:
    keys = tuple(k.strip() for k in text.split(",") if k.strip())
    bad = [k for k in keys if k not in RUN_KEYS + EPISODE_KEYS]
    if not keys or bad:
        raise argparse.ArgumentTypeError(
            f"unknown key {', '.join(bad) or '(none)'}; keys: {', '.join(RUN_KEYS + EPISODE_KEYS)}")
    return keys


def load_retrospected(roots: list[Path]) -> list[tuple[Path, dict, list[dict], list[dict]]]:
    """(cycle dir, meta.json, runs, episodes) for every cycle under the roots with a meta.json."""
    out = []
    for d in cycle_dirs(roots):
        meta = read_meta(Cycle(d))
        if meta is None:
            continue
        runs = list(_jsonl(d / RETRO_DIR / RUNS_FILE))
        episodes = list(_jsonl(d / RETRO_DIR / EPISODES_FILE))
        out.append((d, meta, runs, episodes))
    return out


def rollup_runs(cycle_dir: Path, runs: list[dict], episodes: list[dict]) -> list[RollupRun]:
    """Every run of one cycle, each once, with its episode and grouping keys."""
    inv_ids = [o["inv"] for o in runs if o.get("inv")]
    episode_of: dict[str, dict] = {}
    avoidable: set[str] = set()
    for e in episodes:
        for r in e.get("runs") or []:
            inv = resolve_run(r, inv_ids)
            if inv is not None:
                episode_of.setdefault(inv, e)
        for r in e.get("avoidable_runs") or []:
            inv = resolve_run(r, inv_ids)
            if inv is not None and episode_of.get(inv) is e:
                avoidable.add(inv)
    variant = variant_of(runs)
    out = []
    for o in runs:
        if not o.get("inv"):
            continue
        e = episode_of.get(o["inv"])
        keys: dict[str, str | None] = {
            "agent": agent_label(o),
            "step": o.get("step"),
            "model": o.get("model"),
            "variant": variant,
            "month": (o.get("ts") or "")[:7] or None,
        }
        for k in EPISODE_KEYS:
            if e is None:
                keys[k] = UNEXAMINED
            elif k == "cause" and isinstance(e.get(k), str) and OTHER_CAUSE_RE.fullmatch(e[k]):
                keys[k] = "other"
            else:
                v = e.get(k)
                keys[k] = None if v is None else str(v)
        out.append(RollupRun(str(cycle_dir), o, e, o["inv"] in avoidable, keys))
    return out


@dataclass
class Group:
    cycles: set[str] = field(default_factory=set)
    episodes: set[tuple[str, str]] = field(default_factory=set)
    runs: int = 0
    unknown: int = 0
    cost: float = 0.0
    avoidable: float = 0.0
    cost_by_family: dict[str, float] = field(default_factory=dict)
    avoidable_by_family: dict[str, float] = field(default_factory=dict)

    def add(self, r: RollupRun) -> None:
        self.cycles.add(r.cycle)
        if r.episode is not None:
            self.episodes.add((r.cycle, str(r.episode.get("id"))))
        self.runs += 1
        if r.run.get("cost_usd") is None:
            self.unknown += 1
            return
        self.cost += r.run["cost_usd"]
        _add(self.cost_by_family, r.run.get("cost_by_family"))
        if r.avoidable:
            self.avoidable += r.run["cost_usd"]
            _add(self.avoidable_by_family, r.run.get("cost_by_family"))


def rollup_table(rows: list[RollupRun], by: tuple[str, ...]) -> tuple[list[str], list[list[str]]]:
    """The header and body of the rollup table, largest cost first, a total row last."""
    groups: dict[tuple, Group] = defaultdict(Group)
    total = Group()
    for r in rows:
        groups[tuple(r.keys[k] for k in by)].add(r)
        total.add(r)
    fams = [f for f in (*FAMILIES, "other") if total.cost_by_family.get(f)]
    header = [*by, "cycles", "episodes", "runs", "unknown cost", "cost", "avoidable", "share"]
    for f in fams:
        header += [f, f"{f} avoidable"]

    def line(key: tuple, g: Group) -> list[str]:
        share = f"{100 * g.cost / total.cost:.1f}%" if total.cost else "-"
        cells = [*("-" if k is None else k for k in key), str(len(g.cycles)), str(len(g.episodes)),
                 str(g.runs), str(g.unknown), f"{g.cost:.2f}", f"{g.avoidable:.2f}", share]
        for f in fams:
            cells += [f"{g.cost_by_family.get(f, 0.0):.2f}", f"{g.avoidable_by_family.get(f, 0.0):.2f}"]
        return cells

    body = [line(k, g) for k, g in sorted(groups.items(), key=lambda kv: (-kv[1].cost, str(kv[0])))]
    body.append(line(("total",) + ("",) * (len(by) - 1), total))
    return header, body


def other_causes(retrospected) -> list[tuple[str, int, float, float]]:
    """Each `other: <words>` cause: (words, episodes, cost, avoidable cost), largest cost first."""
    found: dict[str, list] = {}
    for _d, _meta, _runs, episodes in retrospected:
        for e in episodes:
            cause = e.get("cause")
            if isinstance(cause, str) and OTHER_CAUSE_RE.fullmatch(cause):
                acc = found.setdefault(cause, [0, 0.0, 0.0])
                acc[0] += 1
                acc[1] += e.get("cost_usd") or 0.0
                acc[2] += e.get("avoidable_usd") or 0.0
    return sorted(((k, *v) for k, v in found.items()), key=lambda t: (-t[2], t[0]))


def cmd_rollup(args) -> int:
    retrospected = load_retrospected(args.roots)
    if args.since:
        kept = []
        for item in retrospected:
            stamps = [o.get("ts") for o in item[2] if o.get("ts")]
            first = agent_usage.parse_ts(min(stamps)) if stamps else None
            if first is not None and first >= args.since:
                kept.append(item)
        retrospected = kept
    notes: list[str] = []
    rubrics = Counter(str(meta.get("rubric")) for _d, meta, _r, _e in retrospected)
    if len(rubrics) > 1:
        notes.append(f"These cycles were judged on {len(rubrics)} rubrics; totals across rubrics are "
                     "not comparable (`run --stale` re-judges the older ones):")
        notes += [f"- rubric {h[:12]}: {n} cycles" for h, n in rubrics.most_common()]
    rows = [r for d, _meta, runs, episodes in retrospected for r in rollup_runs(d, runs, episodes)]
    header, body = rollup_table(rows, args.by)
    others = other_causes(retrospected)
    if args.csv:
        for n in notes:
            print(n, file=sys.stderr)
        w = csv.writer(sys.stdout, lineterminator="\n")
        w.writerow(header)
        w.writerows(body)
        for words, n, cost, av in others:
            print(f"{words}: {n} episodes, ${cost:.2f}, ${av:.2f} avoidable", file=sys.stderr)
        return 0
    print("All dollars are API list prices, a stand-in for share of quota.")
    print()
    if notes:
        print("\n".join(notes))
        print()
    print("| " + " | ".join(cell(h) for h in header) + " |")
    print("|" + "---|" * len(header))
    for b in body:
        print("| " + " | ".join(cell(x) for x in b) + " |")
    if others:
        print()
        print("Causes outside the list:")
        print()
        for words, n, cost, av in others:
            print(f"- `{words}`: {n} episodes, ${cost:.2f}, ${av:.2f} avoidable")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="command", required=True)
    r = sub.add_parser("run", help="pull, time-line and judge finished cycles")
    r.add_argument("roots", nargs="+", type=Path, metavar="ROOT", help="an ADR directory tree")
    r.add_argument("--only", type=Path, help="only this cycle directory")
    r.add_argument("--since", type=agent_usage.parse_date, help="only cycles whose first record is at or after this date")
    r.add_argument("--limit", type=int, help="at most this many cycles")
    again = r.add_mutually_exclusive_group()
    again.add_argument("--redo", action="store_true", help="also cycles that already have a retrospective")
    again.add_argument("--stale", action="store_true",
                       help="also cycles whose retrospective ran on another rubric or another run set")
    r.add_argument("--quiet-hours", type=float, default=12.0,
                   help="a cycle is finished when its newest record is this old (default 12)")
    r.add_argument("--no-agent", action="store_true", help="pull and time-line only; launch no retrospective")
    r.add_argument("--dry-run", action="store_true", help="list the cycles a run would take on; write nothing")
    r.add_argument("--audit-dir", type=Path, default=agent_usage.default_audit_dir(),
                   help="ccc audit dir (default ~/.local/state/ccc/audit)")
    r.add_argument("--agents-config", type=Path,
                   help=f"agents config for the retrospective (default <ccc-dir>/configs/{RETRO_VARIANT}/default.toml, "
                        "else the only file there)")
    u = sub.add_parser("rollup", help="total run cost across retrospected cycles, by run and episode keys")
    u.add_argument("roots", nargs="+", type=Path, metavar="ROOT", help="an ADR directory tree")
    u.add_argument("--by", type=parse_by, default=("agent", "step"),
                   help=f"comma-separated grouping keys (default agent,step): {', '.join(RUN_KEYS + EPISODE_KEYS)}")
    u.add_argument("--since", type=agent_usage.parse_date, help="only cycles whose first run is at or after this date")
    u.add_argument("--csv", action="store_true", help="CSV instead of a markdown table")
    args = ap.parse_args(argv)
    if args.command == "run":
        return cmd_run(args)
    if args.command == "rollup":
        return cmd_rollup(args)
    return 2


if __name__ == "__main__":
    sys.exit(main())
