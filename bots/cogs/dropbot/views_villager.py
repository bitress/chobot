"""Villager injection UI: pickers, confirm views, Sanrio wizard and the guarded _start_injection."""

from __future__ import annotations

import asyncio
import contextlib
import discord
import logging
import re
from utils.acnh_catalog import ACNHCatalog

from .constants import PANEL_EMBED_COLOR, PANEL_EMBED_COLOR_WARN, PANEL_FOOTER_ICON, PANEL_FOOTER_TEXT, PLACEHOLDER_VILLAGERS, PLOT_MAX, PLOT_MIN, SANRIO_EMBED_COLOR, SANRIO_VILLAGERS, get_canonical_sanrio_name, is_sanrio_villager
from .db import _clear_sanrio_wizard_state, _load_sanrio_wizard_state, _save_sanrio_wizard_state
from .islands import _canonical_island, _island_url
from .parsing import _match_villagers, is_villager_list, parse_villager_list
from .status import _err_embed, build_villager_picker_embed
from .ui_base import _OwnedView, _adopt, _reply, _v2
from .actions import _fetch_residents, _injection_guard, _multi_injection_guard, _perform_injection, _perform_multi_injection

logger = logging.getLogger("DropBotCog")


async def _start_injection(
    interaction: discord.Interaction,
    island_name: str,
    villager: str,
    plot: int | None = None,
) -> None:
    """Unified entry point for all villager injections.
    
    Checks is_sanrio_villager first. If Sanrio, launches the hot-swap wizard
    (with `plot`, if given, preselected as its house; the user can still change it).
    Otherwise executes the regular injection.
    """
    if is_sanrio_villager(villager):
        canonical = get_canonical_sanrio_name(villager)
        saved = await asyncio.to_thread(_load_sanrio_wizard_state, interaction.user.id, island_name)
        step1_done = False
        placeholder = "Raymond"
        house = plot
        if saved and saved.get("target_villager", "").lower() == canonical.lower():
            step1_done = bool(saved.get("step1_done"))
            placeholder = saved.get("placeholder_villager") or "Raymond"
            house = saved.get("plot") or plot
        wizard = SanrioInjectionWizardView(
            island_name=island_name,
            user_id=interaction.user.id,
            target_villager=canonical,
            placeholder_villager=placeholder,
            step1_done=step1_done,
            plot=house,
        )
        if step1_done:
            wizard.last_status = "✈️ **Resumed Session (Step 2 Ready):** Pick up right where you left off!"
        embed = wizard.build_embed()
        if interaction.response.is_done():
            await interaction.edit_original_response(**_v2(interaction, content=None, embed=embed, view=_adopt(wizard, interaction), replace=True))
        elif interaction.type == discord.InteractionType.component:
            await interaction.response.edit_message(**_v2(interaction, content=None, embed=embed, view=_adopt(wizard, interaction), replace=True))
        else:
            await interaction.response.send_message(**_v2(interaction, embed=embed, view=_adopt(wizard, interaction)), ephemeral=True)
        await wizard.load_residents(interaction)
        return

    # Guardrails need a live lookup, which can outlast Discord's 3s response window, so acknowledge first.
    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=interaction.type != discord.InteractionType.component)

    canonical_island = _canonical_island(island_name) or island_name
    residents = await _fetch_residents(canonical_island)
    blocked, confirm = _injection_guard(canonical_island, villager, plot, residents)
    if blocked:
        await interaction.edit_original_response(**_v2(interaction, content=None, embed=blocked, view=None, replace=True))
        return
    if confirm:
        view = InjectionConfirmView(interaction.user.id, island_name, villager, plot, replacing=confirm[1])
        await interaction.edit_original_response(**_v2(interaction, content=None, embed=confirm[0], view=_adopt(view, interaction), replace=True))
        return

    embed, _ = await _perform_injection(interaction.user, island_name, villager, plot)
    await interaction.edit_original_response(**_v2(interaction, content=None, embed=embed, view=None, replace=True))


async def _resolve_villager_list(raw: str) -> tuple[list[tuple[str, int | None]], discord.Embed | None]:
    """
    Parse and resolve "Raymond 3, Marshal, Sherb 5" to catalog names.
    Returns (entries, None), or ([], error embed) when anything is unreadable, unknown or Sanrio.
    """
    entries, err = parse_villager_list(raw)
    if err or not entries:
        return [], _err_embed(err or "Enter at least one villager.")

    resolved: list[tuple[str, int | None]] = []
    unknown: list[str] = []
    sanrio: list[str] = []
    for name, p in entries:
        exact, candidates = await asyncio.to_thread(_match_villagers, name)
        if not exact:
            hint = f" (did you mean {', '.join(candidates[:3])}?)" if candidates else ""
            unknown.append(f"**{name[:40]}**{hint}")
        elif is_sanrio_villager(exact):
            sanrio.append(exact)
        else:
            resolved.append((exact, p))

    if unknown:
        return [], _err_embed(
            "I couldn't find these villagers:\n" + "\n".join(f"• {u}" for u in unknown),
            hint="Fix the spelling and try again. Nothing was injected.",
        )
    if sanrio:
        return [], _sanrio_in_batch_embed(sanrio)
    return resolved, None


def _sanrio_in_batch_embed(names: list[str]) -> discord.Embed:
    return _err_embed(
        f"{', '.join(f'**{v}**' for v in names)} need{'s' if len(names) == 1 else ''} the Sanrio hot-swap "
        "wizard and can't be part of a multi-villager injection.",
        hint="Remove them from the list and use the 🎀 Sanrio / Amiibo wizard for each one. Nothing was injected.",
    )


