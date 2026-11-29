from __future__ import annotations

import logging
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands

from bot.ui.embeds import error_embed, info_embed, success_embed
from db.database import utc_now_iso
from services.youth_academy_service import ACADEMY_LEVELS, SCOUTING_REGIONS, TRAINING_FOCUSES, YouthAcademyService

logger = logging.getLogger(__name__)


class YouthGroup(app_commands.Group):
    def __init__(self, cog: "YouthAcademyCog"):
        super().__init__(name="academy", description="Youth Academy: scout, develop, and promote youth players")
        self.cog = cog

    async def _get_team_ctx(self, interaction: discord.Interaction):
        ss = self.cog.bot.season_service
        team = await ss.get_user_team_in_active_season(interaction.guild_id, interaction.user.id, league_key=None)
        if not team:
            return None, None, "No Claimed Team", "You don't manage a claimed team in an active season. Use `/claim` first."
        season = team.get("_season") or (await ss.get_season(str(team.get("season_id"))) if team.get("season_id") else None)
        if not season:
            return team, None, "No Season", "Your claimed team is not in an active season."
        return team, season, None, None

    @app_commands.command(name="view", description="View your youth academy overview and players")
    async def view(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        team, season, err_t, err_d = await self._get_team_ctx(interaction)
        if err_t:
            await interaction.followup.send(embed=error_embed(err_t, err_d or ""), ephemeral=True)
            return
        assert team and season
        season_id = str(season.get("id"))
        team_id = int(team.get("team_api_id"))
        svc = YouthAcademyService(self.cog.bot.db)
        # lazy development tick
        try:
            await svc.tick_development(season_id=season_id, team_api_id=team_id)
        except Exception:
            logger.exception("Youth dev tick failed on view")
        ac = await svc.get_academy(season_id, team_id)
        players = await svc.list_youth_players(season_id, team_id)
        level = int(ac.get("level") or 1)
        cap = int(ac.get("capacity") or ACADEMY_LEVELS.get(level, ACADEMY_LEVELS[1])["capacity"])
        lvl_label = ACADEMY_LEVELS.get(level, {}).get("label", "Basic")
        lines = [
            f"**Team:** {team.get('team_name')}",
            f"**Academy Level:** {level}/5 ({lvl_label})",
            f"**Capacity:** {len(players)}/{cap}",
            f"**Coaching:** {int(ac.get('coaching') or level)}/5 • **Scouting:** {int(ac.get('scouting_level') or level)}/5",
            f"**Training:** Automatic development ticks (no spam). Use `/academy setfocus` to guide growth.",
            "",
            "**Youth Players**",
        ]
        if not players:
            lines.append("No youth players yet. Use `/academy scout` to discover prospects.")
        else:
            for yp in players[:20]:
                pot_low = yp.get("revealed_potential_low")
                pot_high = yp.get("revealed_potential_high")
                stage = str(yp.get("scouting_stage") or "unscouted")
                if stage == "detailed" and yp.get("potential") is not None:
                    pot_txt = f"{float(yp.get('potential')):.0f}"
                elif pot_low is not None and pot_high is not None:
                    pot_txt = f"{float(pot_low):.0f}-{float(pot_high):.0f}"
                else:
                    pot_txt = "Hidden"
                alt = []
                try:
                    import json
                    alt = json.loads(yp.get("alt_positions") or "[]")
                except Exception:
                    alt = []
                alt_txt = f" (+{','.join(alt)})" if alt else ""
                prog = float(yp.get("development_progress") or 0)
                lines.append(
                    f"• **{yp.get('name')}** (ID `{yp.get('id')}`) — {yp.get('age')}yo {yp.get('position')}{alt_txt} | OVR {float(yp.get('overall') or 0):.1f} | POT {pot_txt} | {TRAINING_FOCUSES.get(str(yp.get('training_focus') or 'balanced'), 'Balanced')} | Dev {prog:.1f} | Scout: {stage}"
                )
            if len(players) > 20:
                lines.append(f"...and {len(players)-20} more.")
        lines.append("")
        next_cost = ACADEMY_LEVELS.get(min(5, level + 1), {}).get("upgrade_cost")
        if level < 5:
            lines.append(f"**Next Upgrade (Lv {level+1}):** {next_cost:,} transfer budget")
        else:
            lines.append("**Academy:** Max level reached.")
        embed = info_embed(f"Youth Academy — {team.get('team_name')}", "\n".join(lines)[:3900])
        await interaction.followup.send(embed=embed, ephemeral=True)

    @app_commands.command(name="scout", description="Scout a new youth prospect (costs transfer budget)")
    @app_commands.describe(region="Scouting region")
    @app_commands.choices(region=[
        app_commands.Choice(name=v["label"], value=k) for k, v in SCOUTING_REGIONS.items()
    ])
    async def scout(self, interaction: discord.Interaction, region: app_commands.Choice[str] | None = None):
        await interaction.response.defer(ephemeral=True)
        team, season, err_t, err_d = await self._get_team_ctx(interaction)
        if err_t:
            await interaction.followup.send(embed=error_embed(err_t, err_d or ""), ephemeral=True)
            return
        assert team and season
        svc = YouthAcademyService(self.cog.bot.db)
        try:
            await svc.tick_development(season_id=str(season["id"]), team_api_id=int(team["team_api_id"]))
        except Exception:
            pass
        res = await svc.scout_player(
            season_id=str(season["id"]),
            team_api_id=int(team["team_api_id"]),
            user_id=interaction.user.id,
            region=(region.value if region else "local"),
        )
        if not res.get("ok"):
            reason = res.get("reason")
            if reason == "academy_full":
                await interaction.followup.send(embed=error_embed("Academy Full", "Your academy is at capacity. Promote or release a player first, or upgrade the academy."), ephemeral=True)
            elif reason == "insufficient_funds":
                await interaction.followup.send(embed=error_embed("Insufficient Funds", f"Scouting costs {int(res.get('cost') or 0):,} but your transfer budget is {int(res.get('budget') or 0):,}."), ephemeral=True)
            else:
                await interaction.followup.send(embed=error_embed("Scout Failed", f"Could not scout a player ({reason})."), ephemeral=True)
            return
        yp = res.get("player") or {}
        pot_low = yp.get("revealed_potential_low"); pot_high = yp.get("revealed_potential_high")
        pot_txt = f"{float(pot_low):.0f}-{float(pot_high):.0f}" if pot_low is not None and pot_high is not None else "Hidden"
        lines = [
            f"**Discovered:** {yp.get('name')}",
            f"**Age:** {yp.get('age')} • **Nationality:** {yp.get('nationality')}",
            f"**Position:** {yp.get('position')}",
            f"**Overall:** {float(yp.get('overall') or 0):.1f}",
            f"**Potential (initial scouting):** {pot_txt}",
            f"**Training Focus:** {TRAINING_FOCUSES.get(str(yp.get('training_focus') or 'balanced'), 'Balanced')}",
            f"**Scouting Stage:** {yp.get('scouting_stage')}",
            f"**Cost:** {int(res.get('cost') or 0):,}",
            "",
            f"Use `/academy details player_id:{yp.get('id')}` for more, `/academy scoutdetails player_id:{yp.get('id')}` for detailed scouting.",
        ]
        await interaction.followup.send(embed=success_embed("Youth Scout Report", "\n".join(lines)[:3900]), ephemeral=True)

    @app_commands.command(name="scoutdetails", description="Run detailed scouting on an existing youth player")
    @app_commands.describe(player_id="Youth player ID from /academy view")
    async def scoutdetails(self, interaction: discord.Interaction, player_id: int):
        await interaction.response.defer(ephemeral=True)
        team, season, err_t, err_d = await self._get_team_ctx(interaction)
        if err_t:
            await interaction.followup.send(embed=error_embed(err_t, err_d or ""), ephemeral=True)
            return
        assert team and season
        svc = YouthAcademyService(self.cog.bot.db)
        res = await svc.scout_existing(
            season_id=str(season["id"]), team_api_id=int(team["team_api_id"]), user_id=interaction.user.id, youth_player_id=int(player_id)
        )
        if not res.get("ok"):
            reason = res.get("reason")
            if reason == "insufficient_funds":
                await interaction.followup.send(embed=error_embed("Insufficient Funds", f"Detailed scouting costs {int(res.get('cost') or 0):,} but your transfer budget is {int(res.get('budget') or 0):,}."), ephemeral=True)
            else:
                await interaction.followup.send(embed=error_embed("Scouting Failed", f"Could not scout that player ({reason})."), ephemeral=True)
            return
        yp = res.get("player") or {}
        if res.get("already_detailed"):
            await interaction.followup.send(embed=info_embed("Already Scouted", f"**{yp.get('name')}** already has detailed scouting. Potential: {float(yp.get('potential') or 0):.0f}."), ephemeral=True)
            return
        pot_low = yp.get("revealed_potential_low"); pot_high = yp.get("revealed_potential_high")
        pot_txt = f"{float(yp.get('potential')):.0f}" if str(yp.get('scouting_stage')) == 'detailed' else f"{float(pot_low):.0f}-{float(pot_high):.0f}"
        await interaction.followup.send(embed=success_embed("Detailed Scouting Report", f"**{yp.get('name')}**\nStage: **{yp.get('scouting_stage')}**\nPotential: **{pot_txt}**\nOVR: {float(yp.get('overall') or 0):.1f}\nCost: {int(res.get('cost') or 0):,}"), ephemeral=True)

    @app_commands.command(name="details", description="View a youth player profile")
    @app_commands.describe(player_id="Youth player ID from /academy view")
    async def details(self, interaction: discord.Interaction, player_id: int):
        await interaction.response.defer(ephemeral=True)
        team, season, err_t, err_d = await self._get_team_ctx(interaction)
        if err_t:
            await interaction.followup.send(embed=error_embed(err_t, err_d or ""), ephemeral=True)
            return
        assert team and season
        svc = YouthAcademyService(self.cog.bot.db)
        rows = await svc.list_youth_players(str(season["id"]), int(team["team_api_id"]), include_all=True)
        yp = next((p for p in rows if int(p.get("id") or 0) == int(player_id)), None)
        if not yp:
            await interaction.followup.send(embed=error_embed("Not Found", "Youth player not found in your academy."), ephemeral=True)
            return
        stage = str(yp.get("scouting_stage") or "unscouted")
        if stage == "detailed":
            pot_txt = f"{float(yp.get('potential') or 0):.0f}"
        elif yp.get("revealed_potential_low") is not None:
            pot_txt = f"{float(yp.get('revealed_potential_low')):.0f}-{float(yp.get('revealed_potential_high')):.0f}"
        else:
            pot_txt = "Hidden (scout to reveal)"
        alt = []
        try:
            import json
            alt = json.loads(yp.get("alt_positions") or "[]")
        except Exception:
            alt = []
        lines = [
            f"**{yp.get('name')}** (Youth ID `{yp.get('id')}` / Player API `{yp.get('player_api_id')}`)",
            f"**Status:** {yp.get('status')} • **Age:** {yp.get('age')} • **Nationality:** {yp.get('nationality')}",
            f"**Position:** {yp.get('position')}" + (f" • **Alt:** {', '.join(alt)}" if alt else ""),
            f"**Overall:** {float(yp.get('overall') or 0):.1f} • **Potential:** {pot_txt}",
            f"**Height:** {yp.get('height_cm') or 'N/A'} cm • **Foot:** {yp.get('preferred_foot') or 'N/A'}",
            f"**Training Focus:** {TRAINING_FOCUSES.get(str(yp.get('training_focus') or 'balanced'), 'Balanced')}",
            f"**Scouting Stage:** {stage}",
            f"**Development Progress:** {float(yp.get('development_progress') or 0):.2f}",
            f"**Youth Stats:** {int(yp.get('matches_played') or 0)} apps, {int(yp.get('goals') or 0)} goals, {int(yp.get('assists') or 0)} assists",
        ]
        await interaction.followup.send(embed=info_embed("Youth Player Profile", "\n".join(lines)[:3900]), ephemeral=True)

    @app_commands.command(name="setfocus", description="Set a youth player's training focus")
    @app_commands.describe(player_id="Youth player ID", focus="Training focus")
    @app_commands.choices(focus=[app_commands.Choice(name=v, value=k) for k, v in TRAINING_FOCUSES.items()])
    async def setfocus(self, interaction: discord.Interaction, player_id: int, focus: app_commands.Choice[str]):
        await interaction.response.defer(ephemeral=True)
        team, season, err_t, err_d = await self._get_team_ctx(interaction)
        if err_t:
            await interaction.followup.send(embed=error_embed(err_t, err_d or ""), ephemeral=True)
            return
        assert team and season
        svc = YouthAcademyService(self.cog.bot.db)
        res = await svc.set_training_focus(season_id=str(season["id"]), team_api_id=int(team["team_api_id"]), youth_player_id=int(player_id), focus=focus.value)
        if not res.get("ok"):
            await interaction.followup.send(embed=error_embed("Update Failed", f"Could not set training focus ({res.get('reason')})."), ephemeral=True)
            return
        yp = res.get("player") or {}
        await interaction.followup.send(embed=success_embed("Training Focus Updated", f"**{yp.get('name','Player')}** is now on **{TRAINING_FOCUSES.get(focus.value, focus.value)}** focus."), ephemeral=True)

    @app_commands.command(name="promote", description="Promote a youth player to your senior squad")
    @app_commands.describe(player_id="Youth player ID from /academy view")
    async def promote(self, interaction: discord.Interaction, player_id: int):
        await interaction.response.defer(ephemeral=True)
        team, season, err_t, err_d = await self._get_team_ctx(interaction)
        if err_t:
            await interaction.followup.send(embed=error_embed(err_t, err_d or ""), ephemeral=True)
            return
        assert team and season
        svc = YouthAcademyService(self.cog.bot.db)
        res = await svc.promote_player(
            season_id=str(season["id"]),
            team_api_id=int(team["team_api_id"]),
            season_year=int(season.get("season_year") or 2026),
            youth_player_id=int(player_id),
        )
        if not res.get("ok"):
            await interaction.followup.send(embed=error_embed("Promotion Failed", f"Could not promote player ({res.get('reason')})."), ephemeral=True)
            return
        yp = res.get("player") or {}
        msg = f"**{yp.get('name','Youth player')}** promoted to **{team.get('team_name')}** senior squad."
        if res.get("already_promoted"):
            msg += "\n(Player was already in the senior squad; academy record synced.)"
        await interaction.followup.send(embed=success_embed("Player Promoted", msg), ephemeral=True)

    @app_commands.command(name="release", description="Release a youth player from your academy")
    @app_commands.describe(player_id="Youth player ID from /academy view")
    async def release(self, interaction: discord.Interaction, player_id: int):
        await interaction.response.defer(ephemeral=True)
        team, season, err_t, err_d = await self._get_team_ctx(interaction)
        if err_t:
            await interaction.followup.send(embed=error_embed(err_t, err_d or ""), ephemeral=True)
            return
        assert team and season
        svc = YouthAcademyService(self.cog.bot.db)
        res = await svc.release_player(season_id=str(season["id"]), team_api_id=int(team["team_api_id"]), youth_player_id=int(player_id))
        if not res.get("ok"):
            await interaction.followup.send(embed=error_embed("Release Failed", f"Could not release player ({res.get('reason')})."), ephemeral=True)
            return
        yp = res.get("player") or {}
        await interaction.followup.send(embed=success_embed("Youth Player Released", f"**{yp.get('name','Player')}** has been released from the academy."), ephemeral=True)

    @app_commands.command(name="upgrade", description="Upgrade your academy facility (costs transfer budget)")
    async def upgrade(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        team, season, err_t, err_d = await self._get_team_ctx(interaction)
        if err_t:
            await interaction.followup.send(embed=error_embed(err_t, err_d or ""), ephemeral=True)
            return
        assert team and season
        svc = YouthAcademyService(self.cog.bot.db)
        res = await svc.upgrade_academy(season_id=str(season["id"]), team_api_id=int(team["team_api_id"]))
        if not res.get("ok"):
            reason = res.get("reason")
            if reason == "max_level":
                await interaction.followup.send(embed=info_embed("Max Level", "Your academy is already at level 5."), ephemeral=True)
            elif reason == "insufficient_funds":
                await interaction.followup.send(embed=error_embed("Insufficient Funds", f"Upgrade costs {int(res.get('cost') or 0):,} but your transfer budget is {int(res.get('budget') or 0):,}."), ephemeral=True)
            else:
                await interaction.followup.send(embed=error_embed("Upgrade Failed", f"Could not upgrade academy ({reason})."), ephemeral=True)
            return
        ac = res.get("academy") or {}
        await interaction.followup.send(embed=success_embed("Academy Upgraded", f"**{team.get('team_name')}** academy upgraded to **Level {ac.get('level')}/5**.\nCapacity: {ac.get('capacity')}\nCost: {int(res.get('cost') or 0):,}"), ephemeral=True)


class YouthAcademyCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.group = YouthGroup(self)
        try:
            self.bot.tree.add_command(self.group)
        except discord.app_commands.CommandAlreadyRegistered:
            try:
                self.bot.tree.remove_command(self.group.name, type=self.group.type)
            except Exception:
                pass
            self.bot.tree.add_command(self.group)

    async def cog_unload(self) -> None:
        try:
            self.bot.tree.remove_command(self.group.name, type=self.group.type)
        except Exception:
            pass


async def setup(bot):
    await bot.add_cog(YouthAcademyCog(bot))
