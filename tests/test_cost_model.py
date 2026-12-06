from __future__ import annotations

import copy
import importlib
import json
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"

sys.path.insert(0, str(SCRIPTS))
cm = importlib.import_module("cost_model")

OPUS = "claude-opus-5-5"
SONNET = "claude-sonnet-5-5"
CREATED = "2026-12-06T12:52:15.210008Z"
DOC = {
    "kind": "cost-model", "format": 1, "created": CREATED,
    "windows": {
        "seven_day": {
            "unit": "percent", "tier": "premium", "per_tokens": 1_000_000,
            "models": {
                OPUS: {"input": None, "cache_write_5m": 0.6, "cache_write_1h": 0.5,
                       "cache_read": 0.05, "output": 3.0},
                SONNET: {"input": None, "cache_write_5m": 0.3, "cache_write_1h": None,
                         "cache_read": 0.02, "output": 1},
            },
            "fit": {"r2": 0.9},
        },
        "five_hour": {"unit": "percent", "tier": "premium", "per_tokens": 1_000_000, "models": {}},
    },
}


def write(tmp_path: Path, doc) -> Path:
    path = tmp_path / "cost-model.json"
    path.write_text(doc if isinstance(doc, str) else json.dumps(doc))
    return path


def edited(edit) -> dict:
    doc = copy.deepcopy(DOC)
    edit(doc)
    return doc


def window(doc) -> dict:
    return doc["windows"]["seven_day"]


def test_load_returns_the_window(tmp_path):
    path = write(tmp_path, DOC)
    cw = cm.load(path)
    assert (cw.path, cw.created, cw.window, cw.unit, cw.tier, cw.per_tokens) == (
        path, CREATED, "seven_day", "percent", "premium", 1_000_000)
    assert cw.models[OPUS]["output"] == 3.0
    assert cw.models[SONNET]["cache_write_1h"] is None
    assert cw.coefficient(SONNET, "output") == 1.0
    assert cw.coefficient(SONNET, "input") is None
    assert cw.coefficient("claude-haiku-5-5", "output") is None
    assert cm.load(path, "five_hour").models == {}
    assert cw.caption() == (f"quota %: percent of a premium seat's seven_day quota, "
                            f"by the cost model created {CREATED} ({path})")


