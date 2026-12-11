# TODO

## `cache-ttl-subagents-and-quota`

Two prompt-cache TTL questions are open. In-process Task subagents follow
`CLAUDE_CODE_SUBAGENT_PROMPT_CACHE_TTL`, which ccc does not set; the
November replay found `task:general-purpose` better on 1h, and its default
is 5m. And how subscription quota weights 1h cache writes against 5m
writes: where the fitted cost model has both write coefficients for an LLM
model, `scripts/cache_ttl_model.py --cost-model --by agent,model` replays
the logs under it; for the models where it has not, run one workload with
`CCC_CACHE_TTL_ALL=1h` and again without, and compare how far the usage
meter moves. If quota does not weight them apart, the `5m` defaults save
nothing.

## `codex-native-subagents-switch`

On Codex, nothing a role's definition says can switch off what Codex gives
every agent: its own in-session subagents, the MCP servers the operator's
Codex config enables, and its web search. Codex enables subagents by
default (`codex features list` reports `multi_agent  stable  true` on
codex-cli 0.162.1). Which MCP servers, and whether web search, an
operator's Codex config enables was not checked against a real config.
agentgen emits no Codex tool list (`HARNESS_KEYS` in `src/agentgen/model.py`
gives Codex only `codex_model`, `codex_effort` and `codex_sandbox`), and ccc
passes Codex no per-role switch for any of the three.

So the spike `experimenter`, and a `worker` that ccc runs on Codex for it,
can start subagents that ccc neither routes nor audits, and that `ccc
status`, the spike log and the project driver's stray check never see. Both
can also act on whatever connected services those MCP servers reach, and
read the web, where a page can inject instructions. A spike runs
unattended, and in `project-burndown-auto` no human is in the loop at all.
Only wording holds the subagents to ccc: the experimenter's **Spawn only
through ccc** paragraph and the brief it gives its workers. The brief also
forbids a worker MCP servers, connected services and web tools. The
experimenter's own definition says nothing against its using them: on
Codex nothing restrains it there, not even wording. On Claude the same
roles' tool lists withhold `Agent`, `WebFetch` and `WebSearch` and grant no
MCP tool, so the gap is Codex's alone.

Until ccc can switch these off per role, an operator has two controls, each
with a cost. Per role: route `experimenter` and `worker` to Claude, with
`[agents.<type>] harness = "claude"` in ccc's preference file or
`CCC_HARNESS_<AGENT>=claude`; those roles then no longer run on Codex, so a
setup with Codex alone cannot run a spike, and the line for `worker` also
routes `freeform`'s `worker` to Claude unless the project runs use their
own preference set. For every Codex launch at once:
remove servers from the Codex config that ccc's Codex launches read, or
pass Codex config overrides through ccc's site config `[codex]
extra_args`, which ccc appends to every Codex argv; either also reaches the
`freeform` workers, which the owner asked to have "no tool restrictions".

The work, once ccc can switch them off at launch: accept ccc's new
frontmatter keys in `CCC_KEYS` and among the Codex keys of `HARNESS_KEYS`
(`src/agentgen/model.py`); set in-session subagents off, web search off and
MCP servers to none on the experimenter
(`templates/roles/experimenter.md.j2`) and on the project variants' `worker`
(`[roles.worker]` in `variants/project-burndown.toml` and
`variants/project-burndown-auto.toml`); reword the experimenter's **Spawn
only through ccc** paragraph, which says wording is the only restraint on
Codex, **The brief**'s "on Codex the brief is the only restraint", and the
menu's note that a Codex `worker` holds MCP servers and web search with its
brief the only restraint; and correct the README **Project burndown**
sentence "A `worker` ccc runs on Codex holds what Codex gives every agent,
restrained only by its brief".

Other roles: every role with a tool list that can run on Codex should carry
the keys, not only these. On Claude each of them withholds `Agent`,
`WebFetch` and `WebSearch` and spawns only through ccc (README **Tool
sets**, the `[withheld]` table of `templates/toolsets.toml`), so the keys
make Codex hold to what Claude's list already enforces. A role pinned to
Claude (`harness: claude`, such as `pr-liaison` and the model-pinned
workers `worker-haiku`, `worker-sonnet` and `worker-opus`) needs no Codex
key: it never runs on Codex, and `merge_frontmatter` drops Codex keys from
it. On MCP the same holds for every such role but `publisher`, whose list
grants a `forgejo-*` set and which may run on Codex: it gets a server list
naming forgejo, not none. The roles that launch subagents,
the freeform `lead` and the orchestrators among them, gain most from the
subagents switch; the roles that run unattended, from the MCP and web
switches. An unrestricted role, such as a `freeform` worker, gets none of
them: the owner asked for workers with "no tool restrictions", and on
Claude they hold `Agent`, the web tools and every MCP server
(`freeform-worker-mcp-reach`).

**Done when** ccc can launch a role on Codex without its in-session
subagents, without web search, and with a chosen set of MCP servers or
none, and the roles above carry the keys; or the owner rules the
experimenter and `worker` Claude-only (`harness: claude` in
`experimenter.md.j2`, and `harness = "claude"` under `[roles.worker]` in
the two project variants rather than in the `worker` template `freeform`
shares, which would move `freeform`'s `worker` off Codex too), giving up
spikes on a setup with Codex alone; or the owner
rules the wording restraint, and for the experimenter's own MCP and web
reach the absence of any restraint, enough.

The entry for `ccc`, not yet filed there; to be filed in
`../ccc/TODO.md`, after `claude-stream-liveness`, by the owner:

```
## `codex-native-subagents-switch`

