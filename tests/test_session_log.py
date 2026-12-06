from __future__ import annotations

import importlib
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "session_log.py"


sys.path.insert(0, str(SCRIPT.parent))
sl = importlib.import_module("session_log")


def ts(sec: int) -> str:
    return f"2026-12-01T10:{sec // 60:02d}:{sec % 60:02d}.000Z"


def dt(sec: int) -> datetime:
    return datetime(2026, 12, 1, 10, sec // 60, sec % 60, tzinfo=timezone.utc)


def api(sec: int, model: str = "claude-opus-5", ttl: str | None = "1h") -> dict:
    d = {"type": "api-request", "timestamp": ts(sec), "params": {"model": model}}
    if ttl is not None:
        d["cacheControl"] = [{"value": {}}, {"value": {"type": "ephemeral", "ttl": ttl}}]
    return d


def resp(mid: str, sec: int, model: str | None = "claude-opus-5", *, inp: int = 1, read: int = 0,
         w5: int = 0, w1: int = 0, out: int = 2, split: bool = True, content=None,
         entrypoint: str | None = "sdk-cli", **extra) -> dict:
    usage = {"input_tokens": inp, "output_tokens": out, "cache_read_input_tokens": read,
             "cache_creation_input_tokens": w5 + w1}
    if split:
        usage["cache_creation"] = {"ephemeral_5m_input_tokens": w5, "ephemeral_1h_input_tokens": w1}
    msg = {"id": mid, "usage": usage, "content": content or []}
    if model is not None:
        msg["model"] = model
    d = {"type": "assistant", "timestamp": ts(sec), "requestId": "req_" + mid,
         "message": msg, **extra}
    if entrypoint is not None:
        d["entrypoint"] = entrypoint
    return d


def user(content, **extra) -> dict:
    return {"type": "user", "message": {"role": "user", "content": content}, **extra}


def tool_use(tid: str, name: str, **inp) -> dict:
    return {"type": "tool_use", "id": tid, "name": name, "input": inp}


def tool_result(tid: str) -> dict:
    return {"type": "tool_result", "tool_use_id": tid, "content": "SECRET-RESULT-TEXT"}


def write(path: Path, lines: list, tail: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(x, separators=(",", ":")) + "\n" for x in lines) + tail)
    return path


def read(tmp_path, lines, triggers=True, tail=""):
    return sl.read_session_file(write(tmp_path / "s.jsonl", lines, tail), triggers=triggers)


def test_one_response_on_several_lines_is_one_request(tmp_path):
    sf = read(tmp_path, [
        api(0),
        resp("m1", 3, inp=5, read=7, w1=11, out=13),
        resp("m1", 4, inp=99, read=99, w1=99, out=99),
        resp("m1", 5, inp=99),
    ])
    assert len(sf.requests) == 1
    r = sf.requests[0]
    assert (r.input, r.cache_read, r.cache_write_1h, r.output) == (5, 7, 11, 13)
    assert r.key == ("m1", "req_m1")
    assert r.ts == dt(3)


def test_synthetic_and_usage_less_lines_yield_nothing_and_keep_the_pending_request(tmp_path):
    no_usage = resp("m0", 1)
    del no_usage["message"]["usage"]
    sf = read(tmp_path, [
        api(0),
        resp("syn", 1, model="<synthetic>"),
        no_usage,
        resp("m1", 3),
    ])
    assert [r.message_id for r in sf.requests] == ["m1"]
    assert sf.requests[0].start == dt(0)
    assert sf.unanswered == 0


def test_line_without_message_id_counts_each_time_and_does_not_pair(tmp_path):
    a = resp("", 1)
    b = resp("", 2)
    sf = read(tmp_path, [api(0), a, b, resp("m1", 3)])
    assert [r.message_id for r in sf.requests] == ["", "", "m1"]
    assert sf.requests[0].start is None and sf.requests[1].start is None
    assert sf.requests[2].start == dt(0)


def test_pairing_start_ttl_and_model(tmp_path):
    no_cc = api(10, ttl=None)
    defaulted = api(20)
    defaulted["cacheControl"] = [{"value": {"type": "ephemeral"}}]
    sf = read(tmp_path, [
        api(0, model="claude-params-model", ttl="1h"),
        resp("m1", 3, model="claude-response-model"),
        no_cc,
        resp("m2", 12, model=None),
        defaulted,
        resp("m3", 22, model=None),
    ])
    r1, r2, r3 = sf.requests
    assert (r1.start, r1.ttl, r1.model) == (dt(0), "1h", "claude-response-model")
    assert (r2.start, r2.ttl, r2.model) == (dt(10), None, "claude-opus-5")
    assert (r3.start, r3.ttl) == (dt(20), "5m")


