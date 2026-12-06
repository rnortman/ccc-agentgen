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
cm = importlib.import_module("cost_model")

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


# Percent per thousand tokens; input is not fitted.
COEF = {"input": None, "cache_write_5m": 2.0, "cache_write_1h": 4.0, "cache_read": 0.1, "output": 10.0}


def cost_model_file(tmp_path: Path, coef: dict | None = None, models: dict | None = None) -> Path:
    window = {"unit": "percent", "tier": "premium", "per_tokens": 1000,
              "models": models if models is not None else {MODEL: dict(COEF, **(coef or {}))}}
    path = tmp_path / "cost-model.json"
    path.write_text(json.dumps({"kind": "cost-model", "format": 1, "created": "2026-12-06T00:00:00Z",
                                "windows": {"seven_day": window}}))
    return path


def quota(inp=0, w5=0, w1=0, read=0, out=0) -> float:
    """COEF's cost of these token counts; input is uncosted."""
    return (w5 * 2.0 + w1 * 4.0 + read * 0.1 + out * 10.0) / 1000


def test_agent_usage_apply_cost_model(usage_tree, tmp_path):
    cw = cm.load(cost_model_file(tmp_path))
    base = au.scan([usage_tree], None, None, None).tallies
    left = au.apply_cost_model(base, au.FIELDS["transcripts"], cw)
    got = {k: (round(t.quota, 9), t.uncosted) for k, t in base.items()}
    assert got == {
        ("alpha", MODEL): (round(quota(w1=50, read=40, out=12), 9), 101),
        ("alpha", "mystery-model"): (0.0, 15),
        ("bravo", MODEL): (round(quota(out=3), 9), 7),
        ("task:helper", MODEL): (round(quota(out=4), 9), 4),
        ("(interactive)", MODEL): (round(quota(out=10), 9), 9),
    }
    assert left == {(MODEL, "input"): 121, ("mystery-model", "input"): 5, ("mystery-model", "output"): 10}
    grouped = au.regroup(base, au.FIELDS["transcripts"], ["model"])
    assert grouped[(MODEL,)].quota == pytest.approx(quota(w1=50, read=40, out=29))
    assert grouped[(MODEL,)].uncosted == 121


def test_agent_usage_rows_order_and_share_by_measure():
    a = au.Tally(cost=3.0, quota=1.0)
    b = au.Tally(cost=1.0, quota=3.0)
    grouped = {("a",): a, ("b",): b}
    assert [(k, s) for k, _t, s, _p in au.rows(grouped, ["agent"])] == [(("a",), 0.75), (("b",), 0.25)]
    assert [(k, s) for k, _t, s, _p in au.rows(grouped, ["agent"], "quota")] == [
        (("b",), 0.75), (("a",), 0.25)]
    assert [s for *_, s in au.rows({("x",): au.Tally()}, ["model"], "quota")] == [0.0]


def test_agent_usage_main_with_cost_model(usage_tree, tmp_path, capsys):
    path = cost_model_file(tmp_path)
    assert au.main(["--root", str(usage_tree), "--cost-model", str(path)]) == 0
    out, err = capsys.readouterr()
    lines = out.splitlines()
    assert lines[0] == ("quota %: percent of a premium seat's seven_day quota, by the cost model "
                        f"created 2026-12-06T00:00:00Z ({path})")
    assert lines[1] == ""
    assert "quota %" in lines[2] and "uncost" in lines[2]
    assert lines[2].index("cost $") < lines[2].index("quota %") < lines[2].index("share")
    alpha = next(ln for ln in lines if ln.startswith(f"alpha / {MODEL}"))
    assert f"{quota(w1=50, read=40, out=12):.3f}" in alpha and " 101 " in alpha
    total = next(ln for ln in lines if ln.startswith("TOTAL"))
    assert f"{quota(w1=50, read=40, out=29):.3f}" in total
    assert "tokens the cost model does not cost:" in err
    assert "mystery-model (no entry) 15" in err
    assert f"{MODEL} input 121" in err


