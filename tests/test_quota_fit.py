from __future__ import annotations

import dataclasses
import importlib
import json
import math
import random
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"

sys.path.insert(0, str(SCRIPTS))
qf = importlib.import_module("quota_fit")
from session_log import format_ts  # noqa: E402

OPUS = "claude-opus-5-5"
SONNET = "claude-sonnet-5-5"
HAIKU = "claude-haiku-5-5"
T0 = datetime(2026, 12, 2, tzinfo=timezone.utc)
CATS = qf.CATEGORIES

PROFILES = """\
[tiers]
big = 1.0
small = 0.2

[profiles.alpha]
tier = "big"
train = true

[profiles.beta]
tier = "big"
train = true

[profiles.gamma]
tier = "small"
"""

# Percent per million tokens.
COEF = {(OPUS, "cache_write_5m"): 0.4, (OPUS, "cache_read"): 0.05, (OPUS, "output"): 2.0,
        (SONNET, "cache_read"): 0.04, (SONNET, "output"): 0.8}
# Token draw ranges per observation.
RANGES = {(OPUS, "cache_write_5m"): 200_000, (OPUS, "cache_read"): 2_000_000, (OPUS, "output"): 40_000,
          (SONNET, "cache_read"): 2_000_000, (SONNET, "output"): 40_000}


def ts(minutes: float) -> str:
    return format_ts(T0 + timedelta(minutes=minutes))


def tok(**by_model: dict[str, int]) -> dict:
    return {m: {c: t.get(c, 0) for c in CATS} for m, t in by_model.items()}


def obs(profile: str, start: float, end: float, delta: float, tokens: dict | None = None, *,
        precise=True, flag=None, window="seven_day", group="other", groups: dict | None = None) -> dict:
    """An observation whose `tokens` (model -> category) are all of `group`, or given per group."""
    if groups is None:
        groups = {group: tokens} if tokens else {}
    return {"kind": "observation", "profile": profile, "window": window, "from": ts(start),
            "until": ts(end), "value_from": 10.0, "value_until": 10.0 + delta, "delta": delta,
            "precise": precise, "flag": flag,
            "calls": sum(len(t) for t in groups.values()), "tokens": groups}


HEADER = {"kind": "dataset", "format": 2, "from": ts(0), "until": ts(10_000)}


def write_obs(path: Path, lines: list[dict]) -> Path:
    path.write_text("".join(json.dumps(x) + "\n" for x in [HEADER, *lines]))
    return path


def synth(profiles: dict[str, float], rise_of, *, n=240, step=8, seed=1, ranges=RANGES,
          rounding=True, extra=None) -> list[dict]:
    """Observations every `step` minutes, the rise `rise_of(tokens) * scale` read to 0.1."""
    rng = random.Random(seed)
    out = []
    for p, scale in profiles.items():
        value = 5.0
        shown = round(value, 1)
        for i in range(n):
            t: dict[str, dict[str, int]] = {}
            for (m, c), hi in ranges.items():
                t.setdefault(m, dict.fromkeys(CATS, 0))[c] = rng.randrange(hi)
            for (m, c), v in (extra or {}).items():
                t.setdefault(m, dict.fromkeys(CATS, 0))[c] = v
            value += rise_of(t) * scale
            now = round(value, 1) if rounding else value
            out.append(obs(p, i * step, (i + 1) * step, round(now - shown, 9), t))
            shown = now
    return out


def linear(coef):
    return lambda t: sum(t.get(m, {}).get(c, 0) / 1e6 * k for (m, c), k in coef.items())


def list_price(per_model: dict[str, float]):
    return lambda t: sum(n / 1e6 * qf.category_price(m, c) * per_model[m]
                         for m, cs in t.items() if m in per_model for c, n in cs.items())


def run(tmp_path: Path, lines: list[dict], *args: str, profiles: str = PROFILES):
    o = write_obs(tmp_path / "obs.jsonl", lines)
    pf = tmp_path / "profiles.toml"
    pf.write_text(profiles)
    return qf.main(["--observations", str(o), "--profiles", str(pf), *args])


def fit_of(tmp_path: Path, lines: list[dict], *args: str, profiles: str = PROFILES) -> tuple[dict, str]:
    model = tmp_path / "out" / "cost-model.json"
    rc = run(tmp_path, lines, "--model-out", str(model), *args, profiles=profiles)
    assert rc == 0
    return json.loads(model.read_text()), (model.parent / "fit-report.txt").read_text()


def test_nnls_recovers_exact_coefficients():
    rng = random.Random(3)
    rows = [[rng.random() * 10, rng.random(), rng.random() * 100] for _ in range(30)]
    y = [2 * a + 0.5 * b + 0.01 * c for a, b, c in rows]
    x = qf.nnls(rows, y)
    assert x == pytest.approx([2, 0.5, 0.01], rel=1e-9)


def test_nnls_clamps_a_negative_coefficient_to_zero():
    rng = random.Random(4)
    rows = [[rng.random(), rng.random()] for _ in range(30)]
    y = [3 * a - 0.5 * b for a, b in rows]
    x = qf.nnls(rows, y)
    assert x[1] == 0.0
    assert x[0] > 0


def test_nnls_identical_columns():
    rng = random.Random(5)
    rows = []
    for _ in range(20):
        a = rng.random()
        rows.append([a, a, rng.random()])
    y = [4 * r[0] + r[2] for r in rows]
    x = qf.nnls(rows, y)
    assert x[0] + x[1] == pytest.approx(4)
    assert x[2] == pytest.approx(1)
    assert min(x) >= 0


def test_nnls_zero_column_and_no_rows():
    assert qf.nnls([[0.0, 1.0], [0.0, 2.0]], [2.0, 4.0]) == pytest.approx([0.0, 2.0])


def test_nnls_stopped_short_of_the_optimum_raises():
    rows = [[1.0, 0.0], [0.0, 1.0], [1.0, 1.0]]
    y = [2.0, 3.0, 5.0]
    assert qf.nnls(rows, y, max_iter=2) == pytest.approx([2.0, 3.0])
    with pytest.raises(qf.NotConverged, match="iteration limit"):
        qf.nnls(rows, y, max_iter=1)


def test_interval_interpolates_and_takes_one_value():
    assert qf.interval([float(v) for v in range(21)]) == pytest.approx((1.0, 19.0))
    assert qf.interval([0.0, 10.0]) == pytest.approx((0.5, 9.5))
    assert qf.interval([3.0]) == (3.0, 3.0)


def test_bootstrap_leaves_out_and_counts_resamples_that_do_not_converge(monkeypatch):
    rows = [[1.0], [2.0], [3.0]]
    y = [2.0, 4.0, 6.0]
    real = qf.nnls
    calls = iter(range(100))

    def flaky(r, b):
        if next(calls) % 2:
            raise qf.NotConverged("stopped")
        return real(r, b)

    monkeypatch.setattr(qf, "nnls", flaky)
    boot = qf.bootstrap(rows, y, 10, 0)
    assert (boot.draws, boot.not_converged) == (10, 5)
    assert boot.intervals == [pytest.approx((2.0, 2.0))]
    monkeypatch.setattr(qf, "nnls", lambda r, b: (_ for _ in ()).throw(qf.NotConverged("stopped")))
    assert qf.bootstrap(rows, y, 3, 0) == qf.Bootstrap(None, 3, 3)


def test_nnls_singular_step_short_of_the_optimum_raises():
    # The third column is the sum of the first two plus a sliver, so it enters last and its step is
    # singular while it could still lower the residual.
    eps = 1e-7
    with pytest.raises(qf.NotConverged, match="singular step"):
        qf.nnls([[1.0, 0.0, 1.0], [0.0, 1.0, 1.0], [0.0, 0.0, eps]], [3.0, 1.0, 0.1 / eps])


def test_category_price_per_category():
    assert [qf.category_price(OPUS, c) for c in CATS] == pytest.approx([4.0, 5.0, 8.0, 0.2, 20.0])
    assert [qf.category_price(HAIKU, c) for c in CATS] == pytest.approx([0.1, 0.125, 0.2, 0.01, 0.5])
    assert qf.category_price("gpt-other", "output") is None


