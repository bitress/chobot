"""Menu cards (bots/cogs/dropbot/ui_base.py): classic menus shown as Components V2 cards."""

import asyncio
from types import SimpleNamespace

import discord

from bots.cogs.dropbot import ui_base as ub


class _Menu(ub._OwnedView):
    def __init__(self):
        super().__init__(42, timeout=60)
        self.clicks = 0

    @discord.ui.button(label="Go", row=0)
    async def go(self, interaction, button):
        self.clicks += 1


def _built(fn):
    async def build():
        return fn()
    return asyncio.run(build())


def _texts(view):
    return [c.content for c in view.walk_children() if isinstance(c, discord.ui.TextDisplay)]


def _interaction(v2: bool | None, message_id: int = 1, user_id: int = 42):
    message = None if v2 is None else SimpleNamespace(id=message_id, flags=discord.MessageFlags(components_v2=v2))
    return SimpleNamespace(message=message, user=SimpleNamespace(id=user_id))


def test_card_from_embed_keeps_image_footer_and_author():
    embed = discord.Embed(title="Item", description="Pick a colour.", color=0x123456)
    embed.set_author(name="Adhika")
    embed.set_image(url="https://x/big.png")
    embed.set_footer(text=f"{ub.PANEL_FOOTER_TEXT} • Cart: 2/9 slots")
    embed.add_field(name="​", value="spacer text", inline=False)
    card = ub._card_from_embed(embed)
    assert card.blocks == ("-# Adhika\n## Item\nPick a colour.", "spacer text")
    assert (card.color, card.image, card.footer) == (0x123456, "https://x/big.png", f"{ub.PANEL_FOOTER_TEXT} • Cart: 2/9 slots")
    assert ub._card_from_embed(discord.Embed(title="x").set_footer(text=ub.PANEL_FOOTER_TEXT)).footer is None


def test_card_from_embed_inline_fields():
    long = discord.Embed(title="t")
    for name in ("📋 Menu", "🔍 Search", "🎀 Sanrio", "✏️ Any name"):
        long.add_field(name=name, value="Something you can do from this menu.", inline=True)
    assert ub._card_from_embed(long).blocks[1].count("\n") == 3   # too long for one line: one line each
    multi = discord.Embed(title="t").add_field(name="A", value="1\n2").add_field(name="B", value="3")
    assert ub._card_from_embed(multi).blocks[1:] == ("**A**\n1\n2", "**B**\n3")


def test_v2_wraps_a_menu_and_clears_an_embed_message():
    menu = _built(_Menu)
    kw = _built(lambda: ub._v2(_interaction(False), embed=discord.Embed(title="Hi"), view=menu))
    host = kw["view"]
    assert isinstance(host, ub._MenuHost) and kw["content"] is None and kw["embed"] is None
    assert host.menu is menu and menu._host is host and _texts(host)[0] == "## Hi"
    rows = [c for c in host.walk_children() if isinstance(c, discord.ui.ActionRow)]
    assert [b.label for b in rows[0].children] == ["Go"]

    on_card = _built(lambda: ub._v2(_interaction(True), embed=discord.Embed(title="Hi"), view=menu))
    assert set(on_card) == {"view"} and host.is_finished()   # shown again: the old card is stopped


def test_v2_text_only_becomes_a_static_card():
    kw = _built(lambda: ub._v2(_interaction(True), content="Injection cancelled.", embed=None, view=None))
    assert _texts(kw["view"])[0] == "Injection cancelled." and kw["view"].timeout is None
    assert ub._v2(_interaction(True)) == {}


def test_v2_replace_stops_the_card_last_clicked():
    async def run():
        menu = _Menu()
        host = ub._v2(None, embed=discord.Embed(title="menu"), view=menu)["view"]
        assert await host.interaction_check(_interaction(True, message_id=9)) is True
        ub._v2(_interaction(True, message_id=9), embed=discord.Embed(title="done"), view=None, replace=True)
        return host

    assert asyncio.run(run()).is_finished()


def test_stopping_a_menu_stops_its_card():
    menu = _built(_Menu)
    host = _built(lambda: ub._v2(None, embed=discord.Embed(title="m"), view=menu)["view"])
    menu.stop()
    assert host.is_finished()


def test_host_hands_clicks_to_the_menu():
    async def run():
        menu = _Menu()
        host = ub._MenuHost(menu, ub.MenuCard(("m",)))
        await menu.go.callback(_interaction(True))
        return menu, host

    menu, host = asyncio.run(run())
    assert menu.clicks == 1 and menu.go.view is host


def test_reply_sends_menus_as_cards():
    sent = []

    async def send_message(**kwargs):
        sent.append(kwargs)

    interaction = SimpleNamespace(message=None, response=SimpleNamespace(is_done=lambda: False, send_message=send_message))

    async def run():
        menu = _Menu()
        await ub._reply(interaction, embed=discord.Embed(title="Pick"), view=menu)
        await ub._reply(interaction, embed=discord.Embed(title="Nope"))
        return menu

    menu = asyncio.run(run())
    assert sent[0]["view"] is menu._host and "embed" not in sent[0] and sent[0]["ephemeral"] is True
    assert "embed" not in sent[1] and _texts(sent[1]["view"])[0] == "## Nope"


