from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime, timezone
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands

from bot.ui.embeds import error_embed, info_embed, success_embed
from db.database import utc_now_iso
from services.transfer_market_service import TransferMarketService, fmt_money, money_to_int, negotiation_pressure_bar, normalize_role

logger = logging.getLogger(__name__)

LEAGUE_CHOICES = [
    app_commands.Choice(name="Premier League", value="premier_league"),
    app_commands.Choice(name="La Liga", value="la_liga"),
    app_commands.Choice(name="Bundesliga", value="bundesliga"),
    app_commands.Choice(name="Serie A", value="serie_a"),
    app_commands.Choice(name="Ligue 1", value="ligue_1"),
]


def _is_admin(interaction: discord.Interaction) -> bool:
    perms = interaction.user.guild_permissions if interaction.guild else None
    return bool(perms and (perms.administrator or perms.manage_guild))


class ContractOfferModal(discord.ui.Modal, title="Contract Offer (Natural Language)"):
    offer = discord.ui.TextInput(
        label="Your offer (natural language)",
        style=discord.TextStyle.paragraph,
        required=True,
        max_length=300,
        placeholder="e.g. I offer 180k per week, important role, 2M signing bonus, 4 year contract",
    )

    def __init__(self, cog: "TransfersCog", offer_id: int):
        super().__init__()
        self.cog = cog
        self.offer_id = offer_id

    async def on_submit(self, interaction: discord.Interaction):
        try:
            await self.cog.handle_contract_modal_submit(interaction, self)
        except Exception:
            logger.exception("ContractOfferModal.on_submit failed offer_id=%s", self.offer_id)
            try:
                msg = "I couldn't process that offer. Please try again."
                if not interaction.response.is_done():
                    await interaction.response.send_message(content=msg, ephemeral=True)
                else:
                    await interaction.followup.send(content=msg, ephemeral=True)
            except Exception:
                pass


class ContractNegView(discord.ui.View):
    def __init__(self, cog: "TransfersCog", offer_id: int):
        super().__init__(timeout=None)
        self.cog = cog
        self.offer_id = int(offer_id)
        self.submit_offer.custom_id = f"transfer:contract:submit:{self.offer_id}"
        self.pull_out.custom_id = f"transfer:contract:pullout:{self.offer_id}"

    @discord.ui.button(label="Submit Contract Offer", style=discord.ButtonStyle.primary, custom_id="transfer:contract:submit:0")
    async def submit_offer(self, interaction: discord.Interaction, button: discord.ui.Button):
        return  # handled by on_interaction

    @discord.ui.button(label="Pull Out", style=discord.ButtonStyle.danger, custom_id="transfer:contract:pullout:0")
    async def pull_out(self, interaction: discord.Interaction, button: discord.ui.Button):
        return  # handled by on_interaction


class AskAboutView(discord.ui.View):
    def __init__(self, cog: "TransfersCog", offer_id: int):
        super().__init__(timeout=None)
        self.cog = cog
        self.offer_id = int(offer_id)
        self.for_sale.custom_id = f"transfer:ask:forsale:{self.offer_id}"
        self.not_for_sale.custom_id = f"transfer:ask:notforsale:{self.offer_id}"

    @discord.ui.button(label="For Sale", style=discord.ButtonStyle.success, custom_id="transfer:ask:forsale:0")
    async def for_sale(self, interaction: discord.Interaction, button: discord.ui.Button):
        return  # handled by on_interaction

    @discord.ui.button(label="Not For Sale", style=discord.ButtonStyle.danger, custom_id="transfer:ask:notforsale:0")
    async def not_for_sale(self, interaction: discord.Interaction, button: discord.ui.Button):
        return  # handled by on_interaction


class BotFeeCounterView(discord.ui.View):
    def __init__(self, cog: "TransfersCog", offer_id: int):
        super().__init__(timeout=None)
        self.cog = cog
        self.offer_id = int(offer_id)
        self.submit_higher.custom_id = f"transfer:botfee:counter:{self.offer_id}"
        self.walk_away.custom_id = f"transfer:botfee:walkaway:{self.offer_id}"

    @discord.ui.button(label="Submit Higher Offer", style=discord.ButtonStyle.primary, custom_id="transfer:botfee:counter:0")
    async def submit_higher(self, interaction: discord.Interaction, button: discord.ui.Button):
        return  # handled by on_interaction

    @discord.ui.button(label="Walk Away", style=discord.ButtonStyle.secondary, custom_id="transfer:botfee:walkaway:0")
    async def walk_away(self, interaction: discord.Interaction, button: discord.ui.Button):
        return  # handled by on_interaction


class BotFeeCounterModal(discord.ui.Modal, title="Bot Fee Negotiation"):
    fee = discord.ui.TextInput(
        label="Your message / offer",
        style=discord.TextStyle.paragraph,
        required=True,
        max_length=300,
        placeholder="e.g. 25M, deal, I'll offer €30M, can you lower it?",
    )

    def __init__(self, cog: "TransfersCog", offer_id: int):
        super().__init__()
        self.cog = cog
        self.offer_id = offer_id

    async def on_submit(self, interaction: discord.Interaction):
        try:
            await self.cog.handle_bot_fee_counter_submit(interaction, self)
        except Exception:
            logger.exception("BotFeeCounterModal.on_submit failed offer_id=%s", self.offer_id)
            try:
                msg = "I couldn't process that fee offer. Please try again."
                if not interaction.response.is_done():
                    await interaction.response.send_message(content=msg, ephemeral=True)
                else:
                    await interaction.followup.send(content=msg, ephemeral=True)
            except Exception:
                pass


def _clean_llm_user_text(text: Any, *, max_len: int = 3900) -> str:
    """Sanitize LLM output before showing to users.

    Removes code fences/JSON blobs and extracts a readable message when the model
    returns JSON or JSON-like text.
    """
    if text is None:
        return ""
    s = str(text).strip()
    if not s:
        return ""

    # Scrub internal prompt/format markers that should never reach users
    s = re.sub(r"(?im)^\s*(RESPONSE FORMAT\s*\(system\)\s*:|NEGOTIATION CONTEXT\s*\(JSON\)\s*:|MANAGER MESSAGE\s*:)\s*", "", s)

    # Strip markdown fences
    if s.startswith("```"):
        s = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", s)
        s = re.sub(r"\s*```$", "", s)
        s = s.strip()

    def _try_parse_json(candidate: str) -> Any:
        candidate = (candidate or "").strip()
        if not candidate:
            return None
        try:
            return json.loads(candidate)
        except Exception:
            pass
        # trailing comma repair
        try:
            repaired = re.sub(r",\s*([}\]])", r"\1", candidate)
            return json.loads(repaired)
        except Exception:
            return None

    def _extract_from_obj(obj: Any) -> str | None:
        if isinstance(obj, dict):
            for k in ("message", "response", "reply", "text", "content", "reason"):
                v = obj.get(k)
                if isinstance(v, str) and v.strip():
                    inner = _clean_llm_user_text(v, max_len=max_len)
                    if inner:
                        return inner
            # Build a readable fallback from known fields (no raw JSON)
            parts: list[str] = []
            counter = obj.get("counter") if isinstance(obj.get("counter"), dict) else None
            agreed = obj.get("agreed_terms") if isinstance(obj.get("agreed_terms"), dict) else None
            accepted = obj.get("accepted")
            walked = obj.get("walked_away") or obj.get("walkedAway")
            if walked is True:
                parts.append("The player's camp has walked away from negotiations.")
            elif accepted is True:
                parts.append("The offer has been accepted.")
            elif counter:
                parts.append("The player's camp has made a counter-offer.")
            if counter:
                parts.append(
                    f"Counter: {fmt_money(counter.get('wage') or 0)}/wk, {counter.get('role') or 'Rotation'} role, "
                    f"{int(counter.get('contract_years') or 0)} years, {fmt_money(counter.get('signing_bonus') or 0)} signing bonus."
                )
            if agreed:
                parts.append(
                    f"Agreed terms: {fmt_money(agreed.get('wage') or 0)}/wk, {agreed.get('role') or 'Rotation'} role, "
                    f"{int(agreed.get('contract_years') or 0)} years, {fmt_money(agreed.get('signing_bonus') or 0)} signing bonus."
                )
            if parts:
                return "\n".join(parts)
            return None
        if isinstance(obj, list):
            for item in obj:
                got = _extract_from_obj(item)
                if got:
                    return got
        return None

    # If entire string is JSON (or contains a JSON object), extract readable message
    parsed = _try_parse_json(s)
    if parsed is not None:
        extracted = _extract_from_obj(parsed)
        if extracted:
            s = extracted
        else:
            # Don't dump raw JSON
            s = ""
    else:
        # If message contains an embedded JSON object, try to extract from it
        if "{" in s and "}" in s:
            m = re.search(r"\{[\s\S]*\}", s)
            if m:
                obj = _try_parse_json(m.group(0))
                if isinstance(obj, dict):
                    extracted = _extract_from_obj(obj)
                    if extracted:
                        # Keep any non-JSON prefix/suffix if useful
                        prefix = s[:m.start()].strip()
                        suffix = s[m.end():].strip()
                        # Only keep prefix/suffix if they look like human text, not JSON fragments
                        if prefix and not prefix.startswith("{") and not prefix.startswith("["):
                            s = (prefix + "\n\n" + extracted).strip()
                        elif suffix and not suffix.startswith("{") and not suffix.startswith("["):
                            s = (extracted + "\n\n" + suffix).strip()
                        else:
                            s = extracted

    # Remove stray JSON-like lines/blocks that still slipped through
    s = re.sub(r"```(?:json)?\s*[\s\S]*?```", "", s, flags=re.IGNORECASE).strip()
    # If the remaining text is basically a JSON object, drop it
    if s.startswith("{") and s.endswith("}"):
        maybe = _try_parse_json(s)
        if isinstance(maybe, (dict, list)):
            extracted = _extract_from_obj(maybe)
            s = extracted or ""

    # Collapse excessive blank lines
    s = re.sub(r"\n{3,}", "\n\n", s).strip()
    if len(s) > max_len:
        s = s[: max_len - 3].rstrip() + "..."

    # Never leak internal reasoning/planning to users.
    if s and "[Negotiation Pressure:" not in s and not re.search(r"^\s*\{[\s\S]*\}\s*$", s):
        head = s[:700].lower()
        markers = [
            r"\bi should consider\b", r"\bi need to evaluate\b", r"\bi need to consider\b",
            r"\blet me think\b", r"\bi will formulate\b", r"\bi'll formulate\b",
            r"\bi should respond\b", r"\bi need to respond\b", r"\bthe prompt says\b",
            r"\bthe user wants\b", r"\bmy response should\b", r"\bi'm going to\b",
            r"\bi am going to\b", r"\bstep by step\b", r"\bchain of thought\b",
        ]
        hits = sum(1 for p in markers if re.search(p, head))
        if hits >= 2 or (hits >= 1 and not re.search(r"\b(wage|salary|bonus|contract|years|deal|offer|counter|accept|reject|role|signing)\b", head)):
            logger.warning("Dropped reasoning-leak text from LLM output: %s", s[:200])
            return ""
    return s


def _safe_meta_json(meta: Any) -> str:
    try:
        return json.dumps(meta, ensure_ascii=False)
    except Exception:
        try:
            return json.dumps(meta, ensure_ascii=False, default=str)
        except Exception:
            return "{}"


class TransfersCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.market = TransferMarketService(bot.db)

    async def db_execute(self, sql: str, params: tuple = ()):
        await self.bot.db.execute(sql, params)

    async def get_offer(self, offer_id: int) -> dict[str, Any] | None:
        row = await self.bot.db.fetchone("SELECT * FROM transfer_offers WHERE id=?", (int(offer_id),))
        return dict(row) if row else None

    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction):
        try:
            if interaction.type != discord.InteractionType.component:
                return
            data = interaction.data or {}
            cid = str(data.get("custom_id") or "")
            if interaction.response.is_done():
                return
            if cid.startswith("transfer:contract:submit:"):
                offer_id = int(cid.rsplit(":", 1)[-1])
                await self.handle_contract_submit_button(interaction, offer_id)
                return
            if cid.startswith("transfer:contract:pullout:"):
                offer_id = int(cid.rsplit(":", 1)[-1])
                await self.handle_contract_pullout(interaction, offer_id)
                return
            if cid.startswith("transfer:ask:forsale:"):
                offer_id = int(cid.rsplit(":", 1)[-1])
                view = AskAboutView(self, offer_id)
                await self.handle_ask_response(interaction, offer_id, for_sale=True, view=view)
                return
            if cid.startswith("transfer:ask:notforsale:"):
                offer_id = int(cid.rsplit(":", 1)[-1])
                view = AskAboutView(self, offer_id)
                await self.handle_ask_response(interaction, offer_id, for_sale=False, view=view)
                return
            if cid.startswith("transfer:botfee:counter:"):
                offer_id = int(cid.rsplit(":", 1)[-1])
                await self.handle_bot_fee_counter_button(interaction, offer_id)
                return
            if cid.startswith("transfer:botfee:walkaway:"):
                offer_id = int(cid.rsplit(":", 1)[-1])
                await self.handle_bot_fee_walkaway(interaction, offer_id)
                return
        except Exception:
            logger.exception("transfer interaction handler failed")
            try:
                msg = "Something didn't go through. Please try again."
                if not interaction.response.is_done():
                    await interaction.response.send_message(content=msg, ephemeral=True)
                else:
                    await interaction.followup.send(content=msg, ephemeral=True)
            except Exception:
                pass

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        try:
            if message.author.bot or not message.guild:
                return
            ref = getattr(message, "reference", None)
            if not ref or not getattr(ref, "message_id", None):
                return
            replied_to_id = int(ref.message_id)
            content = str(message.content or "").strip()
            if not content:
                return

            # Find an active negotiation waiting for this reply
            rows = await self.bot.db.fetchall(
                """SELECT * FROM transfer_offers
                   WHERE guild_id=? AND channel_id=? AND buying_user_id=?
                     AND status IN ('negotiating','accepted','countered','rejected')
                   ORDER BY updated_at DESC LIMIT 10""",
                (int(message.guild.id), int(message.channel.id), int(message.author.id)),
            )
            offer = None
            for row in rows or []:
                d = dict(row)
                try:
                    meta = json.loads(d.get("meta_json") or "{}")
                except Exception:
                    meta = {}
                pending_mid = meta.get("pending_reply_message_id")
                if pending_mid and int(pending_mid) == replied_to_id:
                    offer = d
                    offer["_meta"] = meta
                    break
            if not offer:
                return

            # Route by stage/kind
            stage = str(offer.get("stage") or "")
            kind = str(offer.get("kind") or "")
            status = str(offer.get("status") or "")

            # Fee counter for botnego
            if kind == "bot_offer" and stage == "club_offer" and status == "rejected":
                await self.handle_bot_fee_text_reply(message, offer, content)
                return
            # Contract negotiation replies
            if stage == "contract" and status in ("negotiating", "accepted", "countered"):
                await self.handle_contract_text_reply(message, offer, content)
                return
        except Exception:
            logger.exception("TransfersCog.on_message negotiation reply handler failed")

    async def handle_contract_text_reply(self, message: discord.Message, offer: dict[str, Any], raw_msg: str):
        try:
            await self.handle_contract_modal_submit(interaction=None, modal=None, reply_message=message, raw_msg=raw_msg, offer=offer)
        except Exception:
            logger.exception("handle_contract_text_reply failed offer_id=%s", offer.get("id"))
            try:
                await message.reply(content="I couldn't process that reply right now. Please try again.", mention_author=False)
            except Exception:
                pass

    async def handle_bot_fee_text_reply(self, message: discord.Message, offer: dict[str, Any], raw_msg: str):
        try:
            await self.handle_bot_fee_counter_submit(interaction=None, modal=None, reply_message=message, raw_msg=raw_msg, offer=offer)
        except Exception:
            logger.exception("handle_bot_fee_text_reply failed offer_id=%s", offer.get("id"))
            try:
                await message.reply(content="I couldn't process that reply right now. Please try again.", mention_author=False)
            except Exception:
                pass

    async def _reply_ephemeral(self, interaction: discord.Interaction, content: str) -> None:
        content = str(content or "")[:2000]
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message(content=content, ephemeral=True)
            else:
                await interaction.followup.send(content=content, ephemeral=True)
        except Exception:
            pass

    async def handle_contract_submit_button(self, interaction: discord.Interaction, offer_id: int):
        offer = await self.get_offer(offer_id)
        if not offer:
            await self._reply_ephemeral(interaction, "This negotiation is no longer available.")
            return
        if interaction.user.id != int(offer.get("buying_user_id") or 0):
            await self._reply_ephemeral(interaction, "Only the buying manager can submit a contract offer.")
            return
        if offer.get("status") not in ("negotiating", "accepted", "countered"):
            await self._reply_ephemeral(interaction, "This negotiation is no longer active.")
            return
        await self._reply_ephemeral(interaction, "Reply to the negotiation message with your contract offer (wage, role, signing bonus, years).")

    async def handle_contract_pullout(self, interaction: discord.Interaction, offer_id: int):
        offer = await self.get_offer(offer_id)
        if not offer:
            await self._reply_ephemeral(interaction, "This negotiation is no longer available.")
            return
        if interaction.user.id != int(offer.get("buying_user_id") or 0):
            await self._reply_ephemeral(interaction, "Only the buying manager can pull out.")
            return
        meta = {}
        try:
            meta = json.loads(offer.get("meta_json") or "{}")
        except Exception:
            meta = {}
        meta.pop("pending_reply_message_id", None)
        meta["ended_reason"] = "manager_pulled_out"
        await self.bot.db.execute(
            "UPDATE transfer_offers SET status='cancelled', stage='ended', meta_json=?, updated_at=? WHERE id=?",
            (_safe_meta_json(meta), utc_now_iso(), int(offer_id)),
        )
        msg = "Negotiation cancelled by the buying manager."
        try:
            if not interaction.response.is_done():
                await interaction.response.edit_message(content=msg, embed=None, view=None)
            else:
                await interaction.edit_original_response(content=msg, embed=None, view=None)
        except Exception:
            await self._reply_ephemeral(interaction, msg)

    async def handle_bot_fee_counter_button(self, interaction: discord.Interaction, offer_id: int):
        offer = await self.get_offer(offer_id)
        if not offer:
            await self._reply_ephemeral(interaction, "This negotiation is no longer available.")
            return
        if interaction.user.id != int(offer.get("buying_user_id") or 0):
            await self._reply_ephemeral(interaction, "Only the buying manager can submit a higher offer.")
            return
        if str(offer.get("kind") or "") != "bot_offer":
            await self._reply_ephemeral(interaction, "This action is only available for bot transfer fee negotiations.")
            return
        if str(offer.get("stage") or "") == "contract" or str(offer.get("status") or "") in ("agreed", "completed", "cancelled", "expired"):
            await self._reply_ephemeral(interaction, "This fee negotiation is no longer active.")
            return
        await self._reply_ephemeral(interaction, "Reply to the negotiation message with your higher fee offer, or type `walk away` to end negotiations.")

    async def handle_bot_fee_walkaway(self, interaction: discord.Interaction, offer_id: int):
        offer = await self.get_offer(offer_id)
        if not offer:
            await self._reply_ephemeral(interaction, "This negotiation is no longer available.")
            return
        if interaction.user.id != int(offer.get("buying_user_id") or 0):
            await self._reply_ephemeral(interaction, "Only the buying manager can walk away.")
            return
        now = utc_now_iso()
        meta = {}
        try:
            meta = json.loads(offer.get("meta_json") or "{}")
        except Exception:
            meta = {}
        meta.pop("pending_reply_message_id", None)
        meta["ended_reason"] = "manager_walked_away"
        await self.bot.db.execute(
            "UPDATE transfer_offers SET status='cancelled', stage='ended', meta_json=?, updated_at=? WHERE id=?",
            (_safe_meta_json(meta), now, int(offer_id)),
        )
        msg = "You walked away from this bot transfer negotiation."
        try:
            if not interaction.response.is_done():
                await interaction.response.edit_message(content=msg, embed=None, view=None)
            else:
                await interaction.edit_original_response(content=msg, embed=None, view=None)
        except Exception:
            await self._reply_ephemeral(interaction, msg)

    async def handle_bot_fee_counter_submit(
        self,
        interaction: discord.Interaction = None,
        modal: BotFeeCounterModal = None,
        *,
        reply_message: discord.Message | None = None,
        raw_msg: str | None = None,
        offer: dict[str, Any] | None = None,
    ):
        try:
            if interaction is not None and not interaction.response.is_done():
                try:
                    await interaction.response.defer(ephemeral=False)
                except Exception:
                    pass

            async def _send(content: str, *, wait=True):
                content = str(content or "")[:3900]
                try:
                    if reply_message is not None:
                        return await reply_message.reply(content=content, mention_author=False)
                    if interaction is not None:
                        return await interaction.followup.send(content=content, ephemeral=False, wait=wait)
                except Exception:
                    logger.exception("fee counter send failed")
                return None

            if offer is None and modal is not None:
                offer = await self.get_offer(int(modal.offer_id))
            if not offer:
                await _send("This negotiation is no longer available.")
                return
            buying_uid = int(offer.get("buying_user_id") or 0)
            sender_uid = int(reply_message.author.id) if reply_message is not None else (int(interaction.user.id) if interaction is not None else 0)
            if sender_uid != buying_uid:
                await _send("Only the buying manager can submit a higher offer.")
                return
            if str(offer.get("kind") or "") != "bot_offer":
                await _send("This action is only available for bot transfer fee negotiations.")
                return
            if str(offer.get("stage") or "") == "contract" or str(offer.get("status") or "") in ("agreed", "completed", "cancelled", "expired"):
                await _send("This fee negotiation is no longer active.")
                return

            if raw_msg is None:
                raw_msg = str(getattr(modal, "fee", None).value if modal is not None else "").strip()
            raw_msg = str(raw_msg or "").strip()
            meta_early = {}
            try:
                meta_early = json.loads(offer.get("meta_json") or "{}")
            except Exception:
                meta_early = {}
            prev_fee = int(offer.get("fee") or meta_early.get("offer_fee") or meta_early.get("asking_fee") or 0)

            # Extract fee from NL if present; otherwise keep previous fee as context.
            explicit_fee = self._parse_int_money(raw_msg)
            if explicit_fee is None or explicit_fee <= 0:
                for _m in re.finditer(r"([€£$]?\s*\d[\d,.]*\s*(?:[kmb]|million|mil|thousand|billion|bn)?)", raw_msg, re.I):
                    _v = money_to_int(str(_m.group(1) or ""))
                    if _v is not None and _v >= 1000:
                        explicit_fee = int(_v)
                        break
            fee_was_explicit = bool(explicit_fee and explicit_fee > 0)
            new_fee = int(explicit_fee) if fee_was_explicit else (prev_fee if prev_fee > 0 else 0)

            # Manager walkaway/end intent (reply-based flow)
            try:
                from services.llm_service import LLMService as _LLMService
                _manager_ended = bool(_LLMService._detect_manager_end_intent(raw_msg))
            except Exception:
                _manager_ended = False
            if _manager_ended and not (fee_was_explicit and new_fee > prev_fee):
                meta_end = dict(meta_early) if isinstance(meta_early, dict) else {}
                meta_end.pop("pending_reply_message_id", None)
                meta_end["ended_reason"] = "manager_walked_away"
                now_end = utc_now_iso()
                await self.bot.db.execute(
                    "UPDATE transfer_offers SET status='cancelled', stage='ended', meta_json=?, updated_at=? WHERE id=?",
                    (_safe_meta_json(meta_end), now_end, int(offer.get("id"))),
                )
                await _send("Negotiation ended. You walked away from this bot transfer negotiation.")
                return

            season_id = str(offer.get("season_id") or "")
            season = await self.bot.season_service.get_season(season_id) if season_id else None
            season_year = int((season or {}).get("season_year") or 2026)
            buying_team_id = int(offer.get("buying_team_api_id") or 0)
            buying_team_name = str(offer.get("buying_team_name") or "Buying club")
            selling_team_id = int(offer.get("selling_team_api_id") or 0)
            selling_team_name = str(offer.get("selling_team_name") or "Selling club")
            player_api_id = int(offer.get("player_api_id") or 0)

            # bot transfer limit guard
            used = await self.market.get_bot_transfer_count(season_id, buying_team_id) if season_id else 0
            if used >= 2:
                await _send(f"**{buying_team_name}** has used {used}/2 bot transfers this season. You hit max bot transfers available.")
                return

            player = await self.market.find_player_in_team(selling_team_id, str(offer.get("player_name") or ""), season_year)
            if not player or int(player.get("api_id") or 0) != player_api_id:
                # fallback by api_id from DB
                row = await self.bot.db.fetchone(
                    "SELECT * FROM players WHERE api_id=? AND season=? ORDER BY updated_at DESC LIMIT 1",
                    (player_api_id, season_year),
                )
                player = dict(row) if row else None
            if not player:
                await _send("Could not load this player for re-evaluation. Please start a new `/botnego`.")
                return

            player = await self._enrich_player_for_llm(player, season_year=season_year)
            val = self.market.value_player(player)
            if new_fee <= 0:
                new_fee = int(getattr(val, "asking_fee", 0) or getattr(val, "fair_fee", 0) or prev_fee or 0)
            # If manager's message is an acceptance/deal with no explicit new fee, treat as accepting asking price.
            if not fee_was_explicit:
                try:
                    from services.llm_service import LLMService as _LLMService
                    if _LLMService._detect_acceptance_intent(raw_msg):
                        new_fee = int(getattr(val, "asking_fee", 0) or getattr(val, "fair_fee", 0) or new_fee or prev_fee or 0)
                except Exception:
                    pass

            llm = getattr(self.bot, "llm_service", None)
            if not (llm and getattr(llm, "enabled", False)):
                await _send("Bot fee negotiation requires LLM, but the LLM is not enabled. Set `LLM_API_KEY` on the host and restart the bot.")
                return

            meta = {}
            try:
                meta = json.loads(offer.get("meta_json") or "{}")
            except Exception:
                meta = {}

            prev_round = int(meta.get("fee_round") or meta.get("round") or 1)
            round_no = prev_round + 1
            prev_pressure = int(meta.get("fee_pressure") or offer.get("pressure") or 0)
            fee_history = list(meta.get("fee_history") or [])

            decision = None
            last_err = None
            try:
                llm_decision = await llm.negotiate_fee(
                    player=player,
                    valuation=val.__dict__,
                    offer_fee=int(new_fee),
                    buying_team_name=str(buying_team_name),
                    selling_team_name=str(selling_team_name),
                    round_no=round_no,
                    previous_pressure=prev_pressure,
                    max_pressure=10,
                    user_message=raw_msg,
                    history=fee_history,
                )
                if isinstance(llm_decision, dict) and str(llm_decision.get("message") or "").strip():
                    decision = {
                        "accept": bool(llm_decision.get("accepted")),
                        "walked_away": bool(llm_decision.get("walked_away")),
                        "reason": str(llm_decision.get("message") or "").strip(),
                        "pressure": int(llm_decision.get("pressure") or prev_pressure),
                        "llm": True,
                    }
                    if decision["pressure"] >= 10:
                        decision["walked_away"] = True
                        decision["accept"] = False
                    if decision["walked_away"]:
                        decision["accept"] = False
                else:
                    last_err = "empty_or_invalid_decision"
            except Exception as e:
                last_err = str(e)
                logger.exception("LLM fee negotiation failed (botnego counter) offer_id=%s", offer.get("id"))

            if not isinstance(decision, dict):
                await _send(f"I couldn't get a valid LLM negotiation decision right now. Please retry. ({str(last_err or getattr(llm, 'last_error', None) or 'unknown')[:160]})")
                return

            _fee_ratio = float(new_fee) / max(1, int(val.min_accept_fee or val.market_value or 1))
            if "pressure" in decision:
                _fee_pressure = max(0, min(10, int(decision.get("pressure") or 0)))
            else:
                _fee_pressure = 0 if decision.get("accept") else min(10, max(2, int(round((1.0 - min(1.2, _fee_ratio)) * 10))))
            _fee_pressure = max(prev_pressure, _fee_pressure)
            _fee_bar = negotiation_pressure_bar(_fee_pressure, 10)
            decision["pressure"] = _fee_pressure
            decision["pressure_bar"] = _fee_bar

            min_accept_fee = int(getattr(val, "min_accept_fee", 0) or 0)
            if min_accept_fee <= 0:
                min_accept_fee = int(getattr(val, "market_value", 0) or 0)
            fee_too_low = bool(min_accept_fee > 0 and int(new_fee) < int(min_accept_fee))
            llm_rejected = bool(decision.get("walked_away")) or (not bool(decision.get("accept")))

            now = utc_now_iso()
            if fee_too_low or llm_rejected:
                decision["accept"] = False
                decision["walked_away"] = bool(decision.get("walked_away")) and not fee_too_low
                decision["forced_proceed_to_contract"] = False
                llm_fee_msg = _clean_llm_user_text(decision.get("reason") or "") or None
                if fee_too_low:
                    refusal = (
                        f"{_fee_bar}\n\n"
                        f"**{selling_team_name}** refuse to sell **{player.get('name')}** for {fmt_money(new_fee)}. "
                        f"That offer is below the minimum acceptable fee of {fmt_money(min_accept_fee)} "
                        f"(market value {fmt_money(getattr(val, 'market_value', 0) or 0)})."
                    )
                    if llm_rejected and llm_fee_msg:
                        refusal = llm_fee_msg + "\n\n" + refusal
                    llm_fee_msg = refusal
                if not llm_fee_msg:
                    llm_fee_msg = f"{_fee_bar}\n\n**{selling_team_name}** rejected the offer for **{player.get('name')}**."

                fee_history.append({"role": "user", "content": raw_msg[:1500]})
                fee_history.append({"role": "assistant", "content": str(decision.get("reason") or llm_fee_msg or "")[:1500]})
                meta.update({
                    "valuation": val.__dict__,
                    "decision": decision,
                    "fee_pressure": _fee_pressure,
                    "min_accept_fee": min_accept_fee,
                    "fee_round": round_no,
                    "fee_history": fee_history[-20:],
                    "last_fee_offer": int(new_fee),
                })
                await self.bot.db.execute(
                    "UPDATE transfer_offers SET fee=?, status='rejected', stage='club_offer', pressure=?, meta_json=?, updated_at=? WHERE id=?",
                    (int(new_fee), int(_fee_pressure), _safe_meta_json(meta), now, int(offer.get("id"))),
                )
                club_walked_away = bool(decision.get("walked_away")) and not fee_too_low
                if club_walked_away:
                    meta.pop("pending_reply_message_id", None)
                    meta["ended_reason"] = "club_walked_away"
                    await self.bot.db.execute(
                        "UPDATE transfer_offers SET status='cancelled', stage='ended', fee=?, pressure=?, meta_json=?, updated_at=? WHERE id=?",
                        (int(new_fee), int(_fee_pressure), _safe_meta_json(meta), utc_now_iso(), int(offer.get("id"))),
                    )
                    await _send(llm_fee_msg[:3900])
                    return

                prompt = f"{llm_fee_msg[:3500]}\n\nReply to this message with a higher fee offer, or type `walk away` to end negotiations."
                sent = await _send(prompt)
                if getattr(sent, "id", None):
                    meta["pending_reply_message_id"] = int(sent.id)
                    await self.bot.db.execute("UPDATE transfer_offers SET meta_json=?, updated_at=? WHERE id=?", (_safe_meta_json(meta), utc_now_iso(), int(offer.get("id"))))
                return

            # Accepted - proceed to contract negotiation
            decision["accept"] = True
            decision["walked_away"] = False
            decision["forced_proceed_to_contract"] = False
            llm_fee_msg = _clean_llm_user_text(decision.get("reason") or "") or None

            fee_history.append({"role": "user", "content": raw_msg[:1500]})
            fee_history.append({"role": "assistant", "content": str(decision.get("reason") or llm_fee_msg or "")[:1500]})

            demand = self.market.contract_demand(val, player)
            contract_meta = {
                "valuation": val.__dict__,
                "decision": decision,
                "demand": demand,
                "contract_round": 0,
                "pressure": 0,
                "fee_pressure": _fee_pressure,
                "fee_round": round_no,
                "fee_history": fee_history[-20:],
                "last_fee_offer": int(new_fee),
            }
            await self.bot.db.execute(
                "UPDATE transfer_offers SET fee=?, status='negotiating', stage='contract', pressure=?, meta_json=?, updated_at=? WHERE id=?",
                (int(new_fee), 0, json.dumps(contract_meta), now, int(offer.get("id"))),
            )

            view = ContractNegView(self, int(offer.get("id")))
            contract_opening = None
            last_open_err = None
            for _attempt in range(2):
                try:
                    contract_opening = await llm.generate_contract_opening(
                        player=player,
                        demand=demand,
                        valuation=val.__dict__,
                        buying_team_name=str(buying_team_name),
                        selling_team_name=str(selling_team_name),
                        is_free_agent=False,
                        scenario="contract_after_fee_agreed",
                    )
                    if contract_opening:
                        break
                    last_open_err = "empty_opening"
                except Exception as e:
                    last_open_err = str(e)
                    logger.exception("LLM contract opening failed (botnego counter) attempt=%s offer_id=%s", _attempt + 1, offer.get("id"))

            contract_opening = _clean_llm_user_text(contract_opening) if contract_opening else None
            if not contract_opening:
                _oe = last_open_err or getattr(llm, "last_error", None) or "empty_opening"
                await _send(f"I couldn't generate the contract opening message right now. Please try again. ({str(_oe)[:160]})")
                return

            contract_meta["history"] = [{"role": "assistant", "content": contract_opening[:3000]}]
            parts = []
            if llm_fee_msg:
                parts.append(llm_fee_msg)
                parts.append(f"**Fee agreed:** {fmt_money(new_fee)}")
            parts.append(contract_opening)
            parts.append("Reply to this message with your contract offer (wage, role, signing bonus, years).")
            accept_desc = "\n\n".join(parts)
            sent = await _send(accept_desc)
            if getattr(sent, "id", None):
                contract_meta["pending_reply_message_id"] = int(sent.id)
            await self.bot.db.execute(
                "UPDATE transfer_offers SET meta_json=?, updated_at=? WHERE id=?",
                (_safe_meta_json(contract_meta), now, int(offer.get("id"))),
            )

        except Exception as e:
            _oid = 0
            try:
                _oid = int(offer.get("id") or 0) if isinstance(offer, dict) else int(getattr(modal, "offer_id", 0) or 0)
            except Exception:
                _oid = 0
            logger.exception("handle_bot_fee_counter_submit failed offer_id=%s", _oid)
            try:
                msg = "I couldn't process that reply right now. Please try again."
                if reply_message is not None:
                    await reply_message.reply(content=msg, mention_author=False)
                elif interaction is not None:
                    if not interaction.response.is_done():
                        await interaction.response.send_message(content=msg, ephemeral=False)
                    else:
                        await interaction.followup.send(content=msg, ephemeral=False)
            except Exception:
                pass

    async def _resolve_active_season(self, interaction: discord.Interaction, league_key: str | None):
        season = await self.bot.season_service.get_active_season(interaction.guild_id, league_key=league_key)
        return season

    async def _resolve_buying_team_for_user(self, interaction: discord.Interaction, league_key: str | None):
        team = await self.bot.season_service.get_user_team_in_active_season(interaction.guild_id, interaction.user.id, league_key=league_key)
        return team

    async def _resolve_buying_team_and_season(self, interaction: discord.Interaction, league_key: str | None):
        """Resolve the manager's claimed team and the season context. Falls back across leagues/seasons."""
        season = await self._resolve_active_season(interaction, league_key)
        buying_team = await self._resolve_buying_team_for_user(interaction, league_key=(season.get("league_key") if season else league_key))
        if not buying_team and league_key:
            buying_team = await self._resolve_buying_team_for_user(interaction, None)
        if buying_team:
            _sid = buying_team.get("season_id")
            team_season = buying_team.get("_season") or (await self.bot.season_service.get_season(str(_sid)) if _sid else None)
            if team_season:
                season = team_season
        return buying_team, season

    async def _find_season_team_by_name(self, season_id: str, team_name: str) -> dict[str, Any] | None:
        q = (team_name or "").strip().lower()
        if not q:
            return None
        rows = await self.bot.db.fetchall("SELECT * FROM season_teams WHERE season_id=?", (str(season_id),))
        cands = []
        for r in rows:
            d = dict(r)
            name = str(d.get("team_name") or "").lower()
            short = str(d.get("short_name") or "").lower()
            score = 0
            if q == name or q == short:
                score = 3
            elif name.startswith(q) or q in name:
                score = 2
            elif q in short:
                score = 1
            if score:
                d["_score"] = score
                cands.append(d)
        cands.sort(key=lambda x: (-x["_score"], x.get("team_name") or ""))
        return cands[0] if cands else None

    async def _find_season_team_by_name_any(self, guild_id: int | None, team_name: str, *, prefer_season_id: str | None = None, league_key: str | None = None) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """Find a season_team by name, searching preferred season first then all active/any seasons. Returns (team, season)."""
        if prefer_season_id:
            t = await self._find_season_team_by_name(str(prefer_season_id), team_name)
            if t:
                s = await self.bot.season_service.get_season(str(prefer_season_id))
                return t, s
        seasons = await self.bot.season_service.list_seasons(guild_id=guild_id, status="active")
        if league_key:
            seasons = [s for s in seasons if str(s.get("league_key")) == str(league_key)]
        if not seasons and guild_id is not None:
            seasons = await self.bot.season_service.list_seasons(guild_id=None, status="active")
            if league_key:
                seasons = [s for s in seasons if str(s.get("league_key")) == str(league_key)]
        if not seasons:
            seasons = await self.bot.season_service.list_seasons(guild_id=guild_id, status=None)
            if league_key:
                seasons = [s for s in seasons if str(s.get("league_key")) == str(league_key)]
        for s in seasons:
            sid = str(s.get("id"))
            if prefer_season_id and sid == str(prefer_season_id):
                continue
            t = await self._find_season_team_by_name(sid, team_name)
            if t:
                return t, s
        return None, None

    async def _enrich_player_for_llm(self, player: dict[str, Any] | None, *, season_year: int | None = None) -> dict[str, Any]:
        """Merge DB row so OVR/POT/name/age/position are present for LLM prompts."""
        p = dict(player or {})
        api_id = int(p.get("api_id") or 0)
        if api_id <= 0:
            return p
        row = None
        try:
            if season_year is not None:
                row = await self.bot.db.fetchone(
                    "SELECT api_id,name,age,position,detailed_position,overall,potential,height_cm,weight_kg,nationality,market_value,wage,status,team_api_id,season FROM players WHERE api_id=? AND season=? LIMIT 1",
                    (api_id, int(season_year)),
                )
            if not row:
                row = await self.bot.db.fetchone(
                    "SELECT api_id,name,age,position,detailed_position,overall,potential,height_cm,weight_kg,nationality,market_value,wage,status,team_api_id,season FROM players WHERE api_id=? ORDER BY season DESC, updated_at DESC LIMIT 1",
                    (api_id,),
                )
        except Exception:
            logger.exception("Failed to enrich player for LLM api_id=%s", api_id)
            row = None
        if row:
            d = dict(row)
            # DB is source of truth for identity/stats; keep any non-None fields already present.
            merged = {**d, **{k: v for k, v in p.items() if v is not None}}
            p = merged
        # Normalize OVR/POT to ints
        for k in ("overall", "potential"):
            try:
                if p.get(k) is not None and str(p.get(k)).strip() != "":
                    p[k] = int(round(float(p.get(k))))
            except Exception:
                pass
        return p

    def _parse_int_money(self, v: Any) -> int | None:
        if v is None:
            return None
        if isinstance(v, int):
            return v
        return money_to_int(str(v))

    @app_commands.command(name="botnego", description="Make a transfer offer to a bot/unclaimed team (FC27-style)")
    @app_commands.describe(team_name="Bot team name (must be unclaimed)", player_name="Player name in that team", fee="Transfer fee (e.g. 25000000 or 25M)")
    @app_commands.choices(league=LEAGUE_CHOICES)
    async def botoffer(self, interaction: discord.Interaction, team_name: str, player_name: str, fee: str, league: app_commands.Choice[str] | None = None):
        await interaction.response.defer(ephemeral=False)
        try:
            league_key = league.value if league else None
            buying_team, season = await self._resolve_buying_team_and_season(interaction, league_key)
            if not buying_team:
                await interaction.followup.send(content="You must claim a team first with `/claim` to make bot offers.", ephemeral=False)
                return
            if not season:
                _sid = buying_team.get("season_id")
                season = buying_team.get("_season") or (await self.bot.season_service.get_season(str(_sid)) if _sid else None)
            if not season:
                await interaction.followup.send(content="No active season found. Create one with `/season create`.", ephemeral=False)
                return
            season_id = str(season.get("id"))
            season_year = int(season.get("season_year") or 2026)
            buying_team_id = int(buying_team.get("team_api_id"))
            buying_team_name = str(buying_team.get("team_name"))

            selling_team = await self._find_season_team_by_name(season_id, team_name)
            selling_season = season
            if not selling_team:
                selling_team, selling_season = await self._find_season_team_by_name_any(interaction.guild_id, team_name, prefer_season_id=season_id, league_key=league_key)
            if not selling_team:
                await interaction.followup.send(content=f"Could not find team `{team_name}`. Check the team name and try again.", ephemeral=False)
                return
            if selling_season:
                selling_sid = str(selling_season.get("id"))
                buying_sid = str((buying_team or {}).get("season_id") or season_id)
                # Prefer keeping buying team's season context when they differ (budget checks rely on it)
                if not buying_team or selling_sid == buying_sid:
                    season = selling_season
                    season_id = selling_sid
                    season_year = int(season.get("season_year") or 2026)
                else:
                    # keep buying team season; selling team came from another season - still usable but rare
                    season_id = buying_sid
                    season = (buying_team or {}).get("_season") or await self.bot.season_service.get_season(buying_sid) or season
            selling_team_id = int(selling_team.get("team_api_id"))
            selling_team_name = str(selling_team.get("team_name"))
            if selling_team.get("manager_user_id") is not None:
                await interaction.followup.send(content=f"**{selling_team_name}** is claimed by a manager. `/botnego` is only for unclaimed bot teams. Use `/askaboutplayer` or `/contractneg`.", ephemeral=False)
                return
            if selling_team_id == buying_team_id:
                await interaction.followup.send(content="You cannot make an offer to your own team.", ephemeral=False)
                return

            # bot transfer limit
            used = await self.market.get_bot_transfer_count(season_id, buying_team_id)
            if used >= 2:
                await interaction.followup.send(content=f"**{buying_team_name}** has used {used}/2 bot transfers this season. You hit max bot transfers available.", ephemeral=False)
                return

            player = await self.market.find_player_in_team(selling_team_id, player_name, season_year)
            if not player:
                await interaction.followup.send(content=f"Could not find `{player_name}` in **{selling_team_name}**.", ephemeral=False)
                return

            offer_fee = self._parse_int_money(fee)
            if offer_fee is None or offer_fee <= 0:
                await interaction.followup.send(content="Enter a valid fee like `25000000`, `25M`, or `€25M`.", ephemeral=False)
                return

            player = await self._enrich_player_for_llm(player, season_year=season_year)
            val = self.market.value_player(player)

            decision = None
            llm = getattr(self.bot, "llm_service", None)
            if not (llm and getattr(llm, "enabled", False)):
                await interaction.followup.send(
                    content="Bot fee negotiation is configured to use LLM only, but the LLM is not enabled on this bot. Set `LLM_API_KEY` on the host and restart the bot.",
                    ephemeral=False,
                )
                return

            last_err = None
            botnego_fee_history: list[dict[str, str]] = []
            for _attempt in range(1):
                try:
                    llm_decision = await llm.negotiate_fee(
                        player=player,
                        valuation=val.__dict__,
                        offer_fee=int(offer_fee),
                        buying_team_name=str(buying_team_name),
                        selling_team_name=str(selling_team_name),
                        round_no=1,
                        previous_pressure=0,
                        max_pressure=10,
                        user_message=f"I offer {fmt_money(int(offer_fee))} for {player.get('name')}.",
                        history=botnego_fee_history,
                    )
                    if isinstance(llm_decision, dict) and str(llm_decision.get("message") or "").strip():
                        decision = {
                            "accept": bool(llm_decision.get("accepted")),
                            "walked_away": bool(llm_decision.get("walked_away")),
                            "reason": str(llm_decision.get("message") or "").strip(),
                            "pressure": int(llm_decision.get("pressure") or 0),
                            "llm": True,
                        }
                        if decision["pressure"] >= 10:
                            decision["walked_away"] = True
                            decision["accept"] = False
                        if decision["walked_away"]:
                            decision["accept"] = False
                        break
                    last_err = "empty_or_invalid_decision"
                except Exception as e:
                    last_err = str(e)
                    logger.exception("LLM fee negotiation decision failed (botnego) attempt=%s player=%s", _attempt + 1, player.get("name"))

            if not isinstance(decision, dict):
                # Retry with the same Prompt #1 method (no ad-hoc prompt). negotiate_fee already has internal fallbacks.
                logger.warning("LLM fee negotiation returned no structured result; retrying negotiate_fee (botnego) player=%s err=%s", player.get("name"), last_err)
                try:
                    llm_decision = await llm.negotiate_fee(
                        player=player,
                        valuation=val.__dict__,
                        offer_fee=int(offer_fee),
                        buying_team_name=str(buying_team_name),
                        selling_team_name=str(selling_team_name),
                        round_no=1,
                        previous_pressure=0,
                        max_pressure=10,
                        user_message=f"I offer {fmt_money(int(offer_fee))} for {player.get('name')}.",
                        history=botnego_fee_history,
                    )
                    if isinstance(llm_decision, dict) and str(llm_decision.get("message") or "").strip():
                        decision = {
                            "accept": bool(llm_decision.get("accepted")),
                            "walked_away": bool(llm_decision.get("walked_away")),
                            "reason": str(llm_decision.get("message") or "").strip(),
                            "pressure": int(llm_decision.get("pressure") or 0),
                            "llm": True,
                        }
                        if decision["pressure"] >= 10:
                            decision["walked_away"] = True
                            decision["accept"] = False
                        if decision["walked_away"]:
                            decision["accept"] = False
                except Exception as e:
                    last_err = str(e)
                    logger.exception("LLM fee negotiation retry failed (botnego) player=%s", player.get("name"))

            if not isinstance(decision, dict):
                last_err = last_err or getattr(llm, "last_error", None) or "empty_or_invalid_decision"
                logger.warning("LLM fee negotiation failed after all fallbacks (botnego) player=%s err=%s", player.get("name"), last_err)
                await interaction.followup.send(
                    content=f"I couldn't get a valid LLM negotiation decision right now. Please retry your offer. ({str(last_err)[:160]})",
                    ephemeral=False,
                )
                return

            _botnego_user_msg = f"I offer {fmt_money(int(offer_fee))} for {player.get('name')}."
            botnego_fee_history.append({"role": "user", "content": _botnego_user_msg[:1500]})
            botnego_fee_history.append({"role": "assistant", "content": str(decision.get("reason") or "")[:1500]})

            _fee_ratio = float(offer_fee) / max(1, int(val.min_accept_fee or val.market_value or 1))
            if "pressure" in decision:
                _fee_pressure = max(0, min(10, int(decision.get("pressure") or 0)))
            else:
                if decision.get("accept"):
                    _fee_pressure = 0 if _fee_ratio >= 1.15 else 1
                elif _fee_ratio < 0.50:
                    _fee_pressure = 10
                elif _fee_ratio < 0.70:
                    _fee_pressure = 8
                elif _fee_ratio < 0.85:
                    _fee_pressure = 6
                elif _fee_ratio < 1.00:
                    _fee_pressure = 4
                else:
                    _fee_pressure = 2
            _fee_pressure = max(0, min(10, int(_fee_pressure)))
            _fee_bar = negotiation_pressure_bar(_fee_pressure, 10)
            decision["pressure"] = _fee_pressure
            decision["pressure_bar"] = _fee_bar

            # Enforce minimum acceptable fee (DB/valuation is source of truth).
            min_accept_fee = int(getattr(val, "min_accept_fee", 0) or 0)
            if min_accept_fee <= 0:
                min_accept_fee = int(getattr(val, "market_value", 0) or 0)
            fee_too_low = bool(min_accept_fee > 0 and int(offer_fee) < int(min_accept_fee))
            llm_rejected = bool(decision.get("walked_away")) or (not bool(decision.get("accept")))

            now = utc_now_iso()
            if fee_too_low or llm_rejected:
                decision["accept"] = False
                # Respect LLM walkaway if it happened; otherwise it's a rejection/refusal.
                decision["walked_away"] = bool(decision.get("walked_away")) and not fee_too_low
                decision["forced_proceed_to_contract"] = False
                status = "rejected"
                llm_fee_msg = _clean_llm_user_text(decision.get("reason") or "") or None
                if fee_too_low:
                    refusal = (
                        f"{_fee_bar}\n\n"
                        f"**{selling_team_name}** refuse to sell **{player.get('name')}** for {fmt_money(offer_fee)}. "
                        f"That offer is below the minimum acceptable fee of {fmt_money(min_accept_fee)} "
                        f"(market value {fmt_money(getattr(val, 'market_value', 0) or 0)})."
                    )
                    if llm_rejected and llm_fee_msg:
                        refusal = llm_fee_msg + "\n\n" + refusal
                    llm_fee_msg = refusal
                if not llm_fee_msg:
                    llm_fee_msg = f"{_fee_bar}\n\n**{selling_team_name}** rejected the offer for **{player.get('name')}**."
                rej_meta = {
                    "valuation": val.__dict__,
                    "decision": decision,
                    "fee_pressure": _fee_pressure,
                    "min_accept_fee": min_accept_fee,
                    "fee_round": 1,
                    "fee_history": botnego_fee_history[-20:],
                    "last_fee_offer": int(offer_fee),
                }
                rej_cur = await self.bot.db.execute(
                    """INSERT INTO transfer_offers(season_id,guild_id,channel_id,kind,status,buying_user_id,buying_team_api_id,buying_team_name,selling_team_api_id,selling_team_name,selling_manager_user_id,player_api_id,player_name,fee,stage,round,pressure,meta_json,created_at,updated_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,NULL,?,?,?, 'club_offer',0,0,?, ?,?)""",
                    (season_id, interaction.guild_id, interaction.channel_id, "bot_offer", status, interaction.user.id, buying_team_id, buying_team_name, selling_team_id, selling_team_name, int(player.get("api_id")), str(player.get("name")), int(offer_fee), _safe_meta_json(rej_meta), now, now),
                )
                rej_offer_id = int(getattr(rej_cur, "lastrowid", 0) or 0)
                prompt = f"{llm_fee_msg[:3500]}\n\nReply to this message with a higher fee offer, or type `walk away` to end negotiations."
                sent = await interaction.followup.send(content=prompt[:3900], ephemeral=False, wait=True)
                if rej_offer_id > 0 and getattr(sent, "id", None):
                    rej_meta["pending_reply_message_id"] = int(sent.id)
                    await self.bot.db.execute("UPDATE transfer_offers SET meta_json=?, updated_at=? WHERE id=?", (_safe_meta_json(rej_meta), utc_now_iso(), rej_offer_id))
                return

            decision["accept"] = True
            decision["walked_away"] = False
            decision["forced_proceed_to_contract"] = False
            status = "negotiating"
            cur = await self.bot.db.execute(
                """INSERT INTO transfer_offers(season_id,guild_id,channel_id,kind,status,buying_user_id,buying_team_api_id,buying_team_name,selling_team_api_id,selling_team_name,selling_manager_user_id,player_api_id,player_name,fee,stage,round,pressure,meta_json,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,NULL,?,?,?, 'club_offer',0,0,?, ?,?)""",
                (season_id, interaction.guild_id, interaction.channel_id, "bot_offer", status, interaction.user.id, buying_team_id, buying_team_name, selling_team_id, selling_team_name, int(player.get("api_id")), str(player.get("name")), int(offer_fee), json.dumps({"valuation": val.__dict__, "decision": decision, "fee_pressure": _fee_pressure}), now, now),
            )
            offer_id = cur.lastrowid

            llm_fee_msg = _clean_llm_user_text(decision.get("reason") or "") or None

            # accepted -> start contract negotiation
            demand = self.market.contract_demand(val, player)
            contract_meta = {
                "valuation": val.__dict__, "decision": decision, "demand": demand,
                "contract_round": 0, "pressure": 0, "fee_pressure": _fee_pressure,
                "fee_history": botnego_fee_history[-20:], "last_fee_offer": int(offer_fee),
            }
            await self.bot.db.execute(
                "UPDATE transfer_offers SET status='negotiating', stage='contract', meta_json=?, updated_at=? WHERE id=?",
                (json.dumps(contract_meta), utc_now_iso(), int(offer_id)),
            )
            view = ContractNegView(self, int(offer_id))
            p = player
            contract_opening = None
            last_open_err = None
            for _attempt in range(2):
                try:
                    contract_opening = await llm.generate_contract_opening(
                        player=player,
                        demand=demand,
                        valuation=val.__dict__,
                        buying_team_name=str(buying_team_name),
                        selling_team_name=str(selling_team_name),
                        is_free_agent=False,
                        scenario="contract_after_fee_agreed",
                    )
                    if contract_opening:
                        break
                    last_open_err = "empty_opening"
                except Exception as e:
                    last_open_err = str(e)
                    logger.exception("LLM contract opening failed (botnego) attempt=%s offer_id=%s", _attempt + 1, offer_id)

            if not contract_opening:
                # Retry using the same Prompt #3 path (no ad-hoc prompt).
                for _attempt in range(2):
                    try:
                        contract_opening = await llm.generate_contract_opening(
                            player=player,
                            demand=demand,
                            valuation=val.__dict__,
                            buying_team_name=str(buying_team_name),
                            selling_team_name=str(selling_team_name),
                            is_free_agent=False,
                            scenario="contract_after_fee_agreed",
                        )
                        if contract_opening:
                            break
                        last_open_err = last_open_err or "empty_opening"
                    except Exception as e:
                        last_open_err = str(e)
                        logger.exception("LLM contract opening retry failed (botnego) attempt=%s offer_id=%s", _attempt + 1, offer_id)
                if not contract_opening:
                    await self.bot.db.execute(
                        "UPDATE transfer_offers SET status='cancelled', stage='ended', updated_at=? WHERE id=?",
                        (utc_now_iso(), int(offer_id)),
                    )
                    logger.warning("LLM contract opening failed (botnego, no deterministic fallback) offer_id=%s err=%s", offer_id, last_open_err)

            contract_opening = _clean_llm_user_text(contract_opening) if contract_opening else None
            if not contract_opening:
                _oe = last_open_err or getattr(llm, "last_error", None) or "empty_opening"
                await interaction.followup.send(
                    content=f"I couldn't generate the contract opening message right now. Please try again. ({str(_oe)[:160]})",
                    ephemeral=False,
                )
                return

            # Seed conversation history for contract stage
            contract_meta["history"] = [{"role": "assistant", "content": contract_opening[:3000]}]
            parts = []
            if llm_fee_msg:
                parts.append(llm_fee_msg)
                parts.append(f"**Fee agreed:** {fmt_money(offer_fee)}")
            parts.append(contract_opening)
            parts.append("Reply to this message with your contract offer (wage, role, signing bonus, years).")
            accept_desc = "\n\n".join(parts)
            sent = await interaction.followup.send(content=accept_desc[:3900], ephemeral=False, wait=True)
            if getattr(sent, "id", None):
                contract_meta["pending_reply_message_id"] = int(sent.id)
            await self.bot.db.execute(
                "UPDATE transfer_offers SET meta_json=?, updated_at=? WHERE id=?",
                (_safe_meta_json(contract_meta), utc_now_iso(), int(offer_id)),
            )
        except Exception:
            logger.exception("botnego command failed")
            try:
                await interaction.followup.send(content="I couldn't complete that bot offer. Please try again - if it keeps failing, check the team/player names and fee format.", ephemeral=False)
            except Exception:
                pass

    async def handle_contract_modal_submit(
        self,
        interaction: discord.Interaction = None,
        modal: ContractOfferModal = None,
        *,
        reply_message: discord.Message | None = None,
        raw_msg: str | None = None,
        offer: dict[str, Any] | None = None,
    ):
        try:
            if interaction is not None and not interaction.response.is_done():
                try:
                    await interaction.response.defer(ephemeral=False)
                except Exception:
                    pass

            async def _send(content: str, *, wait=True):
                content = str(content or "")[:3900]
                try:
                    if reply_message is not None:
                        return await reply_message.reply(content=content, mention_author=False)
                    if interaction is not None:
                        return await interaction.followup.send(content=content, ephemeral=False, wait=wait)
                except Exception:
                    logger.exception("contract send failed")
                return None

            if offer is None and modal is not None:
                offer = await self.get_offer(int(modal.offer_id))
            if not offer:
                await _send("Negotiation not found.")
                return
            buying_uid = int(offer.get("buying_user_id") or 0)
            sender_uid = int(reply_message.author.id) if reply_message is not None else (int(interaction.user.id) if interaction is not None else 0)
            if sender_uid != buying_uid:
                await _send("Only the buying manager can submit this offer.")
                return
            if offer.get("status") not in ("negotiating", "accepted", "countered"):
                await _send("This negotiation is no longer active.")
                return

            meta = {}
            try:
                meta = json.loads(offer.get("meta_json") or "{}")
            except Exception:
                meta = {}
            demand = meta.get("demand") or {}
            valuation = meta.get("valuation") or {}

            if raw_msg is None:
                raw_msg = str(getattr(modal, "offer", None).value if getattr(modal, "offer", None) else "").strip()
            raw_msg = str(raw_msg or "").strip()
            # NLU-first canonical parse (shared across contract flows)
            parsed = self.market.parse_contract_reply(raw_msg) if raw_msg else {}
            wage = parsed.get("wage")
            bonus = parsed.get("signing_bonus")
            role = parsed.get("role")
            years = parsed.get("contract_years")

            # Agreement intent: "we agree", "deal", "accept your offer/counter/terms" etc.
            # Intent is decided by the LLM from user_message (no deterministic agreement shortcut).

            missing: list[str] = []

            _bonus_mentioned = bool(re.search(r"\b(signing\s*bonus|sign[- ]?on\s*bonus|signing\s*fee|sign[- ]?on|upfront|bonus)\b", raw_msg, re.I))
            if bonus is None:
                # If user mentioned bonus but we couldn't parse a value, ask for clarification.
                if _bonus_mentioned and not re.search(r"\b(no|without|zero|none)\b", raw_msg, re.I):
                    _b2 = None
                    for pat in (
                        r"(?:signing\s*bonus|sign[- ]?on\s*bonus|signing\s*fee|sign[- ]?on|upfront|bonus)\s*[:=]?\s*([€£$]?\s*\d[\d,.]*\s*(?:[kmb]|million|mil|thousand|billion|bn)?)",
                        r"([€£$]?\s*\d[\d,.]*\s*(?:[kmb]|million|mil|thousand|billion|bn)?)\s*(?:signing\s*bonus|sign[- ]?on\s*bonus|signing\s*fee|sign[- ]?on|upfront|bonus)\b",
                    ):
                        for _m in re.finditer(pat, raw_msg, re.I):
                            _raw_tok = str(_m.group(1) or "").strip()
                            _v = money_to_int(_raw_tok)
                            if _v is None:
                                continue
                            # Guard: never let duration-like plain small ints (e.g. "3 years") become bonus
                            if not re.search(r"[€£$kmb]|million|mil|thousand|billion|bn", _raw_tok, re.I):
                                if 1 <= int(_v) <= 7:
                                    continue
                                if years is not None and int(_v) == int(years):
                                    continue
                                if 1900 <= int(_v) <= 2100:
                                    continue
                            if years is not None and int(_v) == int(years) and int(_v) <= 7:
                                continue
                            _b2 = int(_v)
                            break
                        if _b2 is not None:
                            break
                    if _b2 is not None:
                        bonus = _b2
                    else:
                        missing.append("signing bonus amount (e.g. 1m signing bonus, or say 'no bonus')")
                else:
                    # No bonus mentioned - treat as no signing bonus
                    bonus = 0

            # If wage missing, try to infer from remaining money tokens not equal to bonus/years
            if wage is None or int(wage) <= 0:
                _nums: list[int] = []
                for _m in re.finditer(r"([€£$]?\s*\d[\d,.]*\s*(?:[kmb]|million|mil|thousand|billion|bn)?)", raw_msg, re.I):
                    _raw_tok = str(_m.group(1) or "").strip()
                    _v = money_to_int(_raw_tok)
                    if _v is None or _v <= 0:
                        continue
                    # Skip duration-like plain small ints and year-like plain numbers
                    if not re.search(r"[€£$kmb]|million|mil|thousand|billion|bn", _raw_tok, re.I):
                        if 1 <= int(_v) <= 7:
                            continue
                        if years is not None and int(_v) == int(years):
                            continue
                        if 1900 <= int(_v) <= 2100:
                            continue
                    if years is not None and int(_v) == int(years) and int(_v) <= 7:
                        continue
                    _nums.append(int(_v))
                if bonus is not None:
                    _nums = [v for v in _nums if int(v) != int(bonus)]
                wage_cands = [v for v in _nums if 1_000 <= v <= 5_000_000]
                if wage_cands:
                    wage = int(min(wage_cands))
                elif _nums:
                    # Prefer plausible wage-like value, never a small duration-like number
                    _fallback = [v for v in _nums if v >= 1_000]
                    if _fallback:
                        wage = int(min(_fallback))
            if wage is None or int(wage) <= 0:
                missing.append("weekly wage (e.g. 200k/wk, 300k per week)")

            if role is None:
                missing.append("role (Crucial/Important/Rotation/Sporadic/Prospect)")
            if years is None:
                missing.append("contract length (e.g. 4 years)")

            # Missing fields are fine - the LLM negotiation call interprets user_message directly.
            # Never block on parsing - LLM handles natural language understanding.
            # Fill missing fields from the manager's last offer/counter/demand as baseline; user_message carries intent.
            offered_is_explicit = (len(missing) == 0)
            if missing:
                _fill = meta.get("last_offer") or meta.get("last_counter") or demand or {}
                if wage is None or int(wage) <= 0:
                    wage = int(_fill.get("wage") or demand.get("wage") or 100_000)
                if role is None:
                    role = str(_fill.get("role") or demand.get("role") or "Rotation")
                if bonus is None:
                    bonus = int(_fill.get("signing_bonus") or demand.get("signing_bonus") or 0)
                if years is None:
                    years = int(_fill.get("contract_years") or demand.get("contract_years") or 3)

            # Safety defaults
            if wage is None or int(wage) <= 0:
                wage = int(demand.get("wage") or 50_000)
            if role is None:
                role = normalize_role(str(demand.get("role") or "Rotation")) or "Rotation"
            if bonus is None:
                bonus = int(demand.get("signing_bonus") or 0)
            if years is None:
                years = int(demand.get("contract_years") or 3)

            wage = int(wage)
            bonus = max(0, int(bonus))
            role = (
                normalize_role(str(role))
                or normalize_role(str(demand.get("role") or ""))
                or "Rotation"
            )
            try:
                years = int(years)
            except Exception:
                years = int(demand.get("contract_years") or 3)
            years = max(1, min(5, years))

            round_no = int(meta.get("contract_round") or 0) + 1
            previous_pressure = max(0, min(10, int(meta.get("pressure") or 0)))
            is_free_agent = bool(meta.get("is_free_agent")) or str(offer.get("kind") or "") == "free_agent_contract" or int(offer.get("selling_team_api_id") or 0) == 9000001

            season_year = int((await self.bot.season_service.get_season(str(offer.get("season_id")) or "") or {}).get("season_year") or 2026)
            player_api_id = int(offer.get("player_api_id") or 0)
            player = await self.market.get_player(player_api_id, season_year) or {}
            # Ensure real player data (OVR/POT/name/age/position) is present for LLM.
            player = await self._enrich_player_for_llm(player, season_year=season_year)
            if not player:
                player = {"api_id": player_api_id, "name": offer.get("player_name")}
            player.setdefault("name", offer.get("player_name"))
            player.setdefault("api_id", player_api_id)

            offered = {"wage": wage, "role": role, "signing_bonus": bonus, "contract_years": years}

            result = None
            llm = getattr(self.bot, "llm_service", None)
            if not (llm and getattr(llm, "enabled", False)):
                await interaction.followup.send(
                    content="Contract negotiation is configured to use LLM only, but the LLM is not enabled on this bot. Set `LLM_API_KEY` on the host and restart the bot.",
                    ephemeral=False,
                )
                return

            last_err = None
            for _attempt in range(1):
                try:
                    llm_decision = await llm.negotiate_contract(
                        player=player,
                        demand=demand,
                        offered=offered,
                        previous_pressure=previous_pressure,
                        max_pressure=10,
                        round_no=int(round_no),
                        is_free_agent=bool(is_free_agent),
                        buying_team_name=str(offer.get("buying_team_name") or ""),
                        selling_team_name=str(offer.get("selling_team_name") or ""),
                        valuation=valuation if isinstance(valuation, dict) else None,
                        scenario="free_agent" if is_free_agent else "contract_after_fee_agreed",
                        user_message=raw_msg,
                        offered_is_explicit=bool(offered_is_explicit),
                        history=meta.get("history") or [],
                        previous_counter=meta.get("last_counter") if isinstance(meta.get("last_counter"), dict) else None,
                        previous_offer=meta.get("last_offer") if isinstance(meta.get("last_offer"), dict) else None,
                        negotiation_stage=str(offer.get("stage") or "contract"),
                    )
                    if isinstance(llm_decision, dict) and str(llm_decision.get("message") or "").strip():
                        result = dict(llm_decision)
                        break
                    last_err = "empty_or_invalid_decision"
                except Exception as e:
                    last_err = str(e)
                    logger.exception("LLM contract negotiation decision failed attempt=%s offer_id=%s", _attempt + 1, offer.get("id"))

            if not isinstance(result, dict):
                _hard = str(getattr(llm, "last_error", "") or "").lower()
                if any(k in _hard for k in ["overall_deadline_exceeded", "exhausted all providers", "llm_disabled"]):
                    last_err = last_err or _hard
                else:
                    # Retry once with the same Prompt #2/#3 method (no ad-hoc prompt).
                    logger.warning("LLM contract negotiation returned no structured result; retrying negotiate_contract offer_id=%s err=%s", offer.get("id"), last_err)
                    try:
                        llm_decision = await llm.negotiate_contract(
                            player=player,
                            demand=demand,
                            offered=offered,
                            previous_pressure=previous_pressure,
                            max_pressure=10,
                            round_no=int(round_no),
                            is_free_agent=bool(is_free_agent),
                            buying_team_name=str(offer.get("buying_team_name") or ""),
                            selling_team_name=str(offer.get("selling_team_name") or ""),
                            valuation=valuation if isinstance(valuation, dict) else None,
                            scenario="free_agent" if is_free_agent else "contract_after_fee_agreed",
                            user_message=raw_msg,
                            offered_is_explicit=bool(offered_is_explicit),
                            history=meta.get("history") or [],
                            previous_counter=meta.get("last_counter") if isinstance(meta.get("last_counter"), dict) else None,
                            previous_offer=meta.get("last_offer") if isinstance(meta.get("last_offer"), dict) else None,
                            negotiation_stage=str(offer.get("stage") or "contract"),
                        )
                        if isinstance(llm_decision, dict) and str(llm_decision.get("message") or "").strip():
                            result = dict(llm_decision)
                        else:
                            last_err = last_err or "empty_or_invalid_decision"
                    except Exception as e:
                        last_err = str(e)
                        logger.exception("LLM contract negotiation retry failed offer_id=%s", offer.get("id"))

            if not isinstance(result, dict):
                last_err = last_err or getattr(llm, "last_error", None) or "empty_or_invalid_decision"
                logger.warning("LLM contract negotiation failed after all fallbacks offer_id=%s err=%s", offer.get("id"), last_err)
                await interaction.followup.send(
                    content=f"I couldn't get a valid LLM negotiation decision right now. Please retry your offer. ({str(last_err)[:160]})",
                    ephemeral=False,
                )
                return

            pressure = max(0, min(10, int(result.get("pressure", previous_pressure) or 0)))
            if bool(result.get("manager_ended")):
                result["manager_ended"] = True
                result["accepted"] = False
                result["walked_away"] = False
                result["counter"] = None
                result["agreed_terms"] = None
            else:
                # LLM decides contract outcome; keep only structural consistency.
                if bool(result.get("walked_away")):
                    result["accepted"] = False
                    result["counter"] = None
                    result["agreed_terms"] = None
            if bool(result.get("accepted")):
                result["walked_away"] = False
                result["counter"] = None
                # Critical guard: never finalize without explicit manager acceptance.
                if not bool(result.get("manager_accepted")):
                    logger.warning(
                        "Blocked unilateral acceptance without manager_accepted offer_id=%s player=%s",
                        offer.get("id"), offer.get("player_name"),
                    )
                    result["accepted"] = False
                    result["agreed_terms"] = None
                    # Keep negotiation alive with a counter.
                    if not isinstance(result.get("counter"), dict):
                        result["counter"] = dict(demand or {})
            # Ensure counter is sane when it's a counter offer
            if not result.get("accepted") and not result.get("walked_away"):
                raw_counter = result.get("counter")
                sanitized = None
                try:
                    if llm and hasattr(llm, "_sanitize_contract_counter"):
                        _san = llm._sanitize_contract_counter(raw_counter, fallback=demand)
                        if isinstance(_san, dict) and _san.get("wage") is not None:
                            sanitized = dict(_san)
                        if sanitized is None and isinstance(raw_counter, dict):
                            merged = dict(demand or {})
                            merged.update({k: v for k, v in raw_counter.items() if v is not None})
                            _san = llm._sanitize_contract_counter(merged, fallback=demand)
                            if isinstance(_san, dict) and _san.get("wage") is not None:
                                sanitized = dict(_san)
                    if sanitized is None and isinstance(raw_counter, dict):
                        # minimal inline sanitize
                        _w = int(raw_counter.get("wage") or demand.get("wage") or 100000)
                        _b = int(raw_counter.get("signing_bonus") or demand.get("signing_bonus") or 0)
                        _y = int(raw_counter.get("contract_years") or demand.get("contract_years") or 3)
                        _r = normalize_role(str(raw_counter.get("role") or demand.get("role") or "Rotation")) or "Rotation"
                        sanitized = {"wage": max(1000, _w), "role": _r, "signing_bonus": max(0, _b), "contract_years": max(1, min(5, _y))}
                except Exception:
                    sanitized = None
                if not isinstance(sanitized, dict):
                    sanitized = {
                        "wage": int(demand.get("wage") or 100000),
                        "role": normalize_role(str(demand.get("role") or "Rotation")) or "Rotation",
                        "signing_bonus": int(demand.get("signing_bonus") or 0),
                        "contract_years": int(demand.get("contract_years") or 3),
                    }
                def _sint(v, default=0):
                    try:
                        if isinstance(v, bool):
                            return int(v)
                        if isinstance(v, (int, float)):
                            return int(v)
                        if isinstance(v, str):
                            vv = v.strip().replace(",", "")
                            if vv.lstrip("-").isdigit():
                                return int(vv)
                        return int(default)
                    except Exception:
                        return int(default)
                _dmd = demand if isinstance(demand, dict) else {}
                _safe_counter = {
                    "wage": max(1000, _sint(sanitized.get("wage"), _sint(_dmd.get("wage"), 100000))),
                    "role": normalize_role(str(sanitized.get("role") or _dmd.get("role") or "Rotation")) or "Rotation",
                    "signing_bonus": max(0, _sint(sanitized.get("signing_bonus"), _sint(_dmd.get("signing_bonus"), 0))),
                    "contract_years": max(1, min(5, _sint(sanitized.get("contract_years"), _sint(_dmd.get("contract_years"), 3)))),
                }
                result["counter"] = _safe_counter
            result["pressure"] = pressure
            bar = negotiation_pressure_bar(pressure, 10)
            result["pressure_bar"] = bar
            raw_msg_out = str(result.get("message") or "").strip()
            cleaned_msg = _clean_llm_user_text(raw_msg_out)
            # Strip any leading pressure bar line from cleaned text; we'll re-add the canonical bar
            cleaned_msg = re.sub(r"^\[Negotiation Pressure:[^\]]*\]\s*", "", cleaned_msg, flags=re.IGNORECASE).strip()
            if not cleaned_msg:
                cleaned_msg = "Negotiation response unavailable."
            msg_out = f"{bar}\n{cleaned_msg}"
            result["message"] = msg_out[:3900]

            meta["contract_round"] = round_no
            meta["pressure"] = pressure
            meta["last_offer"] = offered
            meta["last_counter"] = result.get("counter")
            bar = result.get("pressure_bar") or negotiation_pressure_bar(pressure, 10)

            logger.info(
                "Contract decision offer_id=%s player=%s accepted=%s manager_accepted=%s agent_accepted=%s walked_away=%s manager_ended=%s pressure=%s round=%s",
                offer.get("id"),
                offer.get("player_name"),
                bool(result.get("accepted")),
                bool(result.get("manager_accepted")),
                bool(result.get("agent_accepted")),
                bool(result.get("walked_away")),
                bool(result.get("manager_ended")),
                int(result.get("pressure") or 0),
                round_no,
            )

            _walked = bool(result.get("walked_away"))
            _p_now = int(result.get("pressure") or pressure or 0)
            if _walked and _p_now < 10:
                # User rule: contract negotiations continue until pressure reaches 100%.
                result["walked_away"] = False
                result["accepted"] = False
                _p_now = min(max(int(_p_now), int(meta.get("pressure") or 0)), 9)
                result["pressure"] = _p_now
                pressure = _p_now
                result["pressure_bar"] = negotiation_pressure_bar(_p_now, 10)
                if not isinstance(result.get("counter"), dict):
                    result["counter"] = dict(demand or {})
                _msg_now = str(result.get("message") or "").strip()
                _msg_now = re.sub(r"^\[Negotiation Pressure:[^\]]*\]\s*", "", _msg_now, flags=re.IGNORECASE).strip()
                if not _msg_now:
                    _msg_now = "The player's camp is frustrated, but negotiations remain open. Improve your terms."
                if "walk away" in _msg_now.lower() or "negotiations are over" in _msg_now.lower():
                    _msg_now = re.sub(r"(?i)\b(walk(?:ing)? away|negotiations? (?:are )?over|talks? (?:are )?over|deal is off)\b[^.!\n]*[.!]?", "talks are close to breaking point, but they are still willing to hear an improved offer.", _msg_now)
                result["message"] = f"{result['pressure_bar']}\n{_msg_now}"[:3900]
                bar = result["pressure_bar"]
                meta["pressure"] = _p_now
                meta["last_counter"] = result.get("counter")

            # Persist conversation history for follow-up turns
            hist = meta.get("history")
            if not isinstance(hist, list):
                hist = []
            user_turn = str(raw_msg or "").strip()
            if user_turn:
                hist.append({"role": "user", "content": user_turn[:1500]})
            assistant_turn = str(result.get("message") or "").strip()
            if assistant_turn:
                hist.append({"role": "assistant", "content": assistant_turn[:3000]})
            if len(hist) > 20:
                hist = hist[-20:]
            meta["history"] = hist

            if result.get("manager_ended"):
                meta["ended_reason"] = "manager_ended"
                meta.pop("pending_reply_message_id", None)
                await self.bot.db.execute(
                    "UPDATE transfer_offers SET status='cancelled', stage='ended', meta_json=?, updated_at=? WHERE id=?",
                    (_safe_meta_json(meta), utc_now_iso(), int(offer.get("id"))),
                )
                await _send(str(result.get("message") or "Negotiation ended."))
                return

            if result.get("walked_away"):
                meta["ended_reason"] = "pressure_walkaway"
                meta.pop("pending_reply_message_id", None)
                await self.bot.db.execute(
                    "UPDATE transfer_offers SET status='cancelled', stage='ended', meta_json=?, updated_at=? WHERE id=?",
                    (_safe_meta_json(meta), utc_now_iso(), int(offer.get("id"))),
                )
                await _send(str(result.get("message") or "Negotiation ended."))
                return

            if result.get("accepted"):
                agreed = result.get("agreed_terms") if isinstance(result.get("agreed_terms"), dict) else None
                if not agreed:
                    agreed = offered
                # Ensure required keys
                for _k, _fallback in (("wage", offered.get("wage")), ("role", offered.get("role")), ("signing_bonus", offered.get("signing_bonus")), ("contract_years", offered.get("contract_years"))):
                    if agreed.get(_k) is None:
                        agreed[_k] = _fallback
                meta["agreed_contract"] = agreed
                # finalize transfer before marking completed
                logger.info(
                    "Contract accepted by manager; finalizing offer_id=%s player=%s agreed=%s",
                    offer.get("id"), offer.get("player_name"), agreed,
                )
                fin = await self._finalize_agreed_offer(offer, agreed)
                if fin.get("ok"):
                    meta["finalized_transfer"] = fin.get("transfer")
                    await self.bot.db.execute(
                        "UPDATE transfer_offers SET status='agreed', stage='completed', meta_json=?, updated_at=? WHERE id=?",
                        (_safe_meta_json(meta), utc_now_iso(), int(offer.get("id"))),
                    )
                    logger.info("Transfer finalized offer_id=%s player=%s", offer.get("id"), offer.get("player_name"))
                    extra = fin.get("message", "")
                    base_msg = str(result.get("message") or "")
                    tail = "\n\n" + extra
                    room = 3900 - len(tail)
                    if len(base_msg) > room:
                        base_msg = base_msg[: max(0, room - 3)].rstrip() + "..."
                    meta.pop("pending_reply_message_id", None)
                    await self.bot.db.execute("UPDATE transfer_offers SET meta_json=?, updated_at=? WHERE id=?", (_safe_meta_json(meta), utc_now_iso(), int(offer.get("id"))))
                    await _send((base_msg + tail)[:3900])
                else:
                    meta["finalization_error"] = fin.get("reason")
                    logger.warning(
                        "Transfer finalization pending offer_id=%s player=%s reason=%s",
                        offer.get("id"), offer.get("player_name"), fin.get("reason"),
                    )
                    await self.bot.db.execute(
                        "UPDATE transfer_offers SET status='agreed_pending_finalization', stage='agreed_pending_finalization', meta_json=?, updated_at=? WHERE id=?",
                        (_safe_meta_json(meta), utc_now_iso(), int(offer.get("id"))),
                    )
                    tail = (
                        f"\n\nThe contract is agreed, but the transfer could not be finalized automatically: {fin.get('reason','unknown')}."
                        "\n\nNo player move or budget change was completed by this failed finalization step. Please resolve the issue and retry confirmation."
                    )
                    base_msg = str(result.get("message") or "")
                    room = 3900 - len(tail)
                    if len(base_msg) > room:
                        base_msg = base_msg[: max(0, room - 3)].rstrip() + "..."
                    meta.pop("pending_reply_message_id", None)
                    await self.bot.db.execute("UPDATE transfer_offers SET meta_json=?, updated_at=? WHERE id=?", (_safe_meta_json(meta), utc_now_iso(), int(offer.get("id"))))
                    await _send((base_msg + tail)[:3900])
                return

            # counter
            await self.bot.db.execute(
                "UPDATE transfer_offers SET status='countered', stage='contract', meta_json=?, updated_at=? WHERE id=?",
                (_safe_meta_json(meta), utc_now_iso(), int(offer.get("id"))),
            )
            counter = result.get("counter") or {}
            view = ContractNegView(self, int(offer.get("id")))
            counter_line = ""
            if counter:
                _bar_in_msg = "[Negotiation Pressure:" in str(result.get("message") or "")
                _bar_part = "" if _bar_in_msg else f" • {bar}"
                counter_line = (
                    f"\n\n**Your offer:** {fmt_money(wage)}/wk • {role} • {years} yrs • Signing bonus {fmt_money(bonus)}\n"
                    f"**Counter-demand:** {fmt_money(counter.get('wage'))}/wk • {counter.get('role')} • {counter.get('contract_years')} yrs • Signing bonus {fmt_money(counter.get('signing_bonus'))}\n"
                    f"Round: {round_no}{_bar_part}\n"
                    "Reply to this message with your revised offer, or type `pull out` to end negotiations."
                )
            base_msg = str(result.get("message") or "")
            room = 3900 - len(counter_line)
            if room < 500:
                base_msg = base_msg[:500]
            elif len(base_msg) > room:
                base_msg = base_msg[: max(0, room - 3)].rstrip() + "..."
            sent = await _send((base_msg + counter_line)[:3900])
            if getattr(sent, "id", None):
                meta["pending_reply_message_id"] = int(sent.id)
                await self.bot.db.execute("UPDATE transfer_offers SET meta_json=?, updated_at=? WHERE id=?", (_safe_meta_json(meta), utc_now_iso(), int(offer.get("id"))))

        except Exception as e:
            _oid = 0
            try:
                _oid = int(offer.get("id") or 0) if isinstance(offer, dict) else int(getattr(modal, "offer_id", 0) or 0)
            except Exception:
                _oid = 0
            logger.exception("handle_contract_modal_submit failed offer_id=%s", _oid)
            try:
                err_detail = f"{type(e).__name__}: {str(e)[:220]}"
                msg = f"I couldn't process that reply right now. Please try again.\n\n`{err_detail}`"
                if reply_message is not None:
                    await reply_message.reply(content=msg[:3900], mention_author=False)
                elif interaction is not None:
                    if not interaction.response.is_done():
                        await interaction.response.send_message(content=msg[:3900], ephemeral=False)
                    else:
                        await interaction.followup.send(content=msg[:3900], ephemeral=False)
            except Exception:
                logger.exception("Failed to send negotiation error followup offer_id=%s", _oid)

    async def _finalize_agreed_offer(self, offer: dict[str, Any], contract: dict[str, Any]) -> dict[str, Any]:
        season_id = offer.get("season_id")
        buying_team_id = int(offer.get("buying_team_api_id") or 0)
        selling_team_id = int(offer.get("selling_team_api_id") or 0)
        player_api_id = int(offer.get("player_api_id") or 0)
        fee = int(offer.get("fee") or 0)
        wage = int(contract.get("wage") or 0)
        bonus = int(contract.get("signing_bonus") or 0)
        years = int(contract.get("contract_years") or 0)
        role = contract.get("role")

        # budget check
        if season_id:
            try:
                await self.bot.season_service.ensure_season_budgets(str(season_id))
            except Exception:
                pass
            bt = await self.bot.db.fetchone("SELECT transfer_budget, wage_budget, team_name FROM season_teams WHERE season_id=? AND team_api_id=?", (str(season_id), buying_team_id))
            if bt:
                btd = dict(bt)
                tb = int(btd.get("transfer_budget") or 0)
                wb = int(btd.get("wage_budget") or 0)
                if tb == 0 and wb == 0:
                    try:
                        from services.season_service import default_season_budgets
                        _s = await self.bot.season_service.get_season(str(season_id))
                        _d = default_season_budgets((_s or {}).get("league_key"), btd.get("team_name"))
                        tb = int(_d.get("transfer_budget") or 0)
                        wb = int(_d.get("wage_budget") or 0)
                    except Exception:
                        pass
                total_transfer_cost = int(fee) + int(bonus)
                if total_transfer_cost > tb:
                    return {"ok": False, "reason": f"Insufficient transfer budget ({fmt_money(tb)} available, {fmt_money(total_transfer_cost)} needed for fee+signing bonus)."}
                if wage > wb:
                    return {"ok": False, "reason": f"Insufficient wage budget ({fmt_money(wb)}/wk available, {fmt_money(wage)}/wk needed)."}

        # bot transfer limit count - bot transfers against unclaimed/bot teams count
        is_free_agent_transfer = int(offer.get("selling_team_api_id") or 0) == 9000001 or str(offer.get("kind") or "") == "free_agent_contract"
        is_bot_transfer = (str(offer.get("kind")) == "bot_offer") or ((offer.get("selling_manager_user_id") is None) and not is_free_agent_transfer)
        if is_bot_transfer and season_id:
            used = await self.market.get_bot_transfer_count(str(season_id), buying_team_id)
            if used >= 2:
                return {"ok": False, "reason": "Bot transfer limit reached (2/2) before finalization."}

        # Ensure free agent is still available
        if is_free_agent_transfer:
            srow = await self.bot.season_service.get_season(str(season_id)) if season_id else None
            syear = int((srow or {}).get("season_year") or 2026)
            cur_team = await self.bot.db.fetchone(
                "SELECT team_api_id FROM players WHERE api_id=? AND season=? ORDER BY updated_at DESC LIMIT 1",
                (player_api_id, syear),
            )
            cur_tid = int(dict(cur_team).get("team_api_id") or 0) if cur_team else 0
            if cur_tid != 9000001:
                cur_name = None
                if season_id and cur_tid:
                    trow = await self.bot.db.fetchone(
                        "SELECT team_name FROM season_teams WHERE season_id=? AND team_api_id=? LIMIT 1",
                        (str(season_id), cur_tid),
                    )
                    cur_name = str(dict(trow).get("team_name") or "") if trow else None
                return {"ok": False, "reason": f"Player is no longer a free agent" + (f" (currently at {cur_name})." if cur_name else ".")}

        res = await self.bot.season_service.create_pending_transfer(
            season_id=str(season_id) if season_id else None,
            guild_id=offer.get("guild_id"),
            player_api_id=player_api_id,
            to_team_api_id=buying_team_id,
            requested_by=offer.get("buying_user_id"),
            note=f"Agreed via {offer.get('kind')} offer #{offer.get('id')}",
            transfer_type=str(offer.get("kind") or "negotiated"),
            fee=fee,
            wage=wage,
            signing_bonus=bonus,
            contract_years=years,
            role=role,
            meta={"source_offer_id": offer.get("id")},
        )
        if not res.get("ok"):
            return {"ok": False, "reason": str(res.get("reason") or "create_failed")}
        tr = res.get("transfer") or {}
        tid = tr.get("id")
        try:
            conf = await self.bot.season_service.confirm_transfer(int(tid), confirmed_by=offer.get("buying_user_id"))
        except Exception as e:
            logger.exception("confirm_transfer raised for transfer_id=%s", tid)
            raw = str(e) if isinstance(e, RuntimeError) and str(e) else f"confirm_exception:{e.__class__.__name__}"
            reason = raw
            if raw.startswith("insufficient_transfer_budget:"):
                parts = raw.split(":")
                if len(parts) == 3:
                    reason = f"Insufficient transfer budget ({fmt_money(int(parts[1]))} available, {fmt_money(int(parts[2]))} needed)."
            elif raw.startswith("insufficient_wage_budget:"):
                parts = raw.split(":")
                if len(parts) == 3:
                    reason = f"Insufficient wage budget ({fmt_money(int(parts[1]))}/wk available, {fmt_money(int(parts[2]))}/wk needed)."
            elif raw == "buying_team_not_in_season":
                reason = "Buying team is not registered in this season."
            try:
                await self.bot.db.execute("UPDATE season_transfers SET status='failed', updated_at=? WHERE id=? AND status='pending'", (utc_now_iso(), int(tid)))
            except Exception:
                pass
            return {"ok": False, "reason": reason, "transfer_id": tid}
        if not conf.get("ok"):
            reason = str(conf.get("reason") or "confirm_failed")
            try:
                await self.bot.db.execute("UPDATE season_transfers SET status='failed', updated_at=? WHERE id=? AND status='pending'", (utc_now_iso(), int(tid)))
            except Exception:
                pass
            return {"ok": False, "reason": reason, "transfer_id": tid}

        # increment bot transfer usage
        is_free_agent_transfer = int(offer.get("selling_team_api_id") or 0) == 9000001 or str(offer.get("kind") or "") == "free_agent_contract"
        is_bot_transfer = (str(offer.get("kind")) == "bot_offer") or ((offer.get("selling_manager_user_id") is None) and not is_free_agent_transfer)
        if is_bot_transfer and season_id:
            used_after = await self.market.increment_bot_transfer_count(str(season_id), buying_team_id)
        else:
            used_after = None

        msg = (
            f"**{conf.get('player_name')}** moved from **{conf.get('from_team_name')}** to **{conf.get('to_team_name')}**.\n"
            f"Transfer fee: {fmt_money(fee)} • Wage: {fmt_money(wage)}/wk • Role: {role} • {years} years • Signing bonus: {fmt_money(bonus)}\n"
            f"Transfer finalized (ID `{tid}`). Budgets auto-deducted from buying club."
        )
        if used_after is not None:
            msg += f"\nBot transfers used: **{used_after}/2** for {conf.get('to_team_name')}."
        return {"ok": True, "message": msg, "transfer": conf}

    @app_commands.command(name="askaboutplayer", description="Ask another manager if a player is for sale")
    @app_commands.describe(team_name="Team that owns the player", player_name="Player name")
    @app_commands.choices(league=LEAGUE_CHOICES)
    async def askaboutplayer(self, interaction: discord.Interaction, team_name: str, player_name: str, league: app_commands.Choice[str] | None = None):
        await interaction.response.defer(ephemeral=True)
        try:
            league_key = league.value if league else None
            buying_team, season = await self._resolve_buying_team_and_season(interaction, league_key)
            if not season:
                # try any active season as fallback for selling team lookup
                season = await self.bot.season_service.get_active_season(interaction.guild_id, league_key=league_key)
            if not season:
                await interaction.followup.send(content="No active season found. Create one with `/season create`.", ephemeral=True)
                return
            season_id = str(season.get("id"))
            season_year = int(season.get("season_year") or 2026)
            buying_team_name = str(buying_team.get("team_name")) if buying_team else "Your club"
            buying_team_id = int(buying_team.get("team_api_id")) if buying_team else None

            selling_team = await self._find_season_team_by_name(season_id, team_name)
            selling_season = season
            if not selling_team:
                selling_team, selling_season = await self._find_season_team_by_name_any(interaction.guild_id, team_name, prefer_season_id=season_id, league_key=league_key)
            if not selling_team:
                await interaction.followup.send(content=f"Could not find team `{team_name}`. Check the team name and try again.", ephemeral=True)
                return
            # If found an unclaimed copy, look for a claimed copy in other seasons
            if selling_team.get("manager_user_id") is None:
                seasons_all = await self.bot.season_service.list_seasons(guild_id=interaction.guild_id, status=None)
                if not seasons_all and interaction.guild_id is not None:
                    seasons_all = await self.bot.season_service.list_seasons(guild_id=None, status=None)
                for s2 in seasons_all:
                    st2 = await self._find_season_team_by_name(str(s2.get("id")), team_name)
                    if st2 and st2.get("manager_user_id") is not None:
                        selling_team, selling_season = st2, s2
                        break
            if selling_season:
                selling_sid = str(selling_season.get("id"))
                buying_sid = str((buying_team or {}).get("season_id") or season_id)
                # Prefer keeping buying team's season context when they differ (budget checks rely on it)
                if not buying_team or selling_sid == buying_sid:
                    season = selling_season
                    season_id = selling_sid
                    season_year = int(season.get("season_year") or 2026)
                else:
                    # keep buying team season; selling team came from another season - still usable but rare
                    season_id = buying_sid
                    season = (buying_team or {}).get("_season") or await self.bot.season_service.get_season(buying_sid) or season
            selling_team_name = str(selling_team.get("team_name"))
            selling_team_id = int(selling_team.get("team_api_id"))
            seller_manager_id = selling_team.get("manager_user_id")
            if seller_manager_id is None:
                await interaction.followup.send(content=f"**{selling_team_name}** is an unclaimed bot team. Use `/botnego` for bot teams.", ephemeral=True)
                return
            if buying_team_id and selling_team_id == buying_team_id:
                await interaction.followup.send(content="You cannot enquire about your own team.", ephemeral=True)
                return

            player = await self.market.find_player_in_team(selling_team_id, player_name, season_year)
            if not player:
                await interaction.followup.send(content=f"Could not find `{player_name}` in **{selling_team_name}**.", ephemeral=True)
                return

            now = utc_now_iso()
            cur = await self.bot.db.execute(
                """INSERT INTO transfer_offers(season_id,guild_id,channel_id,kind,status,buying_user_id,buying_team_api_id,buying_team_name,selling_team_api_id,selling_team_name,selling_manager_user_id,player_api_id,player_name,stage,meta_json,created_at,updated_at)
                   VALUES(?,?,?,?, 'pending', ?,?,?,?,?,?,?,?, 'ask', ?, ?,?)""",
                (season_id, interaction.guild_id, interaction.channel_id, "ask_about", interaction.user.id, buying_team_id, buying_team_name, selling_team_id, selling_team_name, int(seller_manager_id), int(player.get("api_id")), str(player.get("name")), json.dumps({}), now, now),
            )
            offer_id = cur.lastrowid
            view = AskAboutView(self, int(offer_id))

            dm_embed = info_embed(
                "Player Availability Enquiry",
                (
                    f"**{interaction.user.display_name}** ({buying_team_name}) has asked whether "
                    f"**{player.get('name')}** ({selling_team_name}) is for sale.\n\n"
                    f"Please respond using the buttons below. This enquiry was sent privately (no public pings)."
                ),
            )

            msg = None
            dm_failed = False
            send_err = None
            # DM-first delivery (no public mentions/pings)
            try:
                seller_user = self.bot.get_user(int(seller_manager_id)) or await self.bot.fetch_user(int(seller_manager_id))
                msg = await seller_user.send(embed=dm_embed, view=view)
            except discord.Forbidden:
                dm_failed = True
                send_err = "seller_dms_disabled"
                logger.info("askaboutplayer seller DMs disabled offer_id=%s seller=%s", offer_id, seller_manager_id)
            except Exception as e:
                send_err = e
                logger.exception("Failed to DM askaboutplayer seller offer_id=%s", offer_id)

            if msg:
                try:
                    await self.bot.db.execute("UPDATE transfer_offers SET message_id=?, channel_id=?, updated_at=? WHERE id=?", (int(msg.id), int(getattr(msg.channel, "id", 0) or 0) or interaction.channel_id, utc_now_iso(), int(offer_id)))
                except Exception:
                    logger.exception("Failed to store askaboutplayer message_id offer_id=%s", offer_id)
                await interaction.followup.send(
                    content=f"Your enquiry about **{player.get('name')}** ({selling_team_name}) was sent privately to the club manager's DMs. "
                        f"They can respond with **For Sale / Not For Sale** buttons.\n\n"
                        f"You'll receive a DM when they respond.",
                    ephemeral=True,
                )
            elif dm_failed:
                await interaction.followup.send(
                    content=f"I couldn't DM **{selling_team_name}**'s manager because their DMs are disabled or unavailable.\n\n"
                        f"Your enquiry for **{player.get('name')}** was recorded (ID: {offer_id}), but it was **not** delivered publicly to avoid exposing negotiations. "
                        f"Please ask them to enable DMs from server members/bots, or contact them directly to check their availability.",
                    ephemeral=True,
                )
            else:
                logger.error("askaboutplayer could not deliver message offer_id=%s err=%s", offer_id, send_err)
                await interaction.followup.send(
                    content=f"Your enquiry for **{player.get('name')}** ({selling_team_name}) was created (ID: {offer_id}), but I couldn't deliver it to the manager's DMs right now. "
                        f"No public message was sent. Please try again shortly.",
                    ephemeral=True,
                )
        except Exception:
            logger.exception("askaboutplayer command failed")
            try:
                await interaction.followup.send(content="I couldn't complete that enquiry. Please try again - if it keeps failing, check the team/player names.", ephemeral=False)
            except Exception:
                pass

    async def handle_ask_response(self, interaction: discord.Interaction, offer_id: int, *, for_sale: bool, view: AskAboutView):
        offer = await self.get_offer(offer_id)
        if not offer:
            msg = "This enquiry is no longer available."
            if not interaction.response.is_done():
                await interaction.response.send_message(msg, ephemeral=True)
            else:
                await interaction.followup.send(msg, ephemeral=True)
            return
        seller_id = int(offer.get("selling_manager_user_id") or 0)
        if interaction.user.id != seller_id and not _is_admin(interaction):
            msg = "Only the selling manager can respond to this enquiry."
            if not interaction.response.is_done():
                await interaction.response.send_message(msg, ephemeral=True)
            else:
                await interaction.followup.send(msg, ephemeral=True)
            return
        if offer.get("status") != "pending":
            msg = "This enquiry has already been answered."
            if not interaction.response.is_done():
                await interaction.response.send_message(msg, ephemeral=True)
            else:
                await interaction.followup.send(msg, ephemeral=True)
            return

        status = "accepted" if for_sale else "rejected"
        await self.bot.db.execute("UPDATE transfer_offers SET status=?, updated_at=? WHERE id=?", (status, utc_now_iso(), int(offer_id)))
        for child in view.children:
            child.disabled = True

        player_name = str(offer.get("player_name") or "Player")
        selling_team_name = str(offer.get("selling_team_name") or "Selling club")
        buying_team_name = str(offer.get("buying_team_name") or "Buying club")
        answer = "For Sale" if for_sale else "Not For Sale"
        seller_embed = success_embed(
            "Response Recorded",
            f"You marked **{player_name}** ({selling_team_name}) as **{answer}**.\n\nThe enquiring manager has been notified by DM."
        ) if for_sale else info_embed(
            "Response Recorded",
            f"You marked **{player_name}** ({selling_team_name}) as **{answer}**.\n\nThe enquiring manager has been notified by DM."
        )
        try:
            if not interaction.response.is_done():
                await interaction.response.edit_message(embed=seller_embed, view=view)
            else:
                await interaction.edit_original_response(embed=seller_embed, view=view)
        except Exception:
            try:
                if not interaction.response.is_done():
                    await interaction.response.send_message(embed=seller_embed, ephemeral=True)
                else:
                    await interaction.followup.send(embed=seller_embed, ephemeral=True)
            except Exception:
                pass

        # DM buying user with relevant info
        buyer_id = int(offer.get("buying_user_id") or 0)
        if buyer_id:
            try:
                user = self.bot.get_user(buyer_id) or await self.bot.fetch_user(buyer_id)
                if for_sale:
                    dm_embed = success_embed(
                        "Player For Sale",
                        (
                            f"**{player_name}** ({selling_team_name}) is **available for sale**.\n\n"
                            f"Enquiry from: **{buying_team_name}**\n"
                            f"Selling club: **{selling_team_name}**\n\n"
                            f"Next step: you can approach them with `/contractneg` (manager-to-manager) or use the appropriate transfer command for your situation."
                        )
                    )
                else:
                    dm_embed = info_embed(
                        "Player Not For Sale",
                        (
                            f"**{player_name}** ({selling_team_name}) is **not for sale** at this time.\n\n"
                            f"Enquiry from: **{buying_team_name}**\n"
                            f"Selling club: **{selling_team_name}**"
                        )
                    )
                await user.send(embed=dm_embed)
            except discord.Forbidden:
                logger.info("Could not DM buyer for askaboutplayer offer_id=%s (DMs disabled)", offer_id)
            except Exception:
                logger.exception("Failed to DM askaboutplayer buyer offer_id=%s", offer_id)

    @app_commands.command(name="contractneg", description="Approach a club/player with a fee and start FC27-style contract negotiation")
    @app_commands.describe(player_name="Player name", fee="Transfer fee offer (e.g. 20M)", selling_club="Club that owns the player", league="League (optional)")
    @app_commands.choices(league=LEAGUE_CHOICES)
    async def contractnego(self, interaction: discord.Interaction, player_name: str, fee: str, selling_club: str, league: app_commands.Choice[str] | None = None):
        await interaction.response.defer(ephemeral=False)
        try:
            league_key = league.value if league else None
            buying_team, season = await self._resolve_buying_team_and_season(interaction, league_key)
            if not buying_team:
                await interaction.followup.send(content="Claim a team first with `/claim`.", ephemeral=False)
                return
            if not season:
                _sid = buying_team.get("season_id")
                season = buying_team.get("_season") or (await self.bot.season_service.get_season(str(_sid)) if _sid else None)
            if not season:
                await interaction.followup.send(content="No active season found.", ephemeral=False)
                return
            season_id = str(season.get("id"))
            season_year = int(season.get("season_year") or 2026)
            buying_team_id = int(buying_team.get("team_api_id"))
            buying_team_name = str(buying_team.get("team_name"))

            selling_team = await self._find_season_team_by_name(season_id, selling_club)
            selling_season = season
            if not selling_team:
                selling_team, selling_season = await self._find_season_team_by_name_any(interaction.guild_id, selling_club, prefer_season_id=season_id, league_key=league_key)
            if not selling_team:
                await interaction.followup.send(content=f"Could not find selling club `{selling_club}`. Check the name and try again.", ephemeral=False)
                return
            # If found an unclaimed copy, look for a claimed copy in other seasons
            if selling_team.get("manager_user_id") is None:
                seasons_all = await self.bot.season_service.list_seasons(guild_id=interaction.guild_id, status=None)
                if not seasons_all and interaction.guild_id is not None:
                    seasons_all = await self.bot.season_service.list_seasons(guild_id=None, status=None)
                for s2 in seasons_all:
                    st2 = await self._find_season_team_by_name(str(s2.get("id")), selling_club)
                    if st2 and st2.get("manager_user_id") is not None:
                        selling_team, selling_season = st2, s2
                        break
            if selling_season:
                selling_sid = str(selling_season.get("id"))
                buying_sid = str((buying_team or {}).get("season_id") or season_id)
                # Prefer keeping buying team's season context when they differ (budget checks rely on it)
                if not buying_team or selling_sid == buying_sid:
                    season = selling_season
                    season_id = selling_sid
                    season_year = int(season.get("season_year") or 2026)
                else:
                    # keep buying team season; selling team came from another season - still usable but rare
                    season_id = buying_sid
                    season = (buying_team or {}).get("_season") or await self.bot.season_service.get_season(buying_sid) or season
            selling_team_id = int(selling_team.get("team_api_id"))
            selling_team_name = str(selling_team.get("team_name"))
            if selling_team_id == buying_team_id:
                await interaction.followup.send(content="You cannot negotiate with your own club.", ephemeral=False)
                return

            player = await self.market.find_player_in_team(selling_team_id, player_name, season_year)
            if not player:
                await interaction.followup.send(content=f"Could not find `{player_name}` in **{selling_team_name}**.", ephemeral=False)
                return

            offer_fee = self._parse_int_money(fee)
            if offer_fee is None or offer_fee <= 0:
                await interaction.followup.send(content="Enter a valid fee (e.g. 20M).", ephemeral=False)
                return

            # If selling team is bot/unclaimed, bot manager evaluates the fee realistically.
            # If selling team is human-managed, the managers have agreed the fee between themselves -
            # go straight to contract negotiation with NO fee refusal.
            is_bot = selling_team.get("manager_user_id") is None
            llm = getattr(self.bot, "llm_service", None)
            if not (llm and getattr(llm, "enabled", False)):
                await interaction.followup.send(
                    content="Contract negotiation is configured to use LLM only, but the LLM is not enabled on this bot. Set `LLM_API_KEY` on the host and restart the bot.",
                    ephemeral=False,
                )
                return
            if is_bot:
                used = await self.market.get_bot_transfer_count(season_id, buying_team_id)
                if used >= 2:
                    await interaction.followup.send(content=f"**{buying_team_name}** has used {used}/2 bot transfers this season. You hit max bot transfers available.", ephemeral=False)
                    return
            player = await self._enrich_player_for_llm(player, season_year=season_year)
            val = self.market.value_player(player)

            # /contractneg is fee-agreed: go straight to contract negotiation.
            # For human-managed clubs this is manager-to-manager agreed; for bot clubs we still
            # move directly into contract talks (fee stage is not a rejection gate here).
            decision = {
                "accept": True,
                "reason": (
                    f"Fee agreed at {fmt_money(offer_fee)} for {player.get('name')} "
                    f"({int(player.get('overall') or 0)} OVR, {int(player.get('potential') or 0)} POT). "
                    "Moving straight to contract negotiation."
                ),
                "manager_agreed": not is_bot,
                "llm": False,
                "pressure": 0,
            }

            # Enforce minimum acceptable fee for bot/unclaimed clubs (DB/valuation is source of truth).
            min_accept_fee = int(getattr(val, "min_accept_fee", 0) or 0)
            if min_accept_fee <= 0:
                min_accept_fee = int(getattr(val, "market_value", 0) or 0)
            if is_bot and min_accept_fee > 0 and int(offer_fee) < int(min_accept_fee):
                decision["accept"] = False
                decision["reason"] = (
                    f"{selling_team_name} refuse to sell {player.get('name')} for {fmt_money(offer_fee)}. "
                    f"The offer is below the minimum acceptable fee of {fmt_money(min_accept_fee)} "
                    f"(market value {fmt_money(getattr(val, 'market_value', 0) or 0)})."
                )
                now = utc_now_iso()
                await self.bot.db.execute(
                    """INSERT INTO transfer_offers(season_id,guild_id,channel_id,kind,status,buying_user_id,buying_team_api_id,buying_team_name,selling_team_api_id,selling_team_name,selling_manager_user_id,player_api_id,player_name,fee,stage,round,pressure,meta_json,created_at,updated_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,'club_offer',0,0,?,?,?)""",
                    (season_id, interaction.guild_id, interaction.channel_id, "contract_nego", "rejected", interaction.user.id, buying_team_id, buying_team_name, selling_team_id, selling_team_name, selling_team.get("manager_user_id"), int(player.get("api_id")), str(player.get("name")), int(offer_fee), json.dumps({"valuation": val.__dict__, "decision": decision, "selling_is_bot": is_bot, "min_accept_fee": min_accept_fee}), now, now),
                )
                await interaction.followup.send(
                    content=str(decision.get("reason") or "Offer below minimum acceptable fee.")[:3900],
                    ephemeral=False,
                )
                return

            _fee_ratio = float(offer_fee) / max(1, int(val.min_accept_fee or val.market_value or 1))
            if "pressure" in decision:
                _fee_pressure = max(0, min(10, int(decision.get("pressure") or 0)))
            else:
                if decision.get("accept"):
                    _fee_pressure = 0 if _fee_ratio >= 1.15 else 1
                elif _fee_ratio < 0.50:
                    _fee_pressure = 10
                elif _fee_ratio < 0.70:
                    _fee_pressure = 8
                elif _fee_ratio < 0.85:
                    _fee_pressure = 6
                elif _fee_ratio < 1.00:
                    _fee_pressure = 4
                else:
                    _fee_pressure = 2
            _fee_bar = negotiation_pressure_bar(_fee_pressure, 10)
            decision["pressure"] = _fee_pressure
            decision["pressure_bar"] = _fee_bar

            now = utc_now_iso()
            status = "negotiating" if decision.get("accept") else "rejected"
            cur = await self.bot.db.execute(
                """INSERT INTO transfer_offers(season_id,guild_id,channel_id,kind,status,buying_user_id,buying_team_api_id,buying_team_name,selling_team_api_id,selling_team_name,selling_manager_user_id,player_api_id,player_name,fee,stage,round,pressure,meta_json,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,'club_offer',0,0,?,?,?)""",
                (season_id, interaction.guild_id, interaction.channel_id, "contract_nego", status, interaction.user.id, buying_team_id, buying_team_name, selling_team_id, selling_team_name, selling_team.get("manager_user_id"), int(player.get("api_id")), str(player.get("name")), int(offer_fee), json.dumps({"valuation": val.__dict__, "decision": decision, "selling_is_bot": is_bot, "fee_pressure": _fee_pressure}), now, now),
            )
            offer_id = cur.lastrowid

            llm_fee_msg = _clean_llm_user_text(decision.get("reason") or "") or None

            if not decision["accept"]:
                _reason_clean = llm_fee_msg or _clean_llm_user_text(decision.get("reason") or "") or "The club rejected the offer."
                reason_text = (
                    f"{_fee_bar}\n\n"
                    f"**{selling_team_name}** response for **{player.get('name')}** ({int(player.get('overall') or 0)} OVR, {int(player.get('potential') or 0)} POT):\n\n{_reason_clean}\n\n"
                    f"Your offer: {fmt_money(offer_fee)} • Valuation: {fmt_money(val.market_value)}"
                )
                await interaction.followup.send(content=reason_text[:3900], ephemeral=False)
                return

            demand = self.market.contract_demand(val, player)
            contract_meta = {
                "valuation": val.__dict__, "decision": decision, "demand": demand,
                "contract_round": 0, "pressure": 0, "selling_is_bot": is_bot, "fee_pressure": _fee_pressure,
            }
            await self.bot.db.execute(
                "UPDATE transfer_offers SET status='negotiating', stage='contract', meta_json=?, updated_at=? WHERE id=?",
                (json.dumps(contract_meta), utc_now_iso(), int(offer_id)),
            )
            view = ContractNegView(self, int(offer_id))
            p = player
            contract_opening = None
            last_open_err = None
            for _attempt in range(2):
                try:
                    contract_opening = await llm.generate_contract_opening(
                        player=player,
                        demand=demand,
                        valuation=val.__dict__,
                        buying_team_name=str(buying_team_name),
                        selling_team_name=str(selling_team_name),
                        is_free_agent=False,
                        scenario="contract_after_fee_agreed",
                    )
                    if contract_opening:
                        break
                    last_open_err = "empty_opening"
                except Exception as e:
                    last_open_err = str(e)
                    logger.exception("LLM contract opening failed (contractneg) attempt=%s offer_id=%s", _attempt + 1, offer_id)

            if not contract_opening:
                # Retry using the same Prompt #3 path (no ad-hoc prompt).
                for _attempt in range(2):
                    try:
                        contract_opening = await llm.generate_contract_opening(
                            player=player,
                            demand=demand,
                            valuation=val.__dict__,
                            buying_team_name=str(buying_team_name),
                            selling_team_name=str(selling_team_name),
                            is_free_agent=False,
                            scenario="contract_after_fee_agreed",
                        )
                        if contract_opening:
                            break
                        last_open_err = last_open_err or "empty_opening"
                    except Exception as e:
                        last_open_err = str(e)
                        logger.exception("LLM contract opening retry failed (contractneg) attempt=%s offer_id=%s", _attempt + 1, offer_id)
                if not contract_opening:
                    await self.bot.db.execute(
                        "UPDATE transfer_offers SET status='cancelled', stage='ended', updated_at=? WHERE id=?",
                        (utc_now_iso(), int(offer_id)),
                    )
                    logger.warning("LLM contract opening failed (contractneg, no deterministic fallback) offer_id=%s err=%s", offer_id, last_open_err)

            contract_opening = _clean_llm_user_text(contract_opening) if contract_opening else None
            if not contract_opening:
                _oe = last_open_err or getattr(llm, "last_error", None) or "empty_opening"
                await interaction.followup.send(
                    content=f"I couldn't generate the contract opening message right now. Please try again. ({str(_oe)[:160]})",
                    ephemeral=False,
                )
                return

            # Seed conversation history for contract stage
            contract_meta["history"] = [{"role": "assistant", "content": contract_opening[:3000]}]
            parts = []
            if llm_fee_msg:
                parts.append(llm_fee_msg)
                parts.append(f"**Fee agreed:** {fmt_money(offer_fee)}")
            elif decision.get("manager_agreed"):
                parts.append(f"Fee agreed: **{fmt_money(offer_fee)}** for **{p.get('name')}** ({int(p.get('overall') or 0)} OVR / {int(p.get('potential') or 0)} POT).")
            parts.append(contract_opening)
            parts.append("Reply to this message with your contract offer (wage, role, signing bonus, years).")
            accept_desc = "\n\n".join(parts)
            sent = await interaction.followup.send(content=accept_desc[:3900], ephemeral=False, wait=True)
            if getattr(sent, "id", None):
                contract_meta["pending_reply_message_id"] = int(sent.id)
            await self.bot.db.execute(
                "UPDATE transfer_offers SET meta_json=?, updated_at=? WHERE id=?",
                (_safe_meta_json(contract_meta), utc_now_iso(), int(offer_id)),
            )
        except Exception:
            logger.exception("contractneg command failed")
            try:
                await interaction.followup.send(content="I couldn't start that contract negotiation. Please try again - if it keeps failing, check the player/club/fee details.", ephemeral=False)
            except Exception:
                pass


    @app_commands.command(name="agentcontract", description="Start a free-agent contract negotiation (natural language, auto-finalized on agreement)")
    @app_commands.describe(player_name="Free agent name to negotiate with", league="Your league (optional)")
    @app_commands.choices(league=LEAGUE_CHOICES)
    async def freeagentcontract(self, interaction: discord.Interaction, player_name: str, league: app_commands.Choice[str] | None = None):
        await interaction.response.defer(ephemeral=False)
        try:
            league_key = league.value if league else None
            buying_team, season = await self._resolve_buying_team_and_season(interaction, league_key)
            if not buying_team:
                await interaction.followup.send(content="Claim a team first with `/claim`.", ephemeral=False)
                return
            if not season:
                _sid = buying_team.get("season_id")
                season = buying_team.get("_season") or (await self.bot.season_service.get_season(str(_sid)) if _sid else None)
            if not season:
                await interaction.followup.send(content="No active season found for your claim. You need an active season to sign a free agent.", ephemeral=False)
                return

            season_id = str(season.get("id"))
            season_year = int(season.get("season_year") or 2026)
            buying_team_id = int(buying_team.get("team_api_id"))
            buying_team_name = str(buying_team.get("team_name"))

            await self.bot.football_data.ensure_seeded()
            free_team_id = 9000001
            player = await self.market.find_player_in_team(free_team_id, player_name, season_year)
            if not player:
                # Helpful fallback: check if the player exists but is not a free agent
                any_player = await self.bot.db.fetchone(
                    "SELECT name, team_api_id FROM players WHERE season=? AND LOWER(name) LIKE ? ORDER BY overall DESC LIMIT 1",
                    (season_year, f"%{str(player_name).strip().lower()}%"),
                )
                if any_player:
                    ap = dict(any_player)
                    if int(ap.get("team_api_id") or 0) != free_team_id:
                        await interaction.followup.send(
                            content=f"**{ap.get('name') or player_name}** is not currently a free agent. Use `/transfer` or negotiation commands for signed players.",
                            ephemeral=False,
                        )
                        return
                await interaction.followup.send(content=f"Could not find a free agent matching `{player_name}`. Use `/freeagents` to browse available free agents.", ephemeral=False)
                return

            # Ensure player is still a free agent
            if int(player.get("team_api_id") or 0) != free_team_id:
                await interaction.followup.send(content=f"**{player.get('name')}** is not currently a free agent.", ephemeral=False)
                return

            llm = getattr(self.bot, "llm_service", None)
            if not (llm and getattr(llm, "enabled", False)):
                await interaction.followup.send(
                    content="Free agent contract negotiation is configured to use LLM only, but the LLM is not enabled on this bot. Set `LLM_API_KEY` on the host and restart the bot.",
                    ephemeral=False,
                )
                return

            player = await self._enrich_player_for_llm(player, season_year=season_year)
            val = self.market.value_player(player)
            demand = self.market.contract_demand(val, player)
            now = utc_now_iso()
            meta = {
                "valuation": val.__dict__,
                "demand": demand,
                "contract_round": 0,
                "pressure": 0,
                "is_free_agent": True,
                "selling_is_bot": True,
            }
            cur = await self.bot.db.execute(
                """INSERT INTO transfer_offers(season_id,guild_id,channel_id,kind,status,buying_user_id,buying_team_api_id,buying_team_name,selling_team_api_id,selling_team_name,selling_manager_user_id,player_api_id,player_name,fee,stage,round,pressure,meta_json,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'contract',0,0,?,?,?)""",
                (
                    season_id, interaction.guild_id, interaction.channel_id, "free_agent_contract", "negotiating",
                    interaction.user.id, buying_team_id, buying_team_name, free_team_id, "Free Agents", None,
                    int(player.get("api_id")), str(player.get("name")), 0,
                    _safe_meta_json(meta), now, now,
                ),
            )
            offer_id = cur.lastrowid

            opening_msg = None
            last_err = None
            for _attempt in range(2):
                try:
                    opening_msg = await llm.generate_contract_opening(
                        player=player,
                        demand=demand,
                        valuation=val.__dict__,
                        buying_team_name=str(buying_team_name),
                        selling_team_name="Free Agents",
                        is_free_agent=True,
                        scenario="free_agent",
                    )
                    if opening_msg:
                        break
                    last_err = "empty_opening"
                except Exception as e:
                    last_err = str(e)
                    logger.exception("LLM free agent opening failed attempt=%s player=%s", _attempt + 1, player.get("name"))

            if not opening_msg:
                last_err = last_err or getattr(llm, "last_error", None) or "empty_opening"
                logger.warning("LLM free agent opening failed (no deterministic fallback) player=%s err=%s", player.get("name"), last_err)
                await self.bot.db.execute(
                    "UPDATE transfer_offers SET status='cancelled', stage='ended', updated_at=? WHERE id=?",
                    (utc_now_iso(), int(offer_id)),
                )
                await interaction.followup.send(
                    content=f"I couldn't get a valid LLM opening message right now. Please try the command again. ({str(last_err)[:160]})",
                    ephemeral=False,
                )
                return

            opening_msg = _clean_llm_user_text(opening_msg)
            if not opening_msg:
                await self.bot.db.execute(
                    "UPDATE transfer_offers SET status='cancelled', stage='ended', updated_at=? WHERE id=?",
                    (utc_now_iso(), int(offer_id)),
                )
                await interaction.followup.send(content="I couldn't get a valid negotiation opening message. Please try again.", ephemeral=False)
                return

            # Seed conversation history with the opening message
            hist = meta.get("history")
            if not isinstance(hist, list):
                hist = []
            hist.append({"role": "assistant", "content": opening_msg[:3000]})
            meta["history"] = hist[-20:]
            accept_desc = (
                f"{opening_msg}\n\n"
                f"Only <@{interaction.user.id}> may negotiate this deal. Reply to this message with your contract offer (wage, role, signing bonus, years)."
            )
            sent = await interaction.followup.send(content=accept_desc[:3900], ephemeral=False, wait=True)
            if getattr(sent, "id", None):
                meta["pending_reply_message_id"] = int(sent.id)
            await self.bot.db.execute(
                "UPDATE transfer_offers SET meta_json=?, updated_at=? WHERE id=?",
                (_safe_meta_json(meta), utc_now_iso(), int(offer_id)),
            )
        except Exception:
            logger.exception("agentcontract command failed")
            try:
                await interaction.followup.send(content="I couldn't start that free-agent negotiation. Please try again - if it keeps failing, check the player name.", ephemeral=False)
            except Exception:
                pass


    async def _resolve_playerevert_club(self, club: str | None) -> tuple[int | None, str | None, str | None]:
        """Resolve a club string to (team_api_id, team_name, error). None club => Free Agents."""
        raw = str(club or "").strip()
        if not raw or raw.lower() in {"free agents", "free agent", "fa", "free_agents"}:
            return 9000001, "Free Agents", None

        # Allow direct team id
        if raw.isdigit():
            tid = int(raw)
            row = await self.bot.db.fetchone(
                "SELECT api_id, name FROM teams WHERE api_id=? ORDER BY season DESC LIMIT 1",
                (tid,),
            )
            if row:
                d = dict(row)
                return int(d.get("api_id") or tid), str(d.get("name") or tid), None
            if tid == 9000001:
                return 9000001, "Free Agents", None
            return tid, str(tid), None

        like = f"%{raw.lower()}%"
        rows = await self.bot.db.fetchall(
            """
            SELECT api_id, name, league_name, season
            FROM teams
            WHERE LOWER(name) LIKE ? OR LOWER(COALESCE(short_name,'')) LIKE ? OR LOWER(COALESCE(code,'')) LIKE ?
            ORDER BY season DESC, name ASC
            LIMIT 30
            """,
            (like, like, like),
        )
        if not rows:
            return None, None, f"No club found matching `{raw}`."

        # Deduplicate by api_id, prefer latest season / exact match
        seen: set[int] = set()
        candidates: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            tid = int(d.get("api_id") or 0)
            if not tid or tid in seen:
                continue
            seen.add(tid)
            candidates.append(d)

        exact = [c for c in candidates if str(c.get("name") or "").strip().lower() == raw.lower()]
        if len(exact) == 1:
            c = exact[0]
            return int(c["api_id"]), str(c.get("name") or c["api_id"]), None
        if len(candidates) == 1:
            c = candidates[0]
            return int(c["api_id"]), str(c.get("name") or c["api_id"]), None

        names = []
        for c in candidates[:12]:
            nm = str(c.get("name") or c.get("api_id"))
            lg = str(c.get("league_name") or "").strip()
            names.append(f"- {nm}" + (f" ({lg})" if lg else "") + f" [`{c.get('api_id')}`]")
        return None, None, "Multiple clubs matched. Be more specific:\n" + "\n".join(names)

    @app_commands.command(name="playerevert", description="Admin: revert a player to Free Agents or a specific club")
    @app_commands.describe(
        player_name="Player name to revert",
        club="Target club name (or 'Free Agents'). Defaults to Free Agents.",
        section="Legacy option: Free Agents",
    )
    @app_commands.choices(section=[
        app_commands.Choice(name="Free Agents", value="free_agents"),
    ])
    @app_commands.default_permissions(administrator=True)
    async def playerevert(
        self,
        interaction: discord.Interaction,
        player_name: str,
        club: str | None = None,
        section: app_commands.Choice[str] | None = None,
    ):
        await interaction.response.defer(ephemeral=True)
        try:
            perms = interaction.user.guild_permissions if interaction.guild else None
            if not (perms and (perms.administrator or perms.manage_guild)):
                await interaction.followup.send("Admin/Manage Server permission required.", ephemeral=True)
                return

            # Resolve destination
            dest_raw = club
            if not dest_raw and section and section.value == "free_agents":
                dest_raw = "Free Agents"
            if not dest_raw:
                dest_raw = "Free Agents"
            target_team_id, target_team_name, resolve_err = await self._resolve_playerevert_club(dest_raw)
            if resolve_err:
                await interaction.followup.send(resolve_err[:1900], ephemeral=True)
                return
            if not target_team_id:
                await interaction.followup.send("Could not resolve target club.", ephemeral=True)
                return
            target_team_name = target_team_name or str(target_team_id)

            pname = str(player_name or "").strip()
            if not pname:
                await interaction.followup.send("Player name is required.", ephemeral=True)
                return

            rows = await self.bot.db.fetchall(
                "SELECT * FROM players WHERE LOWER(name)=LOWER(?) ORDER BY season DESC, updated_at DESC",
                (pname,),
            )
            if not rows:
                rows = await self.bot.db.fetchall(
                    "SELECT * FROM players WHERE LOWER(name) LIKE ? ORDER BY season DESC, updated_at DESC LIMIT 30",
                    (f"%{pname.lower()}%",),
                )
            if not rows:
                await interaction.followup.send(f"No player found matching `{pname}`.", ephemeral=True)
                return

            dict_rows = [dict(r) for r in rows]
            exact = [r for r in dict_rows if str(r.get("name") or "").lower() == pname.lower()]
            candidates = exact if exact else dict_rows
            names = sorted({str(r.get("name") or "") for r in candidates if r.get("name")})
            if len(names) > 1:
                await interaction.followup.send(
                    "Multiple players matched. Be more specific:\n" + "\n".join(f"- {n}" for n in names[:15]),
                    ephemeral=True,
                )
                return

            player_display = names[0] if names else pname
            # Move in ALL seasons where this player exists and is not already on target team.
            to_move = [r for r in candidates if int(r.get("team_api_id") or 0) != int(target_team_id)]
            if not to_move:
                await interaction.followup.send(
                    f"**{player_display}** is already at **{target_team_name}** in all matched seasons.",
                    ephemeral=True,
                )
                return

            now = utc_now_iso()
            moved = []
            errors = []
            for pr in to_move:
                player_api_id = int(pr.get("api_id") or 0)
                old_team_id = int(pr.get("team_api_id") or 0)
                season_year = int(pr.get("season") or 0)
                if not player_api_id or not old_team_id or not season_year:
                    continue
                try:
                    # Find matching confirmed transfer for budget reversal / audit
                    transfer = await self.bot.db.fetchone(
                        """
                        SELECT * FROM season_transfers
                        WHERE player_api_id=? AND to_team_api_id=? AND status='confirmed'
                        ORDER BY updated_at DESC, id DESC LIMIT 1
                        """,
                        (player_api_id, old_team_id),
                    )
                    tr = dict(transfer) if transfer else None
                    season_id = str(tr.get("season_id")) if tr and tr.get("season_id") else None
                    fee = int((tr or {}).get("fee") or 0)
                    wage = int((tr or {}).get("wage") or 0)
                    signing_bonus = int((tr or {}).get("signing_bonus") or 0)

                    async with self.bot.db.transaction():
                        # Move players row (PK includes team_api_id)
                        old_rows = await self.bot.db.fetchall(
                            "SELECT * FROM players WHERE api_id=? AND season=? AND team_api_id=?",
                            (player_api_id, season_year, old_team_id),
                        )
                        for orow in old_rows:
                            pd = dict(orow)
                            await self.bot.db.execute(
                                "DELETE FROM players WHERE api_id=? AND team_api_id=? AND season=?",
                                (player_api_id, old_team_id, season_year),
                            )
                            pd["team_api_id"] = int(target_team_id)
                            await self.bot.db.upsert_players([pd], int(target_team_id), season_year)

                        # season_player_stats
                        if season_id:
                            sps_rows = await self.bot.db.fetchall(
                                "SELECT * FROM season_player_stats WHERE season_id=? AND player_api_id=? AND team_api_id=?",
                                (str(season_id), player_api_id, old_team_id),
                            )
                            for sr in sps_rows:
                                sd = dict(sr)
                                await self.bot.db.execute(
                                    "DELETE FROM season_player_stats WHERE season_id=? AND team_api_id=? AND player_api_id=?",
                                    (str(season_id), old_team_id, player_api_id),
                                )
                                sd["team_api_id"] = int(target_team_id)
                                await self.bot.db.execute(
                                    """INSERT INTO season_player_stats(season_id,team_api_id,player_api_id,player_name,appearances,starts,minutes_played,goals,assists,yellow_cards,red_cards,clean_sheets,saves,rating_sum,rating_count,avg_rating,motm,updated_at)
                                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                                       ON CONFLICT(season_id,team_api_id,player_api_id) DO UPDATE SET
                                       player_name=excluded.player_name,appearances=excluded.appearances,starts=excluded.starts,minutes_played=excluded.minutes_played,
                                       goals=excluded.goals,assists=excluded.assists,yellow_cards=excluded.yellow_cards,red_cards=excluded.red_cards,
                                       clean_sheets=excluded.clean_sheets,saves=excluded.saves,rating_sum=excluded.rating_sum,rating_count=excluded.rating_count,
                                       avg_rating=excluded.avg_rating,motm=excluded.motm,updated_at=excluded.updated_at""",
                                    (str(season_id), int(target_team_id), player_api_id, sd.get("player_name"), int(sd.get("appearances") or 0), int(sd.get("starts") or 0), int(sd.get("minutes_played") or 0),
                                     int(sd.get("goals") or 0), int(sd.get("assists") or 0), int(sd.get("yellow_cards") or 0), int(sd.get("red_cards") or 0),
                                     int(sd.get("clean_sheets") or 0), int(sd.get("saves") or 0), float(sd.get("rating_sum") or 0.0), int(sd.get("rating_count") or 0), float(sd.get("avg_rating") or 0.0),
                                     int(sd.get("motm") or 0), now),
                                )

                        # career stats
                        try:
                            await self.bot.db.execute(
                                "UPDATE player_career_stats SET current_team_api_id=?, updated_at=? WHERE player_api_id=?",
                                (int(target_team_id), now, player_api_id),
                            )
                        except Exception:
                            pass

                        # mark transfer reverted
                        if tr:
                            tid = int(tr.get("id") or 0)
                            await self.bot.db.execute(
                                "UPDATE season_transfers SET status='reverted', note=COALESCE(note,'') || ?, updated_at=? WHERE id=?",
                                (f" [reverted-to-{int(target_team_id)}-by-admin]", now, tid),
                            )
                            # best-effort budget reversal
                            if season_id:
                                total_cost = max(0, fee) + max(0, signing_bonus)
                                if total_cost > 0 or wage > 0:
                                    await self.bot.db.execute(
                                        """UPDATE season_teams SET
                                           transfer_budget = COALESCE(transfer_budget,0) + ?,
                                           wage_budget = COALESCE(wage_budget,0) + ?,
                                           updated_at=?
                                           WHERE season_id=? AND team_api_id=?""",
                                        (total_cost, max(0, wage), now, str(season_id), old_team_id),
                                    )
                                from_tid = tr.get("from_team_api_id")
                                if from_tid is not None and int(from_tid) != int(target_team_id) and fee > 0:
                                    await self.bot.db.execute(
                                        """UPDATE season_teams SET
                                           transfer_budget = MAX(0, COALESCE(transfer_budget,0) - ?),
                                           updated_at=?
                                           WHERE season_id=? AND team_api_id=?""",
                                        (max(0, fee), now, str(season_id), int(from_tid)),
                                    )

                        # audit record
                        try:
                            await self.bot.db.execute(
                                """INSERT INTO player_transfers(player_api_id,from_team_api_id,to_team_api_id,season,transfer_date,transfer_type,note,created_at)
                                   VALUES(?,?,?,?,?,?,?,?)""",
                                (player_api_id, old_team_id, int(target_team_id), season_year, now[:10], "admin_revert", f"Reverted to {target_team_name} by /playerevert", now),
                            )
                        except Exception:
                            pass

                    # Persistent override so reseeds/restarts keep the admin revert.
                    try:
                        await self.bot.db.set_player_team_override(
                            player_api_id=player_api_id,
                            season=season_year,
                            target_team_api_id=int(target_team_id),
                            source_team_api_id=old_team_id,
                            reason=f"admin_revert:{target_team_name}",
                        )
                    except Exception:
                        logger.exception("Failed to persist player_team_override player=%s season=%s", player_api_id, season_year)

                    # resolve team name for report
                    from_team_name = None
                    if season_id:
                        trow = await self.bot.db.fetchone(
                            "SELECT team_name FROM season_teams WHERE season_id=? AND team_api_id=? LIMIT 1",
                            (str(season_id), old_team_id),
                        )
                        if trow:
                            from_team_name = str(dict(trow).get("team_name") or "") or None
                    if not from_team_name:
                        trow2 = await self.bot.db.fetchone(
                            "SELECT name FROM teams WHERE api_id=? ORDER BY season DESC LIMIT 1",
                            (old_team_id,),
                        )
                        if trow2:
                            from_team_name = str(dict(trow2).get("name") or "") or None
                    moved.append({"from_team_api_id": old_team_id, "from_team_name": from_team_name, "season": season_year, "transfer_id": (tr or {}).get("id")})
                except Exception as e:
                    logger.exception("playerevert failed for player_api_id=%s season=%s", player_api_id, season_year)
                    errors.append(f"{player_display} (season {season_year}, team {old_team_id}): {type(e).__name__}: {e}")

            if not moved and errors:
                await interaction.followup.send("Revert failed:\n" + "\n".join(errors)[:3800], ephemeral=True)
                return

            lines = [f"**{player_display}** reverted to **{target_team_name}** (team `{int(target_team_id)}`)."]
            for m in moved:
                tlabel = m.get("from_team_name") or str(m.get("from_team_api_id"))
                tid = m.get("transfer_id")
                extra = f", transfer `{tid}` marked reverted" if tid else ""
                lines.append(f"- Season {m.get('season')}: moved from **{tlabel}**{extra}")
            lines.append("")
            lines.append("Persistent override saved; this revert will be re-applied after reseeds/restarts.")
            if errors:
                lines.append("")
                lines.append("Errors:")
                lines.extend(f"- {e}" for e in errors[:5])
            await interaction.followup.send("\n".join(lines)[:3900], ephemeral=True)
        except Exception:
            logger.exception("playerevert command failed")
            try:
                await interaction.followup.send("Failed to revert player.", ephemeral=True)
            except Exception:
                pass

    @playerevert.autocomplete("club")
    async def playerevert_club_autocomplete(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        cur = str(current or "").strip().lower()
        choices: list[app_commands.Choice[str]] = []
        if not cur or "free".startswith(cur) or "fa".startswith(cur) or "free agents".startswith(cur):
            choices.append(app_commands.Choice(name="Free Agents", value="Free Agents"))
        try:
            if cur:
                like = f"%{cur}%"
                rows = await self.bot.db.fetchall(
                    """
                    SELECT api_id, name, league_name, season
                    FROM teams
                    WHERE LOWER(name) LIKE ? OR LOWER(COALESCE(short_name,'')) LIKE ?
                    ORDER BY season DESC, name ASC
                    LIMIT 25
                    """,
                    (like, like),
                )
            else:
                rows = await self.bot.db.fetchall(
                    "SELECT api_id, name, league_name, season FROM teams ORDER BY season DESC, name ASC LIMIT 24"
                )
            seen: set[int] = set()
            for r in rows:
                d = dict(r)
                tid = int(d.get("api_id") or 0)
                if not tid or tid in seen:
                    continue
                seen.add(tid)
                nm = str(d.get("name") or tid)
                lg = str(d.get("league_name") or "").strip()
                label = f"{nm}" + (f" ({lg})" if lg else "")
                if len(label) > 100:
                    label = label[:97] + "..."
                choices.append(app_commands.Choice(name=label, value=nm))
                if len(choices) >= 25:
                    break
        except Exception:
            logger.exception("playerevert club autocomplete failed")
        return choices[:25]


async def setup(bot):
    await bot.add_cog(TransfersCog(bot))
