#!/usr/bin/env python3
"""PreToolUse hook: refuse any Bash command that runs pgrep or pkill.

Both match processes by name. `pgrep -f` inside a wait loop matches the loop's
own shell and never exits; `pkill -f` kills other agents' processes that share
the pattern. Exit 2 blocks the call and hands stderr to the agent.

The command is split into simple commands (through quotes, $(...), backticks,
<(...) and heredocs). A simple command that mentions pgrep/pkill is blocked
unless its command word only treats arguments as text (grep, sed, git, echo,
ccc, ...). Anything else -- wrappers, shells, interpreters, eval, ssh, xargs --
is blocked by default. Text in a command that pipes into a shell or
interpreter is blocked too. Unparseable
commands that mention either name are blocked.
"""
import json
import re
import sys

TARGET = re.compile(r"(?<![\w.-])(pgrep|pkill)(?![\w.-])")

# Commands whose arguments are data: a mention there runs nothing.
SAFE = {
    "grep", "egrep", "fgrep", "rg", "ag", "ack", "sed", "awk", "gawk", "mawk",
    "git", "gh", "echo", "printf", "cat", "bat", "less", "more", "head", "tail",
    "man", "info", "ls", "wc", "sort", "uniq", "cut", "tr", "tee", "jq", "yq",
    "diff", "cmp", "touch", "mkdir", "cp", "mv", "rm", "ln", "file", "stat",
    "realpath", "basename", "dirname", "test", "[", "true", "false", ":",
    "ccc", "claude", "codex", "todo-triage", "brenn-scrub",
}
# Commands that execute text fed to them on stdin.
SHELLS = {"bash", "sh", "zsh", "dash", "ksh", "fish", "eval", "source", ".",
          "python", "python3", "perl", "ruby", "node", "xargs", "parallel"}
KEYWORDS = {"if", "then", "else", "elif", "fi", "while", "until", "do", "done",
            "for", "in", "case", "esac", "select", "function", "time", "!",
            "{", "}", "[[", "]]", "coproc"}
ASSIGN = re.compile(r"^[A-Za-z_]\w*\+?=")


class Cmd:
    def __init__(self):
        self.words: list[str] = []
        self.heredocs: list[str] = []
        self.piped = False  # stdin comes from a pipe