A role's definition cannot switch off what Codex gives every agent ccc launches on it: its own in-session subagents, the MCP servers the operator's Codex config enables, and its web search. Codex enables subagents by default (`codex features list` reports `multi_agent  stable  true` on codex-cli 0.162.1); which MCP servers, and whether web search, an operator's Codex config enables was not checked against a real config. `build` in `src/harness/codex.rs` passes Codex only the model, effort, `developer_instructions`, sandbox, approval, `-C` and the site-wide `[codex] extra_args`, so an agent ccc launches on Codex can start subagents that ccc neither routes nor audits and that `ccc status` never shows, act through those MCP servers on the operator's connected services, and search the web, with nothing per role to stop it short of routing the role to another harness. On Claude a role's `tools` allowlist withholds `Agent`, `WebFetch` and `WebSearch` and names the MCP tools it may call; through ccc, Codex has no equivalent, and `[codex] extra_args` applies to every Codex launch alike. The work: definition frontmatter keys that ccc turns into Codex config overrides on launch and on resume: one disabling in-session subagents (`-c features.multi_agent=false`), one disabling web search, and one giving the MCP servers to load, none or a list (ccc-agentgen's `publisher` calls forgejo tools on Claude and may run on Codex); every key name to confirm against the installed Codex. To settle first: one key per feature or one key listing what stays on, and whether the MCP list shares its form with the Claude-side `spawn-mcp-allowlist` ccc-agentgen asks for. Done when a definition can be launched on Codex without in-session subagents, without web search, and with a chosen set of MCP servers or none. Code site: `build` in `src/harness/codex.rs`.
```

## `correctness-plan-out-check-recomputes-today-on-cold-resume`

In `project-orchestrator.md.j2` Loop step 2b, a `build`/`spike` reply's
`out` must sit under the cycle dir parent and basename prefix the launch
handed, and a fresh driver session rebuilds those from today's date (step 2b
hands "`DD-<project slug>--` (today's date)"). A pick-mode `ESCALATE` resumed
cold on a later day — Resume's `pick escalated` route re-enters step 2b's
stop — therefore replies with a request path carrying the pick day's prefix
and is routed as a failure. Affects `project-burndown` and
`project-burndown-auto`, and `-auto`'s respond step (Loop step 2c item 2)
when the last `pick written` line names `none` and a `done` pick becomes a
build or spike after a cold resume of a `pick review escalated: respond`
stop. The check must not depend on the day the session runs. No record line
carries the day the launch was handed: the pick and dispositions paths sit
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

## `cycle-orchestrator-at-body-size-budget`

The cycle orchestrator's body (`templates/roles/orchestrator.md.j2`),
rendered with every role as the `full` fixture of `tests/test_templates.py`
renders it, sits a few dozen bytes under `WARN_BODY_BYTES` in
`src/agentgen/check.py`. That render is the tightest, so it bounds
every change to text it includes, however much room a shipped variant has;
and `test_rendered_roles_pass_the_ccc_contract` in `tests/test_templates.py`
and `test_emitted_definitions_pass_the_check_rules` in `tests/test_golden.py`
fail on any warning, so the warning works as a hard limit. The warning is
this repository's own margin, 10 KiB under ccc's `MAX_BODY_BYTES`; the
prompt's size is the problem, and the limit is doing its job in flagging it.

The work:

- bring the cycle orchestrator's rendered body back to a working margin
  under `WARN_BODY_BYTES` in every variant and in the `full` test render,
  by making the orchestrator's text shorter or by restructuring it;
- once there is room, keep the reply words of a stopped cycle in one place
  again: today they are written in the orchestrator's **Stop proxy** table
  and again in `templates/roles/user-proxy.md.j2`, for a parent project
  driver's user proxy, with
  `test_parent_user_proxy_knows_a_stopped_cycles_gate_words` in
  `tests/test_golden.py` keeping the two in step. The second copy and that
  test then go.

The cycle that added the user-intent review roles hit the warning three
times and trimmed text each time. In the end it chose one fix partly by
byte count, and that fix is the second copy of the reply words. The work
was deferred because it restructures the largest template, which that
cycle's request did not ask for, and the cycle found the problem only at
its end.

## `efficiency-hosts-collected-sequentially`

`scripts/usage_collect.py` runs the hosts one after another, so a
collection takes the sum of every host's extraction; each is an independent
subprocess (local Python or `ssh`) writing its own `.partial` file, and each
remote run is a full scan of that host's session logs, which grows. Running
them at once (a thread per host around `run_process`), then updating the
manifest and printing the per-host summaries in the hosts file's order,
would make it take the slowest host's time. Sequential order was a design
choice; whether concurrency is worth its interleaved stderr and threaded
code is the decision to make.

## `extraction-unanswered-requests-unexplained`

`scripts/usage_extract.py` counts, in its trailer's `unanswered`, every
`api-request` line that no response in the same session file takes
(`read_session_file` in `scripts/session_log.py`). Nothing is known about
what such a line is, and no call record is written for it. In one run, a
host whose sessions a service starts through brenn had 663 of them against
1422 calls; two hosts whose sessions ccc and a person start had 40 against
17779 calls and 114 against 36235. The two counts cover different requests:
`unanswered` takes every request in each file modified since `--since`,
whatever its time, while `calls` takes only responses inside the window,
once per `message_id`; on the first host nearly all responses in the files
read fall before the window, so its ratio overstates the rate. Find out what an
unanswered request is on the first kind of host: a retry of a request that
failed, a request cancelled before its response, a request whose response
is logged in another file, or something else; and whether any of them is
quota consumption that appears in no call record. If some are, the
extractor is missing consumption there and the records need a way to carry
it; if none are, say so where the **Usage records across hosts** section of
`README.md` lists the manifest's counts ("requests never answered"), which
carry the trailer's `unanswered`.

Findings of 2026-12-06 (a read-only probe of every session file modified
since 2026-11-29T14:48Z, on the brenn host and on the local ccc/interactive
host): no unanswered request's `id` is the `requestRef` of a response in any
other file, and 6 of about 1,050 sit in subagent files, so they are not
responses logged elsewhere (subagents included). They are main-thread
requests (`querySource` `sdk` or `repl_main_thread`), followed by one of: the
end of the session (`last-prompt`) with no response, the commonest kind on
the brenn host, a request cancelled or killed in flight; an immediate
further `api-request`, a retry; or, on the local host, a `system`
`api_error` (503, 529) or a `<synthetic>` assistant line ("You've hit your
weekly / 5-hour / Fable limit", "Credit balance is too low"). On the brenn
host about 570 of its 683 predate the window and are counted only because
their files changed since; about 108 fall inside it, against about 1,570
calls. Refused and failed requests are presumably no consumption; whether a
request cancelled mid-stream costs quota is still unknown, and bounded: the
quota fit leaves about 0.6 points of rise without logged tokens over the
week of 2026-11-29. Left to settle: whether the cancelled kind is worth
carrying, and the README sentence either way.

## `freeform-worker-mcp-reach`

The `freeform` variant's six unrestricted workers (`worker`, `worker-high`
and the four model-pinned `worker-<model>` roles) read the web and, on
Claude, hold every tool of every MCP server and claude.ai connector — mail, chat, the forge, drives — of whichever account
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

See also: one ccc feature — an explicit server list, empty meaning none —
is what this entry asks for, the entry below. ccc's own tracker already
holds a neighbour, `trust-scope-gate`: the unconditional cwd trust that
makes a directory's `.mcp.json` load at all. The same server list on Codex
launches, for the roles that can run there, is asked of ccc in
`codex-native-subagents-switch`.

**Done when** ccc can launch a role with a chosen set of MCP servers or
none, the freeform workers use it, and the README section on the workers'
reach names it as the control; or the owner rules the reach acceptable.

The entry for `ccc`, not yet filed there; to be filed in `../ccc/TODO.md`
by the owner:

```
## `spawn-mcp-allowlist`

