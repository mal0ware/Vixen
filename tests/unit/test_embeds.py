from pathlib import Path

import pytest

from vixen.services.embeds import (
    EmbedDesignError,
    design_names,
    has_emoji,
    load_design,
    parse_color,
    parse_design,
    to_embed,
    to_payload,
)

EMBED_DIR = Path(__file__).resolve().parents[2] / "data" / "embeds"


def test_shipped_designs_are_valid():
    names = design_names(EMBED_DIR)
    assert {"welcome", "rules", "roles"} <= set(names)
    for n in names:
        d = load_design(EMBED_DIR / f"{n}.json")
        assert to_embed(d).title


def test_colors():
    assert parse_color("#58A6FF") == 0x58A6FF
    assert parse_color("58a6ff") == 0x58A6FF
    assert parse_color(255) == 255
    assert parse_color(None) == 0
    for bad in ("red", "#12345", -1, 0x1000000):
        with pytest.raises(EmbedDesignError):
            parse_color(bad)


@pytest.mark.parametrize(
    "text", ["Hello \U0001f600", "Party \U0001f389 time", "<:wave:123456>", "hi :smile: there"]
)
def test_emoji_detected(text):
    assert has_emoji(text)


@pytest.mark.parametrize("text", ["MΛL's server", "Time 10:30:00", "plain text", "a:b"])
def test_plain_text_allowed(text):
    assert not has_emoji(text)


def test_emoji_rejected_in_design():
    with pytest.raises(EmbedDesignError):
        parse_design({"title": "Hi \U0001f44b"})
    with pytest.raises(EmbedDesignError):
        parse_design({"title": "ok", "fields": [{"name": "x", "value": "✅ done"}]})


def test_limits():
    with pytest.raises(EmbedDesignError):
        parse_design({"title": "x" * 257})
    with pytest.raises(EmbedDesignError):
        parse_design({"title": "x", "fields": [{"name": "a", "value": "b"}] * 26})
    with pytest.raises(EmbedDesignError):
        parse_design(
            {"description": "x" * 4096, "fields": [{"name": "n", "value": "v" * 1024}] * 2}
        )
    with pytest.raises(EmbedDesignError):
        parse_design({})
    with pytest.raises(EmbedDesignError):
        parse_design({"title": "x", "image": "http://insecure"})


def test_payload_shape():
    d = parse_design(
        {
            "title": "T",
            "description": "D",
            "color": "#000001",
            "fields": [{"name": "n", "value": "v", "inline": True}],
            "footer": {"text": "F"},
            "thumbnail": "https://x/y.png",
        }
    )
    p = to_payload(d)
    assert p["color"] == 1 and p["footer"] == {"text": "F"}
    assert p["fields"] == [{"name": "n", "value": "v", "inline": True}]
    assert p["thumbnail"] == {"url": "https://x/y.png"}
