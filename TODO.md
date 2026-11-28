# TODO

## `cache-ttl-per-agent`

ccc cannot choose Claude Code's prompt-cache TTL per agent, so every Claude
agent on a subscription runs on the 1h default, whose cache writes cost 2x
input against 1.25x for 5m. The user asked: "I would also like to add the
ccc the ability to set the env var to request 5m ttl, and have that settable
per agent as a default and per invocation as an override. The agents
identified in that analysis as benefitting from 5m ttl should be set to use
that as the default instead of 1h." "That analysis" is a replay of November
2026's session logs with `scripts/cache_ttl_model.py`: roles that almost
never wait 5 to 60 minutes between requests pay the 1h write premium for
nothing. Whether subscription quota weights 1h writes above 5m writes, as
API prices do, was unknown when this was written; if it does not, the
change saves nothing and costs nothing.

Order of work, two cycles. First ccc: bring the `ccc` checkout up to its
remote (it sat at v0.6.0 while v0.6.2 was installed), build the setting on
that base, and install that ccc. Only then ccc-agentgen: the key and the
defaults. ccc rejects unknown frontmatter keys (`deny_unknown_fields`), so
definitions carrying the key fail every `ccc run` under an older ccc, and
ccc-agentgen's golden test runs `ccc which` with whatever `ccc` is on
`PATH`, in the pre-commit hook too. For the same reason the ccc-agentgen
changelog must say: install the new ccc before `agentgen deploy`.

Decisions already reached in design and accepted in review, for ccc:

- A Claude-only setting `cache_ttl` with two values, `5m` and `1h`. Set, ccc
  puts `CLAUDE_CODE_PROMPT_CACHE_TTL=<value>` in the `claude` child's
  environment (the only control found to work under `claude -p --agent`;
  the agent-frontmatter field `experimental.cacheTtl` had no effect).
- Unset, ccc removes that variable from the child. A child's environment is
  inherited by the `ccc` commands the agent runs, so passing it through
  would give every agent the TTL of whoever launched it. This changes
  behaviour for anyone exporting the variable; the changelog says so.
- First hit wins: `--cache-ttl` on `ccc run`, `ccc resume` and `ccc launch`;
  `CCC_CACHE_TTL_<AGENT>`, then `CCC_CACHE_TTL_ALL`; `[agents.<type>]`, then
  `[agents."*"]`, in the agents config; the definition's frontmatter;
  unset. A roleless `ccc launch` has the flag only.
- A resume does not re-resolve: the session record gains the value and the
  resume reads it; a flag on a resume applies to that invocation only.
- The value is carried as a string and validated at resolve time, for the
  Claude harness only, as `effort` is. A bad value fails `ccc run`, `ccc
  launch` and `ccc which` for that agent; a definition routed to Codex or
  Goose is never parsed for it, and a flag given there is ignored with one
  stderr line.
- `ccc which` gains `cache_ttl=<5m|1h|->` at the end of its text line and a
  JSON key. The audit `spawn` record gains `cache_ttl`, the `start` record
  `cache_ttl_arg`, and the trace index recognises the `CCC_CACHE_TTL_`
  overrides. The `[ccc] session=…` trailer does not change.

For ccc-agentgen: `cache_ttl` joins `CCC_KEYS` and `HARNESS_KEYS["claude"]`
in `src/agentgen/model.py`, and `STRING_KEYS` in `src/agentgen/check.py`
with the vocabulary `5m` or `1h`. `cache_ttl: 5m` goes in the role
template's frontmatter, not in the variants: it follows from what the role
does. The 21 templates the analysis found better on 5m: `implementer`,
`explorer`, `designer`, `project-forester`, `forester`,
`forester-commentator`, `tracer-reviewer`, `judge`, `design-reviewer`,
`plan-reviewer`, `citizen-reviewer`, `workflow-scanner`, `comment-rewriter`,
`test-reviewer`, `prepass-reviewer`, `cycle-digester`, `changelog-author`,
`contrarian`, `user-proxy`, `worker-high`, `pr-assembler`.
`cycle-retrospective`, written after the analysis, is a one-shot reader
like `cycle-digester` and takes `5m` too; `scripts/cycle_retro.py` then
adds `cache_ttl` to what it copies from the `spawn` record.

Left on the default, with no `cache_ttl`: `orchestrator`,
`project-orchestrator`, `lead` and `experimenter`, which the analysis found
better on 1h (they wait on background `ccc run`s, long shell commands or a
human). Deliberately not built: a setting for in-process Task subagents
(`CLAUDE_CODE_SUBAGENT_PROMPT_CACHE_TTL`, not asked for and not tested);
and `5m` on roles the analysis has no data on (`burndown-orchestrator`,
`triage-orchestrator`, `triage-forester`, `triage-clerk`, `sketcher`,
`site-remover`, `planner`, `coder`, `coder-supervisor`, `code-reviewer`,
`eli5-explainer`, `pr-liaison`, `publisher`, `worker`), which the script
re-run later decides.

