"""Item ID lookup: what ChoBot Orders' `!lookup` did, now in ChoBot.

  !lookup <item> / /lookup <item>   reply with the item's ID, e.g. `178E cherry-blossom bonsai`
  /lookuppanel [channel]            post a panel: press a button, type a name, get the IDs
                                    (only you see the answer), with every color/pattern's ID

IDs come from the ACNH catalog (utils/acnh_catalog.py, data/acnh.min.json): the 4-character
base ID for items, the full 16-character ID for a color/pattern or a DIY recipe.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time

import discord
from discord import app_commands
from discord.ext import commands

from utils.acnh_catalog import ACNHCatalog, CatalogItem, generate_full_item_hex
from utils.config import Config

logger = logging.getLogger("Lookup")

PANEL_RESULTS = 10
REPLY_RESULTS = 5
COLOR = 0x5BC0BE          # Nook teal
COLOR_VARIANT = 0xF59FC6  # cherry-blossom pink
COLOR_MISS = 0xC9A227     # autumn leaf


def _catalog() -> ACNHCatalog:
    return ACNHCatalog.get_instance()


def item_label(item: CatalogItem) -> str:
    """Name as players type it; recipes keep their "(DIY Recipe)" suffix."""
    return item.display_name if item.category == "Recipes" else item.name


def item_id(item: CatalogItem) -> str:
    """The base ID (178E), or the full ID for a recipe."""
    return item.to_hex() if item.category == "Recipes" else (item.internal_id or item.to_hex())


def variant_rows(item: CatalogItem) -> list[tuple[str, str]]:
    """(id, "Color / Pattern") for each variation. Furniture encodes the variation in the ID;
    clothing gives every color its own ID."""
    rows = []
    for v in item.raw_data.get("variations") or []:
        label = " / ".join(str(x) for x in (v.get("variation"), v.get("pattern")) if x) or "Default"
        own_id = v.get("internalId")
        if v.get("variantId") is None and own_id is not None:
            hx = f"{int(own_id):04X}"
        else:
            hx = generate_full_item_hex(item.internal_id, v.get("variantId"), item.category)
        if hx:
            rows.append((hx, label))
    return rows


def search(query: str, limit: int) -> tuple[list[CatalogItem], bool]:
    """Best matches and whether the first is the exact name."""
    catalog = _catalog()
    items = [it for it in catalog.search_items(query, limit=limit) if item_id(it)]
    exact = bool(items) and catalog.normalize_text(items[0].name) == catalog.normalize_text(query)
    return items, exact


def code_block(rows: list[tuple[str, str]]) -> str:
    width = max((len(hx) for hx, _ in rows), default=4)
    return "```\n" + "\n".join(f"{hx.ljust(width)}  {label}" for hx, label in rows) + "\n```"


def results_text(query: str, items: list[CatalogItem]) -> str:
    if not items:
        return f"No item found for **{discord.utils.escape_markdown(query)}**. Check the spelling, or try part of the name."
    return code_block([(item_id(i), item_label(i)) for i in items])


def _variant_image(item: CatalogItem, index: int = 0) -> str:
    variations = item.raw_data.get("variations") or []
    if index < len(variations):
        v = variations[index]
        return v.get("image") or v.get("closetImage") or v.get("storageImage") or item.image_url
    return item.image_url


def variants_text(item: CatalogItem) -> str:
    rows = variant_rows(item)
    text = code_block(rows)
    return text if len(text) <= 4000 else text[:3990] + "\n…```"


def _footer(embed: discord.Embed, text: str) -> discord.Embed:
    if getattr(Config, "FOOTER_LINE", None):
        embed.set_image(url=Config.FOOTER_LINE)
    embed.set_footer(text=text)
    return embed


def results_embed(query: str, items: list[CatalogItem]) -> discord.Embed:
    """Private answer: the IDs in a copy-friendly block, the top match's picture."""
    if not items:
        return discord.Embed(title="🍂 Nothing found", description=results_text(query, items), color=COLOR_MISS)
    top = items[0]
    embed = discord.Embed(
        title=f"🔎 {query[:200]}",
        description=f"**{len(items)}** match{'es' if len(items) != 1 else ''} · tap the block to copy\n"
                    + results_text(query, items),
        color=COLOR,
    )
    if top.image_url:
        embed.set_thumbnail(url=top.image_url)
    hint = "🎨 Pick an item below for its colors & patterns" if any(
        variant_rows(i) for i in items if i.category != "Recipes") else "Chopaeng Camp™ • Item ID Lookup"
    return _footer(embed, hint)


def variants_embed(item: CatalogItem, index: int = 0) -> discord.Embed:
    rows = variant_rows(item)
    embed = discord.Embed(
        title=f"🎨 {item.name}",
        description=f"Base ID `{item_id(item)}` · **{len(rows)}** colors & patterns\n" + variants_text(item),
        color=COLOR_VARIANT,
    )
    image = _variant_image(item, index)
    if image:
        embed.set_thumbnail(url=image)
    return embed