def test_agent_usage_main_cost_model_csv(usage_tree, tmp_path, capsys):
    path = cost_model_file(tmp_path)
    assert au.main(["--root", str(usage_tree), "--cost-model", str(path), "--csv"]) == 0
    out, err = capsys.readouterr()
    header = out.splitlines()[0].split(",")
    assert header[header.index("cost_usd") + 1:] == ["quota_percent", "uncosted_tokens", "share",
                                                    "pool_share"]
    assert "quota %: percent" in err and "quota %" not in out
    first = out.splitlines()[1].split(",")
    assert first[:2] == ["alpha", MODEL]
    assert first[header.index("quota_percent")] == f"{quota(w1=50, read=40, out=12):.6f}"


def test_agent_usage_main_without_cost_model(usage_tree, capsys):
    assert au.main(["--root", str(usage_tree)]) == 0
    out, err = capsys.readouterr()
    assert "quota" not in out and "uncost" not in out and "cost model" not in err
    assert au.main(["--root", str(usage_tree), "--csv"]) == 0
    out, _err = capsys.readouterr()
    assert out.splitlines()[0].endswith("cost_usd,share,pool_share")


def test_agent_usage_window_without_cost_model_is_a_usage_error(capsys):
    with pytest.raises(SystemExit) as e:
        au.main(["--window", "seven_day"])
    assert e.value.code == 2
    assert "--window needs --cost-model" in capsys.readouterr().err


def test_agent_usage_unusable_cost_model_exits_before_scanning(tmp_path, capsys, monkeypatch):
    def no_scan(*a, **kw):
        raise AssertionError("scanned")
    monkeypatch.setattr(au, "scan", no_scan)
    monkeypatch.setattr(au, "scan_ccc", no_scan)
    root = str(tmp_path / "no-such-root")
    path = cost_model_file(tmp_path)
    assert au.main(["--root", root, "--cost-model", str(path), "--window", "five_hour"]) == 1
    assert capsys.readouterr().err.startswith(f"agent_usage.py: {path}: no window 'five_hour'")
    assert au.main(["--root", root, "--cost-model", str(tmp_path / "missing.json")]) == 1
    assert "cannot read" in capsys.readouterr().err
    assert au.main(["--source", "ccc", "--audit-dir", root, "--cost-model", str(tmp_path / "x")]) == 1


