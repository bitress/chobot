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

import discord
from discord import app_commands
from discord.ext import commands

from utils.acnh_catalog import ACNHCatalog, CatalogItem, generate_full_item_hex

logger = logging.getLogger("Lookup")

PANEL_RESULTS = 10
REPLY_RESULTS = 5
COLOR = 0x5BC0BE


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
    return f"🔎 **{discord.utils.escape_markdown(query)}**\n" + code_block([(item_id(i), item_label(i)) for i in items])


def variants_text(item: CatalogItem) -> str:
    rows = variant_rows(item)
    text = f"🎨 **{item.name}** · {len(rows)} variations\n" + code_block(rows)
    return text if len(text) <= 1900 else text[:1890] + "\n…```"


# ---------------------------------------------------------------- panel UI

class LookupModal(discord.ui.Modal, title="Look up an item ID"):
    query = discord.ui.TextInput(label="Item name", placeholder="cherry-blossom bonsai", max_length=100)

    async def on_submit(self, interaction: discord.Interaction):
        items, _ = await asyncio.to_thread(search, self.query.value.strip(), PANEL_RESULTS)
        text = results_text(self.query.value.strip(), items)
        await interaction.response.send_message(text, view=LookupResultView(items, text), ephemeral=True)


class VariantSelect(discord.ui.Select):
    def __init__(self, items: list[CatalogItem]):
        self.items_by_key = {str(i): it for i, it in enumerate(items)}
        super().__init__(
            placeholder="🎨 Show the colors / patterns of…",
            options=[discord.SelectOption(label=it.name[:100], value=str(i),
                                          description=f"{len(variant_rows(it))} variations · base {item_id(it)}")
                     for i, it in enumerate(items)],
        )

    async def callback(self, interaction: discord.Interaction):
        view: LookupResultView = self.view
        item = self.items_by_key[self.values[0]]
        await interaction.response.edit_message(content=view.base_text + "\n" + variants_text(item), view=view)


class LookupResultView(discord.ui.View):
    """Under a private result: pick an item to list its variations, or search again."""

    def __init__(self, items: list[CatalogItem], base_text: str):
        super().__init__(timeout=900)
        self.base_text = base_text
        with_variants = [it for it in items if it.category != "Recipes" and variant_rows(it)][:25]
        if with_variants:
            self.add_item(VariantSelect(with_variants))

    @discord.ui.button(label="New search", emoji="🔎", style=discord.ButtonStyle.secondary, row=1)
    async def again(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(LookupModal())


class LookupPanelView(discord.ui.View):
    """The persistent panel: its button keeps working after restarts (stable custom_id)."""

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Look up an item", emoji="🔎", style=discord.ButtonStyle.primary,
                       custom_id="lookup_panel_search")
    async def search_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(LookupModal())


def panel_embed(guild: discord.Guild | None) -> discord.Embed:
    embed = discord.Embed(
        title="🔎 Item ID Lookup",
        description=(
            "Find an item's ID for orders and drops.\n\n"
            "**1.** Press **Look up an item** and type its name.\n"
            "**2.** Pick an item under the result to see every color and pattern's ID.\n\n"
            "Only you see the answer. You can also type `!lookup cherry-blossom bonsai` or use `/lookup`."
        ),
        color=COLOR,
    )
    embed.add_field(name="Example", value="```\n178E  cherry-blossom bonsai\n```", inline=False)
    if guild and guild.icon:
        embed.set_footer(text=guild.name, icon_url=guild.icon.url)
    return embed


# ---------------------------------------------------------------- commands

class VariantsButton(discord.ui.View):
    """Under a public !lookup reply: anyone can open the item's variations privately."""

    def __init__(self, item: CatalogItem):
        super().__init__(timeout=900)
        self.item = item

    @discord.ui.button(label="Colors / patterns", emoji="🎨", style=discord.ButtonStyle.secondary)
    async def show(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message(variants_text(self.item), ephemeral=True)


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
            await ctx.reply(results_text(query, items), mention_author=False)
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
            await target.send(embed=panel_embed(interaction.guild), view=LookupPanelView())
        except discord.HTTPException as exc:
            logger.warning("[LOOKUP] Could not post the panel in %s: %s", target, exc)
            await interaction.response.send_message(
                f"❌ I couldn't post in {target.mention}. Check my permissions there.", ephemeral=True)
            return
        logger.info("[LOOKUP] Panel posted in #%s by %s", getattr(target, "name", target), interaction.user)
        await interaction.response.send_message(f"✅ Item ID Lookup panel posted in {target.mention}.", ephemeral=True)