def test_default_path_follows_xdg_state_home(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    assert cm.default_path() == tmp_path / "state" / "ccc-agentgen" / "cost-model.json"


def test_cost_sums_costed_categories_and_returns_the_rest(tmp_path):
    cw = cm.load(write(tmp_path, DOC))
    tokens = {"input": 100, "cache_write_5m": 2_000_000, "cache_write_1h": 1_000_000,
              "cache_read": 0, "output": 500_000}
    quota, uncosted = cw.cost(OPUS, tokens)
    assert quota == pytest.approx(2 * 0.6 + 0.5 + 0.5 * 3.0)
    assert uncosted == {"input": 100}
    quota, uncosted = cw.cost(SONNET, tokens)
    assert quota == pytest.approx(2 * 0.3 + 0.5 * 1)
    assert uncosted == {"input": 100, "cache_write_1h": 1_000_000}
    quota, uncosted = cw.cost("claude-haiku-5-5", tokens)
    assert quota == 0.0
    assert uncosted == {"input": 100, "cache_write_5m": 2_000_000, "cache_write_1h": 1_000_000,
                        "output": 500_000}


def test_cost_honours_per_tokens(tmp_path):
    cw = cm.load(write(tmp_path, edited(lambda d: window(d).update(per_tokens=1000))))
    quota, _ = cw.cost(OPUS, {"output": 2000})
    assert quota == pytest.approx(6.0)


def test_category_tokens_reads_one_attribute_per_category():
    sl = importlib.import_module("session_log")
    req = sl.Request("m", "r", None, OPUS, input=1, cache_write_5m=2, cache_write_1h=3,
                     cache_read=4, output=5)
    assert cm.category_tokens(req) == {"input": 1, "cache_write_5m": 2, "cache_write_1h": 3,
                                       "cache_read": 4, "output": 5}
    with pytest.raises(AttributeError):
        cm.category_tokens(object())


def test_unknown_keys_ignored_and_empty_models_loads(tmp_path):
    def edit(d):
        d["extra"] = [1]
        window(d)["later"] = {"x": 1}
        window(d)["models"][OPUS]["fast"] = "anything"
        window(d)["models"] = {OPUS: window(d)["models"][OPUS]}
    cw = cm.load(write(tmp_path, edited(edit)))
    assert set(cw.models) == {OPUS} and set(cw.models[OPUS]) == set(cm.CATEGORIES)
    cw = cm.load(write(tmp_path, edited(lambda d: window(d).update(models={}))))
    assert cw.cost(OPUS, {"output": 5}) == (0.0, {"output": 5})


def test_created_absent_is_none(tmp_path):
    cw = cm.load(write(tmp_path, edited(lambda d: d.pop("created"))))
    assert cw.created is None


def _set(path, value):
    def edit(d):
        target = d
        for k in path[:-1]:
            target = target[k]
        target[path[-1]] = value
    return edit


W = ("windows", "seven_day")


@pytest.mark.parametrize("content, needle", [
    ("{not json", "not JSON"),
    ("[1, 2]", "not a JSON object"),
    (edited(_set(("kind",), "dataset")), "kind is 'dataset'"),
    (edited(_set(("format",), 2)), "format is 2"),
    (edited(_set(("format",), True)), "format is True"),
    (edited(_set(("windows",), [])), "windows is not an object"),
    (edited(_set((*W, "unit"), "dollars")), "unit is 'dollars'"),
    (edited(_set((*W, "tier"), 3)), "tier is not a string"),
    (edited(_set((*W, "per_tokens"), 0)), "per_tokens 0"),
    (edited(_set((*W, "per_tokens"), True)), "per_tokens True"),
    (edited(_set((*W, "per_tokens"), "1e6")), "per_tokens '1e6'"),
    (edited(_set((*W, "models"), [])), "models is not an object"),
    (edited(_set((*W, "models", OPUS), 1.0)), f"model '{OPUS}' is not an object"),
    (edited(lambda d: window(d)["models"][OPUS].pop("output")), f"model '{OPUS}' has no output"),
    (edited(_set((*W, "models", OPUS, "output"), -0.1)), "output -0.1"),
    (edited(_set((*W, "models", OPUS, "output"), "1")), "output '1'"),
    (edited(_set((*W, "models", OPUS, "output"), False)), "output False"),
    (json.dumps(DOC).replace("3.0", "NaN"), "output nan"),
    (json.dumps(DOC).replace("3.0", "Infinity"), "output inf"),
])
def test_load_errors(tmp_path, content, needle):
    path = write(tmp_path, content)
    with pytest.raises(cm.CostModelError) as e:
        cm.load(path)
    assert str(e.value).startswith(f"{path}: ")
    assert needle in str(e.value)


def test_load_undecodable_or_too_deep_file(tmp_path):
    path = tmp_path / "bad.json"
    path.write_bytes(b"\xff\xfe{}")
    with pytest.raises(cm.CostModelError, match="cannot read"):
        cm.load(path)
    path.write_text("[" * 200000)
    with pytest.raises(cm.CostModelError, match="not JSON"):
        cm.load(path)


def test_load_missing_file(tmp_path):
    path = tmp_path / "nope.json"
    with pytest.raises(cm.CostModelError, match="cannot read"):
        cm.load(path)


def test_load_missing_window_names_the_windows(tmp_path):
    with pytest.raises(cm.CostModelError) as e:
        cm.load(write(tmp_path, DOC), "five_day")
    assert "no window 'five_day'; the file has: five_hour, seven_day" in str(e.value)
