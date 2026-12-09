from __future__ import annotations

import discord
from typing import Any, Callable, Awaitable


class LeagueSelect(discord.ui.Select):
    def __init__(self, leagues: list[dict[str, str]], on_select: Callable[[discord.Interaction, str], Awaitable[None]]):
        options = [discord.SelectOption(label=l["name"], value=l["key"]) for l in leagues[:25]]
        super().__init__(placeholder="Select a league", min_values=1, max_values=1, options=options)
        self._on_select = on_select

    async def callback(self, interaction: discord.Interaction):
        await self._on_select(interaction, self.values[0])


class TeamSelect(discord.ui.Select):
    def __init__(self, teams: list[dict[str, Any]], placeholder: str, on_select: Callable[[discord.Interaction, int], Awaitable[None]]):
        opts = []
        for t in teams[:25]:
            label = t.get("name") or str(t.get("api_id"))
            desc = (t.get("league_name") or "")[:100] or None
            opts.append(discord.SelectOption(label=label[:100], value=str(t["api_id"]), description=desc))
        if not opts:
            opts = [discord.SelectOption(label="No teams found", value="0")]
        super().__init__(placeholder=placeholder[:100], min_values=1, max_values=1, options=opts)
        self._on_select = on_select

    async def callback(self, interaction: discord.Interaction):
        val = int(self.values[0])
        if val == 0:
            await interaction.response.send_message("No team available in that selection.", ephemeral=True)
            return
        await self._on_select(interaction, val)


class SimpleChoiceView(discord.ui.View):
    def __init__(self, user_id: int, timeout: float = 300):
        super().__init__(timeout=timeout)
        self.user_id = user_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user and interaction.user.id == self.user_id:
            return True
        await interaction.response.send_message("This match setup belongs to another user.", ephemeral=True)
        return False


