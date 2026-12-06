from __future__ import annotations

import importlib
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"

sys.path.insert(0, str(SCRIPTS))
ux = importlib.import_module("usage_extract")

MODEL = "claude-opus-5"
SECRET = "fixture-secret-text"


def ts(sec: int) -> str:
    return f"2026-12-01T{10 + sec // 3600:02d}:{sec % 3600 // 60:02d}:{sec % 60:02d}.000Z"


def api(sec: int, ttl: str = "1h") -> dict:
    return {"type": "api-request", "timestamp": ts(sec), "params": {"model": MODEL},
            "cacheControl": [{"value": {"type": "ephemeral", "ttl": ttl}}]}


def resp(mid: str | None, sec: int | None, *, read: int = 0, session: str = "s") -> dict:
    usage = {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": read,
             "cache_creation_input_tokens": 0}
    msg = {"model": MODEL, "usage": usage, "content": [{"type": "text", "text": SECRET}]}
    if mid is not None:
        msg["id"] = mid
    d = {"type": "assistant", "requestId": f"req_{mid}", "sessionId": session,
         "entrypoint": "sdk-cli", "message": msg}
    if sec is not None:
        d["timestamp"] = ts(sec)
    return d


def user_text(text: str = SECRET) -> dict:
    return {"type": "user", "message": {"role": "user", "content": text}}


def owner(acct: str) -> dict:
    return {"type": "session-owner", "accountUuid": acct, "organizationUuid": "org-x", "sessionId": "s"}


def write(path: Path, lines: list) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(x) + "\n" for x in lines))
    return path


def run(capsys, *args: str) -> tuple[int, list[dict], str]:
    code = ux.main(list(args))
    cap = capsys.readouterr()
    return code, [json.loads(line) for line in cap.out.splitlines()], cap.err


def calls(records):
    return [r for r in records if r["kind"] == "call"]


def spans(records, source=None):
    return [r for r in records if r["kind"] == "span" and (source is None or r["source"] == source)]


@pytest.fixture
def tree(tmp_path):
    root = tmp_path / "projects"
    write(root / "proj" / "s-top.jsonl", [
        {"type": "agent-setting", "agentSetting": "worker"},
        owner("acct-1"),
        user_text(),
        api(0), resp("m1", 3),
        api(60), resp("m2", 62, read=100),
    ])
    sub = write(root / "proj" / "s-top" / "subagents" / "agent-a.jsonl", [
        api(10), resp("m3", 12),
    ])
    sub.with_suffix(".meta.json").write_text(json.dumps({"agentType": "Explore"}))
    return root




def test_call_record_fields(tree, capsys):
    code, recs, _ = run(capsys, "--root", str(tree))
    assert code == 0
    by_id = {r["message_id"]: r for r in calls(recs)}
    assert list(by_id) == ["m1", "m2", "m3"]
    m2 = by_id["m2"]
    assert m2 == {
        "kind": "call", "session": "s-top", "file": str(tree / "proj" / "s-top.jsonl"),
        "project": "proj", "agent": "worker", "subagent": False,
        "message_id": "m2", "request_id": "req_m2", "ts": ts(62), "model": MODEL,
        "input": 10, "cache_write_5m": 0, "cache_write_1h": 0, "cache_read": 100, "output": 5,
        "speed": None, "entrypoint": "sdk-cli", "start": ts(60), "ttl": "1h",
        "trigger": "(no new input: retry, continuation)", "unanswered_before": 0,
        "prev": {"start": ts(0), "ttl": "1h", "cached": 0}, "shared_read": 0,
    }
    assert by_id["m1"]["trigger"] == "user message"
    m3 = by_id["m3"]
    assert (m3["session"], m3["agent"], m3["subagent"]) == ("s-top", "task:Explore", True)
    assert recs[-1]["kind"] == "end"


def test_no_message_text_in_any_record(tree, capsys):
    _, recs, _ = run(capsys, "--root", str(tree))
    assert SECRET not in json.dumps(recs)


def test_window_on_ts_and_drop_counts(tmp_path, capsys):
    root = tmp_path / "projects"
    write(root / "p" / "s.jsonl", [
        api(0), resp("early", 1),
        api(100), resp("inside", 101),
        api(200), resp(None, 201),
        api(300), resp("nots", None),
        api(400), resp("late", 4000),
    ])
    code, recs, _ = run(capsys, "--root", str(root), "--since", ts(50), "--until", ts(3600))
    assert code == 0
    assert [r["message_id"] for r in calls(recs)] == ["inside"]
    end = recs[-1]
    assert end["dropped"] == {"no_id": 1, "no_ts": 1, "out_of_window": 2, "duplicate": 0,
                              "bad_spans": 0, "no_session": 0, "bad_runs": 0}
    assert end["calls"] == 1


