"""Shared view plumbing: the owner-only base view, menu cards (Components V2), ephemeral reply helpers."""

from __future__ import annotations

import contextlib
import dataclasses
import discord
import logging
import weakref
from dataclasses import dataclass
from typing import Any
from discord.utils import MISSING
from utils.config import Config

from .constants import PANEL_EMBED_COLOR, PANEL_EMBED_COLOR_ERR, PANEL_FOOTER_TEXT

logger = logging.getLogger("DropBotCog")


class SubRulesPromptView(discord.ui.View):
    """Link button directly to the #sub-rules channel."""

    def __init__(self):
        super().__init__(timeout=None)
        guild_id = getattr(Config, "GUILD_ID", 729590421478703135) or 729590421478703135
        channel_id = getattr(Config, "SUB_RULES_CHANNEL_ID", 783677194576330792) or 783677194576330792
        self.add_item(
            discord.ui.Button(
                label="Go to #sub-rules",
                style=discord.ButtonStyle.link,
                url=f"https://discord.com/channels/{guild_id}/{channel_id}",
                emoji="📜",
            )
        )


def _component_custom_ids(components) -> list[str]:
    """Every custom_id in a message's components, through containers, sections and rows."""
    found: list[str] = []
    for comp in components or ():
        cid = getattr(comp, "custom_id", None)
        if cid:
            found.append(cid)
        found += _component_custom_ids(getattr(comp, "children", None))
        accessory = getattr(comp, "accessory", None)
        if accessory is not None:
            found += _component_custom_ids([accessory])
    return found


def _component_texts(components) -> list[str]:
    """Every text display's content in a message's components, through containers and sections."""
    found: list[str] = []
    for comp in components or ():
        content = getattr(comp, "content", None)
        if isinstance(content, str):
            found.append(content)
        found += _component_texts(getattr(comp, "children", None))
    return found


async def _edit_panel(message: discord.Message | discord.PartialMessage, view: discord.ui.LayoutView) -> None:
    """Edit a panel to a V2 `view`. Clearing the embed upgrades a legacy embed panel in place."""
    try:
        await message.edit(content=None, embed=None, view=view)
    except discord.HTTPException as exc:
        if exc.status != 400:
            raise
        await message.edit(view=view)   # already V2: Discord may refuse embed fields on it


def _adopt(view: discord.ui.View, interaction: discord.Interaction) -> discord.ui.View:
    """Remember which interaction owns `view`'s message so it can show an expiry notice on timeout."""
    if isinstance(view, _OwnedView) and view._orig_interaction is None:
        view._orig_interaction = interaction
    return view


# ─── Menu cards ───────────────────────────────────────────────────────────────
# Menus are classic Views (buttons, selects and their state) written against embeds. They are shown as
# Components V2 cards: _v2() turns the embed (and/or text) into card blocks and wraps the menu in a
# _MenuHost, which puts the menu's controls inside the card and hands clicks back to the menu.

CARD_TEXT_MAX = 3900   # Discord allows 4000 characters of text per message; the footer needs a little
_INLINE_LINE_MAX = 140  # inline embed fields share one line up to this length


@dataclass(frozen=True)
class MenuCard:
    """What a menu shows above its controls: text blocks (the first is the header, shown beside
    `thumbnail`), a big `image` under the text, the accent colour and a footer line."""

    blocks: tuple[str, ...]
    color: int = PANEL_EMBED_COLOR
    thumbnail: str | None = None
    image: str | None = None
    footer: str | None = None


def _notice_block(notice: str | None) -> str:
    """A one-off message ("✅ Added …", "❌ …") as a quote, so it stands out under the header."""
    return f">>> {notice.strip()[:1000]}" if notice and notice.strip() else ""


