from __future__ import annotations

import json
import logging
import random
import time
from dataclasses import dataclass
from typing import Any

from db.database import Database, utc_now_iso

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TouchlineAction:
    key: str
    category: str
    label: str
    description: str
    target: str = "none"  # none|own_player|opposition_player|incident
    requires_goal: bool = False
    requires_ref_incident: bool = False
    effect_kind: str = "cosmetic"  # cosmetic|morale|confidence|tactical|reputation
    cooldown_s: int = 180
    intensity_options: tuple[str, ...] = ()


CATEGORIES: dict[str, str] = {
    "motivation": "Motivation & Encouragement",
    "criticism": "Criticism & Frustration",
    "referee": "Referee Interactions",
    "opposition": "Opposition Interactions",
    "celebration": "Celebrations & Reactions",
    "tactical": "Team Talks & Tactical Communication",
}

ACTIONS: list[TouchlineAction] = [
    # A. Motivation and encouragement
    TouchlineAction("motivate_team", "motivation", "Encourage the entire team", "Give the whole team a lift from the touchline.", effect_kind="morale", cooldown_s=210),
    TouchlineAction("motivate_captain", "motivation", "Motivate the captain", "Single out the captain for encouragement and leadership.", target="own_player", effect_kind="morale", cooldown_s=180),
    TouchlineAction("encourage_goalkeeper", "motivation", "Encourage the goalkeeper", "Calm and encourage your goalkeeper.", target="own_player", effect_kind="confidence", cooldown_s=180),
    TouchlineAction("encourage_striker", "motivation", "Encourage the striker", "Urge your striker to keep attacking.", target="own_player", effect_kind="confidence", cooldown_s=180),
    TouchlineAction("encourage_struggling_player", "motivation", "Encourage a struggling player", "Back a player who is having a difficult spell.", target="own_player", effect_kind="morale", cooldown_s=180),
    TouchlineAction("praise_midfielder", "motivation", "Praise a midfielder", "Praise a midfielder's work in the engine room.", target="own_player", effect_kind="morale", cooldown_s=180),
    TouchlineAction("demand_more_energy", "motivation", "Demand more energy", "Demand higher energy and intensity from the team.", effect_kind="morale", cooldown_s=180),
    TouchlineAction("encourage_defence", "motivation", "Encourage the defence", "Boost the defensive unit's confidence.", effect_kind="morale", cooldown_s=180),
    TouchlineAction("encourage_attackers", "motivation", "Encourage the attackers", "Encourage the attackers to keep making runs.", effect_kind="morale", cooldown_s=180),
    TouchlineAction("motivate_substitutes", "motivation", "Motivate the substitutes", "Get the bench ready and engaged.", effect_kind="morale", cooldown_s=240),
    TouchlineAction("demand_concentration", "motivation", "Demand greater concentration", "Tell the team to stay focused.", effect_kind="morale", cooldown_s=180),
    TouchlineAction("encourage_after_mistake", "motivation", "Encourage a player after a mistake", "Support a player after an error.", target="own_player", effect_kind="confidence", cooldown_s=180),

    # B. Criticism and frustration
    TouchlineAction("criticize_passing", "criticism", "Show frustration with the team’s passing", "Show frustration at sloppy passing.", effect_kind="morale", cooldown_s=210, intensity_options=("controlled","firm","heated")),
    TouchlineAction("criticize_defensive_positioning", "criticism", "Criticise defensive positioning", "Call out poor defensive shape.", effect_kind="tactical", cooldown_s=210, intensity_options=("controlled","firm","heated")),
    TouchlineAction("demand_better_pressing", "criticism", "Demand better pressing", "Demand stronger pressing from the team.", effect_kind="tactical", cooldown_s=180),
    TouchlineAction("frustration_missed_chance", "criticism", "Express frustration with a missed chance", "React to a missed opportunity.", effect_kind="cosmetic", cooldown_s=150),
    TouchlineAction("criticize_decision_making", "criticism", "Criticise poor decision-making", "Challenge poor choices on the ball.", target="own_player", effect_kind="morale", cooldown_s=180, intensity_options=("controlled","firm")),
    TouchlineAction("demand_more_discipline", "criticism", "Demand more discipline", "Tell the team to keep discipline.", effect_kind="morale", cooldown_s=210),
    TouchlineAction("challenge_work_rate", "criticism", "Challenge a player’s work rate", "Demand more effort from a player.", target="own_player", effect_kind="morale", cooldown_s=180, intensity_options=("controlled","firm","heated")),
    TouchlineAction("frustration_losing_possession", "criticism", "Show frustration with losing possession", "React to careless turnovers.", effect_kind="cosmetic", cooldown_s=150),
    TouchlineAction("demand_faster_movement", "criticism", "Demand faster movement", "Demand quicker movement and passing tempo.", effect_kind="tactical", cooldown_s=180),
    TouchlineAction("criticize_lack_of_intensity", "criticism", "Criticise the team’s lack of intensity", "Call out low intensity.", effect_kind="morale", cooldown_s=210, intensity_options=("controlled","firm","heated")),

    # C. Referee interactions
    TouchlineAction("question_decision_politely", "referee", "Politely question a decision", "Politely ask for an explanation on a decision.", requires_ref_incident=True, effect_kind="cosmetic", cooldown_s=240, intensity_options=("calm","firm")),
    TouchlineAction("protest_foul_decision", "referee", "Protest a foul decision", "Protest a foul call from the technical area.", requires_ref_incident=True, effect_kind="cosmetic", cooldown_s=240, intensity_options=("firm","heated")),
    TouchlineAction("question_yellow_card", "referee", "Question a yellow card", "Question why a yellow card was shown.", requires_ref_incident=True, effect_kind="cosmetic", cooldown_s=300, intensity_options=("calm","firm","heated")),
    TouchlineAction("question_red_card", "referee", "Question a red card", "Question a red card decision.", requires_ref_incident=True, effect_kind="cosmetic", cooldown_s=360, intensity_options=("firm","heated")),
    TouchlineAction("appeal_for_penalty", "referee", "Appeal for a penalty", "Appeal strongly for a penalty.", requires_ref_incident=True, effect_kind="cosmetic", cooldown_s=240, intensity_options=("firm","heated")),
    TouchlineAction("question_offside", "referee", "Question an offside decision", "Question an offside call.", requires_ref_incident=True, effect_kind="cosmetic", cooldown_s=240, intensity_options=("calm","firm")),
    TouchlineAction("ask_fourth_official", "referee", "Ask the fourth official for clarification", "Ask the fourth official to clarify a decision.", requires_ref_incident=True, effect_kind="cosmetic", cooldown_s=180, intensity_options=("calm","firm")),
    TouchlineAction("frustration_inconsistent_decisions", "referee", "Show frustration at inconsistent decisions", "Show frustration at inconsistency.", requires_ref_incident=True, effect_kind="cosmetic", cooldown_s=240, intensity_options=("firm","heated")),
    TouchlineAction("remind_time_wasting", "referee", "Remind the referee about time-wasting", "Ask the officials to watch for time-wasting.", requires_ref_incident=True, effect_kind="cosmetic", cooldown_s=240),
    TouchlineAction("calmly_approach_fourth_official", "referee", "Calmly approach the fourth official", "Calmly discuss a decision with the fourth official.", requires_ref_incident=True, effect_kind="cosmetic", cooldown_s=180, intensity_options=("calm",)),

    # D. Opposition interactions
    TouchlineAction("pressure_opposition_bench", "opposition", "Apply verbal pressure towards the opposition bench", "Apply sporting verbal pressure toward the opposition bench.", effect_kind="cosmetic", cooldown_s=300, intensity_options=("controlled","firm")),
    TouchlineAction("react_opposition_behaviour", "opposition", "React to an opposition player’s behaviour", "React to an opposition player's conduct.", target="opposition_player", effect_kind="cosmetic", cooldown_s=240),
    TouchlineAction("question_opposition_time_wasting", "opposition", "Question the opposition’s time-wasting", "Call out perceived time-wasting.", effect_kind="cosmetic", cooldown_s=240),
    TouchlineAction("challenge_gamesmanship", "opposition", "Challenge the opposition’s gamesmanship", "Challenge gamesmanship in a sporting way.", effect_kind="cosmetic", cooldown_s=240),
    TouchlineAction("respond_to_celebration", "opposition", "Respond to opposition celebrations", "Respond to opposition celebrations.", effect_kind="cosmetic", cooldown_s=240),
    TouchlineAction("frustration_provocations", "opposition", "Show frustration at opposition provocations", "Show frustration at provocations.", effect_kind="cosmetic", cooldown_s=240),
    TouchlineAction("acknowledge_good_opposition", "opposition", "Acknowledge a good opposition performance", "Show respect for the opposition performance.", target="opposition_player", effect_kind="reputation", cooldown_s=300),
    TouchlineAction("react_opposition_sub", "opposition", "React to an opposition substitution", "React to an opposition substitution.", effect_kind="cosmetic", cooldown_s=180),
    TouchlineAction("challenge_physical_approach", "opposition", "Challenge the opposition’s physical approach", "Question a physical approach from the opposition.", effect_kind="cosmetic", cooldown_s=240),
    TouchlineAction("observe_opposition_manager", "opposition", "Observe and react to the opposition manager", "React to the opposition manager's touchline behavior.", effect_kind="cosmetic", cooldown_s=240),

    # E. Celebrations and reactions
    TouchlineAction("celebrate_goal", "celebration", "Celebrate a goal", "Celebrate a goal on the touchline.", requires_goal=True, effect_kind="morale", cooldown_s=120),
    TouchlineAction("celebrate_late_equaliser", "celebration", "Celebrate a late equaliser", "Celebrate a late equaliser.", requires_goal=True, effect_kind="morale", cooldown_s=180),
    TouchlineAction("celebrate_taking_lead", "celebration", "Celebrate taking the lead", "Celebrate taking the lead.", requires_goal=True, effect_kind="morale", cooldown_s=180),
    TouchlineAction("celebrate_comeback", "celebration", "Celebrate a comeback", "Celebrate a comeback moment.", requires_goal=True, effect_kind="morale", cooldown_s=180),
    TouchlineAction("celebrate_big_defensive_play", "celebration", "Celebrate a big defensive intervention", "Celebrate a key defensive action.", effect_kind="morale", cooldown_s=180),
    TouchlineAction("applaud_big_save", "celebration", "Applaud a great save", "Applaud a big save by your goalkeeper.", target="own_player", effect_kind="confidence", cooldown_s=150),
    TouchlineAction("applaud_performance", "celebration", "Applaud a player’s performance", "Applaud an individual performance.", target="own_player", effect_kind="morale", cooldown_s=150),
    TouchlineAction("celebrate_halftime_survival", "celebration", "Celebrate reaching half-time in a difficult match", "Celebrate getting to half-time in a tough match.", effect_kind="morale", cooldown_s=600),
    TouchlineAction("react_last_minute_winner", "celebration", "React to a last-minute winner", "React to a late winner.", requires_goal=True, effect_kind="morale", cooldown_s=240),
    TouchlineAction("celebrate_with_staff", "celebration", "Celebrate with the coaching staff", "Celebrate with your staff on the touchline.", requires_goal=True, effect_kind="morale", cooldown_s=180),

    # F. Team talks and tactical communication
    TouchlineAction("demand_higher_line", "tactical", "Demand a higher defensive line", "Instruct the team to push the defensive line up.", effect_kind="tactical", cooldown_s=240),
    TouchlineAction("tell_stay_compact", "tactical", "Tell the team to stay compact", "Tell the team to keep compact shape.", effect_kind="tactical", cooldown_s=240),
    TouchlineAction("demand_more_attacking_intent", "tactical", "Demand more attacking intent", "Push the team to attack with more intent.", effect_kind="tactical", cooldown_s=240),
    TouchlineAction("tell_control_possession", "tactical", "Tell the team to control possession", "Ask the team to control the ball.", effect_kind="tactical", cooldown_s=240),
    TouchlineAction("demand_quicker_counters", "tactical", "Demand quicker counterattacks", "Ask for faster transitions on the break.", effect_kind="tactical", cooldown_s=240),
    TouchlineAction("tell_stay_calm", "tactical", "Tell the team to stay calm", "Calm the team down.", effect_kind="morale", cooldown_s=180),
    TouchlineAction("demand_more_width", "tactical", "Demand more width", "Ask the team to use the width.", effect_kind="tactical", cooldown_s=240),
    TouchlineAction("instruct_protect_lead", "tactical", "Instruct the team to protect the lead", "Tell the team to protect the lead.", effect_kind="tactical", cooldown_s=240),
    TouchlineAction("demand_more_urgency", "tactical", "Demand more urgency when losing", "Demand urgency and tempo.", effect_kind="tactical", cooldown_s=240),
    TouchlineAction("short_motivational_speech", "tactical", "Give the team a short motivational speech", "Deliver a short motivational team talk.", effect_kind="morale", cooldown_s=300),
]

