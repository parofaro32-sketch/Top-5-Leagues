from __future__ import annotations

import discord
from discord import app_commands
from discord.ext import commands

from bot.ui.embeds import error_embed, info_embed


# Gemini API free-tier defaults (per key/project, as commonly documented).
# Used only for estimation; actual limits depend on your Google AI Studio tier/project.
GEMINI_MODEL_DEFAULTS: dict[str, dict[str, int]] = {
    "gemini-3.5-flash-lite": {"rpm": 30, "tpm": 1_000_000, "rpd": 1_500},
    "gemini-2.5-flash-lite": {"rpm": 15, "tpm": 250_000, "rpd": 1_000},
}

# Conservative negotiation estimate: opening + ~3 turns = 4 LLM calls/contract.
# Each call ~2,000 input + ~500 output tokens = ~2,500 tokens/call.
EST_CALLS_PER_CONTRACT = 4
EST_TOKENS_PER_CALL = 2_500
EST_TOKENS_PER_CONTRACT = EST_CALLS_PER_CONTRACT * EST_TOKENS_PER_CALL


class ApiStatusCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @app_commands.command(name="apistatus", description="Show LLM/Gemini API status and estimated contract capacity")
    async def apistatus(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        try:
            llm = getattr(self.bot, "llm_service", None)
            if llm is None:
                await interaction.followup.send(embed=error_embed("API Status", "LLM service is not available on this bot."), ephemeral=True)
                return

            enabled = bool(getattr(llm, "enabled", False))
            providers = []
            try:
                providers = llm._providers() if hasattr(llm, "_providers") else []
            except Exception:
                providers = []

            # Collect configured models across providers
            configured_models: list[str] = []
            for p in providers:
                for m in (p.get("models") or []):
                    ms = str(m).strip()
                    if ms and ms not in configured_models:
                        configured_models.append(ms)

            # Key counts
            primary_keys = []
            try:
                primary_keys = list(llm._api_keys) if hasattr(llm, "_api_keys") else []
            except Exception:
                primary_keys = []
            total_keys = 0
            key_lines = []
            for p in providers:
                pkeys = p.get("api_keys") or []
                total_keys += len(pkeys)
                name = str(p.get("name") or "provider")
                state = {}
                try:
                    state = llm._provider_state_for(name) if hasattr(llm, "_provider_state_for") else {}
                except Exception:
                    state = {}
                cooldown_until = float(state.get("cooldown_until") or 0.0)
                import time
                now = time.monotonic()
                cd = max(0, int(cooldown_until - now)) if cooldown_until > now else 0
                cd_txt = f" • cooldown {cd}s" if cd > 0 else ""
                key_lines.append(f"**{name}**: {len(pkeys)} key(s), {len(p.get('models') or [])} model(s){cd_txt}")

            # Gemini 3.5 / 2.5 status
            target_models = ["gemini-3.5-flash-lite", "gemini-2.5-flash-lite"]
            model_lines = []
            for tm in target_models:
                in_chain = any(tm.lower() == str(m).lower() for m in configured_models)
                status = "✅ configured" if (enabled and in_chain) else ("⚠️ not in model chain" if enabled else "❌ LLM disabled")
                defaults = GEMINI_MODEL_DEFAULTS.get(tm, {})
                rpm = defaults.get("rpm")
                tpm = defaults.get("tpm")
                rpd = defaults.get("rpd")
                if in_chain and enabled and rpm and tpm and rpd:
                    # Estimate per key, then multiply by primary key count (Gemini keys on primary provider).
                    primary_provider = next((p for p in providers if str(p.get("name")) == "primary"), None)
                    key_count = len((primary_provider or {}).get("api_keys") or []) or 1
                    contracts_by_rpd = (rpd * key_count) // EST_CALLS_PER_CONTRACT
                    contracts_by_tpm = ((tpm * key_count) * 60) // EST_TOKENS_PER_CONTRACT  # per hour rough cap; RPD is usually tighter
                    # Daily practical estimate based on RPD (requests/day)
                    est_contracts = contracts_by_rpd
                    model_lines.append(
                        f"**{tm}** — {status}\n"
                        f"  Defaults (est.): {rpm} RPM • {tpm:,} TPM • {rpd:,} RPD\n"
                        f"  Est. contracts/day (all keys): ~{est_contracts:,} (assumes {EST_CALLS_PER_CONTRACT} calls/contract, RPD limit)"
                    )
                else:
                    model_lines.append(f"**{tm}** — {status}")

            lines = []
            lines.append(f"**LLM Enabled:** {'Yes' if enabled else 'No'}")
            lines.append(f"**Total API Keys:** {total_keys}")
            if key_lines:
                lines.append("**Providers:**\n" + "\n".join(f"- {l}" for l in key_lines))
            lines.append("**Model Status:**\n" + "\n".join(f"- {l}" for l in model_lines))
            lines.append(
                "**Estimation assumptions:** "
                f"{EST_CALLS_PER_CONTRACT} LLM calls/contract, ~{EST_TOKENS_PER_CALL:,} tokens/call. "
                "Rate limits are Gemini free-tier defaults; actual capacity depends on your Google AI Studio tier/project and key quotas."
            )

            embed = info_embed("API Status", "\n\n".join(lines)[:3900])
            await interaction.followup.send(embed=embed, ephemeral=True)
        except Exception:
            logger = __import__("logging").getLogger(__name__)
            logger.exception("apistatus command failed")
            try:
                await interaction.followup.send(embed=error_embed("API Status", "Failed to fetch API status."), ephemeral=True)
            except Exception:
                pass


async def setup(bot):
    await bot.add_cog(ApiStatusCog(bot))
