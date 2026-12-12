from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

HOOK = Path(__file__).resolve().parent.parent / "claude-hooks" / "no-detach.py"

# Most of these are shapes agents actually used (from transcripts).
BLOCK = [
    # The launch that stalled an orchestrator, and its relatives.
    "W=/x; ccc run implementer --cwd /r --prompt-file $W/p.txt >/dev/null 2>&1 & sleep 0; echo",
    "ccc run big-picture-reviewer --prompt-file $W/p.txt > $W/../tmp/x 2>/dev/null & true",
    "ccc run forester --prompt-file $D/p.txt >/dev/null 2>&1 & disown; sleep 0; echo",
    'ccc run a "$P" > $S/a.out 2>&1 &\nccc run b "$P" > $S/b.out 2>&1 &\nwait; cat $S/*.out',
    "for who in a b; do ccc run $who - <<EOF &\nprompt for $who\nEOF\ndone",
    "for i in 0 1 2; do (ccc run worker-haiku --prompt-file p_$i.md > out_$i.txt 2>&1 &) ; done; echo ok",
    "ccc run worker-haiku --prompt-file a.md 2>&1 | tail -4 > outA.txt &",
    # Builds, analyses, servers.
    "nohup cargo run -q -p speech-surface > $L 2>&1 &\nsleep 45; grep x $L",
    'setsid nohup bash -c "$(cat runs/a.cmd)" > /dev/null 2>&1 < /dev/null &',
    "(timeout 1100 bazel build //x > build.out 2> build.err; echo \"exit=$?\" >> build.err) & sleep 150; tail build.err",
    "(mosquitto -p 18899 -v > broker.log 2>&1 &) ; sleep 1; mosquitto_sub -p 18899 -t x",
    'arecord -D hw:2,0 -d 6 "$S/rec.wav" & R=$!\nsleep 2; paplay x.wav; wait $R',
    "python3 analyze.py &",
    "a & b",
    "a&b",
    "{ make; make test; } &",
    "if true; then sleep 100 & fi",
    "x=$(sleep 100 &)",
    "cat <(sleep 100 &)",
    "cat <<EOF\n$(sleep 100 &)\nEOF",
    # Detachers without `&`.
    "nohup make > log",
    "setsid ./server",
    "/usr/bin/nohup make",
    "timeout 3600 nohup make",
    "env FOO=1 nohup make",
    "nice -n 10 setsid make",
    "FOO=1 nohup make",
    "sleep 1; disown",
    "disown -a",
    # From review 1: a heredoc ends at its delimiter; what follows runs.
    "cat <<\\EOF > x.sh\nhi\nEOF\nmake &",
    "cat <<'EOF'\nhi\nEOF\nmake &",
    "cat <<-EOF\n\thi\n\tEOF\nmake &",
    "if (( x )); then make & fi",
    "case $c in a) make & ;; esac",
    "case $c in\n  a|b) make &;;\nesac",
    "echo a | nohup cat",
    "case $x in a) y;; esac\nls | nohup sleep 9",
    "case $x in a) y;; esac; ls | setsid sleep 9",
    "(case $x in a) y;; esac; nohup z)",
    "(case $x in a) y;; esac; nohup z) ; echo",
    "command nohup make",
    "out=$((cd /x && make &) 2>&1)",
]