async def _start_multi_injection(
    interaction: discord.Interaction,
    island_name: str,
    entries: list[tuple[str, int | None]],
) -> None:
    """Guarded entry point for injecting several regular villagers at once."""
    # Residents lookup can outlast Discord's 3s window. Buttons/selects update their own message.
    if not interaction.response.is_done():
        if interaction.type == discord.InteractionType.component:
            await interaction.response.defer()
        else:
            await interaction.response.defer(ephemeral=True, thinking=True)

    canonical_island = _canonical_island(island_name) or island_name
    residents = await _fetch_residents(canonical_island)
    blocked, replacements = _multi_injection_guard(canonical_island, entries, residents)
    if blocked:
        await interaction.edit_original_response(**_v2(interaction, content=None, embed=blocked, view=None, replace=True))
        return
    if replacements:
        embed = discord.Embed(
            title="⚠️ Replace these residents?",
            description=(
                f"Some plots on **[{canonical_island}]({_island_url(canonical_island)})** are already taken. "
                "Injecting this list will replace:\n"
                + "\n".join(f"• Plot **{p}**: {old} → **{new}**" for new, p, old in replacements)
            ),
            color=PANEL_EMBED_COLOR_WARN,
        )
        embed.add_field(
            name="Full list",
            value="\n".join(f"{v}" + (f" (plot {p})" if p is not None else "") for v, p in entries)[:1024],
            inline=False,
        )
        embed.set_footer(text=PANEL_FOOTER_TEXT, icon_url=PANEL_FOOTER_ICON)
        view = MultiInjectionConfirmView(interaction.user.id, island_name, entries, len(replacements))
        await interaction.edit_original_response(**_v2(interaction, content=None, embed=embed, view=_adopt(view, interaction), replace=True))
        return

    embed, _ = await _perform_multi_injection(interaction.user, island_name, entries)
    await interaction.edit_original_response(**_v2(interaction, content=None, embed=embed, view=None, replace=True))


class CustomAmiiboModal(discord.ui.Modal, title="✏️ Custom Amiibo / Villager"):
    name_input = discord.ui.TextInput(
        label="Target Amiibo / Villager Name",
        placeholder="e.g. Chai, Chelsea, Cece, Viché, W. Link",
        min_length=2,
        max_length=40,
        required=True,
    )

    def __init__(self, wizard_view: "SanrioInjectionWizardView"):
        super().__init__()
        self.wizard_view = wizard_view

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw_name = self.name_input.value.strip()
        exact, _ = _match_villagers(raw_name)
        target = exact or raw_name.title()
        if is_sanrio_villager(target):
            target = get_canonical_sanrio_name(target)
        self.wizard_view.target_villager = target
        await self.wizard_view._persist()
        self.wizard_view._rebuild_items()
        await interaction.response.edit_message(**_v2(interaction, embed=self.wizard_view.build_embed(), view=self.wizard_view, replace=True))


class CustomPlaceholderModal(discord.ui.Modal, title="✏️ Custom Placeholder"):
    name_input = discord.ui.TextInput(
        label="Placeholder villager name",
        placeholder="e.g. Raymond, Marshal, Shino, Sasha",
        min_length=2,
        max_length=40,
        required=True,
    )

    def __init__(self, wizard_view: "SanrioInjectionWizardView"):
        super().__init__()
        self.wizard_view = wizard_view

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw_name = self.name_input.value.strip()
        exact, _ = _match_villagers(raw_name)
        self.wizard_view.placeholder_villager = exact or raw_name.title()
        await self.wizard_view._persist()
        self.wizard_view._rebuild_items()
        await interaction.response.edit_message(**_v2(interaction, embed=self.wizard_view.build_embed(), view=self.wizard_view, replace=True))


class InjectionConfirmView(_OwnedView):
    """Confirm an injection that would replace a known resident."""

    def __init__(self, user_id: int, island_name: str, villager: str, plot: int | None, replacing: str):
        super().__init__(user_id=user_id, timeout=90)
        self.island_name = island_name
        self.villager = villager
        self.plot = plot
        self.replacing = replacing

        confirm = discord.ui.Button(
            label=f"Replace {replacing}"[:80], emoji="⚡", style=discord.ButtonStyle.danger, row=0
        )
        confirm.callback = self._on_confirm  # type: ignore[assignment]
        self.add_item(confirm)
        cancel = discord.ui.Button(label="Cancel", style=discord.ButtonStyle.secondary, row=0)
        cancel.callback = self._on_cancel  # type: ignore[assignment]
        self.add_item(cancel)

    async def _on_confirm(self, interaction: discord.Interaction) -> None:
        self.stop()
        await interaction.response.defer()
        embed, ok = await _perform_injection(interaction.user, self.island_name, self.villager, self.plot)
        if ok:
            embed.add_field(name="Replaced", value=f"{self.replacing} → {self.villager}", inline=False)
        await interaction.edit_original_response(**_v2(interaction, content=None, embed=embed, view=None, replace=True))

    async def _on_cancel(self, interaction: discord.Interaction) -> None:
        self.stop()
        await interaction.response.edit_message(**_v2(interaction, content="Injection cancelled.", embed=None, view=None, replace=True))


class MultiInjectionConfirmView(_OwnedView):
    """Confirm a multi-villager injection that would replace known residents."""

    def __init__(self, user_id: int, island_name: str, entries: list[tuple[str, int | None]], replace_count: int):
        super().__init__(user_id=user_id, timeout=90)
        self.island_name = island_name
        self.entries = entries

        confirm = discord.ui.Button(
            label=f"Inject all ({replace_count} replaced)"[:80], emoji="⚡", style=discord.ButtonStyle.danger, row=0
        )
        confirm.callback = self._on_confirm  # type: ignore[assignment]
        self.add_item(confirm)
        cancel = discord.ui.Button(label="Cancel", style=discord.ButtonStyle.secondary, row=0)
        cancel.callback = self._on_cancel  # type: ignore[assignment]
        self.add_item(cancel)

    async def _on_confirm(self, interaction: discord.Interaction) -> None:
        self.stop()
        await interaction.response.defer()
        embed, _ = await _perform_multi_injection(interaction.user, self.island_name, self.entries)
        await interaction.edit_original_response(**_v2(interaction, content=None, embed=embed, view=None, replace=True))

    async def _on_cancel(self, interaction: discord.Interaction) -> None:
        self.stop()
        await interaction.response.edit_message(**_v2(interaction, content="Injection cancelled.", embed=None, view=None, replace=True))


