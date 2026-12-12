"""Flight-logger review alerts as Components V2 cards (utils/alert_card.py): the bot's buttons and the
web dashboard read the alert back from the card and redraw it."""

import asyncio
import copy
from types import SimpleNamespace as NS

import discord
import pytest

from bots import flight_logger as fl
from utils import alert_card, flight_discord

TS = 1_800_000_000


def _alert_embed() -> discord.Embed:
    e = discord.Embed(
        description="### ⚠️ Dodo Code Not Revealed\nMember bitress (<@42>) matched this flight for **<#99>**.",
        color=fl.COLOR_INVESTIGATION,
        timestamp=discord.utils.snowflake_time(0).fromtimestamp(TS, tz=__import__("datetime").timezone.utc),
    )
    e.add_field(name="Traveler (IGN)", value="```yaml\nbitress```", inline=True)
    e.add_field(name="Origin Island", value="```yaml\nlou's land```", inline=True)
    e.add_field(name="Destination", value="<#99>", inline=True)
    e.add_field(name="Visit ID", value="`#1183983`", inline=True)
    e.add_field(name="Status", value="<:Cho_Investigate:1474310726381338666> **PENDING REVIEW**", inline=True)
    e.add_field(name="Dodo Code", value="⚠️ Not revealed by them: the code came from somewhere else", inline=False)
    e.set_image(url="https://line.png")
    e.set_footer(text="Chopaeng Camp™ • Flight Logger")
    return e


def _fields(embed):
    return [(f["name"], f["value"], f["inline"]) for f in embed.get("fields", [])]


# ─── Encode / decode ─────────────────────────────────────────────────────────

def test_card_text_shape():
    header, blocks, footer = alert_card.encode(_alert_embed().to_dict())
    assert header.startswith("### ⚠️ Dodo Code Not Revealed")
    assert blocks[0] == ("**Traveler (IGN)** `bitress` · **Origin Island** `lou's land` · **Destination** <#99>\n"
                         "**Visit ID** `#1183983` · **Status** <:Cho_Investigate:1474310726381338666> **PENDING REVIEW**")
    assert blocks[-1] == "**Dodo Code**\n⚠️ Not revealed by them: the code came from somewhere else"
    assert footer == f"Chopaeng Camp™ • Flight Logger · <t:{TS}:f>"
    assert "```" not in "\n".join(blocks)


def test_round_trip_keeps_what_the_buttons_read():
    original = _alert_embed()
    original.set_author(name="CASE CLOSED: AUTHORIZED")
    header, blocks, footer = alert_card.encode(original.to_dict())
    back = discord.Embed.from_dict(alert_card.decode([header, *blocks, f"-# {footer}"], fl.COLOR_SUCCESS))
    assert back.author.name == "CASE CLOSED: AUTHORIZED"
    assert back.description == original.description
    assert [(f.name, f.inline) for f in back.fields] == [(f.name, f.inline) for f in original.fields]
    assert fl._alert_ign(back) == "bitress"
    assert fl._alert_visit_id(back) == 1183983
    assert next(f.value for f in back.fields if f.name == "Status").endswith("**PENDING REVIEW**")
    assert int(back.timestamp.timestamp()) == TS and back.footer.text == "Chopaeng Camp™ • Flight Logger"
    assert back.colour.value == fl.COLOR_SUCCESS
    # Drawing it again gives the same card
    assert alert_card.encode(back.to_dict()) == (header, blocks, footer)


def test_long_inline_values_go_one_per_line_and_still_read_back():
    e = discord.Embed(description="x")
    e.add_field(name="A", value="one · two", inline=True)
    e.add_field(name="B", value="y" * 150, inline=True)
    e.add_field(name="Multi", value="line1\nline2", inline=True)   # multi-line: its own block
    header, blocks, footer = alert_card.encode(e.to_dict())
    assert blocks[0] == f"**A** one · two\n**B** {'y' * 150}"
    back = alert_card.decode([header, *blocks, "-# f"])
    assert _fields(back) == [("A", "one · two", True), ("B", "y" * 150, True), ("Multi", "line1\nline2", False)]


# ─── The bot ─────────────────────────────────────────────────────────────────

