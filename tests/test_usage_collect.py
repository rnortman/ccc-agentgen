from __future__ import annotations

import importlib
import json
import re
import shlex
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"

sys.path.insert(0, str(SCRIPTS))
uc = importlib.import_module("usage_collect")

MODEL = "claude-opus-5"
TRAILER = {"kind": "end", "format": 2, "calls": 1, "spans": 0, "runs": None, "files": 1, "vanished": 0,
           "bad_lines": 0, "unanswered": 0, "dropped": {}}


def write_jsonl(path: Path, lines: list) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(x) + "\n" for x in lines))
    return path


def hosts_file(tmp_path: Path, text: str) -> Path:
    p = tmp_path / "hosts.toml"
    p.write_text(text)
    return p


class FakeRunner:
    """Records each argv and answers per host with (exit code, stdout lines)."""

    def __init__(self, answers: dict[str, tuple[int, list]] | None = None):
        self.answers = answers or {}
        self.calls: list[list[str]] = []
        self.bundles: list[bytes] = []

    def __call__(self, argv, bundle, stdout_path, relay):
        self.calls.append(argv)
        self.bundles.append(bundle)
        label = stdout_path.name.removesuffix(".jsonl.partial")
        code, lines = self.answers.get(label, (0, [{"kind": "call", "message_id": "m"}, TRAILER]))
        stdout_path.write_text("".join(x if isinstance(x, str) else json.dumps(x) + "\n" for x in lines))
        relay("hello from the extractor")
        return code


@pytest.fixture
def tree(tmp_path):
    root = tmp_path / "projects"
    usage = {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 0,
             "cache_creation_input_tokens": 0}
    write_jsonl(root / "proj" / "s1.jsonl", [
        {"type": "api-request", "timestamp": "2026-12-01T10:00:00.000Z", "params": {"model": MODEL}},
        {"type": "assistant", "timestamp": "2026-12-01T10:00:02.000Z", "requestId": "req_1",
         "sessionId": "s1", "message": {"id": "m1", "model": MODEL, "usage": usage}},
        {"type": "session-owner", "accountUuid": "acct-1", "organizationUuid": "org", "sessionId": "s1"},
    ])
    return root


def test_bundle_runs_for_real_on_stdin(tmp_path, tree, capsys):
    hosts = hosts_file(tmp_path, f'[hosts.here]\nroots = ["{tree}"]\n')
    out = tmp_path / "out"
    code = uc.main(["--hosts", str(hosts), "--out", str(out), "--since", "2026-12-01"])
    err = capsys.readouterr().err
    assert code == 0, err
    recs = [json.loads(x) for x in (out / "here.jsonl").read_text().splitlines()]
    assert [r["kind"] for r in recs] == ["call", "span"]
    assert recs[0]["message_id"] == "m1" and recs[0]["start"] == "2026-12-01T10:00:00.000Z"
    assert recs[1]["source"] == "session-owner" and recs[1]["account"] == "acct-1"
    assert all(r["host"] == "here" for r in recs)
    assert not (out / "here.jsonl.partial").exists()
    assert "[here] 1 calls, 1 spans, 1 files" in err


def test_local_argv_is_this_python_reading_stdin(tmp_path):
    host = uc.Host(label="here", roots=["~/logs"], ccc_audit="~/audit")
    assert uc.host_argv(host, None, None) == [
        sys.executable, "-I", "-B", "-", "--root", "~/logs", "--ccc-audit", "~/audit"]


