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
ur = importlib.import_module("usage_records")
uc = importlib.import_module("usage_collect")
sl = importlib.import_module("session_log")

MODEL = "claude-opus-5"
T0 = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)


def at(hour: int) -> datetime:
    return T0.replace(hour=hour)


def call(mid: str, *, host: str = "ignored", agent: str = "alpha", session: str = "s1",
         project: str = "proj", start: datetime | None = T0, **over) -> dict:
    req = sl.Request(message_id=mid, request_id="req_" + mid, ts=T0, model=MODEL, input=3, output=4,
                     start=start)
    rec = {"kind": "call", "host": host, "session": session, "file": "/x.jsonl", "project": project,
           "agent": agent, "subagent": False}
    rec.update(sl.request_to_json(req))
    rec.update(over)
    return rec


def host_entry(since=None, until=None, collected="2026-12-02T00:00:00.000Z", counts=None) -> dict:
    return {"collected": collected, "since": since, "until": until,
            "counts": {"calls": 1} if counts is None else counts}


def records_dir(tmp_path: Path, hosts: dict[str, tuple[dict, list]]) -> Path:
    d = tmp_path / "records"
    d.mkdir(exist_ok=True)
    for label, (_entry, lines) in hosts.items():
        (d / f"{label}.jsonl").write_text(
            "".join(x if isinstance(x, str) else json.dumps(x) + "\n" for x in lines))
    manifest = {"format": 2, "hosts": {label: entry for label, (entry, _lines) in hosts.items()}}
    (d / "manifest.json").write_text(json.dumps(manifest, sort_keys=True))
    return d


def write_manifest(tmp_path: Path, obj) -> Path:
    d = tmp_path / "records"
    d.mkdir(exist_ok=True)
    (d / "manifest.json").write_text(obj if isinstance(obj, str) else json.dumps(obj))
    return d


def test_read_manifest_hosts_and_counts(tmp_path):
    d = write_manifest(tmp_path, {"format": 2, "hosts": {
        "alpha": host_entry(since="2026-11-01T00:00:00Z", counts={"bad_lines": 2}),
        "beta": {"collected": "2026-12-02T00:00:00Z", "since": None, "until": "2026-12-01T00:00:00Z"},
        "gamma": {"collected": "2026-12-02T00:00:00Z", "counts": [1]},
    }})
    hosts = ur.read_manifest(d)
    assert list(hosts) == ["alpha", "beta", "gamma"]
    a = hosts["alpha"]
    assert (a.label, a.collected, a.since, a.until, a.counts) == (
        "alpha", datetime(2026, 12, 2, tzinfo=timezone.utc), datetime(2026, 11, 1, tzinfo=timezone.utc),
        None, {"bad_lines": 2})
    assert hosts["beta"].until == datetime(2026, 12, 1, tzinfo=timezone.utc)
    assert hosts["beta"].counts == {} and hosts["gamma"].counts == {}


def test_host_count_is_zero_where_missing_or_not_an_integer():
    h = ur.HostInfo("alpha", T0, None, None, {"files": 7, "unanswered": True, "bad_lines": "3",
                                              "dropped": {"no_ts": 2, "no_id": None}})
    assert h.count("files") == 7 and h.count("dropped", "no_ts") == 2
    assert [h.count("unanswered"), h.count("bad_lines"), h.count("dropped", "no_id"),
            h.count("vanished"), h.count("files", "x"), h.count("dropped")] == [0] * 6


@pytest.mark.parametrize("manifest, message", [
    (None, "no manifest"),
    ("{not json", "cannot read manifest"),
    ([], "is not a format 2 manifest"),
    ({"format": "2", "hosts": {}}, "is not a format 2 manifest"),
    ({"format": 2, "hosts": []}, "is not a format 2 manifest"),
    ({"format": 2, "hosts": {}}, "no host"),
    ({"format": 2, "hosts": {"a": 1}}, "host 'a' is not an object"),
    ({"format": 2, "hosts": {"a": {"collected": None}}}, "a: collected is not a time"),
    ({"format": 2, "hosts": {"a": {"collected": "yesterday"}}}, "a: collected is not a time"),
    ({"format": 2, "hosts": {"a": host_entry(since="nope")}}, "a: since is not a time"),
    ({"format": 2, "hosts": {"a": host_entry(until=5)}}, "a: until is not a time"),
])
def test_read_manifest_errors_name_the_manifest(tmp_path, manifest, message):
    d = tmp_path / "records"
    d.mkdir()
    if manifest is not None:
        write_manifest(tmp_path, manifest)
    with pytest.raises(ur.RecordsError) as e:
        ur.read_manifest(d)
    assert message in str(e.value)
    assert str(d / "manifest.json") in str(e.value)