class SanrioInjectionWizardView(_OwnedView):
    """
    Interactive 2-step live hot-swap wizard for Sanrio and Amiibo villagers.
    Progress is persisted to the DB so users can resume after flights.
    """

    def __init__(
        self,
        island_name: str,
        user_id: int,
        target_villager: str = "Chai",
        placeholder_villager: str = "Raymond",
        step1_done: bool = False,
        plot: int | None = None,
    ):
        super().__init__(user_id=user_id, timeout=900)  # 15 min — matches interaction token lifetime
        self.island_name = island_name
        self.target_villager = get_canonical_sanrio_name(target_villager) if is_sanrio_villager(target_villager) else target_villager.title()
        self.placeholder_villager = placeholder_villager.title()
        self.step1_done = step1_done
        self.step2_done = False
        self.presence_warned = False
        self.last_status: str | None = None
        # House number 1-10 that both the placeholder and the swap go into. Required before Step 1.
        self.plot: int | None = plot if plot is not None and PLOT_MIN <= plot <= PLOT_MAX else None
        # Who lives on the island (house numbers 1-10 when SysBot reports them); filled by load_residents().
        self.residents: list = []
        self._rebuild_items()

    def _house_text(self) -> str:
        return f"House {self.plot}" if self.plot is not None else "your chosen house"

    def _occupant(self, house: int) -> str | None:
        return next((r.name for r in self.residents if r.plot == house), None)

    def _lives_here(self, name: str) -> bool:
        key = re.sub(r"[^a-z0-9]", "", name.lower())
        return any(re.sub(r"[^a-z0-9]", "", r.name.lower()) == key for r in self.residents)

    async def _persist(self) -> None:
        await asyncio.to_thread(
            _save_sanrio_wizard_state,
            self.user_id,
            self.island_name,
            self.target_villager,
            self.placeholder_villager,
            self.step1_done,
            self.plot,
        )

    async def load_residents(self, interaction: discord.Interaction) -> None:
        """Fill in who lives in each house after the wizard is on screen (the lookup can outlast 3s)."""
        try:
            residents = await _fetch_residents(_canonical_island(self.island_name) or self.island_name)
        except Exception:
            return
        if not residents:
            return
        self.residents = residents
        # The placeholder can't be someone who already lives there (the island refuses a duplicate),
        # so swap a default like Raymond for the first preset who doesn't, until Step 1 is done.
        if not self.step1_done and self._lives_here(self.placeholder_villager):
            spare = next((name for name, _d, _e in PLACEHOLDER_VILLAGERS if not self._lives_here(name)), None)
            if spare:
                self.placeholder_villager = spare
                await self._persist()
        self._rebuild_items()
        with contextlib.suppress(Exception):
            await interaction.edit_original_response(**_v2(interaction, embed=self.build_embed(), view=self, replace=True))

    def _rebuild_items(self) -> None:
        self.clear_items()

        # Row 0: Target Sanrio / Amiibo Select
        target_opts: list[discord.SelectOption] = []
        in_presets = False
        for name, desc, emoji in SANRIO_VILLAGERS:
            is_def = (name.lower() == self.target_villager.lower())
            if is_def:
                in_presets = True
            target_opts.append(
                discord.SelectOption(
                    label=name,
                    description=desc[:100],
                    emoji=emoji,
                    value=name,
                    default=is_def,
                )
            )
        if not in_presets:
            target_opts.insert(
                0,
                discord.SelectOption(
                    label=self.target_villager[:100],
                    description="Custom target character"[:100],
                    emoji="✨",
                    value=self.target_villager[:100],
                    default=True,
                ),
            )
        target_opts.append(
            discord.SelectOption(
                label="Type Custom Amiibo Name…",
                description="Enter any custom amiibo character"[:100],
                emoji="✏️",
                value="custom",
            )
        )
        target_select = discord.ui.Select(
            placeholder=f"🎯 Target: {self.target_villager}",
            options=target_opts[:25],
            row=0,
            disabled=self.step2_done,
        )
        target_select.callback = self._on_target_select
        self.add_item(target_select)

        # Row 1: Placeholder Select
        ph_opts: list[discord.SelectOption] = []
        ph_in_presets = False
        for name, desc, emoji in PLACEHOLDER_VILLAGERS:
            is_def = (name.lower() == self.placeholder_villager.lower())
            if is_def:
                ph_in_presets = True
            if self._lives_here(name) and not self.step1_done:
                desc = f"Already lives on {self.island_name}, pick someone else"
            ph_opts.append(
                discord.SelectOption(
                    label=name,
                    description=desc[:100],
                    emoji=emoji,
                    value=name,
                    default=is_def,
                )
            )
        if not ph_in_presets:
            ph_opts.insert(
                0,
                discord.SelectOption(
                    label=self.placeholder_villager[:100],
                    description="Custom placeholder"[:100],
                    emoji="🐱",
                    value=self.placeholder_villager[:100],
                    default=True,
                ),
            )
        ph_opts.append(
            discord.SelectOption(
                label="Type Custom Placeholder…",
                description="Enter any villager to hold the house"[:100],
                emoji="✏️",
                value="custom",
            )
        )
        placeholder_select = discord.ui.Select(
            placeholder=f"📦 Placeholder: {self.placeholder_villager}",
            options=ph_opts[:25],
            row=1,
            disabled=self.step1_done or self.step2_done,
        )
        placeholder_select.callback = self._on_placeholder_select
        self.add_item(placeholder_select)

        # Row 2: House select (required; locked once the placeholder is in, so the swap lands in the same house)
        known = bool(self.residents) and all(r.plot is not None for r in self.residents)
        house_opts: list[discord.SelectOption] = []
        for house in range(PLOT_MIN, PLOT_MAX + 1):
            occupant = self._occupant(house)
            if occupant:
                desc = f"{occupant} lives here. Step 1 replaces them."
            elif known:
                desc = "Free"
            elif self.residents:
                desc = "Who lives here isn't reported"
            else:
                desc = "The placeholder replaces whoever lives here"
            house_opts.append(discord.SelectOption(
                label=f"House {house}",
                description=desc[:100],
                emoji="🏠",
                value=str(house),
                default=(house == self.plot),
            ))
        house_select = discord.ui.Select(
            placeholder=f"🏠 {self._house_text()}" if self.plot is not None else "🏠 Choose the house to use (required)",
            options=house_opts,
            row=2,
            disabled=self.step1_done or self.step2_done,
        )
        house_select.callback = self._on_house_select
        self.add_item(house_select)

        # Row 3: Step 1 and Step 2 Action Buttons
        step1_label = (
            f"1️⃣ Inject {self.placeholder_villager} ({self._house_text()})"
            if self.plot is not None
            else "1️⃣ Choose a house first"
        )[:80]
        step1_btn = discord.ui.Button(
            label=step1_label,
            style=discord.ButtonStyle.primary if not self.step1_done else discord.ButtonStyle.secondary,
            disabled=self.step1_done or self.step2_done or self.plot is None,
            row=3,
        )
        step1_btn.callback = self._on_step1
        self.add_item(step1_btn)

        step2_label = f"2️⃣ Inject {self.target_villager} (Live on Island)"[:80]
        step2_btn = discord.ui.Button(
            label=step2_label,
            style=discord.ButtonStyle.success if self.step1_done else discord.ButtonStyle.secondary,
            disabled=(not self.step1_done) or self.step2_done or self.plot is None,
            row=3,
        )
        step2_btn.callback = self._on_step2
        self.add_item(step2_btn)

        if not self.step1_done and not self.step2_done:
            skip_btn = discord.ui.Button(
                label="I already did Step 1",
                emoji="⏭️",
                style=discord.ButtonStyle.secondary,
                row=3,
                disabled=self.plot is None,
            )
            skip_btn.callback = self._on_skip_step1
            self.add_item(skip_btn)
        elif self.step1_done and not self.step2_done and getattr(self, "presence_warned", False):
            force_btn = discord.ui.Button(
                label="⚠️ Confirm On Island, Inject",
                style=discord.ButtonStyle.danger,
                row=3,
            )
            force_btn.callback = self._on_force_step2
            self.add_item(force_btn)

        # Row 4: Navigation Buttons
        back_btn = discord.ui.Button(
            label="Regular Villagers",
            emoji="🔙",
            style=discord.ButtonStyle.secondary,
            row=4,
        )
        back_btn.callback = self._on_back
        self.add_item(back_btn)

        close_btn = discord.ui.Button(
            label="Close",
            emoji="✖",
            style=discord.ButtonStyle.secondary,
            row=4,
        )
        close_btn.callback = self._on_close
        self.add_item(close_btn)

    def build_embed(self) -> discord.Embed:
        if not self.step1_done and not self.step2_done:
            s1, s2, s3, s4 = "👉", "⬜", "⬜", "⬜"
        elif self.step1_done and not self.step2_done:
            s1, s2, s3, s4 = "✅", "👉", "⬜", "⬜"
        else:
            s1, s2, s3, s4 = "✅", "✅", "✅", "👉"

        house = self._house_text()
        tracker = (
            f"{s1} **1.** Inject {self.placeholder_villager} → {house}\n"
            f"{s2} **2.** Fly to {self.island_name}\n"
            f"{s3} **3.** Inject {self.target_villager} (live)\n"
            f"{s4} **4.** Talk to the resident of {house}"
        )

        embed = discord.Embed(
            title=f"🎀 Sanrio & Amiibo Injection Wizard — {self.island_name}",
            description=(
                f"{tracker}\n\n"
                f"⚠️ **Important:** Don't leave {house} empty or move the placeholder out before Step 2."
            ),
            color=SANRIO_EMBED_COLOR,
        )

        if self.plot is None and not self.step2_done:
            curr = (
                f"Pick the house to use from the **🏠 menu**. **{self.placeholder_villager}** moves in there first, "
                f"then gets swapped for **{self.target_villager}**."
            )
        elif not self.step1_done and not self.step2_done:
            curr = f"Click **1️⃣ Inject {self.placeholder_villager}** before boarding your flight."
        elif self.step1_done and not self.step2_done:
            curr = f"Fly to **[{self.island_name}]({_island_url(self.island_name)})** now! Once you land, click **2️⃣ Inject {self.target_villager}**."
        else:
            curr = f"🎉 **VILLAGER INJECTED!** Walk into {house} on the island, talk to the resident inside, and invite them to move in!"

        embed.add_field(name="📌 Current Step", value=curr, inline=False)

        occupant = self._occupant(self.plot) if self.plot is not None else None
        if occupant and not self.step1_done:
            embed.add_field(
                name="⚠️ Replaces a resident",
                value=f"**{occupant}** lives in {house} now. Step 1 replaces them with the placeholder.",
                inline=False,
            )

        if self.last_status:
            embed.add_field(name="📢 Latest Update", value=self.last_status[:1024], inline=False)

        embed.set_footer(text=PANEL_FOOTER_TEXT, icon_url=PANEL_FOOTER_ICON)
        return embed

    async def _on_skip_step1(self, interaction: discord.Interaction) -> None:
        self.step1_done = True
        self.last_status = "⏭️ Marked Step 1 as done. Click **2️⃣ Inject** once you land on the island!"
        await self._persist()
        self._rebuild_items()
        await interaction.response.edit_message(**_v2(interaction, embed=self.build_embed(), view=self, replace=True))

    async def _on_target_select(self, interaction: discord.Interaction) -> None:
        vals = (interaction.data or {}).get("values", [])
        val = vals[0] if vals else ""
        if not val:
            return
        if val == "custom":
            await interaction.response.send_modal(CustomAmiiboModal(self))
            return
        self.target_villager = val
        await self._persist()
        self._rebuild_items()
        await interaction.response.edit_message(**_v2(interaction, embed=self.build_embed(), view=self, replace=True))

    async def _on_house_select(self, interaction: discord.Interaction) -> None:
        vals = (interaction.data or {}).get("values", [])
        if not vals or not str(vals[0]).isdigit():
            return
        house = int(vals[0])
        if not PLOT_MIN <= house <= PLOT_MAX or self.step1_done:
            return
        self.plot = house
        await self._persist()
        self._rebuild_items()
        await interaction.response.edit_message(**_v2(interaction, embed=self.build_embed(), view=self, replace=True))

    async def _on_placeholder_select(self, interaction: discord.Interaction) -> None:
        vals = (interaction.data or {}).get("values", [])
        val = vals[0] if vals else ""
        if not val:
            return
        if val == "custom":
            await interaction.response.send_modal(CustomPlaceholderModal(self))
            return
        self.placeholder_villager = val
        await self._persist()
        self._rebuild_items()
        await interaction.response.edit_message(**_v2(interaction, embed=self.build_embed(), view=self, replace=True))

    async def _needs_house(self, interaction: discord.Interaction) -> bool:
        if self.plot is not None:
            return False
        self.last_status = "🏠 Choose which house to use first."
        self._rebuild_items()
        await interaction.response.edit_message(**_v2(interaction, embed=self.build_embed(), view=self, replace=True))
        return True

    async def _on_step1(self, interaction: discord.Interaction) -> None:
        if await self._needs_house(interaction):
            return
        if self._lives_here(self.placeholder_villager):
            self.last_status = (
                f"⚠️ **{self.placeholder_villager}** already lives on {self.island_name}, so they can't be the placeholder. "
                "Pick someone else from the 📦 menu."
            )
            self._rebuild_items()
            await interaction.response.edit_message(**_v2(interaction, embed=self.build_embed(), view=self, replace=True))
            return
        await interaction.response.defer()
        embed_res, ok = await _perform_injection(
            interaction.user,
            self.island_name,
            self.placeholder_villager,
            plot=self.plot,
            cooldown_key="sanrio1",
        )
        if ok:
            self.step1_done = True
            await self._persist()
            self.last_status = (
                f"✅ **Placeholder Injected!** `{self.placeholder_villager}` is queued in {self._house_text()}.\n"
                f"🛫 **Take flight to [{self.island_name}]({_island_url(self.island_name)}) now!**\n"
                f"Once you land on the island, click **Step 2** below."
            )
        else:
            reason = embed_res.description or "Bot did not respond"
            self.last_status = f"⚠️ **Step 1 Error:** {reason}"

        self._rebuild_items()
        await interaction.edit_original_response(**_v2(interaction, embed=self.build_embed(), view=self, replace=True))

    async def _on_step2(self, interaction: discord.Interaction) -> None:
        if await self._needs_house(interaction):
            return
        await interaction.response.defer()
        from utils.island_presence import verify_user_on_island_async

        is_admin = False
        guild_perms = getattr(interaction.user, "guild_permissions", None)
        if guild_perms and getattr(guild_perms, "administrator", None) is True:
            is_admin = True

        is_present, _, _ = await verify_user_on_island_async(
            self.island_name, user=interaction.user, allow_admin_bypass=True
        )
        if not is_present and not is_admin and not getattr(self, "presence_warned", False):
            self.presence_warned = True
            self.last_status = (
                f"✈️ **Not detected on {self.island_name} yet!**\n"
                f"Please fly into **{self.island_name}** and step outside the airport gates before running Step 2.\n"
                f"*If you are already outside the airport gates, click **⚠️ Confirm On Island, Inject**.*"
            )
            self._rebuild_items()
            await interaction.edit_original_response(**_v2(interaction, embed=self.build_embed(), view=self, replace=True))
            return

        embed_res, ok = await _perform_injection(
            interaction.user,
            self.island_name,
            self.target_villager,
            plot=self.plot,
            cooldown_key="sanrio2",
            allow_unadoptable=True,
        )
        if ok:
            self.step2_done = True
            await asyncio.to_thread(_clear_sanrio_wizard_state, self.user_id, self.island_name)
            self.last_status = (
                f"🎉 **VILLAGER INJECTED!**\n\n"
                f"🏠 **Go to {self._house_text()} now!**\n"
                f"• Enter {self._house_text()} on the island.\n"
                f"• Talk to the resident inside *(they will visually look like `{self.placeholder_villager}`)*.\n"
                f"• Invite them to move to your island! 🎀"
            )
        else:
            reason = embed_res.description or "Bot did not respond"
            self.last_status = f"⚠️ **Step 2 Error:** {reason}"

        self._rebuild_items()
        await interaction.edit_original_response(**_v2(interaction, embed=self.build_embed(), view=self, replace=True))

    async def _on_force_step2(self, interaction: discord.Interaction) -> None:
        if await self._needs_house(interaction):
            return
        await interaction.response.defer()
        embed_res, ok = await _perform_injection(
            interaction.user,
            self.island_name,
            self.target_villager,
            plot=self.plot,
            cooldown_key="sanrio2",
            allow_unadoptable=True,
        )
        if ok:
            self.step2_done = True
            await asyncio.to_thread(_clear_sanrio_wizard_state, self.user_id, self.island_name)
            self.last_status = (
                f"🎉 **VILLAGER INJECTED!**\n\n"
                f"🏠 **Go to {self._house_text()} now!**\n"
                f"• Enter {self._house_text()} on the island.\n"
                f"• Talk to the resident inside *(they will visually look like `{self.placeholder_villager}`)*.\n"
                f"• Invite them to move to your island! 🎀"
            )
        else:
            reason = embed_res.description or "Bot did not respond"
            self.last_status = f"⚠️ **Step 2 Error:** {reason}"

        self._rebuild_items()
        await interaction.edit_original_response(**_v2(interaction, embed=self.build_embed(), view=self, replace=True))

    async def _on_back(self, interaction: discord.Interaction) -> None:
        picker = InteractiveVillagerPickerView(self.island_name, self.user_id)
        embed = build_villager_picker_embed(self.island_name)
        await interaction.response.edit_message(**_v2(interaction, embed=embed, view=_adopt(picker, interaction), replace=True))

    async def _on_close(self, interaction: discord.Interaction) -> None:
        await interaction.response.edit_message(**_v2(interaction, content="Sanrio Wizard closed.", embed=None, view=None, replace=True))
        self.stop()