def test_remote_command_line_is_quoted(tmp_path):
    hosts = hosts_file(tmp_path, """
[hosts.far]
ssh = "svc@far"
roots = ["~/a b/projects", "~/.claude/projects"]
brenn_bin = "/opt/brenn/bin/brenn"
brenn_db = "/var/lib/brenn/x;y.db"
python = "python3.14"
""")
    runner = FakeRunner()
    code = uc.main(["--hosts", str(hosts), "--out", str(tmp_path / "out"),
                    "--since", "2026-11-29T14:48Z", "--until", "2026-12-04T00:00+01:00"], runner)
    assert code == 0
    [argv] = runner.calls
    assert argv[:-1] == ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15",
                         "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4", "svc@far"]
    words = shlex.split(argv[-1])
    assert words == ["python3.14", "-I", "-B", "-", "--root", "~/a b/projects",
                     "--root", "~/.claude/projects", "--brenn-bin", "/opt/brenn/bin/brenn",
                     "--brenn-db", "/var/lib/brenn/x;y.db",
                     "--since", "2026-11-29T14:48:00.000Z", "--until", "2026-12-03T23:00:00.000Z"]
    assert "'~/a b/projects'" in argv[-1] and "'/var/lib/brenn/x;y.db'" in argv[-1]
    assert str(Path.home()) not in argv[-1]


def test_bundle_runs_for_real_with_a_ccc_audit_dir(tmp_path, tree, capsys):
    audit = tmp_path / "audit"
    write_jsonl(audit / "trace-1.jsonl", [
        {"t": "spawn", "ts": "2026-12-01T10:00:00.000Z", "inv": "i1", "harness": "claude",
         "model": MODEL, "profile": "team01", "auth": "config-dir", "session": "s1"},
        {"t": "end", "ts": "2026-12-01T10:05:00.000Z", "inv": "i1", "session": "s1",
         "native": {"modelUsage": {MODEL: {"inputTokens": 1, "outputTokens": 2,
                                           "cacheCreationInputTokens": 3,
                                           "cacheCreationEphemeral5mInputTokens": 1,
                                           "cacheCreationEphemeral1hInputTokens": 2}}}},
    ])
    write_jsonl(audit / "traces.jsonl", [{"trace": "trace-1", "agents_config": "/r/configs/full/a.toml"}])
    hosts = hosts_file(tmp_path, f'[hosts.here]\nroots = ["{tree}"]\nccc_audit = "{audit}"\n')
    out = tmp_path / "out"
    code = uc.main(["--hosts", str(hosts), "--out", str(out), "--since", "2026-12-01"])
    err = capsys.readouterr().err
    assert code == 0, err
    recs = [json.loads(x) for x in (out / "here.jsonl").read_text().splitlines()]
    runs = [r for r in recs if r["kind"] == "run"]
    assert [(r["variant"], r["host"], r["usage"][0]["cache_write_1h"]) for r in runs] == [
        ("full/a", "here", 2)]
    assert json.loads((out / "manifest.json").read_text())["hosts"]["here"]["counts"]["runs"] == 1
    assert "[here] 1 calls, 2 spans, 1 runs, 1 files" in err


def test_bundle_holds_both_sources():
    bundle = uc.build_bundle().decode()
    assert repr((SCRIPTS / "session_log.py").read_text()) in bundle
    assert repr((SCRIPTS / "usage_extract.py").read_text()) in bundle


def test_success_writes_records_and_manifest(tmp_path, capsys):
    hosts = hosts_file(tmp_path, '[hosts.a]\nroots = ["/r"]\n')
    out = tmp_path / "out"
    runner = FakeRunner({"a": (0, [{"kind": "call", "message_id": "m1"},
                                   {"kind": "span", "source": "ccc", "session": "s"}, TRAILER])})
    assert uc.main(["--hosts", str(hosts), "--out", str(out), "--since", "2026-12-01"], runner) == 0
    assert [json.loads(x) for x in (out / "a.jsonl").read_text().splitlines()] == [
        {"kind": "call", "message_id": "m1", "host": "a"},
        {"kind": "span", "source": "ccc", "session": "s", "host": "a"},
    ]
    manifest = json.loads((out / "manifest.json").read_text())
    assert manifest["format"] == 2
    entry = manifest["hosts"]["a"]
    assert entry["since"] == "2026-12-01T00:00:00.000Z" and entry["until"] is None
    assert entry["counts"] == {k: v for k, v in TRAILER.items() if k not in ("kind", "format")}
    assert entry["collected"].endswith("Z")
    assert sorted(p.name for p in out.iterdir()) == ["a.jsonl", "manifest.json"]
    assert "[a] hello from the extractor" in capsys.readouterr().err


