"""The flight logger posting the "Verified Flight" card and the Flag button acting on it (no live Discord)."""

import asyncio
import json
from types import SimpleNamespace as NS

import discord
import pytest

from bots import flight_logger as fl
from utils import verified_flight_card as vfc
from utils.config import Config

FLIGHT_TS = 1_800_000_000


class _Channel:
    def __init__(self, cid):
        self.id = cid
        self.sent = []

    async def send(self, **kw):
        self.sent.append(kw)
        return NS(id=len(self.sent), jump_url=f"https://discord.com/channels/1/{self.id}/{len(self.sent)}")


class _Bot:
    def __init__(self):
        self.channels = {}
        self.cog = None

    def get_channel(self, cid):
        return self.channels.setdefault(cid, _Channel(cid))

    def get_guild(self, _gid):
        return NS(id=1, icon=None, get_member=lambda _id: None)

    def get_cog(self, _name):
        return self.cog


def _texts(layout):
    return [i.content for i in layout.walk_children() if isinstance(i, discord.ui.TextDisplay)]


def _buttons(layout):
    return [i for i in layout.walk_children() if isinstance(i, discord.ui.Button)]


@pytest.fixture()
def cog(monkeypatch):
    bot = _Bot()
    c = fl.FlightLoggerCog.__new__(fl.FlightLoggerCog)
    c.bot, c.island_map = bot, {}
    bot.cog = c
    calls = {"verdicts": []}

    async def record(*a, **k):
        return 77

    async def verdict(visit_id, v, detail=None, review_status=None):
        calls["verdicts"].append((visit_id, v, detail))

    async def reveal(*a, **k):
        return {"checked": True, "by_others": [], "island_reveals": 1, "by_traveler": {
            "user_id": "web-1", "created_at": FLIGHT_TS - 37 * 60, "message_url": "https://reveal", "source": "website"}}

    async def noop(*a, **k):
        return None

    monkeypatch.setattr(c, "record_island_visit", record)
    monkeypatch.setattr(c, "set_visit_verdict", verdict)
    monkeypatch.setattr(c, "set_visit_alert", noop)
    monkeypatch.setattr(c, "_dodo_reveal_status", reveal)
    monkeypatch.setattr(c, "add_warning", noop)
    monkeypatch.setattr(c, "get_island_channel_link", lambda d: "<#99>")
    monkeypatch.setattr(discord.utils, "utcnow", lambda: __import__("datetime").datetime.fromtimestamp(
        FLIGHT_TS, tz=__import__("datetime").timezone.utc))
    c._calls = calls
    return c


def _website(monkeypatch, verdict="verified"):
    detail = {"member": {"id": "web-1", "name": "lou", "kind": "website", "providers": ["patreon"]},
              "subs": ["ChoSoup"], "found_via": "saved_character", "reason": "No sub opens Diwa"}
    monkeypatch.setattr(fl, "website_verdict", lambda *a: (verdict, detail))
    return {"user_id": "web-1", "username": "lou"}


def test_website_card_has_flag_dodo_line_and_the_reveal_as_standing(cog, monkeypatch):
    account = _website(monkeypatch)
    asyncio.run(cog.log_website_result(account, "saved_character", "Lou", "lou's land", "Diwa"))
    sent = cog.bot.channels[Config.XLOG_VERBOSE_CHANNEL_ID].sent
    assert len(sent) == 1 and "embed" not in sent[0]
    assert sent[0]["allowed_mentions"].users is False          # card text never pings
    layout = sent[0]["view"]
    texts = _texts(layout)
    assert texts[0] == f"### {vfc.EMOJI_CHECK} Verified Flight · via saved character"
    body = "\n".join(texts)
    assert "**Website account** lou (Patreon login, not in server)" in body
    assert "IGN `Lou`  Island `lou's land`  → <#99>" in body
    assert "Dodo: revealed by them on the website 37 min before flight · [view](https://reveal)" in body
    assert "is joining" not in body and "Log details matched" not in body
    assert texts[-1] == f"-# #77 · Match Log · <t:{FLIGHT_TS}:t>"
    labels = [(b.label, b.custom_id, b.url) for b in _buttons(layout)]
    assert labels == [("Flag", "fl_flag_verified", None), ("View Flight Standing", None, "https://reveal")]


