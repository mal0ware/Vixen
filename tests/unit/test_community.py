from datetime import UTC, datetime

import pytest

from vixen.services import community as cm

WHEN = datetime(2026, 12, 15, 4, 30, tzinfo=UTC)


def test_render_template():
    out = cm.render_template("Hi {mention}, {count} {nope}", {"mention": "<@1>", "count": "3"})
    assert out == "Hi <@1>, 3 {nope}"


def test_validate_template():
    cm.validate_template(cm.WELCOME_DEFAULT)
    for bad in ("", "x" * 1501, "hi \U0001f44b", "hi {nickname}"):
        with pytest.raises(ValueError):
            cm.validate_template(bad)


def test_welcome_embed():
    e = cm.welcome_embed(cm.WELCOME_DEFAULT, "alex", "<@5>", "MΛL's server", 12)
    assert e["title"] == "Welcome, alex" and "member 12" in e["description"]


def test_ordinal():
    assert [cm.ordinal(n) for n in (1, 2, 3, 4, 11, 12, 13, 21, 22, 101, 111)] == [
        "1st",
        "2nd",
        "3rd",
        "4th",
        "11th",
        "12th",
        "13th",
        "21st",
        "22nd",
        "101st",
        "111th",
    ]


def test_case_and_log_embeds():
    e = cm.case_embed(7, "warn", "alex", 5, "Mal", None, WHEN)
    assert e["title"] == "Case 7: warn" and e["fields"][2]["value"] == "No reason given"
    assert e["footer"]["text"] == "2026-12-15 04:30 UTC"
    log = cm.log_embed("Message deleted", "bad", {"Author": "alex", "Content": ""}, WHEN)
    assert log["fields"][1]["value"] == "(empty)" and log["color"] == cm.COLOURS["bad"]


def test_ticket_name_and_transcript():
    assert cm.ticket_name(42, "Alex Smith!") == "ticket-0042-alex-smith"
    assert cm.ticket_name(1, "$$$") == "ticket-0001-member"
    t = cm.transcript([(WHEN, "alex", "hello")])
    assert t == "[2026-12-15 04:30 UTC] alex: hello\n"
    assert cm.transcript([]) == ""