A Claude spawn loads every MCP server and claude.ai connector of the account ccc picks for it, plus the `.mcp.json` of its `--cwd`; ccc passes no `--mcp-config` or `--strict-mcp-config`, so neither an agent definition nor the operator can narrow a spawn's MCP servers short of removing them from every profile. ccc-agentgen's `freeform` variant ships two unrestricted workers that read the web, which makes this the only real control over what an injected page can reach. Wanted: a way (agent frontmatter, site config, or both) to give a spawn an explicit MCP server list, passed as `--strict-mcp-config --mcp-config <file>`. To settle first: where the list lives, whether an empty list means "none" or "unset", how it combines with the cwd's `.mcp.json` that the trusted-workspace step loads today, and whether the list shares its form with the Codex-side MCP server list that ccc-agentgen's `codex-native-subagents-switch` asks for. Done when a role can be launched with a chosen set of MCP servers or none, and ccc-agentgen's README section on the freeform workers' reach names it as the control. Code site: the Claude argv in `src/harness/claude.rs`.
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

The `-auto` forester definitions grew when the user proxy and the shared
rule **What you may rule** were added, and the streamlining that was to pay
for the growth was not done. The request behind that change floated stronger
forester wording at an unchanged size, paid for by streamlining elsewhere,
as a trade it was unsure was worth making; its design estimated under 250
words of growth each.
Rendered, `wc -w`, before → after:

