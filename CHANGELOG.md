# Changelog

## Unreleased

- **New, optional: a Claude Code hook that refuses detached processes.**
  `claude-hooks/no-detach.py` blocks any Bash command that puts a process in
  the background with `&`, `nohup`, `setsid` or `disown`. Agents launched
  `ccc run`, builds and analyses that way; nothing tracked them, no
  completion notice came, and the agent stopped to ask the user what to do.
  The refusal points to `run_in_background`, one call per command. `&&`,
  `2>&1` and `&>` are unaffected. Nothing installs it: copy it into
  `~/.claude/hooks/` and register it as a `PreToolUse` hook, as
  `claude-hooks/README.md` describes.
- **Changed: the designer hands short experiments to a `worker`.** In every
  review chain but `review-chain-lite`, in `todo-burndown*` and in the chains
  `project-burndown*` embed, the designer launches `ccc run worker` (Opus by
  default, `gpt-6-sol` on Codex) for a short throwaway experiment, test or
  measurement instead of running it on its own model. Each experiment lands
  in `experiment-<N>/` in the working dir: the brief, the worker's code and
  `results.md`; the code stays out when the working dir lies inside a
  repository. The worker is unrestricted (it gets every tool rather than a
  fixed list), so these variants now need ccc 0.14.0 or newer. An `[agents.worker]` setting in your ccc config now also
  applies to the designer's worker. README: **Requirements**, **Choosing a
  variant**, **Project burndown**, **Tool sets**.
- **Changed: `todo-triage`'s `site-remover` runs on Sonnet 5.5 instead of
  Fable.** The role removes the `TODO(<slug>)` comments of entries ruled
  `delete`, rewriting only what still describes the code; it was pinned to
  Fable by analogy with the sketcher, which judges whole entries. Its Codex
  model (`gpt-6-sol`) and effort are unchanged.
- **Changed: the spike experimenter launches its helpers through ccc
  instead of in-session subagents.** In `project-burndown*`, the
  `experimenter` (the role that runs a spike — a throwaway experiment that
  answers one question) now starts `worker`, `worker-high`, `worker-haiku`,
  `worker-sonnet`, `worker-opus`, `explorer` and the new `spike-contrarian`
  as ccc runs, so its work shows in `ccc status`, is routed across
  accounts, and can be resumed and killed. `worker-high` runs on Fable by
  default and can be re-pinned in your ccc config; `worker-fable` is not
  offered. `worker-haiku`, `worker-sonnet` and `worker-opus` run on Claude
  only; with Codex alone ccc refuses them and the experimenter picks
  `worker` or `worker-high`. The cycle digester, the scope planner and the
  architect read the spike contrarian's reports beside the spike report.
  README: **Project burndown**.
