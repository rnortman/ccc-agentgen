#!/usr/bin/env python3
"""PreToolUse hook: refuse any Bash command that detaches a process.

A command put in the background with `&`, `nohup`, `setsid` or `disown`
outlives the tool call. The harness tracks no task for it, so no completion
notice ever comes, and the agent has no allowed way to wait for it: it stops
and asks the user what to do. `run_in_background` is the tracked way to run
something long. Exit 2 blocks the call and hands stderr to the agent.

The command is split into simple commands (through quotes, $(...), backticks,
<(...) and heredocs), recording each `&` that is a control operator. `&&`,
`|&`, `2>&1`, `>&2`, `&>file`, `;&`, `;;&`, `$((a & b))`, `${v//&/x}` and a
quoted or escaped `&` are not. A simple command run by nohup or setsid (bare
or behind a wrapper such as timeout or env), or the disown builtin, is
refused too. Text that is only data (inside quotes, a quoted heredoc, a
`bash -c` string, a script file) is not looked into: the hook targets the
reflex, not deliberate evasion. An unparseable command is checked with a
plain text search instead.
"""
import json
import re
import sys

DETACH = {"nohup", "setsid", "disown"}
# Commands that run their arguments as a command; a detacher behind one counts.
WRAPPERS = {"timeout", "env", "nice", "ionice", "stdbuf", "sudo", "doas",
            "command", "builtin", "exec", "time", "chrt", "taskset", "flock",
            "unbuffer"}
KEYWORDS = {"if", "then", "else", "elif", "fi", "while", "until", "do", "done",
            "for", "in", "case", "esac", "select", "function", "time", "!",
            "{", "}", "[[", "]]", "coproc"}
ASSIGN = re.compile(r"^[A-Za-z_]\w*\+?=")
NUMBER = re.compile(r"^\d+(\.\d+)?[smhd]?$")
# Fallback for commands that do not parse: a lone `&` that is not part of
# `&&`, `|&`, `>&`, `<&`, `&>` or `;&`, or a detacher as a word.
FALLBACK_AMP = re.compile(r"(?<![&|<>;\\])&(?![&>])")
FALLBACK_WORD = re.compile(r"(?<![\w.-])(nohup|setsid|disown)(?![\w.-])")


class Cmd:
    def __init__(self):
        self.words: list[str] = []


