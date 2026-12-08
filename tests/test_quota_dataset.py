from __future__ import annotations

import importlib
import json
import shutil
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"

sys.path.insert(0, str(SCRIPTS))
qd = importlib.import_module("quota_dataset")

MODEL = "claude-opus-5"
OTHER = "claude-sonnet-5"
DAY = "2026-12-02"


def t(hm: str) -> str:
    return f"{DAY}T{hm}:00.000Z"


def call(session: str, hm: str, *, model=MODEL, inp=1, w5=10, w1=0, read=100, out=5, sec="00") -> dict:
    return {"kind": "call", "session": session, "ts": f"{DAY}T{hm}:{sec}.000Z", "model": model,
            "input": inp, "cache_write_5m": w5, "cache_write_1h": w1, "cache_read": read, "output": out}


def span(session: str, profile, start: str, end: str | None, source="ccc") -> dict:
    return {"kind": "span", "source": source, "session": session, "profile": profile,
            "from": t(start), "until": None if end is None else t(end)}


def owner(session: str, account: str) -> dict:
    return {"kind": "span", "source": "session-owner", "session": session, "profile": None,
            "account": account, "from": None, "until": None}


def poll(profile: str, hm: str, values: dict[str, float], resets: dict[str, str | None] | None = None) -> dict:
    resets = resets or {}
    windows = []
    for key, v in values.items():
        w = {"key": key, "label": key, "utilization": v}
        ra = resets.get(key, "2026-12-08T05:00:00.165Z")
        if ra is not None:
            w["resets_at"] = ra
        windows.append(w)
    return {"profile": profile, "responded_at": t(hm), "outcome": "ok", "windows": windows}


def write_jsonl(path: Path, lines: list) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(x if isinstance(x, str) else json.dumps(x) + "\n" for x in lines))


def setup(tmp_path: Path, hosts: dict[str, list], polls: list, *, collected=t("23:00"),
          since: dict[str, str | None] | None = None, until: dict[str, str | None] | None = None):
    rec = tmp_path / "records"
    manifest = {"format": 2, "hosts": {}}
    for label, lines in hosts.items():
        write_jsonl(rec / f"{label}.jsonl", [dict(x, host=label) for x in lines])
        manifest["hosts"][label] = {"collected": collected if isinstance(collected, str) else collected[label],
                                    "since": (since or {}).get(label), "until": (until or {}).get(label),
                                    "counts": {}}
    (rec / "manifest.json").write_text(json.dumps(manifest))
    write_jsonl(tmp_path / "polls" / f"{DAY}.jsonl", polls)
    return rec, tmp_path / "polls"


def build(tmp_path, hosts, polls, since=None, until=None, **kw):
    rec, pd = setup(tmp_path, hosts, polls, **kw)
    return qd.build(rec, pd, since, until)


def S(value: float) -> dict:
    return {"seven_day": value}


def attr(header: dict) -> dict:
    return {p: a["calls"] for p, a in header["attributed"].items() if a["calls"]}


def unattr(header: dict) -> dict:
    return {r: u["calls"] for r, u in header["unattributed"].items() if u["calls"]}


def test_attribution_by_spans(tmp_path):
    header, _ = build(tmp_path, {"h1": [
        span("s1", "alpha", "09:00", "11:00"), call("s1", "10:00"),
        span("s2", "beta", "09:00", "11:00", source="brenn"), call("s2", "10:00"),
        span("s3", "alpha", "09:00", None), call("s3", "12:00"),
        span("s4", "alpha", "09:00", "10:00"), span("s4", "beta", "10:00", "11:00"),
        call("s4", "09:30"), call("s4", "10:00"), call("s4", "10:30"),
        span("s5", "alpha", "09:00", "10:00"), call("s5", "10:00"),
        span("s6", "alpha", "09:00", "11:00"), span("s6", "beta", "09:30", "11:00"), call("s6", "10:00"),
        span("s7", None, "09:00", "11:00"), call("s7", "10:00"),
        call("s8", "10:00"),
    ]}, [poll("alpha", "08:00", S(1)), poll("alpha", "12:30", S(2))])
    assert attr(header) == {"alpha": 3, "beta": 3}
    assert unattr(header) == {"outside_spans": 1, "ambiguous": 1, "no_profile": 1, "no_span": 1}
    assert header["unattributed"]["no_span"]["tokens"] == 116


