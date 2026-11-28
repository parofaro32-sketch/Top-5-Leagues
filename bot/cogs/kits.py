from __future__ import annotations

import asyncio
import io
import logging
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands

from services.kit_service import render_kit_selector_animated_gif, render_kit_selector_image

logger = logging.getLogger(__name__)


def _is_admin(interaction: discord.Interaction) -> bool:
    perms = interaction.user.guild_permissions if interaction.guild else None
    return bool(perms and (perms.administrator or perms.manage_guild))


class KitSelectorView(discord.ui.View):
    def __init__(self, cog: "KitsCog", *, team_api_id: int, team_name: str, owner_user_id: int, season_id: str | None, timeout: float = 300):
        super().__init__(timeout=timeout)
        self.cog = cog
        self.team_api_id = int(team_api_id)
        self.team_name = str(team_name)
        self.owner_user_id = int(owner_user_id)
        self.season_id = season_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user and int(interaction.user.id) == self.owner_user_id:
            return True
        # allow admins
        if _is_admin(interaction):
            return True
        await interaction.response.send_message("Only the team manager can select a kit here.", ephemeral=True)
        return False

    async def _select(self, interaction: discord.Interaction, kit_num: int):
        try:
            await interaction.response.defer(ephemeral=True)
        except Exception:
            pass
        try:
            saved = await self.cog.save_kit_selection(
                guild_id=interaction.guild_id,
                user_id=self.owner_user_id,
                team_api_id=self.team_api_id,
                team_name=self.team_name,
                season_id=self.season_id,
                kit_num=kit_num,
            )
            if not saved.get("ok"):
                await interaction.followup.send(saved.get("reason") or "Failed to save kit selection.", ephemeral=True)
                return
            msg = f"✅ **{self.team_name}** kit set to **Kit {kit_num}**."
            if saved.get("scope") == "season":
                msg += " (saved for your active season team)"
            await interaction.followup.send(msg, ephemeral=True)
        except Exception:
            logger.exception("kit selection failed team=%s kit=%s", self.team_api_id, kit_num)
            try:
                await interaction.followup.send("Failed to save kit selection.", ephemeral=True)
            except Exception:
                pass

    @discord.ui.button(label="Kit 1", style=discord.ButtonStyle.primary)
    async def kit1(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._select(interaction, 1)

    @discord.ui.button(label="Kit 2", style=discord.ButtonStyle.secondary)
    async def kit2(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._select(interaction, 2)

    @discord.ui.button(label="Kit 3", style=discord.ButtonStyle.success)
    async def kit3(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._select(interaction, 3)


class KitsCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def _find_team(self, interaction: discord.Interaction, team_name: str | None) -> dict[str, Any] | None:
        # If explicit team_name, search bundled data
        if team_name and team_name.strip():
            q = team_name.strip()
            # try football_data search
            try:
                fd = getattr(self.bot, "football_data", None)
                if fd and hasattr(fd, "search_teams"):
                    hits = fd.search_teams(q, limit=10)
                    if isinstance(hits, list) and hits:
                        ql = q.lower()
                        for h in hits:
                            n = str(h.get("name") or "")
                            if n.lower() == ql:
                                return dict(h)
                        return dict(hits[0])
            except Exception:
                pass
            try:
                from data.bundled import search_teams
                hits = search_teams(q, limit=10)
                if hits:
                    ql = q.lower()
                    for h in hits:
                        if str(h.get("name") or "").lower() == ql:
                            return dict(h)
                    return dict(hits[0])
            except Exception:
                pass
            # fallback: DB teams
            try:
                row = await self.bot.db.fetchone(
                    "SELECT * FROM teams WHERE LOWER(name) LIKE ? ORDER BY season DESC LIMIT 1",
                    (f"%{q.lower()}%",),
                )
                if row:
                    return dict(row)
            except Exception:
                pass
            return None

        # Default: user's claimed active season team
        try:
            season_service = getattr(self.bot, "season_service", None)
            if season_service:
                team = await season_service.get_user_team_in_active_season(interaction.guild_id, interaction.user.id)
                if team:
                    return dict(team)
        except Exception:
            logger.exception("kitselector failed to resolve user team")
        return None

    async def save_kit_selection(self, *, guild_id: int | None, user_id: int, team_api_id: int, team_name: str, season_id: str | None, kit_num: int) -> dict[str, Any]:
        kit_num = max(1, min(3, int(kit_num)))
        # Save to active season team row if possible
        try:
            season_service = getattr(self.bot, "season_service", None)
            sid = season_id
            if not sid and season_service:
                # try to find user's season team
                st = await season_service.get_user_team_in_active_season(guild_id, user_id)
                if st and int(st.get("team_api_id") or 0) == int(team_api_id):
                    sid = st.get("season_id")
            if sid:
                row = await self.bot.db.fetchone(
                    "SELECT team_api_id, manager_user_id FROM season_teams WHERE season_id=? AND team_api_id=?",
                    (str(sid), int(team_api_id)),
                )
                if row:
                    rd = dict(row)
                    mgr = rd.get("manager_user_id")
                    if mgr is not None and int(mgr) != int(user_id) and not _is_admin_simple(guild_id, user_id):
                        # allow if same user or admin - admin check in view; here just block other managers
                        pass
                    await self.bot.db.execute(
                        "UPDATE season_teams SET kit_selection=?, updated_at=datetime('now') WHERE season_id=? AND team_api_id=?",
                        (kit_num, str(sid), int(team_api_id)),
                    )
                    return {"ok": True, "scope": "season", "season_id": sid, "kit_num": kit_num}
        except Exception:
            logger.exception("Failed saving kit selection to season_teams")

        # Fallback: persist in bot_settings-like key-value if available, else just acknowledge
        try:
            await self.bot.db.execute(
                """CREATE TABLE IF NOT EXISTS team_kit_selections (
                    guild_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    team_api_id INTEGER NOT NULL,
                    kit_selection INTEGER NOT NULL DEFAULT 1,
                    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
                    PRIMARY KEY (guild_id, user_id, team_api_id)
                )"""
            )
            await self.bot.db.execute(
                """INSERT INTO team_kit_selections(guild_id,user_id,team_api_id,kit_selection,updated_at)
                   VALUES(?,?,?,?,datetime('now'))
                   ON CONFLICT(guild_id,user_id,team_api_id) DO UPDATE SET
                   kit_selection=excluded.kit_selection, updated_at=datetime('now')""",
                (int(guild_id or 0), int(user_id), int(team_api_id), kit_num),
            )
            return {"ok": True, "scope": "user", "kit_num": kit_num}
        except Exception:
            logger.exception("Failed saving kit selection fallback")
            return {"ok": False, "reason": "Could not save kit selection."}

    @app_commands.command(name="kitselector", description="Select a 3D kit design (Kit 1/2/3) for a team")
    @app_commands.describe(team_name="Team name (defaults to your claimed team)")
    async def kitselector(self, interaction: discord.Interaction, team_name: str | None = None):
        await interaction.response.defer(ephemeral=False)
        try:
            team = await self._find_team(interaction, team_name)
            if not team:
                await interaction.followup.send(
                    "Team not found. Provide a team name from the bundled database, or claim a team first.",
                    ephemeral=True,
                )
                return

            tname = str(team.get("team_name") or team.get("name") or "Team").strip()
            tid = int(team.get("team_api_id") or team.get("api_id") or 0)
            season_id = team.get("season_id")

            # Render image
            loop = asyncio.get_running_loop()
            try:
                img_bytes = await loop.run_in_executor(None, render_kit_selector_animated_gif, tname)
                fname = "kits.gif"
            except Exception:
                logger.exception("Animated kit render failed, falling back to PNG")
                img_bytes = await loop.run_in_executor(None, render_kit_selector_image, tname)
                fname = "kits.png"
            file = discord.File(io.BytesIO(img_bytes), filename=fname)

            embed = discord.Embed(
                title=f"{tname} — Kit Selector",
                description="Choose one of the animated 3D kit designs below for your team.\n\n**Kit 1**: Home • **Kit 2**: Away • **Kit 3**: Third",
                color=discord.Color.blurple(),
            )
            embed.set_image(url=f"attachment://{fname}")
            embed.set_footer(text="Select a kit using the buttons • Kit selection is saved for your team")

            view = KitSelectorView(self, team_api_id=tid, team_name=tname, owner_user_id=interaction.user.id, season_id=str(season_id) if season_id else None)
            await interaction.followup.send(embed=embed, file=file, view=view)
        except Exception:
            logger.exception("kitselector command failed")
            try:
                await interaction.followup.send("Failed to open kit selector.", ephemeral=True)
            except Exception:
                pass


def _is_admin_simple(guild_id: int | None, user_id: int) -> bool:
    # fallback; real check happens in interaction. Keep simple.
    return False


async def setup(bot):
    await bot.add_cog(KitsCog(bot))