def test_unanswered_requests(tmp_path):
    sf = read(tmp_path, [
        api(0), api(5),  # the first is replaced before an answer
        resp("m1", 8),
        resp("m2", 9),  # unpaired
        api(10), api(11), api(12),
        resp("m3", 13),
        api(20),  # left at end of file
    ])
    m1, m2, m3 = sf.requests
    assert sf.unanswered == 4
    assert m1.unanswered_before == 1 and m1.start == dt(5)
    assert m2.unanswered_before == 0
    assert m3.unanswered_before == 2 and m3.start == dt(12)


def test_overlapping_requests_pair_by_request_ref(tmp_path):
    sf = read(tmp_path, [
        user("first"),
        {**api(0, ttl="1h"), "id": "ra"},
        {**api(2, ttl="5m"), "id": "rb"},
        resp("ma", 1, requestRef="ra"),  # logged after rb was sent
        resp("mb", 4, requestRef="rb"),
        {**api(6), "id": "rc"},
        resp("mc", 8, requestRef="rc"),
    ])
    ma, mb, mc = sf.requests
    assert (ma.start, ma.ttl, ma.trigger, ma.prev) == (dt(0), "1h", "user message", None)
    assert (mb.start, mb.ttl, mb.trigger) == (dt(2), "5m", sl.TRIGGER_RETRY)
    assert mb.prev == sl.Prev(dt(0), "1h", ma.cached)
    assert mc.prev == sl.Prev(dt(2), "5m", mb.cached)
    assert sf.unanswered == 0
    assert [r.unanswered_before for r in sf.requests] == [0, 0, 0]


def test_request_ref_answered_out_of_order_and_unanswered_between(tmp_path):
    sf = read(tmp_path, [
        {**api(0), "id": "ra"},
        {**api(1), "id": "rx"},  # never answered
        {**api(2), "id": "rb"},
        resp("mb", 3, requestRef="rb", read=7, w1=3),
        resp("ma", 4, requestRef="ra", read=5, w5=2),
        resp("copy", 5, requestRef="elsewhere", read=9),
    ])
    mb, ma, copy = sf.requests
    assert (mb.start, ma.start) == (dt(2), dt(0))
    assert sf.unanswered == 1
    assert (mb.unanswered_before, ma.unanswered_before) == (1, 0)
    # prev and shared_read follow send order, not response order.
    assert ma.prev is None
    assert mb.prev == sl.Prev(dt(0), "1h", ma.cached)
    assert (ma.shared_read, mb.shared_read, copy.shared_read) == (5, 5, 5)


def test_unpaired_response_before_any_paired_keeps_its_own_read(tmp_path):
    sf = read(tmp_path, [
        {**api(0), "id": "ra"},
        resp("copy", 1, requestRef="elsewhere", read=9),
        resp("ma", 2, requestRef="ra", read=5),
    ])
    copy, ma = sf.requests
    assert (copy.shared_read, ma.shared_read) == (9, 5)


def test_request_ref_from_another_file_is_unpaired(tmp_path):
    sf = read(tmp_path, [
        {**api(0), "id": "ra"},
        resp("copy", 1, requestRef="elsewhere"),
        resp("ma", 2, requestRef="ra"),
        resp("again", 3, requestRef="ra"),
    ])
    copy, ma, again = sf.requests
    assert copy.start is None and again.start is None
    assert ma.start == dt(0)
    assert sf.unanswered == 0


def test_response_without_request_ref_takes_the_latest_untaken_request(tmp_path):
    sf = read(tmp_path, [
        {**api(0), "id": "ra"},
        resp("ma", 1, requestRef="ra"),
        resp("m2", 2),  # the latest request is taken
        {**api(3), "id": "rb"},
        resp("m3", 4),
        resp("m4", 5, requestRef="rb"),  # already taken by m3
    ])
    ma, m2, m3, m4 = sf.requests
    assert (ma.start, m2.start, m3.start, m4.start) == (dt(0), None, dt(3), None)
    assert sf.unanswered == 0