def test_report_counts_resamples_that_do_not_converge(tmp_path, monkeypatch):
    real = qf.bootstrap
    monkeypatch.setattr(qf, "bootstrap", lambda *a: dataclasses.replace(real(*a), not_converged=2))
    _, text = fit_of(tmp_path, synth({"alpha": 1.0}, linear(COEF), n=60), "--bootstrap", "8")
    assert "bootstrap: 8 resamples, 2 did not converge and are left out of the intervals\n" in text


def test_a_fit_that_does_not_converge_is_an_error_and_writes_nothing(tmp_path, capsys, monkeypatch):
    def stuck(r, b):
        raise qf.NotConverged("non-negative least squares stopped at the iteration limit short of the optimum")

    monkeypatch.setattr(qf, "nnls", stuck)
    model = tmp_path / "out" / "cost-model.json"
    rc = run(tmp_path, synth({"alpha": 1.0}, linear(COEF), n=60), "--model-out", str(model))
    assert rc == 1
    assert "window seven_day: non-negative least squares stopped" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()


def test_no_column_reaching_the_share_is_an_error_and_writes_nothing(tmp_path, capsys):
    lines = [obs("alpha", i * 60, (i + 1) * 60, 0.5, tok(**{"gpt-other": {"output": 1000}})) for i in range(4)]
    model = tmp_path / "out" / "cost-model.json"
    assert run(tmp_path, lines, "--model-out", str(model)) == 1
    assert "window seven_day: no column reaches the minimum share" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("flag, message", [
    (["--bin-minutes", "0"], "--bin-minutes must be positive"),
    (["--min-share", "1.5"], "--min-share must be between 0 and 1"),
    (["--min-share", "-0.1"], "--min-share must be between 0 and 1"),
    (["--bootstrap", "-1"], "--bootstrap must not be negative"),
])
def test_bad_options_are_usage_errors(tmp_path, capsys, flag, message):
    with pytest.raises(SystemExit) as e:
        qf.main(["--model-out", "-", *flag])
    assert e.value.code == 2
    assert message in capsys.readouterr().err


def test_fits_quota_dataset_output(tmp_path):
    qd = importlib.import_module("quota_dataset")
    day = "2026-12-02"

    def at(minute: int) -> str:
        return f"{day}T{9 + minute // 60:02d}:{minute % 60:02d}:00.000Z"

    rec = tmp_path / "records"
    rec.mkdir()
    lines = [{"kind": "span", "source": "ccc", "session": "s1", "profile": "alpha",
              "from": at(0), "until": None}]
    polls = []
    resets = "2026-12-08T05:00:00.165Z"
    for i in range(13):
        value = round(1.1 + 0.2 * i, 1)
        if i == 12:
            value, resets = 0.3, "2026-12-15T05:00:00.165Z"
        polls.append({"profile": "alpha", "responded_at": at(10 * i), "outcome": "ok",
                      "windows": [{"key": "seven_day", "label": "7d", "utilization": value,
                                   "resets_at": resets}]})
        if i < 12:
            lines.append({"kind": "call", "host": "h1", "session": "s1", "ts": at(10 * i + 5),
                          "model": OPUS, "input": 0, "cache_write_5m": 0, "cache_write_1h": 0,
                          "cache_read": 0, "output": 100_000, "entrypoint": "ccc"})
    (rec / "h1.jsonl").write_text("".join(json.dumps(x) + "\n" for x in lines))
    (rec / "manifest.json").write_text(json.dumps(
        {"format": 2, "hosts": {"h1": {"collected": f"{day}T23:00:00.000Z", "since": None, "until": None}}}))
    (tmp_path / "polls").mkdir()
    (tmp_path / "polls" / f"{day}.jsonl").write_text("".join(json.dumps(x) + "\n" for x in polls))
    out = tmp_path / "obs.jsonl"
    assert qd.main(["--records", str(rec), "--polls", str(tmp_path / "polls"), "--out", str(out)]) == 0
    pf = tmp_path / "profiles.toml"
    pf.write_text('[tiers]\nbig = 1.0\n\n[profiles.alpha]\ntier = "big"\ntrain = true\n')
    model = tmp_path / "fit" / "cost-model.json"
    assert qf.main(["--observations", str(out), "--profiles", str(pf), "--model-out", str(model),
                    "--bin-minutes", "20", "--bootstrap", "0"]) == 0
    coef = json.loads(model.read_text())["windows"]["seven_day"]["models"][OPUS]
    assert coef["output"] == pytest.approx(2.0)
    assert "  alpha (train): 11 / 1, 0, 0, 0 / 5 / 2.2" in (model.parent / "fit-report.txt").read_text()


def _obs_objects(lines: list[dict]) -> list:
    return [qf._observation(x, "t") for x in lines]


def test_bins_close_at_the_width_and_remainder_joins():
    lines = [obs("alpha", i * 10, (i + 1) * 10, 0.1, tok(**{OPUS: {"output": 1}})) for i in range(14)]
    bs = qf.bins(_obs_objects(lines), 60)
    assert [b.observations for b in bs] == [6, 8]
    assert bs[1].end - bs[1].start == timedelta(minutes=80)
    assert sum(b.rise for b in bs) == pytest.approx(1.4)
    assert sum(b.tokens[OPUS]["output"] for b in bs) == 14


def test_bins_short_segment_stands_alone():
    bs = qf.bins(_obs_objects([obs("alpha", 0, 10, 0.2), obs("alpha", 10, 20, 0.3)]), 60)
    assert len(bs) == 1 and bs[0].rise == pytest.approx(0.5) and bs[0].tokens == {}


@pytest.mark.parametrize("bad", [{"flag": "reset"}, {"flag": "decrease"}, {"precise": False}])
def test_bins_flagged_or_whole_observation_ends_a_segment(bad):
    lines = [obs("alpha", i * 10, (i + 1) * 10, 0.1) for i in range(6)]
    lines[2] = obs("alpha", 20, 30, 0.1, **bad)
    segs = qf.segments(_obs_objects(lines))
    assert [len(s) for s in segs] == [2, 3]
    assert [b.observations for b in qf.bins(_obs_objects(lines), 15)] == [2, 3]


def test_bins_gap_ends_a_segment():
    lines = [obs("alpha", 0, 10, 0.1), obs("alpha", 20, 30, 0.1)]
    assert len(qf.segments(_obs_objects(lines))) == 2


def test_column_selection_by_share_and_unpriced_model():
    b = qf.Bin("alpha", T0, T0)
    b.add(qf._observation(obs("alpha", 0, 60, 1.0, tok(
        **{OPUS: {"output": 1_000_000, "input": 10}, "gpt-other": {"output": 5_000_000},
           SONNET: {"cache_read": 2_000_000}})), "t"))
    cols = qf.select_columns([b], 0.005)
    assert cols.fitted == [(OPUS, "output"), (SONNET, "cache_read")]
    un = {col: (n, share) for col, n, share in cols.unfitted}
    assert un[("gpt-other", "output")] == (5_000_000, None)
    assert un[(OPUS, "input")][1] < 0.005
    assert qf.select_columns([b], 0.01).fitted == [(OPUS, "output")]


def test_end_to_end_recovers_coefficients_and_writes_the_format(tmp_path):
    lines = synth({"alpha": 1.0, "beta": 1.0}, linear(COEF),
                  extra={(OPUS, "input"): 2, (HAIKU, "output"): 3})
    model, text = fit_of(tmp_path, lines, "--bootstrap", "0")
    assert model["kind"] == "cost-model" and model["format"] == 1
    w = model["windows"]["seven_day"]
    assert (w["unit"], w["tier"], w["per_tokens"]) == ("percent", "big", 1_000_000)
    assert set(w["models"]) == {OPUS, SONNET}
    for m, cs in w["models"].items():
        assert list(cs) == list(CATS)
    assert w["models"][OPUS]["input"] is None
    assert w["models"][SONNET]["cache_write_5m"] is None
    for (m, c), k in COEF.items():
        assert w["models"][m][c] == pytest.approx(k, rel=0.15), (m, c)
    f = w["fit"]
    assert f["profiles"] == ["alpha", "beta"] and f["bin_minutes"] == 60
    assert f["bins"] == 2 * 30 and f["r2"] > 0.9 and "intervals" not in f
    assert f["from"] == ts(0) and f["until"] == ts(240 * 8)
    assert f"{HAIKU} output: " in text and f"{OPUS} input: " in text