- **Changed: a project request may cite any document.** The scope planner
  (which writes each cycle's `request.md`) may now name and quote any
  document — an earlier cycle's design or spike report and the spike
  contrarian's reports on it, a state file, an architecture document — and
  points at the earlier documents that bear on the chunk it picks, a spike
  the chunk depends on above all. Previously it could name only your own
  files. Every quotation is marked as your words or an agent's, whichever
  document it appears in. A request that names a state file or an
  architecture document by path is not reused after a hand-back, since
  those documents are superseded. README: **Project burndown**.
- **Changed: the spike's workers are unrestricted.** The spike's workers
  carry no tool list, as `freeform`'s do. On Claude they do not hold
  `Agent` (see below); on Codex only the experimenter's brief keeps them
  off Codex's own subagents, and only the definition's wording keeps the
  experimenter off them. README: **Project burndown**, **Tool sets**.
- **Changed: the `freeform` lead is unrestricted.** It carries no tool
  list, as its workers do, and has the same reach. README: **Freeform**.
- **Changed: unrestricted roles are denied `Agent` and `RemoteTrigger` at
  launch.** The tool-set catalogue (`templates/toolsets.toml`, which
  classifies every Claude Code tool) gains a `[denied]` table holding the
  two; the build emits it as every unrestricted role's `disallowed_tools`,
  which ccc's new key of that name passes to Claude as
  `--disallowed-tools`. (`RemoteTrigger` creates scheduled tasks in the
  claude.ai account that run without this machine and cannot be deleted
  with it.) The experimenter's brief no longer asks workers to delete
  scheduled tasks or triggers they created. A
  role at any tier may also set `disallowed_tools` itself, naming catalogue
  tools or MCP patterns (`mcp__*`, `mcp__<server>`, `mcp__<server>__*`,
  `mcp__<server>__<tool>`), to deny MCP tools. README: **Tool sets**.
- **New: `allowed_mcp_servers`.** A role at any tier may name the MCP
  servers Claude Code loads for it, `[]` for none, through ccc's new key of
  that name. The shipped variants set it nowhere. README: **Tool sets**,
  **The workers' reach**.
- **Changed: every role holds `WebFetch` and `WebSearch`.** The two move
  into the `harmless` set, which every role with a tool list receives, and
  the `web` tool set is gone: a variant of your own that names `web` fails
  the build with "unknown tool set 'web'"; drop it. README: **Tool sets**.
- **New: `spike-contrarian`, and interpretation rules for the spike
  report.** The experimenter runs the spike contrarian on its drafted
  report, at most twice; it looks for a misleading headline and for
  conclusions that present one of several interpretations of the data as
  the finding. The report now opens with a **Headline** that names every
  interpretation the findings admit, states **Interpretations and
  implications** as interpretations, names under **Open** the experiment
  or data that would tell them apart, and ends with a **Review** section
  recording what was done with each point. A spike whose spike contrarian
  cannot be launched escalates instead of replying `written`.
- **Removed: `[vars] experimenter_subagent_models` and the `subagents` tool
  set.** `Agent` is denied to every role, and `SendMessage` and
  `ListAgents` are withheld again; no role with a tool list holds them.
  README: **Tool sets**.
- **Action needed:** install ccc 0.14.0 or newer before redeploying: an
  older ccc refuses every
  unrestricted role's definition, since it carries `disallowed_tools`.
  Regenerate and redeploy (`agentgen deploy`). A variant of your own
  that names the `web` tool set must drop it. A variant of your own that
  sets `experimenter_subagent_models` can drop it, since nothing reads it. A variant of your own with the `experimenter` must also
  carry `worker` and `spike-contrarian`, or the build fails. An
  experimenter session started before the upgrade keeps its old definition
  on `ccc resume`, so finish or abandon an open spike first.

## 0.3.0 — 2026-12-07

- **New: the quota fit tests whether the Claude Code entrypoint changes
  quota cost.** `scripts/quota_dataset.py` splits each observation's
  tokens into entrypoint groups — `cli`, `sdk-cli` and `other` (any other
  label, such as `ccc` or `brenn`; a call with no label counts as
  `sdk-cli`) — and `scripts/quota_fit.py` reports three more fits beside
  the model: one multiplier per group, one per group and token category,
  and separate columns per group, then compares all fits by leaving out
  one (profile, UTC day) block of bins at a time. `cost-model.json` keeps
  its format, but what it holds changed: see the next entry. **Action
  needed:** the observations file is now format 2; re-run
  `quota_dataset.py` before `quota_fit.py` (the usual collect–dataset–fit
  sequence already does). README: **Quota cost model**.
- **Changed: `cost-model.json` now prices work run under a set entrypoint
  label (`ccc`, `brenn`).** Its coefficients come from the group
  multiplier fit, whose shared coefficients price the `other` group, with
  `sdk-cli` and `cli` as multipliers of it (on today's data `sdk-cli` tokens
  cost 1.25× what `other` tokens do on the seven-day meter and 1.98× on the
  five-hour one), so most coefficients are lower than before. A period with
  no `sdk-cli` traffic still prices `other` apart from `cli`; one with no
  `other` traffic gives null coefficients. It is meant for tuning
  workflows going forward, so every call is costed as if labelled,
  including interactive (`cli`) and `sdk-cli` calls. `fit` gains `form`
  and `entrypoint_group`; readers are unchanged. The report opens with the
  cost model's coefficients relative to opus and a table of entrypoint
  multipliers relative to `other`. README: **Quota cost model**.

- **New: two review roles that check work against what the user wants,
  both on Opus.** Each reads through the user's four "lenses": what the
  user would say, rules put in the user's mouth, lazy or rubber-stamp
  work, and pedantry that makes the result worse. `big-picture-reviewer`
  reviews every design and design delta at the level of the whole design,
  side by side with the detail-checking `design-reviewer`; the designer
  answers both in one response. `commentator` replaces
  `forester-commentator` and now comments after every document of
  findings — review notes (except the big-picture reviewer's), the
  workflow scan, the forester's notes, a stop answer and a judge's
  first-round rework verdict — and its commentary goes to every later step
  that acts on those findings. Commentary files now open with a line
  saying who wrote them and that commentary is not a ruling.
  `review-chain-lite`, `freeform` and `todo-triage` run neither role.
  README: **Choosing a variant**, **Forester family**.
- **Action needed: rename `forester-commentator` in your ccc config.** Move
  any `forester-commentator` entry to `commentator`, and add one for
  `big-picture-reviewer` if you pin models per role. Redeploy between
  cycles, not during one: an orchestrator started under the old
  definitions launches `forester-commentator`, which no longer exists.
- **Changed: fewer forester gate launches.** The forester (the agent that
  rules at a cycle's gates on the user's behalf) is no longer launched:
  - again to read the user proxy's answer when a gate stopped the cycle —
    the answer's reply word now clears the gate directly, and a free-form
    answer goes where the forester's own notes would;
  - for a second look at a design gate after its own notes — the judge's
    approval closes the gate;
  - on a workflow scan with nothing in it — the scanner now replies
    `nothing-to-report`;
  - for a second ship gate when one gate already covers several
    repositories with no pin between them.
- **Changed: the judge reviews text a designer adds while answering
  review.** Before each design-phase response the orchestrator saves the
  reviewed version as `reviewed-design-r<R>.md`, and the judge reviews the
  difference, as it already did for code.
- **Changed: more reviewers run in parallel on Claude.** The test and
  tracer reviewers in deep review run as a pair, as do the big-picture and
  design reviewers; on Codex each pair runs one after the other.
- **New: the fit report shows each model's cost as a multiple of
  Opus's.** Each window of `fit-report.txt` now opens with a table: per
  LLM model and token category, its coefficient over the reference
  model's, with 5th–95th percentile intervals from the bootstrap. The
  reference is the fitted Opus model by default; `scripts/quota_fit.py
  --reference MODEL` names another. README: **Quota cost model**.
- **New: usage reports across hosts in one command.**
  `scripts/agent_usage.py` and `scripts/cache_ttl_model.py` take
  `--hosts [FILE]`, which runs `scripts/usage_collect.py`'s collector on the
  hosts of its hosts file into a temporary directory and reports from those
  records, and `--records [DIR]`, which reports from records gathered
  earlier; `--host LABEL` narrows either, and `--by` accepts `host`. A
  failed host is exit 1 with no table. Notes on stderr say what gathered
  records cover and what the extraction left out. `agent_usage.py --source
  ccc` (and `--by-variant`), which reports ccc agent runs, now works across
  hosts too: the extractor writes a run record for each finished run in
  ccc's audit log (`ccc_audit` in the hosts file), reportable by `host`,
  agent, variant, profile, harness and model, and a run copied to two hosts
  counts once. `--audit-dir` is a usage error with `--hosts` or
  `--records`. README: **Reports across hosts**.
- **Action needed: records gathered before must be collected again.** The
  record format is now version 2; the collector, `--records` and
  `scripts/quota_dataset.py` refuse an older directory with a message to
  remove it and collect again.
- **Changed: local `agent_usage.py --source ccc` is stricter.** It now reads
  the audit log through the same extractor, so malformed input is reported
  instead of silently counted: an `--audit-dir` that is not a directory is
  exit 1; a Claude entry without a numeric `costUSD` is marked unpriced
  rather than costed at 0; runs with an unparseable time or a malformed
  token count are left out and counted on stderr; unparseable log lines
  join the "skipped N unparseable log lines" count. A trace listed twice in
  `traces.jsonl` takes its variant from the first line, as ccc does, and
  `sess` can differ for a run whose `end` record names no session.
- **New: the usage scripts can report quota beside dollars.**
  `scripts/agent_usage.py` and `scripts/cache_ttl_model.py` take
  `--cost-model [FILE]` (by default the `cost-model.json` that
  `scripts/quota_fit.py` writes, see the next entry) and `--window KEY`
  (default `seven_day`), and then report percent of a seat's quota for that
  window as well. `agent_usage.py` adds `quota %` and `uncost` (tokens the
  cost model cannot price) columns beside `cost $` and ranks rows by quota;
  `cache_ttl_model.py` compares the 5-minute and 1-hour cache TTLs at list
  price and, for the LLM models the cost model has both cache-write
  coefficients and a read coefficient for, in quota as well: a second table
  with the same rows, a `1h saved %` column and six more CSV columns. Tokens
  left uncosted are listed on stderr, and an unusable cost-model file is an
  error (exit 1). Without `--cost-model` the output is unchanged, except
  that `cache_ttl_model.py` now shows `-` rather than `unclear` for a row
  with nothing costed. README: **Quota cost model**.
- **Fix:** `agent_usage.py --source ccc` now books one-hour cache writes as
  one-hour writes.
- **New: a quota cost model fitted from the usage records.** It estimates
  how much of a subscription's usage quota each kind of token costs, per LLM
  model. `scripts/quota_dataset.py` joins the gathered usage records to the
  quota readings claude-usage-mqtt logs (read by `scripts/quota_readings.py`),
  attributes each call to a profile by time, and writes one observation per
  pair of consecutive readings to `quota-observations.jsonl`.
  `scripts/quota_fit.py` fits the rise in quota against tokens per model and
  token category (non-negative least squares over hourly bins, with bootstrap
  intervals) and writes `cost-model.json` and `fit-report.txt` to
  `~/.local/state/ccc-agentgen/`. The report compares the model with two
  fits that price quota at API list price, and checks it against profiles
  held out of the fit. Which profiles train the fit, and their quota tiers,
  are set in `~/.config/ccc-agentgen/usage-profiles.toml`. README: **Quota
  cost model**.
- **New: usage records from every host.** `scripts/usage_collect.py` runs
  `scripts/usage_extract.py` on each host named in
  `~/.config/ccc-agentgen/usage-hosts.toml`, locally or over ssh, and
  gathers one record per API call and the account spans of ccc's audit log,
  brenn's `cc-profile-export` and the session logs' `session-owner` lines
  into `~/.local/state/ccc-agentgen/usage-records/`. Nothing is installed or
  written on a remote host. `scripts/session_log.py` is the session-log
  reader the extractor, `agent_usage.py` and `cache_ttl_model.py` now share.
  README: **Usage records across hosts**.
- **`scripts/agent_usage.py` and `scripts/cache_ttl_model.py` read session
  files in path order.** Before, they read them in the directory's order.
  Both now read logs through one shared reader, `scripts/session_log.py`.
  `agent_usage.py` now credits a response logged in two session files (a
  resumed or forked session's copy) to the copy that has its request line,
  the session that sent the request, else to the first of the two in path
  order; totals do not change.
  Rows with equal cost print in a fixed order. `cache_ttl_model.py` now
  pairs a response with the request its `requestRef` names: when a session
  had two requests in flight at once, it used to give the first response the
  second request's send time and TTL and count the first request as
  unanswered. Nothing else in their output changes, apart from summed costs
  that may differ in the last printed digit.
- **New in `freeform`: four model-pinned workers.** `worker-haiku`
  (`claude-haiku-5-5`), `worker-sonnet` (`claude-sonnet-5-5`), `worker-opus`
  (`claude-opus-5-5[1M]`) and `worker-fable` (`claude-fable-5-2[1M]`) are the
  same unrestricted role as `worker`, each always on Claude with its fixed
  model and a one-hour prompt cache (`cache_ttl: 1h`); the lead's menu
  offers them as the way to choose a specific model.
  `worker` and `worker-high` are unchanged. The new roles have no Codex
  definition: under Codex alone `freeform` still runs, but ccc refuses a
  launch of one of them (exit 2). Redeploy `freeform` to get them; an `[agents.<type>]` override in your ccc config can re-pin their
  models, and the MCP-reach caution of the README's Freeform section applies
  to them as to the other workers.
- **New, optional: a Claude Code hook that refuses `pgrep` and `pkill`.**
  `claude-hooks/no-pgrep-pkill.py` blocks any Bash command that runs either
  one, wrapped or not. Agents waiting with `until ! pgrep -f …` loops match
  their own shell and spin until the Bash timeout, and `pkill -f` kills other
  agents' runs. The refusal tells the agent what to use instead. Nothing
  installs it: to use it, copy it into `~/.claude/hooks/` and register it as a
  `PreToolUse` hook, as `claude-hooks/README.md` describes.
  `claude-hooks/scan-transcripts.py` replays your transcripts through it to
  show what it would block.
- **A subagent's unroutable reply is put back to it once before the run
  stops.** **Deploy between cycles:** an orchestrator still running the old
  definition never asks again.
  - The cycle orchestrator, the project driver and the burndown driver
    resume a subagent whose reply the workflow does not allow — no status
    line, a result the step does not list, a refused `out` or key,
    contradictory keys, or instructions for the orchestrator it may not
    carry out — once, in fixed words naming the rule it broke and the
    replies the step accepts. Only a second such reply takes the stop it
    took before.
  - The user proxy is told what `skip`, `retry` and `go` do at each
    project and burndown stop: the driver hands it the stop's table row.
  - A project state's **Declined** entry is no wider than its record: what
    the user said at one stop is no rule for later cycles unless the words
    say so.
- **Agents can now give the orchestrator instructions, and unattended runs
  no longer sit idle waiting for the user.** **Deploy between cycles:** an
  orchestrator still running the old definition treats a forester's or user
  proxy's commit as a repository anomaly and ignores the new `orch=` key.
  - The orchestrator reads no documents, so instructions left for it used to
    go unread. Now the designer (in triage), the deciding forester and the
    user proxy may write short, numbered workflow instructions (at most
    2,000 bytes) to a `for-orchestrator-…` file and name it in a new `orch=`
    key on their status line; the orchestrator reads that file and nothing
    else. Other roles that need a workflow move escalate and name it.
  - In the `-auto` variants the forester and the user proxy may themselves
    commit and run commands in the scope's unshipped repositories to clear
    a stop, instead of asking someone else to.
  - In unattended cycles, every `ESCALATE` stop after setup goes to the user
    proxy first (up to `user_proxy_answers_per_stop`, default 2, answers per
    stop). A stop that no section of the orchestrator covers is recorded in
    `stop-facts-<K>.md` and triaged once the design is frozen.
  - `project-burndown-auto` sends a build's `ESCALATE` to its own user proxy.
    `todo-burndown-auto` sends a unit's `ESCALATE` or `incomplete` close to
    one (up to `user_proxy_stops_per_cycle`, default 3, per unit, answers in
    `stop-answer-u<n>.md`); at an `incomplete` close the proxy can only skip
    the unit — a follow-up is still the user's `retry`.
- **Project workflows: a scope planner, architecture rounds and an open
  list replace the project forester.** In `project-burndown` and
  `project-burndown-auto`, `project-forester` and `plan-reviewer` are
  removed; `scope-planner` (Opus), `architect` and `architecture-reviewer`
  are added, and in `-auto` `scope-reviewer` (Opus). **Drop any
  `[agents.project-forester]` or `[agents.plan-reviewer]` table from your
  preference file before `agentgen deploy`**, and set the new roles'
  overrides there if you want them. The planner only picks the next
  chunk and its kind — `build`, `spike`, `architecture` or `done` — and
  its `request.md` only points at `project.md` and the project dir. A
  note you write at a pick or an architecture gate is an addendum to
  `project.md`: every later pick reads it, the later note wins where two
  conflict, and the request may quote any of your notes, and any source
  `project.md` or a note points at, that bear on its chunk. An
  architecture round writes `architecture-c<C>.md` in the project dir,
  reviewed, judged and gated (by you; in `-auto` by the user proxy while
  you are away). A build's designer may hand its chunk back
  (`handback.md`, ended `handed-back`) when it needs an architecture round
  first. The project state gains **Architecture** and **Open** and loses
  **Owed**: needs and questions are listed as `- open need: …` and `- open
  question: …`, and the closing stop prints them. Renamed project files:
  `plan-c<C>-g<G>.md` → `pick-c<C>-g<G>.md`, and `notes-plan-…`,
  `dispositions-plan-…`, `judge-verdict-plan-…` → `…-pick-…`; record lines
  `plan…`/`planned` → `pick…`/`picked`. **A project in flight is not
  resumed**: the driver refuses a record holding `plan` lines; start a new
  project whose brief names the old project dir.

- **21 roles now request Claude Code's 5-minute prompt cache.** `implementer`,
  `explorer`, `designer`, `project-forester`, `forester`,
  `forester-commentator`, `tracer-reviewer`, `judge`, `design-reviewer`,
  `plan-reviewer`, `citizen-reviewer`, `workflow-scanner`,
  `comment-rewriter`, `test-reviewer`, `prepass-reviewer`, `cycle-digester`,
  `changelog-author`, `contrarian`, `user-proxy`, `worker-high` and
  `pr-assembler` carry the new `cache_ttl: 5m` frontmatter key, so their
  one-shot Claude runs write cache entries at 1.25x input instead of the
  one-hour TTL's 2x. **Install a ccc newer than 0.6.2 before `agentgen
  deploy`** (from ccc's repository until a release has it): an older ccc
  refuses these definitions with an unknown-field error on `cache_ttl`. To
  keep a role, or everything, on the hour, set `cache_ttl = "1h"` under
  `[agents.<type>]` or `[agents."*"]` in your preference file, or export
  `CCC_CACHE_TTL_<AGENT>=1h` or `CCC_CACHE_TTL_ALL=1h`. The saving is at
  API list prices; whether subscription quota weights the two TTLs
  differently is not known. See **Prompt-cache TTL** in the README.
- **Every role but `lead` and `experimenter` now names its prompt-cache
  TTL.** `orchestrator`, `project-orchestrator`, `burndown-orchestrator`,
  `triage-orchestrator` and `coder-supervisor` carry `cache_ttl: 1h`;
  `triage-forester`, `triage-clerk`, `sketcher`, `site-remover`, `planner`,
  `coder`, `code-reviewer`, `eli5-explainer`, `pr-liaison`, `publisher`,
  `worker` and `cycle-retrospective`, which ran on Claude Code's default,
  now carry `cache_ttl: 5m`.
- **The cycle retrospective's `runs.jsonl` records each run's `cache_ttl`**,
  from ccc's `spawn` audit record; `null` for a run from an older ccc.
- **New script: `scripts/cycle_retro.py`.** `run` finds each finished
  review-chain cycle under the ADR trees you name, copies its ccc audit
  records into `<cycle>/retro/runs.jsonl`, prices every run, writes a cost
  timeline, launches the `cycle-retrospective` agent on it, checks and
  completes the agent's episode records, and writes `retro/meta.json` last.
  It backfills cycles from before `audit-link.txt` by where their agents
  wrote, and `--stale` re-judges cycles after the rubric changes. `rollup`
  totals run cost and avoidable cost across cycles by agent, step, model,
  variant, month, and the episode's cause, blamed role, trigger and value.
  The script commits nothing. See **Cycle cost retrospective** in the
  README.
- **New variant: `cycle-retro`.** One role, `cycle-retrospective`, on Opus:
  given a finished review-chain cycle's cost timeline and its artifacts, it
  judges what each significant spend was for, whether it was needed and
  whether it needed its model, and names the role and the section of its
  definition behind any avoidable spend. It writes a narrative and one
  structured record per episode. The avoidable-spend causes it chooses from
  live in `templates/partials/retro-causes.md.j2`, the part of the rubric
  meant to be edited. Re-run `agentgen deploy` to get it.
- **The orchestrator records its ccc invocation in the working dir.** Every
  review-chain orchestrator appends one line to `audit-link.txt` at setup
  and at the start of every later turn: the time, ccc's trace id and the
  orchestrator's own invocation id. It ties the cycle to its records in
  ccc's audit log for the cycle cost retrospective. With a separate
  artifact repository the file is committed with the other artifacts, so
  every stop now makes an artifact commit; in the same-repository layout it
  stays untracked. Re-run `agentgen deploy` to get it.
- **New script: `scripts/agent_usage.py`.** Shows the tokens each agent type
  used and what they would cost at API list prices, split by model. By
  default it reads Claude Code's session logs under `~/.claude/projects`,
  which also count Task-tool subagents and interactive sessions. With
  `--source ccc` it reads ccc's audit log instead, which keeps longer history
  and can also split by variant (`--by-variant`), profile or harness, and
  counts Codex tokens. Filter with `--since`, `--until` and `--project`;
  `--csv` writes the raw counts.
- **`agent_usage.py` splits usage by model class and subscription pool.**
  `--by` now takes `class` (fable, opus, sonnet, haiku, other; mythos counts
  as fable) and `pool` (`fable` or `non-fable`, the split subscription quota
  uses). When each row falls in one pool (grouping includes model, class or
  pool), a new `pool%` column gives the row's share of its pool's cost:
  a Fable row against all Fable, an Opus row against everything but Fable.
  `share` is still the share of the total. `--classes` adds a summary after
  the main table: cost by class, then by pool.
- **`freeform` workers launch their own explorers.** `worker` and
  `worker-high` now carry the explorer rules and the `ccc` launch
  instructions, so a worker hands a code question to `ccc run explorer`
  instead of reading everything itself. Reports go beside the worker's own
  output as `exploration-<task>-<N>.md`. The lead is told it need not explore
  ahead of a worker. Re-run `agentgen deploy` to get it.
- **Every agent quotes instead of paraphrasing.** Every agent definition,
  in every variant, now carries a short rule, **Quote, never paraphrase**:
  when an agent's writing carries what the user or another agent said, it
  carries their exact words, marked as theirs. Summaries are still allowed
  where they are shorter than the original and plainly the writer's own
  account, and a quotation that refers to something outside itself comes
  with the context its reader needs. The triage clerk now quotes your
  retriage notes instead of paraphrasing them. Re-run `agentgen deploy` to
  get it; a session started before that keeps its old definition.
- **New variant: `freeform`.** A lead that chooses its own workflow for
  any goal, software or not, with a menu of subagents: two general workers
  (`worker` on Opus, `worker-high` on Fable), the `explorer`, the
  `contrarian` (now able to review any document, not only a triage sketch)
  and a standalone `code-reviewer`. `ccc-use freeform`, then `ccc launch
  lead --cwd <dir>`. Re-run `agentgen deploy` to get it.
  - The two workers run with every tool on Claude: every built-in tool,
    web access and in-session subagents included, and every MCP server
    Claude Code loads for the spawn: the account ccc picks for it and the
    `.mcp.json` of its `--cwd`, not the lead's session. Remove unwanted
    servers from every profile a worker may run under. On Codex they are held
    to the `workspace-write` sandbox.
  - For people who build their own variants: `toolsets: unrestricted` in
    place of a list opts a role out of a tool list (README, **Tool sets**).
    Beside `tools` it is an error, and a catalogue set may not be named
    `unrestricted`.
- **The spike experimenter keeps its own context small.** In
  `project-burndown` and `project-burndown-auto`, the experimenter's
  definition now tells it to hand the reading, building and running of a
  spike to its subagents and to take back only short results, so its own
  context stays small over a long spike. Re-run `agentgen deploy`.
  - Raw output of a spike's runs is kept in a temporary directory
    (`mktemp -d`) outside the repositories and the cycle dir, and removed
    before the report. The experimenter now writes in one place beyond the
    scope and the cycle dir; nothing new is committed to the sidecar.
  - Only one subagent works in a given working tree at a time; work in
    separate trees or repositories may still run in parallel.
  - Subagents run more often, so the caution of
    `experimenter-subagent-mcp-reach` in `TODO.md` applies more often.
- **The spike experimenter directs its own subagents.** In
  `project-burndown` and `project-burndown-auto`, the experimenter (the
  role that carries out a spike) now hands exploration and implementation
  to its harness's built-in subagents instead of `ccc run explorer`, so a
  larger spike no longer runs in one ever-growing context. Re-run
  `agentgen deploy`; a spike session started before that keeps its old
  tool list on `ccc resume`.
  - On Claude it gains the `Agent`, `SendMessage` and `ListAgents` tools (a
    new `subagents` tool set no other role holds); `SendMessage` can also
    reach other Claude sessions. Its definition hints Opus for subagents, Sonnet
    only for simple, mechanical changes; change the hint in the variant's
    `[vars.experimenter_subagent_models.<harness>]` table (`default`,
    optional `mechanical`), or drop the table to drop it.
  - These subagents do not appear in `ccc status`, run on the
    experimenter's account, and should not be assumed held to its tool
    list. On Claude they likely reach every MCP server connected to the
    session the driver runs in, so run a spike from a session with those
    disconnected (see `experimenter-subagent-mcp-reach` in `TODO.md`).
  - After a spike, including one ended by `skip` or `stop`, the driver
    stops on any worktree, or any branch outside the spike's namespace,
    that the spike made or moved, and lists them for you to remove. It
    keeps a `spike-before-c<C>-<basename>.txt` snapshot per repository in
    the project dir to compare against.
  - A spike's cycle dir no longer holds `exploration-<N>.md` files.
- **The project digest moves off Fable and stops planning.** In
  `project-burndown` and `project-burndown-auto` the state document is
  written by a new role, `cycle-digester`, on Opus, instead of the
  Fable-pinned project forester; re-run `agentgen deploy`. A preference
  file that pins `[agents.project-forester]` no longer covers the digest;
  pin `[agents.cycle-digester]` for it. The state is now a record: it
  loses **Remaining** and gains **Owed** (the `owed to the tree` lines) and
  **Declined**. The roadmap moves into each plan, whose **Remaining**
  replaces **Next, probably**. A project in flight resumes unchanged: its
  next plan reads the roadmap from the old state.
- **The pin step no longer loops when the restoration needs no commit.**
  At the ship gate, the worker's `pinned` now ends the pin step for its
  pair whether or not the dependent's HEAD moved; it commits whatever part
  of the restoration the dependent's HEAD does not already hold, and logs
  the pin either way. Before, a
  `pinned` with nothing to commit went to triage, and a `resume` relaunched
  the same step forever. A cycle caught in that loop: stop it, redeploy,
  resume the orchestrator's session (ccc reads the definition again on a
  resume) and tell it to relaunch the pin step for the pair — its `pinned`
  clears the pair.
- **Comment-sweep commits and the last review fixes stop reading as
  unreviewed drift.** The reviewers, the pre-pass and the round-close
  scanner are told that a comment-sweep commit, unlogged and outside the
  design, is the workflow as designed. The judge is told it is the only
  code review the commits after the last reviewer wave get, and its verdict
  now lists every commit it reviewed, per repository, under
  **Unreviewed-commit review**; the scanner reads that section as those
  commits' review.
- **`-auto` runs stop for you far less.** Every `-auto` variant gains a
  `user-proxy` role that stands at a stop an agent raised before it reaches
  you. In the review chain a forester escalation, in any mode, goes to it
  first; when it answers, the forester gate runs again with the answer,
  and a second escalation from that gate before it clears stops for you,
  however many rounds of notes come between. In
  `project-burndown-auto` the driver's own agent stops — plan, plan
  review, judge, spike, digest and publisher — go to it, up to
  `user_proxy_stops_per_cycle` (3) per cycle. Stops the workflow raises
  from its own checks (a HEAD or ref check, a rejected push, a pin stop,
  setup, a launch that could not be recovered) still stop for you.
  - Each answer is one file, `stop-answer-k<K>.md` in a cycle's working
    dir or `stop-answer-c<C>-<n>.md` in a project dir, saying what it
    ruled and what undoing it would cost. A cycle's closing stop lists
    them; the project driver's end lists every `stop answered` and `stop
    passed up` line of its record and every cycle's `stop-answer-k*.md`.
  - Say `attended` at any stop to have later subagent questions stop for
    you at once, `afk` to put the user proxy back. A launch by path can
    carry `attended` directly after the `request.md` path; a project
    takes `attended` as a launch option. The default is unattended.
  - The foresters, the plan reviewer and the judge's plan phase share one
    rule for what a proxy may rule in your place: anything a later cycle
    can undo. The forester no longer escalates on cost or on doubt about
    what you want, the project forester records its rulings under a new
    **Rulings** section of each plan instead of filing tracker entries
    that ask you to confirm them, and "the owner was not asked" is no
    longer a plan-review finding.
  - The project driver record gains `attended:` lines and `cycle <C> stop
    answered:` / `stop passed up:` lines. A project in flight resumes
    unchanged: a record with no `attended:` line is unattended, and the
    per-cycle count starts at 0.
  - Preference files may pin `[agents.user-proxy]`.
- **Fable pins move to Claude Fable 5.2, Sonnet pins to Sonnet 5.5.** Each
  role the variants pinned to `claude-fable-5-1[1M]` (the designers,
  foresters and forester commentators, the triage sketcher, contrarian and
  site remover, the project forester and plan reviewer) now runs
  `claude-fable-5-2[1M]`, and the prepass reviewers pinned to
  `claude-sonnet-5` now run `claude-sonnet-5-5`. Preference files under
  `<ccc-dir>/prefs/` carry their own pins; update them and re-run
  `agentgen deploy`.
- **`project-burndown` and `-auto` can span several repositories.** Name
  them at launch with a scope phrase — `in scope: <path> <path>` — and the
  launch repository is the primary, each path a sibling. Setup checks every
  repository as it checked the one; each cycle's orchestrator gets the
  scope, branches every repository at `<p>/<cycle>`, and squashes the ones
  the design changes; the project keeps one stack per repository and
  publishes each with its own publisher launch. You can widen the scope at
  a stop between cycles or inside a build, and drop a repository between
  cycles unless it already holds stack or spike branches. Every driver
  stop shows a `scope:` line.
  - The driver record gains a `scope:` header line and `scope added:` /
    `scope dropped:` lines; per-repository values (`base branch`, `start
    head`, and `head`, `branch`, `stack`, `branches`, `leftover` on cycle
    lines) are written `<basename>=<value>;…`. Publish records live in
    one directory per repository, `publish/<basename>/c<C>.md` in the
    project dir, and their record lines carry the basename. Two
    repositories with the same basename cannot share a project, and setup
    refuses a repository path, basename, base branch or prefix holding one
    of the record's delimiters (`,`, `;`, `=`, or whitespace in an added
    path).
  - A project in flight resumes unchanged: a record with no `scope:` line
    is a scope of one, and its unqualified values and the `publish-*.md`
    records directly in its project dir are the primary's.
  - Codex subagents need the siblings writable: list them under
    `[sandbox_workspace_write] writable_roots`, or pass `--add-dir` through
    ccc's `[codex] extra_args`.
- **Under a branch prefix, every plain review chain branches every
  repository in scope, and removes the branch where nothing shipped.**
  `branch prefix: <p>` used to create `<p>/<request slug>` in the primary
  only, leaving a sibling added by `in scope:` on whatever branch it had
  checked out. Now the cycle branch is created in every repository of the
  scope, at setup or when the repository joins. A repository the cycle
  ships nothing to — unchanged at the cycle's end, or dropped with no
  commits — gets its empty cycle branch deleted (`git branch -d`, which
  refuses anything that holds a commit) and its launch branch checked out
  again. A single-repository chain sees the difference only when its cycle
  ships nothing: the empty `<p>/<request slug>` branch no longer stays
  behind. Without a branch prefix nothing changes.
- **A repository in scope that a cycle does not change stays in scope
  through the ship gate.** A change request at the ship gate can now send
  work to it without the cycle asking you to bring it into scope again;
  under a branch prefix its empty cycle branch is deleted at the cycle's
  end instead of on entering the ship gate. The forester and the
  forester-commentator now receive the scope on every launch, so the
  forester no longer takes a multi-repository cycle for a scope of one.
  Nothing to do on upgrade.

- **`project-burndown-auto` reviews every plan before the cycle runs.** A
  new role, the `plan-reviewer`, reads the project forester's plan and
  `request.md` against your own words — `project.md`, the spec, your notes
  on earlier plans — and asks one thing: is the forester a faithful proxy?
  Does the request do what you asked, contradict your priorities or drift
  from them, and move the project toward the goal? With findings, a fresh
  project forester answers them (a new **respond** mode, editing the plan
  and the request in place) and the `judge` rules, with one rework round.
  A judge or responder escalation stops the driver like a plan escalation:
  your words replan, `skip` runs the plan as it stands. The plain
  `project-burndown` is unchanged: you already read every plan at its
  cycle gate.
  - The `plan-reviewer` is pinned like the project forester:
    `claude-fable-5-2[1M]`, `gpt-6-astra` on Codex.
  - The driver record gains two line kinds, `cycle <C> plan written: …`
    and `cycle <C> plan review escalated: …`; the review's documents live
    in the project dir as `notes-plan-review-c<C>-g<G>.md`,
    `dispositions-plan-c<C>-g<G>-a<A>.md` and
    `judge-verdict-plan-c<C>-g<G>-a<A>.md`.
  - A project started on an earlier build resumes unchanged: its record's
    `planned` lines are read as before. A project with a plan in flight
    should finish or close that plan before you regenerate; a resumed
    driver routes the old `plan` line to a replan, as it already does.
- **Every agent that can run commands can now stop what it starts.** Until
  now an agent could launch a background process (a server, a watcher, a
  benchmark) with no tool to watch it or kill it; the experimenter was the
  clearest case. Roles now pick named tool sets — `toolsets: [write, run]`
  in their frontmatter — from a new catalogue, `templates/toolsets.toml`,
  instead of listing tools one by one. A set bundles everything its
  capability needs: `run` always brings `TaskStop` and `Monitor` (stop and
  watch a background task) with `Bash`, plus language-server symbol lookup;
  `edit` brings notebook editing with file editing. A set of harmless tools
  is granted to every role, and every Claude Code tool no set grants is
  listed in the catalogue with the reason it is withheld, so a tool added
  by a later Claude Code release gets a deliberate decision rather than an
  accidental one (an opt-in test, `AGENTGEN_PROBE_CLAUDE=1`, checks the
  catalogue against the installed Claude Code).
  - `Grep` and `Glob` leave every list: Claude Code silently drops both
    whenever `Bash` is listed, so no agent ever received them.
  - The experimenter starts a long-running process as a background task,
    or a detached one under a name, and stops each before it writes its
    report.
  - If you keep your own templates root, nothing changes unless you add a
    `templates/toolsets.toml`; without one, `tools:` lists pass through as
    before.
  - Sessions started before you regenerate keep their old tool list on
    `ccc resume`; finish or restart a running cycle to give its agents
    `TaskStop`.
- **Foresters no longer leave anything in a working-dir document for later.**
  Nothing is left for "the next planning stop", "the roadmap" or "the
  user's decision": a deferral gets a tracker entry the cycle files, or an
  escalation, and a forester's ruling is written as its own, never as
  yours. The project-burndown state loses its **For the user** section. A
  need a cycle left with no record in the tree, or a question only you can
  answer, is carried in the state as `owed to the tree` and filed as a
  tracker entry by the next build, where you rule on it in `todo-triage`;
  the driver's closing stop lists tracker entries still owed when the
  project ends first. A project started on an earlier build carries on:
  its old states read as before, and any **For the user** backlog is filed
  by the next build.
- **New variants `project-burndown` and `project-burndown-auto`** carry a
  goal or a spec too large for one cycle through as many cycles as it
  takes. A planning agent, the project forester, scopes each cycle — a
  build through the embedded `review-chain[-auto]`, or a spike that answers
  one question on throwaway branches — and digests it into a rolling state
  document the next plan orients on. Each build cycle ships one squashed
  commit on its own branch, created on top of the last cycle's, so the
  project grows one branch per cycle under a branch prefix. With `publish:
  push` or `publish: prs` that stack of branches is pushed after every
  shipped build, never forced, and PRs are opened through the forgejo MCP
  tools or `gh`; the embedded chain itself never pushes, `-auto` included.
  Nothing is merged. A project started on an earlier build of these
  variants, whose cycles ran the stacked chain with several PR branches
  each, carries on on top of its existing branches; close or finish an
  open cycle before regenerating the agents.
- **The report no longer costs a forester launch.** The forester's `report` mode is
  gone: the end-of-cycle report is now the closing **Report** section of
  the last ship ruling or brief (`forester-ship-k<K>.md`), written at the
  ship gate rather than by a second launch after the squash, and no
  `forester-report-<K>.md` is written any more. The cycle's closing stop
  and the orchestrator's `out=` name that ship document. A stopped cycle
  writes no report: its escalation stands alone, and the forester log
  holds the rulings made in the user's name. The project forester and the
  burndown's triage forester read the ship document instead — and, for a
  stopped cycle, the escalation and the forester log; a burndown attempt
  closed before the upgrade is read from its design and forester log.
- **The review chains take an optional branch prefix.** Launch a chain
  with `branch prefix: <p>` beside the `request.md` path and every branch
  the cycle creates is named under `<p>/`. For `review-chain-stack` and
  `review-chain-stack-auto` that is the work branch and each PR branch.
  The plain chains (`review-chain`, `-auto`, `-lite`, `-planner*`,
  `-split*`) now take the same words and create one branch,
  `<p>/<request slug>`, in the primary repository at setup; the cycle's
  squash lands on it, and the branch checked out at launch is left alone.
  The orchestrator stops at setup when the prefix cannot head a branch
  name, or when a branch named `<p>` or any leading part of it exists. The
  plain chains now also stop at setup when a rebase or `git am` is in
  progress in the primary, with or without the words, and so does each
  attempt of `todo-burndown` and `todo-burndown-auto`, which run the plain
  chain; without the words nothing else changes, and the follow-up
  variants take no prefix.
- **The TODO workflows now read allthechanges-style trackers.**
  [allthechanges](https://github.com/rnortman/allthechanges) keeps TODO
  entries one per file in a `todo.d/` (or `.todo.d/`) directory and, from
  0.3.0, gathers them into `TODO.md` as `` ## `<slug>` `` entries — the
  layout `todo-triage` always read. `todo-triage` now reads the fragment
  files, and triage rulings survive a gather. A `## Open` section or a
  `### ` heading in `TODO.md` is now a lint error naming the line, and
  every command but `lint` refuses a file with a `## Open` section.
  allthechanges is a soft
  dependency: it is needed on `PATH` only in a repository that has such a
  directory, where every command otherwise fails naming
  `cargo install allthechanges`.
- `prune --write` also deletes fragment files, and ends with a `changed:`
  line (JSON: `paths`) naming the files to stage; the triage orchestrator
  stages them.
- `attempt-close` now refuses while lint reports errors, and its second line
  reads `still listed: <slug> (<path>), …`. Burndown then stops with the
  attempt open and offers `retry` once the tracker is fixed.
- Smaller fixes: a `## ` line inside a fenced code block is no longer taken
  as an entry heading, and an unclosed fence is a lint error. Lint issues
  and rows in JSON output carry `path`, and a `TODO(slug)` with no matching
  entry is reported at its own file and line.
- **"Ship" from the forester now means there is nothing left for you to
  do.** The forester no longer approves a ship with a caveat: anything you
  must know or do is in the tree (code, or a `TODO.md` entry), in the
  closing stop's own lines, or it stops the cycle as an escalation that
  opens with the decision you are asked to make and what happens if the
  squash ships as it is. A design section, a log entry or a forester ruling
  no longer counts as a record of something owed.
- **The forester's end-of-cycle report is shorter and has no
  recommendation or next-step section.** It states what shipped, what was
  asked and built, the rulings made in your name, and the `TODO.md` entries
  and follow-ups the cycle left — each restating something recorded
  elsewhere — in plain words.
- **One fewer forester launch per cycle.** The forester's scan gate is no
  longer held on the final round; the ship gate reads that round's scan
  report.

## 0.2.0 — 2026-10-22

- **A cycle can change several repositories, and only the ones you bring
  into scope.** Name extra repositories with `in scope:`, `also in scope:`
  or `scope:` and a path, at launch or at any stop; `drop from scope:
  <path>` removes one. No agent writes, commits or files a TODO outside the
  scope; a change needed in another repository you own is never worked
  around but brought to you with a paste-ready `TODO.md` entry, and you
  choose to bring the repository in, file the entry, or stop. Designs carry
  a **Scope** section naming each repository's changes and, where one pins
  another, either a local override developed in this cycle or a follow-up
  cycle the closing stop names. The ship gate squashes each repository in
  pin order and stops after a pinned dependency for you to ship it and give
  its reference; the implementer then repoints the pin and the dependent
  ships. Codex subagents need `writable_roots` (or `--add-dir`) covering
  the repositories you may bring in; see **Operator configuration** in the
  README. The stack chains stay single-repository.
- **The forester no longer passes a gate by writing a concern into its
  report.** Anything you must know or do before a cycle ships has to reach
  you as notes or an escalation; at the ship gate the forester now reads the
  implementation log and holds the gate on any workaround, dropped item or
  cross-repository need with no other record. Its report names any item it
  let through with only the report as its record.
- **Burndown stops when a unit ships with its entries still in `TODO.md`,
  and offers a follow-up.** `todo-triage attempt-close` now prints a
  second line, `still in TODO.md: …`, naming the unit's entries that
  remain, records them on the attempt as `remaining`, and lists them in the
  session summary; `--dry-run` prints what it would record and changes
  nothing. The burndown driver no longer excludes an `incomplete` unit
  silently: it stops with the tool's output and takes `retry`, `skip` or
  `stop`. `retry` has the triage forester select a follow-up on the
  remaining entries; the forester reads the prior attempt's report and
  design, and asks the new cycle for the remainder only, or escalates when
  the remainder is work a cycle cannot do, such as a change in another
  repository. At every gate it relays the driver also shows the dry-run
  close, so a ship gate that would leave entries behind says so before you
  approve the squash.
- **Agents now treat the request as fallible input and push back on it.**
  Every request file says who wrote it on its first line: requests written
  by the burndown selector say so in a new uniform wording, a request you
  give in chat is transcribed under a line marking it as your own words, and
  a file you place by hand carries no line. Every agent that reads workflow
  documents is told to weigh each one by its author, to attribute an
  agent's text to that agent rather than to you, and to write down where it
  disagrees — even with your own words. The designer now opens every design
  with a **Request assessment**: who wrote the request, which of its
  premises hold, and what it asks that the cycle cannot ship or the project
  should not build. It drops or replaces such an ask with the reason, or
  puts it to you as a **No default** question; when no honest design exists
  (a false premise, an impossible ask, a harmful one) it stops on that
  question instead of inventing a design. The design reviewer checks the
  assessment, and the forester rules on what it dropped.
- **The request file is now `request.md`, not `user-request.md`.** Launch
  a cycle with `… request.md`; `todo-triage attempt` writes `request.md`.
  An orchestrator launched with only a path to a file of any other name
  stops at setup with one line naming the required name. **Cycles in
  flight across this upgrade** (every `review-chain*` cycle paused at a
  gate or stop, and every ADR dir `todo-triage summary` lists under Open
  attempts) run the new orchestrator text when resumed. Before resuming or
  relaunching one: if its artifact repo has no freeze commit for
  `user-request.md` yet, rename the file to `request.md`; if it is already
  frozen, leave it alone, since a rename would read as a change to the
  frozen set. A frozen burndown attempt whose session cannot be resumed
  cannot be relaunched under the old name; close it with `skip` and let a
  later burndown select the unit again.
- Agents that write and judge requests and designs are now told what a
  cycle ships — one squashed commit, or one commit per PR in a stack
  workflow — and burndown selections no longer ask for commit counts or
  layouts.
- **`review-chain-split-auto` now pins its coder to Codex and its
  supervisor to Claude**, as `review-chain-split` always has and as the
  variant's description said. Before, both roles could run on either
  harness. If you run `review-chain-split-auto` with only one CLI, those two
  roles now refuse the other harness: you need both `claude` and `codex`,
  as for `review-chain-split`. Settings in your preference files that route
  `coder` to Claude or `coder-supervisor` to Codex are now ccc errors.
- **The README now starts with what you need and a quick start.** It opens
  with the requirements (ccc, the `claude`/`codex` CLIs, uv, Bash, and which
  variants need which CLI), then numbered steps from clone to a first
  `ccc launch orchestrator`: the preference file, `agentgen deploy`,
  `ccc-use`, where your project keeps cycle artifacts (the ADR directory),
  and the `BASH_MAX_TIMEOUT_MS` setting. A table of all fourteen variants
  follows; the maintainer material moved under **Development**.
- **Entries you ruled yourself can be sent back for re-triage.**
  `todo-triage retriage <slug> --note …` now works on a ruling made with
  `override` (it used to refuse, and the only way back was another
  `override`); the `triage-orchestrator` runs it for the entries you name
  when you launch it, with your message as the note, and takes them first. A named entry
  already sent back is skipped with a one-line notice; one whose ruling
  still awaits your approval is shown to you and the session stops until
  you approve it or send it back.
- **New `review-chain-stack-followup` and `review-chain-stack-followup-auto`
  workflows answer review comments on a stack of open PRs.** Point one at
  the working dir of the cycle that last shipped the PRs, a stack cycle or
  an earlier follow-up. It reads every PR's review threads from Forgejo, designs an answer to each together with
  the code changes they call for, and posts the answers on the PRs. The
  changes land in the PRs they belong to, or in new PRs on top. Nothing is
  pushed unless you say `force-push the stack`, which force-pushes every
  branch with a lease and opens the new PRs; "open the PRs" opens them
  without pushing. The `-auto` variant posts the answers and publishes the
  stack on the forester's approval. Comments posted after you tell the
  workflow to proceed wait for the next cycle. The PRs need not live on
  `origin`: name the remote in the request (or when launching) and the
  workflow reads and publishes there; a follow-up of a follow-up keeps the
  previous cycle's remote. Requires the forgejo MCP server in the Claude
  account the workflow runs under.
- **A stack follow-up can rebuild its stack on a new base and drop PRs.**
  Name a local branch when launching ("onto `<branch>`") and every PR is
  rebuilt on top of it, each reviewed again, keeping its existing branch. A PR
  the design drops is closed on Forgejo at publish, and the remaining PRs'
  base branches are updated to match; PR titles and descriptions are never
  edited. To remove a PR without moving the stack, name a branch at the
  stack's current base. A follow-up that names no base moves and drops
  nothing, but its publish now also fixes any PR whose base on Forgejo is not
  the PR below it in the stack.
- **New `review-chain-stack` and `review-chain-stack-auto` workflows ship a
  stack of reviewable PRs instead of one squashed commit.** The design
  splits the work into PRs of about 1,000 added lines (2,000 at most; both
  configurable), each with its branch name and title. Each PR is built and
  deep-reviewed on its own, then becomes one commit on its own branch,
  stacked on the previous PR's, with a commit message you can use as the
  PR's title and description and its own changelog line. A defect found
  later in an earlier PR is fixed in that PR, so every PR reads as if it was
  right the first time. Nothing is pushed: you post the branches when the
  cycle ends. The workflow's documents must live in a separate repository
  from your code; it refuses to start otherwise.
- **Stack workflows no longer build on the branch you launched them from.**
  `review-chain-stack` and `review-chain-stack-auto` used to move whatever
  branch was checked out — `main` included — to the top of the stack. They
  now create their own `<request>-stack-work` branch at the start and leave
  yours where it was. If a branch of that name is left over from an earlier
  run, the workflow stops before starting; delete it and relaunch. The work
  branch is left in place at the end; delete it once the stack is pushed.
- **Stack workflows recover from a late design change without stopping, and
  write PR descriptions for people.** In `review-chain-stack` and
  `review-chain-stack-auto`, a design change made after a PR's review but
  before it is committed now goes back into that PR: it is built, the new
  commits are reviewed, and then the PR is assembled. Before, the workflow
  tried to assemble a PR that was missing part of its spec, refused, and
  stopped for you. Each PR's commit message is now a title and one or two
  paragraphs saying what it does and why, with no review guide, deviation
  list or TODO catalogue. The designer also runs each PR's done commands
  before writing them, so a broken build shows up at the design gate
  instead of partway through implementation.
- **The forester's answers to open questions now reach the design.** In
  `review-chain-auto`, `review-chain-split-auto`,
  `review-chain-planner-auto` and `todo-burndown-auto`, the forester's
  answers to a design's open questions used to stay in its ruling, which no
  other agent reads, so the design froze with the questions still open.
  Now the designer states a default for each open question and writes the
  design against it; the forester's approval means the defaults stand, and
  any other answer sends the design back to the designer, who writes it in,
  before the freeze. A question with no default is answered that way or
  escalated to you. In every workflow, designers now give each open
  question a default (or say why none is defensible), and your own answers
  at a design gate are written into the design rather than left as
  questions.
- **The plain-language (ELI5) rendering is made only when someone will
  read it.** In `review-chain-auto`, `review-chain-split-auto`,
  `review-chain-planner-auto` and `todo-burndown-auto`, where the forester
  approves the design, the orchestrator no longer renders the design before
  every forester design gate. Instead you can ask for a rendering at any
  stop — a gate, an escalation, the end of the cycle or afterwards — and
  get one document covering the design and every delta. Under
  `todo-burndown-auto` the stops you see are a unit's gates and
  escalations (a shipped unit closes without stopping): at a gate, ask in
  your answer; at an escalation, ask with `resume: <request>`. In the other
  chains with a forester, a Claude orchestrator now launches the rendering
  and the forester's brief together, so the design gate stops sooner; a
  Codex orchestrator runs them one after the other, as before.
- **Deleting a TODO entry now removes its code comments too.** In the
  `todo-triage` workflow, pruning entries ruled `delete` used to leave
  their `TODO(slug)` comments behind in the code. Now a new
  `site-remover` agent removes those comments first, rewriting any part
  that still describes the code; `todo-triage prune --write` refuses to
  touch `TODO.md` while any of them remain; and the comment edits and the
  `TODO.md` change go into one commit, made only when you say so.
  Comments left behind by earlier prunes are found and removed the same
  way.
- **Blocked TODO entries no longer need re-triage once unblocked.** In the
  `todo-triage` workflow, a `blocked` ruling (an entry waiting on another
  entry) can now carry a priority, P1–P4. When every entry it waits on has
  left `TODO.md`, it is ready for burndown at that priority straight away,
  instead of going stale and back through triage. Without a priority,
  nothing changes. A ruling with a priority must name only other `TODO.md`
  entries as its blockers, not free-text dependencies.
- **Burndown can now do a blocked entry in the same cycle as the entry
  it waits on.** In `todo-burndown`, the forester (the agent that picks
  what to work on next) now sees, beneath each ready entry, the `blocked`
  entries with a priority that would become ready once it is done — up to
  two levels deep — in a new last column of `todo-triage ready` and an
  `unlocks` field in its JSON. The forester is encouraged to take such a
  chain, or other entries that share code, as one cycle, and `todo-triage
  attempt` accepts any selection whose every blocker is either already
  resolved or part of the selection. When it rejects one, it now names the
  blockers that are missing.
- If a blocker is deleted rather than done, the waiting entry still comes
  back for re-triage, but only once the delete has been approved. A delete
  still awaiting approval no longer triggers it. This applies to all
  `blocked` rulings.
- `todo-triage ready` now shows each entry's blockers, and `todo-triage
  summary` has a new "Unblocked" section.
- `todo-triage prune` (without `--write`) now exits 3 when there is
  nothing to prune, like `next`, `ready` and `inbox`.
- `todo-triage show` prints a `ruling document:` line naming the
  document of the ruling that stands, or `(ruled by the user)` when you
  ruled it with `todo-triage override`.
- **`ccc-use` states the problem when `CCC_CONFIG` points into the
  generated configs.** The warning now says the file is under the configs
  directory, which holds agents configs rather than site config, and still
  tells you to `unset CCC_CONFIG`.
- **`make setup-hooks`** points a fresh clone at the repository's
  pre-commit hook and says if `brenn-scrub` or `gitleaks` is missing.

## 0.1.0 — 2026-10-13

Initial public release.