def test_run_records_are_skipped(tmp_path):
    lines = [span("s1", "alpha", "09:00", "11:00"), call("s1", "10:00")]
    run = {"kind": "run", "inv": "i1", "ts": t("10:00"), "usage": []}
    polls = [poll("alpha", "08:00", S(1)), poll("alpha", "12:30", S(2))]
    plain, plain_obs = build(tmp_path / "plain", {"h1": lines}, polls)
    with_runs, runs_obs = build(tmp_path / "runs", {"h1": [run, *lines, dict(run, session=None)]}, polls)
    assert (with_runs, runs_obs) == (plain, plain_obs)


def test_manifest_of_another_format_says_to_collect_again(tmp_path):
    rec, pd = setup(tmp_path, {"h1": [call("s1", "10:00")]}, [poll("alpha", "08:00", S(1))])
    (rec / "manifest.json").write_text('{"format": 1, "hosts": {}}')
    with pytest.raises(qd.DatasetError) as e:
        qd.build(rec, pd, None, None)
    assert str(e.value) == (f"{rec / 'manifest.json'} is format 1; this reader reads format 2: "
                            f"remove {rec} and collect again with usage_collect.py")


def test_call_at_shared_endpoint_belongs_to_the_later_span(tmp_path):
    _, obs = build(tmp_path, {"h1": [
        span("s1", "alpha", "09:00", "10:00"), span("s1", "beta", "10:00", "11:00"),
        call("s1", "10:00", read=7),
    ]}, [poll("beta", "09:00", S(1)), poll("beta", "11:00", S(2)),
         poll("alpha", "09:00", S(1)), poll("alpha", "11:00", S(2))])
    by = {o["profile"]: o for o in obs}
    assert by["beta"]["calls"] == 1 and by["alpha"]["calls"] == 0


def test_session_owner_only_through_the_account_map(tmp_path):
    header, _ = build(tmp_path, {"h1": [
        span("s1", "alpha", "09:00", "11:00"), owner("s1", "acct-a"),
        span("s2", "beta", "09:00", "11:00"), owner("s2", "acct-b"),
        span("s3", "beta", "09:00", "11:00"), owner("s3", "acct-c"),
        span("s4", "gamma", "09:00", "11:00"), owner("s4", "acct-c"),
        span("s5", "alpha", "09:00", "10:00"), span("s5", "delta", "10:00", "11:00"),
        owner("s5", "acct-d"),
        owner("o1", "acct-a"), call("o1", "10:00"),
        owner("o2", "acct-c"), call("o2", "10:00"),
        owner("o3", "acct-d"), call("o3", "10:00"),
        owner("o4", "acct-a"), owner("o4", "acct-b"), call("o4", "10:00"),
    ]}, [poll("alpha", "08:00", S(1))])
    assert header["accounts"] == {"acct-a": "alpha", "acct-b": "beta"}
    assert header["accounts_conflicting"] == ["acct-c"]
    assert attr(header) == {"alpha": 1}
    assert unattr(header) == {"unknown_account": 3}


def test_same_session_id_on_two_hosts_is_two_sessions(tmp_path):
    header, _ = build(tmp_path, {
        "h1": [span("s1", "alpha", "09:00", "11:00"), call("s1", "10:00")],
        "h2": [call("s1", "10:00")],
    }, [poll("alpha", "08:00", S(1))])
    assert attr(header) == {"alpha": 1}
    assert unattr(header) == {"no_span": 1}
    assert header["hosts"] == {"h1": {"collected": t("23:00"), "calls": 1},
                               "h2": {"collected": t("23:00"), "calls": 1}}


def test_period_ends_at_earliest_collected_less_ten_minutes(tmp_path):
    header, obs = build(tmp_path, {"h1": [], "h2": []},
                        [poll("alpha", hm, S(v)) for hm, v in [("10:00", 1), ("10:45", 2), ("10:55", 3)]],
                        collected={"h1": t("11:00"), "h2": t("12:00")})
    assert header["until"] == t("10:50")
    assert [o["until"] for o in obs] == [t("10:45")]