def test_written_cost_model_loads_through_cost_model(tmp_path):
    cm = importlib.import_module("cost_model")
    assert qf.FORMAT is cm.FORMAT
    run(tmp_path, synth({"alpha": 1.0, "beta": 1.0}, linear(COEF)), "--bootstrap", "0",
        "--model-out", str(tmp_path / "cost-model.json"))
    model = json.loads((tmp_path / "cost-model.json").read_text())
    cw = cm.load(tmp_path / "cost-model.json")
    assert (cw.tier, cw.unit, cw.per_tokens, cw.created) == ("big", "percent", 1_000_000, model["created"])
    assert cw.models == model["windows"]["seven_day"]["models"]


def test_reference_fits_recover_their_constants(tmp_path):
    per_model = {OPUS: 0.5, SONNET: 2.0}
    lines = synth({"alpha": 1.0, "beta": 1.0}, list_price(per_model), rounding=False,
                  extra={(OPUS, "input"): 2})
    _, text = fit_of(tmp_path, lines, "--bootstrap", "0")
    assert f"constant {OPUS}: 0.5 percent" in text
    assert f"constant {SONNET}: 2 percent" in text
    lines = synth({"alpha": 1.0, "beta": 1.0}, list_price({OPUS: 1.5, SONNET: 1.5}), rounding=False,
                  extra={(OPUS, "input"): 2})
    _, text = fit_of(tmp_path, lines, "--bootstrap", "0")
    assert "constant all models: 1.5 percent" in text


def test_unfitted_tokens_stay_out_of_the_reference_regressors(tmp_path):
    lines = synth({"alpha": 1.0, "beta": 1.0}, list_price({OPUS: 0.5, SONNET: 0.5}), rounding=False)
    for x in lines:  # a column far below the share, priced at a rise it does not cause
        x["tokens"]["other"][OPUS]["input"] = 1
    _, text = fit_of(tmp_path, lines, "--bootstrap", "0", "--min-share", "0.01")
    assert "constant all models: 0.5 percent" in text
    assert f"constant {OPUS}: 0.5 percent" in text


def _pct_per_dollar(text: str) -> dict[tuple[str, str], str]:
    return {(m, c): v for m, c, v in re.findall(r"^    (\S+) (\w+): \S+(?: \[.*?\])?; (\S+)$", text, re.M)}


def test_report_percent_per_dollar_is_the_constant_in_every_category(tmp_path):
    lines = synth({"alpha": 1.0, "beta": 1.0}, list_price({OPUS: 0.5, SONNET: 2.0}), rounding=False)
    _, text = fit_of(tmp_path, lines, "--bootstrap", "0")
    got = _pct_per_dollar(text)
    assert {k for k in got} == set(RANGES)
    for (m, _), v in got.items():
        assert float(v) == pytest.approx({OPUS: 0.5, SONNET: 2.0}[m], rel=1e-6)


def test_report_zero_coefficient_prints_zero(tmp_path):
    def rise(t):
        return 2.0 * t[OPUS]["output"] / 1e6 + 0.4 * t[OPUS]["cache_write_5m"] / 1e6 \
            - 0.001 * t[OPUS]["cache_read"] / 1e6
    ranges = {(OPUS, "cache_write_5m"): 200_000, (OPUS, "cache_read"): 2_000_000, (OPUS, "output"): 40_000}
    model, text = fit_of(tmp_path, synth({"alpha": 1.0}, rise, ranges=ranges, rounding=False),
                         "--bootstrap", "0")
    assert model["windows"]["seven_day"]["models"][OPUS]["cache_read"] == 0.0
    assert _pct_per_dollar(text)[(OPUS, "cache_read")] == "0"
    assert f"    {OPUS} cache_read: 0; 0" in text


def test_only_training_profiles_and_held_out_scaled(tmp_path):
    lines = synth({"alpha": 1.0, "beta": 1.0, "gamma": 5.0}, linear(COEF), rounding=False)
    lines += [obs("delta", 0, 60, 50.0, tok(**{OPUS: {"output": 1}}))]
    model, text = fit_of(tmp_path, lines, "--bootstrap", "0")
    w = model["windows"]["seven_day"]
    assert w["fit"]["profiles"] == ["alpha", "beta"] and w["fit"]["bins"] == 60
    assert w["models"][OPUS]["output"] == pytest.approx(2.0, rel=1e-6)
    m = re.search(r"held out gamma \(tier small, model x 5\): 30 bins, observed rise (\S+), "
                  r"predicted (\S+), difference (\S+)", text)
    assert m and float(m[1]) == pytest.approx(float(m[2]), rel=1e-3)
    assert "profiles not in the profiles file: delta" in text
    assert "delta (not in profiles file)" in text


def test_report_rise_without_tokens_and_held_out_without_usable_bins(tmp_path):
    lines = synth({"alpha": 1.0}, linear(COEF), n=60, rounding=False)
    lines += [obs("alpha", 600, 660, 0.7), obs("gamma", 0, 60, 1.0, tok(**{OPUS: {"output": 1}}), precise=False)]
    _, text = fit_of(tmp_path, lines, "--bootstrap", "0")
    assert "bins with a rise and no logged tokens:\n  alpha: 1 bins, rise 0.7\n" in text
    assert "held out gamma (tier small, model x 5): no usable bins\n" in text


def test_report_held_out_uncosted_tokens(tmp_path):
    lines = synth({"alpha": 1.0, "beta": 1.0}, linear(COEF), n=60, rounding=False)
    lines += [obs("gamma", 0, 60, 1.0, tok(**{OPUS: {"output": 1_000_000, "input": 500_000},
                                             HAIKU: {"output": 100_000}, "gpt-other": {"output": 7}}))]
    _, text = fit_of(tmp_path, lines, "--bootstrap", "0")
    # Uncosted: OPUS input $2 and HAIKU output $0.05 of $22.05 priced; 7 tokens without a price.
    assert ("held out gamma (tier small, model x 5): 1 bins, observed rise 1.0, predicted 10.0, "
            "difference -9.0, rmse 9 points\n"
            "  uncosted tokens 600007, 9.2971% of list-price cost, 7 of them without a list price\n") in text


@pytest.mark.parametrize("body,needle", [
    (PROFILES.replace('[profiles.beta]\ntier = "big"', '[profiles.beta]\ntier = "small"'), "several tiers"),
    (PROFILES + '\n[profiles.eps]\ntier = "huge"\n', "not defined"),
    (PROFILES + '\n[profiles.eps]\ntier = ["big"]\n', "tier is not a string"),
    (PROFILES + '\n[profiles.eps]\ntier = {name = "big"}\n', "tier is not a string"),
    (PROFILES + '\n[profiles.eps]\ntrain = false\n', "tier is not a string"),
    (PROFILES.replace("small = 0.2", "small = inf"), "not a positive finite number"),
    (PROFILES.replace("small = 0.2", "small = nan"), "not a positive finite number"),
    (PROFILES.replace("small = 0.2", "small = 0"), "not a positive finite number"),
    (PROFILES.replace("train = true", "train = false"), "no profile has train"),
    (PROFILES + "\n[other]\nx = 1\n", "unknown key"),
    (PROFILES.replace('tier = "small"', 'tier = "small"\ncolour = "red"'), "unknown key"),
])
def test_profiles_file_errors(tmp_path, capsys, body, needle):
    assert run(tmp_path, [], profiles=body) == 2
    assert needle in capsys.readouterr().err


def test_profiles_file_missing(tmp_path, capsys):
    o = write_obs(tmp_path / "obs.jsonl", [])
    assert qf.main(["--observations", str(o), "--profiles", str(tmp_path / "none.toml")]) == 2
    assert "not found" in capsys.readouterr().err