class BreakControlView(discord.ui.View):
    def __init__(self, match_id: str, session, *, timeout: float | None = None):
        super().__init__(timeout=timeout)
        self.match_id = match_id
        self.session = session
        # Stable custom IDs for restart-safe dispatch
        try:
            self.confirm_ready.custom_id = f"br:{match_id}:keep"
            self.submit_tactics.custom_id = f"br:{match_id}:submit"
            self.submit_subs.custom_id = f"br:{match_id}:subs"
            self.ai_ready.custom_id = f"br:{match_id}:ai"
            self.touchline.custom_id = f"br:{match_id}:touchline"
        except Exception:
            pass

    async def _resolve_side(self, interaction: discord.Interaction) -> str | None:
        uid = interaction.user.id if interaction.user else None
        if uid is not None and uid == self.session.home_manager_id:
            return "home"
        if uid is not None and uid == self.session.away_manager_id:
            return "away"
        return None

    @discord.ui.button(label="Keep Current Tactics", style=discord.ButtonStyle.secondary)
    async def confirm_ready(self, interaction: discord.Interaction, button: discord.ui.Button):
        cid = (interaction.data or {}).get("custom_id", "")
        if isinstance(cid, str) and cid.startswith("br:"):
            return  # handled by SimCog.on_interaction persistent dispatcher
        side = await self._resolve_side(interaction)
        if not side:
            await interaction.response.send_message("Only assigned human managers can confirm for their side in manager mode.", ephemeral=True)
            return
        try:
            if not interaction.response.is_done():
                await interaction.response.defer(ephemeral=True)
        except Exception:
            pass
        try:
            await self.session.apply_break_actions(side, substitutions=[], tactics_updates={}, summary=None)
            await interaction.followup.send(f"{side.title()} side: current tactics kept and marked ready.", ephemeral=True)
        except Exception:
            try:
                await interaction.followup.send("Failed to keep current tactics. Please try again.", ephemeral=True)
            except Exception:
                pass

    @discord.ui.button(label="Submit Tactics", style=discord.ButtonStyle.success)
    async def submit_tactics(self, interaction: discord.Interaction, button: discord.ui.Button):
        try:
            cid = (interaction.data or {}).get("custom_id", "")
            if isinstance(cid, str) and cid.startswith("br:"):
                return  # handled by SimCog.on_interaction persistent dispatcher
            side = await self._resolve_side(interaction)
            if not side:
                await interaction.response.send_message("Only assigned human managers can submit tactics for their side.", ephemeral=True)
                return
            from bot.ui.modals import TacticsTextModal

            async def on_submit(inter: discord.Interaction, updates: dict[str, Any], summary: str | None, raw_text: str = ""):
                try:
                    if not inter.response.is_done():
                        await inter.response.defer(ephemeral=True)
                except Exception:
                    pass
                try:
                    brk = self.session.state.pending_break or "current"
                    subm = self.session.state.submission if isinstance(self.session.state.submission, dict) else {}
                    if raw_text:
                        subm[f"{side}_break_tactics_text_{brk}"] = str(raw_text)[:2000]
                        self.session.state.submission = subm
                    await self.session.apply_break_actions(side, substitutions=[], tactics_updates=updates, summary=summary or "Manager submitted tactics")
                    await inter.followup.send(f"{side.title()} tactics submitted privately and side marked ready.", ephemeral=True)
                except Exception:
                    try:
                        await inter.followup.send("Failed to save tactics. Please try again.", ephemeral=True)
                    except Exception:
                        pass

            await interaction.response.send_modal(TacticsTextModal(on_submit))
        except Exception:
            try:
                if not interaction.response.is_done():
                    await interaction.response.send_message("Failed to open tactics form. Please try again.", ephemeral=True)
                else:
                    await interaction.followup.send("Failed to open tactics form. Please try again.", ephemeral=True)
            except Exception:
                pass

    @discord.ui.button(label="Submit Subs", style=discord.ButtonStyle.primary)
    async def submit_subs(self, interaction: discord.Interaction, button: discord.ui.Button):
        try:
            cid = (interaction.data or {}).get("custom_id", "")
            if isinstance(cid, str) and cid.startswith("br:"):
                return  # handled by SimCog.on_interaction persistent dispatcher
            side = await self._resolve_side(interaction)
            if not side:
                await interaction.response.send_message("Only assigned human managers can submit subs for their side.", ephemeral=True)
                return
            from bot.ui.modals import SubsTextModal
            from services.lineup_service import LineupValidationError, parse_break_subs_text

            async def on_submit(inter: discord.Interaction, raw: str):
                try:
                    if not inter.response.is_done():
                        await inter.response.defer(ephemeral=True)
                except Exception:
                    pass
                raw_text = str(raw or "").strip()
                brk = self.session.state.pending_break or "current"
                subm = self.session.state.submission if isinstance(self.session.state.submission, dict) else {}
                subm[f"{side}_break_subs_text_{brk}"] = raw_text
                self.session.state.submission = subm
                parsed_subs = []
                parse_err = None
                try:
                    parsed_subs = parse_break_subs_text(raw_text, self.session.state, side)
                except Exception as e:
                    parse_err = e
                evs = []
                applied_txt = ""
                if parsed_subs:
                    try:
                        evs = await self.session.apply_break_actions(side, substitutions=parsed_subs, tactics_updates={}, summary=None, mark_done=False)
                        applied_txt = ", ".join([f"{s.get('off_name','?')}→{s.get('on_name','?')}" for s in parsed_subs if isinstance(s, dict)])
                    except Exception as e:
                        parse_err = e
                        evs = []
                # Always persist raw instruction for LLM engine / free-text flow
                try:
                    brk2 = self.session.state.pending_break or brk or "current"
                    akey = f"{side}_break_actions_{brk2}"
                    actions = subm.setdefault(akey, {"substitutions": [], "tactics_updates": {}, "summary": None})
                    actions["raw_subs_text"] = raw_text
                    subm[akey] = actions
                    self.session.state.submission = subm
                    await self.session.save()
                except Exception:
                    pass

                if applied_txt:
                    msg = f"{side.title()} substitutions recorded: {applied_txt}. You can still submit tactics or keep current tactics."
                else:
                    msg = f"{side.title()} substitution instructions recorded. They will be applied at the next break resume. You can still submit tactics or keep current tactics."
                try:
                    await inter.followup.send(msg[:1900], ephemeral=True)
                except Exception:
                    pass
                # Broadcast to match channel (only for actually applied engine subs)
                try:
                    ch = inter.channel
                    if ch is None and self.session.state.channel_id:
                        ch = inter.client.get_channel(self.session.state.channel_id)
                        if ch is None:
                            ch = await inter.client.fetch_channel(self.session.state.channel_id)
                    if ch and evs:
                        for ev in evs:
                            payload = ev.get("payload") or {}
                            et = ev.get("event_type")
                            if et == "substitution":
                                minute = int(ev.get("minute", self.session.state.minute) or 0)
                                extra = int(ev.get("extra_minute", self.session.state.extra_minute) or 0)
                                mtxt = f"{minute}+{extra}'" if extra else f"{minute}'"
                                side_ev = ev.get("team_side")
                                team_name = self.session.state.team(side_ev).team.name if side_ev else "Team"
                                on_name = payload.get("on_name") or "Substitute"
                                off_name = payload.get("off_name") or "Player"
                                reason = payload.get("reason")
                                reason_txt = f" — {reason}" if reason else ""
                                await ch.send(f"- **{mtxt}** — 🔁 **Substitution ({team_name}):** {on_name} comes on for {off_name}{reason_txt}."[:1900])
                except Exception:
                    pass

            await interaction.response.send_modal(SubsTextModal(on_submit))
        except Exception:
            try:
                if not interaction.response.is_done():
                    await interaction.response.send_message("Failed to open subs form. Please try again.", ephemeral=True)
                else:
                    await interaction.followup.send("Failed to open subs form. Please try again.", ephemeral=True)
            except Exception:
                pass

    @discord.ui.button(label="Touchline Interactions", style=discord.ButtonStyle.secondary)
    async def touchline(self, interaction: discord.Interaction, button: discord.ui.Button):
        cid = (interaction.data or {}).get("custom_id", "")
        if isinstance(cid, str) and cid.startswith("br:"):
            return  # handled by SimCog.on_interaction persistent dispatcher
        try:
            from bot.ui.touchline_views import open_touchline_panel
            await open_touchline_panel(interaction, self.session)
        except Exception:
            try:
                if not interaction.response.is_done():
                    await interaction.response.send_message("Touchline panel unavailable. Please try again.", ephemeral=True)
                else:
                    await interaction.followup.send("Touchline panel unavailable. Please try again.", ephemeral=True)
            except Exception:
                pass

    @discord.ui.button(label="AI Suggest & Ready (My Side)", style=discord.ButtonStyle.primary)
    async def ai_ready(self, interaction: discord.Interaction, button: discord.ui.Button):
        cid = (interaction.data or {}).get("custom_id", "")
        if isinstance(cid, str) and cid.startswith("br:"):
            return  # handled by SimCog.on_interaction persistent dispatcher
        side = await self._resolve_side(interaction)
        if not side:
            await interaction.response.send_message("Only assigned human managers can use this for their side.", ephemeral=True)
            return
        try:
            if not interaction.response.is_done():
                await interaction.response.defer(ephemeral=True)
        except Exception:
            pass
        try:
            from engine.ai_manager import decide_ai_break_actions
            actions = decide_ai_break_actions(self.session.state, side)
            evs = await self.session.apply_break_actions(side, substitutions=actions.get("substitutions", []), tactics_updates=actions.get("tactics_updates", {}), summary="Manager accepted AI adjustment")
            subs = actions.get("substitutions", [])
            txt = "AI adjustments applied and side marked ready."
            if subs:
                txt += " Subs: " + ", ".join([f"{s.get('on_name')} for {s.get('off_name')}" for s in subs])
            await interaction.followup.send(txt[:1900], ephemeral=True)
            # Broadcast substitution events to match channel
            try:
                ch = interaction.channel
                if ch is None and self.session.state.channel_id:
                    ch = interaction.client.get_channel(self.session.state.channel_id)
                    if ch is None:
                        ch = await interaction.client.fetch_channel(self.session.state.channel_id)
                if ch and evs:
                    for ev in evs:
                        payload = ev.get("payload") or {}
                        if ev.get("event_type") == "substitution":
                            minute = int(ev.get("minute", self.session.state.minute) or 0)
                            extra = int(ev.get("extra_minute", self.session.state.extra_minute) or 0)
                            mtxt = f"{minute}+{extra}'" if extra else f"{minute}'"
                            side_ev = ev.get("team_side")
                            team_name = self.session.state.team(side_ev).team.name if side_ev else "Team"
                            on_name = payload.get("on_name") or "Substitute"
                            off_name = payload.get("off_name") or "Player"
                            reason = payload.get("reason")
                            reason_txt = f" — {reason}" if reason else ""
                            await ch.send(f"- **{mtxt}** — 🔁 **Substitution ({team_name}):** {on_name} comes on for {off_name}{reason_txt}."[:1900])
            except Exception:
                pass
        except Exception:
            try:
                await interaction.followup.send("Failed to apply AI adjustments. Please try again.", ephemeral=True)
            except Exception:
                pass