def test_period_starts_at_latest_since_and_honours_flags(tmp_path):
    polls = [poll("alpha", f"{h:02d}:00", S(h)) for h in range(8, 16)]
    rec, pd = setup(tmp_path, {"h1": [], "h2": []}, polls, since={"h1": t("09:00"), "h2": t("10:00")})
    header, obs = qd.build(rec, pd, None, None)
    assert header["from"] == t("10:00")
    assert obs[0]["from"] == t("10:00")
    rec, pd = setup(tmp_path, {"h1": [], "h2": []}, polls, since={"h1": t("09:00")},
                    until={"h2": t("14:00")})
    header, obs = qd.build(rec, pd, qd.parse_when(t("11:00")), qd.parse_when(t("13:30")))
    assert (header["from"], header["until"]) == (t("11:00"), t("13:30"))
    assert [(o["from"], o["until"]) for o in obs] == [(t("11:00"), t("12:00")), (t("12:00"), t("13:00"))]
    header, _ = qd.build(rec, pd, None, None)
    assert (header["from"], header["until"]) == (t("09:00"), t("14:00"))


def test_unbounded_start_is_the_first_reading(tmp_path):
    header, _ = build(tmp_path, {"h1": []}, [poll("alpha", "08:00", S(1)), poll("alpha", "09:00", S(2))])
    assert header["from"] == t("08:00")


def test_empty_period_is_an_error(tmp_path, capsys):
    rec, pd = setup(tmp_path, {"h1": []}, [poll("alpha", "08:00", S(1))],
                    since={"h1": t("12:00")}, collected=t("12:05"))
    with pytest.raises(qd.DatasetError, match="empty"):
        qd.build(rec, pd, None, None)
    assert qd.main(["--records", str(rec), "--polls", str(pd), "--out", "-"]) == 1


def test_no_reading_in_the_period_is_an_error_and_writes_nothing(tmp_path, capsys):
    rec, pd = setup(tmp_path, {"h1": [span("s1", "alpha", "09:00", None), call("s1", "10:00")]},
                    [poll("alpha", "08:00", S(1)), poll("alpha", "08:30", S(2))], since={"h1": t("09:00")})
    with pytest.raises(qd.DatasetError, match=f"no quota reading in {pd} between {t('09:00')} and"):
        qd.build(rec, pd, None, None)
    out = tmp_path / "obs.jsonl"
    out.write_text("old observations\n")
    assert qd.main(["--records", str(rec), "--polls", str(pd), "--out", str(out)]) == 1
    assert "no quota reading" in capsys.readouterr().err
    assert out.read_text() == "old observations\n"


def test_observations_intervals_and_token_sums(tmp_path):
    _, obs = build(tmp_path, {
        "h1": [span("s1", "alpha", "09:00", None),
               call("s1", "10:00", sec="00"), call("s1", "10:05", model=OTHER, read=50),
               call("s1", "10:10", sec="00", read=1000)],
        "h2": [span("s9", "alpha", "09:00", None), call("s9", "10:07", out=500)],
    }, [poll("alpha", "10:00", {"seven_day": 1.2, "five_hour": 3.3}),
        poll("alpha", "10:10", {"seven_day": 1.6, "five_hour": 3.9}),
        poll("beta", "10:00", S(5.0)), poll("beta", "10:10", S(5.0))])
    by = {(o["profile"], o["window"]): o for o in obs}
    assert len(obs) == 3
    sd = by[("alpha", "seven_day")]
    assert (sd["from"], sd["until"]) == (t("10:00"), t("10:10"))
    assert sd["calls"] == 3
    assert sd["tokens"] == {"sdk-cli": {
        MODEL: {"input": 2, "cache_write_5m": 20, "cache_write_1h": 0, "cache_read": 1100, "output": 505},
        OTHER: {"input": 1, "cache_write_5m": 10, "cache_write_1h": 0, "cache_read": 50, "output": 5},
    }}
    assert list(sd["tokens"]["sdk-cli"]) == [MODEL, OTHER]
    assert by[("alpha", "five_hour")]["tokens"] == sd["tokens"]
    assert (sd["value_from"], sd["value_until"], sd["delta"]) == (1.2, 1.6, 0.4)
    assert sd["precise"] is True and sd["flag"] is None
    beta = by[("beta", "seven_day")]
    assert beta["calls"] == 0 and beta["tokens"] == {}


@pytest.mark.parametrize("label, group", [
    ("sdk-cli", "sdk-cli"), ("cli", "cli"), ("ccc", "other"), ("brenn", "other"), ("anything", "other"),
    (None, "sdk-cli"),
])
def test_entrypoint_group(label, group):
    assert qd.entrypoint_group(label) == group


