from __future__ import annotations

import importlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"

sys.path.insert(0, str(SCRIPTS))
qr = importlib.import_module("quota_readings")


def utc(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(timezone.utc)


def poll(windows: list[dict], *, profile="alpha", at="2026-12-02T10:00:00.123456789Z",
         body=None, outcome="ok") -> dict:
    d = {"profile": profile, "requested_at": at, "responded_at": at, "outcome": outcome,
         "windows": windows}
    if body is not None:
        d["body"] = body if isinstance(body, str) else json.dumps(body)
    return d


def win(key: str, util: float, resets_at: str | None = "2026-12-08T05:00:00.165360Z") -> dict:
    d = {"key": key, "label": key, "utilization": util}
    if resets_at is not None:
        d["resets_at"] = resets_at
    return d


def limit(group, kind, percent_precise, *, display=None, surface=None, scoped=True) -> dict:
    scope = {"model": {"id": None, "display_name": display} if display else None,
             "surface": surface} if scoped else None
    return {"kind": kind, "group": group, "percent": 0, "scope": scope,
            "percent_precise": percent_precise}


def write_polls(d: Path, files: dict[str, list]) -> Path:
    d.mkdir(parents=True, exist_ok=True)
    for name, lines in files.items():
        (d / name).write_text("".join(x if isinstance(x, str) else json.dumps(x) + "\n" for x in lines))
    return d


def one(p: dict) -> dict[str, qr.Reading]:
    return {r.window: r for r in qr.poll_readings(p)}


def test_windows_only_gives_whole_numbers_not_precise():
    rs = one(poll([win("five_hour", 4), win("seven_day", 39)]))
    assert rs["seven_day"].value == 39 and rs["seven_day"].precise is False
    assert rs["five_hour"].value == 4 and rs["five_hour"].precise is False
    assert rs["seven_day"].profile == "alpha"
    assert rs["seven_day"].resets_at == utc("2026-12-08T05:00:00.165360Z")


def test_body_precise_values_for_fixed_windows():
    body = {"five_hour": {"utilization": 4.0, "utilization_precise": 3.2},
            "seven_day": {"utilization": 39.0, "utilization_precise": 38.6}}
    rs = one(poll([win("five_hour", 4), win("seven_day", 39)], body=body))
    assert (rs["five_hour"].value, rs["five_hour"].precise) == (3.2, True)
    assert (rs["seven_day"].value, rs["seven_day"].precise) == (38.6, True)


@pytest.mark.parametrize("entry, key", [
    (limit("weekly", "weekly_scoped", 38.8, display="Fable"), "7-day_fable"),
    (limit("weekly", "weekly_scoped", 38.8, display="Opus 4.8"), "7-day_opus_4_8"),
    (limit("weekly", "weekly_scoped", 38.8, surface="Claude Code"), "7-day_claude_code"),
    (limit("session", "session_scoped", 38.8, display="Fable"), "5-hour_fable"),
    (limit("monthly", "m", 38.8, display="Fable"), "monthly_fable"),
    (limit(None, "odd kind", 38.8), "odd_kind_odd_kind"),
])
def test_scoped_window_matched_through_limits(entry, key):
    rs = one(poll([win(key, 39)], body={"limits": [entry]}))
    assert (rs[key].value, rs[key].precise) == (38.8, True)


def test_same_display_name_under_weekly_and_session_each_match_their_own_key():
    body = {"limits": [limit("session", "s", 4.4, display="Fable"),
                       limit("weekly", "w", 38.8, display="Fable")]}
    rs = one(poll([win("5-hour_fable", 5), win("7-day_fable", 39)], body=body))
    assert rs["5-hour_fable"].value == 4.4
    assert rs["7-day_fable"].value == 38.8


def test_first_matching_entry_wins():
    body = {"limits": [limit("weekly", "w", 38.1, display="Fable"),
                       limit("weekly", "w", 38.9, display="Fable")]}
    assert one(poll([win("7-day_fable", 39)], body=body))["7-day_fable"].value == 38.1


def test_unscoped_entry_never_matches():
    body = {"limits": [limit("weekly", "weekly_all", 38.6, scoped=False)]}
    r = one(poll([win("7-day_weekly_all", 39)], body=body))["7-day_weekly_all"]
    assert (r.value, r.precise) == (39, False)


def test_topic_key():
    assert qr.topic_key("7-day", "Opus 4.8") == "7-day_opus_4_8"
    assert qr.topic_key("7-day", "  Ünï--x__ ") == "7-day_n_--x"
    assert qr.topic_key("_a", "b_") == "a_b"


@pytest.mark.parametrize("body", [
    {"seven_day": {"utilization_precise": 40.2}},   # ceiling 41, not 39
    "not json {",
    {"something_else": 1},
    {"seven_day": {"utilization_precise": "38.6"}},
    [1, 2],
])
def test_unusable_body_falls_back_to_the_element(body):
    r = one(poll([win("seven_day", 39)], body=body))["seven_day"]
    assert (r.value, r.precise) == (39, False)


def test_non_whole_utilization_without_body_is_precise():
    r = one(poll([win("seven_day", 38.6)]))["seven_day"]
    assert (r.value, r.precise) == (38.6, True)


def test_non_ok_and_unparseable_lines_are_counted_and_yield_nothing(tmp_path):
    d = write_polls(tmp_path / "polls", {"2026-12-02.jsonl": [
        poll([win("seven_day", 39)]),
        poll([win("seven_day", 39)], outcome="transport"),
        poll([], outcome="http"),
        "this is not json\n",
        "[1]\n",
        "\n",
    ]})
    readings, counts = qr.read_polls(d)
    assert len(readings) == 1
    assert counts.lines == 5
    assert counts.bad_lines == 2
    assert counts.polls == {"ok": 1, "transport": 1, "http": 1}
    assert counts.readings == {"seven_day": 1}
    assert counts.precise == {}


def test_malformed_ok_polls_and_elements_are_counted_and_yield_nothing(tmp_path):
    no_profile = poll([win("seven_day", 39)])
    del no_profile["profile"]
    bad_time = poll([win("seven_day", 39)], at="yesterday")
    no_windows = poll([])
    no_windows["windows"] = None
    d = write_polls(tmp_path / "polls", {"2026-12-02.jsonl": [
        no_profile, bad_time, no_windows,
        poll([win("seven_day", 39), {"label": "x", "utilization": 4}, win("five_hour", None),
              {"key": "five_hour", "utilization": "4"}, "seven_day"]),
    ]})
    readings, counts = qr.read_polls(d)
    assert [r.window for r in readings] == ["seven_day"]
    assert counts.bad_lines == 0
    assert counts.polls == {"ok": 4}
    assert counts.malformed_polls == 3
    assert counts.malformed_windows == 4
    assert counts.to_json()["malformed_windows"] == 4


def test_timestamps_parse():
    r = one(poll([win("seven_day", 39, "2026-12-08T05:00:00+00:00")],
                 at="2026-11-29T14:48:03.754706735Z"))["seven_day"]
    assert r.at == utc("2026-11-29T14:48:03.754706Z")
    assert r.resets_at == utc("2026-12-08T05:00:00Z")
    r = one(poll([win("seven_day", 39, "2026-12-08T04:59:59.875634Z")]))["seven_day"]
    assert r.resets_at == utc("2026-12-08T04:59:59.875634Z")


def test_files_read_in_name_order_and_sorted(tmp_path):
    d = write_polls(tmp_path / "polls", {
        "2026-12-03.jsonl": [poll([win("seven_day", 41)], at="2026-12-03T00:00:00Z")],
        "2026-12-02.jsonl": [poll([win("seven_day", 40)], at="2026-12-02T00:00:00Z"),
                             poll([win("seven_day", 9)], profile="beta", at="2026-12-02T00:00:00Z")],
        "notes.txt": ["ignored\n"],
    })
    readings, _ = qr.read_polls(d)
    assert [(r.profile, r.value) for r in readings] == [("alpha", 40), ("alpha", 41), ("beta", 9)]


def test_since_until_bound_responded_at(tmp_path):
    d = write_polls(tmp_path / "polls", {"2026-12-02.jsonl": [
        poll([win("seven_day", v)], at=f"2026-12-02T{h:02d}:00:00Z") for v, h in [(1, 1), (2, 2), (3, 3)]
    ]})
    readings, counts = qr.read_polls(d, utc("2026-12-02T02:00:00Z"), utc("2026-12-02T03:00:00Z"))
    assert [r.value for r in readings] == [2]
    assert counts.readings == {"seven_day": 1}


def test_missing_or_empty_directory_is_an_error(tmp_path):
    with pytest.raises(qr.ReadError):
        qr.read_polls(tmp_path / "nope")
    (tmp_path / "empty").mkdir()
    with pytest.raises(qr.ReadError):
        qr.read_polls(tmp_path / "empty")
    assert qr.main(["--polls", str(tmp_path / "nope")]) == 1


def test_cli_prints_one_reading_per_line(tmp_path, capsys):
    d = write_polls(tmp_path / "polls", {"2026-12-02.jsonl": [
        poll([win("seven_day", 39)], body={"seven_day": {"utilization_precise": 38.6}})]})
    assert qr.main(["--polls", str(d)]) == 0
    out = [json.loads(x) for x in capsys.readouterr().out.splitlines()]
    assert out == [{"profile": "alpha", "window": "seven_day", "at": "2026-12-02T10:00:00.123456Z",
                    "value": 38.6, "precise": True, "resets_at": "2026-12-08T05:00:00.165360Z"}]


def test_default_polls_dir_honours_xdg(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    assert qr.default_polls_dir() == tmp_path / "claude-usage-mqtt" / "polls"