def test_flagged_website_card_links_the_alert_without_a_flag_button(cog, monkeypatch):
    account = _website(monkeypatch, verdict="island_access_mismatch")
    asyncio.run(cog.log_website_result(account, "dodo_reveal", "Lou", "Lou's Land", "Diwa",
                                       message_url="https://log"))
    layout = cog.bot.channels[Config.XLOG_VERBOSE_CHANNEL_ID].sent[0]["view"]
    texts = _texts(layout)
    assert texts[0] == f"### {vfc.EMOJI_FLAG} Flagged Flight · via Dodo reveal"
    assert "**Auto-Flag:** No sub opens Diwa" in texts
    assert [b.label for b in _buttons(layout)] == ["View Flight Standing", "View Alert"]
    alert = _sent_alert(cog.bot.channels[Config.FLIGHT_LOG_CHANNEL_ID].sent[0])
    assert "Lou's Land" in alert.fields[1].value and "Lou'S" not in alert.fields[1].value


def _sent_alert(kw):
    """The alert embed a sent alert card carries (read back the way its buttons do)."""
    assert "embed" not in kw
    return fl._alert_embed(_Message(kw["view"]))


class _Message:
    """A posted V2 card as discord.py hands it to a button: flags + components."""

    def __init__(self, layout):
        self.flags = discord.MessageFlags(components_v2=True)
        self.embeds = []
        self.components = [layout.children[0]]   # the Container (has .children like a received one)
        self.edits = []

    async def edit(self, **kw):
        self.edits.append(kw)


def test_flag_on_a_website_card_keeps_the_account_and_redraws_the_card(cog, monkeypatch):
    account = _website(monkeypatch)
    asyncio.run(cog.log_website_result(account, "saved_character", "Lou", "lou's land", "Diwa"))
    layout = cog.bot.channels[Config.XLOG_VERBOSE_CHANNEL_ID].sent[0]["view"]
    message = _Message(layout)

    stored = {"member": {"id": "web-1", "name": "lou", "kind": "website", "providers": ["patreon"]},
              "found_via": "saved_character", "reason": "verified"}

    class _Cur:
        async def fetchone(self):
            return (json.dumps(stored),)

    class _DB:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def run(self, _q):
            return _Cur()

    monkeypatch.setattr(fl, "connect_async_db", lambda: _DB())

    async def remember(*a):
        return None
    monkeypatch.setattr(fl, "_remember_alert", remember)

    async def flag():
        view = fl.VerifiedFlightFlagView(bot=cog.bot)
        mod = NS(id=5, display_name="Mod", name="mod")
        await view._execute_flag(NS(user=mod, guild_id=1), message)
    asyncio.run(flag())

    alert = _sent_alert(cog.bot.channels[Config.FLIGHT_LOG_CHANNEL_ID].sent[-1])
    assert "Website account **lou** is not in the server" in alert.description
    assert alert.fields[0].value == "```yaml\nLou```" and alert.fields[1].value == "```yaml\nlou's land```"
    assert any(f.name == "Visit ID" and "#77" in f.value for f in alert.fields)
    visit_id, verdict, detail = cog._calls["verdicts"][-1]
    assert (visit_id, verdict) == (77, "flagged_by_mod")
    assert detail["member"]["kind"] == "website" and detail["found_via"] == "saved_character"

    edited = message.edits[-1]["view"]
    texts = _texts(edited)
    assert texts[0] == f"### {vfc.EMOJI_FLAG} Flagged Flight · via saved character"
    assert texts[-2].startswith(f"{vfc.EMOJI_FLAG} **Flagged** by Mod")
    assert [b.label for b in _buttons(edited)] == ["View Flight Standing", "View Alert"]
