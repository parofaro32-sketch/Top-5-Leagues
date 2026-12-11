from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from typing import Any

from engine import events as E
from engine.llm_match_prompt import MATCH_ENGINE_SYSTEM_PROMPT
from engine.models import Lineup, MatchState, Player, PlayerMatchState, Side, Team, TeamMatchState, default_tactics

logger = logging.getLogger(__name__)


@dataclass
class StepResult:
    events: list[dict[str, Any]]
    break_reached: str | None = None
    finished: bool = False


_BREAK_MARKERS = {
    "halftime": [r"\bhalf[- ]?time\b", r"\bht\b", r"\b45'\b"],
    "break_60": [r"\b60'\b", r"\b60th minute\b"],
    "break_75": [r"\b75'\b", r"\b75th minute\b"],
    "break_90": [r"\b90'\b", r"\bend of (regular|normal) time\b", r"\bfull[- ]?time\b"],
    "break_105": [r"\b105'\b"],
    "break_120": [r"\b120'\b"],
    "pre_penalties": [r"\bpenalt(?:y|ies)\b.*\bshootout\b", r"\bpre[- ]penalt"],
}

# Map prompt break times to our state pending_break values
_TIME_TO_BREAK = {
    45: "halftime",
    60: "break_60",
    75: "break_75",
    90: "break_90",
    105: "break_105",
    120: "break_120",
}


def _clamp_text(text: str, limit: int = 3800) -> str:
    t = str(text or "").strip()
    if len(t) <= limit:
        return t
    return t[: max(0, limit - 3)].rstrip() + "..."


def _norm_ws(s: str) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip()