def test_until_alone_excludes_its_own_time(tmp_path, capsys):
    root = tmp_path / "projects"
    write(root / "p" / "s.jsonl", [api(0), resp("a", 1), api(5), resp("b", 10)])
    _, recs, _ = run(capsys, "--root", str(root), "--until", ts(10))
    assert [r["message_id"] for r in calls(recs)] == ["a"]


@pytest.mark.parametrize("original_first", [True, False])
def test_paired_copy_wins_in_either_file_order(tmp_path, capsys, original_first):
    root = tmp_path / "projects"
    orig, copy = ("s-a", "s-b") if original_first else ("s-b", "s-a")
    write(root / "p" / f"{orig}.jsonl", [api(0), resp("m-shared", 3, session=orig)])
    write(root / "p" / f"{copy}.jsonl", [resp("m-shared", 3, session=copy), api(20), resp("m-own", 21)])
    _, recs, _ = run(capsys, "--root", str(root))
    by_id = {r["message_id"]: r for r in calls(recs)}
    assert by_id["m-shared"]["session"] == orig
    assert by_id["m-shared"]["start"] == ts(0)
    assert len(calls(recs)) == 2
    assert recs[-1]["dropped"]["duplicate"] == 1


def test_unpaired_duplicates_keep_the_first(tmp_path, capsys):
    root = tmp_path / "projects"
    write(root / "p" / "s-a.jsonl", [resp("m", 3)])
    write(root / "p" / "s-b.jsonl", [resp("m", 3)])
    _, recs, _ = run(capsys, "--root", str(root))
    assert [r["session"] for r in calls(recs)] == ["s-a"]


def test_trailer_counts(tmp_path, capsys):
    root = tmp_path / "projects"
    path = write(root / "p" / "s.jsonl", [api(0), api(1), resp("a", 2), api(5)])
    with path.open("a") as fh:
        fh.write('{"type":"assistant","message":{"usage"')
    _, recs, _ = run(capsys, "--root", str(root))
    assert recs[-1] == {"kind": "end", "format": 2, "calls": 1, "spans": 0, "runs": None, "files": 1,
                        "vanished": 0, "bad_lines": 1, "unanswered": 2,
                        "dropped": {"no_id": 0, "no_ts": 0, "out_of_window": 0, "duplicate": 0,
                                    "bad_spans": 0, "no_session": 0, "bad_runs": 0}}


def test_since_skips_files_modified_before_it(tmp_path, capsys):
    root = tmp_path / "projects"
    old = write(root / "p" / "old.jsonl", [api(0), resp("a", 1)])
    os.utime(old, (0, 0))
    write(root / "p" / "new.jsonl", [api(0), resp("b", 1)])
    _, recs, _ = run(capsys, "--root", str(root), "--since", "2026-12-01")
    assert [r["message_id"] for r in calls(recs)] == ["b"]
    assert recs[-1]["files"] == 1


def test_missing_root_exits_1_without_output(tmp_path, capsys):
    code, recs, err = run(capsys, "--root", str(tmp_path / "nope"))
    assert code == 1 and recs == []
    assert "not a directory" in err


def test_unreadable_session_file_fails_naming_it(tmp_path, capsys):
    if os.geteuid() == 0:
        pytest.skip("root reads any file")
    root = tmp_path / "projects"
    path = write(root / "p" / "s.jsonl", [api(0), resp("a", 1)])
    path.chmod(0)
    try:
        code, recs, err = run(capsys, "--root", str(root))
    finally:
        path.chmod(stat.S_IRUSR | stat.S_IWUSR)
    assert code == 1 and recs == []
    assert str(path) in err


def test_session_file_deleted_after_listing_is_counted_not_fatal(tmp_path, capsys, monkeypatch):
    root = tmp_path / "projects"
    write(root / "p" / "a.jsonl", [api(0), resp("a", 1)])
    gone = write(root / "p" / "b.jsonl", [api(2), resp("b", 3)])
    listed = ux.iter_session_files

    def walk(*args, **kw):
        for item in listed(*args, **kw):
            if item[0] == gone:
                gone.unlink()
            yield item
    monkeypatch.setattr(ux, "iter_session_files", walk)
    code, recs, _ = run(capsys, "--root", str(root), "--since", "2026-01-01")
    assert code == 0
    assert [c["message_id"] for c in calls(recs)] == ["a"]
    assert (recs[-1]["files"], recs[-1]["vanished"]) == (1, 1)