def test_iter_calls_rebuilds_requests_in_label_order(tmp_path):
    d = records_dir(tmp_path, {
        "alpha": (host_entry(), [call("a1", host="elsewhere", agent="x", session="sa"),
                                 {"kind": "span", "session": "sa"}, "\n",
                                 call("a2", subagent=True, start=None)]),
        "beta": (host_entry(), [call("b1", project="other")]),
    })
    got = list(ur.iter_calls(d, ["beta", "alpha"]))
    assert [(c.host, c.request.message_id) for c in got] == [("beta", "b1"), ("alpha", "a1"), ("alpha", "a2")]
    b1, a1, a2 = got
    assert (b1.project, a1.agent, a1.session, a1.subagent, a2.subagent) == ("other", "x", "sa", False, True)
    assert a1.request == sl.request_from_json(call("a1"))
    assert a1.request.key == ("a1", "req_a1") and a2.request.start is None
    assert list(ur.iter_calls(d, [])) == []


def test_iter_calls_skips_run_records(tmp_path):
    run = {"kind": "run", "inv": "i1", "ts": "not looked at", "usage": "nor this"}
    d = records_dir(tmp_path, {"alpha": (host_entry(), [run, call("a1"), run])})
    assert [c.request.message_id for c in ur.iter_calls(d, ["alpha"])] == ["a1"]


def run_line(inv: str, **over) -> dict:
    rec = {"kind": "run", "host": "ignored", "inv": inv, "trace": "t1", "ts": "2026-12-01T10:00:00.000Z",
           "session": "s1", "agent": "impl", "variant": "full/agents", "profile": "p1",
           "harness": "claude", "cwd": "/w",
           "usage": [{"model": MODEL, "input": 1, "cache_write_5m": 2, "cache_write_1h": 3,
                      "cache_read": 4, "output": 5, "cost_usd": 0.5}]}
    rec.update(over)
    return rec


def test_iter_runs_in_host_and_file_order(tmp_path):
    d = records_dir(tmp_path, {
        "alpha": (host_entry(), [run_line("a1"), call("c1"), {"kind": "span", "session": "s"},
                                 run_line("a2", profile=None, cwd=None, usage=[])]),
        "beta": (host_entry(), [run_line("b1", usage=[dict(run_line("x")["usage"][0], cost_usd=None)])]),
    })
    got = list(ur.iter_runs(d, ["beta", "alpha"]))
    assert [(r.host, r.inv) for r in got] == [("beta", "b1"), ("alpha", "a1"), ("alpha", "a2")]
    b1, a1, a2 = got
    assert a1 == ur.Run(host="alpha", inv="a1", ts=T0, session="s1", agent="impl", variant="full/agents",
                        profile="p1", harness="claude", cwd="/w",
                        usage=[ur.RunUsage(MODEL, 1, 2, 3, 4, 5, 0.5)])
    assert (a2.profile, a2.cwd, a2.usage) == (None, None, [])
    assert b1.usage[0].cost_usd is None
    assert [r.inv for r in ur.Input(d, ur.read_manifest(d)).runs()] == ["a1", "a2", "b1"]


