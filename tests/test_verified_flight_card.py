"""The "Verified Flight" match-log card (utils/verified_flight_card.py), as the bot and the web check post it."""

import asyncio

import discord
import pytest

from tests.conftest import raw
from utils import verified_flight_card as vfc
from utils.helpers import pretty_name

FLIGHT_TS = 1_800_000_000


def _reveal(created_at, *, url="https://discord.com/channels/1/2/3", source="discord"):
    return {"checked": True, "by_traveler": {"user_id": "42", "created_at": created_at, "message_url": url,
                                              "source": source}, "by_others": [], "island_reveals": 1}


def _card(**kw):
    args = dict(who=vfc.member_who("Khervie | JaYvEL", 42), subs=vfc.subs_line(["<@&7>"]), ign="Khervie",
                island="Lou's Land", destination="<#99>", flight_ts=FLIGHT_TS, visit_id=1183642)
    args.update(kw)
    return vfc.build_card(**args)


def _texts(payload):
    out = []

    def walk(comps):
        for c in comps:
            if c.get("type") == 10:
                out.append(c["content"])
            walk(c.get("components") or [])
    walk(payload["components"])
    return out


# ─── Casing ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("raw_name, shown", [
    ("lou's land", "Lou's Land"),        # str.title() gives "Lou'S Land"
    ("Lou's Land", "Lou's Land"),
    ("JaYvEL", "JaYvEL"),                # spelled with capitals: as the log spelled it
    ("diwa", "Diwa"),
    ("  sakura island ", "Sakura Island"),
    ("", ""),
])
def test_pretty_name_keeps_apostrophes_and_given_capitals(raw_name, shown):
    assert pretty_name(raw_name) == shown


def test_card_shows_ign_and_island_as_spelled_in_inline_code():
    card = _card(ign="kHervie", island="lou's land")
    assert "IGN `kHervie`  Island `lou's land`  → <#99>" in card.blocks[1]
    assert "```" not in "\n".join(card.blocks)
    assert vfc.code("a`b") == "`aˋb`"


# ─── Matched via ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("source, label", [
    (None, "nickname"),
    ("discord_nickname", "nickname"),
    ("saved_character", "saved character"),
    ("dodo_reveal", "Dodo reveal"),
    ("recent_authorization", "previous authorization"),
])
def test_match_method_sits_next_to_the_title(source, label):
    card = _card(via=source)
    assert card.header == f"### {vfc.EMOJI_CHECK} Verified Flight · via {label}"
    body = "\n".join(card.blocks)
    assert "Matched Via" not in body and "Log details matched" not in body


def test_previously_authorised_variant_is_one_compact_line():
    line = vfc.authorized_line("Khervie", "Jayvel", "Khervie (<@42>)", 991)
    card = _card(via="recent_authorization", authorized=line)
    assert card.header.endswith("· via previous authorization")
    assert line in card.blocks[1]
    for label in ("**Visitor** `Khervie from Jayvel`", "**Target** Khervie (<@42>)",
                  "**Cleared By** previous authorization", "**Matched From** `#991`"):
        assert label in line


# ─── Dodo line ───────────────────────────────────────────────────────────────

def test_reveal_gap_is_fixed_not_relative():
    lines = vfc.dodo_lines(_reveal(FLIGHT_TS - 37 * 60), FLIGHT_TS)
    assert lines == ["Dodo: revealed by them 37 min before flight · [view](https://discord.com/channels/1/2/3)"]
    assert "<t:" not in lines[0]


@pytest.mark.parametrize("gap, text", [(30, "under a minute"), (60, "1 min"), (3600, "1 h"), (3900, "1 h 5 min")])
def test_gap_text(gap, text):
    assert vfc.gap_text(gap) == text


def test_website_reveal_after_the_log_reads_at_flight_time():
    line = vfc.reveal_timing(_reveal(FLIGHT_TS + 30, url=None, source="website"), FLIGHT_TS)
    assert line == "revealed by them on the website at flight time"


