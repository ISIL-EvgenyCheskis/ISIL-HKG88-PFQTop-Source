import argparse
import collections
import datetime
import io
import json
import sys
import types

import pytest

try:
    import curses  # noqa: F401
except ImportError:  # Windows: the pure logic under test doesn't need a real curses
    sys.modules["curses"] = types.ModuleType("curses")

import pfqtop  # noqa: E402


def make_tailer():
    return pfqtop.LogTailer(source="off")


def test_human_helpers():
    assert pfqtop.human_size(512) == "512B"
    assert pfqtop.human_size(2048) == "2.0K"
    assert pfqtop.human_age(59) == "59s"
    assert pfqtop.human_age(3725) == "1h02m"
    assert pfqtop.human_age(90000) == "1d01h"


def test_parse_age():
    assert pfqtop.parse_age("90") == 90
    assert pfqtop.parse_age("30m") == 1800
    assert pfqtop.parse_age("2h") == 7200
    assert pfqtop.parse_age("1d") == 86400
    with pytest.raises(argparse.ArgumentTypeError):
        pfqtop.parse_age("soon")


def test_clean_and_strip_control_chars():
    assert pfqtop.strip_ctrl("a\x1b[31mred\x07\x9b") == "a [31mred  "
    assert pfqtop.clean_one_line("a\r\n\t\x1bb ") == "a b"


def test_reason_key_groups_similar_failures():
    a = "connect to mx1.example.com[192.0.2.1]:25: Connection timed out"
    b = "connect to mx2.other.net[198.51.100.7]:25: Connection timed out"
    assert pfqtop.reason_key(a) == pfqtop.reason_key(b)


def test_parse_queue_skips_garbage_and_handles_missing_fields():
    out = "\n".join(
        [
            json.dumps(
                {
                    "queue_name": "deferred",
                    "queue_id": "ABC123",
                    "arrival_time": 1700000000,
                    "message_size": 1234,
                    "sender": "a@example.com",
                    "recipients": [{"address": "b@Dest.com", "delay_reason": "timeout"}],
                }
            ),
            "not json",
            json.dumps({"queue_name": "hold", "queue_id": "NULLS", "sender": "", "recipients": None}),
        ]
    )
    msgs = pfqtop.parse_queue(out)
    assert [m["id"] for m in msgs] == ["ABC123", "NULLS"]
    assert msgs[0]["rdomain"] == "dest.com" and msgs[0]["reason"] == "timeout"
    assert msgs[1]["sender"] == "<>" and msgs[1]["rcpts"] == []
    assert pfqtop.msg_matches(msgs[0], "timeout")
    assert not pfqtop.msg_matches(msgs[0], "nomatch")


def test_parse_log_ts_syslog_iso_and_future_rollover():
    now = datetime.datetime(2027, 1, 1, 0, 30, 0).timestamp()
    dec = pfqtop.parse_log_ts("Dec 31 23:59:00 host postfix/smtp[1]: x", now)
    assert datetime.datetime.fromtimestamp(dec) == datetime.datetime(2026, 12, 31, 23, 59, 0)

    utc = pfqtop.parse_log_ts("2026-12-15T12:00:00Z host x")
    plus2 = pfqtop.parse_log_ts("2026-12-15T14:00:00.123456+02:00 host x")
    compact = pfqtop.parse_log_ts("2026-12-15T14:00:00+0200 host x")
    assert utc == plus2 == compact

    assert pfqtop.parse_log_ts("garbage line") is None
    assert pfqtop.parse_log_ts("Feb 30 10:00:00 host x") is None


def test_process_line_classifies_events():
    t = make_tailer()
    t._process_line("Dec 15 10:00:00 h postfix/smtp[1]: A: to=<x@y.com>, status=sent (250 ok)\n")
    t._process_line("Dec 15 10:00:01 h postfix/smtp[1]: B: to=<x@y.com>, status=deferred (timeout)\n")
    t._process_line("Dec 15 10:00:02 h postfix/smtp[1]: C: to=<x@y.com>, status=bounced (550 no)\n")
    t._process_line(
        "Dec 15 10:00:03 h postfix/smtpd[1]: NOQUEUE: reject: RCPT from x: 554 blocked; "
        "from=<s@a.com> to=<r@b.com>\n"
    )
    assert dict(t.totals) == {"sent": 1, "deferred": 1, "bounced": 1, "rejected": 1}
    assert [b[1] for b in t.bounces] == ["REJECT", "BOUNCE"]


def test_postfwd_hit_is_not_double_counted_as_smtp_reject():
    t = make_tailer()
    t._process_line(
        "Dec 15 10:00:00 h postfwd3/policy[1]: [RULES] rule=3, id=BLOCK, "
        "client=1.2.3.4, sender=<s@a.com>, recipient=<r@b.com>, action=REJECT no\n"
    )
    t._process_line(
        "Dec 15 10:00:00 h postfix/smtpd[1]: NOQUEUE: reject: RCPT from x: 554 no; "
        "from=<s@a.com> to=<r@b.com>\n"
    )
    assert dict(t.totals) == {"postfwd": 1}


def test_event_uses_log_timestamp():
    t = make_tailer()
    t._process_line("2020-01-01T10:00:00Z h postfix/smtp[1]: A: to=<x@y.com>, status=bounced (550)\n")
    ts = pfqtop.parse_log_ts("2020-01-01T10:00:00Z x")
    assert t.bounces[0][0] == datetime.datetime.fromtimestamp(ts).strftime("%H:%M:%S")


def test_feed_buffers_partial_lines():
    t = make_tailer()
    f = io.StringIO("Dec 15 10:00:00 h postfix/smtp[1]: A: to=<x@y.com>, status=sent (ok)\nDec 15 10:00:01 h post")
    pending = t._feed(f, "")
    assert t.totals["sent"] == 1 and pending.startswith("Dec 15 10:00:01")
    f2 = io.StringIO("fix/smtp[1]: B: to=<x@y.com>, status=sent (ok)\n")
    pending = t._feed(f2, pending)
    assert t.totals["sent"] == 2 and pending == ""


def snapshot(total=10, deferred=5, oldest_age=100, pf_ok=True):
    now = 1_700_000_000
    return now, {
        "total": total,
        "counts": collections.Counter({"deferred": deferred}),
        "oldest": now - oldest_age if oldest_age else 0,
        "pf_ok": pf_ok,
        "pf_state": "active" if pf_ok else "inactive",
    }


def test_evaluate_thresholds():
    now, s = snapshot()
    assert pfqtop.evaluate(s, now, {}) == (0, [])
    assert pfqtop.evaluate(s, now, {"deferred": (5, 50)})[0] == 1
    level, alerts = pfqtop.evaluate(s, now, {"deferred": (1, 5), "oldest": (None, 60)})
    assert level == 2 and len(alerts) == 2
    now, s = snapshot(pf_ok=False)
    assert pfqtop.evaluate(s, now, {})[0] == 2


def test_collector_survives_poll_exception(monkeypatch):
    col = pfqtop.Collector(0.5)

    def boom():
        col.stopped.set()
        raise ValueError("bad record")

    monkeypatch.setattr(col, "poll", boom)
    col.run()
    assert "ValueError" in col.error