def item_card(item: CatalogItem, title_prefix: str = "") -> discord.Embed:
    """One item: its ID big enough to copy, its picture, what it is."""
    facts = [f"📂 {item.category}"]
    if item.series:
        facts.append(f"🏷️ {item.series.title()} series")
    if variant_rows(item):
        facts.append(f"🎨 {len(variant_rows(item))} colors & patterns")
    embed = discord.Embed(
        title=f"{title_prefix}{item_label(item)}",
        description=f"```\n{item_id(item)}  {item_label(item)}\n```" + " · ".join(facts),
        color=COLOR,
    )
    if item.image_url:
        embed.set_thumbnail(url=item.image_url)
    return _footer(embed, "Chopaeng Camp™ • Item ID Lookup")


def random_item() -> CatalogItem | None:
    """An orderable item with a picture, for 🎲 and the panel's featured item."""
    pool = [it for it in _catalog().items if it.image_url and item_id(it)]
    return random.choice(pool) if pool else None


# ---------------------------------------------------------------- panel UI

class LookupModal(discord.ui.Modal, title="🔎 Look up an item ID"):
    query = discord.ui.TextInput(label="Item name", placeholder="e.g. cherry-blossom bonsai, zen cushion, froggy chair",
                                 min_length=2, max_length=100)

    async def on_submit(self, interaction: discord.Interaction):
        query = self.query.value.strip()
        items, _ = await asyncio.to_thread(search, query, PANEL_RESULTS)
        embed = results_embed(query, items)
        await interaction.response.send_message(embed=embed, view=LookupResultView(items, embed), ephemeral=True)


class VariantSelect(discord.ui.Select):
    def __init__(self, items: list[CatalogItem]):
        self.items_by_key = {str(i): it for i, it in enumerate(items)}
        super().__init__(
            placeholder="🎨 Colors & patterns of…",
            options=[discord.SelectOption(label=it.name[:100], value=str(i), emoji="🎨",
                                          description=f"{len(variant_rows(it))} variations · base {item_id(it)}")
                     for i, it in enumerate(items)],
        )

    async def callback(self, interaction: discord.Interaction):
        view: LookupResultView = self.view
        item = self.items_by_key[self.values[0]]
        await interaction.response.edit_message(embeds=[view.base_embed, variants_embed(item)], view=view)


