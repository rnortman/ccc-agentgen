from __future__ import annotations

import argparse
import importlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"

sys.path.insert(0, str(SCRIPTS))
au = importlib.import_module("agent_usage")
ct = importlib.import_module("cache_ttl_model")

MODEL = "claude-opus-5"  # $5 input, $25 output, $0.50 cache read per million


def ts(sec: int) -> str:
    return f"2026-12-01T10:{sec // 60:02d}:{sec % 60:02d}.000Z" if sec < 3600 else \
        f"2026-12-01T{10 + sec // 3600:02d}:{sec % 3600 // 60:02d}:{sec % 60:02d}.000Z"


def dt(sec: int) -> datetime:
    return datetime.fromisoformat(ts(sec).replace("Z", "+00:00"))


def api(sec: int, ttl: str | None = "1h", model: str = MODEL) -> dict:
    d = {"type": "api-request", "timestamp": ts(sec), "params": {"model": model}}
    if ttl is not None:
        d["cacheControl"] = [{"value": {"type": "ephemeral", "ttl": ttl}}]
    return d


def resp(mid: str, sec: int, model: str = MODEL, *, inp: int = 10, read: int = 0,
         w5: int = 0, w1: int = 0, out: int = 10, content=None) -> dict:
    usage = {"input_tokens": inp, "output_tokens": out, "cache_read_input_tokens": read,
             "cache_creation_input_tokens": w5 + w1,
             "cache_creation": {"ephemeral_5m_input_tokens": w5, "ephemeral_1h_input_tokens": w1}}
    return {"type": "assistant", "timestamp": ts(sec), "requestId": "req_" + mid,
            "entrypoint": "sdk-cli",
            "message": {"id": mid, "model": model, "usage": usage, "content": content or []}}


def setting(name: str) -> dict:
    return {"type": "agent-setting", "agentSetting": name}


def tool_result(tid: str) -> dict:
    return {"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": tid, "content": "ok"}]}}


def write(path: Path, lines: list) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(x, separators=(",", ":")) + "\n" for x in lines))
    return path


def subagent(root: Path, project: str, session: str, name: str, agent_type: str, lines: list) -> Path:
    path = write(root / project / session / "subagents" / f"{name}.jsonl", lines)
    path.with_suffix(".meta.json").write_text(json.dumps({"agentType": agent_type}))
    return path


def cost(inp=0, w5=0, w1=0, read=0, out=0) -> float:
    """claude-opus-5 list price of these token counts, in dollars."""
    return (inp * 5 + w5 * 6.25 + w1 * 10 + read * 0.5 + out * 25) / 1e6


# agent_usage


@pytest.fixture
def usage_tree(tmp_path):
    root = tmp_path / "projects"
    # The original of m-shared is in s-b; s-a, first in path order, holds a copy.
    write(root / "proj-a" / "s-b.jsonl", [
        setting("bravo"),
        api(0), resp("m-shared", 2, inp=100),
        api(10), resp("m-b2", 12, inp=7, out=3),
    ])
    write(root / "proj-a" / "s-a.jsonl", [
        setting("alpha"),
        resp("m-shared", 2, inp=100),
        api(20), resp("m-a1", 22, inp=1, w1=50, read=40, out=2),
        api(30), resp("m-a1", 22, inp=1, w1=50, read=40, out=2),
        api(40), resp("m-odd", 42, model="mystery-model", inp=5),
    ])
    subagent(root, "proj-a", "s-a", "agent-x", "helper", [
        api(50), resp("m-sub", 52, inp=4, out=4),
    ])
    write(root / "proj-b" / "s-c.jsonl", [
        {"type": "user", "entrypoint": "cli", "message": {"content": "hi"}},
        api(3700), resp("m-late", 3702, inp=9),
    ])
    return root