ACTION_BY_KEY: dict[str, TouchlineAction] = {a.key: a for a in ACTIONS}


def actions_for_category(category: str) -> list[TouchlineAction]:
    return [a for a in ACTIONS if a.category == category]


class TouchlineService:
    def __init__(self, db: Database, llm_service=None):
        self.db = db
        self.llm = llm_service
        # in-memory cooldown map: (match_id, manager_user_id, action_key) -> ts
        self._cooldowns: dict[tuple[str, int, str], float] = {}
        # per-manager category cooldown: (match_id, manager_user_id, category) -> ts
        self._category_cooldowns: dict[tuple[str, int, str], float] = {}
        # duplicate-click guard
        self._inflight: set[tuple[str, int, str, str]] = set()

    # ---------- DB ----------
    async def ensure_schema(self) -> None:
        # schema is created in db.init_schema(); this is a no-op safety hook
        return None

    async def log_interaction(self, row: dict[str, Any]) -> int:
        cur = await self.db.execute(
            """INSERT INTO touchline_interactions(
                match_id, season_id, guild_id, channel_id, manager_user_id, team_api_id, team_name, side,
                category, action_key, action_label, target_type, target_player_api_id, target_player_name,
                target_team_api_id, target_team_name, incident_ref, intensity, minute, score_home, score_away,
                commentary, effects_json, status, error, created_at, updated_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                str(row.get("match_id") or ""),
                row.get("season_id"),
                row.get("guild_id"),
                row.get("channel_id"),
                row.get("manager_user_id"),
                row.get("team_api_id"),
                row.get("team_name"),
                row.get("side"),
                str(row.get("category") or ""),
                str(row.get("action_key") or ""),
                str(row.get("action_label") or ""),
                row.get("target_type"),
                row.get("target_player_api_id"),
                row.get("target_player_name"),
                row.get("target_team_api_id"),
                row.get("target_team_name"),
                row.get("incident_ref"),
                row.get("intensity"),
                int(row.get("minute") or 0),
                int(row.get("score_home") or 0),
                int(row.get("score_away") or 0),
                row.get("commentary"),
                json.dumps(row.get("effects") or {}, ensure_ascii=False),
                str(row.get("status") or "pending"),
                row.get("error"),
                row.get("created_at") or utc_now_iso(),
                row.get("updated_at") or utc_now_iso(),
            ),
        )
        return int(cur.lastrowid)

    async def update_interaction(self, interaction_id: int, *, status: str, commentary: str | None = None, effects: dict[str, Any] | None = None, error: str | None = None) -> None:
        await self.db.execute(
            "UPDATE touchline_interactions SET status=?, commentary=?, effects_json=?, error=?, updated_at=? WHERE id=?",
            (status, commentary, json.dumps(effects or {}, ensure_ascii=False), error, utc_now_iso(), int(interaction_id)),
        )

    async def list_recent(self, match_id: str, *, limit: int = 10) -> list[dict[str, Any]]:
        rows = await self.db.fetchall(
            "SELECT * FROM touchline_interactions WHERE match_id=? ORDER BY id DESC LIMIT ?",
            (str(match_id), int(limit)),
        )
        return [dict(r) for r in rows]

    # ---------- eligibility / cooldown ----------
    def _cooldown_key(self, match_id: str, manager_user_id: int, action_key: str) -> tuple[str, int, str]:
        return (str(match_id), int(manager_user_id), str(action_key))

    def _category_cd_key(self, match_id: str, manager_user_id: int, category: str) -> tuple[str, int, str]:
        return (str(match_id), int(manager_user_id), str(category))

    def check_cooldown(self, match_id: str, manager_user_id: int, action: TouchlineAction) -> tuple[bool, int]:
        now = time.time()
        k = self._cooldown_key(match_id, manager_user_id, action.key)
        until = self._cooldowns.get(k, 0.0)
        if now < until:
            return False, int(until - now)
        cat_k = self._category_cd_key(match_id, manager_user_id, action.category)
        cat_until = self._category_cooldowns.get(cat_k, 0.0)
        if now < cat_until:
            return False, int(cat_until - now)
        return True, 0

    def mark_cooldown(self, match_id: str, manager_user_id: int, action: TouchlineAction) -> None:
        now = time.time()
        self._cooldowns[self._cooldown_key(match_id, manager_user_id, action.key)] = now + max(30, int(action.cooldown_s))
        # small category cooldown to prevent spam
        self._category_cooldowns[self._category_cd_key(match_id, manager_user_id, action.category)] = now + 20

    def begin_inflight(self, match_id: str, manager_user_id: int, action_key: str, target_key: str = "") -> bool:
        k = (str(match_id), int(manager_user_id), str(action_key), str(target_key))
        if k in self._inflight:
            return False
        self._inflight.add(k)
        return True

    def end_inflight(self, match_id: str, manager_user_id: int, action_key: str, target_key: str = "") -> None:
        self._inflight.discard((str(match_id), int(manager_user_id), str(action_key), str(target_key)))

    def _recent_team_goals(self, session) -> list[dict[str, Any]]:
        # inspect recent in-memory events for goals
        out = []
        try:
            events = list(getattr(session.state, "events", []) or [])
        except Exception:
            events = []
        for ev in events[-60:]:
            et = str((ev or {}).get("event_type") or "")
            if et not in {"goal", "penalty_scored", "own_goal"}:
                continue
            out.append(ev)
        return out

    def _recent_incidents(self, session) -> list[dict[str, Any]]:
        incidents = []
        try:
            events = list(getattr(session.state, "events", []) or [])
        except Exception:
            events = []
        for ev in events[-80:]:
            et = str((ev or {}).get("event_type") or "")
            if et in {"foul", "yellow_card", "red_card", "penalty_awarded", "penalty_missed", "penalty_scored", "offside", "var_review", "injury"}:
                incidents.append({
                    "type": et,
                    "minute": ev.get("minute"),
                    "team_side": ev.get("team_side"),
                    "player_name": (ev.get("payload") or {}).get("player_name") or (ev.get("payload") or {}).get("name"),
                    "detail": (ev.get("payload") or {}).get("detail") or (ev.get("payload") or {}).get("reason") or et,
                })
        # also scan commentary text for LLM matches (heuristic)
        if not incidents:
            try:
                for ev in events[-60:]:
                    txt = str((ev or {}).get("commentary") or "")
                    low = txt.lower()
                    for label, needle in [("penalty", "penalty"), ("offside", "offside"), ("yellow_card", "yellow card"), ("red_card", "red card"), ("foul", "foul"), ("var_review", "var")]:
                        if needle in low:
                            incidents.append({"type": label, "minute": ev.get("minute"), "team_side": ev.get("team_side"), "player_name": None, "detail": txt[:140]})
                            break
            except Exception:
                pass
        return incidents[-10:]

    def available_incidents(self, session) -> list[dict[str, Any]]:
        return self._recent_incidents(session)

    def _team_scored_recently(self, session, side: str) -> bool:
        for ev in reversed(self._recent_team_goals(session)):
            if str(ev.get("team_side") or "") == side:
                return True
        return False

    def validate_action(self, *, session, side: str, manager_user_id: int, action: TouchlineAction, target_player_api_id: int | None = None, incident_ref: str | None = None) -> tuple[bool, str]:
        st = session.state
        if str(getattr(st, "status", "")) not in {"halftime", "break"} or not getattr(st, "pending_break", None):
            return False, "Touchline interactions are only available during tactical breaks."
        # manager must be assigned to side
        mgr_id = session.home_manager_id if side == "home" else session.away_manager_id
        if mgr_id is None or int(mgr_id) != int(manager_user_id):
            return False, "Only the assigned human manager for this team can use touchline interactions."

        ok, wait_s = self.check_cooldown(st.id, manager_user_id, action)
        if not ok:
            return False, f"This action is on cooldown. Try again in {wait_s}s."

        if action.requires_goal and not self._team_scored_recently(session, side):
            return False, "This celebration is only available after your team has scored a recent goal."

        if action.key == "celebrate_halftime_survival":
            if str(getattr(st, "pending_break", "")) != "halftime":
                return False, "This is only available at half-time."
            # only if not comfortably ahead
            my = st.home.score if side == "home" else st.away.score
            opp = st.away.score if side == "home" else st.home.score
            if my - opp >= 2:
                return False, "This is only available in a difficult/tight match situation."

        if action.key in {"celebrate_late_equaliser", "celebrate_taking_lead", "celebrate_comeback", "react_last_minute_winner"}:
            # basic context checks
            my = st.home.score if side == "home" else st.away.score
            opp = st.away.score if side == "home" else st.home.score
            minute = int(getattr(st, "minute", 0) or 0)
            if action.key == "celebrate_late_equaliser" and not (my == opp and minute >= 75):
                return False, "Only available after a late equaliser situation."
            if action.key == "celebrate_taking_lead" and not (my > opp):
                return False, "Only available when your team is leading."
            if action.key == "celebrate_comeback" and not (my >= opp and minute >= 60):
                return False, "Only available during a comeback situation."
            if action.key == "react_last_minute_winner" and not (my > opp and minute >= 85):
                return False, "Only available after a late winner situation."

        if action.requires_ref_incident:
            incidents = self.available_incidents(session)
            if not incidents:
                return False, "No relevant referee incident is available for this action right now."
            if incident_ref:
                if not any(str(i.get("type")) == str(incident_ref) or str(i.get("detail")) == str(incident_ref) for i in incidents):
                    # allow if ref type matches coarse
                    pass

        if action.target in {"own_player", "opposition_player"}:
            if target_player_api_id is None:
                return False, "Select a valid player target."
            target_side = side if action.target == "own_player" else ("away" if side == "home" else "home")
            ps = session.state.player_states.get(session.state.player_key(target_side, int(target_player_api_id)))
            if not ps:
                return False, "Selected player was not found in this match."
            if action.target == "own_player" and not (ps.on_pitch or ps.is_starter or ps.substituted_in_minute is not None):
                # allow bench for some actions
                if action.key not in {"motivate_substitutes"}:
                    pass
        return True, "ok"

    # ---------- effects (backend-controlled) ----------
    def _clamp(self, v: float, lo: float, hi: float) -> float:
        return max(lo, min(hi, v))

    def apply_effects(self, *, session, side: str, action: TouchlineAction, target_player_api_id: int | None = None, intensity: str | None = None) -> dict[str, Any]:
        """Apply small, controlled backend effects. Returns effect summary for storage/LLM."""
        st = session.state
        effects: dict[str, Any] = {"kind": action.effect_kind, "applied": [], "manager_card": None}
        rng = random.Random(f"{st.id}:{side}:{action.key}:{st.minute}:{int(time.time())//30}")
        team = st.home if side == "home" else st.away
        opp = st.away if side == "home" else st.home

        def _get_ps(pid: int | None):
            if pid is None:
                return None
            return st.player_states.get(st.player_key(side, int(pid)))

        # Targeted morale/confidence (small, capped)
        if action.effect_kind in {"morale", "confidence"}:
            ps = _get_ps(target_player_api_id)
            if ps is None:
                # pick a relevant on-pitch player
                cands = [p for p in st.player_states.values() if p.team_side == side and p.on_pitch and not p.red_card]
                if action.key in {"encourage_goalkeeper", "applaud_big_save"}:
                    gk = [p for p in cands if getattr(p, "position", "") == "GK" or getattr(p, "is_goalkeeper", False)]
                    cands = gk or cands
                if action.key in {"encourage_striker"}:
                    fw = [p for p in cands if getattr(p, "position", "") in {"ST", "CF", "LW", "RW", "FWD"}]
                    cands = fw or cands
                if action.key in {"encourage_defence"}:
                    df = [p for p in cands if getattr(p, "position", "") in {"CB", "LB", "RB", "LWB", "RWB", "DEF", "GK"}]
                    cands = df or cands
                if cands:
                    ps = rng.choice(cands)
            if ps is not None:
                delta = 0.3 if action.effect_kind == "confidence" else 0.2
                if "critic" in action.key or "challenge_work_rate" == action.key:
                    # can backfire slightly or motivate depending on context
                    delta = 0.15 if rng.random() < 0.65 else -0.1
                ps.rating_points = self._clamp(float(getattr(ps, "rating_points", 6.5) or 6.5) + delta, 4.0, 9.8)
                ps.rating = round(self._clamp(float(getattr(ps, "rating", 6.5) or 6.5) + (delta * 0.5), 1.0, 10.0), 2)
                effects["applied"].append({"type": "player_confidence", "player_api_id": ps.player_api_id, "player_name": ps.name, "delta": round(delta, 2)})

        # Tactical nudge (real, but small/temporary)
        if action.effect_kind == "tactical":
            updates: dict[str, Any] = {"attacking": {}, "defensive": {}}
            if action.key == "demand_higher_line":
                updates["defensive"].update({"defensive_line": "high"})
            elif action.key == "tell_stay_compact":
                updates["defensive"].update({"compactness": "high", "defensive_block": "mid"})
            elif action.key == "demand_more_attacking_intent":
                updates["attacking"].update({"mentality": "attacking", "attacking_transitions": "fast"})
            elif action.key == "tell_control_possession":
                updates["attacking"].update({"build_up": "short", "passing_directness": "short", "possession_style": "patient"})
            elif action.key == "demand_quicker_counters":
                updates["attacking"].update({"counterattacking": True, "attacking_transitions": "fast", "build_up": "direct"})
            elif action.key == "demand_more_width":
                updates["attacking"].update({"attacking_width": "wide"})
            elif action.key == "instruct_protect_lead":
                updates["attacking"].update({"mentality": "cautious", "counterattacking": True})
                updates["defensive"].update({"compactness": "high", "defensive_line": "standard"})
            elif action.key == "demand_more_urgency":
                updates["attacking"].update({"mentality": "positive", "attacking_transitions": "fast"})
                updates["defensive"].update({"pressing_intensity": "high"})
            elif action.key == "demand_better_pressing":
                updates["defensive"].update({"pressing_intensity": "high", "counterpressing": True})
            elif action.key == "criticize_defensive_positioning":
                updates["defensive"].update({"compactness": "high"})
            elif action.key == "demand_faster_movement":
                updates["attacking"].update({"attacking_transitions": "fast", "tempo": "fast"})
            updates = {k: v for k, v in updates.items() if v}
            if updates:
                try:
                    from services.tactics_service import normalize_tactics
                    base = team.tactics if isinstance(team.tactics, dict) else {}
                    merged = dict(base)
                    for k, v in updates.items():
                        if isinstance(v, dict) and isinstance(merged.get(k), dict):
                            merged[k] = {**merged.get(k, {}), **v}
                        else:
                            merged[k] = v
                    team.tactics = normalize_tactics(merged)
                    effects["applied"].append({"type": "tactical_nudge", "updates": updates})
                except Exception:
                    # still return intended updates
                    effects["applied"].append({"type": "tactical_nudge", "updates": updates, "note": "not_applied"})

        # Manager card risk for heated referee interactions
        if action.category == "referee" and intensity in {"heated", "firm"} and action.key in {"protest_foul_decision", "question_yellow_card", "question_red_card", "appeal_for_penalty", "frustration_inconsistent_decisions"}:
            chance = 0.18 if intensity == "firm" else 0.35
            if rng.random() < chance:
                card = "yellow" if rng.random() < 0.9 else "red"
                effects["manager_card"] = {"side": side, "card": card}
                pub = st.public_stats if isinstance(st.public_stats, dict) else {}
                cards = pub.get("manager_cards") if isinstance(pub.get("manager_cards"), dict) else {}
                side_cards = cards.get(side) if isinstance(cards.get(side), list) else []
                side_cards.append({"minute": int(st.minute or 0), "card": card, "action": action.key})
                cards[side] = side_cards
                pub["manager_cards"] = cards
                st.public_stats = pub
                effects["applied"].append({"type": "manager_card", "card": card})

        # Small reputation marker (cosmetic/logical)
        if action.effect_kind == "reputation":
            pub = st.public_stats if isinstance(st.public_stats, dict) else {}
            rep = pub.get("manager_reputation") if isinstance(pub.get("manager_reputation"), dict) else {}
            rep[side] = int(rep.get(side, 0) or 0) + 1
            pub["manager_reputation"] = rep
            st.public_stats = pub
            effects["applied"].append({"type": "reputation", "delta": 1})

        return effects

    # ---------- LLM commentary ----------
    async def generate_commentary(self, *, session, side: str, action: TouchlineAction, manager_name: str, target_player_name: str | None = None, incident: dict[str, Any] | None = None, intensity: str | None = None, effects: dict[str, Any] | None = None) -> str | None:
        llm = self.llm
        if llm is None or not getattr(llm, "enabled", False):
            return None
        st = session.state
        team = st.home.team.name if side == "home" else st.away.team.name
        opp = st.away.team.name if side == "home" else st.home.team.name
        recent = []
        try:
            for ev in list(getattr(st, "events", []) or [])[-8:]:
                txt = str((ev or {}).get("commentary") or (ev or {}).get("event_type") or "").strip()
                if txt:
                    recent.append(txt[:180])
        except Exception:
            pass
        context = {
            "match_id": st.id,
            "minute": int(st.minute or 0),
            "score": f"{st.home.team.name} {st.home.score}-{st.away.score} {st.away.team.name}",
            "team": team,
            "opponent": opp,
            "side": side,
            "manager": manager_name,
            "category": CATEGORIES.get(action.category, action.category),
            "action": action.label,
            "action_key": action.key,
            "target_player": target_player_name,
            "intensity": intensity,
            "incident": incident,
            "tactics": (st.home.tactics if side == "home" else st.away.tactics) or {},
            "recent_commentary": recent,
            "backend_effects": effects or {},
        }
        system = (
            "You are a football broadcast commentary writer. "
            "Write ONE short, natural live touchline commentary line in English. "
            "No markdown headings. No quotes. No emojis except optional single football emoji is not needed. "
            "Must mention the correct manager/team and the selected action. "
            "Must fit the actual minute and score. "
            "Must not invent goals, cards, substitutions, injuries, VAR outcomes, or referee decisions that were not provided. "
            "If a manager card effect is present in backend_effects, you may mention that booking naturally. "
            "Keep it realistic and non-abusive."
        )
        user = "Generate touchline commentary for this real interaction:\n" + json.dumps(context, ensure_ascii=False)
        try:
            resp = await llm.chat(
                [{"role": "system", "content": system}, {"role": "user", "content": user}],
                temperature=0.8,
                max_tokens=180,
            )
        except Exception:
            logger.exception("Touchline LLM generation failed match_id=%s action=%s", st.id, action.key)
            return None
        if not isinstance(resp, str) or not resp.strip():
            return None
        text = " ".join(resp.strip().split())
        # strip wrapping quotes
        if len(text) >= 2 and ((text[0] == '"' and text[-1] == '"') or (text[0] == "'" and text[-1] == "'")):
            text = text[1:-1].strip()
        return text[:500]

    def fallback_commentary(self, *, session, side: str, action: TouchlineAction, manager_name: str, target_player_name: str | None = None, incident: dict[str, Any] | None = None, intensity: str | None = None, effects: dict[str, Any] | None = None) -> str:
        st = session.state
        team = st.home.team.name if side == "home" else st.away.team.name
        minute = int(st.minute or 0)
        score = f"{st.home.team.name} {st.home.score}-{st.away.score} {st.away.team.name}"
        target = f" toward {target_player_name}" if target_player_name else ""
        base = f"{manager_name} ({team}) {action.label.lower()}{target} from the touchline"
        if incident and incident.get("type"):
            base += f" after the {str(incident.get('type')).replace('_', ' ')} incident"
        if intensity:
            base += f" with a {intensity} tone"
        base += f" as the score stands at {score}."
        if effects and effects.get("manager_card"):
            card = (effects.get("manager_card") or {}).get("card")
            if card:
                base += f" The referee responds by showing the manager a {card} card."
        return base

    # ---------- main entry ----------
    async def queue_touchline_interaction(self, *, session, side: str, manager_user_id: int, manager_name: str, action: TouchlineAction, target_player_api_id: int | None = None, incident_ref: str | None = None, intensity: str | None = None, guild_id: int | None = None, channel_id: int | None = None) -> dict[str, Any]:
        """Queue a touchline interaction during a break.

        - Validates the pick.
        - Applies backend effects immediately (fair, deterministic).
        - Stores the pick as pending so it can be narrated by the LLM and posted
          to the match feed AFTER the break resumes (when match continues).
        - Does NOT call the LLM and does NOT post to the match channel.
        """
        st = session.state
        ok, reason = self.validate_action(session=session, side=side, manager_user_id=manager_user_id, action=action, target_player_api_id=target_player_api_id, incident_ref=incident_ref)
        if not ok:
            return {"ok": False, "reason": reason}

        target_key = str(target_player_api_id or incident_ref or "")
        if not self.begin_inflight(st.id, manager_user_id, action.key, target_key):
            return {"ok": False, "reason": "This interaction is already being processed."}

        row_id = None
        try:
            # resolve target
            target_player_name = None
            target_team_name = None
            target_team_api_id = None
            if action.target in {"own_player", "opposition_player"} and target_player_api_id is not None:
                target_side = side if action.target == "own_player" else ("away" if side == "home" else "home")
                ps = st.player_states.get(st.player_key(target_side, int(target_player_api_id)))
                if ps:
                    target_player_name = ps.name
                    tteam = st.home if target_side == "home" else st.away
                    target_team_name = tteam.team.name
                    target_team_api_id = int(tteam.team.api_id)

            incident = None
            if incident_ref:
                for inc in self.available_incidents(session):
                    if str(inc.get("type")) == str(incident_ref) or str(inc.get("detail")) == str(incident_ref):
                        incident = inc
                        break

            # backend effects first (fair/deterministic; no LLM)
            effects = self.apply_effects(session=session, side=side, action=action, target_player_api_id=target_player_api_id, intensity=intensity)

            # DB queued row
            row_id = await self.log_interaction({
                "match_id": st.id,
                "season_id": getattr(st, "season_id", None),
                "guild_id": guild_id,
                "channel_id": channel_id or getattr(st, "channel_id", None),
                "manager_user_id": manager_user_id,
                "team_api_id": int((st.home if side == "home" else st.away).team.api_id),
                "team_name": (st.home if side == "home" else st.away).team.name,
                "side": side,
                "category": action.category,
                "action_key": action.key,
                "action_label": action.label,
                "target_type": action.target,
                "target_player_api_id": target_player_api_id,
                "target_player_name": target_player_name,
                "target_team_api_id": target_team_api_id,
                "target_team_name": target_team_name,
                "incident_ref": incident_ref,
                "intensity": intensity,
                "minute": int(st.minute or 0),
                "score_home": int(st.home.score or 0),
                "score_away": int(st.away.score or 0),
                "status": "queued",
                "effects": effects,
            })

            pending_record = {
                "interaction_id": row_id,
                "match_id": st.id,
                "side": side,
                "manager_user_id": int(manager_user_id),
                "manager_name": str(manager_name),
                "category": action.category,
                "action_key": action.key,
                "action_label": action.label,
                "target_type": action.target,
                "target_player_api_id": target_player_api_id,
                "target_player_name": target_player_name,
                "incident_ref": incident_ref,
                "incident": incident,
                "intensity": intensity,
                "minute": int(st.minute or 0),
                "score_home": int(st.home.score or 0),
                "score_away": int(st.away.score or 0),
                "effects": effects,
                "queued_at": utc_now_iso(),
                "status": "queued",
            }

            subm = st.submission if isinstance(st.submission, dict) else {}
            pending = subm.setdefault("_pending_touchline_actions", [])
            if not isinstance(pending, list):
                pending = []
                subm["_pending_touchline_actions"] = pending
            pending.append(pending_record)
            # keep bounded
            if len(pending) > 20:
                subm["_pending_touchline_actions"] = pending[-20:]
            st.submission = subm

            # mark cooldown at queue time (prevents spam before resume)
            self.mark_cooldown(st.id, manager_user_id, action)

            return {
                "ok": True,
                "queued": True,
                "interaction_id": row_id,
                "pending_record": pending_record,
                "effects": effects,
                "message": "Touchline interaction saved. It will be shown in commentary and sent to the match LLM after the break resumes.",
            }
        except Exception as e:
            logger.exception("Touchline queue failed match_id=%s action=%s", getattr(session.state, "id", None), action.key)
            try:
                if row_id is not None:
                    await self.update_interaction(int(row_id), status="failed", commentary=None, effects=None, error=str(e)[:500])
            except Exception:
                pass
            return {"ok": False, "reason": "Touchline interaction failed to save. Please try again."}
        finally:
            self.end_inflight(st.id, manager_user_id, action.key, target_key)

    async def resolve_pending_touchline_interactions(self, session, *, max_items: int = 6) -> list[dict[str, Any]]:
        """Generate LLM commentary for queued touchline actions and return match events.

        Effects were already applied at queue time. This method only narrates + emits
        feed events and marks DB rows completed.
        """
        st = session.state
        subm = st.submission if isinstance(st.submission, dict) else {}
        pending = subm.get("_pending_touchline_actions")
        if not isinstance(pending, list) or not pending:
            return []

        to_resolve = pending[:max_items]
        remaining = pending[max_items:]
        events: list[dict[str, Any]] = []

        for rec in to_resolve:
            if not isinstance(rec, dict):
                continue
            if str(rec.get("status") or "queued") != "queued":
                continue
            try:
                side = str(rec.get("side") or "")
                if side not in {"home", "away"}:
                    side = "home"
                action = ACTION_BY_KEY.get(str(rec.get("action_key") or ""))
                if not action:
                    # skip unknown
                    rec["status"] = "failed"
                    rec["error"] = "unknown_action"
                    continue
                manager_name = str(rec.get("manager_name") or "Manager")
                target_player_name = rec.get("target_player_name")
                incident = rec.get("incident") if isinstance(rec.get("incident"), dict) else None
                intensity = rec.get("intensity")
                effects = rec.get("effects") if isinstance(rec.get("effects"), dict) else {}

                commentary = await self.generate_commentary(
                    session=session,
                    side=side,
                    action=action,
                    manager_name=manager_name,
                    target_player_name=str(target_player_name) if target_player_name else None,
                    incident=incident,
                    intensity=str(intensity) if intensity else None,
                    effects=effects,
                )
                used_fallback = False
                if not commentary:
                    used_fallback = True
                    commentary = self.fallback_commentary(
                        session=session,
                        side=side,
                        action=action,
                        manager_name=manager_name,
                        target_player_name=str(target_player_name) if target_player_name else None,
                        incident=incident,
                        intensity=str(intensity) if intensity else None,
                        effects=effects,
                    )

                minute = int(getattr(st, "minute", 0) or rec.get("minute") or 0)
                feed_text = f"{minute}' — TOUCHLINE: {commentary}"
                event = {
                    "event_type": "touchline_interaction",
                    "minute": minute,
                    "team_side": side,
                    "commentary": feed_text,
                    "payload": {
                        "detail": feed_text,
                        "action_key": action.key,
                        "action_label": action.label,
                        "category": action.category,
                        "manager_user_id": rec.get("manager_user_id"),
                        "manager_name": manager_name,
                        "target_player_api_id": rec.get("target_player_api_id"),
                        "target_player_name": target_player_name,
                        "incident_ref": rec.get("incident_ref"),
                        "effects": effects,
                        "llm": not used_fallback,
                    },
                }
                events.append(event)
                rec["status"] = "resolved"
                rec["commentary"] = feed_text
                rec["resolved_minute"] = minute

                try:
                    row_id = rec.get("interaction_id")
                    if row_id is not None:
                        await self.update_interaction(int(row_id), status="completed", commentary=feed_text, effects=effects, error=None)
                except Exception:
                    logger.exception("Failed to mark touchline interaction completed id=%s", rec.get("interaction_id"))
            except Exception:
                logger.exception("Failed to resolve pending touchline interaction match_id=%s rec=%s", getattr(st, "id", None), rec.get("action_key"))
                rec["status"] = "failed"
                try:
                    row_id = rec.get("interaction_id")
                    if row_id is not None:
                        await self.update_interaction(int(row_id), status="failed", commentary=None, effects=rec.get("effects") if isinstance(rec.get("effects"), dict) else None, error="resolve_failed")
                except Exception:
                    pass

        # keep unresolved/remaining for next time (should be rare)
        still_pending = [r for r in remaining if isinstance(r, dict) and r.get("status") == "queued"]
        subm["_pending_touchline_actions"] = still_pending
        # also store resolved history for prompt context (bounded)
        resolved_hist = subm.setdefault("_resolved_touchline_actions", [])
        if isinstance(resolved_hist, list):
            resolved_hist.extend([r for r in to_resolve if isinstance(r, dict)])
            subm["_resolved_touchline_actions"] = resolved_hist[-20:]
        else:
            subm["_resolved_touchline_actions"] = [r for r in to_resolve if isinstance(r, dict)][-20:]
        st.submission = subm
        return events

    async def create_touchline_event(self, *, session, side: str, manager_user_id: int, manager_name: str, action: TouchlineAction, target_player_api_id: int | None = None, incident_ref: str | None = None, intensity: str | None = None, guild_id: int | None = None, channel_id: int | None = None) -> dict[str, Any]:
        """Compatibility wrapper: queue the interaction (deferred LLM/commentary)."""
        return await self.queue_touchline_interaction(
            session=session,
            side=side,
            manager_user_id=manager_user_id,
            manager_name=manager_name,
            action=action,
            target_player_api_id=target_player_api_id,
            incident_ref=incident_ref,
            intensity=intensity,
            guild_id=guild_id,
            channel_id=channel_id,
        )