def test_tilde_is_expanded_by_the_extractor(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    write(tmp_path / "projects" / "p" / "s.jsonl", [api(0), resp("a", 1)])
    code, recs, _ = run(capsys, "--root", "~/projects")
    assert code == 0 and len(calls(recs)) == 1


def test_brenn_options_go_together(tmp_path):
    with pytest.raises(SystemExit) as e:
        ux.main(["--root", str(tmp_path), "--brenn-bin", "/bin/true"])
    assert e.value.code == 2




def audit(tmp_path: Path, records: list, name: str = "trace-1") -> Path:
    d = tmp_path / "audit"
    write(d / f"{name}.jsonl", records)
    write(d / "traces.jsonl", [{"trace": name, "agents_config": "x"}])
    return d


def spawn(inv: str, sec: int, session: str | None = "sess-1", *, profile: str | None = "team01",
          auth: str | None = "config-dir", harness: str = "claude") -> dict:
    return {"t": "spawn", "ts": ts(sec), "inv": inv, "harness": harness, "model": MODEL,
            "profile": profile, "auth": auth, "session": session}


def end(inv: str, sec: int, session: str | None = "sess-1") -> dict:
    return {"t": "end", "ts": ts(sec), "inv": inv, "exit": 0, "session": session}


def turn(inv: str, session: str) -> dict:
    return {"t": "turn", "ts": ts(0), "inv": inv, "session": session}


def session_rec(inv: str, session: str) -> dict:
    return {"t": "session", "ts": ts(0), "inv": inv, "session": session}


def ccc_spans(tmp_path, capsys, records, *extra):
    root = tmp_path / "projects"
    root.mkdir(exist_ok=True)
    code, recs, err = run(capsys, "--root", str(root), "--ccc-audit", str(audit(tmp_path, records)), *extra)
    assert code == 0, err
    return spans(recs, "ccc"), recs[-1]


def brief(s: dict) -> tuple:
    return (s["session"], s["profile"], s["from"], s["until"])


def test_ccc_spawn_and_end(tmp_path, capsys):
    got, _ = ccc_spans(tmp_path, capsys, [
        {"t": "start", "ts": ts(0), "inv": "i1", "cmd": "run"}, spawn("i1", 1), end("i1", 100)])
    assert got == [{"kind": "span", "source": "ccc", "session": "sess-1", "profile": "team01",
                    "auth": "config-dir", "account": None, "from": ts(1), "until": ts(100),
                    "origin": None, "app": None}]


def test_ccc_two_spawns_in_one_invocation(tmp_path, capsys):
    got, _ = ccc_spans(tmp_path, capsys, [
        spawn("i1", 1), spawn("i1", 50, profile="team02"), end("i1", 100)])
    assert [brief(s) for s in got] == [("sess-1", "team01", ts(1), ts(50)),
                                       ("sess-1", "team02", ts(50), ts(100))]


def test_ccc_no_end_is_open(tmp_path, capsys):
    got, _ = ccc_spans(tmp_path, capsys, [spawn("i1", 1)])
    assert [brief(s) for s in got] == [("sess-1", "team01", ts(1), None)]


def test_ccc_end_session_differing_wins(tmp_path, capsys):
    got, _ = ccc_spans(tmp_path, capsys, [spawn("i1", 1), end("i1", 100, session="sess-2")])
    assert [s["session"] for s in got] == ["sess-2"]


def test_ccc_fork_without_end_takes_the_last_turn(tmp_path, capsys):
    got, _ = ccc_spans(tmp_path, capsys, [
        spawn("i1", 1, session=None), turn("i1", "sess-a"), turn("i1", "sess-b")])
    assert [brief(s) for s in got] == [("sess-b", "team01", ts(1), None)]


def test_ccc_fork_without_turn_takes_the_session_record(tmp_path, capsys):
    got, _ = ccc_spans(tmp_path, capsys, [spawn("i1", 1, session=None), session_rec("i1", "sess-s")])
    assert [s["session"] for s in got] == ["sess-s"]


def test_ccc_end_wins_over_a_differing_turn(tmp_path, capsys):
    got, _ = ccc_spans(tmp_path, capsys, [
        spawn("i1", 1), turn("i1", "sess-t"), end("i1", 100, session="sess-e")])
    assert [s["session"] for s in got] == ["sess-e"]


def test_ccc_null_session_alone_is_dropped(tmp_path, capsys):
    got, trailer = ccc_spans(tmp_path, capsys, [spawn("i1", 1, session=None)])
    assert got == []
    assert trailer["dropped"]["no_session"] == 1


def test_ccc_null_first_spawn_takes_the_invocation_session(tmp_path, capsys):
    got, _ = ccc_spans(tmp_path, capsys, [
        spawn("i1", 1, session=None), spawn("i1", 50, session="sess-x", profile="team02"),
        end("i1", 100, session="sess-y")])
    assert [brief(s) for s in got] == [("sess-y", "team01", ts(1), ts(50)),
                                       ("sess-y", "team02", ts(50), ts(100))]


def test_ccc_two_spawns_without_end_take_the_last_spawn_session(tmp_path, capsys):
    got, _ = ccc_spans(tmp_path, capsys, [
        spawn("i1", 1, session=None), spawn("i1", 50, session="sess-x", profile="team02")])
    assert [brief(s) for s in got] == [("sess-x", "team01", ts(1), ts(50)),
                                       ("sess-x", "team02", ts(50), None)]
    got, _ = ccc_spans(tmp_path, capsys, [
        spawn("i1", 1, session="sess-a"), spawn("i1", 50, session="sess-b", profile="team02")])
    assert [brief(s) for s in got] == [("sess-a", "team01", ts(1), ts(50)),
                                       ("sess-b", "team02", ts(50), None)]


def test_ccc_earlier_spawn_keeps_its_own_session(tmp_path, capsys):
    got, _ = ccc_spans(tmp_path, capsys, [
        spawn("i1", 1, session="sess-x"), spawn("i1", 50, session="sess-x"),
        end("i1", 100, session="sess-y")])
    assert [s["session"] for s in got] == ["sess-x", "sess-y"]


def test_ccc_non_claude_harness_skipped(tmp_path, capsys):
    got, _ = ccc_spans(tmp_path, capsys, [spawn("i1", 1, harness="codex"), end("i1", 100)])
    assert got == []


def test_ccc_api_key_and_ambient_spans_emitted(tmp_path, capsys):
    got, _ = ccc_spans(tmp_path, capsys, [
        spawn("i1", 1, profile="team", auth="api-key"), end("i1", 10),
        spawn("i2", 20, session="sess-2", profile=None, auth=None), end("i2", 30, session="sess-2")])
    assert [(s["profile"], s["auth"]) for s in got] == [("team", "api-key"), (None, None)]


def test_ccc_window_overlap(tmp_path, capsys):
    got, _ = ccc_spans(tmp_path, capsys, [
        spawn("before", 1, "a"), end("before", 10, "a"),
        spawn("across", 20, "b"), end("across", 200, "b"),
        spawn("open", 30, "c"),
        spawn("after", 500, "d"), end("after", 600, "d"),
    ], "--since", ts(100), "--until", ts(500))
    assert [s["session"] for s in got] == ["b", "c"]


def test_ccc_bad_lines_and_bad_spans(tmp_path, capsys):
    d = audit(tmp_path, [spawn("i1", 1), end("i1", 10), {**spawn("i2", 0, "b"), "ts": "garbage"},
                         spawn("i3", 2, "c"), {**end("i3", 9, "c"), "ts": "later"}])
    with (d / "trace-1.jsonl").open("a") as fh:
        fh.write("not json\n")
    root = tmp_path / "projects"
    root.mkdir()
    _, recs, _ = run(capsys, "--root", str(root), "--ccc-audit", str(d))
    assert [s["session"] for s in spans(recs, "ccc")] == ["sess-1"]
    assert recs[-1]["bad_lines"] == 1
    assert recs[-1]["dropped"]["bad_spans"] == 2


def test_ccc_audit_not_a_directory_fails(tmp_path, capsys):
    root = tmp_path / "projects"
    root.mkdir()
    code, recs, err = run(capsys, "--root", str(root), "--ccc-audit", str(tmp_path / "none"))
    assert code == 1 and recs == []
    assert "not a directory" in err


# ---- run records ------------------------------------------------------------

def claude_usage(**over) -> dict:
    mu = {"inputTokens": 10, "outputTokens": 5, "cacheReadInputTokens": 100,
          "cacheCreationInputTokens": 30, "cacheCreationEphemeral5mInputTokens": 10,
          "cacheCreationEphemeral1hInputTokens": 20, "costUSD": 0.25}
    mu.update(over)
    return {k: v for k, v in mu.items() if v is not None}


def ended(inv: str, sec: int, native, session: str | None = "sess-1", **extra) -> dict:
    return {**end(inv, sec, session), "native": native, **extra}


def ccc_records(tmp_path, capsys, records, *extra, index: list | None = None):
    d = audit(tmp_path, records)
    if index is not None:
        write(d / "traces.jsonl", index)
    root = tmp_path / "projects"
    root.mkdir(exist_ok=True)
    code, recs, err = run(capsys, "--root", str(root), "--ccc-audit", str(d), *extra)
    assert code == 0, err
    return recs


def ccc_runs(tmp_path, capsys, records, *extra, index: list | None = None):
    recs = ccc_records(tmp_path, capsys, records, *extra, index=index)
    return [r for r in recs if r["kind"] == "run"], recs[-1]


def entry(model: str, inp: int, w5: int, w1: int, read: int, out: int, cost) -> dict:
    return {"model": model, "input": inp, "cache_write_5m": w5, "cache_write_1h": w1,
            "cache_read": read, "output": out, "cost_usd": cost}


def test_run_record_of_a_claude_end_with_two_models(tmp_path, capsys):
    native = {"modelUsage": {
        "opus-key": claude_usage(canonicalModel=MODEL),
        "claude-haiku-4-5": claude_usage(costUSD=None, cacheCreationEphemeral1hInputTokens=5),
    }}
    got, trailer = ccc_runs(tmp_path, capsys, [
        {"t": "start", "ts": ts(0), "inv": "i1", "cmd": "run", "agent": "worker"},
        {**spawn("i1", 1), "agent": "worker", "cwd": "/src/proj"},
        ended("i1", 100, native)],
        index=[{"trace": "trace-1", "agents_config": "/x/configs/full/agents.toml"}])
    assert got == [{
        "kind": "run", "inv": "i1", "trace": "trace-1", "ts": ts(100), "session": "sess-1",
        "agent": "worker", "variant": "full/agents", "profile": "team01", "harness": "claude",
        "cwd": "/src/proj",
        "usage": [entry(MODEL, 10, 10, 20, 100, 5, 0.25),
                  entry("claude-haiku-4-5", 10, 30, 0, 100, 5, None)],
    }]
    assert trailer["runs"] == 1


def test_run_cache_writes_split_by_ttl():
    assert ux.audit_cache_writes({"cacheCreationInputTokens": 30,
                                  "cacheCreationEphemeral5mInputTokens": 10,
                                  "cacheCreationEphemeral1hInputTokens": 20}) == (10, 20)
    assert ux.audit_cache_writes({"cacheCreationInputTokens": 30,
                                  "cacheCreationEphemeral5mInputTokens": 10}) == (30, 0)
    assert ux.audit_cache_writes({"cacheCreationInputTokens": 30,
                                  "cacheCreationEphemeral5mInputTokens": 10,
                                  "cacheCreationEphemeral1hInputTokens": 5}) == (30, 0)
    assert ux.audit_cache_writes({}) == (0, 0)


def test_run_record_of_a_codex_end(tmp_path, capsys):
    usage = {"input_tokens": 1000, "cached_input_tokens": 600, "output_tokens": 50,
             "cache_write_input_tokens": 7}
    got, _ = ccc_runs(tmp_path, capsys, [
        {**spawn("i1", 1, harness="codex"), "model": "gpt-9"}, ended("i1", 100, {"usage": usage}),
        {**spawn("i2", 101, harness="codex"), "model": None}, ended("i2", 200, {"usage": {}})])
    assert [(r["harness"], r["usage"]) for r in got] == [
        ("codex", [entry("gpt-9", 400, 7, 0, 600, 50, None)]),
        ("codex", [entry("?", 0, 0, 0, 0, 0, None)]),
    ]


def test_end_without_usage_yields_no_run(tmp_path, capsys):
    got, trailer = ccc_runs(tmp_path, capsys, [
        spawn("i1", 1), ended("i1", 10, None),
        spawn("i2", 11), ended("i2", 20, {"modelUsage": {}}),
        spawn("i3", 21), end("i3", 30)])
    assert got == [] and trailer["runs"] == 0


def test_run_agent_label(tmp_path, capsys):
    native = {"modelUsage": {MODEL: claude_usage()}}
    got, _ = ccc_runs(tmp_path, capsys, [
        {"t": "start", "ts": ts(0), "inv": "a", "cmd": "run", "agent": "from-start"},
        {**spawn("a", 1), "agent": "from-spawn"}, ended("a", 10, native),
        {"t": "start", "ts": ts(0), "inv": "b", "cmd": "run", "agent": "from-start"},
        spawn("b", 11), ended("b", 20, native),
        {"t": "start", "ts": ts(0), "inv": "c", "cmd": "resume"},
        spawn("c", 21), ended("c", 30, native),
        spawn("d", 31), ended("d", 40, native)])
    assert [r["agent"] for r in got] == ["from-spawn", "from-start", "(resume, no agent)", "(?, no agent)"]


def test_run_variant_from_the_trace_index(tmp_path, capsys):
    native = {"modelUsage": {MODEL: claude_usage()}}
    d = tmp_path / "audit"
    write(d / "trace-1.jsonl", [spawn("a", 1), ended("a", 10, native)])
    write(d / "trace-2.jsonl", [spawn("b", 1), ended("b", 10, native)])
    write(d / "trace-3.jsonl", [spawn("c", 1), ended("c", 10, native)])
    write(d / "traces.jsonl", [{"trace": "trace-1", "agents_config": "/r/configs/lite/agents.toml"},
                               {"trace": "trace-1", "agents_config": "/r/configs/full/agents.toml"},
                               {"trace": "trace-2"}])
    with (d / "traces.jsonl").open("a") as fh:
        fh.write("not json\n")
    root = tmp_path / "projects"
    root.mkdir()
    code, recs, err = run(capsys, "--root", str(root), "--ccc-audit", str(d))
    assert code == 0, err
    assert [(r["trace"], r["variant"]) for r in recs if r["kind"] == "run"] == [
        ("trace-1", "lite/agents"), ("trace-2", "(none)"), ("trace-3", "(unindexed)")]
    assert recs[-1]["bad_lines"] == 1


def test_variant_label():
    assert ux.variant("/r/configs/full/agents.toml") == "full/agents"
    assert ux.variant("/r/other/agents.toml") == "agents.toml"
    assert ux.variant(None) == "(none)" and ux.variant("") == "(none)"


def test_run_takes_the_last_spawn(tmp_path, capsys):
    got, _ = ccc_runs(tmp_path, capsys, [
        {**spawn("i1", 1), "cwd": "/a"},
        {**spawn("i1", 50, profile="team02", harness="codex"), "cwd": "/b"},
        ended("i1", 100, {"modelUsage": {MODEL: claude_usage()}})])
    assert [(r["profile"], r["harness"], r["cwd"]) for r in got] == [("team02", "codex", "/b")]


def test_run_without_spawn_profile_or_cwd(tmp_path, capsys):
    native = {"modelUsage": {MODEL: claude_usage()}}
    got, _ = ccc_runs(tmp_path, capsys, [
        spawn("a", 1, profile=None), ended("a", 10, native),
        ended("b", 20, native, session=None)])
    assert [(r["profile"], r["harness"], r["cwd"], r["session"]) for r in got] == [
        (None, "claude", None, "sess-1"), (None, "?", None, "b")]


def test_run_session_is_the_invocation_session(tmp_path, capsys):
    native = {"modelUsage": {MODEL: claude_usage()}}
    got, _ = ccc_runs(tmp_path, capsys, [
        spawn("i1", 1, session="sess-spawn"), turn("i1", "sess-turn"),
        ended("i1", 10, native, session=None)])
    assert [r["session"] for r in got] == ["sess-turn"]


def test_run_window_is_on_the_end_time(tmp_path, capsys):
    native = {"modelUsage": {MODEL: claude_usage()}}
    recs = ccc_records(tmp_path, capsys, [
        spawn("before", 1, "a"), ended("before", 99, native, "a"),
        spawn("across", 50, "b"), ended("across", 100, native, "b"),
        spawn("last", 150, "c"), ended("last", 199, native, "c"),
        spawn("at-until", 150, "d"), ended("at-until", 200, native, "d"),
    ], "--since", ts(100), "--until", ts(200))
    assert [r["inv"] for r in recs if r["kind"] == "run"] == ["across", "last"]
    assert recs[-1]["runs"] == 2
    # The run ending at --until is not emitted; its span, which overlaps the window, still is.
    assert [s["session"] for s in spans(recs, "ccc")] == ["c", "d"]


def test_run_with_unparseable_end_time_is_dropped_and_counted(tmp_path, capsys):
    native = {"modelUsage": {MODEL: claude_usage()}}
    got, trailer = ccc_runs(tmp_path, capsys, [
        spawn("a", 1), {**ended("a", 10, native), "ts": "later"},
        spawn("b", 11), {**ended("b", 20, None), "ts": "later"},
        spawn("c", 21), ended("c", 30, native)])
    assert [r["inv"] for r in got] == ["c"]
    assert trailer["dropped"]["bad_runs"] == 1


def test_run_with_a_malformed_token_count_is_dropped_and_counted(tmp_path, capsys):
    codex = {**spawn("x", 1, harness="codex"), "model": "gpt-9"}
    got, trailer = ccc_runs(tmp_path, capsys, [
        spawn("str", 1), ended("str", 10, {"modelUsage": {MODEL: claude_usage(inputTokens="10")}}),
        spawn("neg", 11), ended("neg", 20, {"modelUsage": {MODEL: claude_usage(outputTokens=-1)}}),
        spawn("flt", 21), ended("flt", 30, {"modelUsage": {MODEL: claude_usage(
            cacheCreationInputTokens=3.5, cacheCreationEphemeral5mInputTokens=None)}}),
        spawn("obj", 31), ended("obj", 40, {"modelUsage": {MODEL: 7}}),
        {**codex, "inv": "under"}, ended("under", 50, {"usage": {"input_tokens": 5, "cached_input_tokens": 9}}),
        {**codex, "inv": "late"}, ended("late", 500, {"usage": {"input_tokens": "5"}}),
        spawn("absent", 51), ended("absent", 60, {"modelUsage": {MODEL: claude_usage(outputTokens=None)}}),
    ], "--until", ts(100))
    # An absent count is 0; a run outside the window is not counted.
    assert [(r["inv"], r["usage"][0]["output"]) for r in got] == [("absent", 0)]
    assert trailer["dropped"]["bad_runs"] == 5 and trailer["runs"] == 1


def test_no_prompt_or_message_text_in_a_run_record(tmp_path, capsys):
    got, _ = ccc_runs(tmp_path, capsys, [
        {"t": "start", "ts": ts(0), "inv": "i1", "cmd": "run", "prompt": SECRET},
        spawn("i1", 1),
        ended("i1", 10, {"modelUsage": {MODEL: claude_usage()}, "result": SECRET},
              error=SECRET, warnings=[SECRET])])
    assert len(got) == 1
    assert SECRET not in json.dumps(got)




def fake_brenn(tmp_path: Path, lines: list[str], exit_code: int = 0) -> Path:
    exe = tmp_path / "bin" / "brenn"
    exe.parent.mkdir(parents=True, exist_ok=True)
    out = tmp_path / "bin" / "out.txt"
    out.write_text("".join(line + "\n" for line in lines))
    exe.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        f"assert sys.argv[1:] == ['cc-profile-export', '--db', {str(tmp_path / 'brenn.db')!r}], sys.argv\n"
        f"sys.stdout.write(open({str(out)!r}).read())\n"
        "sys.stderr.write('brenn says hello\\n')\n"
        f"sys.exit({exit_code})\n")
    exe.chmod(0o755)
    return exe