class LLMMatchEngine:
    """Pure LLM-driven match engine. Gemini simulates; bot orchestrates breaks/subs/tactics."""

    def __init__(self, state: MatchState, llm_service=None, morale_map: dict[int, int] | None = None):
        self.state = state
        self.llm = llm_service
        self._history: list[dict[str, str]] = []
        self._pending_segment_events: list[dict[str, Any]] = []
        self._pending_break: str | None = None
        self._pending_finished: bool = False
        self._initialized = False
        self._last_llm_text = ""
        self._empty_continue_count = 0
        self._resume_fail_count = 0
        self._morale_map: dict[int, int] = {int(k): int(v) for k, v in (morale_map or {}).items()}
        # restore history if persisted
        try:
            h = (state.submission or {}).get("llm_history")
            if isinstance(h, list):
                self._history = [m for m in h if isinstance(m, dict) and m.get("role") in ("user", "assistant") and m.get("content")][-20:]
        except Exception:
            self._history = []

    def set_morale_map(self, morale_map: dict[int, int] | None) -> None:
        self._morale_map = {int(k): int(v) for k, v in (morale_map or {}).items()}

    def _morale_label(self, player_api_id: int) -> str:
        m = int(self._morale_map.get(int(player_api_id), 50))
        if m >= 90: return f"{m}/100 Extremely Happy"
        if m >= 75: return f"{m}/100 Happy"
        if m >= 50: return f"{m}/100 Content"
        if m >= 30: return f"{m}/100 Unhappy"
        if m >= 10: return f"{m}/100 Very Unhappy"
        return f"{m}/100 Extremely Unhappy"

    @classmethod
    def initialize(cls, *, match_id: str, guild_id: int | None, channel_id: int | None, mode: str,
                   home_team: Team, away_team: Team, home_lineup: Lineup, away_lineup: Lineup,
                   home_tactics: dict[str, Any] | None, away_tactics: dict[str, Any] | None,
                   home_players: list[Player], away_players: list[Player], seed: int | None = None,
                   llm_service=None,
                   season_id: str | None = None, fixture_id: int | None = None, matchday: int | None = None,
                   league_key: str | None = None, competition_type: str = "friendly",
                   morale_map: dict[int, int] | None = None) -> "LLMMatchEngine":
        import random
        rng_seed = seed if seed is not None else random.randint(1, 2**31 - 1)
        st = MatchState(
            id=match_id, guild_id=guild_id, channel_id=channel_id, mode=mode,  # type: ignore[arg-type]
            home=TeamMatchState("home", home_team, home_lineup, json.loads(json.dumps(home_tactics or default_tactics()))),
            away=TeamMatchState("away", away_team, away_lineup, json.loads(json.dumps(away_tactics or default_tactics()))),
            status="setup", minute=0, phase="pre_kickoff", rng_seed=rng_seed,
            season_id=season_id, fixture_id=fixture_id, matchday=matchday, league_key=league_key, competition_type=competition_type or "friendly",
        )
        eng = cls(st, llm_service=llm_service, morale_map=morale_map)
        for p in home_players:
            st.players_index[st.player_key("home", p.api_id)] = p
        for p in away_players:
            st.players_index[st.player_key("away", p.api_id)] = p
        eng._init_ps("home", home_lineup)
        eng._init_ps("away", away_lineup)
        st.possession_side = "home" if random.Random(rng_seed).random() < 0.5 else "away"
        st.stoppage_time_1 = random.Random(rng_seed + 1).randint(1, 4)
        st.stoppage_time_2 = random.Random(rng_seed + 2).randint(3, 6)
        return eng

    # ---- interface parity with MatchEngine ----
    def is_waiting_for_break_decisions(self) -> bool:
        return self.state.pending_break is not None and self.state.status in {"break", "halftime"}

    def mark_break_decision(self, side: Side, done: bool = True):
        if side == "home":
            self.state.home_break_decision_done = done
        else:
            self.state.away_break_decision_done = done

    def _norm_line(self, text: str) -> str:
        return " ".join(str(text).strip().lower().split())

    def _emit(self, event_type: str, team_side: Side | None = None, player_api_id: int | None = None,
              payload: dict[str, Any] | None = None, commentary: str | None = None,
              public_payload: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = payload or {}
        text = commentary or str(payload.get("detail") or payload.get("summary") or "")
        ev = {
            "seq": self.state.next_event_seq,
            "minute": self.state.minute,
            "extra_minute": self.state.extra_minute,
            "phase": self.state.phase,
            "event_type": event_type,
            "team_side": team_side,
            "player_api_id": player_api_id,
            "payload": payload,
            "commentary": text,
            "public_payload": public_payload or payload,
        }
        self.state.next_event_seq += 1
        # Keep a lightweight in-memory event record
        try:
            from engine.models import MatchEvent
            self.state.events.append(MatchEvent.from_dict(ev))
        except Exception:
            pass
        return ev

    # ---- state helpers ----
    def player_state(self, side: Side, player_api_id: int) -> PlayerMatchState | None:
        return self.state.player_states.get(self.state.player_key(side, int(player_api_id)))

    def on_pitch(self, side: Side) -> list[PlayerMatchState]:
        return [ps for ps in self.state.player_states.values() if ps.team_side == side and ps.on_pitch and not ps.red_card]

    def gk(self, side: Side) -> PlayerMatchState | None:
        for ps in self.on_pitch(side):
            if ps.is_goalkeeper:
                return ps
        for ps in self.on_pitch(side):
            if ps.position == "GK":
                return ps
        return None

    def _init_ps(self, side: Side, lineup: Lineup):
        self.state.player_states = {k: v for k, v in self.state.player_states.items() if v.team_side != side}
        for e in lineup.starters + lineup.bench:
            is_starter = any(s.player_api_id == e.player_api_id for s in lineup.starters)
            key = self.state.player_key(side, e.player_api_id)
            player = self.state.players_index.get(key)
            stamina = 100.0
            if player and is_starter:
                stamina = max(90.0, min(100.0, 95.0 + (getattr(player.attributes, "stamina", 70) - 70) * 0.1))
            pos = e.position or (player.position if player else "MID")
            self.state.player_states[key] = PlayerMatchState(
                player_api_id=e.player_api_id, name=e.name, team_side=side, position=pos,
                slot=e.slot, on_pitch=is_starter, is_starter=is_starter,
                is_goalkeeper=(e.slot == "GK" or e.player_api_id == lineup.goalkeeper_player_id or pos == "GK"),
                is_captain=(e.player_api_id == lineup.captain_player_id), stamina=stamina, rating=6.5, rating_points=6.5,
            )

    def replace_lineup(self, side: Side, lineup: Lineup):
        team = self.state.team(side)
        team.lineup = lineup
        self._init_ps(side, lineup)

    # ---- LLM plumbing ----
    def _ensure_llm(self):
        if self.llm is None:
            raise RuntimeError("LLM service not available for match simulation")

    def _build_lineup_block(self, side: Side) -> str:
        team = self.state.team(side)
        lu = team.lineup
        lines = [f"TEAM: {team.team.name}", f"FORMATION: {lu.formation}"]
        lines.append("STARTERS:")
        for s in lu.starters:
            p = self.state.players_index.get(self.state.player_key(side, s.player_api_id))
            attrs = {}
            if p and getattr(p, "attributes", None):
                try:
                    attrs = p.attributes.to_dict()
                except Exception:
                    attrs = {}
            ovr = None
            try:
                if p and getattr(p, "attributes", None):
                    ovr = round(float(p.attributes.overall(s.position or p.position)), 1)
            except Exception:
                ovr = None
            parts = [f"- {s.name}", f"pos={s.position or 'MID'}"]
            if s.slot:
                parts.append(f"slot={s.slot}")
            if p and p.age is not None:
                parts.append(f"age={p.age}")
            if p and p.nationality:
                parts.append(f"nat={p.nationality}")
            if ovr is not None:
                parts.append(f"OVR={ovr}")
            parts.append(f"morale={self._morale_label(s.player_api_id)}")
            if attrs:
                # compact key attrs
                keep = ("passing","shooting","finishing","dribbling","pace","acceleration","strength","stamina","positioning","tackling","interceptions","defensive_awareness","creativity","crossing","heading","goalkeeping","decision_making","composure")
                compact = {k: int(attrs.get(k, 0)) for k in keep if k in attrs}
                parts.append("attrs=" + json.dumps(compact, separators=(",", ":")))
            lines.append(" ".join(parts))
        lines.append("BENCH:")
        for b in lu.bench:
            p = self.state.players_index.get(self.state.player_key(side, b.player_api_id))
            ovr = None
            try:
                if p and getattr(p, "attributes", None):
                    ovr = round(float(p.attributes.overall(b.position or p.position)), 1)
            except Exception:
                ovr = None
            lines.append(f"- {b.name} pos={b.position or 'MID'}" + (f" OVR={ovr}" if ovr is not None else "") + f" morale={self._morale_label(b.player_api_id)}")
        # Tactics (private to this side, but LLM needs them to simulate; tactical privacy rule prevents leaking in commentary)
        tac = team.tactics or default_tactics()
        lines.append("TACTICS (CONFIDENTIAL - MUST FOLLOW EXACTLY, NEVER REVEAL IN COMMENTARY):")
        lines.append(json.dumps(tac, ensure_ascii=False))
        try:
            sub = self.state.submission or {}
            raw_tactics = str(sub.get(f"{side}_tactics_text") or sub.get(f"{side}_setup_tactics_text") or "").strip()
            tactics_summary = str(sub.get(f"{side}_tactics_summary") or "").strip()
            if raw_tactics:
                lines.append("MANAGER TACTICAL INSTRUCTIONS (MANDATORY - APPLY THROUGHOUT MATCH):")
                lines.append(raw_tactics[:3000])
            elif tactics_summary:
                lines.append("MANAGER TACTICAL INSTRUCTIONS (MANDATORY - APPLY THROUGHOUT MATCH):")
                lines.append(tactics_summary[:1500])
        except Exception:
            pass
        return "\n".join(lines)

    def _mode_label(self) -> str:
        mode = str(getattr(self.state, "mode", "") or "").strip().lower()
        if mode == "manager_vs_manager":
            return "Manager vs Manager"
        if mode == "manager_vs_bot":
            return "Manager vs Bot"
        if mode == "bot_vs_bot":
            return "Bot vs Bot"
        return mode.replace("_", " ").title() or "Unknown"

    def _build_match_setup_message(self) -> str:
        home = self._build_lineup_block("home")
        away = self._build_lineup_block("away")
        st = self.state
        sub = st.submission or {}

        home_name = st.home.team.name
        away_name = st.away.team.name
        mode = str(getattr(st, "mode", "") or "bot_vs_bot")
        mode_label = self._mode_label()
        competition = str(sub.get("competition") or sub.get("match_type") or st.competition_type or "Match").strip()
        season_name = str(sub.get("season_name") or "").strip()
        matchday = st.matchday if st.matchday is not None else sub.get("matchday")
        fixture_id = st.fixture_id if st.fixture_id is not None else sub.get("fixture_id")

        ctx_lines = [
            "MATCH CONTEXT (authoritative - use these exact details):",
            f"- Home Team: {home_name}",
            f"- Away Team: {away_name}",
            f"- Match Mode: {mode_label} ({mode})",
            f"- Competition: {competition}",
        ]
        if season_name:
            ctx_lines.append(f"- Season: {season_name}")
        if matchday is not None and str(matchday).strip() != "":
            ctx_lines.append(f"- Matchday: {matchday}")
        if fixture_id is not None and str(fixture_id).strip() != "":
            ctx_lines.append(f"- Fixture ID: {fixture_id}")
        if st.season_id:
            ctx_lines.append(f"- Season ID: {st.season_id}")

        # Manager presence
        home_mgr = sub.get("home_manager_id")
        away_mgr = sub.get("away_manager_id")
        if home_mgr is not None:
            ctx_lines.append(f"- Home Manager: Human (<@{home_mgr}>)")
        else:
            ctx_lines.append("- Home Manager: AI/Bot")
        if away_mgr is not None:
            ctx_lines.append(f"- Away Manager: Human (<@{away_mgr}>)")
        else:
            ctx_lines.append("- Away Manager: AI/Bot")

        if mode == "bot_vs_bot":
            mode_instr = (
                "This is a Bot vs Bot fixture. There are no human managers. "
                "Simulate realistically according to the system prompt. "
                "You must still STOP at each scheduled break and wait for instructions; the bot will send continuation instructions (including any AI tactical changes) before each next segment."
            )
        elif mode == "manager_vs_manager":
            mode_instr = (
                "This is a Manager vs Manager fixture. Both sides are human-managed. "
                "You must STOP at each scheduled break and wait for instructions from both managers before continuing."
            )
        else:
            mode_instr = (
                "This is a Manager vs Bot fixture. One side is human-managed and the other is AI-controlled. "
                "You must STOP at each scheduled break and wait for instructions; the bot will provide any AI-side decisions and relay human manager decisions."
            )

        return (
            "Begin the match simulation now using the exact fixture context below.\n"
            "Follow the system instructions exactly. Display starting lineups and kick off from 1' to 45', then stop at the first scheduled break.\n"
            f"{mode_instr}\n"
            "IMPORTANT: Each side's TACTICS and MANAGER TACTICAL INSTRUCTIONS are mandatory. Simulate both teams according to their submitted tactics/instructions throughout the match (formation behavior, pressing, line height, tempo, build-up, transitions, width, marking, and any custom instructions). Do not reveal opponent tactics in commentary.\n"
            "AI/BOT MANAGERS: AI-managed sides make realistic substitutions and tactical changes at breaks based on match state (score, stamina, ratings, cards/injuries, momentum). Apply any AI decisions provided in break messages exactly.\n"
            "TOUCHLINE INTERACTIONS: During tactical breaks, human managers may use Touchline Interactions (motivation, criticism, referee questions, opposition reactions, celebrations, tactical communication). If touchline actions are provided in a break-resume message, reflect them naturally and fairly; backend effects are already applied. Never invent incidents/goals/cards/subs from touchline actions and never show bias.\n\n"
            + "\n".join(ctx_lines)
            + "\n\n"
            f"=== HOME SIDE ({home_name}) ===\n{home}\n\n=== AWAY SIDE ({away_name}) ===\n{away}\n\n"
            "Simulate now: show starting lineups, then play 1' to 45' (4-6 key events total for this interval), then stop at Half-Time with the required break outputs."
        )

    async def _call_llm(self, user_message: str, *, temperature: float = 0.7, max_tokens: int = 3500) -> str | None:
        self._ensure_llm()
        msgs: list[dict[str, str]] = [{"role": "system", "content": MATCH_ENGINE_SYSTEM_PROMPT}]
        # include conversation history
        for h in self._history[-20:]:
            if isinstance(h, dict) and h.get("role") in ("user", "assistant") and str(h.get("content") or "").strip():
                msgs.append({"role": h["role"], "content": str(h["content"])[:12000]})
        msgs.append({"role": "user", "content": user_message})
        resp = await self.llm.chat(msgs, temperature=temperature, max_tokens=max_tokens)
        if isinstance(resp, str) and resp.strip():
            self._history.append({"role": "user", "content": user_message[:12000]})
            self._history.append({"role": "assistant", "content": resp[:12000]})
            # keep history bounded
            if len(self._history) > 30:
                self._history = self._history[-30:]
            self.state.submission["llm_history_len"] = len(self._history)
            # persist trimmed history for restart recovery
            try:
                self.state.submission["llm_history"] = self._history[-20:]
            except Exception:
                pass
            self._last_llm_text = resp
            return resp
        return None

    # ---- parsing helpers ----
    def _parse_score_from_text(self, text: str) -> tuple[int, int] | None:
        # Look in internal memory tracker first
        m = re.search(r"Score:\s*\[?\s*(.+?)\s+(\d+)\s*[-–]\s*(\d+)\s+(.+?)\s*\]?", text, flags=re.IGNORECASE)
        if m:
            try:
                a, s1, s2, b = m.group(1).strip(), int(m.group(2)), int(m.group(3)), m.group(4).strip()
                # map to home/away by team name match
                hn = self.state.home.team.name.lower()
                an = self.state.away.team.name.lower()
                if hn in a.lower() or a.lower() in hn:
                    return (s1, s2)
                if an in a.lower() or a.lower() in an:
                    return (s2, s1)
                # fallback: if b matches away
                if an in b.lower() or b.lower() in an:
                    return (s1, s2)
                if hn in b.lower() or b.lower() in hn:
                    return (s2, s1)
            except Exception:
                pass
        # fallback: find last "Team A X - Y Team B" style in text
        hn = re.escape(self.state.home.team.name)
        an = re.escape(self.state.away.team.name)
        m2 = re.search(rf"({hn})\s+(\d+)\s*[-–]\s*(\d+)\s+({an})", text, flags=re.IGNORECASE)
        if m2:
            return (int(m2.group(2)), int(m2.group(3)))
        m3 = re.search(rf"({an})\s+(\d+)\s*[-–]\s*(\d+)\s+({hn})", text, flags=re.IGNORECASE)
        if m3:
            return (int(m3.group(3)), int(m3.group(2)))
        # generic score pattern near "GOAL!" lines - last one wins, but hard to map; skip
        return None

    def _detect_break(self, text: str) -> tuple[str | None, bool]:
        """Return (pending_break, finished)."""
        t = text.lower()
        # full time / final
        if re.search(r"\bfull[- ]?time\b|\bft\b", t) and re.search(r"\b(final|match stat|player ratings|man of the match|medical report)\b", t):
            # likely final output
            if re.search(r"\b(extra time|penalt(?:y|ies) shootout|pre[- ]penalt)\b", t) and not re.search(r"\bmatch stat sheet\b.*\bplayer ratings\b", t, flags=re.DOTALL):
                pass
            else:
                # check if it's truly the end (no "waiting for instructions for extra time" style?) 
                # Prompt says breaks at 90,105,120,pre-penalties for extra time. At full time final, include medical report.
                if re.search(r"\bmedical report\b", t) or re.search(r"\bofficial man of the match\b", t):
                    return (None, True)
        # Pre-penalties break
        if re.search(r"\bpre[- ]penalt", t) or (re.search(r"\bpenalt(?:y|ies) shootout\b", t) and re.search(r"\bwait|stop\b", t)):
            return ("pre_penalties", False)
        # Detect break by explicit break markers
        if re.search(r"\bhalf[- ]?time\b", t) and re.search(r"\b(wait|stop|break|instructions)\b", t):
            return ("halftime", False)
        # 60/75/90/105/120 minute breaks
        for minute, br in [(120, "break_120"), (105, "break_105"), (90, "break_90"), (75, "break_75"), (60, "break_60")]:
            if re.search(rf"\b{minute}(?:\+\d+)?'\b", t) or re.search(rf"\b{minute}th minute\b", t):
                if re.search(r"\b(wait|stop|break|instructions|tactical break)\b", t):
                    return (br, False)
        # If it includes match stat sheet and fitness sheet at end, likely a break
        if re.search(r"\bmatch stat sheet\b", t) and re.search(r"\bfitness sheet\b", t):
            # infer break from last minute mentioned
            mins = [int(x) for x in re.findall(r"\b(45|60|75|90|105|120)\b", t)]
            if mins:
                m = max(mins)
                br = _TIME_TO_BREAK.get(m)
                if br:
                    # but 90 could be full time
                    if m == 90 and re.search(r"\bmedical report\b", t):
                        return (None, True)
                    return (br, False)
        # Full time without extra time markers
        if re.search(r"\bfull[- ]?time\b", t) and re.search(r"\bmedical report\b", t):
            return (None, True)
        return (None, False)

    def _parse_minute_from_text(self, text: str) -> int | None:
        # take the last minute marker
        mins = re.findall(r"\b(\d{1,3})(?:\+\d+)?'", text)
        if not mins:
            return None
        try:
            vals = [int(m) for m in mins if 0 <= int(m) <= 130]
            return vals[-1] if vals else None
        except Exception:
            return None

    def _update_state_from_text(self, text: str):
        score = self._parse_score_from_text(text)
        if score:
            self.state.home.score, self.state.away.score = int(score[0]), int(score[1])
        minute = self._parse_minute_from_text(text)
        if minute is not None:
            self.state.minute = max(self.state.minute, int(minute))
        # rough stats parse
        self._parse_stats_from_text(text)
        # per-player stat/event parsing (goals, assists, cards, subs, ratings)
        try:
            self._parse_player_events_from_text(text)
        except Exception:
            logger.exception("LLMMatchEngine player event parsing failed match_id=%s", getattr(self.state, "id", None))

    def _parse_stats_from_text(self, text: str):
        # Try to parse "Possession %: Home X - Y Away" or table-like lines
        t = text
        def _find_pair(label_patterns, cast=float):
            for lp in label_patterns:
                m = re.search(lp + r"[^\d]*(\d+(?:\.\d+)?)\s*[%]?\s*[-–|/]\s*(\d+(?:\.\d+)?)", t, flags=re.IGNORECASE)
                if m:
                    try:
                        return cast(m.group(1)), cast(m.group(2))
                    except Exception:
                        pass
            return None
        poss = _find_pair([r"possession"])
        if poss:
            self.state.home.possession_share = float(poss[0])
            self.state.away.possession_share = float(poss[1])
        shots = _find_pair([r"shots\s*\(on target\)", r"shots on target", r"shots"], int)
        if shots:
            # if "shots (on target)" pattern gave "X (Y)" we won't match well; try better
            pass
        m_shots = re.search(r"shots(?:\s*\(on target\))?[^\d]*(\d+)\s*\((\d+)\)\s*[-–|]\s*(\d+)\s*\((\d+)\)", t, flags=re.IGNORECASE)
        if m_shots:
            self.state.home.shots = int(m_shots.group(1))
            self.state.home.shots_on_target = int(m_shots.group(2))
            self.state.away.shots = int(m_shots.group(3))
            self.state.away.shots_on_target = int(m_shots.group(4))
        m_xg = re.search(r"xg[^\d]*(\d+(?:\.\d+)?)\s*[-–|]\s*(\d+(?:\.\d+)?)", t, flags=re.IGNORECASE)
        if m_xg:
            self.state.home.xg = float(m_xg.group(1))
            self.state.away.xg = float(m_xg.group(2))
        m_fouls = re.search(r"fouls[^\d]*(\d+)\s*[-–|]\s*(\d+)", t, flags=re.IGNORECASE)
        if m_fouls:
            self.state.home.fouls = int(m_fouls.group(1))
            self.state.away.fouls = int(m_fouls.group(2))
        m_corners = re.search(r"corners[^\d]*(\d+)\s*[-–|]\s*(\d+)", t, flags=re.IGNORECASE)
        if m_corners:
            self.state.home.corners = int(m_corners.group(1))
            self.state.away.corners = int(m_corners.group(2))
        m_off = re.search(r"offsides[^\d]*(\d+)\s*[-–|]\s*(\d+)", t, flags=re.IGNORECASE)
        if m_off:
            self.state.home.offsides = int(m_off.group(1))
            self.state.away.offsides = int(m_off.group(2))

    # ---- per-player parsing (best-effort from LLM text) ----
    def _norm_name(self, name: str | None) -> str:
        s = str(name or "").strip().lower()
        try:
            import unicodedata as _ud
            s = "".join(c for c in _ud.normalize("NFKD", s) if not _ud.combining(c))
        except Exception:
            pass
        s = re.sub(r"[^a-z0-9\s]", " ", s)
        s = re.sub(r"\s+", " ", s).strip()
        return s

    def _player_state_candidates(self, side: str | None = None) -> list[PlayerMatchState]:
        out = []
        for ps in self.state.player_states.values():
            if side and ps.team_side != side:
                continue
            out.append(ps)
        return out

    def _find_player_state_by_name(self, name: str, *, side: str | None = None, prefer_on_pitch: bool = True) -> PlayerMatchState | None:
        q = self._norm_name(name)
        if not q:
            return None
        cands = self._player_state_candidates(side)
        if not cands:
            return None

        def score(ps: PlayerMatchState) -> float:
            pn = self._norm_name(ps.name)
            if not pn:
                return -1.0
            sc = 0.0
            if q == pn:
                sc = 1.0
            elif q in pn or pn in q:
                sc = 0.9
            else:
                qt = set(q.split())
                pt = set(pn.split())
                inter = len(qt & pt)
                union = len(qt | pt) or 1
                sc = inter / union
                if qt and pt and list(qt)[-1] == list(pt)[-1] and len(qt) == 1:
                    sc = max(sc, 0.85)
            if prefer_on_pitch and ps.on_pitch:
                sc += 0.05
            return sc

        scored = [(score(ps), ps) for ps in cands]
        scored.sort(key=lambda x: x[0], reverse=True)
        if not scored or scored[0][0] < 0.55:
            return None
        # ambiguity guard
        if len(scored) > 1 and scored[0][0] < 0.88 and (scored[0][0] - scored[1][0]) < 0.08:
            # allow unique last-token match
            ql = q.split()[-1] if q.split() else ""
            top_last = [ps for sc, ps in scored[:5] if sc >= 0.55 and (self._norm_name(ps.name).split()[-1:] == [ql])]
            if len(top_last) == 1:
                return top_last[0]
            return None
        return scored[0][1]

    def _team_side_from_text(self, text: str) -> str | None:
        t = str(text or "").lower()
        hn = str(self.state.home.team.name or "").lower()
        an = str(self.state.away.team.name or "").lower()
        if hn and hn in t:
            return "home"
        if an and an in t:
            return "away"
        # short/last token fallback
        hlast = hn.split()[-1] if hn.split() else ""
        alast = an.split()[-1] if an.split() else ""
        if hlast and re.search(rf"\b{re.escape(hlast)}\b", t):
            return "home"
        if alast and re.search(rf"\b{re.escape(alast)}\b", t):
            return "away"
        return None

    def _ensure_player_minutes_baseline(self) -> None:
        # Ensure starters are marked as on pitch; actual final minutes are computed by match_service.
        for ps in self.state.player_states.values():
            if ps.is_starter and not ps.red_card and ps.substituted_out_minute is None:
                # keep on_pitch true unless explicitly subbed out
                if ps.on_pitch is False and ps.substituted_in_minute is None:
                    # don't force; respect sub state
                    pass
            if ps.on_pitch and ps.minutes_played <= 0 and self.state.status == "finished":
                # leave to match_service finalizer; but set a reasonable baseline
                ps.minutes_played = max(ps.minutes_played, 0)

    def _apply_goal_credit(self, scorer_name: str, assist_name: str | None, *, context_text: str = "") -> None:
        scorer = self._find_player_state_by_name(scorer_name)
        if not scorer:
            # try to infer side from context
            side = self._team_side_from_text(context_text)
            scorer = self._find_player_state_by_name(scorer_name, side=side)
        if not scorer:
            return
        # Avoid double-counting: compare to team score total contribution? Not perfect.
        # We only increment when parsing a goal event line once per text segment; caller controls dedupe.
        scorer.goals = int(getattr(scorer, "goals", 0) or 0) + 1
        if assist_name:
            a = assist_name.strip().lower()
            if a not in {"unassisted", "none", "n/a", "no assist", "own goal", "og", "penalty", "pen"} and "unassist" not in a:
                assister = self._find_player_state_by_name(assist_name, side=scorer.team_side)
                if assister and assister.player_api_id != scorer.player_api_id:
                    assister.assists = int(getattr(assister, "assists", 0) or 0) + 1

    def _apply_card_from_text(self, text: str) -> None:
        # very conservative: only credit when a clear "yellow card"/"red card" appears near a player name.
        # We avoid double-counting by keeping a seen set on state.submission.
        seen = set()
        try:
            raw = (self.state.submission or {}).get("_llm_cards_seen") or []
            if isinstance(raw, list):
                seen = set(str(x) for x in raw)
        except Exception:
            seen = set()

        def _mark(key: str) -> bool:
            if key in seen:
                return False
            seen.add(key)
            return True

        # Red cards
        for m in re.finditer(r"([A-Z][A-Za-zÀ-ÿ'\.\-]+(?:\s+[A-Z][A-Za-zÀ-ÿ'\.\-]+){0,3})[^\n]{0,60}?\b(red card|sent off|second yellow)\b", str(text or "")):
            name = m.group(1).strip()
            ps = self._find_player_state_by_name(name)
            if not ps:
                continue
            key = f"red:{ps.team_side}:{ps.player_api_id}"
            if not _mark(key):
                continue
            ps.red_card = True
            ps.on_pitch = False
            ps.substituted_out_minute = ps.substituted_out_minute or int(getattr(self.state, "minute", 0) or 0)
        # Yellow cards
        for m in re.finditer(r"([A-Z][A-Za-zÀ-ÿ'\.\-]+(?:\s+[A-Z][A-Za-zÀ-ÿ'\.\-]+){0,3})[^\n]{0,60}?\b(yellow card|booked|cautioned)\b", str(text or "")):
            name = m.group(1).strip()
            # skip "second yellow" handled above
            window = m.group(0).lower()
            if "second yellow" in window or "sent off" in window:
                continue
            ps = self._find_player_state_by_name(name)
            if not ps:
                continue
            key = f"yellow:{ps.team_side}:{ps.player_api_id}:{self.state.minute}:{name.lower()}"
            if not _mark(key):
                continue
            ps.yellow_cards = int(getattr(ps, "yellow_cards", 0) or 0) + 1

        try:
            if isinstance(self.state.submission, dict):
                self.state.submission["_llm_cards_seen"] = list(seen)[-500:]
        except Exception:
            pass

    def _apply_substitution_from_text(self, off_name: str, on_name: str, minute: int | None = None) -> None:
        off = self._find_player_state_by_name(off_name, prefer_on_pitch=True)
        on = self._find_player_state_by_name(on_name, prefer_on_pitch=False)
        # infer side from off/on
        side = off.team_side if off else (on.team_side if on else None)
        if off is None and side:
            off = self._find_player_state_by_name(off_name, side=side, prefer_on_pitch=True)
        if on is None and side:
            on = self._find_player_state_by_name(on_name, side=side, prefer_on_pitch=False)
        if not off or not on or off.team_side != on.team_side:
            return
        if off.player_api_id == on.player_api_id:
            return
        if off.substituted_out_minute is not None and not off.on_pitch and on.on_pitch:
            return  # already applied
        m = int(minute if minute is not None else (self.state.minute or 0))
        off.on_pitch = False
        off.substituted_out_minute = m
        if off.minutes_played <= 0:
            # baseline; finalizer will recompute
            off.minutes_played = max(0, m)
        on.on_pitch = True
        on.substituted_in_minute = m if on.substituted_in_minute is None else min(int(on.substituted_in_minute), m)
        if on.minutes_played <= 0:
            on.minutes_played = 0

    def _parse_substitutions_from_text(self, text: str) -> None:
        t = str(text or "")
        # Format: "🔄 Substitution Jones El-Abdellaoui ⬅️ Carles Pérez" (on <- off)
        for m in re.finditer(r"Substitution\s+(.+?)\s*(?:⬅️|<-|←)\s*(.+?)(?:\n|$)", t, flags=re.IGNORECASE):
            on_name = m.group(1).strip(" -*\t")
            off_name = m.group(2).strip(" -*\t")
            self._apply_substitution_from_text(off_name, on_name, minute=self._parse_minute_from_text(m.group(0)))
        # Format: "OFF: Name ON: Name" / "Name OFF -> Name ON"
        for m in re.finditer(r"(?:OFF|Out)\s*[:\-]\s*(.+?)\s+(?:ON|In)\s*[:\-]\s*(.+?)(?:\n|$)", t, flags=re.IGNORECASE):
            off_name = m.group(1).strip(" -*\t")
            on_name = m.group(2).strip(" -*\t")
            self._apply_substitution_from_text(off_name, on_name, minute=self._parse_minute_from_text(m.group(0)))
        # Arrow format "Carles Pérez -> Jones El-Abdellaoui"
        for m in re.finditer(r"([A-Z][A-Za-zÀ-ÿ'\.\-]+(?:\s+[A-Z][A-Za-zÀ-ÿ'\.\-]+){0,3})\s*(?:->|➡️|→)\s*([A-Z][A-Za-zÀ-ÿ'\.\-]+(?:\s+[A-Z][A-Za-zÀ-ÿ'\.\-]+){0,3})", t):
            left = m.group(1).strip()
            right = m.group(2).strip()
            # Heuristic: if left is currently on pitch and right is bench, treat as off->on
            left_ps = self._find_player_state_by_name(left)
            right_ps = self._find_player_state_by_name(right)
            if left_ps and right_ps and left_ps.team_side == right_ps.team_side:
                if left_ps.on_pitch and not right_ps.on_pitch:
                    self._apply_substitution_from_text(left, right, minute=self._parse_minute_from_text(m.group(0)))
                elif right_ps.on_pitch and not left_ps.on_pitch:
                    self._apply_substitution_from_text(right, left, minute=self._parse_minute_from_text(m.group(0)))

    def _parse_ratings_from_text(self, text: str) -> None:
        # Lines like: "Player Name (POS): 7.2 — note" or "Player Name: 7.2"
        for m in re.finditer(r"^\s*([A-Za-zÀ-ÿ'\.\-]+(?:\s+[A-Za-zÀ-ÿ'\.\-]+){0,4})\s*(?:\([A-Z]{2,3}\))?\s*[:\-]\s*([0-9](?:\.[0-9])?|10(?:\.0)?)\b", str(text or ""), flags=re.MULTILINE):
            name = m.group(1).strip()
            if len(name) < 3:
                continue
            if name.lower() in {"team", "home", "away", "formation", "possession", "shots", "fouls", "corners", "offsides", "goals", "passes"}:
                continue
            try:
                rating = float(m.group(2))
            except Exception:
                continue
            if rating < 1 or rating > 10:
                continue
            ps = self._find_player_state_by_name(name)
            if not ps:
                continue
            # Only apply plausible rating lines (usually in ratings section). Avoid overriding with random numbers.
            ps.rating = rating
            ps.rating_points = rating

    def _parse_player_events_from_text(self, text: str) -> None:
        t = str(text or "")
        if not t.strip():
            return
        self._ensure_player_minutes_baseline()

        # Goals: "*(Goal: Scorer | Assist: Assister)*"
        goal_seen = set()
        try:
            raw = (self.state.submission or {}).get("_llm_goals_seen") or []
            if isinstance(raw, list):
                goal_seen = set(str(x) for x in raw)
        except Exception:
            goal_seen = set()
        for m in re.finditer(r"Goal\s*:\s*([^\n|*]+?)\s*\|\s*Assist\s*:\s*([^\n*]+?)(?:\*|\n|$)", t, flags=re.IGNORECASE):
            scorer = m.group(1).strip(" *\t-")
            assist = m.group(2).strip(" *\t-")
            key = f"{self._norm_name(scorer)}|{self._norm_name(assist)}|{self.state.minute}|{self.state.home.score}-{self.state.away.score}"
            if key in goal_seen:
                continue
            goal_seen.add(key)
            # Determine context (line around)
            start = max(0, m.start() - 120)
            end = min(len(t), m.end() + 120)
            ctx = t[start:end]
            self._apply_goal_credit(scorer, assist, context_text=ctx)
        try:
            if isinstance(self.state.submission, dict):
                self.state.submission["_llm_goals_seen"] = list(goal_seen)[-300:]
        except Exception:
            pass

        # Substitutions
        try:
            self._parse_substitutions_from_text(t)
        except Exception:
            logger.exception("LLM sub parse failed")

        # Cards (conservative)
        try:
            self._apply_card_from_text(t)
        except Exception:
            logger.exception("LLM card parse failed")

        # Ratings / MOTM (useful for final stats)
        try:
            if re.search(r"(?im)^\s*#{0,3}\s*.*player ratings|MOTM|man of the match", t):
                self._parse_ratings_from_text(t)
                m_motm = re.search(r"MOTM\s*:\s*([A-Za-zÀ-ÿ'\.\-]+(?:\s+[A-Za-zÀ-ÿ'\.\-]+){0,4})", t, flags=re.IGNORECASE)
                if m_motm:
                    motm = self._find_player_state_by_name(m_motm.group(1).strip())
                    if motm:
                        # store as a hint by boosting rating slightly if already parsed; do not fabricate
                        motm.rating = max(float(getattr(motm, "rating", 6.5) or 6.5), 7.5)
        except Exception:
            logger.exception("LLM rating parse failed")

    def _chunk_text(self, text: str, limit: int = 1900) -> list[str]:
        t = str(text or "").strip()
        if not t:
            return []
        if len(t) <= limit:
            return [t]

        # Split into atomic blocks: code fences, markdown tables, and paragraph blocks.
        lines = t.splitlines()
        blocks: list[str] = []
        i = 0
        while i < len(lines):
            line = lines[i]
            # code fence block
            if line.strip().startswith("```"):
                fence = [line]
                i += 1
                while i < len(lines):
                    fence.append(lines[i])
                    if lines[i].strip().startswith("```"):
                        i += 1
                        break
                    i += 1
                blocks.append("\n".join(fence).strip())
                continue
            # markdown table block (contiguous |...| lines, including separator)
            if line.lstrip().startswith("|"):
                table = [line]
                i += 1
                while i < len(lines) and lines[i].lstrip().startswith("|"):
                    table.append(lines[i])
                    i += 1
                blocks.append("\n".join(table).strip())
                continue
            # normal paragraph: gather until blank line or special block start
            para: list[str] = []
            while i < len(lines):
                ln = lines[i]
                if not ln.strip():
                    break
                if ln.strip().startswith("```") or ln.lstrip().startswith("|"):
                    break
                para.append(ln)
                i += 1
            if para:
                blocks.append("\n".join(para).strip())
            while i < len(lines) and not lines[i].strip():
                i += 1

        # Pack blocks into chunks, preferring to keep atomic blocks intact.
        chunks: list[str] = []
        buf = ""
        def flush():
            nonlocal buf
            if buf.strip():
                chunks.append(buf.strip())
            buf = ""
        for block in blocks:
            b = block.strip()
            if not b:
                continue
            if len(b) > limit:
                flush()
                # Split oversized block by lines, keeping lines together when possible.
                blines = b.splitlines()
                cur = ""
                for bl in blines:
                    if len(bl) > limit:
                        if cur.strip():
                            chunks.append(cur.strip())
                            cur = ""
                        for j in range(0, len(bl), limit):
                            chunks.append(bl[j:j+limit])
                        continue
                    candidate = bl if not cur else cur + "\n" + bl
                    if len(candidate) <= limit:
                        cur = candidate
                    else:
                        if cur.strip():
                            chunks.append(cur.strip())
                        cur = bl
                if cur.strip():
                    chunks.append(cur.strip())
                continue
            candidate = b if not buf else buf + "\n\n" + b
            if len(candidate) <= limit:
                buf = candidate
            else:
                flush()
                buf = b
        flush()
        return chunks

    def _strip_internal_memory(self, text: str) -> str:
        t = str(text or "")
        # Remove hidden internal memory tracker blocks if model still emits them
        t = re.sub(r"<!--\s*\[INTERNAL MATCH MEMORY\][\s\S]*?-->", "", t, flags=re.IGNORECASE)
        t = re.sub(r"\n{3,}", "\n\n", t).strip()
        return t

    def _is_bad_segment_response(self, text: str | None, *, expected: str = "segment") -> bool:
        t = str(text or "").strip()
        if not t:
            return True
        low = t.lower()
        # obvious refusals/errors
        if re.search(r"\b(i cannot|i can't|cannot simulate|as an ai|unable to comply)\b", low):
            return True
        if len(t) < 180:
            return True
        # must contain at least one time marker or core match marker
        has_minute = bool(re.search(r"\b\d{1,3}(?:\+\d+)?'", t))
        has_match_marker = bool(re.search(r"(?i)\b(kick[- ]?off|half[- ]?time|full[- ]?time|goal|shot|save|corner|foul|substitution|yellow card|red card|penalty)\b", t))
        if not has_minute and not has_match_marker:
            return True
        # start segment should not jump straight to a tiny halftime-only stub
        if expected == "start":
            mins = [int(m) for m in re.findall(r"\b(\d{1,3})(?:\+\d+)?'", t)]
            early = [m for m in mins if m < 40]
            if len(t) < 500 and not early and re.search(r"\bhalf[- ]?time\b", low):
                return True
        return False

    def _make_text_events(self, text: str) -> list[dict[str, Any]]:
        evs: list[dict[str, Any]] = []
        cleaned = self._strip_internal_memory(text)
        for chunk in self._chunk_text(cleaned, 1900):
            evs.append(self._emit("llm_commentary", payload={"detail": chunk}, commentary=chunk))
        return evs

    # ---- main engine interface ----
    async def start(self) -> list[dict[str, Any]]:
        """Initialize and simulate 1' to 45' (first half)."""
        self._ensure_llm()
        self.state.status = "running"
        self.state.phase = "first_half"
        self.state.minute = 0
        self.state.extra_minute = 0

        setup_msg = self._build_match_setup_message()
        resp = await self._call_llm(setup_msg, temperature=0.7, max_tokens=4000)
        if not resp:
            # fallback: emit a basic kickoff so the match doesn't stall
            err = str(getattr(self.llm, "last_error", "") or "llm_no_response")
            detail = f"Match simulation could not start (LLM error: {err}). Please try again."
            self.state.status = "error"
            return [self._emit("error", payload={"detail": detail}, commentary=detail)]

        # Guard: reject obviously broken/too-short responses to avoid "skipping to 45'".
        if self._is_bad_segment_response(resp, expected="start"):
            logger.warning(
                "LLM start returned low-quality/too-short response match_id=%s len=%s; retrying once",
                getattr(self.state, "id", "?"), len(str(resp or "")),
            )
            retry = await self._call_llm(setup_msg, temperature=0.6, max_tokens=4000)
            if isinstance(retry, str) and not self._is_bad_segment_response(retry, expected="start"):
                resp = retry
            elif isinstance(retry, str) and len(str(retry).strip()) > len(str(resp or "").strip()):
                resp = retry

        if self._is_bad_segment_response(resp, expected="start"):
            err = str(getattr(self.llm, "last_error", "") or "llm_bad_response")
            detail = f"Match simulation could not start (LLM returned an unusable/too-short response). Please try again."
            self.state.status = "error"
            self.state.phase = "error"
            return [self._emit("error", payload={"detail": detail, "llm_error": err[:500]}, commentary=detail)]

        self._initialized = True
        self._update_state_from_text(resp)
        br, finished = self._detect_break(resp)
        evs = self._make_text_events(resp)

        if finished:
            self.state.status = "finished"
            self.state.phase = "finished"
            self.state.pending_break = None
            self._pending_finished = True
            return evs

        # Default: expect half-time break after first segment
        if not br:
            br = "halftime"
        self.state.pending_break = br
        if br == "halftime":
            self.state.status = "halftime"
            self.state.phase = "halftime"
            self.state.minute = max(self.state.minute, 45)
        else:
            self.state.status = "break"
            self.state.phase = "break"
            if br == "break_60":
                self.state.minute = max(self.state.minute, 60)
            elif br == "break_75":
                self.state.minute = max(self.state.minute, 75)
            elif br == "break_90":
                self.state.minute = max(self.state.minute, 90)
            elif br == "break_105":
                self.state.minute = max(self.state.minute, 105)
            elif br == "break_120":
                self.state.minute = max(self.state.minute, 120)
        self.state.home_break_decision_done = False
        self.state.away_break_decision_done = False
        self._pending_break = br
        self._pending_segment_events = []  # already returned
        return evs

    async def simulate_until_break_or_end(self, max_minutes: int = 200) -> StepResult:
        """Return any pending LLM segment. If none and at break, return break_reached."""
        # If we already have a pending segment (queued by resume), return it
        if self._pending_segment_events:
            evs = list(self._pending_segment_events)
            self._pending_segment_events = []
            br = self._pending_break
            fin = self._pending_finished
            self._pending_break = None
            self._pending_finished = False
            return StepResult(events=evs, break_reached=br, finished=fin)

        if self.state.status == "finished":
            return StepResult(events=[], finished=True)

        if self.state.status == "error":
            return StepResult(events=[], finished=True)

        if self.is_waiting_for_break_decisions():
            return StepResult(events=[], break_reached=self.state.pending_break)

        if self.state.status == "setup":
            # start() not called through normal flow; do it
            evs = await self.start()
            br = self.state.pending_break
            fin = self.state.status in {"finished", "error"}
            return StepResult(events=evs, break_reached=br, finished=fin)

        # If running but no pending segment, prompt LLM to continue (recovery).
        if self._empty_continue_count >= 3:
            logger.warning("LLMMatchEngine: empty continue limit reached match_id=%s", self.state.id)
            err = str(getattr(self.llm, "last_error", "") or "llm_no_response")
            detail = f"Match simulation stalled (LLM did not respond after retries: {err}). Match marked as error to avoid an infinite loop."
            self.state.status = "error"
            self.state.phase = "error"
            self.state.pending_break = None
            self._pending_break = None
            self._pending_finished = True
            self._pending_segment_events = []
            return StepResult(events=[self._emit("error", payload={"detail": detail, "llm_error": err[:500]}, commentary=detail)], finished=True)
        self._empty_continue_count += 1
        try:
            self._ensure_llm()
            st = self.state
            cont_msg = (
                f"Continue the match simulation from minute {st.minute} (phase: {st.phase}, score: {st.home.team.name} {st.home.score}-{st.away.score} {st.away.team.name}). "
                "Do not repeat previous events. Produce the next 4-6 key events and stop at the next scheduled break or full time with the required break/full-time outputs."
            )
            resp = await self._call_llm(cont_msg, temperature=0.7, max_tokens=3000)
            if not resp:
                err = str(getattr(self.llm, "last_error", "") or "llm_no_response")
                if self._empty_continue_count >= 3:
                    detail = f"Match simulation stalled (LLM did not respond: {err}). Match marked as error to avoid an infinite loop."
                    self.state.status = "error"
                    self.state.phase = "error"
                    self.state.pending_break = None
                    self._pending_break = None
                    self._pending_finished = True
                    self._pending_segment_events = []
                    return StepResult(events=[self._emit("error", payload={"detail": detail, "llm_error": err[:500]}, commentary=detail)], finished=True)
                logger.warning("LLMMatchEngine continue recovery got no response match_id=%s attempt=%s err=%s", self.state.id, self._empty_continue_count, err[:300])
                return StepResult(events=[], break_reached=self.state.pending_break, finished=False)
            self._update_state_from_text(resp)
            br, finished = self._detect_break(resp)
            evs = self._make_text_events(resp)
            self._empty_continue_count = 0
            if finished:
                self.state.status = "finished"
                self.state.phase = "finished"
                self.state.pending_break = None
                self._pending_break = None
                self._pending_finished = True
                self._pending_segment_events = []
                return StepResult(events=evs, finished=True)
            if not br:
                br = self._infer_next_break_from_state()
            if br:
                self.state.pending_break = br
                self.state.home_break_decision_done = False
                self.state.away_break_decision_done = False
                if br == "halftime":
                    self.state.status = "halftime"
                    self.state.phase = "halftime"
                    self.state.minute = max(self.state.minute, 45)
                else:
                    self.state.status = "break"
                    self.state.phase = "break"
                    bmins = {"break_60": 60, "break_75": 75, "break_90": 90, "break_105": 105, "break_120": 120}
                    if br in bmins:
                        self.state.minute = max(self.state.minute, bmins[br])
                self._pending_break = br
                self._pending_finished = False
                self._pending_segment_events = []
                return StepResult(events=evs, break_reached=br, finished=False)
            return StepResult(events=evs, break_reached=None, finished=False)
        except Exception:
            logger.exception("LLMMatchEngine continue recovery failed match_id=%s", getattr(self.state, "id", None))
            return StepResult(events=[], break_reached=self.state.pending_break, finished=(self.state.status == "finished"))

    async def resume_after_break(self) -> list[dict[str, Any]]:
        """Send break decisions to LLM and get next segment."""
        br = self.state.pending_break
        if not br:
            return []
        self._ensure_llm()

        # Build message with manager decisions
        msg = self._build_resume_message(br)

        # Retry LLM a few times. Timeouts / transient provider issues are common around breaks.
        resp: str | None = None
        max_attempts = 3
        for attempt in range(1, max_attempts + 1):
            resp = await self._call_llm(msg, temperature=0.7, max_tokens=4000)
            if isinstance(resp, str) and resp.strip() and not self._is_bad_segment_response(resp, expected="segment"):
                break
            err = str(getattr(self.llm, "last_error", "") or "llm_no_response")
            quality = "bad_response" if (isinstance(resp, str) and resp.strip()) else "empty_response"
            logger.warning(
                "LLM resume_after_break %s match_id=%s break=%s attempt=%s/%s err=%s len=%s",
                quality, getattr(self.state, "id", "?"), br, attempt, max_attempts, err[:300], len(str(resp or "")),
            )
            if attempt < max_attempts:
                # Small backoff before retrying the same break resume.
                await asyncio.sleep(1.5 * attempt)

        if not resp or self._is_bad_segment_response(resp, expected="segment"):
            self._resume_fail_count = int(getattr(self, "_resume_fail_count", 0) or 0) + 1
            err = str(getattr(self.llm, "last_error", "") or "llm_no_response")
            detail = (
                f"Match simulation could not continue after {br} (LLM error: {err}). "
                "The LLM provider did not return a usable response after retries. "
                "Match marked as stalled/error to avoid an infinite retry loop. Please retry /play or start the match again."
            )
            # Mark terminal to prevent infinite break-resume loops in the match flow.
            self.state.pending_break = None
            self.state.home_break_decision_done = True
            self.state.away_break_decision_done = True
            self.state.status = "error"
            self.state.phase = "error"
            self._pending_break = None
            self._pending_finished = True
            self._pending_segment_events = []
            return [self._emit("error", payload={"detail": detail, "break": br, "llm_error": err[:500]}, commentary=detail)]

        self._resume_fail_count = 0

        # Clear break flags
        self.state.pending_break = None
        self.state.home_break_decision_done = False
        self.state.away_break_decision_done = False
        self.state.status = "running"

        # Update phase/minute based on which break we resumed from
        self._apply_resume_phase(br)

        self._update_state_from_text(resp)
        next_br, finished = self._detect_break(resp)
        evs = self._make_text_events(resp)

        # Guard: never regress to the same or an earlier break.
        order = ["halftime", "break_60", "break_75", "break_90", "break_105", "break_120", "pre_penalties"]
        try:
            cur_idx = order.index(br) if br in order else -1
        except Exception:
            cur_idx = -1
        if next_br and next_br in order:
            if cur_idx >= 0 and order.index(next_br) <= cur_idx:
                next_br = None
        # Also guard against "finished" being detected when we only resumed from halftime/break_60/75 in regular time
        # unless the text clearly indicates final whistle/end of match (medical report / full-time block).
        if finished and br in {"halftime", "break_60", "break_75"}:
            has_final_marker = bool(re.search(r"(?im)\b(full[- ]?time|end of (the )?match|match ends?)\b", resp)) and bool(re.search(r"(?im)\b(medical report|official man of the match|match stat sheet)\b", resp))
            if not has_final_marker:
                # LLM may have emitted a premature FT marker; keep flow going.
                finished = False

        if finished:
            self.state.status = "finished"
            self.state.phase = "finished"
            self.state.pending_break = None
            self._pending_break = None
            self._pending_finished = True
            # store as pending segment so simulate_until_break_or_end returns them cleanly?
            # but we return evs now and also continue_after_break in MatchService appends and then simulates.
            # Better return evs directly and set no pending segment.
            self._pending_segment_events = []
            return evs

        if not next_br:
            # Infer next break from progression
            next_br = self._infer_next_break(br)

        # Final sanity: never return to same/earlier break.
        if next_br and next_br in order and cur_idx >= 0 and order.index(next_br) <= cur_idx:
            next_br = self._infer_next_break(br)

        if next_br:
            self.state.pending_break = next_br
            self.state.home_break_decision_done = False
            self.state.away_break_decision_done = False
            if next_br == "halftime":
                self.state.status = "halftime"
                self.state.phase = "halftime"
            else:
                self.state.status = "break"
                self.state.phase = "break"
            self._pending_break = next_br
            self._pending_finished = False
        else:
            # No next break inferred. If we just resumed from halftime/60/75, prefer moving to next break
            # rather than ending the match abruptly on ambiguous output.
            if br in {"halftime", "break_60"}:
                forced = self._infer_next_break(br)
                if forced:
                    self.state.pending_break = forced
                    self.state.home_break_decision_done = False
                    self.state.away_break_decision_done = False
                    self.state.status = "break"
                    self.state.phase = "break"
                    self._pending_break = forced
                    self._pending_finished = False
                    self._pending_segment_events = []
                    return evs
            self.state.status = "finished"
            self.state.phase = "finished"
            self._pending_finished = True

        self._pending_segment_events = []
        return evs

    def _apply_resume_phase(self, br: str):
        if br == "halftime":
            self.state.minute = max(self.state.minute, 45)
            self.state.phase = "second_half"
        elif br == "break_60":
            self.state.minute = max(self.state.minute, 60)
            self.state.phase = "second_half"
        elif br == "break_75":
            self.state.minute = max(self.state.minute, 75)
            self.state.phase = "second_half"
        elif br == "break_90":
            self.state.minute = max(self.state.minute, 90)
            self.state.phase = "extra_time_1"
        elif br == "break_105":
            self.state.minute = max(self.state.minute, 105)
            self.state.phase = "extra_time_2"
        elif br == "break_120":
            self.state.minute = max(self.state.minute, 120)
            self.state.phase = "penalties"
        elif br == "pre_penalties":
            self.state.phase = "penalties"

    def _infer_next_break(self, current_br: str) -> str | None:
        order = ["halftime", "break_60", "break_75", "break_90", "break_105", "break_120", "pre_penalties"]
        if current_br not in order:
            return None
        # After 75' in regular time, next could be 90' (end of regular time) or full time - prompt says 90 is a break if extra time
        # We'll let LLM decide; default to nothing (finished) after 75 unless LLM signals otherwise
        idx = order.index(current_br)
        # Regular time flow: halftime -> 60 -> 75 -> (full time or 90 if extra time)
        if current_br == "break_75":
            return None  # usually full time; LLM will indicate if extra time
        if idx + 1 < len(order):
            return order[idx + 1]
        return None

    def _infer_next_break_from_state(self) -> str | None:
        m = int(getattr(self.state, "minute", 0) or 0)
        phase = str(getattr(self.state, "phase", "") or "")
        if phase in ("finished",):
            return None
        if phase in ("pre_kickoff", "first_half") or m < 45:
            return "halftime"
        if m < 60:
            return "break_60"
        if m < 75:
            return "break_75"
        if phase in ("extra_time_1",) or (90 <= m < 105):
            return "break_105"
        if phase in ("extra_time_2",) or (105 <= m < 120):
            return "break_120"
        return None

    def _build_resume_message(self, br: str) -> str:
        st = self.state
        sub = st.submission or {}
        home_name = st.home.team.name
        away_name = st.away.team.name
        mode = str(getattr(st, "mode", "") or "bot_vs_bot")
        mode_label = self._mode_label()
        competition = str(sub.get("competition") or sub.get("match_type") or st.competition_type or "Match").strip()
        season_name = str(sub.get("season_name") or "").strip()
        matchday = st.matchday if st.matchday is not None else sub.get("matchday")
        fixture_id = st.fixture_id if st.fixture_id is not None else sub.get("fixture_id")

        header = [
            f"Match: {home_name} vs {away_name}",
            f"Mode: {mode_label} ({mode})",
            f"Competition: {competition}",
        ]
        if season_name:
            header.append(f"Season: {season_name}")
        if matchday is not None and str(matchday).strip() != "":
            header.append(f"Matchday: {matchday}")
        if fixture_id is not None and str(fixture_id).strip() != "":
            header.append(f"Fixture ID: {fixture_id}")
        header.append(f"Current score: {st.home.score}-{st.away.score}")
        header.append(f"Break: {br}")

        parts = ["\n".join(header)]
        parts.append("")
        parts.append("Break decisions / instructions are below. Apply any listed substitutions or tactical changes from this point onward. AI/bot-managed sides make realistic substitutions and tactical changes based on match state (score, fatigue, ratings, cards/injuries, momentum); when decisions are listed, apply them exactly. If no changes are listed for a human-managed side, keep that side unchanged.")

        # Collect break decisions recorded in submission/state
        for side in ("home", "away"):
            team = st.team(side)
            tname = team.team.name
            sub_key = f"{side}_break_actions_{br}"
            actions = sub.get(sub_key) or {}
            raw_subs = str(sub.get(f"{side}_break_subs_text_{br}") or actions.get("raw_subs_text") or "").strip()
            raw_tactics = str(sub.get(f"{side}_break_tactics_text_{br}") or actions.get("raw_tactics_text") or "").strip()
            parts.append(f"\nDecisions for {tname} ({side}):")
            if actions or raw_subs or raw_tactics:
                subs_list = actions.get("substitutions") or []
                tu = actions.get("tactics_updates") or {}
                summ = actions.get("summary")
                for s_item in subs_list:
                    parts.append(f"- Substitution: {s_item.get('off_name','?')} OFF, {s_item.get('on_name','?')} ON" + (f" ({s_item.get('reason')})" if s_item.get('reason') else ""))
                if raw_subs:
                    parts.append("- Manager substitution request (free text, apply exactly as intended):")
                    parts.append(raw_subs[:1500])
                if tu:
                    parts.append(f"- Tactical updates: {json.dumps(tu, ensure_ascii=False)}")
                if raw_tactics:
                    parts.append("- Manager tactical instructions (free text, apply exactly as intended):")
                    parts.append(raw_tactics[:1500])
                if summ and not raw_tactics:
                    parts.append(f"- Manager note: {summ}")
                if not subs_list and not tu and not summ and not raw_subs and not raw_tactics:
                    parts.append("- No changes. Keep current tactics and lineup.")
            else:
                parts.append("- No changes. Keep current tactics and lineup.")

        # Touchline interactions (queued during break, resolved before resume)
        try:
            pending_touch = sub.get("_pending_touchline_actions") or []
            resolved_touch = sub.get("_resolved_touchline_actions") or []
            touch_items = []
            if isinstance(pending_touch, list):
                for r in pending_touch[-10:]:
                    if isinstance(r, dict):
                        touch_items.append(r)
            if isinstance(resolved_touch, list):
                # include recent resolved ones (likely for this break)
                for r in resolved_touch[-10:]:
                    if isinstance(r, dict):
                        touch_items.append(r)
            # de-dupe by interaction_id
            seen_ids = set()
            uniq = []
            for r in touch_items:
                rid = r.get("interaction_id")
                if rid in seen_ids:
                    continue
                if rid is not None:
                    seen_ids.add(rid)
                uniq.append(r)
            if uniq:
                parts.append("\nTouchline interactions (manager actions during break; effects already applied fairly by match engine):")
                for r in uniq[-8:]:
                    side = r.get("side")
                    team_nm = home_name if side == "home" else (away_name if side == "away" else "Team")
                    mgr = r.get("manager_name") or "Manager"
                    action_label = r.get("action_label") or r.get("action_key") or "touchline action"
                    target = r.get("target_player_name")
                    intensity = r.get("intensity")
                    incident = r.get("incident_ref")
                    eff = r.get("effects") if isinstance(r.get("effects"), dict) else {}
                    line = f"- {team_nm} manager ({mgr}): {action_label}"
                    if target:
                        line += f" | target: {target}"
                    if intensity:
                        line += f" | intensity: {intensity}"
                    if incident:
                        line += f" | incident: {incident}"
                    parts.append(line)
                    # include compact effect summary (backend-applied)
                    applied = eff.get("applied") if isinstance(eff, dict) else None
                    if isinstance(applied, list) and applied:
                        eff_bits = []
                        for a in applied[:4]:
                            if not isinstance(a, dict):
                                continue
                            t = a.get("type")
                            if t == "player_confidence":
                                eff_bits.append(f"player_confidence({a.get('player_name','player')} {a.get('delta','')})")
                            elif t == "tactical_nudge":
                                eff_bits.append(f"tactical_nudge({json.dumps(a.get('updates',{}), ensure_ascii=False)[:180]})")
                            elif t == "manager_card":
                                eff_bits.append(f"manager_card({a.get('card')})")
                            elif t == "reputation":
                                eff_bits.append("reputation(+1)")
                        if eff_bits:
                            parts.append("  backend_effects: " + "; ".join(eff_bits))
                parts.append("Reflect these touchline actions naturally in commentary/context. Do not invent extra incidents, goals, cards, or subs. Respect the backend-applied effects and keep outcomes fair/realistic.")
        except Exception:
            pass

        parts.append("\nContinue the simulation from the next phase according to the system prompt. Stop at the next scheduled break or full time as instructed.")
        return "\n".join(parts)

    # ---- substitutions / tactics (bot-side, applied to state for consistency) ----
    def apply_substitution(self, side: Side, off_id: int, on_id: int, reason: str | None = None) -> dict[str, Any]:
        team = self.state.team(side)
        off = self.state.player_states.get(self.state.player_key(side, off_id))
        on = self.state.player_states.get(self.state.player_key(side, on_id))
        if not off or not on:
            raise ValueError("Substitution failed: player not found")
        if not off.on_pitch:
            raise ValueError(f"{off.name} is not on the pitch")
        if on.on_pitch:
            raise ValueError(f"{on.name} is already on the pitch")
        if off.red_card or on.red_card or on.injured:
            raise ValueError("Substitution failed: unavailable player")
        if team.substitutions_made >= 5:
            raise ValueError("Substitution limit reached (5)")

        off.on_pitch = False
        off.substituted_out_minute = self.state.minute
        on.on_pitch = True
        on.substituted_in_minute = self.state.minute
        on.stamina = max(on.stamina, 92.0)
        on.slot = off.slot
        if off.is_goalkeeper:
            on.is_goalkeeper = True
            on.position = "GK"
        else:
            on.is_goalkeeper = False
        if off.is_captain:
            off.is_captain = False
            # pick new captain
            candidates = [p for p in self.on_pitch(side) if p.player_api_id != on.player_api_id]
            candidates.sort(key=lambda p: (p.is_starter, p.rating), reverse=True)
            if candidates:
                candidates[0].is_captain = True
                team.lineup.captain_player_id = candidates[0].player_api_id
        for i, e in enumerate(team.lineup.starters):
            if e.player_api_id == off_id:
                team.lineup.starters[i] = type(e)(on_id, on.name, on.position, off.slot)
                break
        team.lineup.bench = [b for b in team.lineup.bench if b.player_api_id != on_id]
        team.substitutions_made += 1
        rec = {"minute": self.state.minute, "off_player_id": off_id, "off_name": off.name, "on_player_id": on_id, "on_name": on.name, "reason": reason}
        team.substitution_events.append(rec)

        # record for LLM resume message
        br = self.state.pending_break or "current"
        key = f"{side}_break_actions_{br}"
        actions = self.state.submission.setdefault(key, {"substitutions": [], "tactics_updates": {}, "summary": None})
        actions.setdefault("substitutions", []).append(rec)

        return self._emit(E.SUBSTITUTION, side, on_id, {"off_name": off.name, "on_name": on.name, "reason": reason, **rec})

    def apply_tactical_change(self, side: Side, updates: dict[str, Any], summary: str | None = None) -> dict[str, Any]:
        team = self.state.team(side)
        try:
            from services.tactics_service import normalize_tactics, sanitize_tactics_summary
            updates = normalize_tactics(updates or {})
            summary = sanitize_tactics_summary(summary)
        except Exception:
            updates = {}
            summary = None

        def merge(b, d):
            o = json.loads(json.dumps(b))
            for k, v in (d or {}).items():
                if isinstance(v, dict) and isinstance(o.get(k), dict):
                    o[k] = merge(o[k], v)
                else:
                    o[k] = v
            return o

        team.tactics = merge(team.tactics or default_tactics(), updates or {})
        team.tactical_changes.append({"minute": self.state.minute, "summary": summary or "tactical adjustment", "updates": updates})

        br = self.state.pending_break or "current"
        key = f"{side}_break_actions_{br}"
        actions = self.state.submission.setdefault(key, {"substitutions": [], "tactics_updates": {}, "summary": None})
        existing = actions.get("tactics_updates") or {}
        actions["tactics_updates"] = merge(existing, updates or {})
        if summary:
            actions["summary"] = summary

        public_detail = f"{team.team.name} make a tactical adjustment as play resumes."
        return self._emit(
            E.TACTICAL_CHANGE, side,
            payload={"summary": summary or "tactical adjustment", "detail": public_detail},
            commentary=public_detail,
            public_payload={"summary": "tactical adjustment", "detail": public_detail},
        )