class InjectVillagerModal(discord.ui.Modal, title="🐱 Inject Villager(s)"):
    villager_input = discord.ui.TextInput(
        label="Villager name, or several separated by commas",
        style=discord.TextStyle.paragraph,
        placeholder="Raymond\nor several, each with an optional plot: Raymond 3, Marshal, Sherb 5",
        min_length=2,
        max_length=400,
        required=True,
    )
    plot_input = discord.ui.TextInput(
        label=f"Plot ({PLOT_MIN}–{PLOT_MAX}, optional, single villager only)",
        style=discord.TextStyle.short,
        placeholder="Leave blank for the next available plot",
        min_length=0,
        max_length=2,
        required=False,
    )

    def __init__(self, island_name: str):
        super().__init__()
        self.island_name = island_name

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        raw_name = self.villager_input.value.strip()
        raw_plot = self.plot_input.value.strip()

        if is_villager_list(raw_name):
            if raw_plot:
                await interaction.followup.send(
                    embed=_err_embed(
                        "The plot box only works for a single villager.",
                        hint="Put the plot after each name instead, for example `Raymond 3, Marshal 5`.",
                    ),
                    ephemeral=True,
                )
                return
            resolved, error = await _resolve_villager_list(raw_name)
            if error:
                await interaction.followup.send(embed=error, ephemeral=True)
                return
            await _start_multi_injection(interaction, self.island_name, resolved)
            return

        plot: int | None = None
        if raw_plot:
            if not re.fullmatch(r"[0-9]{1,2}", raw_plot) or not PLOT_MIN <= int(raw_plot) <= PLOT_MAX:
                await interaction.followup.send(
                    f"❌ Plot must be a number from {PLOT_MIN} to {PLOT_MAX}.", ephemeral=True
                )
                return
            plot = int(raw_plot)

        exact, candidates = await asyncio.to_thread(_match_villagers, raw_name)

        if exact:
            await _start_injection(interaction, self.island_name, exact, plot)
            return

        if not candidates:
            await interaction.followup.send(
                f"❌ I couldn't find a villager called **{raw_name[:64]}**. Check the spelling and try again.",
                ephemeral=True,
            )
            return

        view = VillagerChoiceView(interaction.user.id, self.island_name, candidates, plot)
        prompt = discord.Embed(
            title="Did you mean…?",
            description=(
                f"I couldn't find **{raw_name[:64]}** exactly.\n"
                + (
                    f"Did you mean **{candidates[0]}**?"
                    if len(candidates) == 1
                    else "Pick the villager you meant from the list."
                )
            ),
            color=PANEL_EMBED_COLOR_WARN,
        )
        prompt.set_footer(text=PANEL_FOOTER_TEXT, icon_url=PANEL_FOOTER_ICON)
        await interaction.followup.send(**_v2(interaction, embed=prompt, view=_adopt(view, interaction)), ephemeral=True)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        logger.error("[DropBot] InjectVillagerModal error: %s", error, exc_info=error)
        await _reply(interaction, "❌ Something went wrong. Please try again.")


