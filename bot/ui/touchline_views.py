from __future__ import annotations

import logging
from typing import Any

import discord

from services.touchline_service import ACTION_BY_KEY, CATEGORIES, TouchlineAction, TouchlineService, actions_for_category

logger = logging.getLogger(__name__)


def _manager_side(session, user_id: int) -> str | None:
    if user_id == getattr(session, "home_manager_id", None):
        return "home"
    if user_id == getattr(session, "away_manager_id", None):
        return "away"
    return None


def _team_name(session, side: str) -> str:
    return session.state.home.team.name if side == "home" else session.state.away.team.name


class TouchlinePanelView(discord.ui.View):
    def __init__(self, *, session, bot, manager_user_id: int, timeout: float = 180):
        super().__init__(timeout=timeout)
        self.session = session
        self.bot = bot
        self.manager_user_id = int(manager_user_id)
        self.category: str | None = None
        self.action: TouchlineAction | None = None
        self.target_player_api_id: int | None = None
        self.target_player_name: str | None = None
        self.incident_ref: str | None = None
        self.intensity: str | None = None
        self.page: int = 0
        self.message: discord.Message | None = None
        self._build()

    def _service(self) -> TouchlineService:
        svc = getattr(self.bot, "touchline_service", None)
        if svc is None:
            svc = TouchlineService(self.bot.db, getattr(self.bot, "llm_service", None))
            setattr(self.bot, "touchline_service", svc)
        return svc

    def _side(self) -> str | None:
        return _manager_side(self.session, self.manager_user_id)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user and int(interaction.user.id) == self.manager_user_id:
            return True
        await interaction.response.send_message("This touchline panel is private to the assigned manager.", ephemeral=True)
        return False

    def _build(self):
        self.clear_items()
        side = self._side()
        if not side:
            return

        if self.category is None:
            self.add_item(CategorySelect(self))
            self.add_item(CancelButton(self))
            return

        if self.action is None:
            for opt in self._action_options():
                pass
            self.add_item(ActionSelect(self))
            nav = NavRow(self, show_back=True)
            for c in nav.children:
                self.add_item(c)
            return

        # Action selected -> maybe target / intensity / confirm
        if self.action.target in {"own_player", "opposition_player"} and self.target_player_api_id is None:
            self.add_item(TargetPlayerSelect(self))
            nav = NavRow(self, show_back=True)
            for c in nav.children:
                self.add_item(c)
            return

        if self.action.requires_ref_incident and self.incident_ref is None:
            self.add_item(IncidentSelect(self))
            nav = NavRow(self, show_back=True)
            for c in nav.children:
                self.add_item(c)
            return

        if self.action.intensity_options and self.intensity is None:
            self.add_item(IntensitySelect(self))
            nav = NavRow(self, show_back=True)
            for c in nav.children:
                self.add_item(c)
            return

        # Confirm step
        self.add_item(ConfirmButton(self))
        nav = NavRow(self, show_back=True)
        for c in nav.children:
            self.add_item(c)

    def _action_options(self) -> list[discord.SelectOption]:
        acts = actions_for_category(self.category or "")
        start = self.page * 25
        chunk = acts[start:start+25]
        opts = []
        for a in chunk:
            desc = a.description[:100]
            opts.append(discord.SelectOption(label=a.label[:100], value=a.key, description=desc))
        if not opts:
            opts = [discord.SelectOption(label="No actions", value="none")]
        return opts

    def embed(self) -> discord.Embed:
        side = self._side()
        st = self.session.state
        team = _team_name(self.session, side) if side else "Manager"
        emb = discord.Embed(title="Touchline Interactions", color=discord.Color.blue())
        emb.description = f"**{team}** manager panel • {st.home.team.name} {st.home.score}-{st.away.score} {st.away.team.name} • {st.minute}'\nOnly you can see this panel."
        if self.category is None:
            emb.add_field(name="Step 1", value="Choose a category.", inline=False)
        elif self.action is None:
            cat_label = CATEGORIES.get(self.category, self.category)
            emb.add_field(name="Category", value=cat_label, inline=True)
            emb.add_field(name="Step 2", value="Choose an action.", inline=False)
        else:
            emb.add_field(name="Category", value=CATEGORIES.get(self.category, self.category), inline=True)
            emb.add_field(name="Action", value=self.action.label, inline=False)
            if self.action.target in {"own_player", "opposition_player"} and self.target_player_api_id is None:
                emb.add_field(name="Step 3", value="Select a target player.", inline=False)
            elif self.action.requires_ref_incident and self.incident_ref is None:
                emb.add_field(name="Step 3", value="Select the related referee incident.", inline=False)
            elif self.action.intensity_options and self.intensity is None:
                emb.add_field(name="Step 3", value="Select intensity/tone.", inline=False)
            else:
                if self.target_player_name:
                    emb.add_field(name="Target", value=self.target_player_name, inline=True)
                if self.incident_ref:
                    emb.add_field(name="Incident", value=str(self.incident_ref).replace("_", " ")[:100], inline=True)
                if self.intensity:
                    emb.add_field(name="Intensity", value=self.intensity, inline=True)
                emb.add_field(name="Step 4", value="Confirm to send this touchline interaction to the match.", inline=False)
        emb.set_footer(text="Private manager panel • Actions are subject to cooldowns and match context")
        return emb

    async def refresh(self, interaction: discord.Interaction):
        self._build()
        try:
            if interaction.response.is_done():
                await interaction.edit_original_response(embed=self.embed(), view=self)
            else:
                await interaction.response.edit_message(embed=self.embed(), view=self)
        except Exception:
            try:
                await interaction.followup.send(embed=self.embed(), view=self, ephemeral=True)
            except Exception:
                pass