def test_reply_text_and_link_buttons_become_cards():
    sent = []

    async def send(**kwargs):
        sent.append(kwargs)

    interaction = SimpleNamespace(message=None, response=SimpleNamespace(is_done=lambda: True), followup=SimpleNamespace(send=send))

    async def run():
        await ub._reply(interaction, "❌ Something went wrong.")
        await ub._reply(interaction, embed=discord.Embed(title="Sub only"), view=ub.SubRulesPromptView())

    asyncio.run(run())
    error = sent[0]["view"]
    assert _texts(error)[0] == "❌ Something went wrong." and error.children[0].accent_colour == ub.PANEL_EMBED_COLOR_ERR
    link = [b for b in sent[1]["view"].walk_children() if isinstance(b, discord.ui.Button)]
    assert [b.label for b in link] == ["Go to #sub-rules"] and link[0].url.startswith("https://discord.com/channels/")


class _Plain(discord.ui.View):
    """A main-bot style view: not owner-checked, waited on with wait()."""

    def __init__(self):
        super().__init__(timeout=30)
        self.result = "unset"

    @discord.ui.button(label="Confirm", row=0)
    async def confirm(self, interaction, button):
        self.result = True
        self.stop()

    async def on_timeout(self):
        self.result = None


class _Msg(discord.Message):
    __slots__ = ("edits",)

    async def edit(self, **kwargs):
        self.edits.append(kwargs)


def _message(message_id=5, v2=True):
    msg = _Msg.__new__(_Msg)
    msg.id, msg.flags, msg.edits = message_id, discord.MessageFlags(components_v2=v2), []
    return msg


def test_v2_on_a_message_registers_the_card_and_keeps_text_on_button_only_edits():
    async def run():
        menu, msg = _Plain(), _message()
        first = ub._v2(msg, embed=discord.Embed(title="Confirm reboot"), view=menu, replace=True)["view"]
        assert first._message is msg and ub._SHOWN[msg.id] is first
        menu.confirm.disabled = True
        again = ub._v2(msg, view=menu, replace=True)["view"]   # only the buttons changed
        stripped = ub._v2(msg, view=None, replace=True)["view"]  # buttons removed
        return first, again, stripped

    first, again, stripped = asyncio.run(run())
    assert first.is_finished() and _texts(again)[0] == "## Confirm reboot"
    assert _texts(stripped)[0] == "## Confirm reboot" and not any(
        isinstance(c, discord.ui.Button) for c in stripped.walk_children())


def test_v2_view_none_on_an_unknown_card_leaves_it_alone():
    assert ub._v2(_message(77), view=None) == {}
    assert ub._v2(_message(78, v2=False), view=None) == {"view": None}


def test_generic_menu_times_out_and_wait_returns():
    async def run():
        menu, msg = _Plain(), _message(6)
        host = ub._v2(msg, embed=discord.Embed(title="Sure?"), view=menu)["view"]
        await host.on_timeout()
        timed_out = await asyncio.wait_for(menu.wait(), 1)
        await asyncio.sleep(0)   # let the scheduled on_timeout run
        return menu, host, timed_out, msg.edits

    menu, host, timed_out, edits = asyncio.run(run())
    assert timed_out is True and menu.result is None and menu.confirm.disabled and edits == [{"view": host}]


def test_finished_generic_menu_does_not_overwrite_on_timeout():
    async def run():
        menu, msg = _Plain(), _message(7)
        host = ub._v2(msg, embed=discord.Embed(title="Sure?"), view=menu)["view"]
        menu.stop()
        await host.on_timeout()
        return msg.edits

    assert asyncio.run(run()) == []


def test_footer_line_image_is_dropped(monkeypatch):
    monkeypatch.setattr(ub.Config, "FOOTER_LINE", "https://x/line.png", raising=False)
    embed = discord.Embed(title="t").set_image(url="https://x/line.png")
    assert ub._card_from_embed(embed).image is None


def test_text_only_edit_keeps_the_clicked_menu():
    async def run():
        menu, msg = _Plain(), _message(11)
        host = ub._v2(msg, content="Pick a member", view=menu)["view"]
        assert await host.interaction_check(SimpleNamespace(message=msg, user=SimpleNamespace(id=1))) is True
        return ub._v2(SimpleNamespace(message=msg), content="Picked: Ily", replace=True)["view"], menu

    card, menu = asyncio.run(run())
    assert isinstance(card, ub._MenuHost) and card.menu is menu and _texts(card)[0] == "Picked: Ily"
    assert [b.label for b in card.walk_children() if isinstance(b, discord.ui.Button)] == ["Confirm"]
