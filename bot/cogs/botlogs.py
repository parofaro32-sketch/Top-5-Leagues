from __future__ import annotations

import logging
from collections import deque
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands

logger = logging.getLogger(__name__)


def _tail_lines(path: Path, max_lines: int) -> list[str]:
    try:
        with path.open("r", encoding="utf-8", errors="replace") as f:
            return list(deque(f, maxlen=max_lines))
    except FileNotFoundError:
        return []
    except Exception:
        logger.exception("Failed to read log file: %s", path)
        raise


class BotLogsCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @app_commands.command(name="botlogs", description="Admin: tail the bot.log file for debugging")
    @app_commands.describe(lines="Number of trailing lines to show (default 200, max 500)")
    @app_commands.default_permissions(administrator=True)
    async def botlogs(self, interaction: discord.Interaction, lines: app_commands.Range[int, 20, 500] = 200):
        await interaction.response.defer(ephemeral=True)
        try:
            perms = interaction.user.guild_permissions if interaction.guild else None
            if not (perms and (perms.administrator or perms.manage_guild)):
                await interaction.followup.send("Admin/Manage Server permission required.", ephemeral=True)
                return

            log_path = Path(__file__).resolve().parents[2] / "bot.log"
            rows = _tail_lines(log_path, int(lines))
            if not rows:
                await interaction.followup.send(f"No log lines found at `{log_path}`.", ephemeral=True)
                return

            text = "".join(rows)
            if len(text) > 3800:
                data = text.encode("utf-8", errors="replace")
                # Keep attachment reasonably sized
                if len(data) > 1_000_000:
                    data = data[-1_000_000:]
                    text = data.decode("utf-8", errors="replace")
                file = discord.File(fp=__import__("io").BytesIO(data), filename="bot.log.tail.txt")
                await interaction.followup.send(
                    content=f"Last {len(rows)} line(s) from `{log_path.name}`:",
                    file=file,
                    ephemeral=True,
                )
                return

            await interaction.followup.send(
                content=f"Last {len(rows)} line(s) from `{log_path.name}`:\n```log\n{text[-3800:]}\n```",
                ephemeral=True,
            )
        except Exception:
            logger.exception("botlogs command failed")
            try:
                await interaction.followup.send("Failed to read bot.log.", ephemeral=True)
            except Exception:
                pass


async def setup(bot):
    await bot.add_cog(BotLogsCog(bot))