def test_observations_split_tokens_by_entrypoint_group(tmp_path, capsys):
    rec, pd = setup(tmp_path, {"h1": [
        span("s1", "alpha", "09:00", None),
        dict(call("s1", "10:01", read=1), entrypoint="sdk-cli"),
        dict(call("s1", "10:02", read=2), entrypoint="cli"),
        dict(call("s1", "10:03", read=4), entrypoint="ccc"),
        dict(call("s1", "10:04", read=8, model=OTHER), entrypoint="brenn"),
        call("s1", "10:05", read=16),  # no entrypoint: sdk-cli
        dict(call("s1", "10:06", read=32), entrypoint=None),
    ]}, [poll("alpha", "10:00", S(1.0)), poll("alpha", "10:10", S(1.5))])
    header, obs = qd.build(rec, pd, None, None)
    (o,) = obs
    assert list(o["tokens"]) == ["sdk-cli", "cli", "other"]
    assert {g: {m: t["cache_read"] for m, t in ms.items()} for g, ms in o["tokens"].items()} == {
        "sdk-cli": {MODEL: 1 + 16 + 32}, "cli": {MODEL: 2}, "other": {MODEL: 4, OTHER: 8}}
    assert header["entrypoint_missing"] == 2
    assert {g: (v["calls"], v["labels"]) for g, v in header["groups"].items()} == {
        "sdk-cli": (3, {"sdk-cli": 1}), "cli": (1, {"cli": 1}), "other": (2, {"brenn": 1, "ccc": 1})}
    assert header["groups"]["other"]["tokens"] == (1 + 10 + 4 + 5) + (1 + 10 + 8 + 5)
    assert qd.main(["--records", str(rec), "--polls", str(pd), "--out", "-"]) == 0
    assert ("entrypoint groups (attributed calls): sdk-cli 3, cli 1, other 2 (brenn 1, ccc 1); "
            "2 without an entrypoint, put in sdk-cli") in capsys.readouterr().err


def flags(tmp_path, pairs: list[tuple[str, dict, dict | None]]) -> list:
    _, obs = build(tmp_path, {"h1": []},
                   [poll("alpha", hm, v, r) for hm, v, r in pairs])
    return [(o["flag"], o["precise"]) for o in obs]


def test_flags(tmp_path):
    R = "seven_day"
    got = flags(tmp_path, [
        ("08:00", {R: 10.1}, {R: "2026-12-08T05:00:00.165Z"}),
        ("08:10", {R: 10.3}, {R: "2026-12-08T04:59:59.875+00:00"}),  # jitter
        ("08:20", {R: 0.0}, {R: "2026-12-15T05:00:00Z"}),             # reset, to a whole 0
        ("08:30", {R: 0.2}, {R: None}),                               # resets_at gone
        ("08:40", {R: 0.4}, {R: None}),                               # none before: no reset
        ("08:50", {R: 99.9}, {R: None}),
        ("09:00", {R: 100.0}, {R: None}),                             # saturated
        ("09:10", {R: 100.0}, {R: None}),                             # saturated
        ("09:20", {R: 50.1}, {R: None}),                              # saturated wins over decrease
        ("09:30", {R: 49.6}, {R: None}),                              # decrease
        ("09:40", {R: 50}, {R: None}),                                # whole: not precise
    ])
    assert got == [(None, True), ("reset", False), ("reset", False), (None, True), (None, True),
                   ("saturated", False), ("saturated", False), ("saturated", False),
                   ("decrease", True), (None, False)]


def test_five_hour_resets_at_appearing_is_not_a_reset(tmp_path):
    F = "five_hour"
    got = flags(tmp_path, [("08:00", {F: 0.1}, {F: None}),
                           ("08:10", {F: 0.5}, {F: "2026-12-02T13:00:00Z"})])
    assert got == [(None, True)]


def test_header_counts_profile_with_calls_and_no_readings(tmp_path):
    header, _ = build(tmp_path, {"h1": [
        span("s1", "omega", "09:00", None), call("s1", "10:00"), call("s1", "10:30"),
        span("s2", "alpha", "09:00", None), call("s2", "10:00"),
        span("s3", "alpha", "09:00", None), call("s3", "23:30"),  # after the period
    ]}, [poll("alpha", "08:00", S(1)), poll("alpha", "09:00", S(2)), poll("beta", "09:00", S(2))])
    assert header["kind"] == "dataset" and header["format"] == 2
    assert header["attributed"] == {
        "alpha": {"calls": 1, "tokens": 116, "readings": True},
        "beta": {"calls": 0, "tokens": 0, "readings": True},
        "omega": {"calls": 2, "tokens": 232, "readings": False},
    }
    assert header["polls"]["readings"] == {"seven_day": 3}
    assert set(header["unattributed"]) == set(qd.REASONS)