def test_agent_usage_scan_tallies_per_agent_and_model(usage_tree):
    sc = au.scan([usage_tree], None, None, None)
    t = sc.tallies
    assert set(t) == {("alpha", MODEL), ("alpha", "mystery-model"), ("bravo", MODEL),
                      ("task:helper", MODEL), ("(interactive)", MODEL)}
    alpha = t[("alpha", MODEL)]
    assert alpha.requests == 2  # m-shared's copy and m-a1, once
    assert (alpha.input, alpha.cache_write_1h, alpha.cache_read, alpha.output) == (101, 50, 40, 12)
    assert alpha.sessions == {"s-a"}
    assert alpha.cost == pytest.approx(cost(inp=100, out=10) + cost(inp=1, w1=50, read=40, out=2))
    sub = t[("task:helper", MODEL)]
    assert (sub.requests, sub.sessions) == (1, {"s-a"})
    assert t[("(interactive)", MODEL)].requests == 1


def test_agent_usage_cross_file_repeat_goes_to_first_file_in_path_order(usage_tree):
    sc = au.scan([usage_tree], None, None, None)
    bravo = sc.tallies[("bravo", MODEL)]
    assert bravo.requests == 1
    assert bravo.input == 7
    assert sum(t.requests for t in sc.tallies.values()) == 6


def test_agent_usage_unpriced_model_is_counted_without_cost(usage_tree):
    sc = au.scan([usage_tree], None, None, None)
    odd = sc.tallies[("alpha", "mystery-model")]
    assert (odd.requests, odd.unpriced_requests, odd.cost) == (1, 1, 0.0)
    assert dict(sc.unpriced_models) == {"mystery-model": 1}


def test_agent_usage_window_on_response_time(usage_tree):
    sc = au.scan([usage_tree], None, dt(10), dt(3600))
    assert sorted((k, t.requests) for k, t in sc.tallies.items()) == [
        (("alpha", MODEL), 1),
        (("alpha", "mystery-model"), 1),
        (("bravo", MODEL), 1),
        (("task:helper", MODEL), 1),
    ]
    assert au.scan([usage_tree], "proj-b", None, None).tallies.keys() == {("(interactive)", MODEL)}


def test_agent_usage_scanner_as_cycle_retro_uses_it(usage_tree):
    path = usage_tree / "proj-a" / "s-a.jsonl"
    sc = au.Scanner(dt(20), dt(60))
    sc.scan_session_file(path)
    for sub in sorted((path.parent / path.stem / "subagents").glob("*.jsonl")):
        sc.scan_subagent_file(sub, path.stem)
    got = {k: (t.requests, t.input, t.output) for k, t in sc.tallies.items()}
    assert got == {
        ("alpha", MODEL): (1, 1, 2),
        ("alpha", "mystery-model"): (1, 5, 10),
        ("task:helper", MODEL): (1, 4, 4),
    }
    assert sc.bad_lines == 0
    assert ("m-a1", "req_m-a1") in sc.seen


def test_agent_usage_counts_bad_lines(tmp_path):
    path = write(tmp_path / "p" / "s.jsonl", [setting("alpha"), api(0), resp("m1", 1)])
    with path.open("a") as fh:
        fh.write('{"type":"assistant","message":{"usage":')
    sc = au.Scanner(None, None)
    sc.scan_session_file(path)
    assert sc.bad_lines == 1
    assert sc.tallies[("alpha", MODEL)].requests == 1


# cache_ttl_model


def ttl_args(root: Path, **kw) -> argparse.Namespace:
    base = dict(root=[root], project=None, since=None, until=None, by=["agent", "model"])
    base.update(kw)
    return argparse.Namespace(**base)