## `correctness-plan-out-check-recomputes-today-on-cold-resume`

In `project-orchestrator.md.j2` Loop step 2b, a `build`/`spike` reply's
`out` must sit under the cycle dir parent and basename prefix the launch
handed, and a fresh driver session rebuilds those from today's date (step 2b
hands "`DD-<project slug>--` (today's date)"). A plan-mode `ESCALATE` resumed
cold on a later day — Resume's `plan escalated` route re-enters step 2b's
stop — therefore replies with a request path carrying the plan day's prefix
and is routed as a failure. Affects `project-burndown` and
`project-burndown-auto`, and `-auto`'s respond step (Loop step 2c item 2)
when the last `plan written` line names `none` and a `done` plan becomes a
build or spike after a cold resume of a `plan review escalated: respond`
stop. The check must not depend on the day the session runs. No record line
carries the day the launch was handed: the plan and dispositions paths sit
in the project dir, dated by the project's start, and the record header has
no date. Where the check's expected parent and prefix come from, and how
it treats records written before the fix, is the fix's design. It is one
change for every step that checks an `out`, not a patch on one of the two
paths.

## `correctness-step5-guard-misses-named-cluster-mates-double-note`

A `todo-triage retriage` of a cluster mate already sent back by an earlier
`retriage` of its cluster writes and registers the same note again, so the
next triage session sees the user's note twice.

## `correctness-previous-review-drops-all-but-last-note`

A pass reviewed more than once with a note carries several review notes, but
the previous-pass summary the triage session reads reports only the last one;
the earlier notes are dropped from what the sketcher and forester see.

## `changelog-author-cannot-cut-release`

The workflow cannot ship a cycle as a release. The changelog author may not
cut a release section: step 2 of its definition ("edit entries implementers
already added") and step 4 ("write into the unreleased section, and only
that section; never touch a released one") conflict once the implementer
has already cut `## Unreleased` into `## <version> — <date>`, and no role
creates a tag. Release cycles therefore rely on the user checking
`## Unreleased` by hand and tagging by hand at the pin stop and the closing
stop. Example: the cycle in
`ccc-harness-adr/2026/10/22-publish-and-install-docs/` (design-delta-1, D1
and D2). The fix is workflow design — a changelog author that can cut a
release section, a tag made by a role at the ship gate — and needs the
user's decision on what the workflow should do, not a patch.

## `experimenter-subagent-mcp-reach`

The spike `experimenter`'s in-session subagents (the `subagents` tool set
in `templates/toolsets.toml`) likely hold every MCP server — every
connected account — of the operator's Claude session, and every built-in
tool the catalogue withholds from all roles. Basis: one run on Claude Code
2.1.329 in which a subagent of an agent restricted to `Read`, `Agent`,
`Task` listed its own tools. That is the model's self-report, so likely,
not proven. The servers it listed included Forgejo (posting, editing and
closing pull requests), Discord, Playwright's unsafe code runner, Google
Drive and Calendar, plus push notifications and cron and remote triggers
that outlast the session.

Only wording in the experimenter's definition restrains this, and wording
is no defence against prompt injection from third-party material a spike
reads.

The reach was accepted for now by the user proxy at the ship gate of the
2026-11-20 experimenter-subagents cycle, not by the owner in person.

Until it is closed, the safe way to run a spike is from a Claude session
with those servers disconnected. To withdraw the reach entirely, revert
the `subagents` grant and regenerate.

The fix is a `ccc` launch option that starts a Claude agent with no MCP
servers, and the experimenter using it.

**Done when** the `ccc` option exists and the experimenter uses it, or the
owner rules the reach acceptable.

The entry for `ccc`, not yet filed in ccc; the owner files it:

```
## `claude-no-mcp-launch`

`ccc` starts a Claude agent with every MCP server of the operator's session connected, and restricts the agent only through the `tools` list of its `--agents` entry. That list does not appear to bind in-session subagents: on Claude Code 2.1.329 a subagent started by an agent whose list was `Read`, `Agent`, `Task` reported holding every built-in tool and every tool of every connected MCP server (the model's self-report, one run, recorded by ccc-agentgen's experimenter-subagents cycle of 2026-11-20). ccc-agentgen's spike `experimenter` now runs in-session subagents, so its subagents can act on the operator's connected accounts (Forgejo, Discord, Google, remote triggers) with only prompt wording against it. Wanted: a per-agent-type way to launch Claude with no MCP servers (for example `--strict-mcp-config` with an empty config; to be verified that this also strips them from subagents), and ccc-agentgen's experimenter using it. To settle first: whether it is an agent-definition key or site config, and whether an allowlist of servers is wanted rather than all-or-nothing. Done when an experimenter session's subagent reports no MCP tools, or the owner has ruled the reach acceptable. Code site: where `src/harness/claude.rs` builds the `--agents` entry.
```