ALLOW = [
    "make && make test",
    "make || echo failed",
    "make 2>&1 | tail",
    "make >&2",
    "make &>build.log",
    "make &>>build.log",
    "make |& tail",
    "exec 3<&0",
    'echo "a & b"',
    "echo 'a & b'",
    "echo a \\& b",
    "grep -c '&' file",
    "sed 's/x/&&/' f",
    "echo $((3 & 1))",
    "(( x & 1 )) && echo odd",
    'echo "${v//&/and}"',
    "case $x in a) echo a;& b) echo b;;& *) echo c;; esac",
    "cat > run.sh <<'EOF'\nmake &\nnohup x &\nEOF",
    "cat > run.sh <<EOF\nmake & wait\nEOF",
    "python3 - <<'EOF'\nimport subprocess\nsubprocess.Popen(['x'], start_new_session=True)\nEOF",
    'bash -c "make &"',
    "git commit -m 'stop using nohup & setsid'",
    "grep -rn nohup .",
    "echo setsid",
    "setsid -w ./server",
    "setsid --wait ./server",
    "setsid -fw ./server",
    "ccc run implementer --cwd /r --prompt-file p.txt",
    "ccc run a --prompt-file a.txt && ccc run b --prompt-file b.txt",
    "read p a b <<<\"$f\"; echo $p",
    "# a & b\necho ok",
    # From review 1: heredoc terminators, quoting forms, arithmetic, case, lookups.
    "cat > run.sh <<'EOF'\nf() {\n\tcat <<-EOF\n\thi\n\tEOF\n\tmake &\n}\nEOF\nchmod +x run.sh",
    "cat > a.py <<'EOF'\nx = '''\n  EOF\n'''\nprint(a & b)\nEOF",
    "cat <<\\EOF\n$(sleep 1 &)\nEOF",
    'cat <<E"O"F\n$(sleep 1 &)\nEOF',
    "cat <<-EOF\n\tok\n\tEOF\necho done",
    "if (( flags & 4 )); then echo y; fi",
    "while (( n & 1 )); do n=$((n>>1)); done",
    "command -v setsid >/dev/null && echo have",
    "command -v nohup || echo none",
    "case $c in start) go;; nohup) echo n;; esac",
    "case $c in a) x;; setsid|disown) echo n;; esac",
    "case $c in\n  nohup|setsid) echo n;;\n  *) echo other;;\nesac",
    "case $c in nohup|x) echo n;; esac",
    "case $x in (nohup) echo;; esac",
    "case $x in a) echo;; (nohup) echo;; esac",
    "(case $x in a) y;; esac; echo ok)",
    "x=$(case $y in a) echo 1;; esac)",
    "echo $'it\\'s R&D'",
    'out=$((cd /x && make) 2>&1); echo "R&D"',
    'echo "$((cd /x && make) 2>&1)"',
    "",
]


def _run(stdin: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", str(HOOK)], input=stdin, text=True, capture_output=True
    )


def _run_command(command: str, **extra: object) -> subprocess.CompletedProcess[str]:
    tool_input = {"command": command, **extra}
    return _run(json.dumps({"tool_name": "Bash", "tool_input": tool_input}))


@pytest.mark.parametrize("command", BLOCK)
def test_blocks(command: str) -> None:
    r = _run_command(command)
    assert r.returncode == 2, r.stderr
    assert "Blocked:" in r.stderr


@pytest.mark.parametrize("command", ALLOW)
def test_allows(command: str) -> None:
    r = _run_command(command)
    assert r.returncode == 0, r.stderr
    assert r.stderr == ""


def test_run_in_background_does_not_excuse_a_detach() -> None:
    # The task's shell exits at once, so its notice comes before the work ends.
    r = _run_command("ccc run a > a.out 2>&1 &", run_in_background=True)
    assert r.returncode == 2


def test_refusal_names_what_detached_and_the_alternatives() -> None:
    r = _run_command("nohup make > log")
    assert "`nohup`" in r.stderr
    r = _run_command("make &")
    assert "`&`" in r.stderr
    for alternative in ("run_in_background: true", "same message", "TaskStop"):
        assert alternative in r.stderr


def test_unparseable_command_falls_back_to_text() -> None:
    assert _run_command('echo "unterminated & sleep 1').returncode == 2
    assert _run_command('echo "unterminated && ok').returncode == 0


def test_deep_nesting_does_not_crash() -> None:
    r = _run_command("echo " + "$(" * 1200 + "x" + ")" * 1200 + " 2>&1")
    assert r.returncode in (0, 2), r.stderr


@pytest.mark.parametrize("stdin", ["", "not json", "{}", '{"tool_input": {}}'])
def test_input_without_a_command_is_allowed(stdin: str) -> None:
    assert _run(stdin).returncode == 0


def test_hook_is_executable() -> None:
    assert HOOK.stat().st_mode & 0o111
