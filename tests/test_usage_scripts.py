from __future__ import annotations

import argparse
import csv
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
uc = importlib.import_module("usage_collect")
ur = importlib.import_module("usage_records")
ux = importlib.import_module("usage_extract")
sl = importlib.import_module("session_log")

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
    assert alpha.requests == 1  # m-a1, once; m-shared's copy here has no request line
    assert (alpha.input, alpha.cache_write_1h, alpha.cache_read, alpha.output) == (1, 50, 40, 2)
    assert alpha.sessions == {"s-a"}
    assert alpha.cost == pytest.approx(cost(inp=1, w1=50, read=40, out=2))
    sub = t[("task:helper", MODEL)]
    assert (sub.requests, sub.sessions) == (1, {"s-a"})
    assert t[("(interactive)", MODEL)].requests == 1


def test_agent_usage_cross_file_repeat_goes_to_the_file_with_its_request_line(usage_tree):
    sc = au.scan([usage_tree], None, None, None)
    bravo = sc.tallies[("bravo", MODEL)]
    assert bravo.requests == 2
    assert bravo.input == 107
    assert bravo.sessions == {"s-b"}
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


def scan_tree(root: Path, **kw) -> "au.Scanner":
    return au.scan([root], kw.get("project"), kw.get("since"), kw.get("until"))


def test_agent_usage_unpaired_copy_replaced_leaves_no_tally_or_session(tmp_path):
    root = tmp_path / "projects"
    write(root / "p" / "s-1.jsonl", [setting("copier"), resp("m1", 2, inp=5)])
    write(root / "p" / "s-2.jsonl", [setting("maker"), api(0), resp("m1", 2, inp=5)])
    t = scan_tree(root).tallies
    assert set(t) == {("maker", MODEL)}
    assert (t[("maker", MODEL)].requests, t[("maker", MODEL)].sessions) == (1, {"s-2"})


def test_agent_usage_unpaired_copy_replaced_takes_its_session_out(tmp_path):
    root = tmp_path / "projects"
    write(root / "p" / "s-1.jsonl", [setting("same"), resp("m1", 2, inp=5)])
    write(root / "p" / "s-2.jsonl", [setting("same"), api(0), resp("m1", 2, inp=5), api(5), resp("m2", 6)])
    t = scan_tree(root).tallies[("same", MODEL)]
    assert (t.requests, t.input, t.sessions) == (2, 15, {"s-2"})


def test_agent_usage_paired_copy_first_is_kept(tmp_path):
    root = tmp_path / "projects"
    write(root / "p" / "s-1.jsonl", [setting("first"), api(0), resp("m1", 2, inp=5)])
    write(root / "p" / "s-2.jsonl", [setting("second"), api(1), resp("m1", 2, inp=5)])
    assert set(scan_tree(root).tallies) == {("first", MODEL)}


def test_agent_usage_two_unpaired_copies_keep_the_first(tmp_path):
    root = tmp_path / "projects"
    write(root / "p" / "s-1.jsonl", [setting("first"), resp("m1", 2, inp=5)])
    write(root / "p" / "s-2.jsonl", [setting("second"), resp("m1", 2, inp=5)])
    t = scan_tree(root).tallies
    assert set(t) == {("first", MODEL)} and t[("first", MODEL)].requests == 1


def test_agent_usage_replaced_unpriced_copy_is_counted_once(tmp_path):
    root = tmp_path / "projects"
    odd = "mystery-model"
    write(root / "p" / "s-1.jsonl", [setting("copier"), resp("m1", 2, model=odd)])
    write(root / "p" / "s-2.jsonl", [setting("maker"), api(0, model=odd), resp("m1", 2, model=odd)])
    sc = scan_tree(root)
    assert sc.unpriced_models == {odd: 1}
    assert {k: t.unpriced_requests for k, t in sc.tallies.items()} == {("maker", odd): 1}


def test_agent_usage_copy_whose_original_is_outside_the_project_filter(tmp_path):
    root = tmp_path / "projects"
    write(root / "keep" / "s-1.jsonl", [setting("copier"), resp("m1", 2, inp=5)])
    write(root / "other" / "s-2.jsonl", [setting("maker"), api(0), resp("m1", 2, inp=5)])
    assert set(scan_tree(root, project="keep").tallies) == {("copier", MODEL)}
    assert set(scan_tree(root).tallies) == {("maker", MODEL)}


# agent_usage across hosts


def hosts_file(tmp_path: Path, hosts: dict[str, Path]) -> Path:
    p = tmp_path / "hosts.toml"
    p.write_text("".join(f'[hosts.{label}]\nroots = ["{root}"]\n' for label, root in hosts.items()))
    return p


def gather(tmp_path: Path, hosts: dict[str, Path], since=None) -> Path:
    """Records of local hosts, gathered by the collector running the real extractor."""
    out = tmp_path / "records"
    assert uc.collect(uc.load_hosts(hosts_file(tmp_path, hosts)), out, since, None) == []
    return out


def run_main(main, argv: list[str], capsys) -> tuple[int, str, str]:
    code = main(argv)
    out, err = capsys.readouterr()
    return code, out, err


@pytest.mark.parametrize("opts", [
    [],
    ["--since", ts(10), "--until", ts(3600)],
    ["--project", "proj-a"],
    ["--by", "agent", "--classes"],
    "cost-model",
])
def test_agent_usage_records_equal_files(usage_tree, tmp_path, capsys, opts):
    if opts == "cost-model":
        opts = ["--cost-model", str(cost_model_file(tmp_path))]
    since = au.parse_date(opts[opts.index("--since") + 1]) if "--since" in opts else None
    until = au.parse_date(opts[opts.index("--until") + 1]) if "--until" in opts else None
    project = opts[opts.index("--project") + 1] if "--project" in opts else None
    records = gather(tmp_path, {"here": usage_tree}, since)
    files = au.scan([usage_tree], project, since, until)
    sc = au.Scanner(since, until)
    sc.scan_calls(importlib.import_module("usage_records").iter_calls(records, ["here"]), project)
    assert {("here", *k): t for k, t in files.tallies.items()} == sc.tallies
    assert files.unpriced_models == sc.unpriced_models
    capsys.readouterr()
    for csv_opt in ([[]] if "--classes" in opts else [[], ["--csv"]]):
        code, local, _err = run_main(au.main, ["--root", str(usage_tree), *opts, *csv_opt], capsys)
        assert code == 0
        code, pulled, err = run_main(au.main, ["--hosts", str(tmp_path / "hosts.toml"), *opts, *csv_opt],
                                     capsys)
        assert code == 0, err
        assert pulled == local
        code, gathered, _err = run_main(au.main, ["--records", str(records), *opts, *csv_opt], capsys)
        assert code == 0
        assert gathered == local