@pytest.mark.parametrize("over, message", [
    ({"inv": 3}, "inv is not a string"),
    ({"session": None}, "session is not a string"),
    ({"agent": None}, "agent is not a string"),
    ({"variant": 1}, "variant is not a string"),
    ({"harness": None}, "harness is not a string"),
    ({"profile": 1}, "profile is not a string or null"),
    ({"cwd": []}, "cwd is not a string or null"),
    ({"ts": "later"}, "ts is not a time"),
    ({"ts": None}, "ts is not a time"),
    ({"usage": {}}, "usage is not a list"),
    ({"usage": [{"input": 1}]}, "usage[0] has no model"),
    ({"usage": ["x"]}, "usage[0] has no model"),
    ({"usage": [dict(run_line("x")["usage"][0], output=-1)]}, "usage[0].output is not a non-negative integer"),
    ({"usage": [dict(run_line("x")["usage"][0], input=True)]}, "usage[0].input is not a non-negative integer"),
    ({"usage": [dict(run_line("x")["usage"][0], cache_read=1.5)]},
     "usage[0].cache_read is not a non-negative integer"),
    ({"usage": [dict(run_line("x")["usage"][0], cost_usd="1")]}, "usage[0].cost_usd is not a finite number or null"),
    ({"usage": [dict(run_line("x")["usage"][0], cost_usd=False)]},
     "usage[0].cost_usd is not a finite number or null"),
    ({"usage": [dict(run_line("x")["usage"][0], cost_usd=float("nan"))]},
     "usage[0].cost_usd is not a finite number or null"),
    ({"usage": [dict(run_line("x")["usage"][0], cost_usd=float("inf"))]},
     "usage[0].cost_usd is not a finite number or null"),
])
def test_iter_runs_malformed_line_names_file_and_line(tmp_path, over, message):
    d = records_dir(tmp_path, {"alpha": (host_entry(), [call("c1"), dict(run_line("a1"), **over)])})
    with pytest.raises(ur.RecordsError) as e:
        list(ur.iter_runs(d, ["alpha"]))
    assert str(e.value) == f"{d / 'alpha.jsonl'}:2: {message}"


def test_iter_runs_unknown_kind_raises(tmp_path):
    d = records_dir(tmp_path, {"alpha": (host_entry(), [{"kind": "other"}])})
    with pytest.raises(ur.RecordsError, match="unknown record kind 'other'"):
        list(ur.iter_runs(d, ["alpha"]))


@pytest.mark.parametrize("fmt", [1, 9])
def test_manifest_of_another_format_says_to_collect_again(tmp_path, fmt):
    d = write_manifest(tmp_path, {"format": fmt, "hosts": {"a": host_entry()}})
    with pytest.raises(ur.RecordsError) as e:
        ur.read_manifest(d)
    assert str(e.value) == (f"{d / 'manifest.json'} is format {fmt}; this reader reads format 2: "
                            f"remove {d} and collect again with usage_collect.py")


@pytest.mark.parametrize("line, message", [
    ("[1]\n", "not a JSON object"),
    ("{oops\n", "not a JSON object"),
    ({"kind": "end"}, "unknown record kind 'end'"),
    ({"kind": "call"}, "session is not a string"),
    (call("m", project=None), "project is not a string"),
    (call("m", agent=1), "agent is not a string"),
    (call("m", model=None), "model is not a string"),
    (call("m", message_id=None), "message_id is not a string"),
    (call("m", ts=None), "ts is not a time"),
    (call("m", ts="later"), "ts is not a time"),
    (call("m", input=-1), "input is not a non-negative integer"),
    (call("m", output="4"), "output is not a non-negative integer"),
    (call("m", cache_read=True), "cache_read is not a non-negative integer"),
    (call("m", cache_write_1h=1.5), "cache_write_1h is not a non-negative integer"),
    ({k: v for k, v in call("m").items() if k != "request_id"}, "not a call record: KeyError"),
    ({k: v for k, v in call("m").items() if k != "start"}, "not a call record: KeyError: 'start'"),
    ({k: v for k, v in call("m").items() if k != "prev"}, "not a call record: KeyError: 'prev'"),
    ({**call("m"), "start": "not-a-time"}, "not a call record: ValueError: start is not a time: 'not-a-time'"),
    ({**call("m"), "start": 5}, "not a call record: ValueError: start is not a time: 5"),
    (call("m", ttl=60), "not a call record: ValueError: ttl is not a string or null: 60"),
    (call("m", prev=[1]), "not a call record: ValueError: prev is not an object or null: [1]"),
    (call("m", prev={"ttl": "1h", "cached": 0}),
     "not a call record: ValueError: prev.start is not a time: None"),
    (call("m", prev={"start": "bogus", "ttl": "5m", "cached": 0}),
     "not a call record: ValueError: prev.start is not a time: 'bogus'"),
    (call("m", prev={"start": "2026-12-01T09:00:00Z", "ttl": 5, "cached": 0}),
     "not a call record: ValueError: prev.ttl is not a string or null: 5"),
    (call("m", prev={"start": "2026-12-01T09:00:00Z", "ttl": "5m", "cached": "7"}),
     "not a call record: ValueError: prev.cached is not a non-negative integer: '7'"),
    (call("m", shared_read=-1), "not a call record: ValueError: shared_read is not a non-negative integer: -1"),
    (call("m", unanswered_before=None),
     "not a call record: ValueError: unanswered_before is not a non-negative integer: None"),
])
def test_iter_calls_bad_line_names_file_and_line(tmp_path, line, message):
    d = records_dir(tmp_path, {"alpha": (host_entry(), [call("ok"), line])})
    with pytest.raises(ur.RecordsError) as e:
        list(ur.iter_calls(d, ["alpha"]))
    assert f"{d / 'alpha.jsonl'}:2: {message}" in str(e.value)