## `freeform-worker-mcp-reach`

The `freeform` variant's two unrestricted workers (`worker`, `worker-high`)
read the web and, on Claude, hold every tool of every MCP server and
claude.ai connector — mail, chat, the forge, drives — of whichever account
ccc launches them under (any `[claude] profiles` entry, or the ambient
login), plus the `.mcp.json` of the directory they run in. Nothing narrows that per launch, so a web page that injects
instructions into a worker can reach all of it.

The only control today is the one the README's Freeform section names:
remove unwanted servers from every account a worker may run under (or give
ccc only profiles without them), and read a directory's `.mcp.json` before
sending a worker there.

The owner asked for a worker with "no tool restrictions". The reach as it
turned out to be was accepted by agents acting for the owner — the forester
at the ship gate of the 2026-11-24 freeform-workflow cycle and the user
proxy at the stop that followed — not by the owner in person: the cycle's
design had described a per-session control (disconnect the servers in the
session `freeform` is launched from), review found that it controls
nothing, and the owner never ruled once that was known.

The fix belongs in ccc (`../ccc`): a way to launch a role with a chosen set
of MCP servers, or none, and the freeform workers using it. That cycle
could not write to ccc.

The cheap alternative, if the owner would rather not wait for ccc: give the
two workers a tool list without MCP, or without web access, at their
`[roles.<id>]` tables in `variants/freeform.toml`, and correct the README
section on their reach.

See also `experimenter-subagent-mcp-reach`: the same kind of reach through
a different door, and its ccc entry `claude-no-mcp-launch` asks for the
no-servers case of the feature asked for below. One ccc feature — an
explicit server list, empty meaning none — would serve both. ccc's own
tracker already holds a neighbour, `trust-scope-gate`: the unconditional
cwd trust that makes a directory's `.mcp.json` load at all.

**Done when** ccc can launch a role with a chosen set of MCP servers or
none, the freeform workers use it, and the README section on the workers'
reach names it as the control; or the owner rules the reach acceptable.

The entry for `ccc`, not yet filed there; to be filed in `../ccc/TODO.md`
by the owner:

```
## `spawn-mcp-allowlist`

A Claude spawn loads every MCP server and claude.ai connector of the account ccc picks for it, plus the `.mcp.json` of its `--cwd`; ccc passes no `--mcp-config` or `--strict-mcp-config`, so neither an agent definition nor the operator can narrow a spawn's MCP servers short of removing them from every profile. ccc-agentgen's `freeform` variant ships two unrestricted workers that read the web, which makes this the only real control over what an injected page can reach. Wanted: a way (agent frontmatter, site config, or both) to give a spawn an explicit MCP server list, passed as `--strict-mcp-config --mcp-config <file>`. To settle first: where the list lives, whether an empty list means "none" or "unset", and how it combines with the cwd's `.mcp.json` that the trusted-workspace step loads today. Done when a role can be launched with a chosen set of MCP servers or none, and ccc-agentgen's README section on the freeform workers' reach names it as the control. Code site: the Claude argv in `src/harness/claude.rs`.
```

## `in-session-restatements-still-written-on-fable`

Three pieces of restatement — text that repeats what a document already
records and needs no judgement — are written by roles pinned to Fable:

- the forester's **Report**, the closing section of the last ship document
  (`templates/roles/forester.md.j2`, **The report**);
- the forester-log entries that transcribe the user's rulings, `By: user`
  (`templates/partials/forester-log.md.j2`);
- the request body the triage forester writes for a burndown unit, mostly
  carried forward from the ruling and the sketch
  (`templates/roles/triage-forester.md.j2`, **Mode: select**).

The cycle digest, the one launch whose whole product was a summary, has
its own Opus role, `cycle-digester`. These three were not moved the same
way because none is a launch: each is a page or less written inside a
session whose context a ruling already paid for, so a separate Opus launch
to write it costs more than the Fable output it saves. A cut is worth
making only if the text can be produced without a new launch — for
example mechanically, by a tool, as `todo-triage summary` already writes
the session summaries of the TODO workflows. The work is to find that
route for each of the three, or to show that none exists, and to say what
the mechanical version loses for the reader of each; that is a design.

## `lint-warns-on-documentation-examples`