@pytest.fixture
def two_hosts(tmp_path):
    a, b = tmp_path / "a" / "projects", tmp_path / "b" / "projects"
    write(a / "p" / "s-1.jsonl", [setting("alpha"), api(0), resp("m1", 2, inp=5), api(5), resp("both", 6)])
    write(b / "p" / "s-2.jsonl", [setting("alpha"), api(0), resp("m2", 2, inp=7), api(5), resp("both", 6)])
    return gather(tmp_path, {"one": a, "two": b})


def test_agent_usage_records_project_filter_follows_the_whole_tree_dedup(tmp_path, capsys):
    root = tmp_path / "projects"
    write(root / "keep" / "s-1.jsonl", [setting("copier"), resp("m1", 2, inp=5), api(3), resp("m2", 4)])
    write(root / "other" / "s-2.jsonl", [setting("maker"), api(0), resp("m1", 2, inp=5)])
    records = gather(tmp_path, {"here": root})
    capsys.readouterr()
    code, local, _err = run_main(au.main, ["--root", str(root), "--project", "keep", "--csv"], capsys)
    assert code == 0
    assert [ln.split(",")[:5] for ln in local.splitlines()[1:]] == [["copier", MODEL, "1", "2", "15"]]
    code, gathered, _err = run_main(au.main, ["--records", str(records), "--project", "keep", "--csv"], capsys)
    assert code == 0
    assert [ln.split(",")[:5] for ln in gathered.splitlines()[1:]] == [["copier", MODEL, "1", "1", "10"]]


def broken_records(tmp_path: Path, how: str) -> tuple[Path, str]:
    """Records whose manifest is valid and whose host file is broken; the error message expected."""
    root = tmp_path / "projects"
    write(root / "p" / "s-1.jsonl", [setting("alpha"), api(0), resp("m1", 2)])
    records = gather(tmp_path, {"here": root})
    path = records / "here.jsonl"
    if how == "missing":
        path.unlink()
        return records, f"no records file for host here: {path}"
    n = len(path.read_text().splitlines()) + 1
    with path.open("a") as fh:
        fh.write("[1]\n")
    return records, f"{path}:{n}: not a JSON object"


@pytest.mark.parametrize("how", ["bad-line", "missing"])
def test_agent_usage_unusable_records_file_exits_1(tmp_path, capsys, how):
    records, message = broken_records(tmp_path, how)
    capsys.readouterr()
    code, out, err = run_main(au.main, ["--records", str(records), "--since", ts(0)], capsys)
    assert (code, out) == (1, "")
    assert err.endswith(f"agent_usage.py: {message}\n")


def test_agent_usage_two_hosts(two_hosts, capsys):
    capsys.readouterr()
    code, out, _err = run_main(au.main, ["--records", str(two_hosts), "--csv"], capsys)
    assert code == 0
    rows = [ln.split(",") for ln in out.splitlines()[1:]]
    assert [r[:4] for r in rows] == [["alpha", MODEL, "2", "3"]]  # "both" once
    code, out, _err = run_main(au.main, ["--records", str(two_hosts), "--csv", "--by", "host,agent,model"],
                               capsys)
    assert out.splitlines()[0].startswith("host,agent,model,sessions,requests,input")
    rows = sorted(ln.split(",")[:6] for ln in out.splitlines()[1:])
    assert rows == [["one", "alpha", MODEL, "1", "2", "15"], ["two", "alpha", MODEL, "1", "1", "7"]]
    code, out, _err = run_main(au.main, ["--records", str(two_hosts), "--csv", "--by", "host",
                                         "--host", "two"], capsys)
    assert [ln.split(",")[:3] for ln in out.splitlines()[1:]] == [["two", "1", "2"]]


def test_agent_usage_extraction_notes_replace_bad_lines(tmp_path, capsys):
    root = tmp_path / "projects"
    path = write(root / "p" / "s.jsonl", [setting("alpha"), api(0), resp("m1", 1), resp("", 2)])
    with path.open("a") as fh:
        fh.write('{"type":"assistant","message":{"usage":\n')
    records = gather(tmp_path, {"here": root})
    capsys.readouterr()
    code, _out, err = run_main(au.main, ["--root", str(root)], capsys)
    assert "skipped 1 unparseable log lines" in err
    code, _out, err = run_main(au.main, ["--records", str(records)], capsys)
    assert code == 0
    assert "unparseable log lines" not in err
    assert ("agent_usage.py: the hosts' extraction skipped 1 unparseable lines "
            "(session logs and ccc audit logs)") in err
    assert ("agent_usage.py: the records leave out 1 responses with no time or no id; "
            "file input counts them") in err


def test_agent_usage_no_extraction_notes_when_nothing_left_out(usage_tree, tmp_path, capsys):
    records = gather(tmp_path, {"here": usage_tree})
    capsys.readouterr()
    code, _out, err = run_main(au.main, ["--records", str(records)], capsys)
    assert code == 0
    assert err.splitlines()[0].startswith("[here] collected ")
    assert "extraction" not in err and "leave out" not in err


class FailingRunner:
    def __init__(self):
        self.calls = 0

    def __call__(self, argv, bundle, stdout_path, relay):
        self.calls += 1
        relay("ssh: connect to host gamma: No route to host")
        return 255