def test_iter_calls_missing_host_file(tmp_path):
    d = records_dir(tmp_path, {"alpha": (host_entry(), [call("ok")])})
    with pytest.raises(ur.RecordsError) as e:
        list(ur.iter_calls(d, ["alpha", "beta"]))
    assert str(e.value) == f"no records file for host beta: {d / 'beta.jsonl'}"


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="x")
    ap.add_argument("--by", default="agent")
    ap.add_argument("--root", action="append", type=Path)
    ur.add_arguments(ap)
    return ap


def parse(argv: list[str]) -> argparse.Namespace:
    ap = parser()
    args = ap.parse_args(argv)
    ur.check_arguments(ap, args)
    return args


def test_options_default_to_the_collectors_paths(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    assert parse(["--hosts"]).hosts == uc.default_hosts_file()
    assert parse(["--records"]).records == uc.default_out_dir()
    args = parse(["--records", "d", "--host", "a", "--host", "b", "--by", "host,agent"])
    assert (args.records, args.host) == (Path("d"), ["a", "b"])
    args = parse([])
    assert (args.hosts, args.records, args.host, ur.from_hosts(args)) == (None, None, None, False)


@pytest.mark.parametrize("argv, message", [
    (["--hosts", "h", "--records", "d"], "--hosts and --records are two inputs"),
    (["--hosts", "h", "--root", "r"], "--root reads this machine's logs"),
    (["--records", "d", "--root", "r"], "--root reads this machine's logs"),
    (["--host", "a"], "--host needs --hosts or --records"),
    (["--by", "agent, host"], "--by host needs --hosts or --records"),
])
def test_usage_errors(argv, message, capsys):
    with pytest.raises(SystemExit) as e:
        parse(argv)
    assert e.value.code == 2
    assert message in capsys.readouterr().err


def test_open_input_without_either_option_yields_none():
    with ur.open_input(parse([]), None, None, "x") as inp:
        assert inp is None


def test_records_coverage_notes_and_host_selection(tmp_path, capsys):
    d = records_dir(tmp_path, {
        "beta": (host_entry(since="2026-12-01T05:00:00Z", until="2026-12-01T20:00:00Z"), [call("b1")]),
        "alpha": (host_entry(), [call("a1")]),
    })
    with ur.open_input(parse(["--records", str(d)]), at(6), at(12), "x") as inp:
        assert list(inp.hosts) == ["alpha", "beta"]
        assert [c.host for c in inp.calls()] == ["alpha", "beta"]
    err = capsys.readouterr().err.splitlines()
    assert err == [
        "[alpha] collected 2026-12-02T00:00:00.000Z, calls from the beginning to then",
        "[beta] collected 2026-12-02T00:00:00.000Z, calls from 2026-12-01T05:00:00.000Z "
        "to 2026-12-01T20:00:00.000Z",
    ]
    with ur.open_input(parse(["--records", str(d), "--host", "beta"]), None, None, "x") as inp:
        assert list(inp.hosts) == ["beta"]
        assert [c.request.message_id for c in inp.calls()] == ["b1"]
    with pytest.raises(ur.RecordsError) as e:
        with ur.open_input(parse(["--records", str(d), "--host", "gamma"]), None, None, "x"):
            pass
    assert str(e.value) == f"no such host in {d / 'manifest.json'}: gamma"


def test_records_coverage_warnings(tmp_path, capsys):
    d = records_dir(tmp_path, {
        "alpha": (host_entry(since="2026-12-01T05:00:00Z"), []),
        "beta": (host_entry(until="2026-12-01T20:00:00Z"), []),
    })

    def warnings(since, until) -> list[str]:
        with ur.open_input(parse(["--records", str(d)]), since, until, "x"):
            pass
        return [ln for ln in capsys.readouterr().err.splitlines() if "warning" in ln]

    assert warnings(at(5), at(20)) == []
    assert warnings(None, None) == [
        "x: warning: [alpha] the records start at 2026-12-01T05:00:00.000Z; the report's window starts earlier"]
    assert warnings(at(4), at(21)) == [
        "x: warning: [alpha] the records start at 2026-12-01T05:00:00.000Z; the report's window starts earlier",
        "x: warning: [beta] the records end at 2026-12-01T20:00:00.000Z; the report's window ends later",
    ]
    # With no until, the records end when they were collected.
    assert warnings(at(5), datetime(2026, 12, 3, tzinfo=timezone.utc)) == [
        "x: warning: [alpha] the records end at 2026-12-02T00:00:00.000Z; the report's window ends later",
        "x: warning: [beta] the records end at 2026-12-01T20:00:00.000Z; the report's window ends later",
    ]


def test_extraction_notes(tmp_path, capsys):
    counts = {"bad_lines": 2, "dropped": {"no_ts": 1, "no_id": 3, "duplicate": 9}}
    d = records_dir(tmp_path, {
        "alpha": (host_entry(counts=counts), []),
        "beta": (host_entry(counts={"bad_lines": 1, "dropped": {"no_id": 1}}), []),
        "gamma": (host_entry(counts={"bad_lines": 0, "dropped": {"no_ts": 0, "no_id": 0}}), []),
    })
    with ur.open_input(parse(["--records", str(d), "--host", "alpha", "--host", "beta"]), None, None, "x"):
        pass
    err = capsys.readouterr().err.splitlines()
    assert err[2:] == [
        "x: the hosts' extraction skipped 3 unparseable lines (session logs and ccc audit logs)",
        "x: the records leave out 5 responses with no time or no id; file input counts them",
    ]
    with ur.open_input(parse(["--records", str(d), "--host", "gamma"]), None, None, "x"):
        pass
    assert capsys.readouterr().err.count("\n") == 1


TRAILER = {"kind": "end", "format": 2, "calls": 1, "spans": 0, "runs": None, "files": 1, "vanished": 0,
           "bad_lines": 0, "unanswered": 0, "dropped": {"no_ts": 0, "no_id": 0}}


class FakeRunner:
    """Answers per host label with (exit code, stdout lines); records each argv."""

    def __init__(self, answers: dict[str, tuple[int, list]]):
        self.answers = answers
        self.calls: list[list[str]] = []
        self.dirs: list[Path] = []

    def __call__(self, argv, bundle, stdout_path, relay):
        self.calls.append(argv)
        self.dirs.append(stdout_path.parent)
        code, lines = self.answers[stdout_path.name.removesuffix(".jsonl.partial")]
        stdout_path.write_text("".join(json.dumps(x) + "\n" for x in lines))
        relay("extracting")
        return code


def hosts_toml(tmp_path: Path, labels: list[str]) -> Path:
    p = tmp_path / "hosts.toml"
    p.write_text("".join(f'[hosts.{label}]\nroots = ["/nowhere"]\n' for label in labels))
    return p


def test_pull_collects_into_a_temporary_directory(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    hosts = hosts_toml(tmp_path, ["gamma", "alpha", "beta"])
    runner = FakeRunner({"gamma": (0, [call("g1"), TRAILER]),
                         "alpha": (0, [call("a1"), dict(TRAILER, bad_lines=4)])})
    args = parse(["--hosts", str(hosts), "--host", "alpha", "--host", "gamma"])
    with ur.open_input(args, at(3), at(9), "x", runner) as inp:
        assert list(inp.hosts) == ["gamma", "alpha"]
        assert [(c.host, c.request.message_id) for c in inp.calls()] == [("gamma", "g1"), ("alpha", "a1")]
        tmp = inp.dir
        assert tmp.is_dir() and (tmp.stat().st_mode & 0o777) == 0o700
    assert not tmp.exists()
    assert set(runner.dirs) == {tmp}
    for argv in runner.calls:
        assert argv[argv.index("--since") + 1] == "2026-12-01T03:00:00.000Z"
        assert "--until" not in argv
    assert not (tmp_path / "state").exists()
    err = capsys.readouterr().err
    assert "[gamma] extracting" in err and "[alpha] extracting" in err
    assert "x: the hosts' extraction skipped 4 unparseable lines" in err
    assert "collected" not in err


def test_pull_failed_host_and_cleanup_on_error(tmp_path):
    hosts = hosts_toml(tmp_path, ["alpha", "beta"])
    runner = FakeRunner({"alpha": (0, [call("a1"), TRAILER]), "beta": (255, [])})
    with pytest.raises(ur.PullFailed) as e:
        with ur.open_input(parse(["--hosts", str(hosts)]), None, None, "x", runner):
            pass
    assert str(e.value) == "no report: the pull failed on beta; --host selects the other hosts"
    assert not runner.dirs[0].exists()
    runner = FakeRunner({"alpha": (0, [call("a1"), TRAILER])})
    with pytest.raises(RuntimeError):
        with ur.open_input(parse(["--hosts", str(hosts), "--host", "alpha"]), None, None, "x", runner):
            raise RuntimeError("interrupted")
    assert not runner.dirs[0].exists()


def test_pull_hosts_file_errors_run_nothing(tmp_path):
    runner = FakeRunner({})
    with pytest.raises(uc.UsageError, match="hosts file not found"):
        with ur.open_input(parse(["--hosts", str(tmp_path / "missing.toml")]), None, None, "x", runner):
            pass
    hosts = hosts_toml(tmp_path, ["alpha"])
    with pytest.raises(uc.UsageError, match="no such host in the hosts file: zeta"):
        with ur.open_input(parse(["--hosts", str(hosts), "--host", "zeta"]), None, None, "x", runner):
            pass
    assert runner.calls == []


def test_extraction_notes_for_runs(tmp_path, capsys):
    d = records_dir(tmp_path, {
        "alpha": (host_entry(counts={"bad_lines": 2, "runs": 3,
                                     "dropped": {"no_ts": 1, "no_id": 3, "bad_runs": 2}}), []),
        "beta": (host_entry(counts={"bad_lines": 0, "runs": None, "dropped": {"bad_runs": 0}}), []),
        "gamma": (host_entry(counts={"runs": 0, "dropped": {"bad_runs": 1}}), []),
    })
    with ur.open_input(parse(["--records", str(d)]), None, None, "x", what="runs"):
        pass
    err = capsys.readouterr().err.splitlines()
    assert [ln.split(", ", 1)[1] for ln in err[:3]] == ["runs from the beginning to then"] * 3
    assert err[3:] == [
        "x: the hosts' extraction skipped 2 unparseable lines (session logs and ccc audit logs)",
        "x: the records leave out 3 runs whose end record has no usable time or token count",
        "x: [beta] was collected without a ccc audit directory: no runs",
    ]
    with ur.open_input(parse(["--records", str(d), "--host", "gamma"]), None, None, "x", what="runs"):
        pass
    assert capsys.readouterr().err.splitlines()[1:] == [
        "x: the records leave out 1 runs whose end record has no usable time or token count"]
    with ur.open_input(parse(["--records", str(d), "--host", "beta"]), None, None, "x"):
        pass
    err = capsys.readouterr().err
    assert "calls from" in err and "no runs" not in err


def test_pull_notes_for_runs(tmp_path, capsys):
    hosts = hosts_toml(tmp_path, ["alpha", "beta"])
    runner = FakeRunner({"alpha": (0, [run_line("r1"), dict(TRAILER, calls=0, runs=1,
                                                            dropped={"bad_runs": 2})]),
                         "beta": (0, [call("b1"), TRAILER])})
    with ur.open_input(parse(["--hosts", str(hosts)]), None, None, "x", runner, what="runs") as inp:
        assert [(r.host, r.inv) for r in inp.runs()] == [("alpha", "r1")]
    err = capsys.readouterr().err
    assert "x: the records leave out 2 runs whose end record has no usable time or token count\n" in err
    assert "x: [beta] was collected without a ccc audit directory: no runs\n" in err
    assert "[alpha] was collected" not in err and "responses" not in err and "collected 20" not in err