def brenn_run(tmp_path, capsys, lines, exit_code=0, *extra):
    root = tmp_path / "projects"
    root.mkdir(exist_ok=True)
    exe = fake_brenn(tmp_path, lines, exit_code)
    return run(capsys, "--root", str(root), "--brenn-bin", str(exe),
               "--brenn-db", str(tmp_path / "brenn.db"), *extra)


def brenn_line(session: str, start: str, until: str | None, **kw) -> str:
    return json.dumps({"conversation_id": 7, "app_slug": "app-one", "session_id": session,
                       "profile": "alpha", "from": start, "until": until, "origin": "log", **kw})


def test_brenn_spans_mapped(tmp_path, capsys):
    code, recs, _ = brenn_run(tmp_path, capsys, [
        brenn_line("sess-1", "2026-12-01T10:00:00.000Z", "2026-12-01T11:00:00.000Z"),
        "",
        brenn_line("sess-1", "2026-12-01T11:00:00.000Z", None, profile=None, origin="live"),
    ])
    assert code == 0
    assert spans(recs, "brenn") == [
        {"kind": "span", "source": "brenn", "session": "sess-1", "profile": "alpha", "auth": None,
         "account": None, "from": "2026-12-01T10:00:00.000Z", "until": "2026-12-01T11:00:00.000Z",
         "origin": "log", "app": "app-one"},
        {"kind": "span", "source": "brenn", "session": "sess-1", "profile": None, "auth": None,
         "account": None, "from": "2026-12-01T11:00:00.000Z", "until": None,
         "origin": "live", "app": "app-one"},
    ]