- `review-chain-auto/forester.md`: 8467 → 8937 (+470)
- `review-chain-stack-auto/forester.md`: 8018 → 8486 (+468)
- `project-burndown-auto/forester.md`: 8553 → 9023 (+470)

The work is a streamlining pass over the decide renderings of
`templates/roles/forester.md.j2`, with the partials it includes, that brings
each rendered definition back to at most its "before" size without weakening
**What you may rule** or the stop-answer rules. About 350 of the added words
are the shared rule (`templates/partials/proxy-authority.md.j2`), which
replaced a criteria list of about 150; the rest is stop-answer inputs, the
stop-answer paragraph and the report line. The room to cut is mostly
elsewhere, in the older paragraphs of the forester template, each of which
records a rule an earlier incident added — so the pass has to weigh those
rules, and say which still earn their words, not just trim prose.

A later change added **Instructions for the orchestrator** and
**Repository state is yours to fix** to the same renderings, about 1,400
bytes each, under its own allowance. The pass weighs them with the rest;
its target is the "before" sizes above plus both of those sections.

## `project-burndown-auto-driver-checks-reach-the-user`

In `project-burndown-auto` the user proxy stands at the cycles' stops, at
a build's `ESCALATE` and at the stops of the project driver's own agents,
but the driver's own checks between cycles still reach the user with no
proxy: its HEAD, tree and ref checks (`project-orchestrator.md.j2`). An
unattended project that finds a leftover file, or a repository off its
recorded commit or branch, between cycles halts until the user returns.
The work is a step in the project's stop table whose answer re-runs the
failed check after the user proxy has repaired the repository, with the
scope handed to that launch, and each check's repair weighed against
**Destructive git** and against the rule that between cycles the user
owns the repositories: which repairs a proxy may make there, and which
stay the user's.