class _Message:
    """A posted card as discord.py hands it to a button."""

    def __init__(self, layout, msg_id=1):
        self.id = msg_id
        self.flags = discord.MessageFlags(components_v2=True)
        self.embeds = []
        self.edits = []
        self._set(layout)

    def _set(self, layout):
        self.layout = layout
        self.components = [layout.children[0]]

    async def edit(self, **kw):
        self.edits.append(kw)
        if "view" in kw:
            self._set(kw["view"])


def _buttons(layout):
    return [i.custom_id for i in layout.walk_children() if isinstance(i, discord.ui.Button)]


def _texts(layout):
    return [i.content for i in layout.walk_children() if isinstance(i, discord.ui.TextDisplay)]


def _run(coro_fn):
    return asyncio.run(coro_fn())


def test_send_alert_posts_a_silent_card_with_the_persistent_buttons():
    class _Chan:
        sent = []

        async def send(self, **kw):
            self.sent.append(kw)
            return NS(id=9, jump_url="https://x")

    chan = _Chan()

    async def go():
        await fl._send_alert(chan, _alert_embed(), fl.TravelerActionView(None, "bitress", visit_id=1183983))
    _run(go)
    kw = chan.sent[0]
    assert "embed" not in kw and kw["allowed_mentions"].users is False
    assert _buttons(kw["view"]) == ["fl_investigate", "fl_admit", "fl_warn", "fl_kick", "fl_ban", "fl_dismiss", "fl_note"]
    assert not any("line.png" in t for t in _texts(kw["view"]))   # the footer line image is gone


def test_edit_keeps_only_the_buttons_the_alert_shows():
    async def go():
        view = fl.TravelerActionView(None, "bitress", visit_id=1)
        for item in list(view.children):
            if item.custom_id not in ("fl_ban", "fl_dismiss"):
                view.remove_item(item)
        msg = _Message(fl._alert_layout(_alert_embed(), view))
        embed = fl._alert_embed(msg)
        embed.add_field(name="Note by Mod", value="hi", inline=False)
        await fl._edit_alert(msg, embed)
        return msg
    msg = _run(go)
    assert _buttons(msg.layout) == ["fl_ban", "fl_dismiss"]
    assert "**Note by Mod**\nhi" in _texts(msg.layout)
    assert "embed" not in msg.edits[-1]          # already a card: no embed field on the edit


def test_older_embed_alert_becomes_a_card_on_edit():
    async def go():
        legacy = NS(id=2, flags=discord.MessageFlags(), embeds=[_alert_embed()], edits=[],
                    components=[NS(children=[NS(custom_id="fl_admit"), NS(custom_id="fl_note")])])

        async def edit(**kw):
            legacy.edits.append(kw)
        legacy.edit = edit
        await fl._edit_alert(legacy, fl._alert_embed(legacy))
        return legacy
    legacy = _run(go)
    kw = legacy.edits[-1]
    assert kw["embed"] is None and kw["content"] is None
    assert _buttons(kw["view"]) == ["fl_admit", "fl_note"]


def test_resolving_an_alert_card_closes_it_without_buttons(monkeypatch):
    async def go():
        view = fl.TravelerActionView(None, "bitress", visit_id=1183983)
        msg = _Message(fl._alert_layout(_alert_embed(), view))
        recorded = []

        async def record(self, status, message, mod):
            recorded.append(fl._alert_visit_id(fl._alert_embed(message)))
        monkeypatch.setattr(fl.TravelerActionView, "_record_review_outcome", record)
        mod = NS(id=5, display_name="Mod", name="mod", display_avatar=NS(url="https://a"))
        interaction = NS(user=mod, message=msg, response=NS(is_done=lambda: True), client=NS(get_cog=lambda n: None))
        await fl.TravelerActionView(None)._resolve_alert(interaction, "DISMISSED", fl.COLOR_DISMISS, "x",
                                                         log_message=msg)
        return msg, recorded
    msg, recorded = _run(go)
    assert recorded == [1183983]
    texts = _texts(msg.layout)
    assert texts[0].startswith("-# CASE CLOSED: DISMISSED")
    assert any("**Status** <:Cho_Check:1456715827213504593> **DISMISSED**" in t for t in texts)
    assert any(t.startswith("**<:ChoLove:818216528449241128> Action Taken**\n**DISMISSED** by Mod") for t in texts)
    assert _buttons(msg.layout) == []
    assert int(msg.layout.children[0].accent_colour) == fl.COLOR_DISMISS