def test_run_records_are_stamped_and_counted(tmp_path, capsys):
    hosts = hosts_file(tmp_path, '[hosts.a]\nroots = ["/r"]\nccc_audit = "/audit"\n')
    out = tmp_path / "out"
    run = {"kind": "run", "inv": "i1", "usage": []}
    runner = FakeRunner({"a": (0, [run, {**TRAILER, "calls": 0, "runs": 1}])})
    assert uc.main(["--hosts", str(hosts), "--out", str(out)], runner) == 0
    assert [json.loads(x) for x in (out / "a.jsonl").read_text().splitlines()] == [{**run, "host": "a"}]
    assert json.loads((out / "manifest.json").read_text())["hosts"]["a"]["counts"]["runs"] == 1
    assert re.search(r"^\[a\] 0 calls, 0 spans, 1 runs, 1 files, [0-9.]+s$",
                     capsys.readouterr().err, re.M)


def test_summary_line_leaves_out_runs_when_null(tmp_path, capsys):
    hosts = hosts_file(tmp_path, '[hosts.a]\nroots = ["/r"]\n')
    runner = FakeRunner({"a": (0, [TRAILER])})
    assert uc.main(["--hosts", str(hosts), "--out", str(tmp_path / "out")], runner) == 0
    assert re.search(r"^\[a\] 1 calls, 0 spans, 1 files, [0-9.]+s$", capsys.readouterr().err, re.M)


@pytest.mark.parametrize("manifest", [{"format": 1, "hosts": {}}, {"format": 3}])
def test_manifest_of_another_format_says_to_collect_again(tmp_path, capsys, manifest):
    hosts = hosts_file(tmp_path, '[hosts.a]\nroots = ["/r"]\n')
    out = tmp_path / "out"
    out.mkdir()
    (out / "manifest.json").write_text(json.dumps(manifest))
    runner = FakeRunner()
    assert uc.main(["--hosts", str(hosts), "--out", str(out)], runner) == 2
    assert capsys.readouterr().err == (
        f"usage_collect.py: {out / 'manifest.json'} is format {manifest['format']}; "
        f"this collector writes format 2: remove {out} and collect again\n")
    assert runner.calls == []
    assert json.loads((out / "manifest.json").read_text()) == manifest


@pytest.mark.parametrize("answer", [
    (1, [{"kind": "call", "message_id": "new"}]),
    (0, [{"kind": "call", "message_id": "new"}]),
    (0, [{"kind": "call", "message_id": "new"}, {**TRAILER, "format": 1}]),
    (0, [{"kind": "call", "message_id": "new"}, '{"kind":"end","form']),
    (0, ["not json\n", TRAILER]),
    (0, []),
], ids=["nonzero", "no-trailer", "other-format", "cut-trailer", "bad-record", "empty"])
def test_failed_host_keeps_previous_file(tmp_path, capsys, answer):
    hosts = hosts_file(tmp_path, '[hosts.a]\nroots = ["/r"]\n[hosts.b]\nroots = ["/r"]\n')
    out = tmp_path / "out"
    assert uc.main(["--hosts", str(hosts), "--out", str(out)], FakeRunner()) == 0
    before_a = (out / "a.jsonl").read_text()
    entry_a = json.loads((out / "manifest.json").read_text())["hosts"]["a"]

    runner = FakeRunner({"a": answer})
    code = uc.main(["--hosts", str(hosts), "--out", str(out), "--since", "2026-12-02"], runner)
    err = capsys.readouterr().err
    assert code == 1
    assert len(runner.calls) == 2
    assert (out / "a.jsonl").read_text() == before_a
    manifest = json.loads((out / "manifest.json").read_text())
    assert manifest["hosts"]["a"] == entry_a
    assert manifest["hosts"]["b"]["since"] == "2026-12-02T00:00:00.000Z"
    assert sorted(p.name for p in out.iterdir()) == ["a.jsonl", "b.jsonl", "manifest.json"]
    assert "usage_collect.py: failed: a\n" in err


