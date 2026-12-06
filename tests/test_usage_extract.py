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
                              "bad_spans": 0, "no_session": 0}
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
    assert recs[-1] == {"kind": "end", "format": 1, "calls": 1, "spans": 0, "files": 1,
                        "vanished": 0, "bad_lines": 1, "unanswered": 2,
                        "dropped": {"no_id": 0, "no_ts": 0, "out_of_window": 0, "duplicate": 0,
                                    "bad_spans": 0, "no_session": 0}}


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