class CategorySelect(discord.ui.Select):
    def __init__(self, panel: TouchlinePanelView):
        opts = [discord.SelectOption(label=label[:100], value=key, description=f"Open {label.lower()}"[:100]) for key, label in CATEGORIES.items()]
        super().__init__(placeholder="Select interaction category", min_values=1, max_values=1, options=opts)
        self.panel = panel

    async def callback(self, interaction: discord.Interaction):
        self.panel.category = self.values[0]
        self.panel.action = None
        self.panel.target_player_api_id = None
        self.panel.target_player_name = None
        self.panel.incident_ref = None
        self.panel.intensity = None
        self.panel.page = 0
        await self.panel.refresh(interaction)


class ActionSelect(discord.ui.Select):
    def __init__(self, panel: TouchlinePanelView):
        super().__init__(placeholder="Select an action", min_values=1, max_values=1, options=panel._action_options())
        self.panel = panel

    async def callback(self, interaction: discord.Interaction):
        key = self.values[0]
        action = ACTION_BY_KEY.get(key)
        if not action:
            await interaction.response.send_message("Unknown action.", ephemeral=True)
            return
        self.panel.action = action
        self.panel.target_player_api_id = None
        self.panel.target_player_name = None
        self.panel.incident_ref = None
        self.panel.intensity = None
        await self.panel.refresh(interaction)