# ─── Ephemeral views ───────────────────────────────────────────────────────────

class VillagerChoiceView(_OwnedView):
    """Confirm (one candidate) or pick (several candidates) before injecting a villager."""

    def __init__(self, user_id: int, island_name: str, candidates: list[str], plot: int | None):
        super().__init__(user_id=user_id, timeout=90)
        self.island_name = island_name
        self.candidates = candidates
        self.plot = plot

        if len(candidates) == 1:
            confirm = discord.ui.Button(
                label=f"Yes, inject {candidates[0]}"[:80], style=discord.ButtonStyle.success, row=0
            )
            confirm.callback = self._on_confirm  # type: ignore[assignment]
            self.add_item(confirm)
        else:
            select = discord.ui.Select(
                placeholder="Choose a villager…",
                options=[discord.SelectOption(label=c[:100], value=c[:100]) for c in candidates[:25]],
                row=0,
            )
            select.callback = self._make_select_callback(select)  # type: ignore[assignment]
            self.add_item(select)

        cancel = discord.ui.Button(label="Cancel", style=discord.ButtonStyle.secondary, row=1)
        cancel.callback = self._on_cancel  # type: ignore[assignment]
        self.add_item(cancel)

    async def _run(self, interaction: discord.Interaction, villager: str) -> None:
        self.stop()
        await _start_injection(interaction, self.island_name, villager, self.plot)

    async def _on_confirm(self, interaction: discord.Interaction) -> None:
        await self._run(interaction, self.candidates[0])

    def _make_select_callback(self, select: discord.ui.Select):
        async def callback(interaction: discord.Interaction) -> None:
            await self._run(interaction, select.values[0])

        return callback

    async def _on_cancel(self, interaction: discord.Interaction) -> None:
        await interaction.response.edit_message(**_v2(interaction, content="Cancelled.", embed=None, view=None, replace=True))
        self.stop()