def _card_from_embed(embed: discord.Embed) -> MenuCard:
    """
    An embed as card blocks: the author, title and the description's first paragraph are the header,
    the rest of the description follows, an "ℹ️" notice field goes right under the header, short
    single-line inline fields share one line, and every other field is its own block.
    """
    first, _, rest = (embed.description or "").partition("\n\n")
    author = f"-# {embed.author.name}" if embed.author and embed.author.name else ""
    head = "\n".join(p for p in (author, f"## {embed.title}" if embed.title else "", first) if p)
    notices: list[str] = []
    blocks: list[str] = [rest]
    inline: list[tuple[str, str]] = []

    def flush() -> None:
        labelled = [f"**{n}** {v}" if n else v for n, v in inline]
        if any("\n" in v for _, v in inline):
            blocks.extend(f"**{n}**\n{v}" if n else v for n, v in inline)
        elif len(" · ".join(labelled)) <= _INLINE_LINE_MAX:
            blocks.append(" · ".join(labelled))
        else:   # one short line per field
            blocks.append("\n".join(labelled))
        inline.clear()

    for f in embed.fields:
        name, value = (f.name or "").strip().strip("\u200b").strip(), (f.value or "").strip()
        if name == "ℹ️":
            notices.append(_notice_block(value))
        elif f.inline:
            inline.append((name, value))
        else:
            if inline:
                flush()
            blocks.append(f"**{name}**\n{value}" if name else value)
    if inline:
        flush()
    footer = embed.footer.text if embed.footer and embed.footer.text else None
    if footer == PANEL_FOOTER_TEXT:
        footer = None
    if embed.timestamp:   # an embed shows its time beside the footer; a card puts it in the footer line
        footer = f"{footer or PANEL_FOOTER_TEXT} · <t:{int(embed.timestamp.timestamp())}:f>"
    return MenuCard(
        tuple(b for b in [head or "\u200b", *notices, *blocks] if b and b.strip("\u200b").strip()) or ("\u200b",),
        embed.colour.value if embed.colour else PANEL_EMBED_COLOR,
        embed.thumbnail.url if embed.thumbnail and embed.thumbnail.url else None,
        embed.image.url if embed.image and embed.image.url and embed.image.url not in _decorative_images() else None,
        footer,
    )


def _decorative_images() -> set[str]:
    """Images embeds use as a divider (the footer line); a card has its own divider."""
    return {url for url in (getattr(Config, "FOOTER_LINE", None),) if url}


def _menu_card(content: str | None = None, embed: discord.Embed | None = None) -> MenuCard:
    """A card for a message's text and/or embed; the text comes first. Text starting with ❌ is red."""
    if embed is None:
        text = content or "\u200b"
        return MenuCard((text,), PANEL_EMBED_COLOR_ERR if text.startswith("❌") else PANEL_EMBED_COLOR)
    card = _card_from_embed(embed)
    return dataclasses.replace(card, blocks=(content, *card.blocks)) if content else card


def _fit_blocks(blocks: list[str], limit: int = CARD_TEXT_MAX) -> list[str]:
    """Drop empty blocks and shorten the longest one (at a line break) until all of them fit `limit`."""
    blocks = [b for b in blocks if b]
    over = sum(map(len, blocks)) - limit
    if over > 0 and blocks:
        i = max(range(len(blocks)), key=lambda k: len(blocks[k]))
        cut = blocks[i][: max(0, len(blocks[i]) - over - 2)]
        blocks[i] = (cut.rsplit("\n", 1)[0] if "\n" in cut else cut) + "\n…"
    return blocks


def _menu_rows(menu: discord.ui.View) -> list[list[discord.ui.Item]]:
    """
    The menu's buttons and selects grouped into action rows the way discord.py lays out a classic View:
    an item with a `row` goes in that row, any other one in the first row with room (in the order the
    items were added). Empty rows are dropped.
    """
    rows: list[list[discord.ui.Item]] = [[] for _ in range(5)]
    weights = [0] * 5
    for item in menu.children:
        width = item.width
        if item.row is not None:
            index = item.row
        else:
            index = next((r for r in range(5) if weights[r] + width <= 5), None)
            if index is None:
                continue   # no room (discord.py would refuse to add it)
        rows[index].append(item)
        weights[index] += width
    return [row for row in rows if row]


def _card_container(card: MenuCard, rows: list[list[discord.ui.Item]] = (), notice: str | None = None) -> discord.ui.Container:
    """The card: header (with the thumbnail beside it), a divider, the other blocks, the image, the
    control rows, then a small footer line."""
    blocks = _fit_blocks([*card.blocks, notice or ""], CARD_TEXT_MAX - len(card.footer or PANEL_FOOTER_TEXT))
    head = discord.ui.TextDisplay(blocks[0])
    parts: list[discord.ui.Item] = [
        discord.ui.Section(head, accessory=discord.ui.Thumbnail(card.thumbnail)) if card.thumbnail else head
    ]
    if len(blocks) > 1:
        parts.append(discord.ui.Separator())
        parts += [discord.ui.TextDisplay(b) for b in blocks[1:]]
    if card.image:
        parts.append(discord.ui.MediaGallery(discord.MediaGalleryItem(card.image)))
    parts += [discord.ui.ActionRow(*row) for row in rows]
    parts.append(discord.ui.TextDisplay(f"-# {card.footer or PANEL_FOOTER_TEXT}"))
    return discord.ui.Container(*parts, accent_colour=card.color)