def test_agent_usage_cost_model_default_file(usage_tree, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    (tmp_path / "state" / "ccc-agentgen").mkdir(parents=True)
    path = cost_model_file(tmp_path / "state" / "ccc-agentgen")
    assert au.main(["--root", str(usage_tree), "--cost-model"]) == 0
    assert f"({path})" in capsys.readouterr().out.splitlines()[0]


def audit_dir(tmp_path: Path, model_usage: dict) -> Path:
    d = tmp_path / "audit"
    write(d / "tr1.jsonl", [
        {"t": "spawn", "inv": "i1", "agent": "impl", "harness": "claude", "profile": "p1", "cwd": "/w"},
        {"t": "start", "inv": "i1", "cmd": "run"},
        {"t": "end", "inv": "i1", "ts": ts(5), "session": "s1", "native": {"modelUsage": model_usage}},
    ])
    return d


def mu(model: str, total: int, w5: int | None = None, w1: int | None = None) -> dict:
    d = {"canonicalModel": model, "inputTokens": 1, "outputTokens": 2, "cacheReadInputTokens": 3,
         "cacheCreationInputTokens": total, "costUSD": 0.5}
    if w5 is not None:
        d["cacheCreationEphemeral5mInputTokens"] = w5
    if w1 is not None:
        d["cacheCreationEphemeral1hInputTokens"] = w1
    return d


def test_scan_ccc_books_cache_writes_by_ttl(tmp_path):
    d = audit_dir(tmp_path, {
        "split": mu(MODEL, 100, 30, 70),
        "nosplit": mu("m-nosplit", 50),
        "half": mu("m-half", 50, w5=50),
        "badsum": mu("m-badsum", 50, 10, 10),
    })
    base, unpriced = au.scan_ccc(d, None, None, None)
    got = {k[-1]: (t.cache_write_5m, t.cache_write_1h) for k, t in base.items()}
    assert got == {MODEL: (30, 70), "m-nosplit": (50, 0), "m-half": (50, 0), "m-badsum": (50, 0)}
    assert unpriced == {}
    cw = cm.load(cost_model_file(tmp_path))
    au.apply_cost_model(base, au.FIELDS["ccc"], cw)
    split = base[("impl", "(unindexed)", "p1", "claude", MODEL)]
    assert split.quota == pytest.approx(quota(w5=30, w1=70, read=3, out=2))
    assert split.cost == 0.5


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
    assert stats == {"files": 3, "unanswered": 1, "left_out": {}, "uncosted_tokens": {}}


def test_cache_ttl_window_on_start(ttl_tree):
    rows, _causes, _stats = ct.run(ttl_args(ttl_tree, since=dt(60), until=dt(600)))
    assert {k: r.requests for k, r in rows.items()} == {("gapper", MODEL): 2}
    rows, _causes, _stats = ct.run(ttl_args(ttl_tree, since=dt(60)))
    # The first in-window request of a chain keeps its predecessor.
    assert dict(rows[("hitter", MODEL)].buckets) == {"5-60m": 1}


def test_cache_ttl_costs_by_cost_model(ttl_tree, tmp_path):
    cw = cm.load(cost_model_file(tmp_path))
    rows, causes, stats = ct.run(ttl_args(ttl_tree), cw)
    r = rows[("hitter", MODEL)]
    first_1h, first_5m = quota(inp=10, w1=1000, out=10), quota(inp=10, w5=1000, out=10)
    hit = quota(inp=10, read=1000, w1=100, out=10)
    hit_as_5m_miss = quota(inp=10, w5=1100, out=10)
    assert r.actual == pytest.approx(first_1h + hit)
    assert r.cf_1h == pytest.approx(first_1h + hit)
    assert r.cf_5m_lo == pytest.approx(first_5m + hit_as_5m_miss)
    assert r.cf_5m_hi == pytest.approx(first_5m + hit_as_5m_miss)
    m = rows[("misser", MODEL)]
    assert m.cf_1h == pytest.approx(first_1h + quota(inp=10, read=1000, out=10))
    assert m.cf_5m_lo == pytest.approx(2 * first_5m)
    assert causes[("hitter", "tool: Bash")].saved_by_1h == pytest.approx(hit_as_5m_miss - hit)
    # Eight costed requests with 10 input tokens each, which COEF does not cost.
    assert stats["uncosted_tokens"] == {(MODEL, "input"): 80}
    assert stats["left_out"] == {}
    assert all(row.unpriced == 0 for row in rows.values())


def test_cache_ttl_cost_model_without_a_ttl_coefficient_leaves_requests_out(ttl_tree, tmp_path):
    cw = cm.load(cost_model_file(tmp_path, coef={"cache_write_1h": None}))
    rows, causes, stats = ct.run(ttl_args(ttl_tree), cw)
    assert stats["left_out"] == {MODEL: 8}
    assert stats["uncosted_tokens"] == {}
    assert causes == {}
    r = rows[("hitter", MODEL)]
    assert (r.requests, r.unpriced, r.actual, r.cf_1h, r.cf_5m_lo, r.cf_5m_hi) == (2, 2, 0, 0, 0, 0)
    assert dict(r.buckets) == {"first": 1, "5-60m": 1}
    assert ct.verdict(r) == "-"


def test_cache_ttl_verdict_of_a_row_with_nothing_costed():
    assert ct.verdict(ct.Row(requests=3, unpriced=3)) == "-"
    assert ct.verdict(ct.Row(requests=3, unpriced=2, cf_1h=1.0, cf_5m_lo=2.0, cf_5m_hi=2.0)) == "1h"


def test_cache_ttl_tables_with_cost_model(ttl_tree, tmp_path, capsys):
    other = "claude-other"
    write(ttl_tree / "p" / "other.jsonl", [setting("hitter"), api(0, model=other), resp("o1", 5, model=other)])
    path = cost_model_file(tmp_path)
    cw = cm.load(path)
    rows, causes, stats = ct.run(ttl_args(ttl_tree, by=["agent"]), cw)
    ct.print_tables(rows, causes, stats, ["agent"], 5, cw)
    out, err = capsys.readouterr()
    lines = out.splitlines()
    assert lines[0] == cw.caption()
    assert lines[1].startswith("Requests by start-to-start gap")
    hdr = next(ln for ln in lines if ln.startswith("agent "))
    assert "actual %" in hdr and "1h %" in hdr and "5m % (range)" in hdr and "$" not in hdr
    hitter = next(ln for ln in lines if ln.startswith("hitter "))
    first_1h, hit = quota(w1=1000, out=10), quota(read=1000, w1=100, out=10)
    assert f"{first_1h + hit:.3f}" in hitter
    assert hitter.endswith("*")
    misser = next(ln for ln in lines if ln.startswith("misser "))
    assert not misser.endswith("*")
    assert "1h saved %" in out
    assert ("1 requests on models the cost model cannot compare (no coefficient for 5-minute writes, "
            f"1-hour writes or reads) are counted in reqs but not in cost: {other} (1)") in err
    assert ("tokens in categories the cost model does not cost are in no figure and are the same "
            f"under every TTL: {MODEL} input 80") in err
    assert "unpriced models" not in err


def test_cache_ttl_tables_without_cost_model(ttl_tree, capsys):
    rows, causes, stats = ct.run(ttl_args(ttl_tree))
    ct.print_tables(rows, causes, stats, ["agent", "model"], 5)
    out, err = capsys.readouterr()
    assert out.startswith("Requests by start-to-start gap")
    assert "actual $" in out and "1h saved $" in out and "%" not in out.splitlines()[2]
    assert "cost model" not in out + err
    ct.write_csv(rows, ["agent", "model"])
    out, err = capsys.readouterr()
    assert out.splitlines()[0].endswith(
        "actual_usd,ttl_1h_usd,ttl_5m_optimistic_usd,ttl_5m_pessimistic_usd,best")
    assert err == ""


def test_cache_ttl_csv_with_cost_model(ttl_tree, tmp_path, capsys):
    cw = cm.load(cost_model_file(tmp_path, coef={"cache_read": None}))
    rows, _causes, _stats = ct.run(ttl_args(ttl_tree), cw)
    ct.write_csv(rows, ["agent", "model"], cw)
    out, err = capsys.readouterr()
    assert err.strip() == cw.caption()
    header, *body = out.splitlines()
    assert header.split(",")[-6:] == ["actual_percent", "ttl_1h_percent", "ttl_5m_optimistic_percent",
                                      "ttl_5m_pessimistic_percent", "best", "left_out_requests"]
    hitter = next(row.split(",") for row in body if row.startswith("hitter,"))
    assert hitter[-2:] == ["-", "2"]


def test_cache_ttl_main_with_cost_model(ttl_tree, tmp_path, capsys):
    path = cost_model_file(tmp_path)
    assert ct.main(["--root", str(ttl_tree), "--cost-model", str(path), "--by", "agent,model"]) == 0
    out, _err = capsys.readouterr()
    assert out.splitlines()[0].startswith("quota %: percent of a premium seat's seven_day quota")
    assert "actual %" in out
    assert ct.main(["--root", str(ttl_tree), "--cost-model", str(path), "--csv"]) == 0
    out, err = capsys.readouterr()
    assert "actual_percent" in out and "quota %" in err


def test_cache_ttl_main_csv_lists_what_cost_leaves_out(ttl_tree, tmp_path, capsys):
    other = "claude-other"
    write(ttl_tree / "p" / "other.jsonl", [setting("hitter"), api(0, model=other), resp("o1", 5, model=other)])
    path = cost_model_file(tmp_path)
    assert ct.main(["--root", str(ttl_tree), "--cost-model", str(path), "--csv"]) == 0
    _out, err = capsys.readouterr()
    assert f"are counted in reqs but not in cost: {other} (1)" in err
    assert f"under every TTL: {MODEL} input 80" in err
    assert ct.main(["--root", str(ttl_tree), "--csv"]) == 0
    assert capsys.readouterr().err == ""


def test_cache_ttl_window_without_cost_model_is_a_usage_error(capsys):
    with pytest.raises(SystemExit) as e:
        ct.main(["--window", "seven_day"])
    assert e.value.code == 2
    assert "--window needs --cost-model" in capsys.readouterr().err


def test_cache_ttl_unusable_cost_model_exits_before_scanning(tmp_path, capsys, monkeypatch):
    def no_run(*a, **kw):
        raise AssertionError("scanned")
    monkeypatch.setattr(ct, "run", no_run)
    root = str(tmp_path / "no-such-root")
    path = cost_model_file(tmp_path)
    assert ct.main(["--root", root, "--cost-model", str(path), "--window", "five_hour"]) == 1
    assert capsys.readouterr().err.startswith(f"cache_ttl_model.py: {path}: no window 'five_hour'")
    assert ct.main(["--root", root, "--cost-model", str(tmp_path / "missing.json")]) == 1
    assert "cannot read" in capsys.readouterr().err