class Parser:
    def __init__(self, s: str):
        self.s = s
        self.n = len(s)
        self.all: list[Cmd] = []

    def sub(self, text: str, dq: bool = False) -> None:
        p = Parser(text)
        if dq:
            p.dquote(0, None)
        else:
            p.parse(0, None)
        self.all.extend(p.all)

    def parse(self, i: int, end: str | None) -> int:
        s = self.s
        cur = Cmd()
        word = None
        depth = 0
        pending: list[tuple[Cmd, str, bool]] = []

        def endword():
            nonlocal word
            if word is not None:
                cur.words.append(word)
                word = None

        def endcmd():
            nonlocal cur
            endword()
            if cur.words or cur.heredocs:
                self.all.append(cur)
            cur = Cmd()

        while i < self.n:
            c = s[i]
            if c == "\\":
                if s.startswith("\n", i + 1):
                    i += 2
                    continue
                word = (word or "") + s[i + 1:i + 2]
                i += 2
            elif c == "'":
                j = s.find("'", i + 1)
                if j < 0:
                    raise ValueError("unterminated '")
                word = (word or "") + s[i + 1:j]
                i = j + 1
            elif c == '"':
                text, i = self.dquote(i + 1, '"')
                word = (word or "") + text
            elif c == "`":
                j = self.backtick_end(i + 1)
                self.sub(s[i + 1:j])
                word = word or ""
                i = j + 1
            elif c == "$" and s.startswith("(", i + 1):
                i = self.parse(i + 2, ")")
                word = word or ""
            elif c in "<>" and s.startswith("(", i + 1):
                endword()
                i = self.parse(i + 2, ")")
            elif s.startswith("<<", i) and not s.startswith("<<<", i):
                endword()
                i += 2
                if s.startswith("-", i):
                    i += 1
                while i < self.n and s[i] in " \t":
                    i += 1
                m = re.match(r"""(['"]?)([^\s'";&|<>()]+)\1""", s[i:])
                if not m:
                    raise ValueError("bad heredoc")
                pending.append((cur, m.group(2), bool(m.group(1))))
                i += m.end()
            elif c == "#" and word is None:
                j = s.find("\n", i)
                i = self.n if j < 0 else j
            elif c == "\n":
                endcmd()
                i += 1
                for cmd, delim, quoted in pending:
                    body, i = self.heredoc_body(i, delim)
                    cmd.heredocs.append(body)
                    if not quoted:
                        self.sub(body, dq=True)
                pending = []
            elif c == "|" and not s.startswith("||", i):
                endcmd()
                cur.piped = True
                i += 2 if s.startswith("|&", i) else 1
            elif c in ";&|":
                endcmd()
                i += 2 if s.startswith(("&&", "||"), i) else 1
            elif c == "(":
                endcmd()
                depth += 1
                i += 1
            elif c == ")":
                endcmd()
                i += 1
                if depth == 0 and end == ")":
                    return i
                depth = max(0, depth - 1)
            elif c in " \t<>":
                endword()
                i += 1
            else:
                word = (word or "") + c
                i += 1
        if end is not None:
            raise ValueError("unterminated $(")
        endcmd()
        for cmd, _delim, _q in pending:
            raise ValueError("heredoc without body")
        return i

    def dquote(self, i: int, term: str | None) -> tuple[str, int]:
        s = self.s
        out = []
        while i < self.n:
            c = s[i]
            if c == "\\" and i + 1 < self.n and s[i + 1] in '$`"\\\n':
                out.append(s[i + 1])
                i += 2
            elif term and c == term:
                return "".join(out), i + 1
            elif c == "$" and s.startswith("(", i + 1):
                i = self.parse(i + 2, ")")
            elif c == "`":
                j = self.backtick_end(i + 1)
                self.sub(s[i + 1:j])
                i = j + 1
            else:
                out.append(c)
                i += 1
        if term:
            raise ValueError('unterminated "')
        return "".join(out), i

    def backtick_end(self, i: int) -> int:
        while i < self.n:
            if self.s[i] == "\\":
                i += 2
            elif self.s[i] == "`":
                return i
            else:
                i += 1
        raise ValueError("unterminated `")

    def heredoc_body(self, i: int, delim: str) -> tuple[str, int]:
        lines = []
        while i < self.n:
            j = self.s.find("\n", i)
            line = self.s[i:] if j < 0 else self.s[i:j]
            i = self.n if j < 0 else j + 1
            if line.strip() == delim:
                return "\n".join(lines), i
            lines.append(line)
        return "\n".join(lines), i


def head(cmd: Cmd) -> str | None:
    for w in cmd.words:
        if w in KEYWORDS or ASSIGN.match(w):
            continue
        return w.rsplit("/", 1)[-1]
    return None


def blocked(command: str) -> str | None:
    m = TARGET.search(command)
    if not m:
        return None
    try:
        p = Parser(command)
        p.parse(0, None)
    except (ValueError, IndexError):
        return m.group(1)
    if any(c.piped and head(c) in SHELLS for c in p.all):
        return m.group(1)  # the text may be piped into a shell
    for c in p.all:
        if head(c) in SAFE:
            continue
        for text in c.words + c.heredocs:
            hit = TARGET.search(text)
            if hit:
                return hit.group(1)
    return None


def main() -> None:
    try:
        data = json.load(sys.stdin)
    except ValueError:
        sys.exit(0)
    name = blocked((data.get("tool_input") or {}).get("command") or "")
    if name:
        print(
            f"Blocked: `{name}` is not allowed, in any form (wrapped, in a subshell, via "
            "bash -c/eval/xargs, or from a script one-liner). It matches processes by "
            "name, so it catches the wrong ones: `pgrep -f` in a wait loop matches the "
            "loop's own shell and never exits, and `pkill` kills other agents' "
            "processes. Instead: to wait for a command you started, use "
            "run_in_background and its completion notice (or `wait $!`); to stop it, "
            "use TaskStop or `kill <pid>` with the PID you saved at launch; to look, "
            "use `ps -o pid,args -p <pid>`.",
            file=sys.stderr,
        )
        sys.exit(2)
    sys.exit(0)


if __name__ == "__main__":
    main()