## `quality-instructions-reader-rule-copied-per-driver`

Two drivers read a `for-orchestrator-…` instructions file, and each states
the reader's side of it in its own prose: the cycle orchestrator's
**Instructions for you** (`orchestrator.md.j2`) and the project
orchestrator's **Instructions.** paragraph under **Stop proxy**
(`project-orchestrator.md.j2`). Only the byte limit is shared, from
`partials/orchestrator-instructions.md.j2`, where the author's side lives
in one macro. The two texts differ on purpose today: the cycle orchestrator
has its own "Never on an item" list and reports one line per item, the
project orchestrator excludes what its "Never put to the user proxy" list
keeps the user's and passes a failure up as its stop. Putting the reader
contract in one place beside `instructing` means deciding which of those
differences the format should keep, and which every reader shares — the
size check, the read-once rule, the moves an item may be, the order
against `result`, the failure route.

## `quality-usage-dict-round-trip-through-request`

`agent_usage.request_cost(model, usage)` prices an Anthropic-shaped `usage`
dict, so its callers in `scripts/agent_usage.py` and
`scripts/cache_ttl_model.py` build one from a `session_log.Request` through
`Request.usage`, and `cache_ttl_model.counterfactual` builds another per
counterfactual, for `request_cost` to take apart again with `cache_writes`.
Pricing then has two input shapes, and a field it needs (as `speed` is)
must be carried in both. Pricing a `Request`, or its token counts, directly
would leave one shape; which shape the cost model prices is that model's
design.

## `quality-variant-reexport-shim-for-cycle-retro`

`variant` lives in `scripts/usage_extract.py`, but `scripts/agent_usage.py`
re-imports it, unused, under an `F401` suppression, only because
`scripts/cycle_retro.py` (`variant_of`) calls it as `agent_usage.variant`.
Calling `usage_extract.variant` from `cycle_retro.py` and deleting the
re-import leaves one home for the name; `tests/test_cycle_retro.py` does not
reach `agent_usage.variant`.

## `retro-spend-outside-cycles`

The cycle cost retrospective covers one review-chain cycle: an
`orchestrator` invocation and everything under it. What the drivers above
a cycle spend is in no retrospective: the scope planner and its scope
reviewers, the architect and the architecture reviewer, the cycle digester
and the publisher under `project-orchestrator`; the triage roles under
`triage-orchestrator`; everything under `lead`. In November's logs the
project forester, the role the scope planner replaced, was alone the
fourth-largest role by cost. Covering it needs a unit to attach the spend
to (the project dir, the burndown ADR dir), a link written by those drivers
as the orchestrator writes `audit-link.txt`, and a rubric for work that is
not a review chain. Code site: the root rule in `scripts/cycle_retro.py`.

## `reviewer-type-for-stretched-user-words`