def _panel_card(embed: discord.Embed, view: discord.ui.View) -> discord.ui.LayoutView:
    """A persistent panel as one card: the embed's content, then `view`'s (persistent / dynamic) menus and
    buttons in rows inside it. Clicks are handled by the items themselves, so no host is needed."""
    layout = discord.ui.LayoutView(timeout=None)
    layout.add_item(_card_container(_card_from_embed(embed), _menu_rows(view)))
    return layout


def _static_card(card: MenuCard) -> discord.ui.LayoutView:
    """A card without controls (a result, "Cancelled.", an error)."""
    view = discord.ui.LayoutView(timeout=None)
    view.add_item(_card_container(card))
    return view


# The card last clicked on each message, so showing something else there stops it (and its timeout).
_SHOWN: "weakref.WeakValueDictionary[int, _MenuHost]" = weakref.WeakValueDictionary()


class _MenuHost(discord.ui.LayoutView):
    """
    Shows a menu (a classic View holding the buttons, selects and state) as one Components V2 card:
    the card's text, then the menu's controls in rows inside the card. Clicks go to the menu's own
    callbacks and owner check; when the card times out it shows the menu's "expired" notice.
    A menu that is shown again gets a new host, and the old one is stopped.
    """

    def __init__(self, menu: discord.ui.View, card: MenuCard):
        super().__init__(timeout=menu.timeout)
        previous = getattr(menu, "_host", None)
        if previous is not None:
            previous.stop()
        menu._host = self   # type: ignore[attr-defined]
        self.menu, self.card = menu, card
        self._message: discord.Message | None = None            # set when shown by editing a known message
        self._last_interaction: discord.Interaction | None = None
        self._build()

    def _build(self, notice: str | None = None) -> None:
        self.clear_items()
        self.add_item(_card_container(self.card, _menu_rows(self.menu), notice))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        allowed = await self.menu.interaction_check(interaction)
        message = getattr(interaction, "message", None)
        if allowed:
            self._last_interaction = interaction
            if message is not None:
                _SHOWN[message.id] = self
        return allowed

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item) -> None:
        await self.menu.on_error(interaction, error, item)

    async def on_timeout(self) -> None:
        menu = self.menu
        if not isinstance(menu, _OwnedView):
            # Any other View: let it time out as it would on its own (its on_timeout, and wait()
            # returning True), then show its controls disabled. A finished menu has moved on.
            if menu.is_finished():
                return
            menu._dispatch_timeout()
            for item in menu.children:
                if hasattr(item, "disabled") and not getattr(item, "url", None):
                    item.disabled = True
            self._build()
            if self._last_interaction is not None:
                editor = self._last_interaction.edit_original_response
            elif self._message is not None:
                editor = self._message.edit
            else:
                return
            with contextlib.suppress(Exception):
                await editor(view=self)
            return
        menu.disable_all()
        self._build(f"-# {menu.expired_notice}")
        target = menu._interaction or menu._orig_interaction
        editor = target.edit_original_response if target else (menu.message.edit if menu.message else None)
        if editor is not None:
            with contextlib.suppress(Exception):
                await editor(view=self)


