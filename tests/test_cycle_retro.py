from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "cycle_retro.py"


def _load():
    spec = importlib.util.spec_from_file_location("cycle_retro", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["cycle_retro"] = mod
    spec.loader.exec_module(mod)
    return mod


cr = _load()

NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def fixed_now(monkeypatch):
    monkeypatch.setattr(cr, "now", lambda: NOW)


def ts(day: int, hour: int, minute: int = 0, sec: int = 0) -> str:
    return f"2026-11-{day:02d}T{hour:02d}:{minute:02d}:{sec:02d}.000000000Z"


class World:
    """An audit directory and an ADR tree under tmp_path."""

    def __init__(self, tmp_path: Path):
        self.tmp = tmp_path
        self.audit = tmp_path / "audit"
        self.audit.mkdir()
        self.adr = tmp_path / "adr"
        self.adr.mkdir()
        self.traces: dict[str, list[dict]] = {}

    def cycle(self, name: str) -> Path:
        d = self.adr / name
        d.mkdir(parents=True)
        (d / "request.md").write_text("request\n")
        return d

    def trace(self, trace: str, agents_config: str = "/c/configs/review-chain/default.toml") -> None:
        self.traces.setdefault(trace, [])
        with (self.audit / "traces.jsonl").open("a") as fh:
            fh.write(json.dumps({"trace": trace, "inv": trace, "agents_config": agents_config}) + "\n")

    def run(self, trace: str, inv: str, *, agent: str, start: str, end: str | None,
            parent: str | None = None, cmd: str = "run", session: str | None = None,
            resume: str | None = None, out: str | None = None, cost: float | None = 1.0,
            model: str = "claude-opus-5-5[1M]", native=..., prompt: str = "Mode: draft.",
            transcript: str | None = None, result: str | None = None,
            cache_ttl: str | None = None) -> None:
        self.traces.setdefault(trace, [])
        recs = self.traces[trace]
        recs.append({"t": "start", "ts": start, "inv": inv, "parent": parent, "pid": 1, "cmd": cmd,
                     "agent": agent, "session": resume, "prompt": prompt, "prompt_file": None,
                     "fork": False})
        recs.append({"t": "spawn", "ts": start, "inv": inv, "harness": "claude", "model": model,
                     "effort": "high", "profile": "acct", "auth": "token", "sandbox": None,
                     "agent": agent, "cwd": "/w", "session": session or f"s-{inv}",
                     "selection_notes": ["n"]})
        if cache_ttl is not None:
            recs[-1]["cache_ttl"] = cache_ttl
        if transcript:
            recs.append({"t": "turn", "ts": start, "inv": inv, "session": session,
                         "transcript": transcript})
        if end is None:
            return
        if native is ...:
            native = None if cost is None else {
                "modelUsage": {model: {"canonicalModel": model.split("[")[0], "costUSD": cost}}}
        if result is None:
            result = f"done\n[agent] status=OK result=written out={out or '-'} commit=-"
        recs.append({"t": "end", "ts": end, "inv": inv, "exit": 0, "signal": None,
                     "session": session or f"s-{inv}", "result": result, "error": None,
                     "warnings": [], "native": native, "turns": 3, "duration_ms": 60000})

    def flush(self) -> None:
        for trace, recs in self.traces.items():
            with (self.audit / f"{trace}.jsonl").open("w") as fh:
                for r in recs:
                    fh.write(json.dumps(r) + "\n")

    def main(self, *args: str) -> int:
        self.flush()
        return cr.main(["run", str(self.adr), "--audit-dir", str(self.audit), *args])

    def cycles(self):
        self.flush()
        audit = cr.Audit.load(self.audit)
        return {c.dir.name: c for c in cr.find_cycles([self.adr], audit)}, audit


def runs_of(d: Path) -> dict[str, dict]:
    return {o["inv"]: o for o in map(json.loads, (d / "retro" / "runs.jsonl").read_text().splitlines())}


def simple_cycle(w: World, name: str, trace: str, orch: str, day: int = 10) -> Path:
    d = w.cycle(name)
    w.trace(trace)
    w.run(trace, orch, agent="orchestrator", start=ts(day, 1), end=ts(day, 5), cost=2.0)
    w.run(trace, f"{orch}-d", agent="designer", parent=orch, start=ts(day, 2), end=ts(day, 3),
          out=str(d / "design.md"), model="claude-fable-5-2[1M]", cost=5.0)
    w.run(trace, f"{orch}-r", agent="design-reviewer", parent=orch, start=ts(day, 3), end=ts(day, 4),
          out=str(d / "notes-design-design-reviewer-r1.md"), cost=1.5)
    return d


def test_roots_by_output_paths_without_a_link(tmp_path):
    w = World(tmp_path)
    simple_cycle(w, "c1", "t1", "o1")
    cycles, _ = w.cycles()
    c = cycles["c1"]
    assert c.roots == {"o1": "output-paths"}
    assert c.members == {"o1", "o1-d", "o1-r"}


def test_roots_from_the_link(tmp_path):
    w = World(tmp_path)
    d = simple_cycle(w, "c1", "t1", "o1")
    # A second orchestrator writes into c1 but the link names only o1.
    w.run("t1", "o2", agent="orchestrator", start=ts(10, 6), end=ts(10, 7))
    w.run("t1", "o2-x", agent="judge", parent="o2", start=ts(10, 6), end=ts(10, 7),
          out=str(d / "judge-verdict-design-r1-a1.md"))
    (d / "audit-link.txt").write_text(f"{ts(10, 1)} t1 o1\n{ts(10, 2)} t1 o1\n")
    cycles, _ = w.cycles()
    assert cycles["c1"].roots == {"o1": "link"}
    assert "o2" not in cycles["c1"].members


def test_a_dash_only_link_falls_back_to_output_paths(tmp_path):
    w = World(tmp_path)
    d = simple_cycle(w, "c1", "t1", "o1")
    (d / "audit-link.txt").write_text(f"{ts(10, 1)} - -\n")
    cycles, _ = w.cycles()
    assert cycles["c1"].roots == {"o1": "output-paths"}


def test_session_joins_a_resume_in_another_trace(tmp_path):
    w = World(tmp_path)
    simple_cycle(w, "c1", "t1", "o1")
    w.trace("t2")
    w.run("t2", "o1b", agent="orchestrator", cmd="resume", resume="s-o1", session="s-o1",
          start=ts(11, 1), end=ts(11, 2))
    w.run("t2", "o1b-i", agent="implementer", parent="o1b", start=ts(11, 1), end=ts(11, 2))
    cycles, _ = w.cycles()
    c = cycles["c1"]
    assert c.roots == {"o1": "output-paths", "o1b": "session"}
    assert {"o1b", "o1b-i"} <= c.members


def test_two_cycles_in_one_trace_are_kept_apart(tmp_path):
    w = World(tmp_path)
    simple_cycle(w, "c1", "t1", "o1", day=10)
    simple_cycle(w, "c2", "t1", "o2", day=12)
    cycles, _ = w.cycles()
    assert cycles["c1"].members == {"o1", "o1-d", "o1-r"}
    assert cycles["c2"].members == {"o2", "o2-d", "o2-r"}


def test_a_prior_working_dir_named_in_prompts_does_not_pull_a_cycle_in(tmp_path):
    w = World(tmp_path)
    old = simple_cycle(w, "c1", "t1", "o1", day=10)
    new = w.cycle("c2")
    w.trace("t2")
    w.run("t2", "o2", agent="orchestrator", start=ts(12, 1), end=ts(12, 3))
    w.run("t2", "o2-d", agent="designer", parent="o2", start=ts(12, 1), end=ts(12, 2),
          prompt=f"Earlier cycle: {old}/design.md\n{old}/request.md", out=str(new / "design.md"))
    cycles, _ = w.cycles()
    assert cycles["c1"].members == {"o1", "o1-d", "o1-r"}
    assert cycles["c2"].members == {"o2", "o2-d"}


def test_two_cycles_claiming_one_orchestrator_are_both_reported(tmp_path, capsys):
    w = World(tmp_path)
    simple_cycle(w, "c1", "t1", "o1")
    other = w.cycle("c2")
    (other / "audit-link.txt").write_text(f"{ts(10, 1)} t1 o1\n")
    assert w.main("--no-agent") == 0
    out = capsys.readouterr().out
    assert out.count("conflict") == 2
    assert not (other / "retro").exists()
    assert not (w.adr / "c1" / "retro").exists()


def test_a_cycle_without_records_is_reported(tmp_path, capsys):
    w = World(tmp_path)
    w.cycle("c1")
    w.main("--no-agent")
    assert "no audit records" in capsys.readouterr().out


def test_finished_running_and_dead_members(tmp_path, monkeypatch):
    w = World(tmp_path)
    simple_cycle(w, "c1", "t1", "o1", day=10)
    d2 = w.cycle("c2")
    w.trace("t2")
    w.run("t2", "o2", agent="orchestrator", start=ts(20, 1), end=None)
    w.run("t2", "o2-d", agent="designer", parent="o2", start=ts(20, 1), end=ts(20, 2),
          out=str(d2 / "design.md"))
    cycles, audit = w.cycles()
    assert cr.cycle_state(cycles["c1"], audit, 12) == ("finished", False)
    assert cr.cycle_state(cycles["c2"], audit, 12) == ("finished", True)
    monkeypatch.setattr(cr, "now", lambda: datetime(2026, 11, 20, 10, tzinfo=timezone.utc))
    assert cr.cycle_state(cycles["c2"], audit, 12) == ("running", True)
    assert cr.cycle_state(cycles["c2"], audit, 6) == ("finished", True)


def test_runs_projection_fields(tmp_path):
    w = World(tmp_path)
    d = simple_cycle(w, "c1", "t1", "o1")
    w.run("t1", "o1-x", agent="explorer", parent="o1", start=ts(10, 2), end=ts(10, 3),
          cache_ttl="5m")
    assert w.main("--no-agent") == 0
    runs = runs_of(d)
    assert set(runs) == {"o1", "o1-d", "o1-r", "o1-x"}
    o = runs["o1-d"]
    for k in ("inv", "parent", "cmd", "agent", "prompt", "prompt_file", "session", "fork", "ts",
              "harness", "model", "effort", "cache_ttl", "cwd", "end_ts", "duration_ms", "exit", "signal",
              "error", "result", "native", "turns", "transcript", "trace", "agents_config", "step",
              "cost_usd", "cost_by_family", "cost_source"):
        assert k in o, k
    for k in ("profile", "auth", "selection_notes", "pid"):
        assert k not in o
    assert o["parent"] == "o1" and o["agent"] == "designer" and o["step"] == "design"
    assert "acct" not in (d / "retro" / "runs.jsonl").read_text()
    assert o["agents_config"] == "/c/configs/review-chain/default.toml"
    assert runs["o1"]["root_source"] == "output-paths"
    assert "root_source" not in o
    # A spawn record from a ccc without the setting projects `null`.
    assert o["cache_ttl"] is None
    assert runs["o1-x"]["cache_ttl"] == "5m"


def test_account_usage_and_run_context_are_left_out(tmp_path):
    w = World(tmp_path)
    d = simple_cycle(w, "c1", "t1", "o1")
    usage = {"claude-opus-5-5[1m]": {"canonicalModel": "claude-opus-5-5", "costUSD": 1.0}}
    w.run("t1", "o1-k", agent="explorer", parent="o1", start=ts(10, 2), end=ts(10, 3), native={
        "modelUsage": usage, "total_cost_usd": 1.0, "num_turns": 4, "duration_ms": 9,
        "rate_limit_info": {"unifiedWindows": {"seven_day": {"utilization": 0.31}}},
        "api_error": "x", "api_error_status": 429, "terminal_reason": "y"})
    w.run("t1", "o1-c", agent="explorer", parent="o1", start=ts(10, 2), end=ts(10, 3),
          native={"usage": {"input_tokens": 10}, "rate_limit_info": {}})
    w.traces["t1"][-1]["error"] = ("claude returned an empty result; agent=explorer harness=claude "
                                   "model=m effort=low profile=acct cwd=/w argv=[\"claude\"]")
    w.main("--no-agent")
    runs = runs_of(d)
    assert runs["o1-k"]["native"] == {"modelUsage": usage, "total_cost_usd": 1.0, "num_turns": 4,
                                      "duration_ms": 9}
    assert runs["o1-k"]["cost_usd"] == 1.0
    assert runs["o1-c"]["native"] == {"usage": {"input_tokens": 10}}
    assert runs["o1-c"]["error"] == "claude returned an empty result"
    for name in ("runs.jsonl", "timeline.md"):
        text = (d / "retro" / name).read_text()
        assert "profile=" not in text and "acct" not in text and "rate_limit_info" not in text


@pytest.mark.parametrize("error, kept", [
    ("agent=x harness=claude profile=p", ""),
    ("harness terminated with exit 143; requested SIG15", "harness terminated with exit 143; requested SIG15"),
    ("the prompt is empty", "the prompt is empty"),
    (None, None),
])
def test_public_error(error, kept):
    assert cr.public_error(error) == kept


def test_merge_keeps_runs_whose_audit_records_are_gone(tmp_path):
    w = World(tmp_path)
    d = simple_cycle(w, "c1", "t1", "o1")
    w.main("--no-agent")
    # The audit log loses the designer run; the ADR copy keeps it.
    w.traces["t1"] = [r for r in w.traces["t1"] if r["inv"] != "o1-d"]
    w.main("--no-agent", "--redo")
    runs = runs_of(d)
    assert set(runs) == {"o1", "o1-d", "o1-r"}
    assert runs["o1-d"]["cost_usd"] == 5.0


def test_a_cycle_whose_audit_is_gone_runs_from_runs_jsonl(tmp_path):
    w = World(tmp_path)
    d = simple_cycle(w, "c1", "t1", "o1")
    w.main("--no-agent")
    for f in w.audit.iterdir():
        f.unlink()
    w.traces.clear()
    assert w.main("--no-agent", "--redo") == 0
    assert set(runs_of(d)) == {"o1", "o1-d", "o1-r"}


@pytest.mark.parametrize("out,step", [
    ("/x/dispositions-design-r1-a1.md", "dispositions-design"),
    ("/x/notes-deep-tracer-r2.md", "notes-deep-tracer"),
    ("/x/design-delta-2.md", "design-delta"),
    ("/x/dispositions-triage-3.md", "dispositions-triage"),
    ("/x/exception-r1-i2.md", "exception"),
    ("/x/forester-triage-k1-g1.md", "forester-triage"),
    ("/x/design.md", "design"),
    ("/x/probe-dir/", "probe-dir"),
    (None, None),
])
def test_step_from_out_path(out, step):
    assert cr.step_of(out) == step


def test_step_of_an_existing_directory(tmp_path):
    (tmp_path / "entries-k2").mkdir()
    assert cr.step_of(str(tmp_path / "entries-k2")) == "entries"


@pytest.mark.parametrize("result", [
    "done\n[agent] status=OK result=- out=- commit=abc",
    "no status line here",
    None,
])
def test_no_out_path_gives_no_step(result):
    assert cr.step_of(cr.out_path(result)) is None


def test_the_last_status_line_wins():
    r = "[agent] status=OK result=x out=/a/old-r1.md\nmore\n[agent] status=OK result=y out=/a/new-r2.md\n"
    assert cr.status_fields(r)["result"] == "y"
    assert cr.step_of(cr.out_path(r)) == "new"


def test_cost_from_model_usage_by_family(tmp_path):
    w = World(tmp_path)
    d = w.cycle("c1")
    w.trace("t1")
    w.run("t1", "o1", agent="orchestrator", start=ts(10, 1), end=ts(10, 3), native={"modelUsage": {
        "claude-fable-5-2[1m]": {"canonicalModel": "claude-fable-5-2", "costUSD": 3.0},
        "claude-haiku-4-5": {"costUSD": 0.25},
        "claude-opus-5-5[1m]": {"canonicalModel": "claude-opus-5-5", "costUSD": 1.0},
    }})
    w.run("t1", "o1-x", agent="explorer", parent="o1", start=ts(10, 1), end=ts(10, 2),
          out=str(d / "exploration-1.md"))
    w.main("--no-agent")
    o = runs_of(d)["o1"]
    assert o["cost_source"] == "audit"
    assert o["cost_usd"] == pytest.approx(4.25)
    assert o["cost_by_family"] == {"fable": 3.0, "haiku": 0.25, "opus": 1.0}


def test_codex_and_failed_runs_have_null_cost(tmp_path):
    w = World(tmp_path)
    d = simple_cycle(w, "c1", "t1", "o1")
    w.run("t1", "o1-c", agent="explorer", parent="o1", start=ts(10, 2), end=ts(10, 3),
          native={"usage": {"input_tokens": 10, "output_tokens": 5}}, out=str(d / "exploration-1.md"))
    w.run("t1", "o1-f", agent="judge", parent="o1", start=ts(10, 2), end=ts(10, 3), native=None,
          result="crashed")
    w.main("--no-agent")
    runs = runs_of(d)
    for i in ("o1-c", "o1-f"):
        assert runs[i]["cost_usd"] is None and runs[i]["cost_source"] == "none"


def _transcript(path: Path, entries: list[tuple[str, str, int]]) -> None:
    """Assistant records (timestamp, message id, output tokens) on claude-opus-5-5."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as fh:
        fh.write(json.dumps({"type": "agent-setting", "agentSetting": "orchestrator"}) + "\n")
        for stamp, mid, out in entries:
            fh.write(json.dumps({"type": "assistant", "timestamp": stamp, "requestId": mid,
                                 "message": {"id": mid, "model": "claude-opus-5-5",
                                             "usage": {"output_tokens": out}}}) + "\n")


# claude-opus-5-5 output price: $20 per million tokens.
def usd(tokens: int) -> float:
    return tokens * 20.0 / 1e6


def test_a_session_of_run_resume_and_two_launches_counts_every_turn_once(tmp_path):
    w = World(tmp_path)
    d = w.cycle("c1")
    tr = tmp_path / "projects" / "p" / "S.jsonl"
    _transcript(tr, [
        (ts(10, 1, 30), "m1", 1000),   # the run's turn
        (ts(10, 2, 30), "m2", 2000),   # the resume's turn
        (ts(10, 3, 30), "m3", 4000),   # the first launch
        (ts(10, 3, 40), "m3", 4000),   # the same response, second content block
        (ts(10, 5, 30), "m4", 8000),   # the second launch
    ])
    _transcript(tr.with_suffix("") / "subagents" / "agent-a.jsonl", [(ts(10, 5, 40), "m5", 500)])
    w.trace("t1")
    w.trace("t2")
    w.trace("t3")
    w.run("t1", "o1", agent="orchestrator", start=ts(10, 1), end=ts(10, 2), session="S",
          cost=usd(1000))
    w.run("t1", "o1-d", agent="designer", parent="o1", start=ts(10, 1), end=ts(10, 2),
          out=str(d / "design.md"))
    w.run("t1", "o2", agent="orchestrator", cmd="resume", resume="S", session="S",
          start=ts(10, 2), end=ts(10, 3), cost=usd(2000))
    w.run("t2", "o3", agent="orchestrator", cmd="launch", resume="S", session="S",
          start=ts(10, 3), end=ts(10, 4), native=None, transcript=str(tr))
    # No end record: bounded by nothing later in the session, so unbounded.
    w.run("t3", "o4", agent="orchestrator", cmd="launch", resume="S", session="S",
          start=ts(10, 5), end=None, transcript=str(tr))
    w.main("--no-agent")
    runs = runs_of(d)
    assert runs["o3"]["cost_source"] == "transcript"
    assert runs["o3"]["cost_usd"] == pytest.approx(usd(4000))
    assert runs["o4"]["cost_usd"] == pytest.approx(usd(8500))
    total = sum(runs[i]["cost_usd"] for i in ("o1", "o2", "o3", "o4"))
    assert total == pytest.approx(usd(1000 + 2000 + 4000 + 8000 + 500))


def test_a_launch_with_no_end_is_bounded_by_the_next_invocations_start(tmp_path):
    w = World(tmp_path)
    d = w.cycle("c1")
    tr = tmp_path / "projects" / "p" / "S.jsonl"
    _transcript(tr, [(ts(10, 1, 30), "m1", 1000), (ts(10, 2, 30), "m2", 2000)])
    w.trace("t1")
    w.run("t1", "o1", agent="orchestrator", cmd="launch", session="S", start=ts(10, 1), end=None,
          transcript=str(tr))
    w.run("t1", "o1-d", agent="designer", parent="o1", start=ts(10, 1), end=ts(10, 2),
          out=str(d / "design.md"))
    w.run("t1", "o2", agent="orchestrator", cmd="resume", resume="S", session="S",
          start=ts(10, 2), end=ts(10, 3), cost=usd(2000))
    w.main("--no-agent")
    assert runs_of(d)["o1"]["cost_usd"] == pytest.approx(usd(1000))


def test_a_missing_transcript_leaves_cost_null_and_a_written_figure_stays(tmp_path):
    w = World(tmp_path)
    d = w.cycle("c1")
    tr = tmp_path / "projects" / "p" / "S.jsonl"
    _transcript(tr, [(ts(10, 1, 30), "m1", 1000)])
    w.trace("t1")
    w.run("t1", "o1", agent="orchestrator", cmd="launch", session="S", start=ts(10, 1),
          end=ts(10, 2), native=None, transcript=str(tr))
    w.run("t1", "o1-d", agent="designer", parent="o1", start=ts(10, 1), end=ts(10, 2),
          out=str(d / "design.md"))
    w.main("--no-agent")
    assert runs_of(d)["o1"]["cost_usd"] == pytest.approx(usd(1000))
    tr.unlink()
    w.main("--no-agent", "--redo")
    assert runs_of(d)["o1"]["cost_usd"] == pytest.approx(usd(1000))
    (d / "retro" / "runs.jsonl").unlink()
    w.main("--no-agent", "--redo")
    assert runs_of(d)["o1"]["cost_usd"] is None


def test_timeline_rows_order_nesting_and_totals(tmp_path):
    w = World(tmp_path)
    d = simple_cycle(w, "c1", "t1", "o1")
    w.run("t1", "o1-x", agent="explorer", parent="o1-d", start=ts(10, 2, 30), end=ts(10, 2, 40),
          out=str(d / "exploration-1.md"), cost=0.5,
          prompt=f"Write your report to {d}/exploration-1.md.\nRead {d}/request.md and {d}/probe-<name>.md")
    w.run("t1", "o1-c", agent="explorer", parent="o1", start=ts(10, 3, 1), end=ts(10, 3, 5),
          native={"usage": {}}, out=str(d / "exploration-2.md"))
    w.main("--no-agent")
    text = (d / "retro" / "timeline.md").read_text()
    assert "API list prices" in text
    assert "- Variant: review-chain/default" in text
    assert "- Runs: 5; runs with unknown cost: 1" in text
    assert "- Total: $9.00; by model family: fable $5.00, opus $4.00" in text
    assert "- By agent: designer $5.00, orchestrator $2.00, design-reviewer $1.50, explorer $0.50" in text
    rows = [line for line in text.splitlines() if line.startswith("| ") and line[2].isdigit()]
    assert [r.split(" | ")[1] for r in rows] == ["o1", "o1-d", "o1-x", "o1-r", "o1-c"]
    cells = rows[2].split(" | ")
    assert cells[4] == "designer" and cells[5] == "· · explorer" and cells[6] == "exploration"
    assert cells[13].startswith("Write your report to")
    assert cells[14] == "exploration-1.md, request.md"
    assert cells[15:18] == ["OK", "written", "exploration-1.md |"]
    assert rows[1].split(" | ")[11] == "5.00"  # the designer's Fable cost
    assert rows[4].split(" | ")[10] == "?"


def test_selection_default_redo_only_since_limit(tmp_path, capsys):
    w = World(tmp_path)
    d1 = simple_cycle(w, "c1", "t1", "o1", day=10)
    d2 = simple_cycle(w, "c2", "t2", "o2", day=12)
    d3 = simple_cycle(w, "c3", "t3", "o3", day=14)
    w.main("--no-agent", "--only", str(d2))
    assert (d2 / "retro" / "runs.jsonl").exists()
    assert not (d1 / "retro").exists() and not (d3 / "retro").exists()
    w.main("--no-agent", "--since", "2026-11-13")
    assert (d3 / "retro").exists() and not (d1 / "retro").exists()
    w.main("--no-agent", "--limit", "1")
    assert (d1 / "retro").exists()
    # A cycle with meta.json is done: skipped unless --redo.
    (d1 / "retro" / "meta.json").write_text("{}")
    (d1 / "retro" / "timeline.md").unlink()
    capsys.readouterr()
    w.main("--no-agent")
    assert not (d1 / "retro" / "timeline.md").exists()
    w.main("--no-agent", "--redo")
    assert (d1 / "retro" / "timeline.md").exists()


def test_dry_run_writes_nothing(tmp_path, capsys):
    w = World(tmp_path)
    d = simple_cycle(w, "c1", "t1", "o1")
    assert w.main("--dry-run") == 0
    assert not (d / "retro").exists()
    assert "would run" in capsys.readouterr().out


def test_dry_run_lists_run_count_and_cost(tmp_path, capsys):
    w = World(tmp_path)
    simple_cycle(w, "c1", "t1", "o1")
    w.main("--dry-run")
    assert "3 runs, $8.50 (0 unknown)" in capsys.readouterr().out


def test_a_run_inside_a_git_repository_leaves_index_and_head_alone(tmp_path):
    w = World(tmp_path)
    d = simple_cycle(w, "c1", "t1", "o1")
    git = ["git", "-C", str(w.adr)]
    ident = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                "GIT_COMMITTER_EMAIL": "t@t"}
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")} | ident
    subprocess.run([*git, "init", "-q"], check=True, env=env)
    subprocess.run([*git, "add", "-A"], check=True, env=env)
    subprocess.run([*git, "commit", "-qm", "c"], check=True, env=env)

    def state():
        head = subprocess.run([*git, "rev-parse", "HEAD"], capture_output=True, text=True, env=env).stdout
        idx = subprocess.run([*git, "ls-files", "--stage"], capture_output=True, text=True, env=env).stdout
        return head, idx

    before = state()
    w.main("--no-agent")
    assert (d / "retro" / "runs.jsonl").exists()
    assert state() == before


STUB = '''#!{python}
import json, os, sys
d = os.environ["STUB_DIR"]
log = os.path.join(d, "calls.jsonl")
n = sum(1 for _ in open(log)) if os.path.exists(log) else 0
with open(log, "a") as fh:
    fh.write(json.dumps({{"argv": sys.argv[1:], "stdin": sys.stdin.read(), "cwd": os.getcwd(),
                         "env": {{k: os.environ.get(k) for k in
                                 ("CCC_AGENTS_CONFIG", "CCC_TRACE_ID", "CCC_PARENT_INVOCATION_ID")}}}}) + "\\n")
plan = json.load(open(os.path.join(d, "plan.json")))
step = plan[n] if n < len(plan) else plan[-1]
for rel, text in step.get("files", {{}}).items():
    with open(os.path.join(os.getcwd(), rel), "w") as fh:
        fh.write(text)
if step.get("exit", 0):
    sys.stderr.write(step.get("stderr", "boom") + "\\n")
    sys.exit(step["exit"])
result = step.get("result", "done\\n[cycle-retrospective] status=OK result=written out=x commit=-")
print(json.dumps({{"session": step.get("session", "rs-1"), "model": "claude-opus-5-5[1M]",
                  "result": result,
                  "native": {{"modelUsage": {{"claude-opus-5-5": {{"costUSD": step.get("cost", 0.5)}}}}}}}}))
'''

RUBRIC = """# cycle-retrospective

## Causes

- `pedantic-finding`: a finding with no consequence.
- `gate-churn`: a gate sent a document back.

## The narrative
"""


class Agent:
    """A stub `ccc` first on PATH, a deployed cycle-retro config, and the calls it got."""

    def __init__(self, tmp_path: Path, monkeypatch):
        self.dir = tmp_path / "stub"
        (self.dir / "bin").mkdir(parents=True)
        ccc = self.dir / "bin" / "ccc"
        ccc.write_text(STUB.format(python=sys.executable))
        ccc.chmod(0o755)
        monkeypatch.setenv("PATH", f"{self.dir / 'bin'}{os.pathsep}{os.environ['PATH']}")
        monkeypatch.setenv("STUB_DIR", str(self.dir))
        monkeypatch.setenv("CCC_TRACE_ID", "outer-trace")
        monkeypatch.setenv("CCC_PARENT_INVOCATION_ID", "outer-inv")
        self.cfg_home = tmp_path / "xdg"
        monkeypatch.setenv("XDG_CONFIG_HOME", str(self.cfg_home))
        self.ccc_dir = self.cfg_home / "ccc"
        self.agents = self.ccc_dir / "agents" / "cycle-retro"
        self.agents.mkdir(parents=True)
        self.rubric(RUBRIC)
        self.configs = self.ccc_dir / "configs" / "cycle-retro"
        self.configs.mkdir(parents=True)
        self.config("default")
        self.plan([{}])

    def rubric(self, text: str) -> None:
        (self.agents / "cycle-retrospective.md").write_text(text)

    def config(self, name: str) -> Path:
        p = self.configs / f"{name}.toml"
        p.write_text(f'agents_dir = "{self.agents}"\n')
        return p

    def plan(self, steps: list[dict]) -> None:
        (self.dir / "plan.json").write_text(json.dumps(steps))
        (self.dir / "calls.jsonl").unlink(missing_ok=True)

    def calls(self) -> list[dict]:
        p = self.dir / "calls.jsonl"
        return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


@pytest.fixture
def agent(tmp_path, monkeypatch):
    return Agent(tmp_path, monkeypatch)


IDS = ("aaaa1111-0000", "bbbb2222-0000", "cccc3333-0000", "dddd4444-0000")


def long_cycle(w: World, name: str, trace: str, day: int = 10, prefix: str = "",
               config: str = "/x/configs/review-chain/astra.toml") -> Path:
    """An orchestrator, a Fable designer, an Opus reviewer and a Codex run, all with 8+ char ids."""
    o, d_, r, x = (prefix + i for i in IDS)
    d = w.cycle(name)
    w.trace(trace, config)
    w.run(trace, o, agent="orchestrator", start=ts(day, 1), end=ts(day, 5), cost=2.0)
    w.run(trace, d_, agent="designer", parent=o, start=ts(day, 2), end=ts(day, 3),
          out=str(d / "design.md"), model="claude-fable-5-2[1M]", cost=5.0)
    w.run(trace, r, agent="design-reviewer", parent=o, start=ts(day, 3), end=ts(day, 4),
          out=str(d / "notes-design-design-reviewer-r1.md"), cost=1.5)
    w.run(trace, x, agent="judge", parent=o, start=ts(day, 4), end=ts(day, 4, 30), cost=None,
          model="gpt-6-sol", out=str(d / "judge-verdict-design-r1-a1.md"))
    return d


def episode(id_: str, runs: list[str], **kw) -> dict:
    e = {"id": id_, "title": "design", "runs": runs, "trigger": "scheduled", "trigger_ref": None,
         "value": "deliverable", "avoidable": "none", "avoidable_runs": [], "cause": None,
         "role": None, "template_ref": None, "model_fit": "needed", "cheaper_model": None,
         "evidence": [{"path": "design.md", "quote": "Proposed approach"}], "confidence": "high",
         "note": "The design."}
    return e | kw


def avoidable(id_: str, runs: list[str], av: list[str], **kw) -> dict:
    base = {"avoidable": "part" if set(av) != set(runs) else "all", "avoidable_runs": av,
            "value": "no-change", "cause": "pedantic-finding", "role": "design-reviewer",
            "template_ref": "design-reviewer.md \"Findings\"", "trigger": "reviewer-finding"}
    return episode(id_, runs, **(base | kw))


def writes(*episodes: dict, narrative: str = "# Retro\n") -> dict:
    return {"files": {"retro/retrospective.md": narrative,
                      "retro/episodes.jsonl": "".join(json.dumps(e) + "\n" for e in episodes)}}


GOOD = (episode("e1", ["bbbb2222"]),
        avoidable("e2", ["cccc3333", "dddd4444"], ["cccc3333"]))


def test_run_launches_the_agent_and_completes_the_records(tmp_path, agent):
    w = World(tmp_path)
    chain_config = agent.ccc_dir / "configs" / "review-chain" / "astra.toml"
    chain_config.parent.mkdir(parents=True)
    chain_config.write_text(f'agents_dir = "{tmp_path}/defs/review-chain"\n')
    d = long_cycle(w, "c1", "t1", config=str(chain_config))
    agent.plan([writes(*GOOD) | {"cost": 0.75}])
    assert w.main() == 0
    [call] = agent.calls()
    assert call["argv"] == ["run", "cycle-retrospective", "--cwd", str(d), "--json", "--prompt-file", "-"]
    assert call["env"] == {"CCC_AGENTS_CONFIG": str(agent.configs / "default.toml"),
                           "CCC_TRACE_ID": None, "CCC_PARENT_INVOCATION_ID": None}
    assert call["stdin"].splitlines() == [
        f"Working dir: {d}",
        f"Runs: {d}/retro/runs.jsonl",
        f"Timeline: {d}/retro/timeline.md",
        f"Agent definitions: {tmp_path}/defs/review-chain",
        f"Narrative target: {d}/retro/retrospective.md",
        f"Episode records target: {d}/retro/episodes.jsonl",
    ]
    rubric = hashlib.sha256(RUBRIC.encode()).hexdigest()
    e1, e2 = map(json.loads, (d / "retro" / "episodes.jsonl").read_text().splitlines())
    assert e1["runs"] == ["bbbb2222"]
    assert e1["cost_usd"] == 5.0 and e1["cost_by_family"] == {"fable": 5.0}
    assert e1["cost_by_agent"] == {"designer": 5.0}
    assert e1["avoidable_usd"] == 0.0 and e1["avoidable_by_family"] == {}
    assert e1["cycle"] == str(d) and e1["variant"] == "review-chain/astra"
    assert e1["first_ts"] == ts(10, 2) and e1["rubric"] == rubric
    assert e2["cost_usd"] == 1.5 and e2["unknown_cost_runs"] == 1
    assert e2["cost_by_agent"] == {"design-reviewer": 1.5}
    assert e2["avoidable_usd"] == 1.5 and e2["avoidable_by_family"] == {"opus": 1.5}
    meta = json.loads((d / "retro" / "meta.json").read_text())
    assert meta["rubric"] == rubric
    pairs = sorted(f"{o['inv']} {o.get('end_ts') or '-'}" for o in runs_of(d).values())
    assert meta["run_set"] == hashlib.sha256("\n".join(pairs).encode()).hexdigest()
    assert meta["cost_usd"] == 8.5 and meta["unknown_cost_runs"] == 1
    assert meta["cost_by_family"] == {"opus": 3.5, "fable": 5.0}
    assert meta["unexamined_usd"] == 2.0  # the orchestrator's own run is in no episode
    assert meta["avoidable_usd"] == 1.5 and meta["episodes"] == 2
    assert meta["retrospective"] == {"session": "rs-1", "model": "claude-opus-5-5[1M]", "cost_usd": 0.75}
    assert meta["agents_config"] == str(agent.configs / "default.toml")


def test_no_agent_launches_nothing_and_writes_no_meta(tmp_path, agent):
    w = World(tmp_path)
    d = long_cycle(w, "c1", "t1")
    assert w.main("--no-agent") == 0
    assert agent.calls() == []
    assert (d / "retro" / "timeline.md").exists()
    assert not (d / "retro" / "meta.json").exists()


def test_the_only_config_is_used_without_a_default(tmp_path, agent):
    w = World(tmp_path)
    long_cycle(w, "c1", "t1")
    (agent.configs / "default.toml").unlink()
    only = agent.config("astra")
    agent.plan([writes(*GOOD)])
    assert w.main() == 0
    assert agent.calls()[0]["env"]["CCC_AGENTS_CONFIG"] == str(only)


def test_several_configs_and_no_default_stop_before_any_launch(tmp_path, agent, capsys):
    w = World(tmp_path)
    long_cycle(w, "c1", "t1")
    (agent.configs / "default.toml").unlink()
    agent.config("a")
    agent.config("b")
    assert w.main() == 1
    assert "--agents-config" in capsys.readouterr().err
    assert agent.calls() == []


def test_an_explicit_agents_config_wins(tmp_path, agent):
    w = World(tmp_path)
    long_cycle(w, "c1", "t1")
    other = agent.config("other")
    agent.plan([writes(*GOOD)])
    assert w.main("--agents-config", str(other)) == 0
    assert agent.calls()[0]["env"]["CCC_AGENTS_CONFIG"] == str(other)


@pytest.mark.parametrize("step", [
    {"exit": 1},
    {"exit": 3},
    {"result": "no\n[cycle-retrospective] status=ESCALATE result=- out=-"},
    {"result": "no status line"},
])
def test_a_failed_launch_leaves_no_meta_and_the_batch_goes_on(tmp_path, agent, step, capsys):
    w = World(tmp_path)
    d1 = long_cycle(w, "c1", "t1")
    d2 = long_cycle(w, "c2", "t2", day=12, prefix="z")
    agent.plan([step, writes(*(dict(e, runs=["z" + r[:7] for r in e["runs"]],
                                   avoidable_runs=["z" + r[:7] for r in e["avoidable_runs"]])
                               for e in GOOD))])
    assert w.main() == 1
    assert not (d1 / "retro" / "meta.json").exists()
    assert (d2 / "retro" / "meta.json").exists()
    assert f"failed     {d1}" in capsys.readouterr().out


def test_a_usage_limit_ends_the_batch(tmp_path, agent, capsys):
    w = World(tmp_path)
    d1 = long_cycle(w, "c1", "t1")
    long_cycle(w, "c2", "t2", day=12, prefix="z")
    agent.plan([{"exit": 4, "stderr": "limit reached"}])
    assert w.main() == 4
    assert len(agent.calls()) == 1
    assert not (d1 / "retro" / "meta.json").exists()
    out = capsys.readouterr()
    assert "usage limit" in out.err and f"failed     {d1}" in out.out


RUNS = [{"inv": i, "cost_usd": 1.0} for i in IDS]
CAUSES = ("pedantic-finding", "gate-churn")


def check(*episodes) -> list[str]:
    import tempfile
    with tempfile.TemporaryDirectory() as t:
        p = Path(t) / "episodes.jsonl"
        p.write_text("".join((e if isinstance(e, str) else json.dumps(e)) + "\n" for e in episodes))
        return cr.check_episodes(p, RUNS, CAUSES)[1]


def test_good_records_pass():
    assert check(*GOOD) == []
    assert check(avoidable("e1", ["bbbb2222"], ["bbbb2222"], cause="other: stale lock")) == []
    assert check(episode("e1", ["bbbb2222-0000"], model_fit="cheaper-would-do", cheaper_model="opus")) == []


@pytest.mark.parametrize("bad, words", [
    ("{not json", "not JSON"),
    ("[1]", "not a JSON object"),
    ({k: v for k, v in episode("e1", ["bbbb2222"]).items() if k != "note"}, "missing note"),
    (episode("e1", ["bbbb2222"], cost_usd=3), "fields not in the record: cost_usd"),
    (episode("x1", ["bbbb2222"]), "`id`"),
    (episode("e1", []), "`runs` is not a non-empty list"),
    (episode("e1", ["bbbb"]), "does not name exactly one run"),
    (episode("e1", ["eeee5555"]), "does not name exactly one run"),
    (episode("e1", ["bbbb2222"], trigger="hunch"), "`trigger`"),
    (episode("e1", ["bbbb2222"], value="great"), "`value`"),
    (episode("e1", ["bbbb2222"], confidence="sure"), "`confidence`"),
    (episode("e1", ["bbbb2222"], avoidable_runs=["bbbb2222"]), "not empty for `avoidable: none`"),
    (episode("e1", ["bbbb2222"], cause="gate-churn"), "`cause` is not null"),
    (avoidable("e1", ["bbbb2222"], ["cccc3333"]), "not a subset of `runs`"),
    (avoidable("e1", ["bbbb2222", "cccc3333"], ["bbbb2222"], avoidable="all"), "not all of `runs`"),
    (avoidable("e1", ["bbbb2222"], ["bbbb2222"], avoidable="part"), "not a part of `runs`"),
    (avoidable("e1", ["bbbb2222"], ["bbbb2222"], cause="vibes"), "`cause` 'vibes'"),
    (avoidable("e1", ["bbbb2222"], ["bbbb2222"], role=None), "`role` is not a non-empty string"),
    (episode("e1", ["bbbb2222"], model_fit="cheaper-would-do"), "`cheaper_model` is not opus"),
    (episode("e1", ["bbbb2222"], cheaper_model="haiku"), "`cheaper_model` is not null"),
    (episode("e1", ["bbbb2222"], evidence=[{"path": "x"}]), "`evidence`"),
    (episode("e1", ["bbbb2222"], note="Cost $12 for nothing."), "`note` holds a dollar figure ($1…)"),
    (episode("e1", ["bbbb2222"], title="$5 loop"), "`title` holds a dollar figure"),
    (avoidable("e1", ["bbbb2222"], ["bbbb2222"], cause="other: $3 spin"), "`cause` holds a dollar figure"),
    (episode("e1", ["bbbb2222"], avoidable="maybe"), "`avoidable` is 'maybe'"),
    (episode("e1", ["bbbb2222"], model_fit="eh"), "`model_fit` is 'eh'"),
    (episode("e1", ["bbbb2222"], title=""), "`title` is not a non-empty string"),
    (episode("e1", ["bbbb2222"], title=3), "`title` is not a non-empty string"),
    (episode("e1", ["bbbb2222"], trigger_ref=3), "`trigger_ref` is not a string or null"),
    (episode("e1", ["bbbb2222"], avoidable_runs="x"), "`avoidable_runs` is not a list"),
    (episode("e1", ["bbbb2222"], note=None), "`note` is not a string"),
    (avoidable("e1", ["bbbb2222"], ["bbbb2222"], template_ref=None), "`template_ref` is not a non-empty"),
    (avoidable("e1", ["bbbb2222"], ["bbbb2222"], cause="other: "), "`cause` 'other: '"),
])
def test_each_record_rule(bad, words):
    errors = check(bad)
    assert any(words in e for e in errors), errors


def test_quoted_evidence_may_hold_a_dollar_sign():
    quote = [{"path": "x.md", "quote": "awk '{print $1}' costs $12"}]
    assert check(episode("e1", ["bbbb2222"], evidence=quote, template_ref=None, trigger_ref="a $2.md")) == []


def test_an_ambiguous_reference_names_no_run(tmp_path):
    ids = ["abcd1234-0001", "abcd1234-0002"]
    assert cr.resolve_run("abcd1234", ids) is None
    assert cr.resolve_run("abcd1234-0002", ids) == "abcd1234-0002"
    path = tmp_path / "episodes.jsonl"
    path.write_text(json.dumps(episode("e1", ["abcd1234"])) + "\n")
    errors = cr.check_episodes(path, [{"inv": i} for i in ids], CAUSES)[1]
    assert errors == ["e1: `runs` entry 'abcd1234' does not name exactly one run of the cycle"]


def test_a_repeated_avoidable_run_is_counted_once(tmp_path, agent):
    w = World(tmp_path)
    d = long_cycle(w, "c1", "t1")
    rep = avoidable("e1", ["bbbb2222", "cccc3333"], ["bbbb2222", "bbbb2222-0000", "bbbb2222"])
    agent.plan([writes(rep)])
    assert w.main() == 0
    [e1] = map(json.loads, (d / "retro" / "episodes.jsonl").read_text().splitlines())
    assert e1["cost_usd"] == 6.5
    assert e1["avoidable_usd"] == 5.0 and e1["avoidable_by_family"] == {"fable": 5.0}
    assert json.loads((d / "retro" / "meta.json").read_text())["avoidable_usd"] == 5.0


def test_a_run_in_two_episodes_and_a_reused_id_fail():
    errors = check(episode("e1", ["bbbb2222"]), episode("e1", ["bbbb2222", "cccc3333"]))
    assert any("used twice" in e for e in errors)
    assert any("run bbbb2222 is also in e1" in e for e in errors)


def test_an_empty_or_missing_file_fails(tmp_path):
    assert check() == ["episodes.jsonl holds no episode"]
    assert cr.check_episodes(tmp_path / "none.jsonl", RUNS, CAUSES)[1] == ["none.jsonl was not written"]


def test_the_cause_list_is_read_from_the_deployed_rubric():
    assert cr.causes_of(RUBRIC) == CAUSES
    assert cr.causes_of("# no causes\n") == ()


def test_a_rubric_with_no_cause_list_stops_the_batch(tmp_path, agent, capsys):
    w = World(tmp_path)
    long_cycle(w, "c1", "t1")
    agent.rubric(RUBRIC.replace("## Causes", "## Reasons"))
    assert w.main() == 1
    assert "no cause list under '## Causes'" in capsys.readouterr().err
    assert agent.calls() == []


def _rendered_rubric() -> str:
    from agentgen.model import load_variant
    from agentgen.render import render_variant
    root = SCRIPT.parent.parent
    [role] = render_variant(root / "templates", load_variant(root / "variants" / "cycle-retro.toml"))
    return role.body


def test_the_script_vocabulary_matches_the_rendered_template():
    body = _rendered_rubric()
    causes = cr.causes_of(body)
    partial = (SCRIPT.parent.parent / "templates" / "partials" / "retro-causes.md.j2").read_text()
    assert causes and list(causes) == re.findall(r"^- `([^`]+)`:", partial, re.M)
    table = body[body.index("## The episode records"):]
    rows = dict(re.findall(r"^\| `([a-z_]+)` \| (.*) \|$", table, re.M))
    assert tuple(rows) == cr.EPISODE_FIELDS

    def values(field: str) -> set[str]:
        return set(re.findall(r"`([^`]+)`", rows[field].split(" when ")[0]))

    assert values("trigger") == cr.TRIGGERS
    assert values("value") == cr.VALUES
    assert values("avoidable") == cr.AVOIDABLE
    assert values("model_fit") == cr.MODEL_FITS
    assert values("cheaper_model") == cr.CHEAPER
    assert values("confidence") == cr.CONFIDENCE
    flat = " ".join(table.split())
    start = flat.index("Write no dollar figure of your own")
    rule = flat[start : flat.index(".", start)]
    assert tuple(re.findall(r"`([^`]+)`", rule)) == cr.OWN_WORDS


def test_bad_records_get_one_repair_resume(tmp_path, agent):
    w = World(tmp_path)
    d = long_cycle(w, "c1", "t1")
    bad = episode("e1", ["bbbb2222"], trigger="hunch")
    agent.plan([writes(bad) | {"session": "rs-9", "cost": 1.0}, writes(*GOOD) | {"cost": 0.25}])
    assert w.main() == 0
    first, repair = agent.calls()
    assert repair["argv"] == ["resume", "rs-9", "--json", "--prompt-file", "-"]
    assert repair["cwd"] == str(d)
    assert repair["env"]["CCC_TRACE_ID"] is None
    assert repair["stdin"].startswith(first["stdin"])
    assert "e1: `trigger` is 'hunch'" in repair["stdin"]
    meta = json.loads((d / "retro" / "meta.json").read_text())
    assert meta["retrospective"]["cost_usd"] == 1.25
    assert meta["episodes"] == 2


def test_a_second_failure_keeps_the_rejected_file_and_writes_no_meta(tmp_path, agent, capsys):
    w = World(tmp_path)
    d = long_cycle(w, "c1", "t1")
    bad = episode("e1", ["bbbb2222"], trigger="hunch")
    agent.plan([writes(bad), writes(bad)])
    assert w.main() == 1
    assert len(agent.calls()) == 2
    assert not (d / "retro" / "meta.json").exists()
    assert not (d / "retro" / "episodes.jsonl").exists()
    assert json.loads((d / "retro" / "episodes.rejected.jsonl").read_text())["trigger"] == "hunch"
    assert "rejected after one repair" in capsys.readouterr().out


def test_a_failed_repair_launch_rejects_the_records(tmp_path, agent, capsys):
    w = World(tmp_path)
    d = long_cycle(w, "c1", "t1")
    agent.plan([writes(episode("e1", ["bbbb2222"], trigger="hunch")), {"exit": 1, "stderr": "refused"}])
    assert w.main() == 1
    assert (d / "retro" / "episodes.rejected.jsonl").exists()
    assert not (d / "retro" / "meta.json").exists()
    out = capsys.readouterr().out
    assert "repair resume failed: ccc exit 1: refused; first-pass errors: e1: `trigger` is 'hunch'" in out
    assert "rejected after one repair" not in out


def test_a_reply_without_a_session_is_not_resumed(tmp_path, agent, capsys):
    w = World(tmp_path)
    d = long_cycle(w, "c1", "t1")
    agent.plan([writes(episode("e1", ["bbbb2222"], trigger="hunch")) | {"session": None}])
    assert w.main() == 1
    assert len(agent.calls()) == 1
    assert (d / "retro" / "episodes.rejected.jsonl").exists()
    assert "repair resume failed: the ccc reply names no session" in capsys.readouterr().out


def test_a_failed_redo_keeps_the_old_retrospective_in_previous(tmp_path, agent):
    w = World(tmp_path)
    d = long_cycle(w, "c1", "t1")
    agent.plan([writes(*GOOD, narrative="# First\n")])
    w.main()
    agent.plan([{"exit": 1}])
    assert w.main("--redo") == 1
    for name in ("meta.json", "episodes.jsonl", "retrospective.md"):
        assert not (d / "retro" / name).exists()
        assert (d / "retro" / "previous" / name).exists()
    assert (d / "retro" / "previous" / "retrospective.md").read_text() == "# First\n"
    assert (d / "retro" / "runs.jsonl").exists()
    agent.plan([{"exit": 1}])
    assert w.main() == 1  # a second failure has nothing to set aside and keeps the first
    assert (d / "retro" / "previous" / "retrospective.md").read_text() == "# First\n"
    agent.plan([writes(*GOOD, narrative="# Second\n")])
    assert w.main() == 0
    assert not (d / "retro" / "previous").exists()
    assert (d / "retro" / "retrospective.md").read_text() == "# Second\n"


def test_stale_redoes_a_changed_rubric_or_run_set_only(tmp_path, agent, capsys):
    w = World(tmp_path)
    d = long_cycle(w, "c1", "t1")
    agent.plan([writes(*GOOD)])
    w.main()
    agent.plan([writes(*GOOD)])
    assert w.main("--stale") == 0
    assert agent.calls() == []  # nothing changed
    agent.rubric(RUBRIC + "\nedited\n")
    capsys.readouterr()
    w.main("--dry-run")
    assert f"stale      {d}" in capsys.readouterr().out
    w.main()
    assert agent.calls() == []  # without --stale it is left alone
    w.main("--stale")
    assert len(agent.calls()) == 1
    meta = json.loads((d / "retro" / "meta.json").read_text())
    assert meta["rubric"] == hashlib.sha256((RUBRIC + "\nedited\n").encode()).hexdigest()
    # The cycle runs on: a new member changes the run set.
    w.run("t1", "eeee5555-0000", agent="judge", parent=IDS[0], start=ts(11, 1), end=ts(11, 2))
    agent.plan([writes(*GOOD)])
    w.main("--stale")
    assert len(agent.calls()) == 1
    assert json.loads((d / "retro" / "meta.json").read_text())["runs"] == 5


def test_redo_and_stale_are_exclusive(tmp_path):
    w = World(tmp_path)
    with pytest.raises(SystemExit):
        w.main("--redo", "--stale")


def test_definitions_dir_is_the_agents_dir_of_a_roots_config(tmp_path):
    free, chain = tmp_path / "free.toml", tmp_path / "chain.toml"
    free.write_text('agents_dir = "/defs/freeform"\n')
    chain.write_text('agents_dir = "/defs/review-chain"\n')
    runs = [{"inv": "a", "agents_config": str(free)},
            {"inv": "b", "root_source": "link", "agents_config": str(chain)}]
    assert cr.definitions_dir(runs) == Path("/defs/review-chain")
    assert cr.definitions_dir([{"inv": "a", "agents_config": str(tmp_path / "gone.toml")}]) is None
    assert cr.definitions_dir([{"inv": "a"}]) is None


@pytest.mark.parametrize(("env", "expected"), [
    ({"XDG_CONFIG_HOME": "/xdg", "HOME": "/h"}, "/xdg/ccc"),
    ({"HOME": "/h"}, "/h/.config/ccc"),
    ({}, "/.config/ccc"),
])
def test_ccc_dir_follows_ccc_rule(monkeypatch, env, expected):
    for var in ("XDG_CONFIG_HOME", "HOME"):
        monkeypatch.delenv(var, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    assert cr.ccc_dir() == Path(expected)


def test_a_relative_config_home_stops(monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", "rel")
    with pytest.raises(cr.Stop, match="XDG_CONFIG_HOME must be an absolute path"):
        cr.ccc_dir()


def test_the_stale_check_prices_nothing(tmp_path, agent, monkeypatch):
    w = World(tmp_path)
    long_cycle(w, "c1", "t1")
    agent.plan([writes(*GOOD)])
    assert w.main() == 0

    def no_pricing(*_a, **_k):
        raise AssertionError("priced a run")

    monkeypatch.setattr(cr, "price", no_pricing)
    assert w.main("--stale") == 0
    assert w.main("--dry-run") == 0


def retro_cycle(root: Path, name: str, runs: list[dict], episodes: list[dict],
                rubric: str = "r1", meta: bool = True) -> Path:
    """A cycle directory with `retro/` files as a finished `run` leaves them."""
    d = root / name
    (d / "retro").mkdir(parents=True)
    (d / "request.md").write_text("request\n")
    (d / "retro" / "runs.jsonl").write_text("".join(json.dumps(o) + "\n" for o in runs))
    (d / "retro" / "episodes.jsonl").write_text("".join(json.dumps(e) + "\n" for e in episodes))
    if meta:
        (d / "retro" / "meta.json").write_text(json.dumps({"rubric": rubric}))
    return d


def rrun(inv: str, agent: str, step: str | None, cost: float | None, fam: str = "opus",
         day: int = 10, model: str = "claude-opus-5-5[1M]") -> dict:
    return {"inv": inv, "agent": agent, "step": step, "cmd": "run", "model": model,
            "ts": ts(day, 1), "cost_usd": cost, "cost_by_family": None if cost is None else {fam: cost},
            "agents_config": "/c/configs/review-chain/default.toml"}


def repisode(id_: str, runs: list[str], av: list[str] | None = None, **kw) -> dict:
    av = av or []
    e = {"id": id_, "title": "t", "runs": [r[:8] for r in runs], "avoidable_runs": [r[:8] for r in av],
         "trigger": "scheduled", "trigger_ref": None, "value": "deliverable",
         "avoidable": "all" if av == runs and av else ("part" if av else "none"),
         "cause": None, "role": None, "template_ref": None, "model_fit": "needed",
         "cheaper_model": None, "evidence": [], "confidence": "high", "note": "n"}
    return e | kw


def rollup_world(tmp_path: Path) -> Path:
    root = tmp_path / "adr"
    root.mkdir(parents=True)
    retro_cycle(root, "c1", [
        rrun("aaaaaaaa-1", "orchestrator", None, 2.0),
        rrun("bbbbbbbb-1", "designer", "design", 5.0, fam="fable", model="claude-fable-5-2[1M]"),
        rrun("cccccccc-1", "designer", "dispositions-triage", 3.0, fam="fable", model="claude-fable-5-2[1M]"),
        rrun("dddddddd-1", "design-reviewer", "notes-design-design-reviewer", 1.0),
        rrun("eeeeeeee-1", "implementer", None, None),
    ], [
        repisode("e1", ["bbbbbbbb-1"], value="deliverable"),
        repisode("e2", ["cccccccc-1", "dddddddd-1"], av=["cccccccc-1"], trigger="reviewer-finding",
                 value="no-change", cause="pedantic-finding", role="design-reviewer",
                 template_ref="design-reviewer.md: \"Findings\"", cost_usd=4.0, avoidable_usd=3.0),
    ])
    retro_cycle(root, "c2", [
        rrun("ffffffff-2", "designer", "dispositions-triage", 4.0, fam="fable", day=20,
             model="claude-fable-5-2[1M]"),
        rrun("11111111-2", "forester", "forester-design", 2.0, day=20),
    ], [
        repisode("e1", ["ffffffff-2", "11111111-2"], av=["ffffffff-2", "11111111-2"],
                 trigger="gate-revision", value="no-change", cause="other: lost lock",
                 role="forester", template_ref="forester.md: \"Gate\"", cost_usd=6.0, avoidable_usd=6.0),
    ])
    retro_cycle(root, "c3", [rrun("22222222-3", "designer", "design", 50.0)], [], meta=False)
    return root


def rollup(capsys, root: Path, *args: str) -> tuple[int, str, str]:
    code = cr.main(["rollup", str(root), *args])
    out, err = capsys.readouterr()
    return code, out, err


def table(out: str) -> list[list[str]]:
    rows = [line for line in out.splitlines() if line.startswith("| ")]
    return [[c.strip() for c in r.strip("|").split(" | ")] for r in rows]


def test_rollup_default_groups_every_run_once_by_agent_and_step(tmp_path, capsys):
    code, out, _ = rollup(capsys, rollup_world(tmp_path))
    assert code == 0
    assert out.startswith("All dollars are API list prices")
    rows = table(out)
    assert rows[0][:9] == ["agent", "step", "cycles", "episodes", "runs", "unknown cost", "cost",
                           "avoidable", "share"]
    assert rows[0][9:] == ["fable", "fable avoidable", "opus", "opus avoidable"]
    body = {(r[0], r[1]): r for r in rows[1:]}
    # c3 has no meta.json: none of its runs count.
    assert ("designer", "design") in body and body[("designer", "design")][6] == "5.00"
    tri = body[("designer", "dispositions-triage")]
    assert tri[2:9] == ["2", "2", "2", "0", "7.00", "7.00", "41.2%"]
    assert body[("implementer", "-")][4:7] == ["1", "1", "0.00"]
    total = rows[-1]
    assert total[0] == "total"
    assert total[2:9] == ["2", "3", "7", "1", "17.00", "9.00", "100.0%"]
    assert total[9:] == ["12.00", "7.00", "5.00", "2.00"]
    costs = [float(r[6]) for r in rows[1:-1]]
    assert costs == sorted(costs, reverse=True)


def test_rollup_runs_in_no_episode_read_unexamined(tmp_path, capsys):
    _, out, _ = rollup(capsys, rollup_world(tmp_path), "--by", "agent,value")
    body = {(r[0], r[1]): r for r in table(out)[1:]}
    assert body[("orchestrator", "(unexamined)")][4:7] == ["1", "0", "2.00"]
    assert body[("implementer", "(unexamined)")][5] == "1"
    assert body[("designer", "no-change")][6:8] == ["7.00", "7.00"]
    assert body[("design-reviewer", "no-change")][6:8] == ["1.00", "0.00"]
    assert body[("designer", "deliverable")][6:8] == ["5.00", "0.00"]


def test_rollup_by_cause_and_role_lists_other_causes_apart(tmp_path, capsys):
    _, out, _ = rollup(capsys, rollup_world(tmp_path), "--by", "cause,role")
    body = {(r[0], r[1]): r for r in table(out)[1:]}
    assert body[("other", "forester")][6:8] == ["6.00", "6.00"]
    assert body[("pedantic-finding", "design-reviewer")][6:8] == ["4.00", "3.00"]
    assert body[("-", "-")][6] == "5.00"
    assert body[("(unexamined)", "(unexamined)")][6] == "2.00"
    assert "Causes outside the list:" in out
    assert "- `other: lost lock`: 1 episodes, $6.00, $6.00 avoidable" in out


def test_rollup_run_keys_model_variant_month(tmp_path, capsys):
    _, out, _ = rollup(capsys, rollup_world(tmp_path), "--by", "month,variant,model")
    body = {tuple(r[:3]): r for r in table(out)[1:]}
    assert body[("2026-11", "review-chain/default", "claude-fable-5-2[1M]")][7] == "12.00"
    assert body[("2026-11", "review-chain/default", "claude-opus-5-5[1M]")][5] == "4"


def test_rollup_warns_on_mixed_rubrics(tmp_path, capsys):
    root = rollup_world(tmp_path)
    (root / "c2" / "retro" / "meta.json").write_text(json.dumps({"rubric": "r2"}))
    _, out, _ = rollup(capsys, root)
    assert "judged on 2 rubrics" in out
    assert "- rubric r1: 1 cycles" in out and "- rubric r2: 1 cycles" in out
    assert out.index("judged on") < out.index("| agent")
    _, out, _ = rollup(capsys, rollup_world(tmp_path / "x"))
    assert "rubrics" not in out


def test_rollup_since_filters_by_the_cycles_first_run(tmp_path, capsys):
    _, out, _ = rollup(capsys, rollup_world(tmp_path), "--since", "2026-11-15")
    total = table(out)[-1]
    assert total[2:7] == ["1", "1", "2", "0", "6.00"]


def test_rollup_csv(tmp_path, capsys):
    import csv
    import io

    _, out, err = rollup(capsys, rollup_world(tmp_path), "--csv", "--by", "cause")
    rows = list(csv.reader(io.StringIO(out)))
    assert rows[0][:8] == ["cause", "cycles", "episodes", "runs", "unknown cost", "cost", "avoidable", "share"]
    assert rows[-1][0] == "total"
    assert {r[0] for r in rows[1:-1]} == {"other", "pedantic-finding", "-", "(unexamined)"}
    assert "other: lost lock" in err
    assert "API list prices" not in out


def test_rollup_rejects_an_unknown_key(tmp_path, capsys):
    with pytest.raises(SystemExit):
        cr.main(["rollup", str(tmp_path), "--by", "agent,colour"])
    assert "colour" in capsys.readouterr().err


def test_rollup_over_a_finished_run(tmp_path, agent, capsys):
    w = World(tmp_path)
    d = long_cycle(w, "c1", "t1")
    agent.plan([writes(*GOOD)])
    assert w.main() == 0
    capsys.readouterr()
    _, out, _ = rollup(capsys, w.adr)
    body = {(r[0], r[1]): r for r in table(out)[1:]}
    assert body[("designer", "design")][3:7] == ["1", "1", "0", "5.00"]
    assert body[("orchestrator", "-")][3] == "0"
    total = table(out)[-1]
    assert total[2:8] == ["1", "2", str(len(runs_of(d))), "1", "8.50", "1.50"]