@pytest.mark.parametrize("answer, reason", [
    ([{"kind": "call", "message_id": "new"}], "the stream has no trailer"),
    ([{**TRAILER, "format": 1}], "the stream's trailer is format 1, expected 2"),
    ([TRAILER, {"kind": "call", "message_id": "after"}], "the stream has no trailer"),
    (["[1]\n", TRAILER], "a record is not a JSON object"),
], ids=["no-trailer", "other-format", "record-after-trailer", "non-object"])
def test_failed_host_names_the_reason(tmp_path, capsys, answer, reason):
    hosts = hosts_file(tmp_path, '[hosts.a]\nroots = ["/r"]\n')
    out = tmp_path / "out"
    assert uc.main(["--hosts", str(hosts), "--out", str(out)], FakeRunner({"a": (0, answer)})) == 1
    assert f"[a] failed: {reason}\n" in capsys.readouterr().err
    assert sorted(p.name for p in out.iterdir()) == []


def test_unrunnable_command_fails(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    relayed = []
    code = uc.run_process(["/nonexistent/ccc-agentgen-test-binary"], b"", out / "x.partial",
                          relayed.append)
    assert code != 0 and relayed and "cannot run" in relayed[0]


def test_run_process_relays_stderr_and_feeds_stdin(tmp_path):
    relayed = []
    prog = b"import sys\ndata = sys.stdin.read()\nsys.stderr.write('one\\ntwo\\n')\nprint(len(data))\n"
    code = uc.run_process([sys.executable, "-I", "-B", "-"], prog, tmp_path / "o", relayed.append)
    assert code == 0
    assert relayed == ["one", "two"]
    assert (tmp_path / "o").read_text() == "0\n"


@pytest.mark.parametrize("text, message", [
    ('[hosts.a]\nroots = ["/r"]\ncolour = "x"\n', "unknown key 'colour'"),
    ('[hosts.a]\nroots = []\n', "roots must be"),
    ('[hosts.a]\nssh = "h"\n', "roots must be"),
    ('[hosts.a]\nroots = ["/r"]\nbrenn_bin = "/b"\n', "go together"),
    ('[hosts.a]\nroots = ["/r"]\npython = "python3"\n', "only to an ssh host"),
    ('[hosts.a]\nroots = ["/r"]\nssh = 3\n', "non-empty string"),
    ('[hosts.".a"]\nroots = ["/r"]\n', "a label is"),
    ('[hosts."a/b"]\nroots = ["/r"]\n', "a label is"),
    ('[other]\nx = 1\n', "unknown key 'other'"),
    ('', "no [hosts.<label>] tables"),
    ('[hosts.a\n', "cannot read hosts file"),
])
def test_hosts_file_errors_exit_2_and_run_nothing(tmp_path, capsys, text, message):
    hosts = hosts_file(tmp_path, text)
    runner = FakeRunner()
    assert uc.main(["--hosts", str(hosts), "--out", str(tmp_path / "out")], runner) == 2
    assert message in capsys.readouterr().err
    assert runner.calls == []
    assert not (tmp_path / "out").exists()


def test_missing_hosts_file_exits_2(tmp_path, capsys):
    runner = FakeRunner()
    assert uc.main(["--hosts", str(tmp_path / "none.toml")], runner) == 2
    assert "hosts file not found" in capsys.readouterr().err
    assert runner.calls == []


def test_default_paths_follow_xdg(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    assert uc.default_hosts_file() == tmp_path / "cfg" / "ccc-agentgen" / "usage-hosts.toml"
    assert uc.default_out_dir() == tmp_path / "state" / "ccc-agentgen" / "usage-records"
    monkeypatch.delenv("XDG_CONFIG_HOME")
    monkeypatch.delenv("XDG_STATE_HOME")
    assert uc.default_hosts_file() == Path.home() / ".config" / "ccc-agentgen" / "usage-hosts.toml"
    assert uc.default_out_dir() == Path.home() / ".local/state" / "ccc-agentgen" / "usage-records"


def test_host_option_restricts_the_run(tmp_path, capsys):
    hosts = hosts_file(tmp_path, '[hosts.a]\nroots = ["/r"]\n[hosts.b]\nroots = ["/r"]\n'
                                 '[hosts.c]\nroots = ["/r"]\n')
    out = tmp_path / "out"
    runner = FakeRunner()
    assert uc.main(["--hosts", str(hosts), "--out", str(out), "--host", "c", "--host", "a"], runner) == 0
    assert len(runner.calls) == 2
    assert sorted(json.loads((out / "manifest.json").read_text())["hosts"]) == ["a", "c"]
    assert sorted(p.name for p in out.glob("*.jsonl")) == ["a.jsonl", "c.jsonl"]


def test_unknown_host_label_exits_2(tmp_path, capsys):
    hosts = hosts_file(tmp_path, '[hosts.a]\nroots = ["/r"]\n')
    runner = FakeRunner()
    assert uc.main(["--hosts", str(hosts), "--out", str(tmp_path / "out"), "--host", "z"], runner) == 2
    assert "no such host" in capsys.readouterr().err
    assert runner.calls == []


def test_corrupt_manifest_exits_2_and_runs_nothing(tmp_path, capsys):
    hosts = hosts_file(tmp_path, '[hosts.a]\nroots = ["/r"]\n')
    out = tmp_path / "out"
    out.mkdir()
    (out / "manifest.json").write_text("{not json")
    runner = FakeRunner()
    assert uc.main(["--hosts", str(hosts), "--out", str(out)], runner) == 2
    assert "manifest" in capsys.readouterr().err
    assert runner.calls == []


@pytest.mark.parametrize("manifest", [
    {"format": 2},
    {"format": 2, "hosts": []},
    {"format": "1", "hosts": {}},
    [],
])
def test_manifest_of_another_shape_exits_2_and_runs_nothing(tmp_path, capsys, manifest):
    hosts = hosts_file(tmp_path, '[hosts.a]\nroots = ["/r"]\n')
    out = tmp_path / "out"
    out.mkdir()
    (out / "manifest.json").write_text(json.dumps(manifest))
    runner = FakeRunner()
    assert uc.main(["--hosts", str(hosts), "--out", str(out)], runner) == 2
    assert f"is not a format {uc.FORMAT} manifest" in capsys.readouterr().err
    assert runner.calls == []
    assert json.loads((out / "manifest.json").read_text()) == manifest


def test_hosts_run_in_file_order(tmp_path):
    hosts = hosts_file(tmp_path, '[hosts.z]\nroots = ["/z"]\n[hosts.a]\nroots = ["/a"]\n')
    runner = FakeRunner()
    assert uc.main(["--hosts", str(hosts), "--out", str(tmp_path / "out")], runner) == 0
    assert [argv[argv.index("--root") + 1] for argv in runner.calls] == ["/z", "/a"]


def test_bootstrap_refuses_old_python_before_loading_anything(monkeypatch, capsys):
    before = sys.modules.get("session_log")
    monkeypatch.setattr(sys, "version_info", (3, 10, 0, "final", 0))
    scope: dict = {"__name__": "__main__"}
    with pytest.raises(SystemExit) as exc:
        exec(compile(uc.build_bundle(), "<bundle>", "exec"), scope)
    assert exc.value.code == 1
    assert capsys.readouterr().err == "usage_extract.py: Python 3.11 or newer is required, this is 3.10\n"
    assert sys.modules.get("session_log") is before
    assert "_bundle_mod" not in scope