def test_agent_usage_failed_host_fails_the_report(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    hosts = hosts_file(tmp_path, {"gamma": tmp_path})
    runner = FailingRunner()
    assert au.main(["--hosts", str(hosts)], runner) == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert "[gamma] ssh: connect to host gamma" in err
    assert "agent_usage.py: no report: the pull failed on gamma; --host selects the other hosts" in err
    assert not (tmp_path / "state").exists()


@pytest.mark.parametrize("argv, message", [
    (["--source", "ccc", "--hosts", "--audit-dir", "a"], "--audit-dir reads this machine's audit log: "
                                                         "not available with --hosts or --records"),
    (["--source", "ccc", "--by-variant", "--records", "--audit-dir", "a"], "--audit-dir reads this machine's"),
    (["--audit-dir", "a", "--records"], "--audit-dir reads this machine's audit log"),
    (["--by-variant", "--records"], "--by-variant needs --source ccc"),
    (["--hosts", "--records"], "--hosts and --records are two inputs"),
    (["--hosts", "--root", "r"], "--root reads this machine's logs"),
    (["--host", "a"], "--host needs --hosts or --records"),
    (["--by", "host,agent"], "--by host needs --hosts or --records"),
    (["--source", "ccc", "--by", "host"], "--by host needs --hosts or --records"),
])
def test_agent_usage_multi_host_usage_errors(argv, message, capsys):
    runner = FailingRunner()
    with pytest.raises(SystemExit) as e:
        au.main(argv, runner)
    assert e.value.code == 2
    assert message in capsys.readouterr().err
    assert runner.calls == 0


def test_agent_usage_hosts_file_error_and_bad_manifest(tmp_path, capsys):
    runner = FailingRunner()
    assert au.main(["--hosts", str(tmp_path / "missing.toml")], runner) == 2
    assert capsys.readouterr().err.startswith("agent_usage.py: hosts file not found")
    (tmp_path / "manifest.json").write_text("{}")
    assert au.main(["--records", str(tmp_path)], runner) == 1
    out, err = capsys.readouterr()
    assert out == "" and err == f"agent_usage.py: {tmp_path / 'manifest.json'} is not a format 2 manifest\n"
    assert runner.calls == 0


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
        ("alpha", MODEL): (round(quota(w1=50, read=40, out=2), 9), 1),
        ("alpha", "mystery-model"): (0.0, 15),
        ("bravo", MODEL): (round(quota(out=13), 9), 107),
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
    assert f"{quota(w1=50, read=40, out=2):.3f}" in alpha and alpha.split()[-3] == "1"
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
    assert first[header.index("quota_percent")] == f"{quota(w1=50, read=40, out=2):.6f}"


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
    monkeypatch.setattr(au, "local_runs", no_scan)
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


def local_ccc(d: Path) -> tuple[dict, dict]:
    runs = au.local_runs(d, None, None, ux.Counts())
    return au.tally_runs(runs, au.FIELDS["ccc"], None, None, None)


def test_ccc_runs_book_cache_writes_by_ttl(tmp_path):
    d = audit_dir(tmp_path, {
        "split": mu(MODEL, 100, 30, 70),
        "nosplit": mu("m-nosplit", 50),
        "half": mu("m-half", 50, w5=50),
        "badsum": mu("m-badsum", 50, 10, 10),
    })
    base, unpriced = local_ccc(d)
    got = {k[-1]: (t.cache_write_5m, t.cache_write_1h) for k, t in base.items()}
    assert got == {MODEL: (30, 70), "m-nosplit": (50, 0), "m-half": (50, 0), "m-badsum": (50, 0)}
    assert unpriced == {}
    cw = cm.load(cost_model_file(tmp_path))
    au.apply_cost_model(base, au.FIELDS["ccc"], cw)
    split = base[("impl", "(unindexed)", "p1", "claude", MODEL)]
    assert split.quota == pytest.approx(quota(w5=30, w1=70, read=3, out=2))
    assert split.cost == 0.5


def run_rec(inv: str, sec: int, usage: list, *, host: str | None = None, cwd: str | None = "/w",
            profile: str | None = "p1", harness: str = "claude", session: str = "s1"):
    return ur.Run(host=host, inv=inv, ts=sl.parse_utc(ts(sec)), session=session, agent="impl",
                  variant="v/a", profile=profile, harness=harness, cwd=cwd, usage=usage)


def use(model: str = MODEL, cost: float | None = 0.5, n: int = 1) -> "ur.RunUsage":
    return ur.RunUsage(model, n, 2 * n, 3 * n, 4 * n, 5 * n, cost)


def test_tally_runs_window_project_and_unpriced():
    runs = [run_rec("early", 0, [use()]), run_rec("a", 10, [use(), use("m2", None)]),
            run_rec("b", 20, [use(cost=0.25)], profile=None, cwd="/other", session="s2"),
            run_rec("late", 30, [use()]), run_rec("codex", 15, [use("gpt", None)], harness="codex")]
    since, until = sl.parse_utc(ts(10)), sl.parse_utc(ts(30))
    base, unpriced = au.tally_runs(runs, au.FIELDS["ccc"], since, until, None)
    assert set(base) == {("impl", "v/a", "p1", "claude", MODEL), ("impl", "v/a", "p1", "claude", "m2"),
                         ("impl", "v/a", "(ambient)", "claude", MODEL),
                         ("impl", "v/a", "p1", "codex", "gpt")}
    t = base[("impl", "v/a", "p1", "claude", MODEL)]
    assert (t.requests, t.input, t.cache_write_5m, t.cache_write_1h, t.cache_read, t.output, t.cost,
            t.unpriced_requests, t.sessions) == (1, 1, 2, 3, 4, 5, 0.5, 0, {"s1"})
    assert base[("impl", "v/a", "p1", "claude", "m2")].unpriced_requests == 1
    assert unpriced == {"claude:m2": 1, "codex:gpt": 1}
    base, _ = au.tally_runs(runs, au.FIELDS["ccc"], None, None, "/w")
    assert ("impl", "v/a", "(ambient)", "claude", MODEL) not in base


def test_tally_runs_counts_an_invocation_once_under_its_first_host():
    runs = [run_rec("i1", 10, [use()], host="h1"), run_rec("i1", 10, [use()], host="h2"),
            run_rec("i2", 10, [use()], host="h2")]
    base, _ = au.tally_runs(runs, ["host", "agent", "model"], None, None, None)
    assert {k: t.requests for k, t in base.items()} == {("h1", "impl", MODEL): 1, ("h2", "impl", MODEL): 1}


def test_agent_usage_ccc_local_report(tmp_path, capsys):
    d = tmp_path / "audit"
    write(d / "tr1.jsonl", [
        {"t": "start", "inv": "i1", "cmd": "run"},
        {"t": "spawn", "inv": "i1", "agent": "impl", "harness": "claude", "profile": "p1", "cwd": "/w"},
        {"t": "end", "inv": "i1", "ts": ts(5), "session": "s1",
         "native": {"modelUsage": {"k": mu(MODEL, 10), "k2": {**mu("claude-haiku-4-5", 10), "costUSD": None}}}},
        {"t": "spawn", "inv": "i2", "agent": "rev", "harness": "codex", "model": "gpt-9", "cwd": "/w"},
        {"t": "end", "inv": "i2", "ts": ts(6), "native": {"usage": {"input_tokens": 9, "cached_input_tokens": 4}}},
        {"t": "spawn", "inv": "i3", "agent": "impl", "harness": "claude", "profile": "p1"},
        {"t": "end", "inv": "i3", "ts": "never", "native": {"modelUsage": {"k": mu(MODEL, 10)}}},
    ])
    with (d / "tr1.jsonl").open("a") as fh:
        fh.write("not json\n")
    write(d / "traces.jsonl", [{"trace": "tr1", "agents_config": "/r/configs/full/agents.toml"}])
    assert au.main(["--source", "ccc", "--audit-dir", str(d), "--by-variant", "--csv"]) == 0
    out, err = capsys.readouterr()
    got = {tuple(r[:3]): r for r in csv.reader(out.splitlines()[1:])}
    assert set(got) == {("impl", "full/agents", MODEL), ("impl", "full/agents", "claude-haiku-4-5"),
                        ("rev", "full/agents", "gpt-9")}
    assert got[("rev", "full/agents", "gpt-9")][5:7] == ["5", "0"]
    assert "* rows include runs with no price, left out of cost: claude:claude-haiku-4-5 (1), codex:gpt-9 (1)" in err
    assert err.endswith("skipped 1 unparseable log lines\n"
                        "skipped 1 runs whose end record has no usable time or token count\n")


def test_agent_usage_ccc_missing_audit_dir_is_exit_1(tmp_path, capsys):
    assert au.main(["--source", "ccc", "--audit-dir", str(tmp_path / "none")]) == 1
    out, err = capsys.readouterr()
    assert out == "" and err == f"agent_usage.py: ccc audit dir is not a directory: {tmp_path / 'none'}\n"


# agent_usage --source ccc across hosts


def ccc_audit(d: Path, prefix: str = "", cwd: str = "/w/proj-a") -> Path:
    """An audit dir of four finished runs and one launch; `prefix` names the invocations."""
    write(d / "tr1.jsonl", [
        {"t": "start", "inv": f"{prefix}i1", "cmd": "run", "prompt": "secret"},
        {"t": "spawn", "inv": f"{prefix}i1", "agent": "impl", "harness": "claude", "profile": "p1", "cwd": cwd},
        {"t": "end", "inv": f"{prefix}i1", "ts": ts(5), "session": "s1",
         "native": {"modelUsage": {"k": mu(MODEL, 10, 4, 6),
                                   "k2": {**mu("claude-haiku-4-5", 10), "costUSD": None}}}},
        {"t": "spawn", "inv": f"{prefix}i2", "agent": "rev", "harness": "codex", "model": "gpt-9",
         "cwd": "/w/proj-b"},
        {"t": "end", "inv": f"{prefix}i2", "ts": ts(600),
         "native": {"usage": {"input_tokens": 9, "cached_input_tokens": 4, "output_tokens": 3}}},
        {"t": "start", "inv": f"{prefix}i4", "cmd": "launch"},
        {"t": "end", "inv": f"{prefix}i4", "ts": ts(601), "native": None},
    ])
    write(d / "tr2.jsonl", [
        {"t": "spawn", "inv": f"{prefix}i3", "agent": "impl", "harness": "claude", "cwd": cwd},
        {"t": "end", "inv": f"{prefix}i3", "ts": ts(3700), "session": "s3",
         "native": {"modelUsage": {"k": {**mu("mystery-model", 20), "costUSD": 1.25}}}},
        {"t": "spawn", "inv": f"{prefix}i5", "agent": "impl", "harness": "claude", "cwd": cwd},
        {"t": "end", "inv": f"{prefix}i5", "ts": ts(3800), "session": "s5",
         "native": {"modelUsage": {"k": mu(MODEL, 7)}}},
    ])
    write(d / "traces.jsonl", [{"trace": "tr1", "agents_config": "/r/configs/full/agents.toml"},
                               {"trace": "tr2"}])
    return d


def ccc_hosts_file(tmp_path: Path, hosts: dict[str, Path | None]) -> Path:
    """A hosts file of local hosts with no session logs; a None audit dir leaves out `ccc_audit`."""
    empty = tmp_path / "no-projects"
    empty.mkdir(exist_ok=True)
    p = tmp_path / "hosts.toml"
    p.write_text("".join(f'[hosts.{label}]\nroots = ["{empty}"]\n'
                         + (f'ccc_audit = "{d}"\n' if d is not None else "")
                         for label, d in hosts.items()))
    return p


def ccc_gather(tmp_path: Path, hosts: dict[str, Path | None], since=None) -> Path:
    out = tmp_path / "records"
    assert uc.collect(uc.load_hosts(ccc_hosts_file(tmp_path, hosts)), out, since, None) == []
    return out


@pytest.mark.parametrize("opts", [
    [],
    ["--by-variant"],
    ["--by", "agent,variant,profile,harness,model"],
    ["--project", "proj-a"],
    ["--since", ts(10), "--until", ts(3750)],
    ["--no-model", "--by-variant"],
    ["--by", "agent", "--classes"],
    "cost-model",
])
def test_agent_usage_ccc_records_equal_local(tmp_path, capsys, opts):
    if opts == "cost-model":
        opts = ["--cost-model", str(cost_model_file(tmp_path))]
    since = au.parse_date(opts[opts.index("--since") + 1]) if "--since" in opts else None
    d = ccc_audit(tmp_path / "audit")
    records = ccc_gather(tmp_path, {"here": d}, since)
    capsys.readouterr()
    for csv_opt in ([[]] if "--classes" in opts else [[], ["--csv"]]):
        code, local, err = run_main(au.main, ["--source", "ccc", "--audit-dir", str(d), *opts, *csv_opt],
                                    capsys)
        assert code == 0, err
        assert local.count("\n") > 2
        code, gathered, err = run_main(au.main, ["--source", "ccc", "--records", str(records), *opts,
                                                 *csv_opt], capsys)
        assert code == 0, err
        assert gathered == local
        code, pulled, err = run_main(au.main, ["--source", "ccc", "--hosts", str(tmp_path / "hosts.toml"),
                                               *opts, *csv_opt], capsys)
        assert code == 0, err
        assert pulled == local


def test_agent_usage_ccc_records_by_host_adds_the_host(tmp_path, capsys):
    d = ccc_audit(tmp_path / "audit")
    records = ccc_gather(tmp_path, {"here": d})
    capsys.readouterr()
    by = "agent,variant,profile,harness,model"
    _code, local, _err = run_main(au.main, ["--source", "ccc", "--audit-dir", str(d), "--by", by, "--csv"],
                                  capsys)
    code, gathered, _err = run_main(au.main, ["--source", "ccc", "--records", str(records),
                                              "--by", f"host,{by}", "--csv"], capsys)
    assert code == 0
    assert gathered.splitlines()[0] == "host," + local.splitlines()[0]
    assert gathered.splitlines()[1:] == ["here," + ln for ln in local.splitlines()[1:]]


def test_agent_usage_ccc_two_hosts(tmp_path, capsys):
    one = ccc_audit(tmp_path / "one", prefix="a-")
    two = ccc_audit(tmp_path / "two", prefix="b-")
    # The same invocation on both hosts, as a copied audit dir would leave it.
    write(two / "tr9.jsonl", [
        {"t": "spawn", "inv": "a-i1", "agent": "impl", "harness": "claude", "profile": "p1", "cwd": "/w"},
        {"t": "end", "inv": "a-i1", "ts": ts(5), "session": "s1",
         "native": {"modelUsage": {"k": mu(MODEL, 10, 4, 6)}}},
    ])
    records = ccc_gather(tmp_path, {"one": one, "two": two})
    capsys.readouterr()
    code, out, _err = run_main(au.main, ["--source", "ccc", "--records", str(records), "--csv",
                                         "--by", "agent,model"], capsys)
    assert code == 0
    rows = {tuple(r[:2]): r for r in csv.reader(out.splitlines()[1:])}
    # MODEL: i1 and i5 on each host, the copy of a-i1 counted once.
    assert rows[("impl", MODEL)][3] == "4"
    code, out, _err = run_main(au.main, ["--source", "ccc", "--records", str(records), "--csv",
                                         "--by", "host,agent,model"], capsys)
    assert out.splitlines()[0].startswith("host,agent,model,sessions,requests")
    rows = {tuple(r[:3]): r[4] for r in csv.reader(out.splitlines()[1:])}
    assert rows[("one", "impl", MODEL)] == "2" and rows[("two", "impl", MODEL)] == "2"
    code, out, _err = run_main(au.main, ["--source", "ccc", "--records", str(records), "--csv",
                                         "--by", "host", "--host", "two"], capsys)
    # With host one not selected, the copy of a-i1 is two's.
    assert [r[:3] for r in csv.reader(out.splitlines()[1:])] == [["two", "4", "6"]]


def test_agent_usage_ccc_records_notes(tmp_path, capsys):
    d = ccc_audit(tmp_path / "audit")
    write(d / "tr3.jsonl", [
        {"t": "spawn", "inv": "x", "agent": "impl", "harness": "claude"},
        {"t": "end", "inv": "x", "ts": "never", "native": {"modelUsage": {"k": mu(MODEL, 1)}}},
    ])
    with (d / "tr3.jsonl").open("a") as fh:
        fh.write("not json\n")
    records = ccc_gather(tmp_path, {"here": d, "plain": None})
    capsys.readouterr()
    code, out, err = run_main(au.main, ["--source", "ccc", "--records", str(records)], capsys)
    assert code == 0 and out
    lines = err.splitlines()
    assert lines[0].startswith("[here] collected ") and lines[0].endswith(", runs from the beginning to then")
    assert lines[1].startswith("[plain] collected ") and ", runs from " in lines[1]
    assert ("agent_usage.py: the hosts' extraction skipped 1 unparseable lines "
            "(session logs and ccc audit logs)") in lines
    assert "agent_usage.py: the records leave out 1 runs whose end record has no usable time or token count" in lines
    assert "agent_usage.py: [plain] was collected without a ccc audit directory: no runs" in lines
    assert "[here] was collected" not in err
    assert "responses with no time" not in err and "skipped 1 runs" not in err
    assert "unparseable log lines" not in err
    code, _out, err = run_main(au.main, ["--records", str(records)], capsys)
    assert code == 0
    assert "calls from" in err and "no runs" not in err and "runs whose" not in err


def test_agent_usage_ccc_pull_then_report(tmp_path, capsys):
    d = ccc_audit(tmp_path / "audit")
    hosts = ccc_hosts_file(tmp_path, {"here": d, "plain": None})
    code, out, err = run_main(au.main, ["--source", "ccc", "--hosts", str(hosts), "--csv",
                                        "--by", "host,agent"], capsys)
    assert code == 0, err
    assert sorted(r[:2] for r in csv.reader(out.splitlines()[1:])) == [["here", "impl"], ["here", "rev"]]
    assert "agent_usage.py: [plain] was collected without a ccc audit directory: no runs" in err
    assert "[here] 0 calls, 0 spans, 4 runs, " in err


def test_agent_usage_ccc_failed_host_fails_the_report(tmp_path, capsys):
    hosts = ccc_hosts_file(tmp_path, {"gamma": tmp_path})
    runner = FailingRunner()
    assert au.main(["--source", "ccc", "--hosts", str(hosts)], runner) == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert "agent_usage.py: no report: the pull failed on gamma; --host selects the other hosts" in err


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


def costs(*figures, left_out=0) -> tuple:
    """(actual, cf_1h, cf_5m_lo, cf_5m_hi, left_out), approximately."""
    return tuple(pytest.approx(f) for f in figures) + (left_out,)


def sums(c) -> tuple:
    return (c.actual, c.cf_1h, c.cf_5m_lo, c.cf_5m_hi, c.left_out)


def test_cache_ttl_costs_of_a_hit_beyond_the_5_minute_cutoff(ttl_tree):
    rows, _causes, _stats = ct.run(ttl_args(ttl_tree))
    r = rows[("hitter", MODEL)]
    first_1h, first_5m = cost(inp=10, w1=1000, out=10), cost(inp=10, w5=1000, out=10)
    hit = cost(inp=10, read=1000, w1=100, out=10)
    hit_as_5m_miss = cost(inp=10, w5=1100, out=10)
    assert sums(r.usd) == costs(first_1h + hit, first_1h + hit, first_5m + hit_as_5m_miss,
                                first_5m + hit_as_5m_miss)
    assert r.quota == ct.Costs()


def test_cache_ttl_costs_of_a_ttl_caused_miss(ttl_tree):
    rows, _causes, _stats = ct.run(ttl_args(ttl_tree))
    r = rows[("misser", MODEL)]
    first_1h, first_5m = cost(inp=10, w1=1000, out=10), cost(inp=10, w5=1000, out=10)
    miss = cost(inp=10, w5=1000, out=10)
    miss_as_1h_hit = cost(inp=10, read=1000, out=10)
    assert sums(r.usd) == costs(first_5m + miss, first_1h + miss_as_1h_hit, first_5m + miss, first_5m + miss)
    assert r.quota == ct.Costs()


def test_cache_ttl_costs_of_a_hit_between_the_5_minute_cutoffs(tmp_path):
    # A hit 310 s after a 1-hour write: a miss under the pessimistic 5-minute
    # cutoff, a hit under the optimistic one.
    root = tmp_path / "projects"
    write(root / "p" / "edge.jsonl", [
        setting("edger"),
        api(0), resp("e1", 5, w1=1000),
        {"type": "user", "message": {"content": "next please"}},
        api(310), resp("e2", 315, read=1000, w1=100),
    ])
    rows, causes, _stats = ct.run(ttl_args(root))
    r = rows[("edger", MODEL)]
    assert dict(r.buckets) == {"first": 1, "~5m": 1}
    first_1h, first_5m = cost(inp=10, w1=1000, out=10), cost(inp=10, w5=1000, out=10)
    hit = cost(inp=10, read=1000, w1=100, out=10)
    hit_as_5m_miss = cost(inp=10, w5=1100, out=10)
    hit_as_5m_hit = cost(inp=10, read=1000, w5=100, out=10)
    assert sums(r.usd) == costs(first_1h + hit, first_1h + hit, first_5m + hit_as_5m_miss,
                                first_5m + hit_as_5m_hit)
    assert r.usd.cf_5m_hi < r.usd.cf_1h < r.usd.cf_5m_lo
    assert ct.verdict(r.requests, r.usd) == "unclear"
    c = causes[("edger", "user message")]
    assert c.saved_usd == pytest.approx(hit_as_5m_miss - hit)


def test_cache_ttl_causes_and_stats(ttl_tree):
    _rows, causes, stats = ct.run(ttl_args(ttl_tree))
    hit = causes[("hitter", "tool: Bash")]
    assert (hit.n, hit.gaps) == (1, [600.0])
    assert hit.saved_usd == pytest.approx(cost(inp=10, w5=1100, out=10) - cost(inp=10, read=1000, w1=100, out=10))
    assert (hit.saved_quota, hit.quota_left_out) == (0, 0)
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
    assert sums(r.quota) == costs(first_1h + hit, first_1h + hit, first_5m + hit_as_5m_miss,
                                  first_5m + hit_as_5m_miss)
    usd_first_1h, usd_first_5m = cost(inp=10, w1=1000, out=10), cost(inp=10, w5=1000, out=10)
    usd_hit, usd_hit_as_5m_miss = cost(inp=10, read=1000, w1=100, out=10), cost(inp=10, w5=1100, out=10)
    assert sums(r.usd) == costs(usd_first_1h + usd_hit, usd_first_1h + usd_hit,
                                usd_first_5m + usd_hit_as_5m_miss, usd_first_5m + usd_hit_as_5m_miss)
    m = rows[("misser", MODEL)]
    assert m.quota.cf_1h == pytest.approx(first_1h + quota(inp=10, read=1000, out=10))
    assert m.quota.cf_5m_lo == pytest.approx(2 * first_5m)
    c = causes[("hitter", "tool: Bash")]
    assert c.saved_quota == pytest.approx(hit_as_5m_miss - hit)
    assert c.saved_usd == pytest.approx(usd_hit_as_5m_miss - usd_hit)
    assert c.quota_left_out == 0
    # Eight costed requests with 10 input tokens each, which COEF does not cost.
    assert stats["uncosted_tokens"] == {(MODEL, "input"): 80}
    assert stats["left_out"] == {}
    assert all(row.quota.left_out == row.usd.left_out == 0 for row in rows.values())


def test_cache_ttl_cost_model_without_a_ttl_coefficient_leaves_requests_out(ttl_tree, tmp_path):
    cw = cm.load(cost_model_file(tmp_path, coef={"cache_write_1h": None}))
    rows, causes, stats = ct.run(ttl_args(ttl_tree), cw)
    assert stats["left_out"] == {MODEL: 8}
    assert stats["uncosted_tokens"] == {}
    r = rows[("hitter", MODEL)]
    assert r.requests == 2
    assert r.quota == ct.Costs(left_out=2)
    assert ct.verdict(r.requests, r.quota) == "-"
    assert r.usd.left_out == 0 and r.usd.actual > 0
    assert ct.verdict(r.requests, r.usd) == "1h"
    assert dict(r.buckets) == {"first": 1, "5-60m": 1}
    _rows, usd_causes, _stats = ct.run(ttl_args(ttl_tree))
    assert set(causes) == set(usd_causes) and causes
    for key, c in causes.items():
        assert c.saved_quota == 0 and c.quota_left_out == c.n
        assert c.saved_usd == pytest.approx(usd_causes[key].saved_usd)


def test_cache_ttl_verdict_of_a_row_with_nothing_costed():
    assert ct.verdict(3, ct.Costs(left_out=3)) == "-"
    assert ct.verdict(3, ct.Costs(left_out=2, cf_1h=1.0, cf_5m_lo=2.0, cf_5m_hi=2.0)) == "1h"
    assert ct.verdict(3, ct.Costs(cf_1h=3.0, cf_5m_lo=2.0, cf_5m_hi=2.0)) == "5m"


def test_cache_ttl_tables_with_cost_model(ttl_tree, tmp_path, capsys):
    other = "claude-other"
    write(ttl_tree / "p" / "other.jsonl", [setting("hitter"), api(0, model=other), resp("o1", 5, model=other)])
    path = cost_model_file(tmp_path)
    cw = cm.load(path)
    rows, causes, stats = ct.run(ttl_args(ttl_tree, by=["agent"]), cw)
    ct.print_tables(rows, causes, stats, ["agent"], 5)
    plain = capsys.readouterr().out.splitlines()
    plain = plain[:next(i for i, ln in enumerate(plain) if ln.startswith("TOTAL")) + 1]
    ct.print_tables(rows, causes, stats, ["agent"], 5, cw)
    out, err = capsys.readouterr()
    lines = out.splitlines()
    n = len(plain)
    assert lines[:n] == plain
    assert lines[n:n + 4] == ["", cw.caption(), ct.QUOTA_INTRO, ""]
    hdr = lines[n + 4]
    assert hdr.startswith("agent ")
    assert "actual %" in hdr and "1h %" in hdr and "5m % (range)" in hdr and "$" not in hdr
    end = lines.index("", n + 4)
    quota_rows = [ln for ln in lines[n + 6:end] if not ln.startswith("-")]
    labels = [ln.split()[0] for ln in plain[3:] if not ln.startswith("-")]
    assert [ln.split()[0] for ln in quota_rows] == labels
    hitter = next(ln for ln in quota_rows if ln.startswith("hitter "))
    first_1h, hit = quota(w1=1000, out=10), quota(read=1000, w1=100, out=10)
    assert f"{first_1h + hit:.3f}" in hitter
    assert hitter.endswith("*")
    misser = next(ln for ln in quota_rows if ln.startswith("misser "))
    assert not misser.endswith("*")
    total = quota_rows[-1].split()
    assert total[0] == "TOTAL"
    assert total[1] == f"{sum(r.quota.actual for r in rows.values()):.3f}"
    assert total[2] == f"{sum(r.quota.cf_1h for r in rows.values()):.3f}"
    assert total[-1] in ("1h*", "5m*", "unclear*")
    assert "1h saved $  1h saved %" in out
    assert ("1 requests on models the cost model cannot compare (no coefficient for 5-minute writes, "
            f"1-hour writes or reads) are counted in reqs but not in the quota figures: {other} (1)") in err
    assert ("tokens in categories the cost model does not cost are in no quota figure and are the same "
            f"under every TTL: {MODEL} input 80") in err
    assert "1 requests on unpriced models are counted in reqs but not in cost." in err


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
    ct.write_csv(rows, ["agent", "model"])
    plain = capsys.readouterr().out.splitlines()
    ct.write_csv(rows, ["agent", "model"], cw)
    out, err = capsys.readouterr()
    assert err.strip() == cw.caption()
    lines = out.splitlines()
    assert len(lines) == len(plain)
    assert all(ln.startswith(p + ",") for ln, p in zip(lines, plain))
    header, *body = lines
    assert header.split(",")[-6:] == ["actual_percent", "ttl_1h_percent", "ttl_5m_optimistic_percent",
                                      "ttl_5m_pessimistic_percent", "best_percent", "left_out_requests"]
    hitter = next(row.split(",") for row in body if row.startswith("hitter,"))
    assert hitter[-2:] == ["-", "2"]


def test_cache_ttl_main_with_cost_model(ttl_tree, tmp_path, capsys):
    path = cost_model_file(tmp_path)
    assert ct.main(["--root", str(ttl_tree), "--cost-model", str(path), "--by", "agent,model"]) == 0
    out, _err = capsys.readouterr()
    lines = out.splitlines()
    assert lines[0].startswith("Requests by start-to-start gap")
    assert any(ln.startswith("quota %: percent of a premium seat's seven_day quota") for ln in lines)
    assert "actual $" in out and "actual %" in out
    assert ct.main(["--root", str(ttl_tree), "--cost-model", str(path), "--csv"]) == 0
    out, err = capsys.readouterr()
    assert "actual_usd" in out and "actual_percent" in out and "quota %" in err


def test_cache_ttl_main_csv_lists_what_cost_leaves_out(ttl_tree, tmp_path, capsys):
    other = "claude-other"
    write(ttl_tree / "p" / "other.jsonl", [setting("hitter"), api(0, model=other), resp("o1", 5, model=other)])
    path = cost_model_file(tmp_path)
    assert ct.main(["--root", str(ttl_tree), "--cost-model", str(path), "--csv"]) == 0
    _out, err = capsys.readouterr()
    assert f"are counted in reqs but not in the quota figures: {other} (1)" in err
    assert f"are in no quota figure and are the same under every TTL: {MODEL} input 80" in err
    assert "unpriced models" not in err
    assert ct.main(["--root", str(ttl_tree), "--csv"]) == 0
    assert capsys.readouterr().err == ""


def test_cache_ttl_measures_disagree(tmp_path, capsys):
    root = tmp_path / "projects"
    # Requests a minute apart: list price favours 5-minute writes, this cost
    # model's 1-hour write coefficient is below its 5-minute one.
    write(root / "p" / "fast.jsonl", [
        setting("fast"),
        api(0), resp("f1", 5, w1=1000),
        api(60), resp("f2", 65, read=1000, w1=100),
    ])
    path = cost_model_file(tmp_path, coef={"cache_write_1h": 1.0})
    cw = cm.load(path)
    rows, causes, stats = ct.run(ttl_args(root, by=["agent"]), cw)
    r = rows[("fast",)]
    assert (ct.verdict(r.requests, r.usd), ct.verdict(r.requests, r.quota)) == ("5m", "1h")
    ct.print_tables(rows, causes, stats, ["agent"], 5, cw)
    fast = [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("fast ")]
    assert [ln.split()[-1] for ln in fast] == ["5m", "1h"]
    ct.write_csv(rows, ["agent"], cw)
    header, row = capsys.readouterr().out.splitlines()
    got = dict(zip(header.split(","), row.split(",")))
    assert (got["best"], got["best_percent"]) == ("5m", "1h")


def test_cache_ttl_rows_in_dollar_order(tmp_path, capsys):
    root = tmp_path / "projects"
    # Input is dear at list price and uncosted by COEF; reads the other way.
    write(root / "p" / "a.jsonl", [setting("inputs"), api(0), resp("a1", 5, inp=100_000)])
    write(root / "p" / "b.jsonl", [setting("reads"), api(0), resp("b1", 5, read=10_000)])
    cw = cm.load(cost_model_file(tmp_path))
    rows, causes, stats = ct.run(ttl_args(root, by=["agent"]), cw)
    a, b = rows[("inputs",)], rows[("reads",)]
    assert a.usd.actual > b.usd.actual and a.quota.actual < b.quota.actual
    ct.print_tables(rows, causes, stats, ["agent"], 0, cw)
    labels = [ln.split()[0] for ln in capsys.readouterr().out.splitlines() if ln.startswith(("inputs ", "reads "))]
    assert labels == ["inputs", "reads", "inputs", "reads"]
    ct.write_csv(rows, ["agent"], cw)
    assert [ln.split(",")[0] for ln in capsys.readouterr().out.splitlines()[1:]] == ["inputs", "reads"]


def test_cache_ttl_cause_partly_compared(tmp_path, capsys):
    root = tmp_path / "projects"
    priced = "claude-fable-5-2"  # a list price, no entry in the cost model
    for name, model in (("m", MODEL), ("f", priced)):
        write(root / "p" / f"{name}.jsonl", [
            setting("waiter"),
            api(0, model=model), resp(name + "1", 5, model=model, w1=1000),
            {"type": "user", "message": {"content": "next please"}},
            api(600, model=model), resp(name + "2", 605, model=model, read=1000),
        ])
    cw = cm.load(cost_model_file(tmp_path))
    rows, causes, stats = ct.run(ttl_args(root, by=["agent"]), cw)
    _rows, usd_causes, _stats = ct.run(ttl_args(root, by=["agent"]))
    c = causes[("waiter", "user message")]
    assert (c.n, c.quota_left_out) == (2, 1)
    assert usd_causes[("waiter", "user message")].n == 2
    assert c.saved_usd == pytest.approx(usd_causes[("waiter", "user message")].saved_usd)
    # MODEL's miss under a 5-minute TTL against its hit under a 1-hour one.
    assert c.saved_quota == pytest.approx(quota(inp=10, w5=1000, out=10) - quota(inp=10, read=1000, out=10))
    ct.print_tables(rows, causes, stats, ["agent"], 5, cw)
    cause = next(ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("waiter ") and "user" in ln)
    assert cause.endswith(f"{c.saved_usd:.2f}  {c.saved_quota:>10.3f}*")


def test_cache_ttl_model_with_coefficients_and_no_list_price(tmp_path, capsys):
    root = tmp_path / "projects"
    other = "claude-other"
    write(root / "p" / "o.jsonl", [
        setting("hitter"),
        api(0, model=other), resp("o1", 5, model=other, w1=1000),
        {"type": "user", "message": {"content": "next please"}},
        api(600, model=other), resp("o2", 605, model=other, read=1000),
    ])
    write(root / "p" / "m.jsonl", [setting("hitter"), api(0), resp("m1", 5, w1=1000),
                                   {"type": "user", "message": {"content": "next please"}},
                                   api(600), resp("m2", 605, read=1000)])
    cw = cm.load(cost_model_file(tmp_path, models={MODEL: COEF, other: COEF}))
    args = ttl_args(root)
    rows, causes, stats = ct.run(args, cw)
    r = rows[("hitter", other)]
    assert r.usd == ct.Costs(left_out=2)
    assert r.quota.left_out == 0
    assert r.quota.actual == pytest.approx(quota(inp=10, w1=1000, out=10) + quota(inp=10, read=1000, out=10))
    _rows, usd_causes, _stats = ct.run(args)
    assert {k: (c.n, c.gaps) for k, c in causes.items()} == {k: (c.n, c.gaps) for k, c in usd_causes.items()}
    assert {k: c.n for k, c in causes.items()} == {("hitter", "user message"): 1}
    ct.print_tables(rows, causes, stats, ["agent", "model"], 5, cw)
    assert "2 requests on unpriced models are counted in reqs but not in cost." in capsys.readouterr().err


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


@pytest.fixture
def ttl_tree_two_projects(ttl_tree):
    write(ttl_tree / "q" / "other.jsonl", [setting("hitter"), api(0), resp("q1", 5, w1=500), api(30)])
    return ttl_tree


@pytest.mark.parametrize("opts", [
    [],
    ["--since", ts(60), "--until", ts(600)],
    ["--project", "p"],
    ["--by", "agent,model", "--causes", "3"],
    "cost-model",
])
def test_cache_ttl_records_equal_files(ttl_tree_two_projects, tmp_path, capsys, opts):
    root = ttl_tree_two_projects
    if opts == "cost-model":
        opts = ["--cost-model", str(cost_model_file(tmp_path))]
    since = au.parse_date(opts[opts.index("--since") + 1]) if "--since" in opts else None
    until = au.parse_date(opts[opts.index("--until") + 1]) if "--until" in opts else None
    project = opts[opts.index("--project") + 1] if "--project" in opts else None
    cw = cm.load(opts[opts.index("--cost-model") + 1]) if "--cost-model" in opts else None
    records = gather(tmp_path, {"here": root}, since)
    ur = importlib.import_module("usage_records")
    args = ttl_args(root, since=since, until=until, project=project)
    files = ct.run(args, cw)
    from_records = ct.run(args, cw, ur.Input(records, ur.read_manifest(records)))
    assert from_records[0] == files[0]
    assert from_records[1] == files[1]
    assert {k: v for k, v in from_records[2].items() if k not in ("files", "unanswered")} == \
        {k: v for k, v in files[2].items() if k not in ("files", "unanswered")}
    capsys.readouterr()
    for csv_opt in ([], ["--csv"]):
        code, local, _err = run_main(ct.main, ["--root", str(root), *opts, *csv_opt], capsys)
        assert code == 0
        code, pulled, err = run_main(ct.main, ["--hosts", str(tmp_path / "hosts.toml"), *opts, *csv_opt],
                                     capsys)
        assert code == 0, err
        assert pulled == local
        code, gathered, _err = run_main(ct.main, ["--records", str(records), *opts, *csv_opt], capsys)
        assert code == 0
        assert gathered == local


@pytest.mark.parametrize("project", [None, "p"])
def test_cache_ttl_records_stats_are_the_hosts_extraction(ttl_tree_two_projects, tmp_path, capsys, project):
    root = ttl_tree_two_projects
    records = gather(tmp_path, {"here": root})
    project_opt = ["--project", project] if project else []
    capsys.readouterr()
    code, _out, err = run_main(ct.main, ["--root", str(root), *project_opt], capsys)
    assert code == 0
    files = 3 if project else 4
    unanswered = 1 if project else 2
    assert (f"\n{files} log files. {unanswered} requests logged no response (failed or interrupted) "
            "and are left out") in err
    code, _out, err = run_main(ct.main, ["--records", str(records), *project_opt], capsys)
    assert code == 0
    assert ("\n4 log files in the hosts' extraction (all projects). 2 requests there logged no response "
            "(failed or interrupted) and are left out; each still refreshed the cache, "
            "so some gaps read long.") in err


def test_cache_ttl_two_hosts(two_hosts, capsys):
    capsys.readouterr()
    code, out, _err = run_main(ct.main, ["--records", str(two_hosts), "--csv"], capsys)
    assert code == 0
    assert [ln.split(",")[:2] for ln in out.splitlines()[1:]] == [["alpha", "3"]]  # "both" once
    code, out, _err = run_main(ct.main, ["--records", str(two_hosts), "--csv", "--by", "host,agent,model"],
                               capsys)
    assert out.splitlines()[0].startswith("host,agent,model,requests,gap_first")
    rows = sorted(ln.split(",")[:4] for ln in out.splitlines()[1:])
    assert rows == [["one", "alpha", MODEL, "2"], ["two", "alpha", MODEL, "1"]]
    code, out, _err = run_main(ct.main, ["--records", str(two_hosts), "--csv", "--by", "host",
                                         "--host", "two"], capsys)
    assert [ln.split(",")[:2] for ln in out.splitlines()[1:]] == [["two", "2"]]


def test_cache_ttl_extraction_notes(tmp_path, capsys):
    root = tmp_path / "projects"
    path = write(root / "p" / "s.jsonl", [setting("alpha"), api(0), resp("m1", 1), api(2), resp("", 3)])
    with path.open("a") as fh:
        fh.write('{"type":"assistant","message":{"usage":\n')
    records = gather(tmp_path, {"here": root})
    capsys.readouterr()
    code, _out, err = run_main(ct.main, ["--records", str(records)], capsys)
    assert code == 0
    assert ("cache_ttl_model.py: the hosts' extraction skipped 1 unparseable lines "
            "(session logs and ccc audit logs)") in err
    assert ("cache_ttl_model.py: the records leave out 1 responses with no time or no id; "
            "file input counts them") in err


def test_cache_ttl_no_extraction_notes_when_nothing_left_out(ttl_tree, tmp_path, capsys):
    records = gather(tmp_path, {"here": ttl_tree})
    capsys.readouterr()
    code, _out, err = run_main(ct.main, ["--records", str(records)], capsys)
    assert code == 0
    assert err.splitlines()[0].startswith("[here] collected ")
    assert "extraction skipped" not in err and "leave out" not in err


def test_cache_ttl_failed_host_fails_the_report(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    hosts = hosts_file(tmp_path, {"gamma": tmp_path})
    runner = FailingRunner()
    assert ct.main(["--hosts", str(hosts)], runner) == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert "[gamma] ssh: connect to host gamma" in err
    assert "cache_ttl_model.py: no report: the pull failed on gamma; --host selects the other hosts" in err
    assert not (tmp_path / "state").exists()


@pytest.mark.parametrize("argv, message", [
    (["--hosts", "--records"], "--hosts and --records are two inputs"),
    (["--records", "--root", "r"], "--root reads this machine's logs"),
    (["--host", "a"], "--host needs --hosts or --records"),
    (["--by", "host"], "--by host needs --hosts or --records"),
    (["--records", "--by", "host,variant"], "--by variant: choose from host, agent, model"),
])
def test_cache_ttl_multi_host_usage_errors(argv, message, capsys):
    runner = FailingRunner()
    with pytest.raises(SystemExit) as e:
        ct.main(argv, runner)
    assert e.value.code == 2
    assert message in capsys.readouterr().err
    assert runner.calls == 0


@pytest.mark.parametrize("how", ["bad-line", "missing"])
def test_cache_ttl_unusable_records_file_exits_1(tmp_path, capsys, how):
    records, message = broken_records(tmp_path, how)
    capsys.readouterr()
    code, out, err = run_main(ct.main, ["--records", str(records), "--since", ts(0)], capsys)
    assert (code, out) == (1, "")
    assert err.endswith(f"cache_ttl_model.py: {message}\n")


def test_cache_ttl_hosts_file_error_and_bad_manifest(tmp_path, capsys):
    runner = FailingRunner()
    assert ct.main(["--hosts", str(tmp_path / "missing.toml")], runner) == 2
    assert capsys.readouterr().err.startswith("cache_ttl_model.py: hosts file not found")
    (tmp_path / "manifest.json").write_text("{}")
    assert ct.main(["--records", str(tmp_path)], runner) == 1
    out, err = capsys.readouterr()
    assert out == "" and err == f"cache_ttl_model.py: {tmp_path / 'manifest.json'} is not a format 2 manifest\n"
    assert runner.calls == 0