def test_bootstrap_reproducible_and_absent_at_zero(tmp_path):
    lines = synth({"alpha": 1.0, "beta": 1.0}, linear(COEF), n=120)
    for d in "abc":
        (tmp_path / d).mkdir()
    a, ra = fit_of(tmp_path / "a", lines, "--bootstrap", "20", "--seed", "7")
    b, _ = fit_of(tmp_path / "b", lines, "--bootstrap", "20", "--seed", "7")
    iv = a["windows"]["seven_day"]["fit"]["intervals"]
    assert iv == b["windows"]["seven_day"]["fit"]["intervals"]
    assert set(iv) == {OPUS, SONNET} and set(iv[OPUS]) == {"cache_write_5m", "cache_read", "output"}
    for m, cs in iv.items():
        for c, (lo, hi) in cs.items():
            assert lo <= a["windows"]["seven_day"]["models"][m][c] * 1.5 and lo <= hi
    assert " [" in ra
    c, rc = fit_of(tmp_path / "c", lines, "--bootstrap", "0")
    assert "intervals" not in c["windows"]["seven_day"]["fit"]
    assert not re.search(r"output: \S+ \[", rc)


def test_outputs_report_beside_model_and_created_matches(tmp_path, capsys):
    lines = synth({"alpha": 1.0}, linear(COEF), n=60)
    model, text = fit_of(tmp_path, lines, "--bootstrap", "0")
    assert capsys.readouterr().out == ""
    assert text.splitlines()[0] == f"created: {model['created']}"
    assert f"cost model: {tmp_path / 'out' / 'cost-model.json'}" in text


