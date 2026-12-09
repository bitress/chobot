from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bots.discord_command_bot import DiscordCommandCog


@pytest.mark.parametrize("name", ["gold", "golds", "goldnugget", "nuggets"])
@pytest.mark.asyncio
async def test_gold_preset_uses_gold_nugget_item_code(name):
    ctx = SimpleNamespace(interaction=None, reply=AsyncMock())

    await DiscordCommandCog.preset_command.callback(None, ctx, name)

    expected_order = "!order " + " ".join(["09C9"] * 40)
    assert expected_order in ctx.reply.await_args.args[0]