No role checks a design for arguments built on the user's words stretched
beyond what those words were about: an instruction the user gave at one
stop, or for one cycle, cited as a standing rule. The user's planned fix,
in the user's words, is "a new reviewer type similar to the
forester-commentator", preferred to "trying to make designers not twist my
words through yet more prompting"; those words are all the user has said
of it, and the role's shape beyond them is the user's to give. Such a
reviewer would read a design, find each place it rests on something the
user said, and check the argument against what the user was answering when
they said it.

The motivating case: in a project run the user wrote, at one design gate
where a bench run was about to be put off to a tracker entry, "Please just
re-run the bench test instead of filing a tracker to do it later." Later
cycles' designs quoted that sentence without the gate it answered, and one
argued from it to include bench tests the user called "unnecessary". The
account is
`postmortem-stop-r1-i4.md`, the user's file, which is not committed, and
the cycle in `ccc-harness-adr/2026/12/05-stop-proxy-result-repair/`.

That cycle's sentence in `cycle-digester.md.j2`, item 7 (**Declined**) —
an entry is no wider than its record's own words — covers the digester's
side only: it does nothing about a designer who stretches the user's words
from any other source, a notes file, an architecture document or an
earlier design among them.

## `scope-planner-cannot-revise-a-reused-request`

After a build cycle's designer hands its chunk back, the scope planner may
relaunch design in that cycle's dir. The user allowed two forms: "relaunch
design in the same ADR dir, using the same or a revised request.md but now
with the new architecture as an input". Only the first is built: the
planner reuses a dir with its `request.md` untouched, and a chunk that
needs other words gets a new dir and a new request. Letting the planner
revise the request of a reused dir needs three things: an exception, in
the project rendering only, to "edited by nobody" and "Never write to an
existing path" in `templates/partials/artifact-naming.md.j2`; a line in
the revised request saying it supersedes the one the dir's `handback.md`
answered; and a rule for who commits the edit before the relaunch, which
no step does. Code site: the cycle dir paragraph of
`templates/roles/scope-planner.md.j2`.

## `scope-planner-cycle-dir-user-notes-reach-no-later-pick`

In the project workflows the scope planner is handed every
`notes-…-user-…` file in the project dir, and a request may quote them.
The user's notes written inside a cycle dir — `notes-design-user-r<R>.md`
at a cycle's design gate, `notes-triage-user-k<K>.md` at a stop inside a
cycle — are on no later scope planner's desk and no request may quote
them, so a note written there that speaks to a later chunk is lost. The
user asked for all of them: "the request needs to be able to quote from
any user notes or any sources the user referenced in the original
project.md or any future notes". The work is to get a cycle dir's user
notes to later picks. Two things stand in the way. The driver hands
paths and reads no state ("You never read an artifact",
`templates/roles/project-orchestrator.md.j2`), so it cannot hand the
planner the notes paths of the cycle dirs the state's **Cycles** block
lists; the planner would have to find them itself, against "Never every
document of every cycle". And a request may not name an earlier cycle
dir by path — "No state file, no architecture document and no earlier
cycle dir is named by path" — a rule the scope planner, the scope
reviewer and the judge each hold, which would need an exception for
these files in all three. Code site: the **user notes** term in
`templates/roles/scope-planner.md.j2`.

## `squash-has-no-tree-check`

The orchestrator squashes with a soft reset and a commit, so a change an
agent left staged rides into the squash, and nothing checks the tree
first. A stop for it exists only when the orchestrator happens to notice
(**A stop no section names**). A defined check before every squash, what
the stack shapes do in its place, and who clears a dirty tree it finds
are the design.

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

In `todo-burndown-auto` the user proxy stands at the units' stops and at
two of the burndown driver's own, a unit's `ESCALATE` and the
`incomplete` close. The driver's other stops still go straight to the
user: the triage forester's `ESCALATE` at selection and at a follow-up
(`burndown-orchestrator.md.j2`). The driver also
has no `attended` word of its own, so a unit can be made attended only
at one of its relayed stops. Giving the driver the user proxy at
selection means a place for a stop answer when no unit's ADR dir is
open, and a decision on whether a user proxy may end or redirect a
selection on the user's behalf.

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