def test_dodo_request_in_the_destination_folds_into_the_reveal_line():
    lines = vfc.dodo_lines(_reveal(FLIGHT_TS - 600), FLIGHT_TS, requested_channel_id=99,
                           destination_channel_id=99, request_url="https://r")
    assert len(lines) == 1 and lines[0].endswith(" · [requested ✓](https://r)")


def test_dodo_request_elsewhere_gets_its_own_line():
    lines = vfc.dodo_lines(_reveal(FLIGHT_TS - 600), FLIGHT_TS, requested_channel_id=5, destination_channel_id=99)
    assert lines[0].startswith("Dodo: revealed by them 10 min") and "requested" not in lines[0]
    assert lines[1] == "Dodo requested in <#5>"


def test_folded_request_without_a_reveal_check():
    assert vfc.dodo_lines(None, FLIGHT_TS, requested_channel_id=99, destination_channel_id=99) == ["Dodo requested ✓"]
    assert vfc.dodo_lines(None, FLIGHT_TS) == []


def test_reveal_by_someone_else_falls_back_to_the_shared_wording():
    status = {"checked": True, "by_traveler": None, "island_reveals": 1,
              "by_others": [{"user_id": "7", "name": "x", "created_at": 1, "message_url": None, "source": None}]}
    assert vfc.dodo_lines(status, FLIGHT_TS) == ["Dodo: ⚠️ Not revealed by them. Revealed by <@7> (shared?)"]


# ─── Who / subscriptions ─────────────────────────────────────────────────────

def test_who_lines():
    assert vfc.member_who("Khervie | JaYvEL", 42) == "**Discord member** Khervie | JaYvEL (<@42>)"
    assert vfc.website_who("lou", ["patreon"]) == "**Website account** lou (Patreon login, not in server)"
    assert vfc.website_who("lou", []) == "**Website account** lou (website login, not in server)"


def test_subscriptions_line_is_compact():
    assert vfc.subs_line(["<@&1>"], other=["<@&2>", "<@&3>"], multiple=True) == \
        "**Subscriptions** <@&1> · other <@&2>, <@&3> · multiple"
    assert vfc.subs_line([], none_note="⚠️ none detected for this island") == \
        "**Subscriptions** ⚠️ none detected for this island"
    assert vfc.subs_line(["ChoSoup"], linked=True) == "**Subscriptions** ChoSoup (linked on the website)"


def test_access_role_shows_only_as_a_warning():
    assert "Has Island Access" not in "\n".join(_card().blocks)
    warned = _card(access_warning="⚠️ **No Island Access Role**")
    assert warned.blocks[0].endswith("⚠️ **No Island Access Role**")


# ─── Layout, footer and buttons ──────────────────────────────────────────────

def test_footer_is_one_small_line():
    assert _card().footer == f"#1183642 · Match Log · <t:{FLIGHT_TS}:t>"
    assert vfc.footer_line(None, FLIGHT_TS, "Match Log (website check)") == f"Match Log (website check) · <t:{FLIGHT_TS}:t>"


def test_flagged_variant_keeps_investigation_colour_and_drops_flag():
    card = _card(verified=False, via="saved_character", auto_flag_reason="No sub", alert_url="https://a")
    assert card.color == vfc.COLOR_INVESTIGATION and not card.flag
    assert card.header == f"### {vfc.EMOJI_FLAG} Flagged Flight · via saved character"
    assert card.blocks[-1] == "**Auto-Flag:** No sub"
    assert card.links == [(vfc.ALERT_LABEL, "https://a")]


def test_rest_payload_is_a_silent_v2_card_with_the_persistent_flag_button():
    payload = vfc.card_payload(_card(message_url="https://m"))
    assert payload["flags"] == 1 << 15 and payload["allowed_mentions"] == {"parse": []}
    container = payload["components"][0]
    assert container["type"] == 17 and container["accent_color"] == vfc.COLOR_SUCCESS
    row = next(c for c in container["components"] if c["type"] == 1)
    assert row["components"][0]["custom_id"] == "fl_flag_verified"
    assert row["components"][1] == {"type": 2, "style": 5, "label": "View Flight Standing", "url": "https://m"}
    texts = _texts(payload)
    assert texts[-1] == f"-# #1183642 · Match Log · <t:{FLIGHT_TS}:t>"
    assert not any("is joining" in t for t in texts)