def test_api_request_without_timestamp_is_ignored(tmp_path):
    bad = api(0)
    del bad["timestamp"]
    sf = read(tmp_path, [bad, resp("m1", 3)])
    assert sf.requests[0].start is None
    assert sf.unanswered == 0


def test_unpaired_response_has_no_request_side(tmp_path):
    sf = read(tmp_path, [resp("m1", 3, read=40)])
    r = sf.requests[0]
    assert (r.start, r.ttl, r.trigger, r.prev) == (None, None, None, None)
    assert r.shared_read == 40


def test_triggers(tmp_path):
    lines = [
        api(0),
        resp("m1", 1, content=[
            tool_use("t1", "Bash", command="cd x && ccc run lead 'go'"),
            tool_use("t2", "Agent", subagent_type="explorer"),
            tool_use("t3", "Read", file_path="/x"),
        ]),
        user([tool_result("t1"), tool_result("t2")]),
        api(10),
        resp("m2", 11),
        user([tool_result("t3")]),
        user("<command-name>/clear</command-name>"),  # leaves it unchanged
        user("ignored", isMeta=True),  # leaves it unchanged
        api(20),
        resp("m3", 21),
        api(30),  # no new input
        resp("m4", 31),
        user("<task-notification><tool-use-id>t1</tool-use-id></task-notification>"),
        api(40),
        resp("m5", 41),
        user([{"type": "text", "text": "  please continue"}]),
        api(50),
        resp("m6", 51),
        user("<local-command-stdout>x</local-command-stdout>"),
        api(60),
        resp("m7", 61),
        user("<task-notification>no id</task-notification>"),
        api(70),
        resp("m8", 71),
        user([tool_result("unknown")]),
        api(80),
        resp("m9", 81),
    ]
    sf = read(tmp_path, lines)
    assert [r.trigger for r in sf.requests] == [
        "first",
        "tool: Agent(explorer), ccc run",
        "tool: Read",
        "(no new input: retry, continuation)",
        "bg done: ccc run",
        "user message",
        "(no new input: retry, continuation)",
        "bg done: ?",
        "tool: ?",
    ]
    plain = sl.read_session_file(tmp_path / "s.jsonl", triggers=False)
    assert [r.trigger for r in plain.requests] == [None] * 9
    strip = [dict(vars(r), trigger=None) for r in sf.requests]
    assert [vars(r) for r in plain.requests] == strip


def test_tool_labels():
    assert sl.tool_label("Bash", {"command": "ccc resume abc"}) == "ccc resume"
    assert sl.tool_label("Bash", {"command": "echo xccc run"}) == "Bash"
    assert sl.tool_label("Task", {}) == "Agent(default)"
    assert sl.tool_label("Edit", {}) == "Edit"


def test_prev_and_shared_read_per_model(tmp_path):
    sf = read(tmp_path, [
        api(0, model="A", ttl="1h"), resp("a1", 1, model="A", read=100, w1=10, w5=1),
        api(10, model="B", ttl="5m"), resp("b1", 11, model="B", read=50, w5=5),
        resp("x", 12, model="A", read=7),  # unpaired: not in the chain
        api(20, model="A", ttl="5m"), resp("a2", 21, model="A", read=200, w1=20),
        api(30, model="B", ttl="1h"), resp("b2", 31, model="B", read=60),
        api(40, model="A"), resp("a3", 41, model="A", read=300),
    ])
    a1, b1, x, a2, b2, a3 = sf.requests
    assert a1.prev is None and a1.shared_read == 100
    assert b1.prev is None and b1.shared_read == 50
    assert x.prev is None and x.shared_read == 100
    assert a2.prev == sl.Prev(dt(0), "1h", 111) and a2.shared_read == 100
    assert b2.prev == sl.Prev(dt(10), "5m", 55) and b2.shared_read == 50
    assert a3.prev == sl.Prev(dt(20), "5m", 220) and a3.shared_read == 100


def test_write_split(tmp_path):
    inconsistent = resp("m3", 3, w5=10, w1=10)
    inconsistent["message"]["usage"]["cache_creation_input_tokens"] = 25
    sf = read(tmp_path, [
        resp("m1", 1, w5=3, w1=4),
        resp("m2", 2, w5=6, split=False),
        inconsistent,
    ])
    m1, m2, m3 = sf.requests
    assert (m1.cache_write_5m, m1.cache_write_1h) == (3, 4)
    assert (m2.cache_write_5m, m2.cache_write_1h) == (6, 0)
    assert (m3.cache_write_5m, m3.cache_write_1h) == (25, 0)