class Parser:
    def __init__(self, s: str):
        self.s = s
        self.n = len(s)
        self.all: list[Cmd] = []
        self.background = 0  # `&` control operators seen

    def sub(self, text: str, dq: bool = False) -> None:
        p = Parser(text)
        if dq:
            p.dquote(0, None)
        else:
            p.parse(0, None)
        self.all.extend(p.all)
        self.background += p.background

    def parse(self, i: int, end: str | None) -> int:
        s = self.s
        cur = Cmd()
        word = None
        pending: list[tuple[str, bool, bool]] = []
        depth = 0
        pattern = False  # reading a `case` pattern: `a|b)` runs nothing

        def endword():
            nonlocal word, pattern
            if word is not None:
                if word == "esac" and not cur.words:
                    pattern = False
                cur.words.append(word)
                word = None

        def case_head() -> bool:
            return cur.words[:1] == ["case"] and cur.words[2:3] == ["in"]

        def endcmd():
            nonlocal cur, pattern
            endword()
            if case_head():
                pattern = True  # `case $x in` then a newline: a pattern next
            if cur.words:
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
            elif s.startswith("$'", i):
                j = self.ansi_end(i + 2)
                word = (word or "") + s[i + 2:j]
                i = j + 1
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
            elif s.startswith("$((", i):
                try:
                    i = self.arith_end(i + 3)
                except ValueError:  # `$((cmd) ...)`: a subshell inside $(...)
                    i = self.parse(i + 2, ")")
                word = word or ""
            elif s.startswith("${", i):
                j = self.brace_end(i + 2)
                word = (word or "") + s[i:j + 1]
                i = j + 1
            elif c == "$" and s.startswith("(", i + 1):
                i = self.parse(i + 2, ")")
                word = word or ""
            elif (s.startswith("((", i) and word is None
                  and all(w in KEYWORDS for w in cur.words)):
                try:
                    i = self.arith_end(i + 2)  # arithmetic command
                except ValueError:  # `((cmd) ...)`: nested subshells
                    endcmd()
                    depth += 1
                    i += 1
            elif c in "<>" and s.startswith("(", i + 1):
                endword()
                i = self.parse(i + 2, ")")
            elif s.startswith("<<<", i):
                endword()  # here-string
                i += 3
            elif s.startswith("<<", i):
                endword()
                i += 2
                tabs = s.startswith("-", i)
                if tabs:
                    i += 1
                while i < self.n and s[i] in " \t":
                    i += 1
                # The delimiter word; any quoting in it makes the body literal.
                m = re.match(r"""(?:'[^']*'|"[^"]*"|\\.|[^\s;&|<>()'"\\])+""", s[i:])
                if not m:
                    raise ValueError("bad heredoc")
                raw = m.group(0)
                delim = re.sub(r"""\\(.)|['"]""", lambda q: q.group(1) or "", raw)
                pending.append((delim, raw != delim, tabs))
                i += m.end()
            elif c == "#" and word is None:
                j = s.find("\n", i)
                i = self.n if j < 0 else j
            elif c == "\n":
                endcmd()
                i += 1
                for delim, quoted, tabs in pending:
                    body, i = self.heredoc_body(i, delim, tabs)
                    if not quoted:
                        self.sub(body, dq=True)
                pending = []
            elif c in "<>":
                # A redirection: `>&2`, `2>&1`, `<&3`, `>|`.
                endword()
                i += 1
                if i < self.n and s[i] in ">&|":
                    i += 1
            elif s.startswith("&>", i):
                endword()  # `&>file`, `&>>file`
                i += 3 if s.startswith("&>>", i) else 2
            elif s.startswith((";;&", ";;", ";&"), i):
                endcmd()
                pattern = True
                i += 3 if s.startswith(";;&", i) else 2
            elif s.startswith(("&&", "||", "|&"), i):
                endcmd()
                i += 2
            elif c == "&":
                endcmd()
                self.background += 1
                i += 1
            elif c == "|":
                endword()
                if not (pattern or case_head()):  # `a|b)` in a case runs nothing
                    endcmd()
                i += 1
            elif c == ";":
                endcmd()
                i += 1
            elif c == "(":
                i += 1
                if word is None and (pattern or case_head()):
                    continue  # the optional `(` of a `(pat)` case pattern
                endcmd()
                depth += 1
            elif c == ")":
                i += 1
                endword()
                if pattern or case_head():
                    # It ends a `case` pattern, which runs nothing.
                    cur = Cmd()
                    pattern = False
                    continue
                endcmd()
                if depth == 0:
                    if end == ")":
                        return i
                    continue  # a stray `)`
                depth -= 1
            elif c in " \t":
                endword()
                i += 1
            else:
                word = (word or "") + c
                i += 1
        if end is not None:
            raise ValueError("unterminated $(")
        endcmd()
        if pending:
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
            elif s.startswith("$((", i):
                try:
                    i = self.arith_end(i + 3)
                except ValueError:  # `$((cmd) ...)`
                    i = self.parse(i + 2, ")")
            elif s.startswith("${", i):
                j = self.brace_end(i + 2)
                out.append(s[i:j + 1])
                i = j + 1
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

    def arith_end(self, i: int) -> int:
        """Index just past the `))` closing an arithmetic expression."""
        depth = 0
        while i < self.n:
            if self.s[i] == "(":
                depth += 1
            elif self.s[i] == ")":
                if depth == 0:
                    if self.s.startswith("))", i):
                        return i + 2
                    raise ValueError("bad arithmetic")
                depth -= 1
            i += 1
        raise ValueError("unterminated ((")

    def brace_end(self, i: int) -> int:
        """Index of the `}` closing a `${...}` expansion."""
        depth = 0
        while i < self.n:
            c = self.s[i]
            if c == "\\":
                i += 2
                continue
            if c == "{":
                depth += 1
            elif c == "}":
                if depth == 0:
                    return i
                depth -= 1
            i += 1
        raise ValueError("unterminated ${")

    def ansi_end(self, i: int) -> int:
        """Index of the `'` closing a `$'...'` string."""
        while i < self.n:
            if self.s[i] == "\\":
                i += 2
            elif self.s[i] == "'":
                return i
            else:
                i += 1
        raise ValueError("unterminated $'")

    def heredoc_body(self, i: int, delim: str, tabs: bool) -> tuple[str, int]:
        lines = []
        while i < self.n:
            j = self.s.find("\n", i)
            line = self.s[i:] if j < 0 else self.s[i:j]
            i = self.n if j < 0 else j + 1
            if (line.lstrip("\t") if tabs else line) == delim:
                return "\n".join(lines), i
            lines.append(line)
        return "\n".join(lines), i


