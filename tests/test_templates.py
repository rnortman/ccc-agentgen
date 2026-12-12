"""Contract and content checks over the shipped templates/ tree.

Every role template is rendered against three synthetic variants — one naming
all of them with the forester deciding, the same with the forester advising,
and one lite shape that drops optional stages — so a template is covered here
from the moment it exists, in both the full and the pruned shape.
"""

from __future__ import annotations

import itertools
import re
from pathlib import Path

import pytest

from agentgen import AgentGenError
from agentgen.check import check_all, spawn_references
from agentgen.model import UNRESTRICTED, Variant
from agentgen.render import make_environment, parse_frontmatter, render_variant, split_frontmatter
from agentgen.toolsets import load_catalogue
from conftest import (
    DEFAULT_CHECK,
    DEFAULTS_RULE,
    DRIVERS,
    OWNER_NOTES_LABEL,
    PROVENANCE_PARTIAL_SENTINEL,
    SPAWNING_PARTIAL_SENTINEL,
    VERBATIM_PARTIAL_SENTINEL,
    role_template_ids,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = REPO_ROOT / "templates"

# Knobs every shipped template may read. StrictUndefined turns a template that
# reads anything else into a failure of this test.
ALL_VARS = {
    "increment_target_min": 500,
    "increment_target_max": 700,
    "increment_stop_lines": 1200,
    "round_cap_lines": 4000,
    "pr_target_lines": 1000,
    "pr_max_lines": 2000,
    "max_increments": 5,
    "designer_spawns_explorers": True,
    "plan_target_min": 400,
    "plan_target_max": 800,
    "unit_retry_cap": 2,
    "forester_autonomy": "decide",
    "forester_gates": ["design", "triage", "scan", "ship"],
    "forester_gate_rounds": 2,
    "cycle_target_lines": 4000,
    "user_proxy_stops_per_cycle": 3,
    "user_proxy_answers_per_stop": 2,
}

# Roles the lite shape drops, exercising the `{% if "<id>" in roles %}` pruning
# and the designer's self-exploring branch. The planner/coder trio goes too, so
# the lite shape renders the implementer loop and the full shape the split one.
LITE_DROPPED = (
    "eli5-explainer",
    "prepass-reviewer",
    "workflow-scanner",
    "explorer",
    "planner",
    "coder",
    "coder-supervisor",
)

# Claude-Code mechanics and tool names that must not reach a rendered body:
# one body serves both harnesses, so everything in it has to be harness-neutral.
FORBIDDEN = (
    "<invoke",
    "function_calls",
    "subagent_type",
    "run_in_background",
    "background",
    "foreground",
    "SendMessage",
    "Read tool",
    "Edit tool",
    "Write tool",
)

# `{% if "<role-id>" in roles %}` — the modularity primitive, in template source.
ROLE_GUARD_RE = re.compile(r'"([a-z][a-z0-9-]*)"\s+in\s+roles')

# `{% include "partials/x.md.j2" %}`, `{% from "partials/x.md.j2" import … %}`.
PARTIAL_REF_RE = re.compile(r'["\']partials/([a-z0-9.-]+\.md\.j2)["\']')


def role_ids() -> list[str]:
    return role_template_ids(TEMPLATES)


def render(ids: list[str], *, base_vars: dict = ALL_VARS, **var_overrides) -> list:
    variant = Variant(
        name="synthetic",
        defaults={
            "model": "claude-opus-5-5[1M]",
            "effort": "medium",
            "codex_model": "gpt-5.6-sol",
            "codex_effort": "medium",
        },
        vars={**base_vars, **var_overrides},
        roles={rid: {} for rid in ids},
    )
    return render_variant(TEMPLATES, variant)


@pytest.fixture(scope="module")
def full():
    return render(role_ids())


@pytest.fixture(scope="module")
def lite():
    ids = [rid for rid in role_ids() if rid not in LITE_DROPPED]
    return render(ids, designer_spawns_explorers=False)


@pytest.fixture(scope="module")
def advise():
    """The forester briefs the user, so the design gate renders the ELI5 too."""
    return render(role_ids(), forester_autonomy="advise")


@pytest.fixture(scope="module")
def stack():
    """The lite shape as a PR stack: the assembler instead of the changelog-author,
    so the self-scoping loop renders its stack branches. No pr-liaison: that
    role turns the stack into a follow-up cycle, which the golden builds cover.
    """
    ids = [rid for rid in role_ids() if rid not in LITE_DROPPED and rid not in ("changelog-author", "pr-liaison")]
    return render(ids, designer_spawns_explorers=False)


@pytest.fixture(scope="module", params=["full", "lite", "advise", "stack"])
def rendered(request):
    return request.getfixturevalue(request.param)


def test_stack_shape_renders_the_assembly(stack):
    assert "pr-assembler" in {role.id for role in stack}
    orchestrator = _body(stack, "orchestrator")
    assert "### Assembly check" in orchestrator
    assert "`ccc run pr-assembler`" in orchestrator
    assert "pr-done" in _body(stack, "implementer")


def test_stack_orchestrator_works_on_its_own_branch(stack):
    stacked = _body(stack, "orchestrator")
    flat = " ".join(stacked.split())
    for phrase in (
        "the work branch `<prefix>/<request slug>-stack-work` with a branch prefix,"
        " `<request slug>-stack-work` without, created at setup",
        "The **request slug** is the working dir's basename",
        "A detached HEAD is no stop",
        "a rebase in progress at setup",
        "`git checkout --no-track -b <name>`",
        "quote git's error and the name",
        "`git checkout <bn> && git branch -d <branch>`",
        "work branch <branch> at <HEAD>",
        "a branch HEAD was found on stays where it is",
        "Name that branch as moved",
        "a work branch that could not be created at setup",
    ):
        assert phrase in flat, phrase
    for phrase in (
        "ask the user which branch",
        "pushed to origin",
        "`git symbolic-ref --short HEAD` at setup",
        "that branch is now **branch**",
        "a detached HEAD at setup",
    ):
        assert phrase not in flat, phrase
    setup = flat[flat.index("### Setup") : flat.index("### Design")]
    assert setup.index("sidecar repository") < setup.index("**Work branch**")
    assert setup.index("--git-path rebase-merge") < setup.index("**Work branch**")


def test_every_role_template_renders(full):
    assert [role.id for role in full] == role_ids()
    for role in full:
        assert role.body.strip(), role.id


def test_rendered_roles_pass_the_ccc_contract(rendered):
    result = check_all(rendered)
    assert result.errors == []
    assert result.warnings == []


def test_every_role_template_declares_workspace_write(rendered):
    """The synthetic variant sets no `codex_sandbox`, so only the template can.

    The golden build asserts the resolved value, which the shipped `[defaults]`
    supply; this one is the template tier, where `read-only` would deny a
    third-party variant's roles the artifact write they all make. A
    Claude-only role carries no Codex keys at all.
    """
    for role in rendered:
        if "codex" not in role.harnesses:
            assert "codex_sandbox" not in role.frontmatter, role.id
            continue
        assert role.frontmatter.get("codex_sandbox") == "workspace-write", role.id


def test_bodies_are_harness_neutral(rendered):
    """Guard only bodies Codex can receive; Claude-only roles and Claude overlays are exempt."""
    for role in rendered:
        if "codex" not in role.harnesses:
            continue
        body = role.body_for("codex")
        for token in FORBIDDEN:
            assert token not in body, f"{role.id}: {token}"


def test_role_guards_name_roles_that_exist():
    """`{% if "<id>" in roles %}` is silently False on a typo; nothing else checks it."""
    ids = set(role_ids())
    guarded = set()
    for path in (TEMPLATES / "roles").glob("*.md.j2"):
        guarded |= set(ROLE_GUARD_RE.findall(path.read_text(encoding="utf-8")))
    assert guarded, "no role guards found; the pattern moved"
    assert guarded <= ids, f"guards naming no role template: {sorted(guarded - ids)}"


def test_every_partial_is_included_somewhere():
    """A partial nothing includes is never compiled, so it can rot unnoticed."""
    referenced = set()
    for path in list((TEMPLATES / "roles").glob("*.md.j2")) + list(
        (TEMPLATES / "partials").glob("*.md.j2")
    ):
        referenced |= set(PARTIAL_REF_RE.findall(path.read_text(encoding="utf-8")))
    on_disk = {p.name for p in (TEMPLATES / "partials").glob("*.md.j2")}
    assert referenced - on_disk == set(), "includes naming no partial"
    assert on_disk - referenced == set(), "partials nothing includes"


def test_user_directives_partial_is_included_only_by_the_drivers():
    """Only an interactive driver has a user to take directives from."""
    including = {
        path.name.removesuffix(".md.j2")
        for path in list((TEMPLATES / "roles").glob("*.md.j2"))
        + list((TEMPLATES / "partials").glob("*.md.j2"))
        if "user-directives.md.j2" in PARTIAL_REF_RE.findall(path.read_text(encoding="utf-8"))
    }
    assert including == DRIVERS


# Every role that reads a workflow document weighs it by its author. Drivers
# read no artifact; explorer, coder, comment-rewriter and site-remover read
# code and tool output only; the triage-clerk holds no opinion to write down.
PROVENANCE_READERS = {
    "designer",
    "design-reviewer",
    "forester",
    "commentator",
    "big-picture-reviewer",
    "triage-forester",
    "scope-planner",
    "cycle-digester",
    "cycle-retrospective",
    "experimenter",
    "sketcher",
    "contrarian",
    "spike-contrarian",
    "scope-reviewer",
    "architect",
    "architecture-reviewer",
    "user-proxy",
    "judge",
    "workflow-scanner",
    "eli5-explainer",
    "changelog-author",
    "pr-assembler",
    "pr-liaison",
    "planner",
    "implementer",
    "coder-supervisor",
    "prepass-reviewer",
    "citizen-reviewer",
    "tracer-reviewer",
    "test-reviewer",
    "code-reviewer",
}


def test_provenance_partial_is_included_by_every_reader():
    including = {
        path.name.removesuffix(".md.j2")
        for path in (TEMPLATES / "roles").glob("*.md.j2")
        if "provenance.md.j2" in PARTIAL_REF_RE.findall(path.read_text(encoding="utf-8"))
    }
    assert including == PROVENANCE_READERS
    assert not including & (DRIVERS | {"explorer", "coder", "comment-rewriter", "site-remover"})
    skeptics = {
        path.name.removesuffix(".md.j2")
        for path in (TEMPLATES / "roles").glob("*.md.j2")
        if "skepticism.md.j2" in PARTIAL_REF_RE.findall(path.read_text(encoding="utf-8"))
    }
    assert skeptics <= PROVENANCE_READERS, "skepticism points at **Who wrote it**"


def test_provenance_partial_renders_once_in_every_reader(rendered):
    for role in rendered:
        body = _body(rendered, role.id)
        count = body.count(PROVENANCE_PARTIAL_SENTINEL)
        assert count == (1 if role.id in PROVENANCE_READERS else 0), role.id
        if count:
            assert "by whatever means your role gives you" in body, role.id


def test_every_role_renders_the_verbatim_rule_once(rendered):
    """Covers every role with no allow-list: `rendered` must span all of
    `role_ids()`, so a new role without the include fails here."""
    for role_id in {role.id for role in rendered}:
        body = _body(rendered, role_id)
        assert body.count(VERBATIM_PARTIAL_SENTINEL) == 1, role_id
        assert body.count("## Quote, never paraphrase") == 1, role_id
        assert body.count("points outside itself") == 1, role_id


# Roles that write or judge a request or a design, and so must know what ships.
SHIP_SHAPE_READERS = (
    "designer", "design-reviewer", "forester", "triage-forester", "sketcher",
)


@pytest.mark.parametrize("shape", ["full", "lite", "advise", "stack"])
def test_ship_shape_names_what_the_cycle_ships(request, shape):
    rendered = request.getfixturevalue(shape)
    present = {role.id for role in rendered}
    for role_id in SHIP_SHAPE_READERS:
        if role_id not in present:
            continue
        body = _body(rendered, role_id)
        assert body.count("## What this cycle ships") == 1, (shape, role_id)
        if _shape(present).stack:
            assert "one commit per PR" in body, (shape, role_id)
        else:
            assert "one commit" in body and "one commit per PR" not in body, (shape, role_id)
            assert (
                "under a branch prefix, the branch the cycle creates in that repository"
                in " ".join(body.split())
            ), (shape, role_id)


@pytest.mark.parametrize("shape", ["full", "lite", "advise", "stack"])
def test_ship_shape_renders_only_in_its_readers(request, shape):
    for role in request.getfixturevalue(shape):
        if role.id not in SHIP_SHAPE_READERS:
            assert "## What this cycle ships" not in role.body, (shape, role.id)


USER_DECISION_PHRASES = (
    "\"The user's decision\", \"the user's call\", \"the user decides\", \"the user may overrule later\","
    " \"for the user's next planning stop\""
)
DEFERRAL_PHRASES = (
    '"Later", "the next cycle", "a cycle of its own if wanted", "a roadmap item", "the next planning'
    ' stop", "the plan carries it", "the state carries it", "the user may overrule at a later gate"'
)


def test_whose_ruling_keeps_its_phrase_lists(full, advise):
    """The two phrase lists render in **Whose ruling** exactly as written there,
    under both autonomies, and the cycle digester reads the same lists.
    """
    for rendered in (full, advise):
        body = _body(rendered, "forester")
        section = " ".join(body[body.index("## Whose ruling") :].split("\n## ", 1)[0].split())
        assert f"{USER_DECISION_PHRASES} name only a thing the user said" in section
        assert f"- A deferral is a need. {DEFERRAL_PHRASES} — each leaves a thing undone" in section
        digester = _body(rendered, "cycle-digester")
        assert "## Whose ruling" not in digester
        assert f"dir: {DEFERRAL_PHRASES}, and any sentence that says the same" in digester
        assert f"decides: {USER_DECISION_PHRASES}, \"for the user\"" in digester


def test_designer_spawning_a_role_the_variant_dropped_is_caught():
    """The var and the role set can disagree; rule 4 has to make that loud."""
    ids = [rid for rid in role_ids() if rid != "explorer"]
    result = check_all(render(ids, designer_spawns_explorers=True))
    assert any("designer.md" in e and "explorer" in e for e in result.errors), result.errors


def test_clerk_without_an_explorer_spawns_nobody():
    """Dropping the explorer has to take the clerk's spawning text with it."""
    ids = [rid for rid in role_ids() if rid != "explorer"]
    rendered = render(ids, designer_spawns_explorers=False)
    clerk = next(role for role in rendered if role.id == "triage-clerk")
    assert spawn_references(clerk.body) == set()
    assert SPAWNING_PARTIAL_SENTINEL not in clerk.body
    assert "review-exploration-" not in clerk.body
    assert "more investigation than" in clerk.body
    assert "as a `retriage` note" in clerk.body
    result = check_all(rendered)
    assert result.errors == []


def test_designer_experiments_follow_the_worker(lite):
    """The worker brings the **Experiments** section and the spawning text."""
    designer = _body(lite, "designer")
    assert spawn_references(designer) == {"worker"}
    assert SPAWNING_PARTIAL_SENTINEL in designer
    assert "## Experiments" in designer

    for spawns_explorers in (False, True):
        ids = [rid for rid in role_ids() if rid != "worker" and (spawns_explorers or rid != "explorer")]
        rendered = render(ids, designer_spawns_explorers=spawns_explorers)
        designer = _body(rendered, "designer")
        assert "## Experiments" not in designer
        assert "ccc run worker" not in designer
        assert "experiment-<N>" not in designer
        assert (SPAWNING_PARTIAL_SENTINEL in designer) == spawns_explorers
        assert ("**Your failure route**" in designer) == spawns_explorers
        assert "worker" not in designer
        assert "experiment" not in designer
        assert not [e for e in check_all(rendered).errors if e.startswith("designer")]


def _shape(role_ids):
    """The variant shape every template imports, evaluated for a role set."""
    template = make_environment(TEMPLATES).get_template("partials/shape.md.j2")
    return template.make_module({"roles": sorted(role_ids)})


SHAPE_PREDICATE_RE = re.compile(r"""['"](planner|pr-assembler)['"]\s+(not\s+)?in\s+roles""")


def test_shape_partial_owns_the_variant_shape():
    """No template re-derives the shape from the role set."""
    for path in TEMPLATES.rglob("*.md.j2"):
        if path.name == "shape.md.j2":
            continue
        text = path.read_text(encoding="utf-8")
        assert not SHAPE_PREDICATE_RE.search(text), path.name
    assert _shape({"pr-assembler"}).stack
    assert not _shape({"pr-assembler", "planner"}).stack
    assert _shape({"planner"}).split


def _body(rendered, role_id: str) -> str:
    return " ".join(next(role for role in rendered if role.id == role_id).body.split())


def test_forester_defaults_rule_only_when_deciding(full, advise):
    assert DEFAULTS_RULE in _body(full, "forester")
    advising = _body(advise, "forester")
    assert DEFAULTS_RULE not in advising
    assert "userproxy" not in advising


def test_project_driver_reads_its_stop_cap_from_the_knob(full):
    """The cap the driver states is the variant's knob, not a number in the template."""
    assert "and `P` is below 3" in _body(full, "project-orchestrator")
    capped = _body(render(role_ids(), user_proxy_stops_per_cycle=7), "project-orchestrator")
    assert "and `P` is below 7" in capped
    assert "and `P` is below 3" not in capped


def test_burndown_driver_reads_its_stop_cap_from_the_knob(full):
    """The burndown driver's per-unit cap on user proxy answers is the
    variant's knob, not a number in the template."""
    assert "while `P` is under 3," in _body(full, "burndown-orchestrator")
    capped = _body(render(role_ids(), user_proxy_stops_per_cycle=6), "burndown-orchestrator")
    assert "while `P` is under 6," in capped
    assert "while `P` is under 3," not in capped


def test_cycle_driver_reads_its_answer_cap_from_the_knob(full):
    """The cycle orchestrator's per-stop cap on user proxy answers is the
    variant's knob, not a number in the template."""
    assert "when **proxy answers** has reached 2." in " ".join(_body(full, "orchestrator").split())
    capped = " ".join(_body(render(role_ids(), user_proxy_answers_per_stop=5), "orchestrator").split())
    assert "when **proxy answers** has reached 5." in capped
    assert "when **proxy answers** has reached 2." not in capped


def test_designer_default_and_owner_notes_render(full, advise):
    for rendered in (full, advise):
        designer = _body(rendered, "designer")
        assert "**Default**" in designer
        assert "**No default**" in designer
        assert OWNER_NOTES_LABEL in designer
        assert OWNER_NOTES_LABEL in _body(rendered, "orchestrator")
        assert DEFAULT_CHECK in _body(rendered, "design-reviewer")


def test_forestry_drift_names_the_assessment(rendered):
    """A departure the assessment declared and the gate ruled on is not drift."""
    body = _body(rendered, "forester")
    assert "**Request assessment** declared" in body
    assert "launders nothing" in body


TASKSTOP_SENTENCE = "Stopping a background `ccc run` or `ccc resume` with TaskStop is no exception"


def _template_frontmatter(role_id: str) -> dict:
    path = TEMPLATES / "roles" / f"{role_id}.md.j2"
    front, _ = split_frontmatter(path.read_text(encoding="utf-8"), path.name)
    return parse_frontmatter(front, path.name)


# The only role templates that opt out of a tool list.
UNRESTRICTED_TEMPLATES = {"lead", "worker", "worker-high", "worker-haiku", "worker-sonnet", "worker-opus", "worker-fable"}


def test_every_role_template_declares_toolsets_not_tools():
    catalogue = load_catalogue(TEMPLATES)
    assert catalogue is not None
    names = {toolset.name for toolset in catalogue.sets}
    unrestricted = set()
    for rid in role_ids():
        front = _template_frontmatter(rid)
        assert "tools" not in front, rid
        if front.get("toolsets") == UNRESTRICTED:
            unrestricted.add(rid)
            continue
        assert isinstance(front.get("toolsets"), list), rid
        assert set(front["toolsets"]) <= names, rid
    assert unrestricted == UNRESTRICTED_TEMPLATES


# What each shipped built-in set must keep granting, includes counted. A floor,
# not an exact list: a tool added to a set passes, a tool lost from one fails.
SET_FLOORS = {
    "harmless": {"Read", "WebFetch", "WebSearch"},
    "write": {"Write"},
    "edit": {"Write", "Edit", "NotebookEdit"},
    "run": {"LSP", "Bash", "TaskStop", "Monitor"},
}


def test_every_role_template_keeps_its_sets_floor():
    catalogue = load_catalogue(TEMPLATES)
    assert catalogue is not None
    for rid in role_ids():
        toolsets = _template_frontmatter(rid)["toolsets"]
        if toolsets == UNRESTRICTED:
            continue
        floor = set().union(SET_FLOORS["harmless"], *(SET_FLOORS.get(name, set()) for name in toolsets))
        assert floor <= set(catalogue.resolve(rid, toolsets, None)), rid


def test_spawning_roles_forbid_taskstop_on_a_ccc_launch_on_claude_only(full):
    spawning = [role for role in full if SPAWNING_PARTIAL_SENTINEL in role.body_for(role.harnesses[0])]
    assert spawning
    for role in spawning:
        for harness in role.harnesses:
            flat = " ".join(role.body_for(harness).split())
            assert (TASKSTOP_SENTENCE in flat) == (harness == "claude"), (role.id, harness)


def test_experimenter_stops_what_it_started():
    role = next(role for role in render(["experimenter"]) if role.id == "experimenter")
    for harness in role.harnesses:
        flat = " ".join(role.body_for(harness).split())
        launch = flat[flat.index("## Processes you start") : flat.index("## The spike")]
        assert "is one you can stop again yourself" in launch, harness
        assert "stopped with that same tool (`docker stop <name>`)" in launch, harness
        claude_launch = "Start it as a background task (`run_in_background: true`), never with `&`, `nohup` or `setsid`"
        assert (claude_launch in launch) == (harness == "claude"), harness
        assert "(**Exploring**)" not in flat, harness
        assert "A `ccc` launch is not a process of this section" in launch, harness
        step = flat[flat.index("8. **Leave every repository as found.**") :]
        assert "Then stop every process the spike started that is still running" in step, harness
        assert "each detached one with the tool that started it" in step, harness
        assert "record in the log what was stopped" in step, harness
        assert ("each background task with TaskStop," in step) == (harness == "claude"), harness


EXPERIMENTER_OPTIONAL = ("worker-high", "worker-haiku", "worker-sonnet", "worker-opus", "explorer")
MENU_ROW_RE = re.compile(r"^\| ([a-z][a-z0-9-]*) \|", re.MULTILINE)


@pytest.mark.parametrize(
    "present",
    [
        frozenset(subset)
        for n in range(len(EXPERIMENTER_OPTIONAL) + 1)
        for subset in itertools.combinations(EXPERIMENTER_OPTIONAL, n)
    ],
    ids=lambda present: "+".join(sorted(present)) or "none",
)
def test_experimenter_menu_names_only_the_roles_present(present):
    """The required `worker` and `spike-contrarian` plus any subset of the
    optional roles: both tables list exactly those, and the body names no
    optional role the variant lacks."""
    ids = ["experimenter", "worker", "spike-contrarian", *sorted(present)]
    role = next(role for role in render(ids) if role.id == "experimenter")
    expected = {"worker", "spike-contrarian"} | present
    for harness in role.harnesses:
        body = role.body_for(harness)
        where = f"{sorted(present)}/{harness}"
        menu = body[body.index("## The menu") : body.index("## Subagents")]
        tables = menu.split("`OK` with one of these results")
        assert len(tables) == 2, where
        for table in tables:
            assert set(MENU_ROW_RE.findall(table)) == expected, where
        assert spawn_references(body) == {"worker", "spike-contrarian"}, where
        for absent in set(EXPERIMENTER_OPTIONAL) - present:
            assert f"`{absent}`" not in body, f"{where}: {absent}"
            assert f"| {absent} |" not in body, f"{where}: {absent}"
        if "explorer" not in present:
            assert re.search(r"\bexplorers?\b", body) is None, where
        flat = " ".join(body.split())
        if present & {"worker-haiku", "worker-sonnet", "worker-opus"}:
            unpinned = (
                "`worker` and `worker-high` run" if "worker-high" in present else "`worker` runs"
            )
            assert (
                f"The model-pinned workers run only on Claude. {unpinned} on whichever harness ccc"
                " picks." in flat
            ), where
        else:
            assert "The model-pinned workers" not in body, where
        assert re.search(r"^- Every worker is unrestricted\.", body, re.MULTILINE), where


def test_no_role_body_names_the_glob_tool(full):
    """Claude Code drops Glob beside Bash; no role receives it."""
    for role in full:
        for harness in role.harnesses:
            assert "Glob" not in role.body_for(harness), (role.id, harness)


FINDINGS_ARGS = 'categories="`x-`", examples="`x-one`", consequence="what breaks."'


def _findings(extra: str = "") -> str:
    source = (
        '{% from "partials/findings.md.j2" import findings %}'
        f"{{{{ findings({FINDINGS_ARGS}{extra}) }}}}"
    )
    return make_environment(TEMPLATES).from_string(source).render()


def test_findings_default_names_the_judge():
    text = " ".join(_findings().split())
    assert "deweighted by the judge" in text
    assert "The judge does severity." in text
    assert "it lets the orchestrator skip a responder and judge with nothing to do" in text
    assert _findings() == _findings(", judged=true")


def test_findings_unjudged_names_no_judge_responder_or_orchestrator():
    text = " ".join(_findings(", judged=false").split())
    for word in ("judge", "responder", "orchestrator"):
        assert word not in text.lower(), word
    assert "deweighted by whoever launched you" in text
    assert "Whoever launched you does severity." in text
    assert "it tells whoever launched you there is nothing to act on" in text


def test_contrarian_with_a_sketcher_keeps_the_triage_desk(full):
    (role,) = [r for r in full if r.id == "contrarian"]
    body = role.body_for(role.harnesses[0])
    assert "triage sketch" in body
    assert "**The cluster**" in body
    assert "**Not checked**" not in body