def test_usage_property_and_speed(tmp_path):
    fast = resp("m1", 1, inp=1, read=2, w5=3, w1=4, out=5)
    fast["message"]["usage"]["speed"] = "fast"
    sf = read(tmp_path, [fast, resp("m2", 2)])
    assert sf.requests[0].speed == "fast"
    assert sf.requests[0].usage == {
        "input_tokens": 1, "output_tokens": 5, "cache_read_input_tokens": 2,
        "cache_creation_input_tokens": 7,
        "cache_creation": {"ephemeral_5m_input_tokens": 3, "ephemeral_1h_input_tokens": 4},
        "speed": "fast",
    }
    assert "speed" not in sf.requests[1].usage
    assert sl.cache_writes(sf.requests[0].usage) == (3, 4)


def test_agent_setting_entrypoint_owner_and_bad_lines(tmp_path):
    sf = read(tmp_path, [
        {"type": "queue-operation", "entrypoint": None},
        {"type": "summary", "entrypoint": "cli"},
        {"type": "agent-setting", "agentSetting": "lead"},
        {"type": "agent-setting", "agentSetting": ""},
        {"type": "session-owner", "accountUuid": "acct-1", "organizationUuid": "org", "sessionId": "s"},
        resp("m1", 1, entrypoint="sdk-cli"),
        {"type": "session-owner", "accountUuid": "acct-2"},
        {"type": "session-owner", "accountUuid": "acct-1"},
        {"type": "agent-setting", "agentSetting": "worker"},
    ], tail='{"type":"assistant","message":{"id":"m2","usage":{"inp')
    assert sf.agent_setting == "worker"
    assert sf.entrypoint == "cli"
    assert sf.requests[0].entrypoint == "sdk-cli"
    assert sf.owner_accounts == ["acct-1", "acct-2"]
    assert sf.bad_lines == 1
    assert [r.message_id for r in sf.requests] == ["m1"]


def test_entrypoint_found_without_trigger_reading(tmp_path):
    sf = read(tmp_path, [user("hi", entrypoint="cli"), resp("m1", 1, entrypoint=None)], triggers=False)
    assert sf.entrypoint == "cli"


def test_assistant_line_naming_a_marker_is_still_a_response(tmp_path):
    sf = read(tmp_path, [resp("m1", 1, content=[tool_use("t", "X", kind="agent-setting")])])
    assert sf.agent_setting is None
    assert [r.message_id for r in sf.requests] == ["m1"]


@pytest.mark.parametrize("triggers", [True, False])
def test_lines_with_spaced_separators_are_read(tmp_path, triggers):
    path = tmp_path / "s.jsonl"
    path.write_text("".join(json.dumps(x) + "\n" for x in [
        {"type": "agent-setting", "agentSetting": "a"},
        {"type": "session-owner", "accountUuid": "acct-1"},
        user([tool_result("t1")]),
        api(0),
        resp("m1", 1),
    ]))
    sf = sl.read_session_file(path, triggers=triggers)
    assert (sf.agent_setting, sf.owner_accounts) == ("a", ["acct-1"])
    assert [(r.message_id, r.start) for r in sf.requests] == [("m1", dt(0))]
    assert sf.requests[0].trigger == ("tool: ?" if triggers else None)


def test_naive_timestamps_are_utc(tmp_path):
    line = resp("m1", 1)
    line["timestamp"] = "2026-12-01T10:00:01"
    sf = read(tmp_path, [line])
    assert sf.requests[0].ts == dt(1)


