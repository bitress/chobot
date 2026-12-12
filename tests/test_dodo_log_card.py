"""The Dodo Log entry (utils/dodo_log_embed.py) as a Components V2 card sent by webhook."""

from utils import dodo_log_embed as dl

NOW = 1_800_000_000
MEMBER = "123456789012345678"
CHANNEL = "987654321098765432"


def _texts(payload):
    out = []

    def walk(items):
        for c in items or []:
            if c.get("type") == 10:
                out.append(c["content"])
            walk(c.get("components"))
    walk(payload["components"])
    return out


def _card(**kw):
    args = dict(source="discord", island_name="Pangarap", display_name="bitress", user_id=MEMBER,
                channel_id=CHANNEL, char_ign="bitress", char_island="sefire", now=NOW)
    args.update(kw)
    return dl.build_dodo_log_message(**args)


def test_discord_reveal_card():
    payload = _card(nickname_warning=True)
    assert payload["flags"] == 1 << 15 and payload["allowed_mentions"] == {"parse": []}
    assert "embeds" not in payload
    container = payload["components"][0]
    assert container["type"] == 17 and container["accent_color"] == dl.COLOR_WARN
    assert _texts(payload) == [
        "-# 💬 Revealed on Discord\n### 🛬 Dodo code revealed on [pangarap](https://www.chopaeng.com/island/pangarap)",
        f"**Member** <@{MEMBER}> · bitress\n**Island** <#{CHANNEL}>\n**Character** **bitress** from sefire",
        "⚠️ Nickname isn't in the required ACNH format",
        f"-# Chopaeng Camp™ · Dodo Log · Discord · <t:{NOW}:f>",
    ]


def test_website_reveal_shows_the_avatar_beside_the_header():
    payload = _card(source="website", user_id="u_patreon_9", channel_id=None, char_ign="",
                    avatar_url="https://cdn/a.png", display_name="lou_*star*")
    head = payload["components"][0]["components"][0]
    assert head["type"] == 9 and head["accessory"] == {"type": 11, "media": {"url": "https://cdn/a.png"}}
    texts = _texts(payload)
    assert texts[0].startswith("-# 🌐 Revealed on Website")
    assert texts[1] == ("**Member** lou\\_\\*star\\* · _website account, not in Discord_\n"
                        "**Island** Pangarap\n**Character** _none saved_")
    assert payload["components"][0]["accent_color"] == dl.COLOR_OK


def test_repeat_flags_and_colours():
    assert payload_color(_card(repeat_count=2)) == dl.COLOR_REPEAT
    assert payload_color(_card(repeat_count=3)) == dl.COLOR_WARN
    assert "🔁 3rd reveal of this island by this member in 24h" in _texts(_card(repeat_count=3))
    assert len(_texts(_card())) == 3   # no flags block


def payload_color(payload):
    return payload["components"][0]["accent_color"]


def test_webhook_query_lets_a_plain_webhook_send_components():
    assert dl.webhook_query("https://discord.com/api/webhooks/1/x") == \
        "https://discord.com/api/webhooks/1/x?wait=true&with_components=true"
    assert dl.webhook_query("https://h/w?thread_id=5").endswith("?thread_id=5&wait=true&with_components=true")


def test_website_sender_posts_the_card_and_saves_its_url(monkeypatch):
    import json
    from types import SimpleNamespace as NS
    from api import flask_api as fa
    from utils.config import Config

    sent, saved = [], []
    monkeypatch.setattr(Config, "DODO_LOG_WEBHOOK_URL", "https://discord.com/api/webhooks/1/x", raising=False)
    monkeypatch.setattr(Config, "GUILD_ID", 111, raising=False)
    monkeypatch.setattr(fa, "count_recent_reveals", lambda *a: 1)
    monkeypatch.setattr(fa, "_update_dodo_reveal_url", lambda row, url: saved.append((row, url)))
    fa._DODO_WEBHOOK_DEBOUNCE.clear()

    def fake(url, data=None, headers=None, method=None, timeout=None):
        sent.append((url, json.loads(data)))
        return NS(status=200, body=json.dumps({"id": "55", "channel_id": "66"}))
    monkeypatch.setattr(fa, "discord_request", fake)

    fa._fire_dodo_webhook("lou", "Lou | Sefire", MEMBER, "", "Pangarap", "ABCDE", channel_id=CHANNEL,
                          discord_id=MEMBER, reveal_row_id=9)
    url, body = sent[0]
    assert url.endswith("?wait=true&with_components=true")
    assert body["flags"] == 1 << 15 and "embeds" not in body
    assert "ABCDE" not in json.dumps(body)            # the code itself is never logged
    assert saved == [(9, "https://discord.com/channels/111/66/55")]