def test_outputs_model_out_dash_reports_to_stdout_and_writes_nothing(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    state = tmp_path / "state" / "ccc-agentgen"
    state.mkdir(parents=True)
    (state / "cost-model.json").write_text("old model\n")
    (state / "fit-report.txt").write_text("old report\n")
    assert run(tmp_path, synth({"alpha": 1.0}, linear(COEF), n=60), "--model-out", "-", "--bootstrap", "0") == 0
    out = capsys.readouterr().out
    assert out.startswith("created: ") and "cost model: not written" in out
    assert (state / "cost-model.json").read_text() == "old model\n"
    assert (state / "fit-report.txt").read_text() == "old report\n"
    assert sorted(p.name for p in state.iterdir()) == ["cost-model.json", "fit-report.txt"]


def test_outputs_default_state_directory(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    assert run(tmp_path, synth({"alpha": 1.0}, linear(COEF), n=60), "--bootstrap", "0") == 0
    state = tmp_path / "state" / "ccc-agentgen"
    assert sorted(p.name for p in state.iterdir()) == ["cost-model.json", "fit-report.txt"]


@pytest.mark.parametrize("model_out", ["file", "-"])
@pytest.mark.parametrize("report_out", ["file", "-"])
def test_outputs_report_out_honoured(tmp_path, capsys, model_out, report_out):
    lines = synth({"alpha": 1.0}, linear(COEF), n=60)
    mpath, rpath = tmp_path / "m" / "cm.json", tmp_path / "r" / "rep.txt"
    rc = run(tmp_path, lines, "--bootstrap", "0",
             "--model-out", str(mpath) if model_out == "file" else "-",
             "--report-out", str(rpath) if report_out == "file" else "-")
    assert rc == 0
    out = capsys.readouterr().out
    assert mpath.exists() == (model_out == "file")
    assert not (tmp_path / "m" / "fit-report.txt").exists()
    if report_out == "file":
        assert out == "" and rpath.read_text().startswith("created: ")
    else:
        assert out.startswith("created: ") and not rpath.exists()


def test_an_output_that_cannot_be_staged_replaces_nothing(tmp_path, capsys):
    report = tmp_path / "r" / "fit-report.txt"
    report.parent.mkdir()
    report.write_text("old report\n")
    (tmp_path / "blocker").write_text("a file where the model's directory would be\n")
    rc = run(tmp_path, synth({"alpha": 1.0}, linear(COEF), n=60), "--bootstrap", "0",
             "--model-out", str(tmp_path / "blocker" / "cost-model.json"), "--report-out", str(report))
    assert rc == 1
    err = capsys.readouterr().err
    assert f"cannot write {tmp_path / 'blocker' / 'cost-model.json'}" in err and "nothing was replaced" in err
    assert report.read_text() == "old report\n"
    assert sorted(p.name for p in report.parent.iterdir()) == ["fit-report.txt"]


def test_a_failed_model_rename_says_the_report_was_replaced(tmp_path, capsys, monkeypatch):
    out = tmp_path / "out"
    out.mkdir()
    (out / "cost-model.json").write_text("old model\n")
    real = qf.os.replace

    def replace(src, dst):
        if Path(dst).name == "cost-model.json":
            raise OSError(28, "No space left on device")
        real(src, dst)

    monkeypatch.setattr(qf.os, "replace", replace)
    rc = run(tmp_path, synth({"alpha": 1.0}, linear(COEF), n=60), "--bootstrap", "0",
             "--model-out", str(out / "cost-model.json"))
    assert rc == 1
    err = capsys.readouterr().err
    assert f"cannot write {out / 'cost-model.json'}" in err
    assert f"{out / 'fit-report.txt'} already replaced" in err
    assert (out / "cost-model.json").read_text() == "old model\n"
    assert sorted(p.name for p in out.iterdir()) == ["cost-model.json", "fit-report.txt"]


def test_no_usable_bins_is_an_error_and_writes_nothing(tmp_path, capsys):
    out = tmp_path / "out"
    out.mkdir()
    (out / "cost-model.json").write_text("old model\n")
    (out / "fit-report.txt").write_text("old report\n")
    lines = [obs("alpha", 0, 60, 1.0, tok(**{OPUS: {"output": 1}}), precise=False),
             obs("gamma", 0, 60, 1.0, tok(**{OPUS: {"output": 1}}))]
    assert run(tmp_path, lines, "--model-out", str(out / "cost-model.json")) == 1
    assert "no usable bins" in capsys.readouterr().err
    assert (out / "cost-model.json").read_text() == "old model\n"
    assert (out / "fit-report.txt").read_text() == "old report\n"
    assert sorted(p.name for p in out.iterdir()) == ["cost-model.json", "fit-report.txt"]


def test_a_window_not_in_the_observations_is_an_error(tmp_path, capsys):
    lines = synth({"alpha": 1.0}, linear(COEF), n=60)
    assert run(tmp_path, lines, "--model-out", "-", "--window", "seven_day", "five_hour") == 1
    assert "five_hour: no observations" in capsys.readouterr().err


def test_other_window_fits_from_the_same_file(tmp_path):
    lines = synth({"alpha": 1.0}, linear(COEF), n=60)
    lines += [dict(x, window="five_hour") for x in lines]
    model, _ = fit_of(tmp_path, lines, "--bootstrap", "0", "--window", "five_hour", "seven_day")
    assert set(model["windows"]) == {"five_hour", "seven_day"}


@pytest.mark.parametrize("content", ["", "not json\n", json.dumps({"kind": "dataset", "format": 2}) + "\n",
                                     json.dumps(HEADER) + "\n" + json.dumps({"kind": "observation"}) + "\n"])
def test_bad_observations_file(tmp_path, capsys, content):
    (tmp_path / "obs.jsonl").write_text(content)
    (tmp_path / "p.toml").write_text(PROFILES)
    assert qf.main(["--observations", str(tmp_path / "obs.jsonl"), "--profiles", str(tmp_path / "p.toml"),
                    "--model-out", "-"]) == 1
    assert capsys.readouterr().err.startswith("quota_fit.py: ")


def _multipliers(text: str) -> dict[str, list[str]]:
    """The multiplier table's rows: model to its five cells."""
    block = text.split("multipliers vs ", 1)[1].split("\nper profile:", 1)[0]
    rows = {}
    for line in block.splitlines():
        parts = re.split(r"  +", line.strip())
        if len(parts) == 1 + len(CATS) and parts[0] != "model":
            rows[parts[0]] = parts[1:]
    return rows


def test_report_multipliers_relative_to_opus_with_intervals(tmp_path):
    _, text = fit_of(tmp_path, synth({"alpha": 1.0, "beta": 1.0}, linear(COEF), rounding=False),
                     "--bootstrap", "40")
    assert (f"cost model (group multiplier fit, priced for other-entrypoint tokens: ccc, brenn, ...): "
            f"multipliers vs {OPUS} (= 1x), per token category [5th, 95th percentile, bin bootstrap]:") in text
    rows = _multipliers(text)
    assert list(rows) == ["1x =", OPUS, SONNET]
    assert float(rows["1x ="][CATS.index("output")]) == pytest.approx(2.0, rel=0.05)
    for c, cell in zip(CATS, rows[OPUS]):
        if (OPUS, c) not in COEF:
            assert cell == "-"
            continue
        lo, hi = map(float, re.fullmatch(r"1\.00x \[(\S+), (\S+)\]", cell).groups())
        assert lo <= 1.0 <= hi
    assert rows[SONNET][CATS.index("cache_write_5m")] == "-"  # sonnet has no such column
    for c, want in (("cache_read", 0.8), ("output", 0.4)):
        m = re.fullmatch(r"(\S+)x \[(\S+), (\S+)\]", rows[SONNET][CATS.index(c)])
        got, lo, hi = map(float, m.groups())
        assert got == pytest.approx(want, abs=0.05) and lo <= got <= hi


def test_report_multipliers_reference_option_and_no_bootstrap(tmp_path):
    _, text = fit_of(tmp_path, synth({"alpha": 1.0, "beta": 1.0}, linear(COEF), rounding=False),
                     "--bootstrap", "0", "--reference", SONNET)
    assert f"multipliers vs {SONNET} (= 1x), per token category:" in text
    rows = _multipliers(text)
    assert list(rows) == ["1x =", SONNET, OPUS]
    assert rows[SONNET][CATS.index("output")] == "1.00x"
    assert rows[OPUS][CATS.index("output")] == "2.50x"
    assert rows[OPUS][CATS.index("cache_write_5m")] == "-"  # the reference has no such column


def test_report_multipliers_without_a_fitted_opus(tmp_path):
    ranges = {(SONNET, "cache_read"): 2_000_000, (SONNET, "output"): 40_000}
    _, text = fit_of(tmp_path, synth({"alpha": 1.0}, linear(COEF), ranges=ranges), "--bootstrap", "0")
    assert "multipliers: no reference model (no fitted opus model; name one with --reference)" in text
    _, text = fit_of(tmp_path, synth({"alpha": 1.0}, linear(COEF), ranges=ranges), "--bootstrap", "0",
                     "--reference", OPUS)
    assert f"multipliers: reference {OPUS} has no fitted column in this window" in text


def test_multiplier_interval_is_of_each_resamples_ratio():
    cols = [(OPUS, "output"), (SONNET, "output")]
    # The coefficients move together across resamples, so the ratio does not move at all; a draw with
    # a zero reference coefficient has no ratio and is counted.
    samples = [[k, k / 2] for k in (1.0, 2.0, 3.0, 4.0)] + [[0.0, 1.0]]
    lines = qf.ratio_lines(cols, [2.0, 1.0], samples, OPUS, "head")
    row = {r.split()[0]: r for r in lines}
    assert "0.50x [0.50, 0.50]" in row[SONNET]
    assert re.search(r"1\.00x \[0\.\d+, 1\.\d+\]", row[OPUS])
    assert lines[-1] == f"  up to 1 resamples with a zero {OPUS} coefficient are left out of a ratio's interval"


# --- entrypoint groups ------------------------------------------------------

GPROFILES = qf.Profiles({"big": 1.0, "small": 0.2},
                        {"alpha": ("big", True), "beta": ("big", True), "gamma": ("small", False)})
# Each group's token draw ranges: every group has every column, cli the least.
GRANGES = {"sdk-cli": RANGES, "cli": {k: v // 4 for k, v in RANGES.items()}, "other": RANGES}


def synth_groups(rise_of, *, profiles=("alpha", "beta", "gamma"), n=400, step=8, seed=5,
                 granges=GRANGES, present=lambda p, g, i: True) -> list:
    """Observation objects every `step` minutes with tokens in every group of `granges` for
    which `present(profile, group, i)`; the rise is `rise_of(groups)`, exact, times 5 for gamma
    (the small tier)."""
    rng = random.Random(seed)
    out = []
    for p in profiles:
        for i in range(n):
            groups: dict[str, dict[str, dict[str, int]]] = {}
            for g, ranges in granges.items():
                if not present(p, g, i):
                    continue
                for (m, c), hi in ranges.items():
                    groups.setdefault(g, {}).setdefault(m, dict.fromkeys(CATS, 0))[c] = rng.randrange(hi)
            rise = rise_of(groups) * (5 if p == "gamma" else 1)
            out.append(qf._observation(obs(p, i * step, (i + 1) * step, rise, groups=groups), "synth"))
    return out


def grouped(coef, mult):
    """Rise: each group's tokens times COEF-like coefficients times mult(group, category)."""
    return lambda groups: sum(n / 1e6 * coef[(m, c)] * mult(g, c)
                              for g, t in groups.items() for m, cs in t.items() for c, n in cs.items()
                              if (m, c) in coef)


def window_fit(observations, **kw):
    opts = {"bin_minutes": 60, "min_share": 0.005, "n_boot": 0, "seed": 0, **kw}
    return qf.fit_window("seven_day", observations, GPROFILES, **opts)


def by_name(wf) -> dict:
    return {gf.design.name: gf for gf in wf.groups.fits}


def test_nnls_gram_matches_nnls():
    rng = random.Random(7)
    rows = [[rng.random() * 10, rng.random(), rng.random() * 100, 0.0] for _ in range(30)]
    y = [2 * a + 0.5 * b - 0.01 * c + rng.random() for a, b, c, _ in rows]
    ata = [[sum(r[i] * r[j] for r in rows) for j in range(4)] for i in range(4)]
    atb = [sum(r[i] * v for r, v in zip(rows, y)) for i in range(4)]
    assert qf.nnls_gram(ata, atb) == pytest.approx(qf.nnls(rows, y), rel=1e-9, abs=1e-12)


def test_observation_groups_sum_into_tokens():
    o = qf._observation(obs("alpha", 0, 8, 0.1, groups={"sdk-cli": tok(**{OPUS: {"output": 3}}),
                                                        "other": tok(**{OPUS: {"output": 4}, SONNET: {"input": 1}})}),
                        "x")
    assert o.tokens == tok(**{OPUS: {"output": 7}, SONNET: {"input": 1}})
    assert o.groups["other"][OPUS]["output"] == 4


@pytest.mark.parametrize("tokens", [{OPUS: {c: 1 for c in CATS}}, {"bogus": {OPUS: {c: 1 for c in CATS}}}])
def test_observation_tokens_must_be_per_group(tmp_path, capsys, tokens):
    line = dict(obs("alpha", 0, 8, 0.1), tokens=tokens)
    assert run(tmp_path, [line], "--model-out", "-") == 1
    assert "not an observation" in capsys.readouterr().err


def test_old_fits_do_not_depend_on_how_tokens_split_into_groups():
    split = synth_groups(grouped(COEF, lambda g, c: {"sdk-cli": 1.0, "cli": 0.9, "other": 0.8}[g]))
    merged = [dataclasses.replace(o, groups={"sdk-cli": o.tokens}) for o in split]
    a, b = window_fit(split), window_fit(merged)
    for f in ("model", "per_model", "proportional"):
        assert getattr(a, f).coefficients == getattr(b, f).coefficients
    # and the moment-based solve of the same designs agrees with them
    for gf, f in zip(a.groups.fits[:3], (a.model, a.per_model, a.proportional)):
        mo = qf.moments(qf.group_rows(a.train_bins, a.groups.zcols), [x.rise for x in a.train_bins],
                        len(a.groups.zcols))
        assert gf.design.solve(mo).params == pytest.approx(f.coefficients, rel=1e-7, abs=1e-12)


def test_uniform_group_multiplier_is_recovered():
    true = {"sdk-cli": 1.0, "cli": 0.9, "other": 0.8}
    rise = grouped(COEF, lambda g, c: true[g])
    observations = synth_groups(rise)
    wf = window_fit(observations, n_boot=20)
    fits = by_name(wf)
    um = fits["group multiplier"]
    # anchored at other: sdk-cli and cli are multiples of it, and the shared coefficients price other
    assert um.solution.multipliers == {("sdk-cli", "all"): pytest.approx(1 / 0.8, rel=1e-6),
                                       ("cli", "all"): pytest.approx(0.9 / 0.8, rel=1e-6)}
    assert um.fit.r2 == pytest.approx(1, abs=1e-9)
    assert dict(zip(um.design.cols, um.solution.params)) == pytest.approx(
        {col: 0.8 * COEF.get(col, 0.0) for col in um.design.cols}, rel=1e-6, abs=1e-9)
    assert um.solution.n_params == len(wf.columns.fitted) + 2
    assert fits["model"].fit.r2 < 0.9999
    # the per-category fit finds the same multiplier in every category
    cat = fits["group x category multiplier"].solution.multipliers
    assert {k: v for k, v in cat.items() if v is not None} == pytest.approx(
        {(g, c): true[g] / 0.8 for g, c in cat if cat[(g, c)] is not None}, rel=1e-5)
    assert len(um.boot) == 20 and len(um.block_boot) == 20
    assert all(b.multipliers[("sdk-cli", "all")] == pytest.approx(1.25, rel=1e-6) for b in um.block_boot)
    # held out: gamma's predicted rise is its true rise (five times the big tier's, scaled back by tier)
    gamma = [o for o in observations if o.profile == "gamma"]
    true_rise = sum(rise(o.groups) * 5 for o in gamma)
    for name in ("group multiplier", "group x category multiplier", "full split"):
        observed, predicted, rmse = wf.groups.held_out["gamma"][name]
        assert (observed, predicted) == (pytest.approx(true_rise), pytest.approx(true_rise, rel=1e-6))
        assert rmse == pytest.approx(0, abs=1e-6)
    assert wf.groups.held_out["gamma"]["model"][2] > 1e-3  # the model fit blends the groups


def test_category_dependent_multiplier_is_detected_by_the_category_fit():
    true = {("other", "cache_read"): 0.5, ("cli", "output"): 0.6}
    wf = window_fit(synth_groups(grouped(COEF, lambda g, c: true.get((g, c), 1.0))))
    fits = by_name(wf)
    cat = fits["group x category multiplier"]
    assert cat.solution.multipliers == {
        (g, c): pytest.approx(true.get((g, c), 1.0) / true.get(("other", c), 1.0), rel=1e-5)
        for g in ("sdk-cli", "cli") for c in ("cache_write_5m", "cache_read", "output")}
    assert cat.fit.r2 == pytest.approx(1, abs=1e-9)
    assert fits["group multiplier"].fit.r2 < 0.9999
    cv = wf.groups.cv
    assert cv["group x category multiplier"].ssr < cv["group multiplier"].ssr / 100


def test_full_split_recovers_separate_coefficients_and_drops_small_group_columns():
    per_group = {"sdk-cli": COEF, "cli": {k: 2 * v for k, v in COEF.items()},
                 "other": {k: v * (0.5 if k[0] == OPUS else 1.5) for k, v in COEF.items()}}

    def rise(groups):
        return sum(n / 1e6 * per_group[g].get((m, c), 0.0)
                   for g, t in groups.items() for m, cs in t.items() for c, n in cs.items())

    granges = {**GRANGES, "cli": {**GRANGES["cli"], (HAIKU, "input"): 3}}
    wf = window_fit(synth_groups(rise, granges=granges))
    full = by_name(wf)["full split"]
    got = dict(zip(full.design.labels, full.solution.params))
    assert got == pytest.approx({f"{g} {m} {c}": per_group[g][(m, c)] for g in qf.GROUPS for m, c in COEF},
                                rel=1e-6)
    assert full.fit.r2 == pytest.approx(1, abs=1e-9)
    assert [col for col, _, _ in wf.groups.split.unfitted] == [("cli " + HAIKU, "input")]
    assert full.solution.n_params == 3 * len(COEF)


def test_multipliers_of_a_group_without_tokens_are_not_identified(tmp_path):
    wf = window_fit(synth_groups(grouped(COEF, lambda g, c: 1.0), granges={"other": RANGES}))
    fits = by_name(wf)
    for name in ("group multiplier", "group x category multiplier"):
        sol = fits[name].solution
        assert set(sol.multipliers.values()) == {None}
        assert sol.n_params == len(wf.columns.fitted)
        assert sol.params == pytest.approx(wf.model.coefficients, rel=1e-6, abs=1e-12)
    text = "\n".join(qf.report_window(wf, GPROFILES))
    assert "      sdk-cli  -\n      cli      -" in text


def test_cross_validation_leaves_out_each_profile_day():
    observations = synth_groups(grouped(COEF, lambda g, c: {"sdk-cli": 1.0, "cli": 0.9, "other": 0.8}[g]),
                                n=500)
    for o in observations:  # some noise, so that the left-out blocks have residuals
        o.delta += 0.002 * math.sin(o.start.timestamp())
    wf = window_fit(observations)
    blocks: dict = {}
    for b in wf.train_bins:
        blocks.setdefault((b.profile, b.start.date()), []).append(b)
    assert wf.groups.cv["model"].blocks == len(blocks) == 6  # two profiles, three UTC days
    ssr = 0.0
    for key, held in blocks.items():
        rest = [b for b in wf.train_bins if (b.profile, b.start.date()) != key]
        k = qf.nnls(qf.model_rows(rest, wf.columns.fitted), [b.rise for b in rest])
        for row, b in zip(qf.model_rows(held, wf.columns.fitted), held):
            ssr += (b.rise - sum(a * x for a, x in zip(row, k))) ** 2
    assert wf.groups.cv["model"].ssr == pytest.approx(ssr, rel=1e-6)
    assert wf.groups.cv["group multiplier"].ssr < wf.groups.cv["model"].ssr
    # every fit's CV against a cold refit on fresh moments of the other blocks' bins only
    zcols = wf.groups.zcols
    for gf in wf.groups.fits:
        ssr = 0.0
        for key, held in blocks.items():
            rest = [b for b in wf.train_bins if (b.profile, b.start.date()) != key]
            mo = qf.moments(qf.group_rows(rest, zcols), [b.rise for b in rest], len(zcols))
            sol = gf.design.solve(mo)
            ssr += sum((b.rise - qf.predict(r, sol.beta)) ** 2
                       for r, b in zip(qf.group_rows(held, zcols), held))
        assert wf.groups.cv[gf.design.name].ssr == pytest.approx(ssr, rel=1e-6), gf.design.name
        if gf.design.name not in ("model", "per-model", "proportional"):
            assert ssr > 1e-6  # not an in-sample fit in disguise: the noise leaves residuals


def test_report_group_sections_and_comparison(tmp_path):
    observations = synth_groups(grouped(COEF, lambda g, c: {"sdk-cli": 1.0, "cli": 0.9, "other": 0.8}[g]),
                                n=200)
    lines = []
    for o in observations:
        lines.append(obs(o.profile, (o.start - T0).total_seconds() / 60, (o.end - T0).total_seconds() / 60,
                         o.delta, groups=o.groups))
    model, text = fit_of(tmp_path, lines, "--bootstrap", "10")
    for needle in ["entrypoint groups: sdk-cli", "  fit group multiplier: 7 parameters",
                   "  fit group x category multiplier: ", "  fit full split: ",
                   "    multipliers vs other (= 1x)", "      sdk-cli  1.25x [1.25, 1.25] [1.25, 1.25]",
                   "out of sample: each (profile, UTC day) block", "  lowest CV rmse: ",
                   "gamma diff", "(profile, UTC day) block bootstrap: 10 resamples, 0 did not converge"]:
        assert needle in text
    table = text[text.index("out of sample"):].splitlines()
    names = [r.strip().split("  ")[0] for r in table[4:10]]
    assert names == ["model", "per-model", "proportional", "group multiplier", "group x category multiplier",
                     "full split"]
    assert table[-1] in ("  lowest CV rmse: group multiplier", "  lowest CV rmse: group x category multiplier",
                         "  lowest CV rmse: full split")
    assert set(model["windows"]["seven_day"]["models"]) == {OPUS, SONNET}  # the fitted models


def test_multiplier_of_a_group_only_in_zero_coefficient_columns_is_not_identified():
    # other's SONNET output works against the rise, so its coefficient is fitted as 0; cli has
    # tokens only there, so no cli multiplier fits better than another
    cols = {"other": {(OPUS, "output"): 40_000, (SONNET, "output"): 40_000},
            "cli": {(SONNET, "output"): 40_000}, "sdk-cli": {(OPUS, "output"): 40_000}}

    def rise(groups):
        g = {k: v.get(OPUS, {}).get("output", 0) / 1e6 for k, v in groups.items()}
        return 2.0 * (g["other"] + 1.25 * g["sdk-cli"]) - 1.0 * groups["other"][SONNET]["output"] / 1e6

    wf = window_fit(synth_groups(rise, granges=cols))
    sol = by_name(wf)["group multiplier"].solution
    assert sol.params[[c for c in wf.columns.fitted].index((SONNET, "output"))] == 0
    assert sol.multipliers[("cli", "all")] is None
    assert sol.multipliers[("sdk-cli", "all")] is not None
    assert sol.n_params == len(wf.columns.fitted) + 1


def test_resamples_without_a_sparse_cell_are_counted_and_left_out():
    # cli has tokens in one observation of each training profile: two training bins
    rise = grouped(COEF, lambda g, c: {"sdk-cli": 1.0, "cli": 0.9, "other": 0.8}[g])
    observations = synth_groups(rise, present=lambda p, g, i: g != "cli" or i == 100)
    n_boot = 60
    wf = window_fit(observations, n_boot=n_boot)
    with_cli = [i for i, b in enumerate(wf.train_bins) if b.groups.get("cli")]
    assert len(with_cli) == 2
    # replay the resamples: those drawing neither bin (or neither block) have no cli tokens
    rng = random.Random(0)
    bin_gone = 0
    for _ in range(n_boot):
        drawn = {rng.randrange(len(wf.train_bins)) for _ in wf.train_bins}
        bin_gone += not drawn & set(with_cli)
    blocks = list(dict.fromkeys(qf.block_key(b) for b in wf.train_bins))
    cli_blocks = {blocks.index(qf.block_key(wf.train_bins[i])) for i in with_cli}
    rng = random.Random(0)
    block_gone = 0
    for _ in range(n_boot):
        drawn = {rng.randrange(len(blocks)) for _ in blocks}
        block_gone += not drawn & cli_blocks
    assert bin_gone > 0 and block_gone > 0
    um = by_name(wf)["group multiplier"]
    assert sum(b.multipliers[("cli", "all")] is None for b in um.boot) == bin_gone
    text = "\n".join(qf.report_window(wf, GPROFILES))
    gm = text[text.index("  fit group multiplier"):text.index("  fit group x category")]
    assert (f"resamples left out of an interval because the multiplier is not identified in them "
            f"(bin / block): cli all {bin_gone} / {block_gone}") in gm
    split = text[text.index("  fit full split"):text.index("out of sample")]
    cli_lines = [x for x in split.splitlines() if x.startswith("      cli ")]
    assert cli_lines and all(f"({bin_gone} left out)" in x for x in cli_lines)
    assert all("; 2 bins (fewer than the 5 cli columns)" in x for x in cli_lines)
    assert "5 columns have tokens in fewer training bins than their group has columns" in split
    # the 0 a cli column gets in a resample without its tokens is not one of its draws
    full = by_name(wf)["full split"]
    p = full.design.labels.index(f"cli {OPUS} output")
    assert sum(p in b.absent for b in full.boot) == bin_gone


def test_full_split_chooses_columns_by_each_groups_own_share():
    # cli is small: its HAIKU output is ~8% of cli's cost but ~0.3% of all; its SONNET cache_read
    # is ~0.08% of cli's cost while SONNET cache_read is ~7% of all
    cli = {(OPUS, "output"): 8_000, (OPUS, "cache_read"): 400_000, (HAIKU, "output"): 40_000,
           (SONNET, "cache_read"): 2_000}
    granges = {"sdk-cli": RANGES, "cli": cli, "other": RANGES}
    coef = {"sdk-cli": COEF, "other": {k: 0.8 * v for k, v in COEF.items()},
            "cli": {(OPUS, "output"): 1.5, (OPUS, "cache_read"): 0.03, (HAIKU, "output"): 0.6}}

    def rise(groups):
        return sum(n / 1e6 * coef[g].get((m, c), 0.0)
                   for g, t in groups.items() for m, cs in t.items() for c, n in cs.items())

    wf = window_fit(synth_groups(rise, granges=granges))

    def share(col, groups):
        cost = {g: sum(t[m][c] * qf.category_price(m, c) for b in wf.train_bins for g2, t in b.groups.items()
                       if g2 == g for m in t for c in CATS if qf.category_price(m, c)) for g in qf.GROUPS}
        g, m, c = col
        part = sum(b.groups.get(g, {}).get(m, {}).get(c, 0) for b in wf.train_bins) * qf.category_price(m, c)
        return part / sum(cost[x] for x in groups)

    haiku, sonnet = ("cli", HAIKU, "output"), ("cli", SONNET, "cache_read")
    assert share(haiku, ["cli"]) >= 0.005 > share(haiku, qf.GROUPS)
    assert share(sonnet, ["cli"]) < 0.005
    assert (SONNET, "cache_read") in wf.columns.fitted and (HAIKU, "output") not in wf.columns.fitted
    split = wf.groups.split
    assert ("cli " + HAIKU, "output") in split.fitted
    assert [col for col, _, _ in split.unfitted if col[0].startswith("cli ")] == [("cli " + SONNET, "cache_read")]
    assert haiku in wf.groups.zcols
    full = by_name(wf)["full split"]
    got = dict(zip(full.design.labels, full.solution.params))
    assert got[f"cli {HAIKU} output"] == pytest.approx(0.6, rel=1e-6)
    assert got[f"cli {OPUS} output"] == pytest.approx(1.5, rel=1e-6)
    assert full.fit.r2 == pytest.approx(1, abs=1e-9)


def _lines(observations) -> list[dict]:
    return [obs(o.profile, (o.start - T0).total_seconds() / 60, (o.end - T0).total_seconds() / 60, o.delta,
                groups=o.groups) for o in observations]


def test_cost_model_holds_the_group_multiplier_fit_for_other_tokens(tmp_path):
    true = {"sdk-cli": 1.0, "cli": 0.6, "other": 0.8}
    observations = synth_groups(grouped(COEF, lambda g, c: true[g]), n=200)
    model, text = fit_of(tmp_path, _lines(observations), "--bootstrap", "10")
    w = model["windows"]["seven_day"]
    for (m, c), k in COEF.items():
        assert w["models"][m][c] == pytest.approx(0.8 * k, rel=1e-6), (m, c)
    assert w["models"][OPUS]["input"] is None  # not a fitted column
    f = w["fit"]
    assert (f["form"], f["entrypoint_group"]) == ("group multiplier", "other")
    assert f["r2"] == pytest.approx(1, abs=1e-9)
    assert f["intervals"][OPUS]["output"] == pytest.approx([1.6, 1.6], rel=1e-6)
    cm = importlib.import_module("cost_model")
    assert cm.load(tmp_path / "out" / "cost-model.json").models == w["models"]
    assert ("cost model fit: group multiplier, priced for other-entrypoint tokens (ccc, brenn and any "
            "other set label)") in text
    # the digest: the cost model's numbers relative to opus, then the entrypoints relative to other
    rows = _multipliers(text)
    assert rows["1x ="][CATS.index("output")] == "1.6"
    assert rows[SONNET][CATS.index("output")] == "0.40x [0.40, 0.40]"
    digest = text.split("entrypoint multipliers vs other (= 1x)", 1)[1].split("\nper profile:", 1)[0]
    assert digest.splitlines()[1:4] == ["  other    1.00x", "  sdk-cli  1.25x [1.25, 1.25]",
                                        "  cli      0.75x [0.75, 0.75]"]
    assert digest.splitlines()[0] == (", the same for every model and category [5th, 95th percentile, "
                                      "(profile, UTC day) block bootstrap]:")


def test_cost_model_is_null_where_the_data_has_no_other_tokens(tmp_path):
    observations = synth_groups(grouped(COEF, lambda g, c: 1.0), n=100, granges={"sdk-cli": RANGES})
    model, text = fit_of(tmp_path, _lines(observations), "--bootstrap", "0")
    models = model["windows"]["seven_day"]["models"]
    assert set(models) == {OPUS, SONNET}
    assert all(v is None for cs in models.values() for v in cs.values())
    assert "intervals" not in model["windows"]["seven_day"]["fit"]
    assert ("  none: no other tokens in the training bins, so nothing prices them; "
            "the cost model's coefficients are null") in text
    assert _multipliers(text)[OPUS] == ["-"] * len(CATS)


def test_cost_model_with_only_other_tokens_is_the_plain_fit():
    observations = synth_groups(grouped(COEF, lambda g, c: 1.0), n=200, granges={"other": RANGES})
    wf = window_fit(observations)
    assert wf.cost_fit.solution.unanchored == set()
    assert wf.cost_coefficients() == pytest.approx(wf.model.coefficients, rel=1e-7, abs=1e-12)


def test_cost_model_without_sdk_cli_prices_other_apart_from_cli(tmp_path):
    # the going-forward regime: cli and other, no sdk-cli; cli costs 1.5 times other
    observations = synth_groups(grouped(COEF, lambda g, c: {"cli": 1.5, "other": 1.0}[g]), n=200,
                                granges={"cli": GRANGES["cli"], "other": RANGES})
    model, text = fit_of(tmp_path, _lines(observations), "--bootstrap", "10")
    w = model["windows"]["seven_day"]
    for (m, c), k in COEF.items():
        assert w["models"][m][c] == pytest.approx(k, rel=1e-6), (m, c)  # not pooled with cli
    digest = text.split("entrypoint multipliers vs other (= 1x)", 1)[1].split("\nper profile:", 1)[0]
    assert digest.splitlines()[1:4] == ["  other    1.00x", "  sdk-cli  -", "  cli      1.50x [1.50, 1.50]"]


def test_interval_counts_inf_at_the_top():
    assert qf.interval([float(i) for i in range(19)] + [math.inf]) == (pytest.approx(0.95), math.inf)
    assert qf.interval([float(i) for i in range(99)] + [math.inf])[1] == pytest.approx(94.05)
    assert qf.interval([math.inf] * 5) == (math.inf, math.inf)


def test_a_zero_other_price_is_an_unbounded_multiplier_not_a_failure(tmp_path):
    # other's 5-minute writes cost nothing; sdk-cli's and cli's cost what COEF says: relative to
    # other their multipliers are unbounded, a point the other-anchored solve cannot reach
    mult = lambda g, c: 0.0 if (g, c) == ("other", "cache_write_5m") else 1.0  # noqa: E731
    observations = synth_groups(grouped(COEF, mult), n=600)
    n_boot = 12
    wf = window_fit(observations, n_boot=n_boot)
    cat = by_name(wf)["group x category multiplier"]
    sol = cat.solution
    assert sol.diverged == {"cache_write_5m"}
    assert sol.multipliers[("sdk-cli", "cache_write_5m")] == math.inf
    assert sol.multipliers[("cli", "cache_write_5m")] == math.inf
    assert sol.multipliers[("sdk-cli", "output")] == pytest.approx(1.0, rel=1e-6)
    assert sol.params[cat.design.cols.index((OPUS, "cache_write_5m"))] == 0
    assert cat.fit.r2 == pytest.approx(1, abs=1e-9)  # the same predictions as the boundary point
    assert cat.boot_failed == cat.block_boot_failed == 0 and wf.groups.cv[cat.design.name].failed == 0
    assert sum("cache_write_5m" in b.diverged for b in cat.boot) == n_boot
    assert sum("cache_write_5m" in b.diverged for b in cat.block_boot) == n_boot
    text = "\n".join(qf.report_window(wf, GPROFILES))
    block = text[text.index("  fit group x category"):text.index("  fit full split")]
    assert "inf [inf, inf] [inf, inf]" in block
    assert (f"other price for cache_write_5m -> 0, so the multipliers there are unbounded (inf, counted at +inf "
            f"in the intervals), in the fit on all bins and {n_boot} bin / {n_boot} block resamples") in block


def test_no_sdk_cli_and_a_zero_other_price_is_diverged_not_unanchored(tmp_path):
    # the going-forward regime (cli and other, no sdk-cli) where other's price is truly 0: the
    # sdk-cli anchor has no tokens and must not settle vacuously as "no other tokens"
    observations = synth_groups(grouped(COEF, lambda g, c: {"cli": 1.0, "other": 0.0}[g]), n=200,
                                granges={"cli": GRANGES["cli"], "other": RANGES})
    n_boot = 8
    wf = window_fit(observations, n_boot=n_boot)
    for name in ("group multiplier", "group x category multiplier"):
        gf = by_name(wf)[name]
        sol = gf.solution
        assert sol.unanchored == set(), name
        assert sol.diverged == set(gf.design.keys), name
        assert all(sol.multipliers[("cli", key)] == math.inf for key in gf.design.keys), name
        assert all(sol.multipliers[("sdk-cli", key)] is None for key in gf.design.keys), name
        assert gf.fit.r2 == pytest.approx(1, abs=1e-9)
        assert gf.boot_failed == gf.block_boot_failed == 0
        assert all(b.diverged == set(gf.design.keys) and not b.unanchored for b in gf.boot + gf.block_boot)
    assert wf.cost_coefficients() == [0.0] * len(wf.columns.fitted)  # other costs nothing, not null
    text = "\n".join(qf.report_window(wf, GPROFILES))
    digest = text.split("entrypoint multipliers vs other (= 1x)", 1)[1].split("\nper profile:", 1)[0]
    assert "  the other price fits at 0 (other tokens look free)" in digest
    assert "  cli      inf [inf, inf]" in digest and "none: no other tokens" not in text


def test_forced_fallback_without_sdk_cli_uses_the_cli_anchor(monkeypatch):
    # cli at 1.5 times other, no sdk-cli; make the other-anchored solve fail: the sdk-cli anchor
    # (no tokens) must be passed over and the cli anchor's solution converted back
    observations = synth_groups(grouped(COEF, lambda g, c: {"cli": 1.5, "other": 1.0}[g]), n=200,
                                granges={"cli": GRANGES["cli"], "other": RANGES})
    real = qf.ScaledDesign._solve

    def fail_at_other(self, mo, start=None):
        if self.anchor == "other":
            raise qf.NotConverged("forced")
        return real(self, mo, start)

    monkeypatch.setattr(qf.ScaledDesign, "_solve", fail_at_other)
    wf = window_fit(observations)
    for name in ("group multiplier", "group x category multiplier"):
        sol = by_name(wf)[name].solution
        assert sol.unanchored == set() and sol.diverged == set(), name
        assert {k: v for k, v in sol.multipliers.items() if k[0] == "cli"} == pytest.approx(
            {("cli", key): 1.5 for key in by_name(wf)[name].design.keys}, rel=1e-6)
    assert dict(zip(wf.columns.fitted, wf.cost_coefficients())) == pytest.approx(
        {col: COEF.get(col, 0.0) for col in wf.columns.fitted}, rel=1e-6, abs=1e-12)