def _v2(
    target: discord.Interaction | discord.Message | None,
    content: Any = MISSING,
    *,
    embed: Any = MISSING,
    view: Any = MISSING,
    replace: bool = False,
) -> dict[str, Any]:
    """
    Keyword arguments that show `content` / `embed` / a classic menu `view` as one Components V2 card,
    for send_message, followup.send, reply, send, edit_message, edit_original_response and
    Message.edit. `target` is the interaction (its message is the one edited), the message being
    edited, or None for a new message. A LayoutView is used as it is.

      • On an older embed message the text and embed are cleared, which turns it into a card.
      • Only a view (e.g. its buttons disabled): the card keeps the text it shows.
      • view=None alone (remove the buttons): the card keeps its text without controls.
      • New text without a view on a card that was just clicked: the card keeps its menu.
      • replace=True (edits): the card last clicked on that message is stopped, so its timeout
        can't overwrite what is shown now.
    """
    message = target if isinstance(target, discord.Message) else getattr(target, "message", None)
    shown = _SHOWN.get(message.id) if message is not None else None
    text = content if isinstance(content, str) and content else None
    emb = embed if isinstance(embed, discord.Embed) else None
    is_card = message is None or message.flags.components_v2
    if isinstance(view, discord.ui.LayoutView):
        layout = view
    elif isinstance(view, discord.ui.View):
        if text is None and emb is None and content is MISSING and embed is MISSING:
            previous = getattr(view, "_host", None) or shown
            card = previous.card if previous is not None else MenuCard(("\u200b",))
        else:
            card = _menu_card(text, emb)
        layout = _MenuHost(view, card)
    elif view is MISSING and shown is not None and (text is not None or emb is not None):
        # New text, view not given: a classic edit keeps the buttons, so the card keeps its menu.
        layout = _MenuHost(shown.menu, _menu_card(text, emb))
    elif text is None and emb is None:
        if view is MISSING or not is_card:
            return {} if view is MISSING else {"view": view}
        if shown is None:
            return {}   # nothing known to keep: leave the card as it is
        layout = _static_card(shown.card)
    else:
        layout = _static_card(_menu_card(text, emb))
    kwargs: dict[str, Any] = {"view": layout}
    if message is not None and not message.flags.components_v2:
        kwargs.update(content=None, embed=None)
    if replace and shown is not None and shown is not layout:
        shown.stop()
    if isinstance(layout, _MenuHost) and isinstance(target, discord.Message):
        layout._message = target
        _SHOWN[target.id] = layout
    return kwargs


async def _reply(
    interaction: discord.Interaction,
    content: str | None = None,
    *,
    embed: discord.Embed | None = None,
    view: discord.ui.View | None = None,
    ephemeral: bool = True,
) -> None:
    """Ephemeral reply as a card, that works before AND after interaction.response was used/deferred."""
    if isinstance(view, _OwnedView) and view._orig_interaction is None:
        view._orig_interaction = interaction   # lets the view expire cleanly even if never clicked
    kwargs: dict[str, Any] = {"ephemeral": ephemeral}
    kwargs.update(_v2(
        interaction,
        MISSING if content is None else content,
        embed=MISSING if embed is None else embed,
        view=MISSING if view is None else view,
    ))
    try:
        if interaction.response.is_done():
            await interaction.followup.send(**kwargs)
        else:
            await interaction.response.send_message(**kwargs)
    except discord.HTTPException as exc:
        logger.warning("[DropBot] Could not send reply: %s", exc)


async def _send(
    interaction: discord.Interaction,
    *,
    embed: discord.Embed | None = None,
    view: discord.ui.View | None = None,
    content: str | None = None,
    ephemeral: bool = True,
) -> None:
    """Convenience helper for ephemeral responses that stores orig_interaction on OwnedViews."""
    if view and isinstance(view, _OwnedView):
        view._orig_interaction = interaction
    await _reply(interaction, content, embed=embed, view=view, ephemeral=ephemeral)


class _OwnedView(discord.ui.View):
    """
    Base for every ephemeral menu: owner-only interactions, one shared error reply,
    and a clean "expired" state (controls disabled, notice shown) when the view times out.
    """

    not_owner_msg = "This menu isn't yours."
    expired_notice = "⌛ This menu expired. Press the button on the panel to open it again."

    def __init__(self, user_id: int, *, timeout: float = 180):
        super().__init__(timeout=timeout)
        self.user_id = user_id
        self.message: discord.Message | None = None
        self._orig_interaction: discord.Interaction | None = None
        self._interaction: discord.Interaction | None = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if self.user_id and interaction.user.id != self.user_id:
            await interaction.response.send_message(self.not_owner_msg, ephemeral=True)
            return False
        self._interaction = interaction
        return True

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item) -> None:
        logger.error("[DropBot] %s error: %s", type(self).__name__, error, exc_info=error)
        await _reply(interaction, "❌ Something went wrong. Please try again.")

    def stop(self) -> None:
        super().stop()
        host = getattr(self, "_host", None)
        if host is not None:
            host.stop()

    def disable_all(self) -> None:
        for c in self.children:
            if hasattr(c, "item") and hasattr(c.item, "disabled"):
                c.item.disabled = True
            elif hasattr(c, "disabled"):
                c.disabled = True

    async def on_timeout(self) -> None:
        self.disable_all()
        target = self._interaction or self._orig_interaction
        if target:
            editor = target.edit_original_response
        elif self.message:
            editor = self.message.edit
        else:
            return
        with contextlib.suppress(Exception):
            await editor(content=self.expired_notice, view=self)