class TargetPlayerSelect(discord.ui.Select):
    def __init__(self, panel: TouchlinePanelView):
        session = panel.session
        side = panel._side() or "home"
        assert panel.action is not None
        target_side = side if panel.action.target == "own_player" else ("away" if side == "home" else "home")
        players = [ps for ps in session.state.player_states.values() if ps.team_side == target_side]
        # prioritize on-pitch, then bench
        players.sort(key=lambda p: (0 if p.on_pitch else 1, 0 if getattr(p, "position", "") == "GK" else 1, str(p.name)))
        opts = []
        for ps in players[:25]:
            label = f"{ps.name}"[:100]
            desc = f"{'On pitch' if ps.on_pitch else 'Bench'} • {ps.position}"[:100]
            opts.append(discord.SelectOption(label=label, value=str(ps.player_api_id), description=desc))
        if not opts:
            opts = [discord.SelectOption(label="No players available", value="0")]
        super().__init__(placeholder="Select target player", min_values=1, max_values=1, options=opts)
        self.panel = panel

    async def callback(self, interaction: discord.Interaction):
        val = int(self.values[0])
        if val == 0:
            await interaction.response.send_message("No valid player target.", ephemeral=True)
            return
        side = self.panel._side() or "home"
        assert self.panel.action is not None
        target_side = side if self.panel.action.target == "own_player" else ("away" if side == "home" else "home")
        ps = self.panel.session.state.player_states.get(self.panel.session.state.player_key(target_side, val))
        self.panel.target_player_api_id = val
        self.panel.target_player_name = ps.name if ps else str(val)
        await self.panel.refresh(interaction)


class IncidentSelect(discord.ui.Select):
    def __init__(self, panel: TouchlinePanelView):
        svc = panel._service()
        incidents = svc.available_incidents(panel.session)
        opts = []
        seen = set()
        for i, inc in enumerate(reversed(incidents[-25:])):
            t = str(inc.get("type") or "incident")
            minute = inc.get("minute")
            detail = str(inc.get("detail") or t).replace("_", " ")
            label = f"{minute}' {t.replace('_',' ')}"[:100]
            value = f"{t}|{minute}|{i}"
            if value in seen:
                continue
            seen.add(value)
            opts.append(discord.SelectOption(label=label, value=value, description=detail[:100]))
        if not opts:
            opts = [discord.SelectOption(label="No recent incidents available", value="none")]
        super().__init__(placeholder="Select related incident", min_values=1, max_values=1, options=opts)
        self.panel = panel

    async def callback(self, interaction: discord.Interaction):
        val = self.values[0]
        if val == "none":
            await interaction.response.send_message("No eligible incident available.", ephemeral=True)
            return
        self.panel.incident_ref = val.split("|", 1)[0]
        await self.panel.refresh(interaction)


class IntensitySelect(discord.ui.Select):
    def __init__(self, panel: TouchlinePanelView):
        opts = [discord.SelectOption(label=s.title(), value=s) for s in (panel.action.intensity_options if panel.action else ())]
        super().__init__(placeholder="Select intensity", min_values=1, max_values=1, options=opts)
        self.panel = panel

    async def callback(self, interaction: discord.Interaction):
        self.panel.intensity = self.values[0]
        await self.panel.refresh(interaction)


class ConfirmButton(discord.ui.Button):
    def __init__(self, panel: TouchlinePanelView):
        super().__init__(label="Confirm Interaction", style=discord.ButtonStyle.success)
        self.panel = panel

    async def callback(self, interaction: discord.Interaction):
        panel = self.panel
        session = panel.session
        side = panel._side()
        action = panel.action
        if not side or not action:
            await interaction.response.send_message("Touchline interaction is incomplete.", ephemeral=True)
            return
        # Acknowledge immediately (LLM may take time)
        try:
            if not interaction.response.is_done():
                await interaction.response.defer(ephemeral=True)
        except Exception:
            pass

        svc = panel._service()
        manager_name = interaction.user.display_name if interaction.user else "Manager"
        res = await svc.create_touchline_event(
            session=session,
            side=side,
            manager_user_id=panel.manager_user_id,
            manager_name=manager_name,
            action=action,
            target_player_api_id=panel.target_player_api_id,
            incident_ref=panel.incident_ref,
            intensity=panel.intensity,
            guild_id=getattr(interaction.guild, "id", None),
            channel_id=getattr(interaction.channel, "id", None),
        )
        if not res.get("ok"):
            await interaction.followup.send(f"❌ {res.get('reason') or 'Touchline interaction failed.'}", ephemeral=True)
            return

        event = res.get("event")
        if event:
            try:
                await session.append_events([event])
                await session.save()
            except Exception:
                logger.exception("Failed to persist touchline event")

            # send to live match channel
            try:
                ch = interaction.channel
                if ch is None and getattr(session.state, "channel_id", None):
                    ch = interaction.client.get_channel(int(session.state.channel_id))
                    if ch is None:
                        ch = await interaction.client.fetch_channel(int(session.state.channel_id))
                if ch is not None:
                    await ch.send(str(event.get("commentary") or "Touchline interaction.")[:1900])
            except Exception:
                logger.exception("Failed to send touchline event to match channel")

        # disable panel after success
        for child in panel.children:
            child.disabled = True
        try:
            await interaction.edit_original_response(embed=panel.embed(), view=panel)
        except Exception:
            pass
        await interaction.followup.send("✅ Touchline interaction sent to live commentary.", ephemeral=True)


