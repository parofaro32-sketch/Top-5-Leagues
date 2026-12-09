from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands

from bot.ui.embeds import error_embed, info_embed, success_embed
from services.youth_academy_service import ACADEMY_LEVELS, SCOUTING_REGIONS, TRAINING_FOCUSES, YouthAcademyService

logger = logging.getLogger(__name__)


class YouthGroup(app_commands.Group):
    def __init__(self, cog: "YouthAcademyCog"):
        super().__init__(name="academy", description="Youth Academy: scout, develop, and promote youth players")
        self.cog = cog
        # Attach autocompletes for player_name params
        for cmd_name in ("details", "scoutdetails", "setfocus", "promote", "release"):
            cmd = getattr(self, cmd_name, None)
            if cmd is not None and hasattr(cmd, "autocomplete"):
                try:
                    cmd.autocomplete("player_name")(self._youth_player_name_autocomplete)
                except Exception:
                    pass

    async def _safe_defer(self, interaction: discord.Interaction) -> bool:
        try:
            if not interaction.response.is_done():
                await interaction.response.defer(ephemeral=True)
            return True
        except Exception:
            logger.exception("Academy defer failed")
            try:
                if not interaction.response.is_done():
                    await interaction.response.send_message("Working...", ephemeral=True)
                    return True
            except Exception:
                return False

    async def _safe_followup(self, interaction: discord.Interaction, *, embed: discord.Embed | None = None, content: str | None = None) -> None:
        try:
            if interaction.response.is_done():
                await interaction.followup.send(content=content, embed=embed, ephemeral=True)
            else:
                await interaction.response.send_message(content=content, embed=embed, ephemeral=True)
        except Exception:
            logger.exception("Academy followup failed")

    async def _run_with_timeout(self, coro, *, timeout: float = 12.0, label: str = "operation"):
        try:
            return await asyncio.wait_for(coro, timeout=timeout)
        except asyncio.TimeoutError:
            logger.warning("Academy %s timed out after %.1fs", label, timeout)
            return {"__timeout__": True, "label": label}
        except Exception as e:
            logger.exception("Academy %s failed", label)
            return {"__error__": str(e), "label": label}

    async def _get_team_ctx(self, interaction: discord.Interaction):
        ss = self.cog.bot.season_service
        team = await ss.get_user_team_in_active_season(interaction.guild_id, interaction.user.id, league_key=None)
        if not team:
            return None, None, "No Claimed Team", "You don't manage a claimed team in an active season. Use `/claim` first."
        season = team.get("_season") or (await ss.get_season(str(team.get("season_id"))) if team.get("season_id") else None)
        if not season:
            return team, None, "No Season", "Your claimed team is not in an active season."
        return team, season, None, None

    async def _youth_player_name_autocomplete(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        try:
            team, season, err_t, _ = await self._get_team_ctx(interaction)
            if err_t or not team or not season:
                return []
            svc = YouthAcademyService(self.cog.bot.db)
            rows = await svc.list_youth_players(str(season["id"]), int(team["team_api_id"]), include_all=True)
            cur = " ".join(str(current or "").strip().lower().split())
            out: list[app_commands.Choice[str]] = []
            seen: set[str] = set()
            for yp in rows:
                name = " ".join(str(yp.get("name") or "").strip().split())
                if not name:
                    continue
                key = name.lower()
                if key in seen:
                    continue
                if cur and cur not in key:
                    continue
                seen.add(key)
                label = f"{name} ({str(yp.get('position') or '?').upper()}, {int(float(yp.get('overall') or 0))} OVR)"
                if len(label) > 100:
                    label = label[:97] + "..."
                out.append(app_commands.Choice(name=label, value=name))
                if len(out) >= 25:
                    break
            return out
        except Exception:
            return []

    def _resolve_youth_player(self, players: list[dict[str, Any]], player_name: str) -> tuple[dict[str, Any] | None, str | None]:
        q = " ".join(str(player_name or "").strip().split())
        if not q:
            return None, "Player name is required."
        ql = q.lower()
        exact = [p for p in players if str(p.get("name") or "").strip().lower() == ql]
        if len(exact) == 1:
            return exact[0], None
        partial = [p for p in players if ql in str(p.get("name") or "").strip().lower()]
        if len(partial) == 1:
            return partial[0], None
        if len(partial) > 1 or len(exact) > 1:
            names = [str(p.get("name") or "?") for p in (exact or partial)[:8]]
            return None, "Multiple youth players matched. Be more specific: " + ", ".join(names)
        return None, f"No youth player found matching `{q}` in your academy."

    def _pot_text(self, yp: dict[str, Any]) -> str:
        stage = str(yp.get("scouting_stage") or "unscouted")
        if stage == "detailed" and yp.get("potential") is not None:
            return f"{float(yp.get('potential')):.0f}"
        pot_low = yp.get("revealed_potential_low")
        pot_high = yp.get("revealed_potential_high")
        if pot_low is not None and pot_high is not None:
            return f"{float(pot_low):.0f}-{float(pot_high):.0f}"
        return "Hidden"

    def _alt_text(self, yp: dict[str, Any]) -> str:
        alt = []
        try:
            alt = json.loads(yp.get("alt_positions") or "[]")
        except Exception:
            alt = []
        return f" (+{','.join(str(x) for x in alt)})" if alt else ""

    @app_commands.command(name="view", description="View your youth academy overview and players")
    async def view(self, interaction: discord.Interaction):
        await self._safe_defer(interaction)
        try:
            ctx_res = await self._run_with_timeout(self._get_team_ctx(interaction), timeout=8.0, label="get_team_ctx")
            if isinstance(ctx_res, dict) and ctx_res.get("__timeout__"):
                await self._safe_followup(interaction, embed=error_embed("Taking Too Long", "Could not load your team/season context in time. Please try again."))
                return
            team, season, err_t, err_d = ctx_res  # type: ignore[misc]
            if err_t:
                await self._safe_followup(interaction, embed=error_embed(err_t, err_d or ""))
                return
            assert team and season
            season_id = str(season.get("id"))
            team_id = int(team.get("team_api_id"))
            svc = YouthAcademyService(self.cog.bot.db)

            await self._run_with_timeout(svc.tick_development(season_id=season_id, team_api_id=team_id), timeout=8.0, label="tick_development")

            ac = await self._run_with_timeout(svc.get_academy(season_id, team_id), timeout=8.0, label="get_academy")
            players = await self._run_with_timeout(svc.list_youth_players(season_id, team_id), timeout=8.0, label="list_youth_players")
            if isinstance(ac, dict) and ac.get("__timeout__"):
                await self._safe_followup(interaction, embed=error_embed("Slow Response", "Academy data is taking too long to load. Please try again."))
                return
            if isinstance(players, dict) and players.get("__timeout__"):
                await self._safe_followup(interaction, embed=error_embed("Slow Response", "Youth players are taking too long to load. Please try again."))
                return
            if not isinstance(ac, dict):
                ac = {}
            if not isinstance(players, list):
                players = []

            dedup = []
            seen_ids = set()
            seen_names = set()
            for yp in players:
                pid = int(yp.get("player_api_id") or 0)
                nm = " ".join(str(yp.get("name") or "").strip().split())
                key = nm.lower()
                if pid in seen_ids or not nm or key in seen_names:
                    continue
                seen_ids.add(pid)
                seen_names.add(key)
                dedup.append(yp)
            players = dedup

            level = int(ac.get("level") or 1)
            cap = int(ac.get("capacity") or ACADEMY_LEVELS.get(level, ACADEMY_LEVELS[1])["capacity"])
            lvl_label = ACADEMY_LEVELS.get(level, {}).get("label", "Basic")
            lines = [
                f"**Team:** {team.get('team_name')}",
                f"**Academy Level:** {level}/5 ({lvl_label})",
                f"**Capacity:** {len(players)}/{cap}",
                f"**Coaching:** {int(ac.get('coaching') or level)}/5 • **Scouting:** {int(ac.get('scouting_level') or level)}/5",
                f"**Training:** Automatic development ticks. Use `/academy setfocus` with a player name.",
                "",
                "**Youth Players**",
            ]
            if not players:
                lines.append("No youth players yet. Use `/academy scout` to discover prospects.")
            else:
                for yp in players[:20]:
                    prog = float(yp.get("development_progress") or 0)
                    lines.append(
                        f"• **{str(yp.get('name') or 'Unknown').strip()}** — {yp.get('age')}yo {yp.get('position')}{self._alt_text(yp)} | OVR {float(yp.get('overall') or 0):.1f} | POT {self._pot_text(yp)} | {TRAINING_FOCUSES.get(str(yp.get('training_focus') or 'balanced'), 'Balanced')} | Dev {prog:.1f} | Scout {str(yp.get('scouting_stage') or 'unscouted')}"
                    )
                if len(players) > 20:
                    lines.append(f"...and {len(players)-20} more.")
            lines.append("")
            if level < 5:
                next_cost = ACADEMY_LEVELS.get(min(5, level + 1), {}).get("upgrade_cost")
                lines.append(f"**Next Upgrade (Lv {level+1}):** {next_cost:,} transfer budget")
            else:
                lines.append("**Academy:** Max level reached.")
            embed = info_embed(f"Youth Academy — {team.get('team_name')}", "\n".join(lines)[:3900])
            await self._safe_followup(interaction, embed=embed)
        except Exception:
            logger.exception("academy view failed")
            await self._safe_followup(interaction, embed=error_embed("Error", "Could not load youth academy. Please try again."))

    @app_commands.command(name="scout", description="Scout a new youth prospect (costs transfer budget)")
    @app_commands.describe(region="Scouting region")
    @app_commands.choices(region=[app_commands.Choice(name=v["label"], value=k) for k, v in SCOUTING_REGIONS.items()])
    async def scout(self, interaction: discord.Interaction, region: app_commands.Choice[str] | None = None):
        await self._safe_defer(interaction)
        try:
            ctx_res = await self._run_with_timeout(self._get_team_ctx(interaction), timeout=8.0, label="get_team_ctx")
            if isinstance(ctx_res, dict) and ctx_res.get("__timeout__"):
                await self._safe_followup(interaction, embed=error_embed("Taking Too Long", "Could not load your team/season context in time. Please try again."))
                return
            team, season, err_t, err_d = ctx_res  # type: ignore[misc]
            if err_t:
                await self._safe_followup(interaction, embed=error_embed(err_t, err_d or ""))
                return
            assert team and season
            svc = YouthAcademyService(self.cog.bot.db)

            try:
                await self._run_with_timeout(svc.tick_development(season_id=str(season["id"]), team_api_id=int(team["team_api_id"])), timeout=6.0, label="tick_development")
            except Exception:
                logger.warning("academy tick_development failed (non-fatal) team=%s", team.get("team_api_id"))

            res = await self._run_with_timeout(
                svc.scout_player(
                    season_id=str(season["id"]),
                    team_api_id=int(team["team_api_id"]),
                    user_id=interaction.user.id,
                    region=(region.value if region else "local"),
                ),
                timeout=12.0,
                label="scout_player",
            )
            if isinstance(res, dict) and res.get("__timeout__"):
                await self._safe_followup(interaction, embed=error_embed("Taking Too Long", "Scouting is taking too long right now. Please try again in a moment."))
                return
            if not isinstance(res, dict):
                await self._safe_followup(interaction, embed=error_embed("Scout Failed", "Unexpected scouting result. Please try again."))
                return

            if not res.get("ok"):
                reason = res.get("reason")
                if reason == "academy_full":
                    await self._safe_followup(interaction, embed=error_embed("Academy Full", "Your academy is at capacity. Promote or release a player first, or upgrade the academy."))
                elif reason == "insufficient_funds":
                    await self._safe_followup(interaction, embed=error_embed("Insufficient Funds", f"Scouting costs {int(res.get('cost') or 0):,} but your transfer budget is {int(res.get('budget') or 0):,}."))
                elif reason == "season_team_not_found":
                    await self._safe_followup(interaction, embed=error_embed("Season Team Not Found", "Your team is not registered in this season."))
                else:
                    await self._safe_followup(interaction, embed=error_embed("Scout Failed", f"Could not scout a player ({reason})."))
                return

            yp = res.get("player") or {}
            pot_txt = self._pot_text(yp)
            lines = [
                f"**Discovered:** {str(yp.get('name') or 'Unknown').strip()}",
                f"**Age:** {yp.get('age')} • **Nationality:** {yp.get('nationality')}",
                f"**Position:** {yp.get('position')}{self._alt_text(yp)}",
                f"**Overall:** {float(yp.get('overall') or 0):.1f}",
                f"**Potential (initial scouting):** {pot_txt}",
                f"**Training Focus:** {TRAINING_FOCUSES.get(str(yp.get('training_focus') or 'balanced'), 'Balanced')}",
                f"**Scouting Stage:** {yp.get('scouting_stage')}",
                f"**Cost:** {int(res.get('cost') or 0):,}",
                "",
                f"Use `/academy details player_name:{str(yp.get('name') or '').strip()}` or `/academy scoutdetails player_name:{str(yp.get('name') or '').strip()}`.",
            ]
            await self._safe_followup(interaction, embed=success_embed("Youth Scout Report", "\n".join(lines)[:3900]))
        except Exception:
            logger.exception("academy scout failed")
            await self._safe_followup(interaction, embed=error_embed("Scout Failed", "Scouting failed unexpectedly. Please try again."))

    @app_commands.command(name="scoutdetails", description="Run detailed scouting on an existing youth player")
    @app_commands.describe(player_name="Youth player name in your academy")
    async def scoutdetails(self, interaction: discord.Interaction, player_name: str):
        await self._safe_defer(interaction)
        try:
            ctx_res = await self._run_with_timeout(self._get_team_ctx(interaction), timeout=8.0, label="get_team_ctx")
            if isinstance(ctx_res, dict) and ctx_res.get("__timeout__"):
                await self._safe_followup(interaction, embed=error_embed("Taking Too Long", "Could not load your team/season context in time. Please try again."))
                return
            team, season, err_t, err_d = ctx_res  # type: ignore[misc]
            if err_t:
                await self._safe_followup(interaction, embed=error_embed(err_t, err_d or ""))
                return
            assert team and season
            svc = YouthAcademyService(self.cog.bot.db)
            players = await self._run_with_timeout(svc.list_youth_players(str(season["id"]), int(team["team_api_id"]), include_all=True), timeout=8.0, label="list_youth_players")
            if isinstance(players, dict) and players.get("__timeout__"):
                await self._safe_followup(interaction, embed=error_embed("Taking Too Long", "Could not load your academy players in time. Please try again."))
                return
            yp, err = self._resolve_youth_player(players if isinstance(players, list) else [], player_name)
            if err:
                await self._safe_followup(interaction, embed=error_embed("Player Not Found", err))
                return
            assert yp
            res = await self._run_with_timeout(
                svc.scout_existing(season_id=str(season["id"]), team_api_id=int(team["team_api_id"]), user_id=interaction.user.id, youth_player_id=int(yp.get("id") or 0)),
                timeout=12.0,
                label="scout_existing",
            )
            if isinstance(res, dict) and res.get("__timeout__"):
                await self._safe_followup(interaction, embed=error_embed("Taking Too Long", "Detailed scouting is taking too long. Please try again."))
                return
            if not isinstance(res, dict) or not res.get("ok"):
                reason = (res or {}).get("reason")
                if reason == "insufficient_funds":
                    await self._safe_followup(interaction, embed=error_embed("Insufficient Funds", f"Detailed scouting costs {int((res or {}).get('cost') or 0):,} but your transfer budget is {int((res or {}).get('budget') or 0):,}."))
                else:
                    await self._safe_followup(interaction, embed=error_embed("Scouting Failed", f"Could not scout that player ({reason})."))
                return
            yp2 = res.get("player") or yp
            if res.get("already_detailed"):
                await self._safe_followup(interaction, embed=info_embed("Already Scouted", f"**{yp2.get('name')}** already has detailed scouting. Potential: {float(yp2.get('potential') or 0):.0f}."))
                return
            await self._safe_followup(interaction, embed=success_embed("Detailed Scouting Report", f"**{yp2.get('name')}**\nStage: **{yp2.get('scouting_stage')}**\nPotential: **{self._pot_text(yp2)}**\nOVR: {float(yp2.get('overall') or 0):.1f}\nCost: {int(res.get('cost') or 0):,}"))
        except Exception:
            logger.exception("academy scoutdetails failed")
            await self._safe_followup(interaction, embed=error_embed("Scouting Failed", "Detailed scouting failed unexpectedly. Please try again."))

    @app_commands.command(name="details", description="View a youth player profile")
    @app_commands.describe(player_name="Youth player name in your academy")
    async def details(self, interaction: discord.Interaction, player_name: str):
        await self._safe_defer(interaction)
        try:
            ctx_res = await self._run_with_timeout(self._get_team_ctx(interaction), timeout=8.0, label="get_team_ctx")
            if isinstance(ctx_res, dict) and ctx_res.get("__timeout__"):
                await self._safe_followup(interaction, embed=error_embed("Taking Too Long", "Could not load your team/season context in time. Please try again."))
                return
            team, season, err_t, err_d = ctx_res  # type: ignore[misc]
            if err_t:
                await self._safe_followup(interaction, embed=error_embed(err_t, err_d or ""))
                return
            assert team and season
            svc = YouthAcademyService(self.cog.bot.db)
            rows = await self._run_with_timeout(svc.list_youth_players(str(season["id"]), int(team["team_api_id"]), include_all=True), timeout=8.0, label="list_youth_players")
            if isinstance(rows, dict) and rows.get("__timeout__"):
                await self._safe_followup(interaction, embed=error_embed("Taking Too Long", "Could not load youth player details in time. Please try again."))
                return
            yp, err = self._resolve_youth_player(rows if isinstance(rows, list) else [], player_name)
            if err:
                await self._safe_followup(interaction, embed=error_embed("Not Found", err))
                return
            assert yp
            lines = [
                f"**{str(yp.get('name') or 'Unknown').strip()}**",
                f"**Status:** {yp.get('status')} • **Age:** {yp.get('age')} • **Nationality:** {yp.get('nationality')}",
                f"**Position:** {yp.get('position')}{self._alt_text(yp)}",
                f"**Overall:** {float(yp.get('overall') or 0):.1f} • **Potential:** {self._pot_text(yp)}",
                f"**Height:** {yp.get('height_cm') or 'N/A'} cm • **Foot:** {yp.get('preferred_foot') or 'N/A'}",
                f"**Training Focus:** {TRAINING_FOCUSES.get(str(yp.get('training_focus') or 'balanced'), 'Balanced')}",
                f"**Scouting Stage:** {str(yp.get('scouting_stage') or 'unscouted')}",
                f"**Development Progress:** {float(yp.get('development_progress') or 0):.2f}",
                f"**Youth Stats:** {int(yp.get('matches_played') or 0)} apps, {int(yp.get('goals') or 0)} goals, {int(yp.get('assists') or 0)} assists",
            ]
            await self._safe_followup(interaction, embed=info_embed("Youth Player Profile", "\n".join(lines)[:3900]))
        except Exception:
            logger.exception("academy details failed")
            await self._safe_followup(interaction, embed=error_embed("Error", "Could not load that youth player. Please try again."))

    @app_commands.command(name="setfocus", description="Set a youth player's training focus")
    @app_commands.describe(player_name="Youth player name in your academy", focus="Training focus")
    @app_commands.choices(focus=[app_commands.Choice(name=v, value=k) for k, v in TRAINING_FOCUSES.items()])
    async def setfocus(self, interaction: discord.Interaction, player_name: str, focus: app_commands.Choice[str]):
        await self._safe_defer(interaction)
        try:
            ctx_res = await self._run_with_timeout(self._get_team_ctx(interaction), timeout=8.0, label="get_team_ctx")
            if isinstance(ctx_res, dict) and ctx_res.get("__timeout__"):
                await self._safe_followup(interaction, embed=error_embed("Taking Too Long", "Could not load your team/season context in time. Please try again."))
                return
            team, season, err_t, err_d = ctx_res  # type: ignore[misc]
            if err_t:
                await self._safe_followup(interaction, embed=error_embed(err_t, err_d or ""))
                return
            assert team and season
            svc = YouthAcademyService(self.cog.bot.db)
            players = await self._run_with_timeout(svc.list_youth_players(str(season["id"]), int(team["team_api_id"]), include_all=True), timeout=8.0, label="list_youth_players")
            if isinstance(players, dict) and players.get("__timeout__"):
                await self._safe_followup(interaction, embed=error_embed("Taking Too Long", "Could not load academy players in time. Please try again."))
                return
            yp, err = self._resolve_youth_player(players if isinstance(players, list) else [], player_name)
            if err:
                await self._safe_followup(interaction, embed=error_embed("Not Found", err))
                return
            assert yp
            res = await self._run_with_timeout(
                svc.set_training_focus(season_id=str(season["id"]), team_api_id=int(team["team_api_id"]), youth_player_id=int(yp.get("id") or 0), focus=focus.value),
                timeout=8.0,
                label="set_training_focus",
            )
            if isinstance(res, dict) and res.get("__timeout__"):
                await self._safe_followup(interaction, embed=error_embed("Taking Too Long", "Updating training focus took too long. Please try again."))
                return
            if not isinstance(res, dict) or not res.get("ok"):
                await self._safe_followup(interaction, embed=error_embed("Update Failed", f"Could not set training focus ({(res or {}).get('reason')})."))
                return
            yp2 = res.get("player") or yp
            await self._safe_followup(interaction, embed=success_embed("Training Focus Updated", f"**{yp2.get('name','Player')}** is now on **{TRAINING_FOCUSES.get(focus.value, focus.value)}** focus."))
        except Exception:
            logger.exception("academy setfocus failed")
            await self._safe_followup(interaction, embed=error_embed("Error", "Could not update training focus. Please try again."))

    @app_commands.command(name="promote", description="Promote a youth player to your senior squad")
    @app_commands.describe(player_name="Youth player name in your academy")
    async def promote(self, interaction: discord.Interaction, player_name: str):
        await self._safe_defer(interaction)
        try:
            ctx_res = await self._run_with_timeout(self._get_team_ctx(interaction), timeout=8.0, label="get_team_ctx")
            if isinstance(ctx_res, dict) and ctx_res.get("__timeout__"):
                await self._safe_followup(interaction, embed=error_embed("Taking Too Long", "Could not load your team/season context in time. Please try again."))
                return
            team, season, err_t, err_d = ctx_res  # type: ignore[misc]
            if err_t:
                await self._safe_followup(interaction, embed=error_embed(err_t, err_d or ""))
                return
            assert team and season
            svc = YouthAcademyService(self.cog.bot.db)
            players = await self._run_with_timeout(svc.list_youth_players(str(season["id"]), int(team["team_api_id"]), include_all=True), timeout=8.0, label="list_youth_players")
            if isinstance(players, dict) and players.get("__timeout__"):
                await self._safe_followup(interaction, embed=error_embed("Taking Too Long", "Could not load academy players in time. Please try again."))
                return
            yp, err = self._resolve_youth_player(players if isinstance(players, list) else [], player_name)
            if err:
                await self._safe_followup(interaction, embed=error_embed("Not Found", err))
                return
            assert yp
            res = await self._run_with_timeout(
                svc.promote_player(
                    season_id=str(season["id"]),
                    team_api_id=int(team["team_api_id"]),
                    season_year=int(season.get("season_year") or 2026),
                    youth_player_id=int(yp.get("id") or 0),
                ),
                timeout=12.0,
                label="promote_player",
            )
            if isinstance(res, dict) and res.get("__timeout__"):
                await self._safe_followup(interaction, embed=error_embed("Taking Too Long", "Promotion is taking too long. Please try again."))
                return
            if not isinstance(res, dict) or not res.get("ok"):
                await self._safe_followup(interaction, embed=error_embed("Promotion Failed", f"Could not promote player ({(res or {}).get('reason')})."))
                return
            yp2 = res.get("player") or yp
            msg = f"**{yp2.get('name','Youth player')}** promoted to **{team.get('team_name')}** senior squad."
            if res.get("already_promoted"):
                msg += "\n(Player was already in the senior squad; academy record synced.)"
            await self._safe_followup(interaction, embed=success_embed("Player Promoted", msg))
        except Exception:
            logger.exception("academy promote failed")
            await self._safe_followup(interaction, embed=error_embed("Error", "Could not promote that player. Please try again."))

    @app_commands.command(name="release", description="Release a youth player from your academy")
    @app_commands.describe(player_name="Youth player name in your academy")
    async def release(self, interaction: discord.Interaction, player_name: str):
        await self._safe_defer(interaction)
        try:
            ctx_res = await self._run_with_timeout(self._get_team_ctx(interaction), timeout=8.0, label="get_team_ctx")
            if isinstance(ctx_res, dict) and ctx_res.get("__timeout__"):
                await self._safe_followup(interaction, embed=error_embed("Taking Too Long", "Could not load your team/season context in time. Please try again."))
                return
            team, season, err_t, err_d = ctx_res  # type: ignore[misc]
            if err_t:
                await self._safe_followup(interaction, embed=error_embed(err_t, err_d or ""))
                return
            assert team and season
            svc = YouthAcademyService(self.cog.bot.db)
            players = await self._run_with_timeout(svc.list_youth_players(str(season["id"]), int(team["team_api_id"]), include_all=True), timeout=8.0, label="list_youth_players")
            if isinstance(players, dict) and players.get("__timeout__"):
                await self._safe_followup(interaction, embed=error_embed("Taking Too Long", "Could not load academy players in time. Please try again."))
                return
            yp, err = self._resolve_youth_player(players if isinstance(players, list) else [], player_name)
            if err:
                await self._safe_followup(interaction, embed=error_embed("Not Found", err))
                return
            assert yp
            res = await self._run_with_timeout(
                svc.release_player(season_id=str(season["id"]), team_api_id=int(team["team_api_id"]), youth_player_id=int(yp.get("id") or 0)),
                timeout=8.0,
                label="release_player",
            )
            if isinstance(res, dict) and res.get("__timeout__"):
                await self._safe_followup(interaction, embed=error_embed("Taking Too Long", "Release took too long. Please try again."))
                return
            if not isinstance(res, dict) or not res.get("ok"):
                await self._safe_followup(interaction, embed=error_embed("Release Failed", f"Could not release player ({(res or {}).get('reason')})."))
                return
            yp2 = res.get("player") or yp
            await self._safe_followup(interaction, embed=success_embed("Youth Player Released", f"**{yp2.get('name','Player')}** has been released from the academy."))
        except Exception:
            logger.exception("academy release failed")
            await self._safe_followup(interaction, embed=error_embed("Error", "Could not release that player. Please try again."))

    @app_commands.command(name="upgrade", description="Upgrade your academy facility (costs transfer budget)")
    async def upgrade(self, interaction: discord.Interaction):
        await self._safe_defer(interaction)
        try:
            ctx_res = await self._run_with_timeout(self._get_team_ctx(interaction), timeout=8.0, label="get_team_ctx")
            if isinstance(ctx_res, dict) and ctx_res.get("__timeout__"):
                await self._safe_followup(interaction, embed=error_embed("Taking Too Long", "Could not load your team/season context in time. Please try again."))
                return
            team, season, err_t, err_d = ctx_res  # type: ignore[misc]
            if err_t:
                await self._safe_followup(interaction, embed=error_embed(err_t, err_d or ""))
                return
            assert team and season
            svc = YouthAcademyService(self.cog.bot.db)
            res = await self._run_with_timeout(
                svc.upgrade_academy(season_id=str(season["id"]), team_api_id=int(team["team_api_id"])),
                timeout=10.0,
                label="upgrade_academy",
            )
            if isinstance(res, dict) and res.get("__timeout__"):
                await self._safe_followup(interaction, embed=error_embed("Taking Too Long", "Academy upgrade is taking too long. Please try again."))
                return
            if not isinstance(res, dict) or not res.get("ok"):
                reason = (res or {}).get("reason")
                if reason == "max_level":
                    await self._safe_followup(interaction, embed=info_embed("Max Level", "Your academy is already at level 5."))
                elif reason == "insufficient_funds":
                    await self._safe_followup(interaction, embed=error_embed("Insufficient Funds", f"Upgrade costs {int((res or {}).get('cost') or 0):,} but your transfer budget is {int((res or {}).get('budget') or 0):,}."))
                elif reason == "season_team_not_found":
                    await self._safe_followup(interaction, embed=error_embed("Season Team Not Found", "Your team is not registered in this season."))
                else:
                    await self._safe_followup(interaction, embed=error_embed("Upgrade Failed", f"Could not upgrade academy ({reason})."))
                return
            ac = res.get("academy") or {}
            await self._safe_followup(interaction, embed=success_embed("Academy Upgraded", f"**{team.get('team_name')}** academy upgraded to **Level {ac.get('level')}/5**.\nCapacity: {ac.get('capacity')}\nCost: {int(res.get('cost') or 0):,}"))
        except Exception:
            logger.exception("academy upgrade failed")
            await self._safe_followup(interaction, embed=error_embed("Error", "Could not upgrade academy. Please try again."))



    @app_commands.command(name="seedprospects", description="Admin: generate 5 fair random youth prospects for every team in the active season")
    @app_commands.describe(count_per_team="Prospects per team (default 5, max 10)")
    async def seedprospects(self, interaction: discord.Interaction, count_per_team: app_commands.Range[int, 1, 10] = 5):
        await self._safe_defer(interaction)
        try:
            perms = interaction.user.guild_permissions if interaction.guild else None
            is_admin = bool(perms and (perms.administrator or perms.manage_guild))
            if not is_admin:
                await self._safe_followup(interaction, embed=error_embed("Admin Only", "This command is for admins only."))
                return
            ss = self.cog.bot.season_service
            season = await ss.get_active_season(interaction.guild_id, league_key=None)
            if not season:
                # fallback: any active season
                rows = await ss.db.fetchall("SELECT * FROM seasons WHERE status='active' ORDER BY created_at DESC LIMIT 1")
                season = dict(rows[0]) if rows else None
            if not season:
                await self._safe_followup(interaction, embed=error_embed("No Active Season", "No active season found."))
                return
            svc = YouthAcademyService(self.cog.bot.db)
            res = await self._run_with_timeout(
                svc.seed_all_teams_prospects(season_id=str(season["id"]), count_per_team=int(count_per_team)),
                timeout=30.0,
                label="seed_all_teams_prospects",
            )
            if isinstance(res, dict) and res.get("__timeout__"):
                await self._safe_followup(interaction, embed=error_embed("Taking Too Long", "Seeding took too long. Some prospects may have been created; run again if needed (it adds more prospects)."))
                return
            if not isinstance(res, dict) or not res.get("ok"):
                await self._safe_followup(interaction, embed=error_embed("Seed Failed", "Could not seed youth prospects."))
                return
            await self._safe_followup(interaction, embed=success_embed(
                "Youth Prospects Seeded",
                f"Season: **{season.get('name') or season.get('id')}**\n"
                f"Teams seeded: **{int(res.get('teams') or 0)}**\n"
                f"Prospects created: **{int(res.get('total_created') or 0)}** ({int(count_per_team)} per team)\n\n"
                "Each prospect was generated with random name/OVR/POT (no team bias). Players are unique per team."
            ))
        except Exception:
            logger.exception("academy seedprospects failed")
            await self._safe_followup(interaction, embed=error_embed("Seed Failed", "Failed to seed prospects. Check logs."))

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