# ─── The web dashboard (REST) ────────────────────────────────────────────────

def _card_message(embed: dict, rows):
    payload = alert_card.card_payload(embed, rows)
    # What Discord hands back: components get ids
    comps = copy.deepcopy(payload["components"])
    n = iter(range(1, 999))

    def number(items):
        for c in items:
            c["id"] = next(n)
            number(c.get("components") or [])
    number(comps)
    return {"id": "5", "channel_id": "6", "flags": payload["flags"], "embeds": [], "components": comps}


@pytest.fixture()
def rest(monkeypatch):
    calls = []
    store = {}

    def fake(url, method="GET", headers=None, payload=None, timeout=None):
        calls.append((method, payload))
        return store["message"] if method == "GET" else {}
    monkeypatch.setattr(flight_discord, "json_request", fake)
    monkeypatch.setattr(flight_discord, "_headers", lambda: {"Authorization": "Bot x"})
    return calls, store


def test_web_close_reads_a_card_and_closes_it(rest):
    calls, store = rest
    store["message"] = _card_message(_alert_embed().to_dict(), flight_discord.TRAVELER_ACTION_COMPONENTS)
    assert flight_discord.close_flight_alert("6", "5", "warn", "Ana", target_id="42", target_name="bitress",
                                             reason="Sub Rule #2")
    method, payload = calls[-1]
    assert method == "PATCH" and payload["flags"] == 1 << 15 and "embeds" not in payload
    texts, color = alert_card.texts_from_components(payload["components"])
    assert texts[0].startswith("-# CASE CLOSED: WARNED") and color == flight_discord.COLOR_WARN
    assert any("**Status** <:Cho_Check:1456715827213504593> **WARNED**" in t for t in texts)
    assert not alert_card.action_rows(payload["components"])          # closed: no buttons


def test_web_close_upgrades_an_older_embed_alert(rest):
    calls, store = rest
    store["message"] = {"embeds": [_alert_embed().to_dict()], "components": flight_discord.TRAVELER_ACTION_COMPONENTS}
    assert flight_discord.close_flight_alert("6", "5", "dismiss", "Ana")
    payload = calls[-1][1]
    assert payload["embeds"] == [] and payload["content"] == "" and payload["flags"] == 1 << 15


def test_web_claim_keeps_the_buttons(rest):
    calls, store = rest
    store["message"] = _card_message(_alert_embed().to_dict(), flight_discord.TRAVELER_ACTION_COMPONENTS)
    assert flight_discord.mark_flight_alert_investigating("6", "5", "Ana")
    payload = calls[-1][1]
    rows = alert_card.action_rows(payload["components"])
    assert rows == flight_discord.TRAVELER_ACTION_COMPONENTS              # same buttons, Discord's ids dropped
    texts, _ = alert_card.texts_from_components(payload["components"])
    assert texts[0].startswith("-# UNDER INVESTIGATION")
    assert any("Ana (Website)** is looking into this" in t for t in texts)


def test_web_claim_never_reopens_a_closed_card(rest):
    calls, store = rest
    closed = _alert_embed()
    closed.set_author(name="CASE CLOSED: BANNED")
    store["message"] = _card_message(closed.to_dict(), [])
    assert flight_discord.mark_flight_alert_investigating("6", "5", "Ana") is False
    assert all(m == "GET" for m, _ in calls)


def test_web_posts_new_alerts_as_cards(rest, monkeypatch):
    calls, store = rest
    sent = []
    monkeypatch.setattr(flight_discord, "_send", lambda ch, payload: sent.append(payload) or {"id": "1"})
    monkeypatch.setattr(flight_discord, "island_channel_link", lambda d: "<#99>")
    visit = {"id": 7, "ign": "bitress", "origin_island": "lou's land", "destination": "Hiraya", "timestamp": TS}
    flight_discord.post_flight_alert(visit, "unknown_traveler", {"dodo_reveal": {"checked": False}})
    payload = sent[0]
    texts, _ = alert_card.texts_from_components(payload["components"])
    assert any("**Origin Island** `lou's land`" in t for t in texts)
    assert alert_card.action_rows(payload["components"]) == flight_discord.TRAVELER_ACTION_COMPONENTS
    assert payload["allowed_mentions"] == {"parse": []}