class NavRow(discord.ui.ActionRow):
    # not used; we use plain buttons below
    pass


class BackButton(discord.ui.Button):
    def __init__(self, panel: TouchlinePanelView):
        super().__init__(label="Back", style=discord.ButtonStyle.secondary)
        self.panel = panel

    async def callback(self, interaction: discord.Interaction):
        p = self.panel
        if p.action is not None and (p.target_player_api_id is not None or p.incident_ref is not None or p.intensity is not None):
            # go back to action selection / clear target details
            p.target_player_api_id = None
            p.target_player_name = None
            p.incident_ref = None
            p.intensity = None
            # if action requires no target/incident/intensity this goes back to action list
            if p.action.target in {"own_player", "opposition_player"} or p.action.requires_ref_incident or p.action.intensity_options:
                # stay on action but re-ask; handled by build
                pass
            else:
                p.action = None
        elif p.action is not None:
            p.action = None
        elif p.category is not None:
            p.category = None
        await p.refresh(interaction)


class CancelButton(discord.ui.Button):
    def __init__(self, panel: TouchlinePanelView):
        super().__init__(label="Cancel", style=discord.ButtonStyle.danger)
        self.panel = panel

    async def callback(self, interaction: discord.Interaction):
        for child in self.panel.children:
            child.disabled = True
        try:
            await interaction.response.edit_message(content="Touchline interaction cancelled.", embed=None, view=self.panel)
        except Exception:
            try:
                await interaction.followup.send("Touchline interaction cancelled.", ephemeral=True)
            except Exception:
                pass


class NavRow:
    """Simple container to build back/cancel buttons (not a discord.ui.ActionRow in v2 usage here)."""
    def __init__(self, panel: TouchlinePanelView, show_back: bool = True):
        self.children = []
        if show_back:
            self.children.append(BackButton(panel))
        self.children.append(CancelButton(panel))


async def open_touchline_panel(interaction: discord.Interaction, session, *, bot=None) -> None:
    bot = bot or getattr(interaction, "client", None)
    if bot is None:
        raise RuntimeError("Bot/client unavailable")
    user_id = int(interaction.user.id)
    side = _manager_side(session, user_id)
    if side is None:
        msg = "Only assigned human managers can use touchline interactions during this match."
        if interaction.response.is_done():
            await interaction.followup.send(msg, ephemeral=True)
        else:
            await interaction.response.send_message(msg, ephemeral=True)
        return
    st = session.state
    if str(getattr(st, "status", "")) not in {"halftime", "break"} or not getattr(st, "pending_break", None):
        msg = "Touchline interactions are only available during tactical breaks."
        if interaction.response.is_done():
            await interaction.followup.send(msg, ephemeral=True)
        else:
            await interaction.response.send_message(msg, ephemeral=True)
        return

    panel = TouchlinePanelView(session=session, bot=bot, manager_user_id=user_id)
    embed = panel.embed()
    if interaction.response.is_done():
        await interaction.followup.send(embed=embed, view=panel, ephemeral=True)
    else:
        await interaction.response.send_message(embed=embed, view=panel, ephemeral=True)