class VillagerPlotPickView(_OwnedView):
    """Pick plot (1–10 or next available) and confirm villager injection."""

    def __init__(self, user_id: int, island_name: str, villager_name: str):
        super().__init__(user_id=user_id, timeout=90)
        self.island_name = island_name
        self.villager_name = villager_name
        self.selected_plot: int | None = None

        plot_options = [
            discord.SelectOption(
                label="Next Available Plot (Default)",
                description="Automatically uses the next available house plot",
                value="none",
                default=True,
            )
        ] + [
            discord.SelectOption(
                label=f"Plot #{p}",
                description=f"House plot slot #{p}",
                value=str(p),
            )
            for p in range(PLOT_MIN, PLOT_MAX + 1)
        ]

        plot_select = discord.ui.Select(
            placeholder="Select house plot (optional)…",
            options=plot_options[:25],
            row=0,
        )
        plot_select.callback = self._on_plot_select
        self.add_item(plot_select)

        inject_btn = discord.ui.Button(
            label=f"Inject {villager_name}"[:80],
            emoji="⚡",
            style=discord.ButtonStyle.success,
            row=1,
        )
        inject_btn.callback = self._on_inject
        self.add_item(inject_btn)

        cancel_btn = discord.ui.Button(
            label="Cancel",
            emoji="✖",
            style=discord.ButtonStyle.secondary,
            row=1,
        )
        cancel_btn.callback = self._on_cancel
        self.add_item(cancel_btn)

    async def _on_plot_select(self, interaction: discord.Interaction) -> None:
        vals = (interaction.data or {}).get("values", ["none"])
        val = vals[0] if vals else "none"
        if val != "none" and val.isdigit():
            self.selected_plot = int(val)
        else:
            self.selected_plot = None
        if not interaction.response.is_done():
            await interaction.response.defer()

    async def _on_inject(self, interaction: discord.Interaction) -> None:
        self.stop()
        await _start_injection(
            interaction, self.island_name, self.villager_name, self.selected_plot
        )

    async def _on_cancel(self, interaction: discord.Interaction) -> None:
        await interaction.response.edit_message(**_v2(interaction, content="Injection cancelled.", embed=None, view=None, replace=True))
        self.stop()


