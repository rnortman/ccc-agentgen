# Claude Code hooks

Hooks for Claude Code's own settings, not part of any variant: agentgen does
not build, deploy or install them. Copy the one you want.

## no-detach.py

A `PreToolUse` hook that refuses every Bash command that detaches a process:
`&` as a control operator, `nohup`, `setsid` (except `setsid -w`) and
`disown`.

### Why

Agents reach for `cmd &` by reflex: a short foreground timeout, then `&` so
the call returns. The process outlives the call, but nothing tracks it, so no
completion notice ever comes, and the `pgrep` hook above leaves no wait loop.
The agent stops and asks the user what to do. One orchestrator launched
`ccc run implementer … >/dev/null 2>&1 & sleep 0; echo`, found the run in
`ccc status` 25 seconds later, and escalated. Inside a `run_in_background`
call, `&` is no better: the task's shell exits at once, so the notice comes
before the work is done.

The refusal tells the agent what to do instead:

| To | Use |
|---|---|
| run something long (a build, an analysis, `ccc run`) | its own Bash call with `run_in_background: true` |
| run several at once | one such call each, all in the same message |
| overlap two processes (a server and its client) | the long-lived one as a `run_in_background` call, the other in a second call, then `TaskStop` |

### What it blocks

It uses the same kind of parser as `no-pgrep-pkill.py` and refuses:

- **`&` as a separator or terminator**, at any depth: in loops, groups,
  subshells, `$(…)` and `<(…)`. Not `&&`, `|&`, `2>&1`, `>&2`, `<&3`,
  `&>file`, `;&`, `;;&`, `$((a & b))`, `${v//&/x}`, or a quoted or escaped
  `&`.
- **`nohup`, `setsid` and `disown`** as the command word, or behind a wrapper
  such as `timeout 60`, `env X=1` or `nice -n 10`. Not `setsid -w` (it
  waits), `command -v nohup` (a lookup), or a `case` pattern named `nohup)`.
- **An unparseable command** that has a lone `&` or one of those words in its
  text.

### Known gaps

It targets the reflex, not deliberate evasion. It does not look into text
that is only data to the shell: a heredoc body fed to `bash` or `python3`, a
`bash -c` string, or a script written with the Write tool and then run. Each
of those can detach a process without the hook seeing it. `tmux`, `screen`,
`systemd-run` and `at` aren't blocked either.

### Install

Copy `claude-hooks/no-detach.py` into `~/.claude/hooks/` and register it like
`no-pgrep-pkill.py` below; a `"hooks"` list under the one `Bash` matcher may
hold both:

```json
{ "type": "command", "command": "$HOME/.claude/hooks/no-detach.py" }
```

To check it, have a session run `sleep 1 &`: the call should be refused.

### Tests

`tests/test_no_detach.py` runs the script on commands that must be blocked
and commands that must be allowed, most of them shapes taken from real
transcripts, as part of `uv run pytest`.

To see what it would have done to your own history:

```
python3 -I claude-hooks/scan-transcripts.py --hook claude-hooks/no-detach.py
```

Replayed over about 297,000 distinct Bash commands from two machines' transcripts,
it blocked 211, each of which really did put something in the background.

## no-pgrep-pkill.py

A `PreToolUse` hook that refuses every Bash command that runs `pgrep` or
`pkill`.

### Why

Both tools pick processes by matching names, and agents keep getting bitten
by it:

- **A wait loop that never ends.** An agent starts something in the
  background, then waits with
  `until ! pgrep -f "ccc run explorer"; do sleep 5; done`. `pgrep -f` matches
  full command lines, and the shell running the loop has that string in its
  own command line. pgrep always finds a match, so the loop spins until the
  Bash timeout. A headless `claude -p` does not exit while a background task
  is still running, so one of these once stalled a designer, and the
  orchestrator waiting on it, for 50 minutes.