def test_brenn_window_and_bad_from(tmp_path, capsys):
    _, recs, _ = brenn_run(tmp_path, capsys, [
        brenn_line("old", "2026-11-01T00:00:00.000Z", "2026-11-02T00:00:00.000Z"),
        brenn_line("open", "2026-11-01T00:00:00.000Z", None),
        brenn_line("bad", "yesterday", None),
    ], 0, "--since", "2026-12-01")
    assert [s["session"] for s in spans(recs, "brenn")] == ["open"]
    assert recs[-1]["dropped"]["bad_spans"] == 1


def test_brenn_unparseable_until_is_a_bad_span_not_open(tmp_path, capsys):
    code, recs, _ = brenn_run(tmp_path, capsys, [
        brenn_line("soon", "2026-12-01T10:00:00.000Z", "soon"),
        brenn_line("ok", "2026-12-01T10:00:00.000Z", None),
    ])
    assert code == 0
    assert [s["session"] for s in spans(recs, "brenn")] == ["ok"]
    assert recs[-1]["dropped"]["bad_spans"] == 1


@pytest.mark.parametrize("make", ["missing", "not-executable"])
def test_brenn_bin_that_cannot_run_fails_the_run(tmp_path, capsys, make):
    root = tmp_path / "projects"
    root.mkdir()
    exe = tmp_path / "brenn"
    if make == "not-executable":
        exe.write_text("#!/bin/sh\n")
        exe.chmod(0o644)
    code, recs, err = run(capsys, "--root", str(root), "--brenn-bin", str(exe),
                          "--brenn-db", str(tmp_path / "brenn.db"))
    assert code == 1 and recs == []
    assert f"cannot run {exe}" in err