class MultiVillagerPickView(_OwnedView):
    """Confirm several villagers picked from the panel dropdown; plots are filled automatically."""

    def __init__(self, user_id: int, island_name: str, villagers: list[str]):
        super().__init__(user_id=user_id, timeout=90)
        self.island_name = island_name
        self.villagers = villagers

        inject_btn = discord.ui.Button(
            label=f"Inject all {len(villagers)}", emoji="⚡", style=discord.ButtonStyle.success, row=0
        )
        inject_btn.callback = self._on_inject  # type: ignore[assignment]
        self.add_item(inject_btn)
        back_btn = discord.ui.Button(label="Back", emoji="↩", style=discord.ButtonStyle.secondary, row=0)
        back_btn.callback = self._on_back  # type: ignore[assignment]
        self.add_item(back_btn)
        cancel_btn = discord.ui.Button(label="Cancel", emoji="✖", style=discord.ButtonStyle.secondary, row=0)
        cancel_btn.callback = self._on_cancel  # type: ignore[assignment]
        self.add_item(cancel_btn)

    def build_embed(self) -> discord.Embed:
        embed = discord.Embed(
            title=f"🐱 Inject {len(self.villagers)} villagers",
            description=(
                f"These villagers will be injected into **[{self.island_name}]({_island_url(self.island_name)})**, "
                "each into the next available plot:\n"
                + "\n".join(f"• **{v}**" for v in self.villagers)
                + "\n\nTo choose plots, use **✏️ Type Any Name** with `Raymond 3, Marshal 5`."
            ),
            color=PANEL_EMBED_COLOR,
        )
        embed.set_footer(text=PANEL_FOOTER_TEXT, icon_url=PANEL_FOOTER_ICON)
        return embed

    async def _on_inject(self, interaction: discord.Interaction) -> None:
        self.stop()
        await _start_multi_injection(interaction, self.island_name, [(v, None) for v in self.villagers])

    async def _on_back(self, interaction: discord.Interaction) -> None:
        self.stop()
        view = InteractiveVillagerPickerView(island_name=self.island_name, user_id=self.user_id)
        await interaction.response.edit_message(**_v2(interaction, embed=build_villager_picker_embed(self.island_name), view=_adopt(view, interaction), replace=True))

    async def _on_cancel(self, interaction: discord.Interaction) -> None:
        self.stop()
        await interaction.response.edit_message(**_v2(interaction, content="Injection cancelled.", embed=None, view=None, replace=True))


class VillagerSearchModal(discord.ui.Modal, title="🔍 Search Villager"):
    search_query = discord.ui.TextInput(
        label="Villager Name or Keyword",
        placeholder="e.g. Raymond, Marshal, Cat, Rabbit, Peppy",
        required=True,
        max_length=60,
    )

    def __init__(self, island_name: str):
        super().__init__()
        self.island_name = island_name

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        raw_name = self.search_query.value.strip()

        exact, candidates = await asyncio.to_thread(_match_villagers, raw_name, 15)
        if exact:
            await _start_injection(interaction, self.island_name, exact)
            return

        if not candidates:
            await interaction.followup.send(
                embed=_err_embed(f"I couldn't find any villager matching **{raw_name[:50]}**. Check the spelling and try again."),
                ephemeral=True,
            )
            return

        view = VillagerChoiceView(interaction.user.id, self.island_name, candidates, None)
        prompt = discord.Embed(
            title="🔍 Villager Search Results",
            description=(
                f"Matching villagers for **{raw_name[:50]}**:\n"
                "Pick the villager you want to inject from the list below."
            ),
            color=PANEL_EMBED_COLOR,
        )
        prompt.set_footer(text=PANEL_FOOTER_TEXT, icon_url=PANEL_FOOTER_ICON)
        await interaction.followup.send(**_v2(interaction, embed=prompt, view=_adopt(view, interaction)), ephemeral=True)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        logger.error("[DropBot] VillagerSearchModal error: %s", error, exc_info=error)
        await _reply(interaction, "❌ Something went wrong searching villagers.")