class LookupResultView(discord.ui.View):
    """Under a private result: pick an item to list its variations, or search again."""

    def __init__(self, items: list[CatalogItem], base_embed: discord.Embed):
        super().__init__(timeout=900)
        self.base_embed = base_embed
        with_variants = [it for it in items if it.category != "Recipes" and variant_rows(it)][:25]
        if with_variants:
            self.add_item(VariantSelect(with_variants))

    @discord.ui.button(label="New search", emoji="🔎", style=discord.ButtonStyle.primary, row=1)
    async def again(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(LookupModal())

    @discord.ui.button(label="Surprise me", emoji="🎲", style=discord.ButtonStyle.secondary, row=1)
    async def surprise(self, interaction: discord.Interaction, button: discord.ui.Button):
        await send_random(interaction)


class RandomItemView(discord.ui.View):
    def __init__(self, item: CatalogItem):
        super().__init__(timeout=900)
        self.item = item
        if not variant_rows(item):
            self.remove_item(self.colors)

    @discord.ui.button(label="Another one", emoji="🎲", style=discord.ButtonStyle.primary)
    async def another(self, interaction: discord.Interaction, button: discord.ui.Button):
        item = await asyncio.to_thread(random_item)
        if item is None:
            await interaction.response.send_message("The catalog isn't loaded yet. Try again in a moment.", ephemeral=True)
            return
        await interaction.response.edit_message(embed=item_card(item, "🎲 "), view=RandomItemView(item))

    @discord.ui.button(label="Colors & patterns", emoji="🎨", style=discord.ButtonStyle.secondary)
    async def colors(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(embeds=[item_card(self.item, "🎲 "), variants_embed(self.item)], view=self)


async def send_random(interaction: discord.Interaction) -> None:
    item = await asyncio.to_thread(random_item)
    if item is None:
        await interaction.response.send_message("The catalog isn't loaded yet. Try again in a moment.", ephemeral=True)
        return
    await interaction.response.send_message(embed=item_card(item, "🎲 "), view=RandomItemView(item), ephemeral=True)


# Each use of a panel shows a new featured item, at most every FEATURE_SECONDS per panel
FEATURE_SECONDS = 600
_featured_at: dict[int, float] = {}


async def _refresh_featured(message: discord.Message | None) -> None:
    if message is None or time.time() - _featured_at.get(message.id, 0) < FEATURE_SECONDS:
        return
    _featured_at[message.id] = time.time()
    try:
        await message.edit(embed=await asyncio.to_thread(panel_embed, message.guild))
    except discord.HTTPException as exc:
        logger.debug("[LOOKUP] Could not refresh the featured item: %s", exc)


class LookupPanelView(discord.ui.View):
    """The persistent panel: its buttons keep working after restarts (stable custom_ids)."""

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Look up an item", emoji="🔎", style=discord.ButtonStyle.success,
                       custom_id="lookup_panel_search")
    async def search_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(LookupModal())
        await _refresh_featured(interaction.message)

    @discord.ui.button(label="Surprise me", emoji="🎲", style=discord.ButtonStyle.secondary,
                       custom_id="lookup_panel_random")
    async def random_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await send_random(interaction)
        await _refresh_featured(interaction.message)


def panel_embed(guild: discord.Guild | None) -> discord.Embed:
    """Blocking (reads the catalog): call from a thread."""
    catalog = _catalog()
    featured = random_item()
    lines = [
        "Need an item's ID for an order or a drop? Look it up here.",
        "*Results are only visible to you.*",
        "",
        "🔎 **Look up an item** · type a name, get its ID",
        "🎨 **Colors & patterns** · every variation's ID too",
        "🎲 **Surprise me** · a random item and its ID",
        "",
        f"📦 **{len(catalog.items):,}** items · 📜 **{len(catalog.recipes):,}** DIY recipes",
        "💬 Or type `!lookup <item>` in chat.",
    ]
    embed = discord.Embed(title=f"{Config.EMOJI_SEARCH} Item ID Lookup", description="\n".join(lines), color=COLOR)
    if featured is not None:
        embed.add_field(name="✨ Featured item", value=f"```\n{item_id(featured)}  {item_label(featured)}\n```",
                        inline=False)
        embed.set_thumbnail(url=featured.image_url)
    elif guild and guild.icon:
        embed.set_thumbnail(url=guild.icon.url)
    return _footer(embed, "Chopaeng Camp™ • Powered by Chobot")


# ---------------------------------------------------------------- commands

class VariantsButton(discord.ui.View):
    """Under a public !lookup reply: anyone can open the item's variations privately."""

    def __init__(self, item: CatalogItem):
        super().__init__(timeout=900)
        self.item = item

    @discord.ui.button(label="Colors & patterns", emoji="🎨", style=discord.ButtonStyle.secondary)
    async def show(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message(embed=variants_embed(self.item), ephemeral=True)


class LookupCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def cog_load(self):
        self.bot.add_view(LookupPanelView())
        # The catalog is a 40 MB file: load it now, not on the first lookup
        asyncio.get_running_loop().run_in_executor(None, _catalog)

    @commands.hybrid_command(name="lookup", description="Find an item's ID by name")
    @app_commands.describe(item="Item name, e.g. cherry-blossom bonsai")
    async def lookup(self, ctx: commands.Context, *, item: str):
        query = item.strip()
        items, exact = await asyncio.to_thread(search, query, REPLY_RESULTS)
        if not items:
            await ctx.reply(embed=results_embed(query, items), mention_author=False)
            return
        if exact:   # the old bot's answer: one line
            top = items[0]
            view = VariantsButton(top) if top.category != "Recipes" and variant_rows(top) else None
            await ctx.reply(f"`{item_id(top)} {item_label(top)}`", view=view, mention_author=False)
            return
        await ctx.reply("No exact match. Closest:\n" + code_block([(item_id(i), item_label(i)) for i in items]),
                        mention_author=False)

    @lookup.autocomplete("item")
    async def lookup_autocomplete(self, interaction: discord.Interaction, current: str):
        if len(current.strip()) < 2:
            return []
        items, _ = await asyncio.to_thread(search, current, 25)
        return [app_commands.Choice(name=f"{item_label(i)} ({item_id(i)})"[:100], value=item_label(i)[:100])
                for i in items]

    @app_commands.command(name="lookuppanel", description="Post the Item ID Lookup panel in a channel")
    @app_commands.describe(channel="Where to post it (defaults to this channel)")
    async def lookuppanel(self, interaction: discord.Interaction, channel: discord.TextChannel | None = None):
        perms = getattr(interaction.user, "guild_permissions", None)
        if not perms or not (perms.manage_channels or perms.administrator):
            await interaction.response.send_message(
                "❌ You need **Manage Channels** or **Administrator** to post the lookup panel.", ephemeral=True)
            return
        target = channel or interaction.channel
        try:
            embed = await asyncio.to_thread(panel_embed, interaction.guild)
            await target.send(embed=embed, view=LookupPanelView())
        except discord.HTTPException as exc:
            logger.warning("[LOOKUP] Could not post the panel in %s: %s", target, exc)
            await interaction.response.send_message(
                f"❌ I couldn't post in {target.mention}. Check my permissions there.", ephemeral=True)
            return
        logger.info("[LOOKUP] Panel posted in #%s by %s", getattr(target, "name", target), interaction.user)
        await interaction.response.send_message(f"✅ Item ID Lookup panel posted in {target.mention}.", ephemeral=True)