@pytest.mark.parametrize("damage, match", [
    (lambda rec: (rec / "h2.jsonl").unlink(), "missing"),
    (lambda rec: (rec / "manifest.json").write_text('{"format": 9, "hosts": {}}'), "manifest"),
    (lambda rec: (rec / "manifest.json").unlink(), "manifest"),
    (lambda rec: (rec / "h1.jsonl").write_text('{"kind":"call"\n'), "not JSON"),
    (lambda rec: (rec / "h1.jsonl").write_text('{"kind":"call","session":"s","ts":"x","model":"m"}\n'),
     "not a time"),
    (lambda rec: (rec / "manifest.json").write_text('{"format": 2, "hosts": {}}'), "names no host"),
    (lambda rec: (rec / "manifest.json").write_text('{"format": 2, "hosts": {"h1": 3}}'), "not an object"),
    (lambda rec: write_jsonl(rec / "h1.jsonl", [dict(call("s1", "10:00"), output=-1)]), "not a token count"),
    (lambda rec: write_jsonl(rec / "h1.jsonl", [dict(call("s1", "10:00"), output=True)]), "not a token count"),
    (lambda rec: write_jsonl(rec / "h1.jsonl", [{k: v for k, v in call("s1", "10:00").items() if k != "model"}]),
     "call without a model"),
    (lambda rec: write_jsonl(rec / "h1.jsonl", [span("s1", "alpha", "09:00", None, source="x")]),
     "unknown span source"),
    (lambda rec: write_jsonl(rec / "h1.jsonl", [dict(owner("s1", "a"), account=None)]),
     "session-owner span without an account"),
    (lambda rec: write_jsonl(rec / "h1.jsonl", [span("s1", 3, "09:00", None)]), "profile is not a string"),
    (lambda rec: write_jsonl(rec / "h1.jsonl", [dict(call("s1", "10:00"), entrypoint=7)]),
     "entrypoint is not a string"),
    (lambda rec: write_jsonl(rec / "h1.jsonl", [{k: v for k, v in call("s1", "10:00").items() if k != "session"}]),
     "not a record with a session"),
    (lambda rec: write_jsonl(rec / "h1.jsonl", [dict(call("s1", "10:00"), kind="other")]), "unknown record kind"),
    (lambda rec: shutil.rmtree(rec.parent / "polls"), "poll log directory not found"),
])
def test_damaged_inputs_are_errors(tmp_path, damage, match):
    rec, pd = setup(tmp_path, {"h1": [call("s1", "10:00")], "h2": []}, [poll("alpha", "08:00", S(1))])
    damage(rec)
    with pytest.raises(qd.DatasetError, match=match):
        qd.build(rec, pd, None, None)


def test_output_file_replaced_whole(tmp_path, capsys):
    rec, pd = setup(tmp_path, {"h1": [span("s1", "alpha", "09:00", None), call("s1", "10:00")]},
                    [poll("alpha", "09:00", S(1.1)), poll("alpha", "11:00", S(1.5))])
    out = tmp_path / "state" / "obs.jsonl"
    out.parent.mkdir()
    out.write_text("old content that is much longer than what replaces it\n" * 100)
    assert qd.main(["--records", str(rec), "--polls", str(pd), "--out", str(out)]) == 0
    lines = [json.loads(x) for x in out.read_text().splitlines()]
    assert [x["kind"] for x in lines] == ["dataset", "observation"]
    assert lines[1]["calls"] == 1
    assert list(out.parent.iterdir()) == [out]
    err = capsys.readouterr().err
    assert "attributed: alpha 1 calls" in err and "unattributed: none" in err


def test_stdout_output(tmp_path, capsys):
    rec, pd = setup(tmp_path, {"h1": []}, [poll("alpha", "09:00", S(1.1)), poll("alpha", "11:00", S(1.5))])
    assert qd.main(["--records", str(rec), "--polls", str(pd), "--out", "-"]) == 0
    assert len(capsys.readouterr().out.splitlines()) == 2


def test_default_output_under_xdg_state(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    rec, pd = setup(tmp_path, {"h1": []}, [poll("alpha", "09:00", S(1.1)), poll("alpha", "11:00", S(1.5))])
    assert qd.main(["--records", str(rec), "--polls", str(pd)]) == 0
    assert (tmp_path / "xdg" / "ccc-agentgen" / "quota-observations.jsonl").is_file()