class InteractiveVillagerPickerView(_OwnedView):
    """Interactive villager selection: top villagers dropdown, live search, manual text."""

    def __init__(self, island_name: str, user_id: int):
        super().__init__(user_id=user_id, timeout=180)
        self.island_name = island_name

        catalog = ACNHCatalog.get_instance()
        popular_villagers = catalog.get_popular_villagers()
        if not popular_villagers:
            from utils.acnh_catalog import POPULAR_VILLAGERS
            v_options = [
                discord.SelectOption(
                    label=name[:100],
                    description=desc[:100],
                    emoji=emoji_char,
                    value=name[:100],
                )
                for name, desc, emoji_char in POPULAR_VILLAGERS
            ]
        else:
            v_options = [
                discord.SelectOption(
                    label=v.name[:100],
                    description=(f"{v.personality} • {v.species}" if v.personality and v.species else v.species or "Villager")[:100],
                    emoji=v.emoji,
                    value=v.name[:100],
                )
                for v in popular_villagers
            ]
        v_options = v_options[:25]
        if v_options:
            v_select = discord.ui.Select(
                placeholder="🐱 Choose one or more popular villagers to inject…",
                options=v_options,
                min_values=1,
                max_values=min(len(v_options), PLOT_MAX - PLOT_MIN + 1),
                row=0,
            )
            v_select.callback = self._on_villager_select
            self.add_item(v_select)

        search_btn = discord.ui.Button(label="Search Villager", emoji="🔍", style=discord.ButtonStyle.primary, row=1)
        search_btn.callback = self._on_search_villager
        self.add_item(search_btn)

        sanrio_btn = discord.ui.Button(label="Sanrio / Amiibo", emoji="🎀", style=discord.ButtonStyle.success, row=1)
        sanrio_btn.callback = self._on_sanrio_wizard
        self.add_item(sanrio_btn)

        type_btn = discord.ui.Button(label="Type Any Name", emoji="✏️", style=discord.ButtonStyle.secondary, row=1)
        type_btn.callback = self._on_type_modal
        self.add_item(type_btn)

        close_btn = discord.ui.Button(label="Close", emoji="✖", style=discord.ButtonStyle.secondary, row=1)
        close_btn.callback = self._on_close
        self.add_item(close_btn)

    async def _on_villager_select(self, interaction: discord.Interaction) -> None:
        vals = (interaction.data or {}).get("values", [])
        if len(vals) > 1:
            await self._on_multi_select(interaction, vals)
            return
        selected_name = vals[0] if vals else ""
        if not selected_name:
            return
        if is_sanrio_villager(selected_name):
            await _start_injection(interaction, self.island_name, selected_name)
            return

        view = VillagerPlotPickView(
            user_id=self.user_id,
            island_name=self.island_name,
            villager_name=selected_name,
        )
        embed = discord.Embed(
            title=f"🐱 Inject {selected_name}",
            description=(
                f"Choose where to inject **{selected_name}** into **[{self.island_name}]({_island_url(self.island_name)})**.\n\n"
                f"• Click **⚡ Inject {selected_name}** for quick injection\n"
                f"• Or choose a specific plot ({PLOT_MIN}–{PLOT_MAX}) from the dropdown."
            ),
            color=PANEL_EMBED_COLOR,
        )
        embed.set_footer(text=PANEL_FOOTER_TEXT, icon_url=PANEL_FOOTER_ICON)
        await interaction.response.edit_message(**_v2(interaction, embed=embed, view=_adopt(view, interaction), replace=True))

    async def _on_multi_select(self, interaction: discord.Interaction, names: list[str]) -> None:
        sanrio = [n for n in names if is_sanrio_villager(n)]
        if sanrio:
            await interaction.response.send_message(embed=_sanrio_in_batch_embed(sanrio), ephemeral=True)
            return
        view = MultiVillagerPickView(user_id=self.user_id, island_name=self.island_name, villagers=names)
        await interaction.response.edit_message(**_v2(interaction, embed=view.build_embed(), view=_adopt(view, interaction), replace=True))

    async def _on_sanrio_wizard(self, interaction: discord.Interaction) -> None:
        saved = await asyncio.to_thread(_load_sanrio_wizard_state, self.user_id, self.island_name)
        resumed = bool(saved and saved.get("step1_done"))
        wizard = SanrioInjectionWizardView(
            island_name=(saved or {}).get("island_name") or self.island_name,
            user_id=self.user_id,
            target_villager=(saved or {}).get("target_villager") or "Chai",
            placeholder_villager=(saved or {}).get("placeholder_villager") or "Raymond",
            step1_done=resumed,
            plot=(saved or {}).get("plot"),
        )
        if resumed:
            wizard.last_status = "✈️ **Resumed (Step 2 ready):** pick up where you left off."
        await interaction.response.edit_message(**_v2(interaction, embed=wizard.build_embed(), view=wizard, replace=True))
        await wizard.load_residents(interaction)

    async def _on_search_villager(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(VillagerSearchModal(island_name=self.island_name))

    async def _on_type_modal(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(InjectVillagerModal(island_name=self.island_name))

    async def _on_close(self, interaction: discord.Interaction) -> None:
        await interaction.response.edit_message(**_v2(interaction, content="Menu closed.", embed=None, view=None, replace=True))
        self.stop()