# ─── Reading a posted card back (Flag button) ────────────────────────────────

def test_card_state_round_trip():
    texts = _texts(vfc.card_payload(_card(ign="Khervie", island="Lou's Land")))
    state = vfc.card_state(texts)
    assert state == {"ign": "Khervie", "island": "Lou's Land", "destination": "<#99>", "visit_id": 1183642,
                     "member_id": 42, "website": False}


def test_card_state_of_a_website_card_has_no_member():
    card = _card(who=vfc.website_who("lou", ["patreon"]), subs=vfc.subs_line(["ChoSoup"]))
    state = vfc.card_state(_texts(vfc.card_payload(card)))
    assert state["member_id"] is None and state["website"] is True and state["visit_id"] == 1183642


def test_flagged_texts_keep_the_match_method_and_add_the_flag_line():
    texts = _texts(vfc.card_payload(_card(via="dodo_reveal")))
    header, blocks, footer = vfc.flagged_texts(texts, "🚩 **Flagged** by mod")
    assert header == f"### {vfc.EMOJI_FLAG} Flagged Flight · via Dodo reveal"
    assert blocks[-1] == "🚩 **Flagged** by mod" and len(blocks) == 3
    assert footer == f"#1183642 · Match Log · <t:{FLIGHT_TS}:t>"


# ─── The bot's card ──────────────────────────────────────────────────────────

def test_bot_layout_puts_the_persistent_flag_button_in_the_card():
    from bots import flight_logger as fl

    async def build():
        return fl._flight_card_layout(_card(message_url="https://m"))
    layout = asyncio.run(build())
    items = list(layout.walk_children())
    container = next(i for i in items if isinstance(i, discord.ui.Container))
    assert int(container.accent_colour) == vfc.COLOR_SUCCESS
    buttons = [i for i in items if isinstance(i, discord.ui.Button)]
    assert [b.custom_id for b in buttons if not b.url] == ["fl_flag_verified"]
    assert [(b.label, b.url) for b in buttons if b.url] == [("View Flight Standing", "https://m")]
    texts = [i.content for i in items if isinstance(i, discord.ui.TextDisplay)]
    assert texts[0].startswith("### ") and texts[-1].startswith("-# #1183642")
    assert vfc.card_state(texts)["visit_id"] == 1183642


def test_flagged_bot_layout_has_no_flag_button():
    from bots import flight_logger as fl

    async def build():
        return fl._flight_card_layout(vfc.FlightCard("### h", ["b"], "f", flag=False, links=[("View Alert", "https://a")]))
    buttons = [i for i in asyncio.run(build()).walk_children() if isinstance(i, discord.ui.Button)]
    assert [(b.label, b.custom_id) for b in buttons] == [("View Alert", None)]


def test_component_link_url_reads_through_containers():
    from types import SimpleNamespace as NS
    from bots import flight_logger as fl
    comps = [NS(children=[NS(content="x"), NS(children=[NS(label="Flag", url=None),
                                                        NS(label="View Flight Standing", url="https://m")])])]
    assert fl._component_link_url(comps, "View Flight Standing") == "https://m"
    assert fl._component_link_url(comps, "View Alert") is None


# ─── Standing link for debounced reveals ─────────────────────────────────────

def test_traveler_reveal_without_a_message_links_their_earlier_one():
    from utils.dodo_reveals import reveal_status
    for created, url in ((FLIGHT_TS - 3000, "https://earlier"), (FLIGHT_TS - 600, "")):
        raw("INSERT INTO dodo_reveal_messages (user_id, island_clean, message_url, created_at, source) "
            "VALUES ('web-1', 'diwa', %s, %s, 'website')", (url, created))
    mine = reveal_status("Diwa", FLIGHT_TS, member_id="web-1")["by_traveler"]
    assert mine["created_at"] == FLIGHT_TS - 600          # the latest reveal still sets the timing
    assert mine["message_url"] == "https://earlier"
