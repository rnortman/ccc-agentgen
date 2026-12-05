from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

HOOK = Path(__file__).resolve().parent.parent / "claude-hooks" / "no-pgrep-pkill.py"

BLOCK = [
    'bash -c "pgrep -f foo"',
    "sh -c 'pkill -f ccc'",
    'bash -lc "until ! pgrep -f x; do sleep 1; done"',
    'eval "pgrep foo"',
    "eval pkill foo",
    "command pgrep foo",
    "builtin command pkill x",
    "nice -n 10 pgrep foo",
    "ionice -c3 pkill x",
    "stdbuf -oL pgrep -f x",
    "setsid pkill x",
    "sudo -u bob pkill x",
    "timeout -s KILL 5 pgrep x",
    "watch -n1 pgrep -a ccc",
    "env -i PATH=/usr/bin pgrep x",
    "xargs -r pkill < names.txt",
    "find /tmp -name x.pid -exec pkill -F {} \\;",
    '"pgrep" -f foo',
    "'pkill' foo",
    "\\pgrep foo",
    "P=pgrep; $P -f foo",
    "$(which pkill) foo",
    "`which pgrep` foo",
    'echo "pids: $(pgrep -f foo)"',
    "for p in $(pgrep ccc); do kill $p; done",
    "bash <<EOF\npgrep -f foo\nEOF",
    "cd /tmp &&\n  pkill -f x",
    'test -n "$(pgrep x)" && echo up',
    "[[ -z $(pgrep -x foo) ]]",
    "python3 -c \"import os; os.system('pkill -f x')\"",
    "python3 -c 'import subprocess; subprocess.run([\"pgrep\", \"-f\", \"x\"])'",
    "perl -e 'system(\"pkill x\")'",
    "ssh host pgrep foo",
    "case $x in a) pkill y;; esac",
    'f() { pgrep -f "$1"; }; f ccc',
    "time pgrep x",
    "flock /tmp/l pkill x",
    "coproc pgrep x",
    "exec 3< <(pgrep x)",
    "diff <(pgrep a) <(pgrep b)",
    "pgrep",
    "  pkill\t-9 x",
    "a|pgrep x",
    "a&&pkill x",
    "a&pkill x",
    'until [ -s x.md ] && ! pgrep -f "ccc run explorer" >/dev/null; do sleep 5; done; echo done',
    "/usr/bin/pgrep foo",
    'echo "pkill x" | bash',
    "printf 'pgrep -f y' | sh -s",
    "cat <<EOF\n$(pgrep x)\nEOF",
    "kill $(pgrep x)",
    "( pgrep x )",
    "echo $( (pgrep x) )",
    "alias p=pgrep",
    "export P=pkill; $P x",
    'cat x | xargs -I{} sh -c "pkill {}"',
    'python3 - <<EOF\nimport os\nos.system("pkill x")\nEOF',
    "until [ -s f ]; do\n  sleep 2\n  pgrep -f y || break\ndone",
    'echo "unterminated pgrep',
    'watch "pgrep -a ccc"',
    'nohup bash -c "sleep 9; pkill -f ccc" &',
    'bash <<< "pkill x"',
    "echo pgrep |& bash",
    "timeout 590 bash -c 'while pgrep -f \"bazel test\" >/dev/null; do sleep 5; done'; tail x.log",
]

ALLOW = [
    "cat >> log.md <<'EOF'\nchecked with pgrep: none\nEOF\npython3 summarise.py a b",
    'echo "no pgrep here" && python3 run.py || bash fallback.sh',
    "grep pkill a.log | sort | uniq -c",
    'ccc run implementer "Replace the pgrep wait loop with wait $!" --cwd /x',
    'gh pr create --title t --body "Removes pgrep and pkill usage"',
    "git commit -F - <<EOF\nNo more pgrep.\npkill is gone too.\nEOF",
    "cat > notes.md <<'EOF'\nNever run pgrep -f in a loop.\nEOF",
    "grep -c pkill a.log | sort",
    'sed -i "s/pgrep -f/wait/" script.sh',
    "until [ -s out.md ]; do sleep 5; done",
    "sleep 30 & pid=$!; wait $pid",
    "grep -rn pgrep templates/",
    'rg "pkill -f" ~/.claude/projects',
    'grep -rn "while pgrep" templates/',
    'git commit -m "block pgrep and pkill"',
    "git commit -m \"$(cat <<'EOF'\nBlock pgrep and pkill\n\nAgents used pgrep -f in loops.\nEOF\n)\"",
    "echo pkill",
    "ps -o pid,args -p 123",
    "kill -0 1234 && echo alive",
    "wait $!",
    "ls ~/.claude/hooks/no-pgrep-pkill.py",
    "python3 -I ~/.claude/hooks/no-pgrep-pkill.py < in.json",
    "cat notes-about-pkill.md",
    "man pgrep",
    'sed -n "/pgrep/p" log.txt',
    "awk '/pkill/' log.txt",
    'echo "do not use pgrep" > note.txt',
    "git log --grep=pgrep",
    "apgrep foo",
    "pgrep2 foo",
    "my-pkill foo",
]


def _run(stdin: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", str(HOOK)], input=stdin, text=True, capture_output=True
    )


def _run_command(command: str) -> subprocess.CompletedProcess[str]:
    return _run(json.dumps({"tool_name": "Bash", "tool_input": {"command": command}}))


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


def test_refusal_names_the_alternatives() -> None:
    r = _run_command("pkill -f ccc")
    assert "`pkill`" in r.stderr
    for alternative in ("wait $!", "TaskStop", "kill <pid>", "ps -o pid,args -p <pid>"):
        assert alternative in r.stderr


@pytest.mark.parametrize("stdin", ["", "not json", "{}", '{"tool_input": {}}'])
def test_input_without_a_command_is_allowed(stdin: str) -> None:
    assert _run(stdin).returncode == 0


def test_hook_is_executable() -> None:
    assert HOOK.stat().st_mode & 0o111