`todo-triage lint` reports a "matches no entry" warning for every
`TODO(slug)` token in a tracked file that is an example rather than a
code site — for example the grammar examples in `templates/`, `README.md`
and `CHANGELOG.md`, the format, help and doc strings in
`src/todotriage/`, and the test fixtures under `tests/` — 62 warnings at
`40595d1`, so the lint cannot be read as clean without inspecting each
one, and a real orphan would be invisible among them. The same happens on
any tree whose docs show the convention (claude-usage-mqtt's `CLAUDE.md`
gives two). The only exclusion the tool has, `init --ignore SLUG` in a
store's `store.yaml`, suppresses only the other warning (an entry with no
code site); the site scan never consults it, even when `lint` is given
`--store`. The fix is a way for examples to be excluded from the
site scan — a path exclude, a rule on the token's form, or scanning comment
syntax only — and which one is the user's decision on how the tool should
read a tree.

## `auto-forester-definitions-over-their-size-budget`

The `-auto` forester and project-forester definitions grew when the user proxy
and the shared rule **What you may rule** were added, and the streamlining
that was to pay for the growth was not done. The request behind that change
floated stronger forester wording at an unchanged size, paid for by
streamlining elsewhere, as a trade it was unsure was worth making; its design
estimated under 250 words of growth each.
Rendered, `wc -w`, before → after:

- `review-chain-auto/forester.md`: 8467 → 8937 (+470)
- `review-chain-stack-auto/forester.md`: 8018 → 8486 (+468)
- `project-burndown-auto/forester.md`: 8553 → 9023 (+470)
- `project-burndown-auto/project-forester.md`: 7967 → 8643 (+676)

The work is a streamlining pass over the decide renderings of
`templates/roles/forester.md.j2` and `templates/roles/project-forester.md.j2`,
with the partials they include, that brings each rendered definition back to
at most its "before" size without weakening **What you may rule** or the
stop-answer rules. About 350 of the added words are the shared rule
(`templates/partials/proxy-authority.md.j2`), which replaced a criteria list
of about 150; the rest is stop-answer inputs, the stop-answer paragraph, the
report line, the plan's **Rulings** and the respond-mode paragraph. The room
to cut is mostly elsewhere, in the older paragraphs of the forester template,
each of which records a rule an earlier incident added — so the pass has to
weigh those rules, and say which still earn their words, not just trim prose.

## `retro-spend-outside-cycles`

The cycle cost retrospective covers one review-chain cycle: an
`orchestrator` invocation and everything under it. What the drivers above
a cycle spend is in no retrospective: the project forester and its plan
reviewers, the cycle digester and the publisher under `project-orchestrator`;
the triage roles under `triage-orchestrator`; everything under `lead`. In
November's logs the project forester alone is the fourth-largest role by
cost. Covering it needs a unit to attach the spend to (the project dir, the
burndown ADR dir), a link written by those drivers as the orchestrator
writes `audit-link.txt`, and a rubric for work that is not a review chain.
Code site: the root rule in `scripts/cycle_retro.py`.

## `stack-sweep-commit-is-not-a-fixup`

In the stack chains the comment sweep commits with an imperative subject, so
the pr-assembler classes it as the open PR's own commit
(`templates/roles/pr-assembler.md.j2`, step 1). A sweep that follows a
`fixup!` commit edits comments in an assembled PR's code: on a round with an
open PR those edits land in the wrong PR, and on a fixup-only round they trip
"the round has own commits and no open entry". The prepass reviewer's rule
that a fix to an assembled PR's code in the open PR's own commit is a
`scope-` finding points the same way. The work is deciding what shape a
sweep commit takes in a stack — one `fixup!` per PR whose code it touched, or
a class of its own the assembler folds by path — and teaching the
comment-rewriter, the pr-assembler and the prepass reviewer that shape.

## `todo-burndown-auto-driver-stops-reach-the-user`

In `todo-burndown-auto` the units run with the user proxy at the embedded
chain's stops, but the burndown driver's own stops still go straight to the
user: the triage forester's `ESCALATE` at selection and at a follow-up, and
the `incomplete` close (`burndown-orchestrator.md.j2`). The driver also has
no `attended` word of its own, so a unit can be made attended only at one of
its relayed stops. Giving the driver the user proxy means a reply table per
stop and a decision on whether a user proxy may skip a unit or retry an
incomplete close on the user's behalf.

## `triage-commands-read-past-lint-errors`

Only `attempt-close` and `prune --write` refuse a tracker with error-level
lint issues. Every other command that reads it (`override`, `record`,
`begin`, `summary`, `ready`, `list`) runs on what did parse, so an entry
dropped by an error such as an unparseable heading counts as gone: an
`override` stores its ruling with `entry_hash: null` and empty
`blocked_on_entries`, and `summary` writes it into the store as resolved.
A sectioned `## Open` file is already refused by every command but `lint`.
The fix is deciding which commands refuse on which errors — the read-only
status views may be worth keeping usable on a broken file — and that is
the user's call on how the tool should behave.