@pytest.mark.parametrize("lines,exit_code", [
    ([brenn_line("s", "2026-12-01T10:00:00.000Z", None)], 1),
    (["not json"], 0),
    ([json.dumps({"session_id": "s"})], 0),
    ([json.dumps(["s"])], 0),
])
def test_brenn_failure_fails_the_run(tmp_path, capfd, lines, exit_code):
    root = tmp_path / "projects"
    root.mkdir()
    exe = fake_brenn(tmp_path, lines, exit_code)
    code = ux.main(["--root", str(root), "--brenn-bin", str(exe), "--brenn-db", str(tmp_path / "brenn.db")])
    out, err = capfd.readouterr()
    assert code == 1 and out == ""
    assert "brenn says hello" in err
    assert "usage_extract.py:" in err




def test_session_owner_spans_only_for_files_with_calls(tmp_path, capsys):
    root = tmp_path / "projects"
    write(root / "p" / "s-with.jsonl", [owner("acct-1"), owner("acct-2"), owner("acct-1"),
                                        api(0), resp("a", 1)])
    write(root / "p" / "s-none.jsonl", [owner("acct-3"), user_text()])
    write(root / "p" / "s-out.jsonl", [owner("acct-4"), api(0), resp("b", 7200)])
    _, recs, _ = run(capsys, "--root", str(root), "--until", ts(3600))
    got = spans(recs, "session-owner")
    assert [(s["session"], s["account"]) for s in got] == [("s-with", "acct-1"), ("s-with", "acct-2")]
    assert got[0] == {"kind": "span", "source": "session-owner", "session": "s-with", "profile": None,
                      "auth": None, "account": "acct-1", "from": None, "until": None,
                      "origin": None, "app": None}
    assert recs[-1]["spans"] == 2