@pytest.fixture
def ttl_tree(tmp_path):
    root = tmp_path / "projects"
    # A hit 10 minutes after a 1-hour write: a 5-minute TTL would have missed it.
    write(root / "p" / "hit.jsonl", [
        setting("hitter"),
        api(0), resp("h1", 5, w1=1000, content=[
            {"type": "tool_use", "id": "tu1", "name": "Bash", "input": {"command": "sleep 600"}}]),
        tool_result("tu1"),
        api(600), resp("h2", 605, read=1000, w1=100),
    ])
    # A miss 10 minutes after a 5-minute write: a 1-hour TTL would have hit.
    write(root / "p" / "miss.jsonl", [
        setting("misser"),
        api(0, ttl="5m"), resp("x1", 5, w5=1000),
        {"type": "user", "message": {"content": "next please"}},
        api(600, ttl="5m"), resp("x2", 605, w5=1000),
        resp("x-unpaired", 700, w5=999),
        api(900, ttl="5m"),
    ])
    # One request in each remaining gap bucket.
    write(root / "p" / "gaps.jsonl", [
        setting("gapper"),
        api(0), resp("g1", 1),
        api(60), resp("g2", 61),
        api(370), resp("g3", 371),
        api(4400), resp("g4", 4401),
    ])
    return root


def test_cache_ttl_gap_buckets(ttl_tree):
    rows, _causes, _stats = ct.run(ttl_args(ttl_tree))
    assert dict(rows[("gapper", MODEL)].buckets) == {"first": 1, "<5m": 1, "~5m": 1, ">60m": 1}
    assert dict(rows[("hitter", MODEL)].buckets) == {"first": 1, "5-60m": 1}
    assert rows[("misser", MODEL)].requests == 2  # the unpaired response has no send time


def test_cache_ttl_costs_of_a_hit_beyond_the_5_minute_cutoff(ttl_tree):
    rows, _causes, _stats = ct.run(ttl_args(ttl_tree))
    r = rows[("hitter", MODEL)]
    first_1h, first_5m = cost(inp=10, w1=1000, out=10), cost(inp=10, w5=1000, out=10)
    hit = cost(inp=10, read=1000, w1=100, out=10)
    hit_as_5m_miss = cost(inp=10, w5=1100, out=10)
    assert r.actual == pytest.approx(first_1h + hit)
    assert r.cf_1h == pytest.approx(first_1h + hit)
    assert r.cf_5m_lo == pytest.approx(first_5m + hit_as_5m_miss)
    assert r.cf_5m_hi == pytest.approx(first_5m + hit_as_5m_miss)


def test_cache_ttl_costs_of_a_ttl_caused_miss(ttl_tree):
    rows, _causes, _stats = ct.run(ttl_args(ttl_tree))
    r = rows[("misser", MODEL)]
    first_1h, first_5m = cost(inp=10, w1=1000, out=10), cost(inp=10, w5=1000, out=10)
    miss = cost(inp=10, w5=1000, out=10)
    miss_as_1h_hit = cost(inp=10, read=1000, out=10)
    assert r.actual == pytest.approx(first_5m + miss)
    assert r.cf_5m_lo == pytest.approx(first_5m + miss)
    assert r.cf_5m_hi == pytest.approx(first_5m + miss)
    assert r.cf_1h == pytest.approx(first_1h + miss_as_1h_hit)


def test_cache_ttl_causes_and_stats(ttl_tree):
    _rows, causes, stats = ct.run(ttl_args(ttl_tree))
    hit = causes[("hitter", "tool: Bash")]
    assert (hit.n, hit.gaps) == (1, [600.0])
    assert hit.saved_by_1h == pytest.approx(cost(inp=10, w5=1100, out=10) - cost(inp=10, read=1000, w1=100, out=10))
    miss = causes[("misser", "user message")]
    assert miss.n == 1
    assert stats == {"files": 3, "unanswered": 1}


def test_cache_ttl_window_on_start(ttl_tree):
    rows, _causes, _stats = ct.run(ttl_args(ttl_tree, since=dt(60), until=dt(600)))
    assert {k: r.requests for k, r in rows.items()} == {("gapper", MODEL): 2}
    rows, _causes, _stats = ct.run(ttl_args(ttl_tree, since=dt(60)))
    # The first in-window request of a chain keeps its predecessor.
    assert dict(rows[("hitter", MODEL)].buckets) == {"5-60m": 1}