def detacher(cmd: Cmd) -> str | None:
    """The detaching command this simple command runs, if any.

    Looks at the command word and, behind a wrapper (`timeout 5`, `env X=1`,
    `nice -n 10`), at the first word that is not an option, an assignment or
    a number. `setsid -w` waits for its child, so it is allowed.
    """
    words = cmd.words
    i, wrapped = 0, False
    while i < len(words):
        w = words[i]
        i += 1
        if w in KEYWORDS or ASSIGN.match(w):
            continue
        if wrapped and (w.startswith("-") or NUMBER.match(w)):
            continue
        name = w.rsplit("/", 1)[-1]
        if name == "command" and any(
                o.startswith("-") and ("v" in o or "V" in o) for o in words[i:i + 2]):
            return None  # `command -v nohup` looks the name up, runs nothing
        if name == "setsid":
            opts = []
            while i < len(words) and words[i].startswith("-"):
                opts.append(words[i])
                i += 1
            waits = any(o == "--wait" or (not o.startswith("--") and "w" in o)
                        for o in opts)
            return None if waits else name
        if name in DETACH:
            return name
        if name not in WRAPPERS:
            return None
        wrapped = True
    return None


def blocked(command: str) -> str | None:
    """What detaches in `command`, or None."""
    if "&" not in command and not FALLBACK_WORD.search(command):
        return None
    try:
        p = Parser(command)
        p.parse(0, None)
    except (ValueError, IndexError, RecursionError):
        m = FALLBACK_WORD.search(command)
        if m:
            return m.group(1)
        return "&" if FALLBACK_AMP.search(command) else None
    if p.background:
        return "&"
    for c in p.all:
        name = detacher(c)
        if name:
            return name
    return None


MESSAGE = """\
Blocked: this command detaches a process ({what}). A detached process outlives \
the tool call: no task tracks it, no completion notice will come, and you will \
have no allowed way to wait for it. Run it so the harness tracks it instead:
- Anything long (a build, a test suite, an analysis, `ccc run` or `ccc resume`): \
run it as the whole of its own Bash call, in the foreground, with \
`run_in_background: true` and the timeout at the tool's ceiling. You are \
notified when it exits; meanwhile do other work or end your turn.
- Several at once: one such Bash call per command, all sent in the same message.
- Two processes that must overlap (a server and its client, recording while \
playing): start the long-lived one as its own `run_in_background` call, run the \
other in a second call, then stop the first with TaskStop.
`&&`, `2>&1` and `&>file` are fine; only `&` as a separator, `nohup`, `setsid` \
and `disown` are refused."""


def main() -> None:
    try:
        data = json.load(sys.stdin)
    except ValueError:
        sys.exit(0)
    what = blocked((data.get("tool_input") or {}).get("command") or "")
    if what:
        label = "a trailing or separating `&`" if what == "&" else f"`{what}`"
        print(MESSAGE.format(what=label), file=sys.stderr)
        sys.exit(2)
    sys.exit(0)


if __name__ == "__main__":
    main()