def test_session_owner_span_follows_the_kept_copy(tmp_path, capsys):
    root = tmp_path / "projects"
    write(root / "p" / "s-a.jsonl", [owner("acct-copy"), resp("m", 3)])
    write(root / "p" / "s-b.jsonl", [owner("acct-orig"), api(0), resp("m", 3)])
    _, recs, _ = run(capsys, "--root", str(root))
    assert [s["account"] for s in spans(recs, "session-owner")] == ["acct-orig"]




def test_runs_as_a_script(tree):
    proc = subprocess.run([sys.executable, str(SCRIPTS / "usage_extract.py"), "--root", str(tree)],
                          capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
    lines = [json.loads(x) for x in proc.stdout.splitlines()]
    assert len(calls(lines)) == 3
    assert lines[-1]["kind"] == "end" and lines[-1]["calls"] == 3


@pytest.mark.parametrize("v, cost", [
    (0.25, 0.25), (0, 0), (None, None), ("1", None), (True, None),
    (float("nan"), None), (float("inf"), None), (float("-inf"), None),
])
def test_run_usage_cost_is_a_finite_number_or_null(v, cost):
    [u] = ux.run_usage({"modelUsage": {MODEL: claude_usage(costUSD=v)}}, {})
    assert u["cost_usd"] == cost
