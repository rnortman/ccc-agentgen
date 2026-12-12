# ccc-agentgen

Ready-made agent workflows for [`ccc`](https://github.com/rnortman/ccc), the
CLI that runs an agent as a one-shot Claude Code or Codex subprocess: a
**review chain** that designs, implements and reviews a change on Claude Code
and/or Codex, and a **TODO triage and burndown** pair that rules on a
repository's `TODO.md` and works it down. Plus the generator that renders
them into ccc agent definitions.

There are many variations of several different workflows. Using `ccc`, workflows
can combine Claude and Codex agents. And they can run for a *verrrrry* long time
and get a lot done, autonomously if you like:

![The end of a todo-burndown run: 24 units shipped, closing 26 entries, over about 53 hours](docs/images/burndown-summary-anim.png)

Long workflows like that are made possible by both the workflow design and by
`ccc`, which can juggle multiple Claude subscription accounts, switching between
them as they run out of usage.

The key workflow design insight for long workflows is this: *the orchestrator
should have no idea what you're building.* In these workflows, the orchestrator
just manages the workflow. It doesn't design, or decompose tasks, or make
decisions. It keeps the workflow moving. Sugagents communicate by writing
documents and reading documents. The orchestrator never reads any of it. That
keeps its context window clean and focused on orchestration.

`freeform` is the deliberate exception: a lead that knows what is being done,
chooses its own workflow and reads what its subagents write, for work that
does not fit a design → implement → review → ship chain or is not software
at all ([Freeform](#freeform)).

The todo burndown workflow takes this to another level: It has an orchestrator
orchestrating orchestrators. The top-level orchestrator just launches
sub-orchestrators for different units; that way a single top-level orchestrator
can run for **53 hours** without ever filling up its context window and without
ever compacting. If you need even longer workflows, you can hand off between
sessions.

`templates/` and `variants/` are the product; `src/agentgen/` is the tool that
assembles them. You can use the workflows as they are (they are customizable),
or just take `agentgen` as a tool and build your own workflows.

I frequently update my workflows. There is no stability here; fork it or pin a
specific version if you want stability.

## Requirements

- **`ccc`** on `PATH`: `cargo install --locked ccc-harness`, or `cargo install
  --locked --git https://github.com/rnortman/ccc`. See ccc's
  [Install](https://github.com/rnortman/ccc#install) section for what that
  needs. The definitions use the `cache_ttl` frontmatter key
  ([Prompt-cache TTL](#prompt-cache-ttl)), which needs a ccc newer than
  0.6.2: a ccc without it refuses every definition that carries the key.
  Every unrestricted role — the `freeform` lead and workers, the
  `project-burndown*` spike workers, the designer's `worker` in every review
  chain but `review-chain-lite` and in `todo-burndown*` — carries the
  `disallowed_tools` key
  ([Tool sets](#tool-sets)), which needs ccc 0.14.0 or newer: an older ccc
  refuses those definitions.
- **`claude` and/or `codex`** CLIs on `PATH`, logged in (`CCC_CLAUDE_BIN` /
  `CCC_CODEX_BIN` override the lookup; ccc's
  [Install](https://github.com/rnortman/ccc#install)). Every role in every
  variant runs on either harness, except `coder` (Codex only) and
  `coder-supervisor` (Claude only) in the `review-chain-split*` variants,
  `pr-liaison` (Claude only) in the `review-chain-stack-followup*` variants,
  and `worker-haiku` (Claude only), `worker-sonnet` (Claude only),
  `worker-opus` (Claude only) and `worker-fable` (Claude only) in the
  `freeform*` variants, and `worker-haiku` (Claude only), `worker-sonnet`
  (Claude only) and `worker-opus` (Claude only) in the `project-burndown*`
  variants. So:
  - **With Claude alone** you can run every variant except
    `review-chain-split`, `review-chain-split-auto`.
  - **With Codex alone** you can run every variant except
    `review-chain-split`, `review-chain-split-auto`,
    `review-chain-stack-followup`, `review-chain-stack-followup-auto`.
    `freeform` runs too, but ccc refuses (exit 2) a launch of any of its
    four Claude-pinned workers. `project-burndown*` run too, but ccc refuses
    (exit 2) a launch of their three Claude-pinned workers; a spike's
    experimenter then picks another worker.
- **[`uv`](https://docs.astral.sh/uv/)**: every command below is `uv run …`.
  uv fetches its own Python 3.12 (`.python-version`, `python-preference =
  "only-managed"`), so no system Python is needed. Where uv's configuration
  sets `python-downloads = "manual"` — distribution-packaged uv may, as
  Fedora's does in `/etc/uv/uv.toml` — install that Python once:

  ```
  uv python install 3.12
  ```
- **Bash with GNU findutils** for the `ccc-use` switcher (`shell/ccc-env.sh`
  uses `mapfile`, `[[ -v ]]`, `complete` and `find -printf`): Linux, or macOS
  with Homebrew `bash` and `findutils`. In another shell, set
  `CCC_AGENTS_CONFIG` by hand to a file under `<ccc-dir>/configs/`.
- **For `todo-triage` in a repository that keeps `todo.d/` fragments
  only:** [allthechanges](https://github.com/rnortman/allthechanges) on
  `PATH` (`cargo install allthechanges`). A repository without a `todo.d/`
  or `.todo.d/` never runs it; in one with, every `todo-triage` command
  fails with that install command until it is there.
- **For `review-chain-stack-followup*` only:** the forgejo MCP server,
  [`brenn-forgejo-mcp`](https://github.com/rnortman/brenn-forgejo-mcp),
  configured in Claude Code under the server name `forgejo` (the liaison
  calls its tools as `mcp__forgejo__forgejo_*`).
- **For `project-burndown*` with `publish: prs` only, and optional there:**
  on a GitHub remote, [`gh`](https://cli.github.com/) on `PATH` and logged
  in; on a Forgejo remote, the same forgejo MCP server, which the publisher
  reaches only on Claude. With neither, the branches are pushed and no PR is
  opened.

## Quick start

From nothing to a review-chain cycle on your own project. The TODO workflows
have their own quick start in [TODO triage and burndown](#todo-triage-and-burndown).

1. **Clone.**

   ```
   git clone https://github.com/rnortman/ccc-agentgen && cd ccc-agentgen
   ```

2. **Know `<ccc-dir>`.** It is ccc's configuration directory:
   `$XDG_CONFIG_HOME/ccc` when `XDG_CONFIG_HOME` is set, else
   `~/.config/ccc`. The rest of this README writes `<ccc-dir>` for it.

3. **Write a preference file**, `<ccc-dir>/prefs/default.toml`. A complete
   minimal one:

   ```toml
   default_harness = "claude"   # or "codex"; the harness a role gets when nothing pins it

   [agents.explorer]            # optional per-role overrides, ccc's [agents.<type>] shape
   effort = "low"
   ```

   An empty file is valid too. A preference file holds `default_harness` and
   `[agents.<type>]` tables (`harness`, `model`, `effort`, `cache_ttl`,
   `codex_model`, `codex_effort`, and `"*"` as a wildcard type; ccc's
   [Configuration](https://github.com/rnortman/ccc#configuration) section)
   and nothing else. `deploy` refuses `agents_dir` (it writes that line
   itself), any site key (`[claude]`, `[codex]`, `[mqtt]`, `[process]`,
   `[launch]`, which belong in ccc's `<ccc-dir>/config.toml`, as the error
   says), and any unknown top-level key. Several files make several
   selectable preference sets; the file stem is the `[prefs]` argument to `ccc-use` below — with
   one file it can be omitted, with more than one it must be named. If you
   already have a `<ccc-dir>/agents.toml`, copy it to
   `<ccc-dir>/prefs/default.toml` and delete its `agents_dir` line.

4. **Deploy.** From the clone root:

   ```
   uv run agentgen deploy
   ```

   (or `agentgen deploy --root <clone>` from anywhere, after `uv tool install
   .`). Every variant's definitions go to `<ccc-dir>/agents/<variant>/`, and
   one agents config per variant and preference file to
   `<ccc-dir>/configs/<variant>/<prefs>.toml`. It prints the `source …` line
   for the next step. Re-running `deploy` after a `git pull`
   is the upgrade path; variant directories under `<ccc-dir>/agents/` that no
   variant produces any more are reported and left for you to remove.

5. **Select a variant.** Add the printed `source <clone>/shell/ccc-env.sh` to
   `.bashrc`, open a new shell, and run:

   ```
   ccc-use review-chain
   ```

   `ccc-use` alone lists the variant/preference pairs and the current
   selection; `ccc-use off` returns to `<ccc-dir>/agents.toml`.

6. **Tell your project where cycle artifacts go.** A cycle writes its
   request, design, reviews and implementation log into one directory, the
   **working dir**. The orchestrator picks it "per the project's
   documentation standard if any", so give the project one: a paragraph in
   its `CLAUDE.md` or `AGENTS.md` naming an **ADR directory** convention —
   where each cycle's directory lives. Two layouts:

   - **Same-repo**: inside the project, committed with it. Not available to
     the stack chains (`review-chain-stack*`) or to a cycle with more than
     one repository in scope.

     > Workflow artifacts go under `docs/adr/YYYY/MM/DD-<slug>/` in this
     > repository, one directory per cycle.

   - **Sidecar**: a separate repository beside the project, which the
     orchestrator commits to itself.

     > All design docs and workflow artifacts go in the ADR sidecar repo
     > `../<project>-adr`. Each cycle creates a new directory there,
     > `YYYY/MM/DD-<slug>/`.

7. **Raise the Bash ceiling** in the shell you launch drivers from:

   ```
   export BASH_MAX_TIMEOUT_MS=86400000
   ```

   Under Claude Code the Bash tool's background ceiling is two hours unless
   `BASH_MAX_TIMEOUT_MS` raises it, and a ceiling hit kills the whole
   subtree. Export it in the environment the top-level driver is started
   from; every `ccc` and every harness child beneath it inherits it. Do not
   set it through a `--settings` in the ccc config's `[claude] extra_args`:
   that replaces the `Stop` hook ccc injects on interactive Claude launches.
   A launch that returns without a reply — `ccc` exiting non-zero, or the
   spawner's shell tool stopping it at its limit — is a **cut-off launch**,
   and the spawner resumes it itself (`ccc resume <id> "Continue."`) before
   anything reaches you: a failed one at most twice, a ceiling hit at most
   four times.

8. **Launch.** Know first what ccc's
   [Quick start](https://github.com/rnortman/ccc#quick-start) step 3 says:
   Claude subagents run with `--permission-mode bypassPermissions` unless
   ccc's site config says otherwise, so the cycle's agents edit, run commands
   and commit without prompting; and every Claude spawn marks its working
   directory trusted in the account's `.claude.json`, so `--cwd` is a
   statement that you trust that checkout's hooks and MCP servers. See
   [Operator configuration](#operator-configuration).

   ```
   ccc launch orchestrator --cwd <your project>
   ```

   and type the request in the session that opens; or write `request.md` in
   a fresh directory under your ADR directory first and name its path. The
   cycle then stops for you at the design gate (approve, or send notes), at
   the end of each implementation round, and at the ship gate, each a
   question you answer in chat. In an `-auto` variant the forester answers
   those stops instead and you come back to its ship ruling, which closes
   with the report; a forester escalation goes to a user proxy first, so
   an `-auto` run stops for you only on what a user proxy could not answer
   or on the workflow's own checks. See
   [Choosing a variant](#choosing-a-variant).

## Choosing a variant

Eighteen variants ship: eleven review chains, three TODO workflows, two
project workflows, one freeform workflow and the one-role cycle
retrospective.

| Variant | What it is | CLIs |
| --- | --- | --- |
| `review-chain` | The full chain, one `implementer` role | Claude or Codex |
| `review-chain-auto` | `review-chain` with the forester deciding the stops and a user proxy answering its escalations | Claude or Codex |
| `review-chain-lite` | A shorter chain on cheaper models | Claude or Codex |
| `review-chain-split` | Implementer split into planner, Claude supervisor, Codex coder | Claude and Codex |
| `review-chain-split-auto` | `review-chain-split` with the forester deciding | Claude and Codex |
| `review-chain-planner` | Planner plus a self-checking implementer | Claude or Codex |
| `review-chain-planner-auto` | `review-chain-planner` with the forester deciding | Claude or Codex |
| `review-chain-stack` | Ships a stack of PR-sized commits | Claude or Codex |
| `review-chain-stack-auto` | `review-chain-stack` with the forester deciding | Claude or Codex |
| `review-chain-stack-followup` | Answers review on an open stack and republishes it | Claude |
| `review-chain-stack-followup-auto` | `review-chain-stack-followup` with the forester deciding | Claude |
| `todo-triage` | Rules on every unruled `TODO.md` entry | Claude or Codex |
| `todo-burndown` | Works ruled entries down through `review-chain` | Claude or Codex |
| `todo-burndown-auto` | Works ruled entries down through `review-chain-auto` | Claude or Codex |
| `project-burndown` | Works a multi-cycle project into one stack of branches, one per cycle, through `review-chain` | Claude or Codex (three workers Claude only) |
| `project-burndown-auto` | `project-burndown` with the forester deciding, every pick reviewed before it runs and the user proxy at the architecture gate, through `review-chain-auto` | Claude or Codex (three workers Claude only) |
| `freeform` | A lead that chooses its own workflow, with workers, an explorer and reviewers; not only for software | Claude or Codex (four workers Claude only) |
| `cycle-retro` | One role, `cycle-retrospective`, launched by `scripts/cycle_retro.py` to judge a finished cycle's spend | Claude or Codex |

"Claude or Codex" means either CLI alone runs it; "Claude and Codex" means
it needs both. A parenthesis names optional roles that need one CLI.

`review-chain` is the full chain with one `implementer` role.
`review-chain-lite` drops the ELI5 rendering, the review pre-pass, the
comment rewriter, the round-close scan, the explorer, the designer's worker
and the forester family, and runs cheaper models. `review-chain-split` replaces the
implementer with `planner` (chooses the slice, writes a stand-alone plan),
`coder-supervisor` (Claude-only; runs the coder to a commit) and `coder`
(Codex-only; implements the plan). `review-chain-planner` keeps the planner
but drops the supervisor: the `implementer` lands each plan itself, sees the
design, checks its own work, and returns `replan` or `respawn` exactly as the
supervisor does. It keeps the `implementer` agent type so operator settings
for `coder` apply only to the split chain. The orchestrator renders the
planned loop on `"planner" in roles`, naming `coder-supervisor` or
`implementer` as the worker on `"coder" in roles`; without a planner it
renders the self-scoping implementer loop. `review-chain-auto`,
`review-chain-split-auto` and `review-chain-planner-auto` are those chains
with the forester deciding instead of advising. In them the plain-language
rendering is not produced at the design gate — the forester holds it — but
the user can ask for one at any stop, and gets `design-eli5-<K>.md` covering
the design and every delta.

Every chain but `review-chain-lite` reviews the design and each delta with
two reviewers and one responder. `big-picture-reviewer` (Opus) reads it at
the level of the whole design, against the user's words, through the user's
four lenses — "What would the user say?", "Putting rules in the user's
mouth.", "Laziness and rubber-stamping.", "Satisfying a pedant." — and
`design-reviewer` does the tracing and fact-checking; the designer answers
both. Wave 2 of the deep review has two reviewers too, `tracer-reviewer`
and `test-reviewer`, over the same HEAD. On Claude each pair is launched
together; on Codex one after the other. The `judge` is the last reviewer of
a responder's work: in a code phase the commits after the last reviewer
wave, in a design phase the text the designer added after the reviewers
read the document, which the orchestrator copies to
`reviewed-design-r<R>.md` before the response so the judge can diff it.

Every chain but `review-chain-lite` gives the designer a `worker` for short
throwaway experiments, tests and measurements, so a designer on Fable does
not run them on its own model. It runs on Opus by default (`gpt-6-sol` on
Codex), overridable as `[agents.worker]` in the ccc preferences — which also
reaches `freeform`'s workers and the `project-burndown*` spike worker. Each
experiment lands in `experiment-<N>/` in the working dir: the brief, the
worker's code and its results, the code kept out when the working dir lies
inside a repository. The worker is unrestricted, with the reach **The
workers' reach** describes under [Freeform](#freeform).

`review-chain-stack` and `review-chain-stack-auto` ship a stack of PR-sized
commits instead of one squashed commit. They are `review-chain` and
`review-chain-auto` with a `pr-assembler` in place of the `changelog-author`,
and with smaller increments (at most four per PR, 400–800 lines each, stopping
at 1200). The design carries a **Stack** section — the ordered PRs, each with
a branch name, a title, the design items it delivers and an estimated size
(`[vars]` `pr_target_lines`, at most `pr_max_lines`) — reviewed and frozen
with the design and changed only by deltas, which never move, remove or
rename a PR already assembled. A round is one PR: it closes when the
implementer replies `pr-done`, and `pr_max_lines` and `max_increments` are
stops that go to triage, never closers. A fix to an earlier PR is a
`git commit --fixup` targeting that PR's branch, reviewed with the round.
After each round's review the `pr-assembler` restacks every fixup into its
PR with `rebase --autosquash`, squashes the round into the PR's one commit
with a message that is the PR's title and description, writes the PR's
changelog line and creates its branch; the orchestrator checks mechanically
that the top of the stack is the tree that was reviewed. At the ship gate
nothing is squashed and nothing is pushed, in either variant: the user
pushes the branches. The stack chains require the workflow's artifacts —
log, design, PR records — to live in a repository other than the code's,
because the assembler rewrites the code repository's history; the
orchestrator refuses to start when the working dir is inside the code
repository. The stack orchestrator creates a dedicated work branch,
`<request slug>-stack-work`, at setup and never moves the branch it was
launched on; the stack branches are the product.

Launch words that name an existing `request.md` may also carry `branch
prefix: <p>`. Every branch the cycle creates then sits under `<p>/`: the
work branch is `<p>/<request slug>-stack-work`, the designer names each PR
branch `<p>/<slug>`, and the design reviewer flags one that is not. The
orchestrator stops at setup when `<p>/x` is not a valid branch name or a
branch named `<p>`, or any leading part of it (`team` for `team/proj`),
exists, since git then refuses every `<p>/…` branch. Without the words, branch names are as above. The follow-up
variants take no prefix: their inherited branches keep their names.

The plain chains — `review-chain`, `-auto`, `-lite`, `-planner*` and
`-split*` — take the same `branch prefix: <p>` words. With them the
orchestrator creates a branch `<p>/<request slug>` in every repository in
scope — at setup, after the same prefix checks and a check that the name
is free, or when a scope phrase adds the repository — and each ship squash
lands on its repository's branch. The branch checked out at launch is
never moved, and a detached primary HEAD at launch is no stop. A
repository that ships nothing — unchanged at the cycle's end, or dropped without
commits — has its empty cycle branch deleted and its launch branch checked
out again. Without the words the cycle lands on the checked-out branch, as
before.

`review-chain-stack-followup` and `review-chain-stack-followup-auto` run a
second cycle over a stack whose PRs are open and reviewed on the code host.
They are the stack variants plus a `pr-liaison` role, the only role that
talks to the code host: it reads every PR's review threads into
`pr-comments-<K>.md`, posts the answers the design writes, and publishes
the rewritten stack. Name the working dir of the cycle that last shipped
the stack (the directory holding its `design.md`), a stack cycle or an
earlier follow-up, when you launch; the liaison finds the stack from its
records and refuses a stack whose local branches, remote branches
and PR heads disagree, or whose PRs are not all open. The stack's PRs are
looked for on the remote the request names (or your launch words name),
else the remote the previous follow-up published to, else `origin`; every
push of the cycle goes to that one remote.

Launching a follow-up that also names a **base** — a local branch, "onto
`<branch>`" — re-creates the stack on it: each inherited PR is rebuilt in
its own round (its shipped commit replayed, this cycle's changes added),
reviewed whole and squashed onto its existing branch; an entry the design
drops is closed on the host. Publish re-points each PR's base on the host
and never touches a PR's title or body. The base is taken at the branch's tip:
to remove a PR in place, name a branch created at the stack's current base,
the bottom branch's parent, since a branch such as `main` has usually moved
past it. That costs one round per surviving PR, and a surviving PR grown
past the size limit is re-split into new PRs. A follow-up that names no base
never moves or removes a PR. If you push by hand, run publish without a push
afterwards: it writes the record the next follow-up reads and closes the
removed PRs.

The design answers every thread in a **Responses** section and lands its
code changes as fixups into the PRs they belong to, or as new PRs on top.
The liaison is pinned to Claude (`harness: claude`): it calls the forgejo MCP
server's tools by their Claude Code names (`mcp__forgejo__forgejo_list_prs`,
`_get_pr`, `_get_review_comments`, `_get_pr_comments`, `_post_review`,
`_open_pr`, `_update_pr`, `_close_pr`), which a role reaches only when one
of its tool sets grants them, and the Codex configuration carries no forgejo
server. In the plain variant the responses are posted at every design gate
the review chain cleared; your word to proceed freezes the design as it
stands, and comments posted after the last fetch wait for the next cycle. A
gate reached through a review escalation posts nothing, and your word to
proceed there posts the responses and then freezes. The plain variant never
pushes on its own: after the cycle, `force-push the stack` force-pushes every
stack branch with a lease, in one atomic push, re-targets and closes PRs as
the stack says, and opens the new PRs, and "open the PRs" opens them without
pushing, giving the lease command to run by hand for the branches not yet
pushed. In `-auto` the responses are posted once the forester approves the
design, and the forester's ship approval force-pushes the stack with a lease,
re-targets and closes PRs as the stack says, and opens the new PRs.

The TODO workflows are described in
[TODO triage and burndown](#todo-triage-and-burndown), the project workflows
in [Project burndown](#project-burndown).

## Deploy and `ccc-use` in detail

[Quick start](#quick-start) steps 3–5 give what a preference file may hold,
where `agentgen deploy` writes, and how `ccc-use` selects a pair; this
section covers the rest. Site settings live in ccc's `<ccc-dir>/config.toml`
and are always read, whatever pair is selected.

Every deploy regenerates `<ccc-dir>/configs/` from `prefs/ × variants`, so
deleted inputs do not leave stale generated configs and no preferences leaves
`configs/` empty (it keeps its `.agentgen-deploy` marker). Each generated file
is an agents config: a one-line provenance comment, `agents_dir`, then the
preference file's text. `prefs/`, `config.toml` and `agents.toml` are
untouched. With `prefs/` empty, deploy warns, composes no configs and prints
the command that starts one from an existing `agents.toml`. A shell exporting
a removed `CCC_AGENTS_CONFIG` names a nonexistent file, and ccc refuses to run
with an error naming `CCC_AGENTS_CONFIG`; run `ccc-use off`, or restore
preferences and redeploy before choosing a pair again. `ccc-use` with no
arguments reports the current selection and currently existing pairs.

Source the exact `shell/ccc-env.sh` path printed by deploy from `.bashrc`. It
provides `ccc-use`, `ccc-use <variant> [prefs]`, and `ccc-use off`.
`ccc-use <variant> [prefs]` exports `CCC_AGENTS_CONFIG`; `ccc-use off` unsets
it, and ccc then reads the default `<ccc-dir>/agents.toml`. `ccc-use` never
sets `CCC_CONFIG`; when `CCC_CONFIG` names a file under `<ccc-dir>/configs/`,
which holds only agents configs, every `ccc-use` call warns and says to
`unset CCC_CONFIG`. `[agents.<type>]` settings for a role absent from the
selected variant are harmless, while requesting a harness the definition
disallows remains a runtime ccc error.

## Repositories in scope

A review-chain cycle may change more than one repository, but only the ones
you name. The **scope** starts as the repository the orchestrator is
launched in (the **primary**). Widen it with a **scope phrase** — `in
scope:`, `also in scope:` or `scope:` followed by one or more paths — in your
launch words or your answer at any stop; narrow it with `drop from scope:
<path>`. A path mentioned any other way, including in the request, never
widens the scope. Only you widen it: no agent, triage ruling or forester
does, because bringing a repository in means coordinating with whatever
else is running there. At every stop the orchestrator states the scope back
in one `scope:` line.

No agent writes, commits, runs a mutating command or files a TODO in a
repository outside the scope. A change an agent finds it needs in another
repository you own — a defect in a dependency, a missing feature in a
sibling — is never worked around: it reaches you with the repository, the
change, why nothing in scope will do, and a paste-ready `TODO.md` entry,
and you choose to bring the repository in, file the entry, or stop.

Every non-stack design has a **Scope** section: one entry per repository it
changes, primary first, with what changes there and, where one repository
pins another, the strategy:

- **override** — the dependent is developed and tested against the local
  checkout of the dependency within the cycle; the design states the
  override edit and the restoration of the pin.
- **sequential** — this cycle changes the dependency only; the dependent's
  change is a declared **follow-up** cycle whose request is the **Scope**
  entry, and the closing stop names it (`next: a follow-up cycle in …`).

The ship gate ships one squash per repository, in the **Scope** section's
ship order, each with its own gate and changelog. After a repository that
another one pins is squashed (and, in `-auto`, pushed off `main`), the
cycle stops in every autonomy: `Waiting: the shipped reference of <X> for
the pin in <Y>`. Ship it, answer with the reference, and the implementer
restores the pin to it, runs the dependent's full check and commits the
restoration when it changed anything; then the dependent ships. An
in-scope repository the cycle never changed stays in scope to the end — a
ship-gate change request may still send work there. The closing stop
lists every repository, an unchanged one as `unchanged`. Once a
repository has shipped, the orchestrator stops watching its HEAD: shipping
it is yours, and it cannot be dropped from the scope. At a ship-gate stop,
`drop from scope:` abandons a repository not yet shipped (`restore` resets
its commits away first); a dependent whose dependency you drop goes to
triage.

The stack chains (`review-chain-stack*`) stay in one repository: they
refuse a scope phrase, and a change needed elsewhere is a `TODO.md` entry
you file or a stop.

More than one repository in scope requires the ADR directory in a separate
repository (the sidecar layout, [Quick start](#quick-start) step 6); in the
same-repo layout a scope phrase is refused.

### Operator configuration

Claude subagents run with `bypassPermissions` and can write any in-scope
repository. Codex subagents run in `workspace-write` and can write only
their cwd unless the Codex config's `[sandbox_workspace_write]
writable_roots`, or `[codex] extra_args = ["--add-dir", "<dir>"]` in
`ccc`'s site config, covers every repository you may bring into scope — the
directory holding the sibling checkouts is the natural root. Without it a
Codex implementer is refused by the sandbox and escalates, quoting the
denial; it never moves the work into the primary.

## Forester family

Two product-owner-proxy roles, both pinned to the most capable models and
both working from documents, never code:

- `forester` — sits at the gates the user would hold. `[vars]`
  `forester_gates` picks which of `design`, `triage`, `scan`, `ship`;
  `forester_autonomy` is `advise` (writes a brief, the user still decides) or
  `decide` (its ruling is the gate's outcome, the user returns for its ship
  ruling or its escalation). Directions it gives go to
  `userproxy-notes-*` files, each opening with a disclaimer that an agent, not
  the user, wrote it. `forester_gate_rounds` caps the forester↔designer loop.
  In `decide` mode a design-gate approval accepts every open question at the
  default the design states; any other answer goes down as userproxy notes,
  the designer answers them, and a `judge` checks the response: the judge's
  approval closes the gate, and the design returns to the forester only
  when the judge escalates. A question without a default cannot be
  approved past: the judge escalates a response that leaves one open. In `decide`
  mode with the `ship` gate, a forester-approved squash pushes the current
  branch to `origin` without asking; on `main` it does not, and the cycle
  ends `shipped` with the HEAD unpushed; a push on `main` is a later
  instruction, never a gate. A forester-approved ship owes the user nothing
  that is not in the tree or the closing stop — anything else the user must
  know or do goes down as notes or up as an escalation, never into a
  caveat. A deferral — anything left for later, a roadmap item included — is
  a need with the same exits, and a proxy's ruling is written as the
  proxy's, never as the user's. The report — a page of facts with no
  recommendation — is the
  closing section of the last ship ruling or brief, written by the last ship
  point's launch: the forester is not launched again after the squash. A
  stopped cycle writes no report; its escalation stands alone. The scan gate
  is held after intermediate rounds only, and only on a report that lists
  something: a scanner reply of `nothing-to-report` holds no gate. On the
  final round the ship gate reads the scan report. One ship gate covers the
  repository being shipped and every next one in the ship order that waits
  on no pin; a repository that needs a pin step gets its own gate after
  that step. A variant without the `ship` gate writes no report.
- `commentator` (Opus) — after every findings document an agent wrote and
  before whoever acts on it: a review wave's notes, except the
  `big-picture-reviewer`'s; the workflow scan's report; the forester's
  userproxy notes; a stop answer handed down; a judge's round-1 `rework`
  verdict. It writes `commentary-<step>.md` for a review wave and
  `commentary-<basename of the document>` for any other, opening with a
  provenance line: questions asked through the user's four lenses, not
  dispositions. No question points at a tracker entry as the way out, and
  only the user's own words close a question. Its one tool set is `write`,
  so it holds `Read` and `Write` only and cannot reach the code.

- `user-proxy` — in every `-auto` variant, stands at a stop an agent
  raised while you are away. It writes one **stop answer**,
  `stop-answer-k<K>.md` in a cycle or `stop-answer-c<C>-<n>.md` in a
  project, opening with a provenance line that says it is not your words:
  either an answer — the ruling, why, and what undoing it would cost — or,
  under **For the user**, the one thing only you can give. It answers
  whenever some next step is both plausibly productive and undoable; it
  passes the stop up when the question needs something only you hold (a
  repository brought into scope, a shipped reference, access), a step
  that cannot be undone, or when no way forward is productive. In the
  review chain every `ESCALATE` stop after setup goes to it first: a
  forester `ESCALATE` in any mode (a **gate stop**), where its reply is the
  gate's outcome — a reply word clears the gate as the forester's would
  (`noted`, `approve`, `adopt`, `restore`), and `answered` goes down the
  route the forester's `notes` take, with no second forester gate — and
  any other (a **direct
  stop**: a launch or commit failure, a rejected push, a frozen-set
  violation, a stop no section of the orchestrator names), on whose
  `answered` the step that stopped runs again. A stop it has answered
  `user_proxy_answers_per_stop` (2) times before it clears stops for you.
  A reply from it, or from any subagent, that the workflow cannot route is
  put back to its sender once, with the rule it broke and the replies the
  step accepts, before it becomes a stop (**Ask again**).
  Where all that clears a stop is a commit or a command in an unshipped
  repository of the scope, it makes it itself, as the deciding forester
  may. In a project it also holds the architecture gate while you are
  away, answering `go` or directions for the architect's revision. The
  cycle's closing stop lists every stop answer. Say `attended` at any stop to have every later
  subagent question stop for you at once, `afk` to put the user proxy back;
  a launch by path can carry `attended` directly after the `request.md`
  path (`<dir>/request.md attended branch prefix: …`). Unattended is the
  default.

**Instructions for the orchestrator.** The designer in triage, the deciding
forester and the user proxy can move the workflow itself — a reply read
another way, a step skipped, repeated or reordered, a subagent resumed or
relaunched — by writing numbered items, at most 2,000 bytes, to
`for-orchestrator-<basename of their first target>` beside that target and
naming it in `orch=` on their status line. It is the one document an
orchestrator opens; any other agent's escalation names the move it needs,
for whoever rules on it. An orchestrator that hits a stop no section
of its definition names writes the commands and their output to
`stop-facts-<K>.md` and triages it like any other stop.

The deciding foresters and the user proxy share one rule for what a proxy
may decide in your place, **What you may rule** (`proxy-authority`):
anything a later cycle can undo. Doubt about what you want is not a reason
to stop; a ruling is recorded where you can overrule it afterwards, and no
tracker entry asks you to confirm one.

Shared partials: `forestry` (the owner's perspective), `desk` (what is read),
`forester-log`, `forester-escalation`, `userproxy`, `proxy-authority`.

Every role ends its reply with one line the orchestrator routes on:

```
[agent] status=<OK|RETRY|ESCALATE> result=<token|-> out=<abs-path|-> commit=<hash|->
```

`RETRY` is a relaunch the orchestrator performs by table lookup; `ESCALATE`
hands a document up the supervision chain. `tests/test_golden.py` holds the
closed `result` vocabulary per role.

## TODO triage and burndown

Two workflows over a repo's `TODO.md`, and the `todo-triage` tool they run on.

**Quick start.**

1. Install the tools from the root of your clone of this repository:

   ```
   uv tool install .
   ```

   That puts `todo-triage` and `agentgen` in `~/.local/bin`, where agents can
   reach them (ccc adds nothing to `PATH`). `agentgen deploy` does not
   install them.
2. The repository needs a tracker the tool parses. `TODO.md` is a `# `
   title line, then one entry per `` ## `<slug>` `` heading (a bare slug is
   accepted with a warning), each entry running to the next `## `; there
   are no sections. Headings are found outside fenced blocks only, and
   every line starting with three backticks or three tildes opens or closes
   a fence, whichever character opened it — the rule
   [allthechanges](https://github.com/rnortman/allthechanges) reads by, kept
   so both tools split a file the same way. A fence left open at the end of
   the file is a lint error, since it hides entries the tool would
   otherwise count as gone; so are a `## Open` section, a heading deeper
   than `## ` and a `# ` heading after the first entry. A file with a
   `## Open` section reads as no entries, so every command but `lint`
   refuses it.
   Optionally, entries also live one per file in `todo.d/` (or `.todo.d/`)
   as `<slug>.md` holding the entry text alone; the tool reads them by
   running `allthechanges --json todo query`, and `TODO.md` may then be
   absent. An entry's text is hashed without its heading or layout, so
   `allthechanges todo gather` moving fragments into `TODO.md` keeps their
   rulings (an entry's first-seen date becomes the gather commit's). A
   `todo-triage` slug is lowercase, which allthechanges does not require; a
   fragment with any problem has no row until it is fixed, and `lint` names
   it. Code points at an entry with a `TODO(<slug>)` comment. `todo-triage
   lint --repo <repo>` checks the tracker. `--repo` must be a git work
   tree.
3. Pick a **store** directory outside the code repo, e.g.
   `../<repo>-notes/todo-triage/`, and a **tag**. You need not create the
   store: when its `store.yaml` is missing, the triage orchestrator asks for
   the tag and runs `init` itself. By hand it is
   `todo-triage init --repo <repo> --store <store> --tag <tag>`. The tag names the burndown ADR directories,
   `<adr-root>/YYYY/MM/DD-<tag>--todo-<slug>`, where the **ADR root** is the
   root of your ADR directory ([Quick start](#quick-start) step 6) — for a
   sidecar, the sidecar repository's root.
4. `ccc-use todo-triage`, then `ccc launch triage-orchestrator --cwd <repo>`
   and name the store.

Rulings and every document behind them live in the store, so nothing in the
repo points at it and no agent adding a TODO can see or imitate the
annotations. Every command takes `--repo` (default: cwd) and `--store` (all
but `lint`), before or after the command name, and the global `--json`
option for machine-readable output.

- **`todo-triage`** — launched as in step 4 above. For each entry nobody
  has ruled on, in file order: a `sketcher` ground-truths it against the code
  and argues for and against, a `contrarian` second-guesses the sketch, and
  the `triage-forester` rules as the product owner would — `do` with a
  priority 1–4, `defer`, `blocked`, or `delete`. The tool validates and records
  each ruling with its date; an entry whose text changes, or whose ruling ages
  past `stale_days`, comes back for re-triage. A `blocked` ruling may carry a
  priority too: the entry is then ready for burndown at that priority,
  without re-triage, once every blocker has left `TODO.md`; `todo-triage
  ready` shows, beneath each ready entry, the entries it unlocks, two levels
  deep. The session ends
  with a summary and `todo-triage prune`'s list of entries ruled `delete`
  (and approved) with their `TODO(slug)` comments. On your word, the
  `site-remover` removes every such comment, rewriting what a comment also
  said about the code where that earns its place, and stages its edits with
  a report at the path `todo-triage path --prune` prints; then `todo-triage
  prune --write` removes the entries from `TODO.md` and deletes their
  `todo.d/` files, refusing while any of their comments remains, and prints
  the paths it changed. The orchestrator stages the files the tool changed
  and shows you
  the staged diff; one commit of both is made only on your word, with your
  message or a default. Comments left behind by entries pruned in earlier
  sessions — a slug gone from `TODO.md` whose standing ruling is an approved
  `delete` — are listed and removed the same way; `todo-triage override` to
  another disposition keeps a slug's comments where they are.
- **Review, between the two.** An agent's ruling is pending until you rule
  on it; burndown and `prune` take only approved rulings and your own.
  `todo-triage inbox` lists the pending ones. Per entry: `todo-triage
  approve <slug> [--note TEXT]` accepts the ruling as it stands; `todo-triage
  retriage <slug> --note TEXT` sends it back, and the next triage session
  takes it first and answers your note; `todo-triage override <slug>
  --disposition …` replaces it with your own ruling. A ruling over a cluster
  is approved or sent back as one, for every entry it covers. `retriage`
  also takes an entry you ruled yourself with `override`, or approved
  earlier: the entry stops counting as settled until the next triage
  session rules on it and you approve that ruling; `override` it again to
  take the request back. To walk the
  inbox in conversation instead, `ccc-use todo-triage`, then `ccc launch
  triage-clerk --cwd <repo>` and name the store: the `triage-clerk`
  tells you in plain prose what each pending ruling proposes and why, with a
  link to it, answers your questions from the documents, the code or an
  explorer, and runs those commands on your word.
- **`todo-burndown`**, **`todo-burndown-auto`** — `ccc-use` one, then `ccc
  launch burndown-orchestrator --cwd <repo>` with the store, the ADR root and
  any of `--priority P`, `--max-priority P`, `--slugs a,b,c`, `--count N`,
  `--until HH:MM`. The triage forester picks a ready entry, or several that
  share code — a cluster, a ready entry with the `blocked` entries it
  unlocks, or entries whose code sites overlap (`todo-triage ready`) — and
  writes
  a self-contained request; the tool opens an ADR directory for it; the review
  chain's `orchestrator` runs it as a sub-driver. Each variant embeds a review
  chain whole — `review-chain` or `review-chain-auto` — because the inner
  orchestrator resolves its roles from the same `agents_dir`. In the plain
  variant the inner chain's gates are relayed to you; in `-auto` its forester
  holds them, and a user proxy answers the forester's escalations before
  any reaches you; the burndown driver's own stops still come to you. At every relayed gate the driver also shows what
  `todo-triage attempt-close --dry-run` would record, so the ship gate
  reveals entries the cycle would leave in `TODO.md`. A unit whose cycle
  reports shipped with entries still listed closes `incomplete` and the
  session stops: `retry` opens a follow-up cycle on the remaining entries,
  selected from the prior attempt's record; `skip` leaves them for a later
  session; `stop` ends the session.

Instructions to agents that create files inside the code repo (scratch
notes, observation files) are checked by the repo's own hooks like any other
file: put such files in the ADR directory, or follow the repo's convention
for local files (for example, a `*.local.md` pattern in `.gitignore`).

The ADR directory may sit in a different git repository from the code (an
ADR sidecar repo). Then the orchestrator commits there itself, pathspec-limited
to the ADR directory: the frozen set at each freeze, and the whole directory
at every stop that ends its turn and at the shipped end, so a cycle abandoned
at a stop has its record committed up to that stop. A run that ends without
reaching a stop (a crash, a usage-limit exit) has committed nothing since its
last stop; resuming it commits at the next one. No other agent commits in the
sidecar repo.

The review-chain `orchestrator` ends every stop with a status line —
`shipped` when the cycle is over, `gate` when it awaits the user — which is
what the burndown driver routes on and a human operator can ignore.

The four drivers — `orchestrator`, `burndown-orchestrator`,
`triage-orchestrator` and `project-orchestrator` — each carry **User directives**: the user's chat words
can tweak its workflow; nothing else can.

`TODO.md` entries describe work and nothing else; `todo-triage lint` flags
in-band status markers (`NOT NOW`, `Triaged`, `[blocked-on …]` and the like)
so they can be removed by hand before an entry is ruled.

## Project burndown

`project-burndown` and `project-burndown-auto` carry a goal or a spec too
large for one cycle through as many cycles as it takes, and end with one
stack of branches, one per cycle, never merged. They embed `review-chain`
and `review-chain-auto` whole — except that in `-auto` the embedded chain
never pushes — and add seven roles, eight in `-auto`: the driver
`project-orchestrator`, which knows nothing about what is being built; the
`scope-planner`, which picks each cycle's chunk and kind and nothing else;
the `architect` and the `architecture-reviewer`, which run an architecture
round; the `cycle-digester`, which records each finished cycle in the
project state; the `experimenter`, which runs spikes; the `publisher`,
which pushes the stack and opens its PRs; and, in `-auto` only, the
`scope-reviewer`, which reviews each pick before the cycle runs. The
scope planner, the scope reviewer and the digester run on Opus. Beside
them run the roles the experimenter launches: `worker` — the embedded
chain's, shared with the designer — `worker-high`, `worker-haiku`,
`worker-sonnet` and `worker-opus`, and the `spike-contrarian`, which
reviews a spike's report.

A project begun under the earlier workflow, whose driver record holds
`plan` lines, is refused on resume: it continues as a new project whose
brief names the old project dir.

**Quick start.**

1. `ccc-use project-burndown` (or `-auto`).
2. `ccc launch project-orchestrator --cwd <repo>`, then name the ADR root
   (a directory in a sidecar repository, never the code's), a **project
   slug**, and the goal: a brief in chat, a path to a spec document, or
   both. Options: `branch prefix: <p>` (default: the slug), `remote:
   <name>` (default `origin`), `publish: off|push|prs` (default `off`),
   `--count N` (cycles), `--until HH:MM`, and a scope phrase — `in scope:`
   followed by one or more repository paths — for a project that spans
   more than the launch repository (**Several repositories** below).
3. Check out the branch the stack should start from before launching: the
   checked-out branch is the base, and the driver never moves HEAD.

The driver makes the **project dir** `<ADR root>/YYYY/MM/DD-<slug>/` and
writes your words to `project.md`. The slug must be new to the ADR root:
setup stops when a project or cycle dir there already carries it, so every
dir named for the slug is this project's. The prefix must be free: setup
stops when a branch named `<p>`, any leading part of it, or any branch
under `<p>/` exists.

**Cycles.** Each cycle starts with a pick: the scope planner reads the
goal, the latest state, the current architecture and the code, works out
afresh what remains, writes `pick-c<C>-g<G>.md` — its **Kind**, **Chunk**,
**Why this** and **Evidence**, and no roadmap — and picks one of:

- a **build** — one coherent chunk sized near `cycle_target_lines` (4000
  added lines), shipped as one squashed commit with no PR size limit. The
  planner writes the cycle's `request.md` in a new cycle dir `<ADR
  root>/YYYY/MM/DD-<slug>--<cycle slug>/`, and the review chain's
  `orchestrator` runs it there with the branch prefix, as any cycle runs,
  gates and all, creating the cycle's branch `<p>/<cycle dir basename>`;
- a **spike** — one question the next chunk turns on that reading cannot
  settle. The `experimenter` answers it with the smallest experiment,
  on throwaway branches under `<p>/spike-<cycle dir basename>/`, and writes
  `spike-report.md`. Nothing it builds ships. It launches workers,
  explorers and the spike contrarian through ccc from its menu — `worker`,
  `worker-high`, `worker-haiku`, `worker-sonnet`, `worker-opus` and
  `explorer`, with no `worker-fable` — and never its harness's own
  subagents; on Claude it does not hold `Agent`, and on Codex only its
  definition's wording holds it to that. The
  work is done in those launches and only short results come back, so its
  own context stays small over a long spike. The spike's workers are
  unrestricted, as `freeform`'s are, with the same reach (**The workers'
  reach**, under **Freeform**). On Claude they do not hold `Agent`; on
  Codex only the experimenter's brief holds them to launching subagents
  through ccc. `worker-high` runs on Fable
  (`gpt-6-astra` on Codex) by default, which your ccc preferences
  override. The experimenter itself reads the web: on Claude it holds
  `WebFetch` and `WebSearch` (as every role does), on Codex whatever web
  search your Codex config enables. The
  `spike-contrarian` reviews the drafted report for a misleading headline
  and for conclusions that pick one of several interpretations of the data;
  the experimenter runs an experiment that tells them apart, reframes, or
  rejects one only with evidence that excludes it, and reviews at most
  twice. A spike whose review cannot be launched escalates rather than
  replying with an unreviewed report. The report carries a **Headline** that names every interpretation
  the findings admit, **Interpretations and implications**, the
  experiments that would resolve each ambiguity under **Open**, and a
  **Review** section recording what was done with each point. The cycle
  digester, the scope planner and the architect read the contrarian's
  reports beside it;
- an **architecture** round — when there is no obvious next chunk, or
  designing chunks one at a time risks short-sighted designs. No cycle dir
  and no branch: see **Architecture rounds** below;
- **done** — nothing of the goal remains unbuilt, and the pick says why;
- or a question for you, as an escalation.

**The request** a build or a spike runs on only points: its provenance
line, the chunk in a few sentences quoting what it points at — lines of
`project.md`, lines of your notes, a source you name, a piece of the
current architecture's **Decomposition**, a line of the state's **Open**,
any other document — an earlier cycle's design or spike report, the spike
contrarians' reports, a state file, an architecture document — by path,
every quotation marked as your words or an agent's — the parts of your
notes, and of the sources they name, that bear on the
chunk, quoted under "The user's notes, and the sources they name, that
bear on this chunk:", and fixed pointers to `project.md`, the
project dir, and how to find the latest state there. No design, rule,
constraint, non-goal, done criterion or tracker entry of the planner's
own. A request that names a state file or an architecture document by
path is not reused after a hand-back: the planner makes a new cycle dir.
The build's designer reads `project.md`, the latest state, the current
architecture and the notes and the documents the request quotes or cites
itself; the
architecture does not bind it, but the design names every departure from
it, and the design reviewer checks each.

**Which of your notes carry.** A note you write at a pick or an
architecture gate — `notes-pick-user-…` or `notes-architecture-user-…` in
the project dir — is an addendum to `project.md`, read by every later
pick, and the request quotes it wherever it bears on the chunk. A note you
write at a gate or a stop inside a cycle — a cycle's design gate, a stop
during its implementation — is handed to no later pick, so it does not
carry; where a later request quotes it, the quotation is marked as your
words. A note meant for
the whole project is written at a pick or an architecture gate.

**Hand-back.** A build's designer that finds the chunk cannot be designed
well without an architecture round writes `handback.md` in the cycle dir
instead of a design; the orchestrator returns every repository and ends
the cycle `handed-back`, with nothing implemented. The next pick decides
what follows. For a build of the same chunk it may reuse that cycle dir
with its `request.md` untouched — only while everything the request quotes
still reads the same in the current architecture and the state — or make
a new dir and request. A dir gets one hand-back; a relaunched cycle there
designs.

In `project-burndown` you hold a **cycle gate** after every pick, an
architecture pick included: `go` runs the cycle; anything else is written
to `notes-pick-user-c<C>-g<G>.md` and the planner picks again. In `-auto`
no one holds a gate on the pick; instead the **pick review** runs before
every cycle: the `scope-reviewer` asks whether the kind is right, whether
the chunk is a defensible next one, whether the request only points, and
whether a re-pick answers your notes, and writes findings to
`notes-pick-review-c<C>-g<G>.md`. With findings, a fresh scope planner
answers each in `dispositions-pick-c<C>-g<G>-a<A>.md` as **Re-picked** or
**Kept** — it may defend its pick — and the `judge` weighs both sides in
`judge-verdict-pick-c<C>-g<G>-a<A>.md`, with one rework round. A judge
escalation, a responder escalation, or a reviewer that wrote no reply
stops the driver like a pick escalation: your words about the pick are
written to `notes-pick-user-c<C>-g<G>.md` and the planner picks again;
`skip` (not at a responder's stop) runs the pick as it stands. The
embedded chain's forester then holds its gates as in `review-chain-auto`.

**Architecture rounds.** The `architect` writes `architecture-c<C>.md` in
the project dir: where the project stands, a **Resolutions** entry for
each ambiguity in your words that the decomposition needs settled — your
words quoted, the other readings named, and marked `Architect's choice.` —
a **Decomposition** of what remains into pieces, their responsibilities,
boundaries and dependencies, and **Open questions**. It specifies no
piece's design, no rule you did not state, and no cycles, order or
priorities. Each round's document is whole and supersedes the last. The
`architecture-reviewer` reviews it in three lanes — `intent-`, `rules-`,
`lazy-` — and with findings the architect answers each **Fixed** or
**Won't-Do** and the `judge` rules, with one rework round. Then the
**architecture gate**: yours in `project-burndown`; in `-auto` the user
proxy's while you are away and under its cap. `go` makes the document the
current architecture; any other words are written to
`notes-architecture-user-c<C>-n<N>.md` and the architect revises.
Nothing touches a repository in an architecture round.

**Stop proxy (`-auto`).** A stop one of the driver's own agents raises —
a pick, responder or judge escalation, a scope reviewer that wrote no
line, a spike escalation, an architect or architecture reviewer that wrote
no line, the architecture gate, a digest that did not write, a publisher
escalation — goes first to the `user-proxy`, which writes
`stop-answer-c<C>-<n>.md` in the project dir. Its answer is acted on as
yours would be: the stopped agent is resumed with fixed words naming the
file, or the stop's own word (`skip`, `retry`, `go`) is taken — the
proxy is handed the stop's table row, which says what each word does
there; at the judge's stop an answer means a re-pick, and at the
architecture gate a revision. A reply the driver cannot route — no status
line, a word the stop does not list, instructions it may not carry out —
is put back to its sender once before it becomes a stop. Every later pick, review, judge, architect and digest launch of
the cycle gets the stop answers, named as the user proxy's. A build's
`ESCALATE` — a stop that outlasted the cycle's own user proxy, or one in
the cycle's setup — goes to it too, with the scope and the cycle dir, so
it can fix repository state there; the build's orchestrator is resumed
with the fixed words, and with a second form naming
`for-orchestrator-stop-answer-c<C>-<n>.md` when the proxy wrote
instructions for it. At any other step the proxy's instructions file is
the project orchestrator's own to read. At most
`user_proxy_stops_per_cycle` (3) stops per cycle are answered so; after
that, and for whatever the user proxy passes up, the stop is yours. A
build's `gate` is not put to it, nor are a rejected push, a HEAD, tree or
ref check, setup or the end. In `todo-burndown-auto` the burndown driver
does the same at a unit's `ESCALATE` and at an `incomplete` close, up to
`user_proxy_stops_per_cycle` (3) answers per unit, writing
`stop-answer-u<n>.md` in the unit's ADR dir; at an `incomplete` close
it can only skip the unit, and a follow-up on its entries is your
`retry`.
The record gains `attended: yes|no` and, per stop, `cycle <C> stop
answered: <step> <path>` or `cycle <C> stop passed up: <step> <path>`;
**End** lists every such line and every cycle's `stop-answer-k*.md`.
`attended` at launch or at any stop makes the driver's and every later
cycle's agent questions stop for you; `afk` reverses it; a project in
flight with no `attended:` line is unattended.

**The state document.** After every cycle the `cycle-digester` records it
in `state-c<C>.md`: the goal, the current architecture, the branches, one
short block per cycle, what was learned, the **Open** list and what was
declined. It is a record, not a plan: there is no roadmap anywhere, and
the scope planner works out what remains each time. It is rewritten whole
each time and kept to a page or two, every line pointing at where the fact
is recorded. **Open** is a plain list of needs and questions a cycle left
with no record elsewhere, one line each, `- open need: …` or `- open
question: …`. A line stays until a record lets it go — a tracker entry in
the tree, your own words, a shipped cycle whose request quoted it, or an
architecture resolution that quotes it — and the driver's closing stop
prints every line still listed. Nothing forces a line off the list: a need
the planner never picks stays until the project ends.

**Branches.**

```
main ──●
        \
         ●   <p>/<cycle-1 dir>                        cycle 1's squash
          \
           ●   <p>/<cycle-2 dir>                      cycle 2's squash
         ●  <p>/spike-<cycle-3 dir>/<name>              a spike's branches
```

Every branch the project creates is under the prefix. A build cycle leaves
HEAD on its own branch, `<p>/<cycle dir basename>`, at its squash, so the
next build branches from it; this workflow creates no work branches. After a shipped
build the driver checks that the branch holds exactly one commit above the
pre-cycle HEAD and records it; the **project stack** is those branches in
cycle order. A branch is never moved once its cycle shipped it: a
correction to an earlier cycle lands as a new cycle on top.

**Several repositories.** A scope phrase at launch — `in scope: <path>
<path>` — makes the launch repository the primary and each path's
toplevel a sibling; setup runs every repository check (attached HEAD, no
rebase in progress, the prefix free) in each, and refuses the ADR root's
repository and two checkouts sharing a basename. The project then keeps
one stack per repository: each cycle's orchestrator branches every
repository in scope at `<p>/<cycle dir basename>`, squashes the ones the
design changes and, at the cycle's end, deletes the others' empty branches
and checks their launch branches out again, so no branch is left behind where
nothing shipped. Pins between in-scope repositories and the pin stop work
as in [Repositories in scope](#repositories-in-scope); with `publish: off`
the dependency's squash the pin stop names exists only locally. The driver
record writes each repository's values as `<basename>=<value>` entries,
publishing runs one publisher launch per repository with a stack, under the
one `remote:` name, into that repository's own `publish/<basename>/` in
the project dir, and every driver stop surfaces a `scope:` line. A scope
phrase at a driver stop between cycles, or at a stop inside a build,
widens the project; `drop from scope: <path>` at a driver stop between
cycles narrows it, refused for a repository that already holds stack or
spike branches. Codex subagents need the siblings writable: see [Operator
configuration](#operator-configuration).

The embedded chain never pushes, `-auto` included: a forester-approved
squash ships unpushed, and only the publisher pushes, under `publish:`.

**Publishing.** `publish: off` pushes nothing. `publish: push` pushes,
after every shipped build, the stack branches the remote lacks, in one
atomic push that only creates refs: a branch already on the remote at
another commit stops the publisher, and nothing is ever force-pushed.
`publish: prs` also opens one PR per branch, each based on the branch below
it and the bottom one on the base branch, with `gh` when it is logged in to
the remote's host and reaches its repository, else with the forgejo MCP
tools when the publisher runs on Claude and they reach the remote, else not
at all: the branches are pushed and the record says no tool reached the
host. A stack branch once published and since deleted on the host — a PR
you merged with its branch deleted — is recorded as gone and never pushed
again. To open PRs on Forgejo, set `[agents.publisher] harness =
"claude"` in your preference file. Spike branches are never pushed; a
cycle branch that shipped nothing no longer exists after the cycle. Nothing is merged, by any role, ever. A push the harness
denies or the remote rejects stops the driver with the command to run by
hand; `continue` goes on without it. At any stop, "publish now" (or
"publish now prs") publishes the stack once, whatever the setting, and
returns to the same stop; "publish: prs from now on" changes the
setting.

**Resuming.** `driver-record.md` in the project dir is the driver's
append-only record, and the only file it reads back. Launch the driver
again naming the project dir: it re-enters where the record ends — the
pick, the cycle gate, a pick escalation, a stop in the pick review, an
architecture round's review or gate, the digest or the publish, including one the user proxy had answered when the
session was lost — once
HEAD is where the last cycle left it; it stops naming the commit and
branch otherwise. An open cycle is resumed with `resume: <words>`, or
closed as stopped with `close`. Run one driver per project at a time.

**What it leaves.** The driver never deletes a branch. Delete by hand, when
you are done with them: the spike branches and a stopped cycle's leftover
branches — its cycle branch among them — which the stop names. A cycle
branch that shipped nothing is removed by the cycle's own orchestrator; one
left by a project run before that change is yours to delete. The driver
also reports a worktree, or a branch outside the spike namespace, that a
spike left — at the spike's end or when it is closed — and deletes nothing.
This workflow creates no work branches. The driver commits the project dir in the
sidecar at every stop, and every cycle dir a build's orchestrator does not
commit itself.

## Freeform

`freeform` has no script. One interactive role, `lead`, takes a goal from
you — software or not — decides what it takes, delegates to a menu of
subagents, reads what they write and answers for the result. Nothing in it
is a gate, a frozen design or a ship step unless the lead decides the work
needs one.

```
ccc-use freeform
ccc launch lead --cwd <dir>
```

The menu:

| Role | Claude model | Codex model | For |
| --- | --- | --- | --- |
| `worker` | Opus | `gpt-6-sol` | A task the lead can specify. No role of its own: its prompt is the whole brief. It launches its own explorers through `ccc`. |
| `worker-high` | Fable | `gpt-6-astra` | The same worker for hard tasks and tasks that need judgement, and any review lens the menu lacks. |
| `worker-haiku` | Haiku | — | The same worker, always on Claude Haiku: cheap and fast, for simple, well-specified tasks. |
| `worker-sonnet` | Sonnet | — | The same worker, always on Claude Sonnet: mid-tier. |
| `worker-opus` | Opus | — | The same worker, always on Claude Opus. |
| `worker-fable` | Fable | — | The same worker, always on Claude Fable: the strongest. |
| `explorer` | Opus | `gpt-6-luna` | A few related questions that reading files answers; a cited report. |
| `contrarian` | Fable | `gpt-6-sol` | Fact-checks a document against its sources and what it answers, and argues both cases; a report the lead weighs. |
| `code-reviewer` | Opus | `gpt-6-sol` | One code change: correctness, error handling, security, tests, quality and reuse; a findings file the lead weighs. |

The four `worker-<model>` roles are Claude only (`harness: claude`): they are
how the lead picks a specific model. `worker` and `worker-high` run on
whichever harness ccc picks.

The lead runs on Fable and is unrestricted, as the workers are, with the
same reach (**The workers' reach**, below). It asks you once where its working dir goes, unless the
project's documentation standard says; there it writes your request
verbatim as `request.md` and keeps `journal.md` — each decision, each
launch as it is issued with its output path and then its session id, each
ruling you gave. A fresh `ccc launch lead` pointed at that working dir reads
both and continues; it asks you to check a launch with no recorded result
before running it again. It
pushes, publishes, sends, deletes or spends nothing you did not name.

When to prefer a scripted workflow: the lead reads results and decides, so
its context fills on a long job. Delegation and the journal slow that, they
do not stop it. A long, well-specified software change belongs in a review
chain, whose orchestrator never reads the work and can run for days.

**The workers' reach.** All six workers are unrestricted (`toolsets:
unrestricted`, [Tool sets](#tool-sets)), and so is the lead. On Claude that
is every built-in tool but `Agent` and `RemoteTrigger`, which ccc denies at
launch, and every tool of every MCP server Claude Code loads for that spawn:
the servers and claude.ai connectors of the account ccc picks for it (any
profile in `[claude] profiles`, or the ambient login) and the `.mcp.json` of
its `--cwd`. The lead's own session plays no part in a worker's. The
controls over that MCP reach are `allowed_mcp_servers` (the servers allowed
to load, `[]` for none) and `disallowed_tools` (MCP tools denied, at any
grain), at the role's `[roles.<id>]` table or the variant's `[defaults]`
([Tool sets](#tool-sets)); the shipped variants set neither. Beyond those
two denied tools, the lead's prompt is the only restraint on a worker.
Remove the servers you do not want a worker to touch from
every account it may run under, or give `ccc` only profiles without them,
and send workers only into directories whose `.mcp.json` you have read. On
Codex the
ceiling is the `workspace-write` sandbox: a worker writes its cwd and
whatever your Codex config makes writable ([Operator
configuration](#operator-configuration)), and replies `ESCALATE` with the
denial when asked to write elsewhere.

## Cycle cost retrospective

`scripts/cycle_retro.py` judges, cycle by cycle, what a review-chain cycle's
spend was for and whether it was needed, and adds the judgements up across
cycles. It runs from your shell, outside any cycle; it needs Python 3.11 and
nothing else, and reads ccc's audit log (`~/.local/state/ccc/audit/`, or
`--audit-dir`).

**Deploy.** `agentgen deploy` builds the `cycle-retro` variant with the
rest; the script runs its one role, `cycle-retrospective`, on Opus through
`<ccc-dir>/configs/cycle-retro/default.toml`, else the only file in that
directory. With several preference files and none named `default`, pass
`--agents-config`. You never `ccc-use cycle-retro`: the script sets
`CCC_AGENTS_CONFIG` for its own launches.

**The link.** Every review-chain orchestrator appends a line to
`audit-link.txt` in its working dir at setup and at the start of every turn:
the time, ccc's trace id and its own invocation id. The script finds the
cycle's runs from those ids, plus every invocation continuing their sessions
(`ccc resume`, `ccc launch --resume`) and everything they launched. A cycle
from before the link — or with only `-` in it — is matched by where its
agents wrote: an orchestrator belongs to the directory holding the most
`out=` paths of its descendants' status lines, if that directory has a
`request.md`.

**`run`.**

```
scripts/cycle_retro.py run ROOT... [--only DIR] [--since DATE] [--limit N]
                           [--redo | --stale] [--quiet-hours H] [--no-agent]
                           [--dry-run] [--audit-dir DIR] [--agents-config FILE]
```

`ROOT` is an ADR directory tree; every directory under it holding a
`request.md` is a cycle. A cycle is taken on once it is finished — its
newest audit record older than `--quiet-hours` (12) — and has no
`retro/meta.json` yet. For each, the script writes into `<cycle>/retro/`:

- `runs.jsonl`: one object per ccc invocation of the cycle, a projection of
  its audit records with the full start prompt and result, its cost, and
  `step`, the workflow step read off the name of the file its status line
  returned (`dispositions-design-r1-a1.md` gives `dispositions-design`).
  Account names and usage figures are left out: `native` keeps only its
  cost, token and turn fields, and `error` loses the run context ccc
  appends to it (`agent=… profile=… argv=…`). Runs whose audit records
  are gone are kept from the earlier copy, so this file is the durable
  record.
- `timeline.md`: every run in start order, nested under its launcher, with
  model, cost, the files its prompt named and its status line.
- `retrospective.md` and `episodes.jsonl`, from one `cycle-retrospective`
  run: a narrative, and one record per episode — a run, or the runs that
  answer one trigger, costing at least 2% of the cycle or $1 — with its
  trigger, value, whether it was avoidable, the cause, the role and the
  section of its definition behind it, whether a cheaper model would have
  done, and quoted evidence. The script checks the records, asks the agent
  once to repair any that break the rules (a second failure keeps them as
  `episodes.rejected.jsonl`), and adds the dollar sums.
- `meta.json`, last: the rubric hash, the run-set hash, the cycle's totals
  and the retrospective's own cost. Its presence means the cycle is done.

`--dry-run` lists what a run would take on, with each cycle's run count and
cost, and writes nothing. `--no-agent` writes `runs.jsonl` and
`timeline.md` only. `--only`, `--since` and `--limit` narrow a batch. A
failed launch leaves its cycle unmarked and the batch goes on; ccc's usage
limit (exit 4) ends the batch.

**Backfill.** Run it over your ADR trees; every finished cycle in the audit
log without a retrospective is taken on. Each one is an Opus run, so
start with `--dry-run`, then bound batches with `--limit` or `--since`.

**Re-running.** `--stale` redoes a cycle whose retrospective ran on another
rubric (the deployed `cycle-retrospective.md` changed) or another run set
(the cycle ran on after its retrospective); `--dry-run` marks such cycles
`stale`. `--redo` redoes every cycle. Before the launch the earlier
retrospective moves to `retro/previous/`; a successful run deletes it, and
a failed one leaves it there and the cycle unmarked.

**`rollup`.**

```
scripts/cycle_retro.py rollup ROOT... [--by agent,step,...] [--since DATE] [--csv]
```

Totals every run of every cycle with a `meta.json`, each run once with its
own cost, joined to the episode that names it: cost and avoidable cost,
total and by model family, the counts of cycles, episodes, runs and runs of
unknown cost, and each group's share of all spend in view. `--by` takes run
keys — `agent` (the agent that spent), `step`, `model`, `variant`, `month`
— and episode keys — `cause`, `role` (the role the episode blames),
`template_ref`, `trigger`, `value`, `cheaper_model`. A run in no episode
reads `(unexamined)` under the episode keys. The default, `agent,step`, is
what each role spends at each step; `--by agent,value` sets beside it how
much went to the deliverable, to changing an outcome, or to nothing;
`--by cause,role` is avoidable spend by its cause; `month` shows a template
change's effect. Causes written as `other: <words>` count as `other` in the
table and are listed one by one below it — that list is how the cause list
grows. When the cycles in view were judged on more than one rubric, the
rollup says so above the table: re-judge the older ones with `run --stale`
before comparing. With `--csv` that warning and the `other:` list go to
standard error.

**What the costs mean.** Every dollar is an API list price, a stand-in for
share of quota, not money spent. A run's cost comes from Claude Code's own
figure in the audit log's `end` record, which includes its in-process
subagents. An interactive `ccc launch` records none, so a launched
orchestrator is priced from its session transcript over that invocation's
own time window. Codex and Goose runs, and failed runs without a figure,
have unknown cost: shown as `?`, counted, never added as zero.

**Committing.** The script runs no git command. `retro/` is left
uncommitted in each cycle dir; committing it is yours, and once you do,
earlier retrospectives stay in the artifact repository's history.

**Calibration.** Read the first ten or so `retrospective.md` files against
their cycles before trusting any rollup. Where a judgement is wrong, edit
the cause's sentence in `templates/partials/retro-causes.md.j2` or the
questions in `templates/roles/cycle-retrospective.md.j2`, run
`agentgen deploy`, and `run --stale`. Every record carries its evidence as
quotations with paths, so the reading is quick.

**Not covered.** The retrospective covers one review-chain cycle: an
orchestrator and everything under it. What `project-orchestrator`,
`burndown-orchestrator`, `triage-orchestrator` and `lead` spend between
cycles is in no retrospective.

## Prompt-cache TTL

On a Claude subscription, Claude Code caches a `claude -p` conversation for
an hour. A one-hour cache write costs 2x the input price; a five-minute one
costs 1.25x. The hour pays only where a session waits 5 to 60 minutes
between requests, and one-shot roles almost never do. Every role template
therefore names its TTL, which ccc turns into `CLAUDE_CODE_PROMPT_CACHE_TTL`
for its runs under Claude:

- `cache_ttl: 1h`: `orchestrator`, `project-orchestrator`,
  `burndown-orchestrator`, `triage-orchestrator` and `coder-supervisor`,
  which wait on background runs or a coder between requests; and
  `freeform`'s `worker-haiku`, `worker-sonnet`, `worker-opus` and
  `worker-fable`, and `project-burndown*`'s `worker-haiku`,
  `worker-sonnet` and `worker-opus`, a deliberate operator setting with no
  measured basis yet: they may wait on their own explorers between
  requests.
- No key, so Claude Code's default: `lead` and `experimenter`, which a
  replay of November's session logs found better on the hour (they wait on
  long commands or a human).
- `cache_ttl: 5m`: every other role.

An interactive `ccc launch` takes its TTL from `--cache-ttl` alone,
whatever the definition says.

From ccc 0.15.0, on a subscription turn — a `[claude] profiles` login or the
ambient login — ccc sets a `5m` aside, and the role runs on Claude Code's
subscription default, unless the site config sets `[claude]
force_1h_cache_on_subscription = false`. With that key at its default, the
`5m` roles above get their `5m` only on a `[claude.api_keys]` account. ccc's
[Configuration](https://github.com/rnortman/ccc#configuration) section
describes the rule.

To override, later wins:

- `[roles.<id>] cache_ttl` (or `[defaults]`) in a variant;
- `[agents.<type>] cache_ttl = "1h"` (or `[agents."*"]`) in a preference
  file;
- `CCC_CACHE_TTL_<AGENT>` or `CCC_CACHE_TTL_ALL` in the environment;
- `--cache-ttl 5m|1h` on one `ccc run`, `ccc resume` or `ccc launch`.

ccc's [Configuration](https://github.com/rnortman/ccc#configuration)
section has the full ladder.

Every figure behind the choice is an API list price. How subscription
quota weights one-hour cache writes against five-minute ones is what a
fitted cost model ([Quota cost model](#quota-cost-model)) says for each LLM
model it has both write coefficients for, and
`scripts/cache_ttl_model.py --cost-model --by agent,model` replays the logs
under it, printing the quota verdict beside the list-price one. For a model
without both, the question is open: to measure it, run the same workload
once with `CCC_CACHE_TTL_ALL=1h` and once without, and compare how far the
usage meter moves. To re-decide a role from later logs,
run `scripts/cache_ttl_model.py --by agent,model`: a role with almost no
gaps of 5 to 60 minutes between requests is better on `5m`.

## Usage records across hosts

`scripts/usage_collect.py` gathers, from every machine you run Claude Code
on, one record per API call, the record of which account each session
ran under, and one record per finished ccc run. It runs `scripts/usage_extract.py` on each host and leaves the
results on the machine you ran it on.

**Hosts file.** TOML, by default
`$XDG_CONFIG_HOME/ccc-agentgen/usage-hosts.toml` (else
`~/.config/ccc-agentgen/usage-hosts.toml`). One table per host; the key is
the host's label, which names its output file:

```toml
[hosts.alpha]                     # no `ssh`: the machine this runs on
roots = ["~/.claude/projects"]
ccc_audit = "~/.local/state/ccc/audit"

[hosts.beta]
ssh = "beta"                      # anything `ssh` accepts as a destination
roots = ["~/.claude/projects"]
ccc_audit = "~/.local/state/ccc/audit"

[hosts.gamma]
ssh = "svc@gamma"
roots = ["~/.brenn-homes/app-one/.claude/projects"]
brenn_bin = "/home/svc/brenn/bin/brenn"
brenn_db = "/var/lib/brenn/brenn.db"
python = "python3"                # optional, ssh hosts only; this is the default
```

- `roots` (required): the session-log directories, each holding one
  directory per project.
- `ccc_audit`: ccc's audit directory, for which profile each ccc run used,
  and the source of the run records.
- `brenn_bin` and `brenn_db`, together: brenn's executable and store, for
  the profile spans `brenn cc-profile-export` reports.
- Paths are expanded (`~`) on the host they name.

A label is letters, digits, `.`, `_` and `-`, not starting with `.`. An
unknown key, a bad label or a missing file is an error before anything runs.

**Command.**

```
scripts/usage_collect.py [--hosts FILE] [--out DIR] [--since ISO] [--until ISO]
                         [--host LABEL ...]
```

`--since`/`--until` bound the calls by response time, UTC unless an offset
is given; `--host` (repeatable) runs only the named hosts. Hosts run one
after another in the file's order; each host's extractor messages are
relayed on stderr under its label, followed by its counts and wall time.

**What runs on a host.** The collector bundles `scripts/usage_extract.py`
and `scripts/session_log.py` into one Python program and pipes it to
`python -I -B -`: locally to this Python, remotely through
`ssh -o BatchMode=yes HOST python3 -I -B - …`. The remote host needs only
Python 3.11 or newer and a non-interactive ssh login. Nothing is installed or
written there: the extractor reads the logs, the audit directory and, when
configured, runs `brenn cc-profile-export`, which opens brenn's store
read-only; it writes only to its stdout and stderr.

**Output.** The directory `--out`, by default
`$XDG_STATE_HOME/ccc-agentgen/usage-records` (else under `~/.local/state`):

- `<label>.jsonl`: the host's records, one JSON object per line, each with
  `"host"`. A successful run replaces the file whole; a failed one (non-zero
  exit, ssh failure, a stream cut off before its end marker) leaves the
  previous file as it was.
- `manifest.json`: per host, when it was last collected successfully, the
  `since`/`until` of that run, and its counts (records, files read, files
  deleted between listing and reading, lines that could not be parsed, requests never answered (over the whole of
  each file read, not only the window), records dropped and
  why). `runs` is the number of run records, or `null` for a host
  collected without `ccc_audit`.

A host removed from the hosts file keeps its `<label>.jsonl` and manifest
entry until you delete them.

**Records.**

- `"kind":"call"`, one per API response (one per `message_id` per host):
  `session`, `file`, `project`, `agent` (the label `agent_usage.py` reports
  by), `subagent`; `message_id`, `request_id`, `ts` (response time),
  `model`; token counts `input`, `cache_write_5m`, `cache_write_1h`,
  `cache_read`, `output`; `speed`, `entrypoint`; and from the request's
  `api-request` line (the one the response's `requestRef` names), when the
  file has it: `start` (send time), `ttl`,
  `trigger`, `unanswered_before`, `prev` (send time, TTL and cached size of
  the paired request of the same model sent before it in the file) and `shared_read`.
  No message content is in a record.
- `"kind":"span"`, which account a session ran under: `source` `ccc` (a
  Claude `spawn` in ccc's audit log: `profile`, `auth`, `from`, `until`),
  `brenn` (`profile`, `from`, `until`, `origin`, `app`) or `session-owner`
  (the session log's own `accountUuid` in `account`, with no profile or
  times).
- `"kind":"run"`, one per `end` record in ccc's audit log that carries
  usage and whose time is in the window: `inv` (the invocation id),
  `trace`, `ts` (the `end` record's time), `session`, `agent`, `variant`
  (from the trace's `agents_config` in `traces.jsonl`; `(unindexed)` for a
  trace with no line there, `(none)` for a line without one), and from the
  run's last `spawn`: `profile` (or `null`), `harness`, `cwd` (or `null`);
  and `usage`, one object per LLM model with `model`, the token counts
  `input`, `cache_write_5m`, `cache_write_1h`, `cache_read`, `output`, and
  `cost_usd` (Claude Code's own figure, `null` where there is none, as for
  Codex). An `end` record without usage (a launch, an early failure) gives
  no record. No prompt, message or error text is in a run record.

Times are RFC 3339 UTC. Which profile a call counts against is left to the
consumer of the records.

The record format is version 2 (the trailer's and manifest's `format`). A
directory gathered under another version is refused by the collector and
by every reader with a message saying so: remove it and collect again.

**Exit codes.** 0 when every host succeeded; 1 when any failed (the last
stderr line names them); 2 on a usage or hosts-file error, with nothing run.

### Reports across hosts

`scripts/agent_usage.py` and `scripts/cache_ttl_model.py` report from the
records of several hosts instead of this machine's session logs:

```
scripts/agent_usage.py --hosts [FILE] [--host LABEL ...] [--by host,agent,model] …
scripts/agent_usage.py --records [DIR] [--host LABEL ...] …
scripts/agent_usage.py --source ccc (--hosts [FILE] | --records [DIR]) [--by-variant]
                       [--by host,agent,variant,profile,harness,model] …
scripts/cache_ttl_model.py --hosts [FILE] [--by host,agent,model] …
scripts/cache_ttl_model.py --records [DIR] …
```

- `--hosts [FILE]` pulls and reports in one command: it runs the collector
  on the hosts of `FILE` (by default the hosts file above), as
  `usage_collect.py` does, with the report's `--since`, then reports from
  what came back. Each host's collector messages appear on stderr under its
  label. The records go to a temporary directory that is removed when the
  report ends, whether it succeeds or not; the gathered set in
  `usage-records/` is not touched, because a report over a short window
  would replace each host's file with a short extract, and the quota
  dataset takes its period from that directory.
- `--records [DIR]` reports from records gathered earlier (by default the
  collector's output directory). Nothing is contacted. Use it to run
  several reports over one pull.
- `--host LABEL` (repeatable), with either, takes only those hosts.
- `--by` accepts `host`. The default grouping sums the hosts;
  `--by host,agent,model` splits them. A response found on two hosts (a
  copied log tree) is counted once.

Everything else — `--since`, `--until`, `--project`, `--cost-model`, `--csv`
and the rest — works as on local logs. Without `--hosts` or `--records`
both scripts read this machine's logs as before.

**ccc runs across hosts.** `agent_usage.py --source ccc` with `--hosts` or
`--records` reports from the run records instead of this machine's audit
log: `--by` takes `host,agent,variant,profile,harness,model` (and `class`,
`pool`), and `--by-variant` works as locally. A run is in the records when
its `end` time is in the collection's window. A run found on two hosts
(same invocation id, as a copied audit directory leaves it) is counted
once, under the first host: the hosts file's order for a pull, label order
for `--records`. `--audit-dir` reads this machine's audit log and is a
usage error with either. On stderr, the coverage line says `runs from`
rather than `calls from`; a host collected without `ccc_audit` gets
`[<label>] was collected without a ccc audit directory: no runs`, so a
host without ccc does not read as one that ran nothing; and the runs the
records leave out because their `end` record has no usable time or
token count are counted. The note on responses with no time or id does
not print.

What `--source ccc` leaves out, locally as across hosts: when ccc switches
profile inside one run because of a usage limit, the row is the profile it
switched to, and the tokens spent before the switch are not in this
report; the transcripts source counts them.

**A failed host fails the report.** If any host of a `--hosts` pull fails,
the script exits 1 with no table, and the last stderr line names the failed
hosts; `--host` selects the others. A table that silently lacks a machine
would read as the whole picture.

**Notes on stderr** (stdout stays the table, so `--csv` output is clean):

- With `--records`, one line per host says what its records cover:
  `[beta] collected <time>, calls from <since | the beginning> to <until |
  then>`. A warning follows when the report's window reaches outside it: no
  `--since`, or an earlier one, when the host was collected with a
  `--since`; or an `--until` later than the host's `until` (or, without
  one, than its collection time). The report still prints.
- From the manifest's counts, for the selected hosts' whole extraction: how
  many unparseable lines the extraction skipped (session logs and ccc
  audit logs together), and how many responses with no time or no message
  id the records leave out. Each line prints only when its number is above
  zero.

**Exit codes.** 0 with a report; 1 when a host of a pull failed, or the
records cannot be used (no or a bad manifest, a missing host file, a bad
record line, a `--host` the manifest lacks), with no table; 2 on a usage
error (`--hosts` with `--records`; `--root` or `--audit-dir` with either;
`--host` or `--by host` with neither) or a hosts-file error, including a `--host` the
hosts file lacks, with nothing run.

**How records differ from local logs.** For the same logs, the two inputs
give the same report except:

- Responses with no time or no message id: both scripts count them from
  files; the extractor drops them. The note above gives the number.
- A response logged under one message id with two request ids: two
  responses from files, one from records.
- Unparseable lines: `agent_usage.py`'s own "skipped N unparseable log
  lines" counts session logs only and does not print with records; the
  extraction note counts ccc's audit log too.
- `cache_ttl_model.py`'s closing line counts log files and unanswered
  requests over each host's whole extraction — every project, the
  extraction's window — and says so ("N log files in the hosts' extraction
  (all projects)"), not over the report's `--project` or window.
- With `--records`, a request sent before a host's collection `until` and
  answered after it is not in the records; `cache_ttl_model.py` would count
  it from files. A pull has no such edge: it passes no `--until` to the
  collector, and each script applies its own.
- With `--project`, records hold one copy of each response, chosen over
  the host's whole log tree, and the filter applies to that copy's project.
  A response logged in two projects counts under the project of the kept
  copy, so a narrowed report from records can lack a copy that file input,
  reading only the matching projects, counts.

A response logged in two session files (a resumed or forked session's copy)
is counted once by both inputs, under the copy that has its request line —
the session that sent the request — else the first copy.

## Quota cost model

Three scripts turn the usage records and claude-usage-mqtt's poll log into
a **cost model**: for each LLM model and token category, how much percent
of a seat's quota a million tokens use. They run on the machine that holds
the gathered records and the poll log, one after another:

```
scripts/usage_collect.py --since 2026-11-29T14:48Z   # the records, as above
scripts/quota_dataset.py                             # → quota-observations.jsonl
scripts/quota_fit.py                                 # → cost-model.json, fit-report.txt
```

All three outputs go to `$XDG_STATE_HOME/ccc-agentgen/` (else
`~/.local/state/ccc-agentgen/`). Each step reads the file the one before
wrote, so any step can be inspected and re-run alone. Every time in every
file is RFC 3339 UTC.

**Quota readings.** `scripts/quota_readings.py [--polls DIR] [--since ISO]
[--until ISO]` reads the daemon's poll log (by default
`$XDG_STATE_HOME/claude-usage-mqtt/polls`, else
`~/.local/state/claude-usage-mqtt/polls`) and prints one reading per line:
profile, window key (`five_hour`, `seven_day`, a model-scoped key such as
`7-day_opus`), time, value in percent, `precise` and `resets_at`. The value
is the one-decimal figure from the poll's `body` where it has one and it
agrees with the documented whole-number `utilization`; otherwise the
documented value. A whole number is the ceiling of the true value and is
marked `precise` false. `body` is not part of the daemon's contract: when it
changes shape, readings fall back to the documented value and fewer of them
are precise. Its counts, on stderr, include unparseable lines (`bad_lines`),
`ok` polls without a profile, time or `windows` list (`malformed_polls`) and
`windows[]` elements without a key or numeric value (`malformed_windows`); a
change in the daemon's record shape shows there. `quota_dataset.py` reads
the log through it; run it alone to look at the readings.

**Quota dataset.**

```
scripts/quota_dataset.py [--records DIR] [--polls DIR] [--out FILE]
                         [--since ISO] [--until ISO]
```

`--records` defaults to the collector's output directory; `--out -` writes
to stdout. The period runs from the latest host `since` to the earliest
host `collected` less ten minutes (and the hosts' `until`, and the flags):
readings past what was collected would pair quota rise with missing calls.
The dataset is as complete as the hosts file: a machine that is not in it
is consumption the dataset cannot see.

Each call is attributed to a profile by time, from the `ccc` and `brenn`
spans of its session that contain it; a session with only `session-owner`
lines takes the profile of its account, mapped from the sessions where both
are known. A call that cannot be attributed is counted by reason
(`ambiguous`, `no_profile`, `outside_spans`, `unknown_account`, `no_span`)
in the header and left out.

Each call is put in an **entrypoint group** by its record's `entrypoint`,
the label Claude Code ran under: `cli` (interactive), `sdk-cli` (a one-shot
`claude -p` that nothing labelled), or `other`, any other label (`ccc`,
`brenn`, …), on the assumption that the meters treat every custom label
alike. A call without a label is put in `sdk-cli`, the label Claude Code
gives a one-shot run by default; the header counts such calls as
`entrypoint_missing`.

Per profile and window, each pair of consecutive readings is one
observation, with the tokens of every call of that profile between them,
on any host, per entrypoint group, LLM model and category (a group with no
call in the interval is absent):

```json
{"kind": "observation", "profile": "alpha", "window": "seven_day",
 "from": "…", "until": "…",
 "value_from": 41.2, "value_until": 41.6, "delta": 0.4,
 "precise": true, "flag": null, "calls": 37,
 "tokens": {"other": {"claude-opus-5-5": {"input": 74, "cache_write_5m": 120000, "cache_write_1h": 0, "cache_read": 3900000, "output": 26000}}}}
```

The dataset file is format 2; `quota_fit.py` reads only that format, so
re-run `quota_dataset.py` after upgrading.

`precise` is true when both readings are. `flag` is the first that applies:
`reset` (the window's `resets_at` moved by more than a minute), `saturated`
(a reading of 100 or more: the rise is cut off at the limit), `decrease`
(any other fall, which is the switch from whole-number to one-decimal
readings), else null. Every interval is kept; the fit chooses. The first
line is a `dataset` header: the period, each host's collection time and
calls, the readings' counts, the account map, the attribution counts per
profile and per reason, and per entrypoint group the attributed calls,
tokens and labels (`groups`); a summary of it goes to stderr. A profile with
calls and no readings (an API-key account) is listed with `readings` false
and has no observations.

**Profiles file.** What the fit knows about each profile, TOML, by default
`$XDG_CONFIG_HOME/ccc-agentgen/usage-profiles.toml` (else under
`~/.config`):

```toml
[tiers]              # quota size, relative to any one of them
premium = 1.0
standard = 0.2

[profiles.alpha]
tier = "premium"
train = true

[profiles.beta]
tier = "standard"
train = false        # the default
```

Every profile names a tier the file defines. The fit trains on the
`train = true` profiles, which must share one tier; the cost model's
percent is a percent of that tier's quota. A `train = false` profile is
evaluated against the model, scaled by the ratio of the tiers (a
`standard` seat above at five times the cost). A profile in the dataset
that the file does not name is listed in the report and not used. An
unknown key, a missing file, no training profile or training profiles of
several tiers is an error before anything is fitted.

**Fit.**

```
scripts/quota_fit.py [--observations FILE] [--profiles FILE] [--model-out FILE]
                     [--report-out FILE] [--window KEY ...] [--bin-minutes N]
                     [--min-share F] [--bootstrap N] [--seed N]
                     [--reference MODEL]
```

Per window (`--window`, default `seven_day`) and profile, the observations
with no flag and both readings precise are usable. Consecutive usable ones
are merged into bins of at least `--bin-minutes` (default 60): a reading
is known to 0.1 point, about the rise of one eight-minute interval, so
single intervals are too noisy to fit. A column, one per (LLM model,
category), is fitted when its share of the training bins' API list-price
cost is at least `--min-share` (default 0.005); list price serves only to
put the categories on one scale. The model is a least-squares fit of each
bin's rise on its tokens in the fitted columns, with no intercept and no
negative coefficient. `--bootstrap N` (default 200, seeded by `--seed`)
refits on resampled bins for 5th–95th percentile intervals; `0` skips it.
A resample whose fit does not converge is left out of the intervals and
counted in the report. Calls of every `speed` are fitted as one model.

The model and two reference fits use each column's tokens summed over the
entrypoint groups; they are reported for comparison. Three **group fits**
give the entrypoint a part:

- `group multiplier`: the model's columns, pricing `other` tokens, times
  one multiplier for `sdk-cli` and one for `cli` (two more parameters),
  both relative to `other`. Right if a label scales every token alike.
  **The cost model is written from this fit, priced for `other` tokens**:
  the cost model is for tuning workflows going forward, and one-shot work
  now runs under a set label (`ccc`, `brenn`). All bins inform the shared
  coefficients, those from before any `other` traffic included, through
  the other groups' multipliers. With no `sdk-cli` in the data (a period
  after the switch) `other` is still priced apart from `cli`;
- `group x category multiplier`: one multiplier per (group, category), the
  test of whether the discount differs by token category;
- `full split`: separate columns per group, each group's chosen by
  `--min-share` of that group's own list-price cost.

The other two are reported only. The multiplier fits are bilinear and
solved by Gauss-Newton (each step one non-negative least-squares fit). When
the data puts `other`'s price for a category at 0 while `sdk-cli` or `cli`
still pay, the multipliers relative to `other` are unbounded: the fit is
then solved anchored at another group and converted back, the report says
"`other` price for <category> -> 0" and how often, and those multipliers
read `inf` and count at +inf in the intervals. A **cross-validation** compares all six
fits: each (profile, UTC day) block of training bins — neighbouring bins
are correlated, so single bins would flatter — is left out in turn and
predicted from the fit on the rest. In-sample R² always favours more
parameters; the lowest CV error is the fit that predicts best.

**Where the outputs go.** The cost model goes to `--model-out`, by default
`cost-model.json` in the state directory; `-` writes none. The report goes
to `--report-out` (`-` for stdout), by default `fit-report.txt` beside the
cost model, or stdout when `--model-out` is `-`. A plain `quota_fit.py`
therefore leaves the pair side by side, and a trial run with
`--model-out -` never replaces the report that describes the cost model in
place. Both files are written in full to temporary files once every
window has been fitted, then renamed into place, the report first; they
carry the same `created` time. If a rename fails, the error names the file
and says whether the report was already replaced.

**Reading the report.** Its first lines are `created`, the options, the
cost model's path, the fit it is written from and the training tier. Then
per window:

- the **multipliers**: one row per fitted LLM model, one column per token
  category, each cost-model coefficient (`other`-entrypoint tokens) as a
  multiple of the reference model's in the same category, with its
  5th–95th percentile interval (bin bootstrap) when the bootstrap ran. The reference is `--reference MODEL`, by default the fitted model
  with `opus` in its name that has the most list-price cost; a `1x =` row
  gives its coefficients in percent per million tokens. The reference's
  own row is 1.00x, its interval its resamples divided by its fit: how
  well its own rate is known. Every other row's interval is of the ratio
  within each resample, so it reflects the uncertainty of the ratio itself,
  which is narrower than dividing the two coefficients' intervals. `-` is a
  category not fitted for that model or the reference;
- the **entrypoint multipliers**: `other` 1.00x, `sdk-cli` and `cli` as
  multiples of it, the same for every model and category, each with the
  5th–95th percentile of the ratio in each (profile, UTC day) block
  bootstrap resample. A token costs its model and category's multiple of
  `other` opus, times its entrypoint's multiple. These two tables are what
  everything costs;
- per profile, the observations usable and left out by reason (`reset`,
  `saturated`, `decrease`, whole-number), the bins and the rise in them;
- the unfitted columns, with their tokens and share of list-price cost;
- for the model (the single-regime fit, ignoring the entrypoint) and two
  reference fits: parameters, root-mean-square residual in percent points, R², and each training profile's observed
  against predicted total rise. The reference fits are `per-model`, one
  constant per LLM model, and `proportional`, one constant overall, both in
  percent per dollar of list price, on the same bins and columns. They
  answer whether quota is simply API price, and they never reach the cost
  model;
- the bootstrap's resamples and how many of them did not converge;
- the model's coefficients in percent per million tokens, with their
  interval, and each divided by its list price: percent per dollar, the
  reference fits' unit. A model whose categories all show about the same
  figure is priced like the API; a category that stands apart is where it
  is not. An interval reaching zero marks a category the data cannot tell
  apart from another of the same model;
- bins with a rise and no logged tokens: consumption the logs do not hold
  (claude.ai, another machine);
- each `train = false` profile: the model applied to its bins, scaled by
  tier, with observed and predicted rise and the residual, and its tokens
  the cost model cannot cost (unfitted columns, models with no entry) with
  their share of list-price cost, so that the residual is not read as
  unlogged consumption when it is uncosted tokens;
- the entrypoint groups' tokens and share of list-price cost, then each
  group fit like the model fit, with: for the multiplier fits, the
  multipliers relative to `other` with a bin-bootstrap and a (profile,
  UTC day) block-bootstrap interval (`-` where a group has no tokens with
  a nonzero coefficient, or a category no `other` tokens to compare
  with), and how many resamples each interval leaves out because the
  multiplier is not identified in them, then the shared (`other`)
  coefficients; for the full split, the group columns left out, every
  coefficient with its interval and its ratio to the `other` column of
  the same model and category (each counting the resamples without the
  column's tokens it leaves out), the training bins with tokens in the column (flagged when
  fewer than its group has columns), and how many coefficients are 0 and
  how many intervals reach 0 — columns the data cannot estimate;
- the **out-of-sample** table: per fit, its parameters, in-sample R² and
  rmse, cross-validated SSR, rmse and R², and for each `train = false`
  profile observed less predicted rise and rmse, then the fit with the
  lowest cross-validated rmse.

**Cost model.**

```json
{"kind": "cost-model", "format": 1, "created": "…",
 "windows": {
  "seven_day": {
   "unit": "percent", "tier": "premium", "per_tokens": 1000000,
   "models": {
    "claude-opus-5-5": {"input": null, "cache_write_5m": 0.012, "cache_write_1h": 0.0,
                        "cache_read": 0.0004, "output": 0.05}},
   "fit": {"from": "…", "until": "…", "profiles": ["alpha"], "bins": 96,
           "bin_minutes": 60, "rmse": 0.21, "r2": 0.83,
           "form": "group multiplier", "entrypoint_group": "other",
           "intervals": {"claude-opus-5-5": {"cache_read": [0.0002, 0.0006]}}}}}}
```

The cost of a call in a window is, over the five categories, its tokens
times its model's coefficient divided by `per_tokens`, in `unit` of a
`tier` seat's quota for that window. Models are matched by the call
record's exact `model`. A `null` coefficient, or a model with no entry,
means not fitted: those tokens cost nothing in the sum and are to be
reported as uncosted. `intervals` is present when the bootstrap ran and
at least one resample converged. The coefficients are the group multiplier
fit's for `other`-entrypoint tokens (`form`, `entrypoint_group`), applied
to every call whatever its entrypoint: the model prices work as it runs
from now on, not past usage, and `cli` and `sdk-cli` calls are costed as
if run under a set label. Every coefficient is `null` when the training
bins have no `other` tokens: nothing then prices them, and the report says
so rather than pricing a pool of the other groups.

**Using the cost model.** `scripts/agent_usage.py` and
`scripts/cache_ttl_model.py` take `--cost-model [FILE]` (without a value,
the `cost-model.json` above) and `--window KEY` (default `seven_day`; a
usage error without `--cost-model`). Both then show quota figures beside
their dollar figures: percent of the stated tier's seat quota for that
window, whatever login the usage ran under. A caption names the cost model,
above the table in `agent_usage.py`, above the quota table in
`cache_ttl_model.py`, and on stderr with `--csv`. Tokens the cost model
does not cost, by the rule above, are in no quota figure and are listed on
stderr by model and category.

- `agent_usage.py` keeps its `cost $` column and adds `quota %` and
  `uncost` (the row's uncosted tokens); rows are ordered, and `share` and
  `pool%` computed, by quota. `--source ccc` costs ccc's audit log too,
  with one-hour cache writes booked as such.
- `cache_ttl_model.py` prints its list-price table as without the option,
  then a second table giving the same comparison in quota, with the same
  rows in the same order (by list price); the causes table gains a `1h
  saved %` column, and the CSV gains `actual_percent`, `ttl_1h_percent`,
  `ttl_5m_optimistic_percent`, `ttl_5m_pessimistic_percent`,
  `best_percent` and `left_out_requests`. Quota covers a request only when
  its model has coefficients for five-minute writes, one-hour writes and
  reads; other requests are in the dollar figures only, and their row's
  quota verdict (or causes entry's `1h saved %`) is marked `*`. The two
  verdicts of such a row are drawn from different requests; `--by
  agent,model` gives rows on which both measures cover the same requests.

Fast mode is not in the cost model: a fast request is costed like any
other. A cost-model file that is missing, unreadable or not a usable cost
model (another `kind` or `format`, no such window, a unit other than
`percent`, a coefficient that is negative or not a number) is exit 1,
before any log is read.

**Limits.**

- Consumption no session log holds (claude.ai, a machine outside the hosts
  file, requests never answered) shows as rise without tokens. The report
  counts bins where it is unmistakable; inside a busy bin it inflates the
  coefficients.
- Within a model, cache reads, cache writes and output rise together; the
  fit may put weight on one and none on another. The intervals show where.
- Whole-number readings (before the daemon logged one decimal), readings
  at 100 and resets are left out of the fit and kept in the dataset.
- A category with too few tokens to estimate, and a model without a list
  price, have no coefficient.

**Exit codes.** `quota_readings.py`: 1 when the poll directory is missing
or empty. `quota_dataset.py`: 1 on an unreadable or inconsistent input
(another manifest format, a missing host file, a bad record line, an empty
period, no quota reading in the period), with nothing written. `quota_fit.py`: 1 on an unreadable observations file or a window
that cannot be fitted (including a model or reference fit that does not
converge), with neither output written, or when an output cannot be
written; 2 on a profiles-file error. All three: 2 on a usage error.

## Development

For working on the templates, variants and the tool itself.

### Build a variant

```
uv run agentgen build review-chain
uv run agentgen build review-chain --out /path/to/dir
```

- A bare variant name resolves to `<root>/variants/<name>.toml`; a path is used
  as given. `--root` defaults to the current directory and must contain
  `templates/`, plus `variants/` when the variant is named rather than pathed.
- `--out` defaults to `<root>/build/<variant>/`. Every role is rendered and
  every check rule run before anything is written; a failure writes nothing.
- The output directory may be absent or empty. A build stamps it with an
  `.agentgen-build` marker; on a later build that marker is what allows the
  `*.md` in it to be cleared first, including stale harness overlays. A
  non-empty directory without the marker, or a marked directory holding
  anything but `*.md`, is an error.

Every role has a `<role>.md` definition. When a later allowed harness renders
a different body from the preferred/base render, agentgen also writes the
body-only `<role>.claude.md` or `<role>.codex.md` overlay.

### Layout

- `templates/roles/<role>.md.j2` — literal YAML frontmatter (keys intrinsic
  to the role: `description`, `toolsets`, `cache_ttl`, `codex_sandbox`) then
  a Jinja body.
- `templates/partials/*.md.j2` — shared fragments and macros the bodies include.
- `templates/toolsets.toml` — the Claude Code tool-set catalogue
  ([Tool sets](#tool-sets)).
- `variants/<name>.toml` — `[defaults]` frontmatter for every role, `[vars]`
  knobs the templates read, and one `[roles.<id>]` table per included role.
  Frontmatter precedence, later wins: role template, `[defaults]`,
  `[roles.<id>]`. `name` is always the role id, and a role id is lowercase
  letters, digits and `-`, as ccc's agent types are.
- `claude-hooks/` — Claude Code settings hooks, copied by hand and not part of
  any build: `no-pgrep-pkill.py` refuses Bash commands that run `pgrep` or
  `pkill`, and `no-detach.py` refuses Bash commands that detach a process
  with `&`, `nohup`, `setsid` or `disown` ([their README](claude-hooks/README.md)).

The `harness` policy may appear at the template, `[defaults]`, or role tier.
It accepts a scalar, comma-separated string, or list; entries are ordered, so
the first is allowed and preferred and later entries are allowed fallbacks.
Whole values replace earlier tiers. A blank value means the policy is absent
at that tier. After precedence is resolved, keys for every harness excluded by
the winning policy are removed automatically, including `model`, `effort`,
`cache_ttl`, `tools`, `toolsets`, `codex_model`, `codex_effort`, and
`codex_sandbox`. A more-specific
tier must override `harness` itself if it wants to allow that harness.
Template bodies receive `harness` for the current render and `harnesses` for
the effective ordered policy. Overlays are written
only when a later allowed harness's body differs from the preferred/base body.

### Tool sets

A role says what it may do, not which tools it holds: its `toolsets`
frontmatter names sets from `templates/toolsets.toml`, and the build emits
the Claude Code `tools` allowlist they grant. Claude Code treats that list as
exact — no other built-in tool and no MCP tool not named — and drops a name
it does not know without a word, so the catalogue is where every tool is
decided once.

The catalogue holds three tables:

- `[sets.<name>]` — `description` (required: what the set lets an agent do
  and why its tools travel together), `tools` (tool names, may be empty) and
  `include` (other set names, optional). A set grants its own tools plus
  everything its included sets grant, transitively. Set names follow the
  role-id grammar.
- `[withheld]` — `<tool> = "<reason>"` for every known built-in tool no set
  grants: the record that it was considered and why no role with a tool list
  gets it.
- `[denied]` — `<tool> = "<reason>"` for every built-in tool no role holds,
  unrestricted roles included: `Agent` and `RemoteTrigger`. A tool may be in
  only one of a set, `[withheld]` and `[denied]`; the table is optional, and
  a catalogue without it denies nothing.

`harmless` is always offered: every role that allows Claude and has a tool
list receives it, whether or not it names it. It grants `Read`, `WebFetch`
and `WebSearch`: a role that can read a file already reads untrusted text,
so every role reads the web too. It must exist, include no set and grant at least
one tool, since ccc reads an empty `tools` list as every tool. The `run` set
carries `Bash` with `TaskStop` and `Monitor`, so no role can start a
background process it cannot wait on and stop.

No role holds Claude Code's in-session subagent tool `Agent`, which
`[denied]` records with its reason: ccc neither routes nor audits what it
starts, and those subagents do not appear in `ccc status`. A role with a
tool list lacks it because the list omits it; an unrestricted role because
the build emits the `[denied]` tools as its `disallowed_tools` and ccc
passes them to Claude as `--disallowed-tools`. `SendMessage` and
`ListAgents` stay in `[withheld]`, so no role with a tool list holds them.

`toolsets: unrestricted` — the string, in place of a list — opts a role out
of a tool list: no `tools` key is emitted, and on Claude the role gets every
built-in tool but the `[denied]` ones, including any Claude Code adds later,
and every MCP server connected to the session. It is a word someone wrote,
never an omission; the shipped roles that use it are `freeform`'s lead and
six workers, the `project-burndown*` spike workers, and the designer's
`worker` in the review chains but `review-chain-lite` and in
`todo-burndown*`. It is accepted at
every tier like a list, so a variant can restrict an unrestricted template
role with a list at `[roles.<id>]`, or the reverse. Beside it, `tools`
extras are an error naming the role; another string is an error; a
catalogue set may not be named `unrestricted`.

`toolsets` is accepted at all three tiers under the usual precedence (later
wins, whole value replaces). `tools` stays accepted at the same tiers and
means individual extras: a withheld tool, or an `mcp__<server>__<tool>` name
the catalogue does not mention. After the tiers merge, for a role that allows
Claude, the emitted `tools` is `harmless` plus the closure of `toolsets` —
sets in catalogue order, each set's tools in its listed order — then the
extras in their given order, duplicates dropped; `toolsets` itself is never
emitted. The build fails, naming the role, on an unknown set name; an extra
that a set grants (name the set instead — `Bash` cannot be had without
`run`); an extra that is neither in the catalogue nor shaped like an MCP tool;
and a role that sets neither `toolsets` nor `tools`, which would get every
Claude Code tool and every MCP server. A role that excludes Claude drops
`toolsets` with its other Claude keys. A catalogue that breaks its own rules
— unknown keys, a blank description, an unknown or cyclic `include`, a tool
in two places — fails the build, naming the file and the item.

`disallowed_tools` — a list, accepted at all three tiers under the same
precedence — names Claude tools denied at launch: tools the catalogue
classifies, or MCP patterns at any grain (`mcp__*`, `mcp__<server>`,
`mcp__<server>__*`, `mcp__<server>__<tool>`). Anything else fails the build,
naming the role and the entry, since Claude Code ignores a name it does not
know and the entry would deny nothing. An unrestricted role emits the
`[denied]` tools in catalogue order, then its own entries; a role with a
tool list emits its own entries alone, and no key without them — its list
may name a whole server (`mcp__forgejo`) and the deny one of that server's
tools, and a deny of a tool its list does not grant is harmless. Duplicates
are dropped. ccc passes the list as `--disallowed-tools`.

`allowed_mcp_servers` — a list, accepted at the same three tiers — names
the MCP servers Claude Code may load for the role, where `disallowed_tools`
takes tool names and patterns. Entries are configured server names
(letters, digits, `-` and `_`), and anything else fails the build; `[]`
loads no server, and is emitted as written. ccc passes it as
`allowedMcpServers` in its `--settings`. Whenever it is set, every
claude.ai connector is dropped, since a connector's name is not a valid
entry; some servers skip Claude Code's allowlist check and load anyway,
which `disallowed_tools: [mcp__*]` covers. The two compose: an allowed
server's tool can still be denied by name. To allow individual MCP tools
instead, give the role a tool list naming them
(`mcp__<server>__<tool>`). Both keys are Claude keys: a role that excludes
Claude drops them.

A root without `templates/toolsets.toml` builds as before: `tools` and
`disallowed_tools` pass through unchanged, and `toolsets` is an error.

When Claude Code changes its tools — after every upgrade:

1. Classify every new tool in a set, in `[withheld]` or in `[denied]`. A harmless one goes
   in `harmless` and reaches every role with that one edit.
2. Update any renamed tool names.
3. Run the probe test ([Tests](#tests)), which asks the installed Claude
   Code for its inventory and for what each emitted role list actually
   registers.

The catalogue is flat. When Claude Code's allowlist drops one listed tool
because of another — as `Bash` drops `Grep` and `Glob` — the probe finds it,
and the catalogue records it as data: the tool is withheld with the reason,
or moved out of the set that brings it beside the other. `resolve` applies no
such rule.

### Checks

Rendered definitions are validated against ccc's contract before writing: the
accepted frontmatter key set, `name` equal to the file stem, a non-empty
description, a model for every allowed harness, the per-harness effort
vocabularies, the prompt-cache TTL values (`5m`, `1h`), the sandbox values,
and body size (ccc's
[Agent definitions](https://github.com/rnortman/ccc#agent-definitions)).
Body size and spawn-reference checks apply to every emitted body, including
overlays; an overlay may not begin with a frontmatter fence. One rule is
ours: every `ccc run <role>` or `ccc launch <role>` spawn reference in a
rendered body must name a role the variant includes.

### Tests

```
uv run pytest
```

`tests/test_golden.py` builds every shipped variant and asserts against the
emitted files. With a `ccc` it also checks routing refusal and the selected
`prompt=` file, as well as, for the Codex route, the resolved model, effort,
and sandbox, for the Claude route the resolved `cache_ttl` — under a site
config that turns `[claude] force_1h_cache_on_subscription` off when the ccc
knows that key (0.15.0 and newer), so the check reads the definition's TTL
rather than ccc's subscription rule ([Prompt-cache TTL](#prompt-cache-ttl))
— and that `ccc
which` reports `agents config:` on stderr. The `ccc` is the binary
`AGENTGEN_CCC` names when it is set (a path that is no executable file fails
the test), and otherwise the one on `PATH`; to test against a ccc checkout
without installing it, `cargo build` there and point `AGENTGEN_CCC` at
`target/debug/ccc`. For each role carrying `disallowed_tools` it also checks
that `ccc which --json` reports the emitted list. Without a `ccc`, or with
one that predates `cache_ttl` (0.6.2 and older) or `disallowed_tools`
(0.13.0 and older), that test is skipped, saying which. Set
`AGENTGEN_REQUIRE_CCC=1` wherever a current `ccc` is expected, and any such
skip becomes a failure instead. The
`todo-triage` contract test runs the real `allthechanges --json todo query`
and is skipped when `allthechanges` is not on `PATH`;
`AGENTGEN_REQUIRE_ALLTHECHANGES=1` makes that a failure. No version is
pinned: a failure on a newer binary is the signal its report shape moved.
Bash switcher
tests use Bash when available; set `AGENTGEN_REQUIRE_BASH=1` to make missing
Bash a failure.

`AGENTGEN_PROBE_CLAUDE=1` runs the tool-set probe in
`tests/test_toolsets.py`, which is otherwise skipped: it costs model calls
(Haiku), so CI never runs it. It launches the installed `claude` once with no
tool list and fails on any built-in tool the catalogue does not classify, then
once per distinct `tools` list the shipped variants emit (MCP names removed)
and fails on any name Claude Code does not register. With the variable set, a
missing `claude` is a failure. Run it after every Claude Code upgrade.

### Hooks and checks

Run `make setup-hooks` once per clone: it points git at `.githooks/`, whose
pre-commit hook runs `brenn-scrub staged` and then `make check` (`uv run
pytest` and `brenn-scrub init --check`). Both need
[`brenn-scrub`](https://crates.io/crates/brenn-scrub) on `PATH` (`cargo
install --locked brenn-scrub`) and the `gitleaks` release it pins;
`setup-hooks` says what is missing. CI runs the tests without `ccc`, so the
ccc-backed assertions are skipped there and listed in the run's summary.
Locally they run wherever a `ccc` that knows `cache_ttl` is on `PATH` or
named by `AGENTGEN_CCC`, the pre-commit hook included, and skip where there
is none; `AGENTGEN_REQUIRE_CCC=1` ([Tests](#tests)) turns that skip into a
failure.
ccc's own [Development](https://github.com/rnortman/ccc#development)
section has the same layout.

### Changelog

Entries go under `## Unreleased` in `CHANGELOG.md`, written for an operator
who upgrades: what changed for them and what they must do, not a commit log.