- **Killing the wrong processes.** With several agents running at once,
  `pkill -f "ccc run"` kills every agent's runs, not only the caller's.

Prompting against this hasn't stuck, and agents never need either tool:

| To | Use |
|---|---|
| wait for something you started | `run_in_background` and its completion notice, or `wait $!` |
| stop it | `TaskStop`, or `kill <pid>` with the PID saved at launch |
| see what is running | `ps -o pid,args -p <pid>`, or read `ps aux` |

The refusal message gives the agent this same list.

### What it blocks

The hook parses the command instead of searching it for the word. It follows
quotes, `$(…)`, backticks, `<(…)`, heredocs, pipes, `&&`, `||` and `;`, then
looks at each simple command:

- **Blocked:** a simple command that mentions `pgrep` or `pkill` anywhere.
  That covers running either directly (`/usr/bin/pgrep`, `"pgrep"`,
  `\pgrep`), behind wrappers (`timeout`, `nice`, `sudo`, `env`, `xargs`,
  `watch`, `ssh`, `find -exec`), through a shell or interpreter
  (`bash -c`, `eval`, `python3 -c`, `perl -e`, a heredoc fed to `bash`), and
  inside loops, `if`, `case`, functions and subshells. Other wrappers don't
  need adding: anything not on the allow list is blocked.
- **Allowed:** a mention whose command word only treats it as text: `grep`,
  `rg`, `sed`, `awk`, `git`, `gh`, `echo`, `printf`, `cat`, `man`, `ccc`,
  `claude` and similar (`SAFE` in the script). So greps for the words, commit
  messages, PR bodies and notes are allowed. The exception is text piped into
  a shell or interpreter, such as `echo pkill x | bash`, which is blocked.
- **Unparseable:** a command that mentions either name but won't parse is
  blocked.
- **Not touched:** names that only contain the words, such as `apgrep`,
  `pgrep2` or `no-pgrep-pkill.py`.

### Known gaps

- **Over-blocking:** a mention used as data under a command that isn't on the
  allow list is blocked, for example `python3 tool.py --pattern pgrep`, or a
  transcript search that pipes `"pgrep"` through `xargs` or `while read`.
  Rephrase it, or add the command word to `SAFE`.
- **Not caught:**
  - writing a script that calls `pkill` with the Write tool, then running it;
  - building the name from pieces (`p=pg; ${p}rep`);
  - `killall`;
  - `ps | grep | xargs kill`.

### Install

The script needs only Python 3 and the standard library.

```
mkdir -p ~/.claude/hooks
cp claude-hooks/no-pgrep-pkill.py ~/.claude/hooks/
```

Then add this to `~/.claude/settings.json`, next to `permissions`, or merge it
into an existing `hooks` block:

```json
"hooks": {
  "PreToolUse": [
    {
      "matcher": "Bash",
      "hooks": [
        { "type": "command", "command": "$HOME/.claude/hooks/no-pgrep-pkill.py" }
      ]
    }
  ]
}
```

Sessions already running pick it up without a restart. To check it, have a
session run `pgrep -x no-such-process`: the call should be refused with the
message above.

`ccc run` agents read `~/.claude/settings.json` when ccc gives them no config
directory of their own (`auth = "token"`). They also get ccc's injected Stop
hook. The two add up: hooks from different settings sources don't replace
each other.

### Tests

`tests/test_no_pgrep_pkill.py` runs the script on 95 commands, 64 that must be
blocked and 31 that must be allowed, as part of `uv run pytest`. When you
change what is blocked, add the case there.

To see what the hook would have done to your own history:

```
python3 -I claude-hooks/scan-transcripts.py [~/.claude/projects] [--all] [--allowed]
```

It replays every distinct Bash command in the transcripts and prints the
counts. It also lists each blocked command where `pgrep`/`pkill` is not
itself the command word, which is where false positives turn up. `--all`
lists every blocked command, and `--allowed` lists the allowed commands that
mention either name.
