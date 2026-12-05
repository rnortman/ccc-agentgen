# Claude Code hooks

Hooks for Claude Code's own settings, not part of any variant: agentgen does
not build, deploy or install them. Copy the one you want.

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