def test_iter_session_files(tmp_path):
    root = tmp_path / "projects"
    p1 = root / "-home-u-a"
    p2 = root / "-home-u-b"
    for f in ["s2.jsonl", "s1.jsonl", "s1/subagents/agent-b.jsonl", "s1/subagents/agent-a.jsonl",
              "s0/subagents/agent-z.jsonl", "s1/subagents/agent-a.meta.json", "notes.txt"]:
        write(p1 / f, [])
    write(p2 / "s9.jsonl", [])
    (p1 / "dir.jsonl").mkdir()
    got = [(p.relative_to(root).as_posix(), proj, sess, sub)
           for p, proj, sess, sub in sl.iter_session_files([root])]
    assert got == [
        ("-home-u-a/s1.jsonl", "-home-u-a", "s1", False),
        ("-home-u-a/s2.jsonl", "-home-u-a", "s2", False),
        ("-home-u-a/s0/subagents/agent-z.jsonl", "-home-u-a", "s0", True),
        ("-home-u-a/s1/subagents/agent-a.jsonl", "-home-u-a", "s1", True),
        ("-home-u-a/s1/subagents/agent-b.jsonl", "-home-u-a", "s1", True),
        ("-home-u-b/s9.jsonl", "-home-u-b", "s9", False),
    ]
    only_b = [p.name for p, *_ in sl.iter_session_files([root], project_filter="u-b")]
    assert only_b == ["s9.jsonl"]

    old = 1_000_000_000
    os.utime(p1 / "s1.jsonl", (old, old))
    os.utime(p1 / "s1/subagents/agent-a.jsonl", (old, old))
    recent = [p.name for p, *_ in sl.iter_session_files([root], project_filter="u-a",
                                                        since_epoch=old + 1)]
    assert recent == ["s2.jsonl", "agent-z.jsonl", "agent-b.jsonl"]


def test_iter_session_files_yields_a_file_deleted_after_listing(tmp_path):
    root = tmp_path / "projects"
    write(root / "p" / "a.jsonl", [])
    gone = write(root / "p" / "b.jsonl", [])
    walk = sl.iter_session_files([root], since_epoch=0)
    assert next(walk)[0] == root / "p" / "a.jsonl"
    gone.unlink()
    assert next(walk)[0] == gone
    assert list(walk) == []


def test_iter_session_files_deduplicates_roots_by_realpath(tmp_path):
    real = tmp_path / "real"
    write(real / "proj" / "s.jsonl", [])
    other = tmp_path / "other"
    other.mkdir()
    (other / "proj").symlink_to(real / "proj")
    got = list(sl.iter_session_files([real, other, tmp_path / "missing"]))
    assert [(p.parent.parent.name, proj) for p, proj, *_ in got] == [("real", "proj")]


def test_request_json_round_trip(tmp_path):
    sf = read(tmp_path, [
        api(0, ttl="5m"), resp("m1", 1, read=3, w5=4, w1=5),
        api(10), resp("m2", 11),
        resp("m3", 12, entrypoint=None),
    ])
    bare = sl.Request(message_id="", request_id="", ts=None, model="?")
    micro = sl.Request(message_id="m", request_id="r",
                       ts=datetime(2026, 12, 1, 10, 0, 0, 123456, tzinfo=timezone.utc), model="x",
                       speed="fast")
    for r in [*sf.requests, bare, micro]:
        obj = sl.request_to_json(r)
        assert json.loads(json.dumps(obj)) == obj
        assert sl.request_from_json(obj) == r
    m2 = sl.request_to_json(sf.requests[1])
    assert m2["ts"] == "2026-12-01T10:00:11.000Z"
    assert m2["prev"] == {"start": "2026-12-01T10:00:00.000Z", "ttl": "5m", "cached": 12}
    m3 = sl.request_to_json(sf.requests[2])
    assert (m3["start"], m3["ttl"], m3["trigger"], m3["prev"], m3["entrypoint"]) == (None,) * 5
    assert sl.request_to_json(micro)["ts"] == "2026-12-01T10:00:00.123456Z"
    assert list(m2) == [
        "message_id", "request_id", "ts", "model", "input", "cache_write_5m", "cache_write_1h",
        "cache_read", "output", "speed", "entrypoint", "start", "ttl", "trigger",
        "unanswered_before", "prev", "shared_read",
    ]


def test_moved_helpers_are_importable_from_agent_usage():
    au = importlib.import_module("agent_usage")
    for name in ("parse_ts", "cache_writes", "session_label", "subagent_label"):
        assert getattr(au, name) is getattr(sl, name)


def test_parse_utc_and_parse_when_take_no_offset_as_utc():
    utc = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
    for s in ("2026-12-01T10:00:00Z", "2026-12-01T10:00:00", "2026-12-01T11:00:00+01:00"):
        assert sl.parse_utc(s) == utc and sl.parse_utc(s).tzinfo is not None
        assert sl.parse_when(s) == utc and sl.parse_when(s).tzinfo is not None
    assert sl.parse_utc(None) is None and sl.parse_utc("nope") is None
    assert sl.parse_when("2026-12-01") == datetime(2026, 12, 1, tzinfo=timezone.utc)
    with pytest.raises(ValueError):
        sl.parse_when("nope")
