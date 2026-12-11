from __future__ import annotations

import random
from typing import Any
from engine.formations import SUPPORTED_FORMATIONS
from engine.models import MatchState, Side, default_tactics
from services.lineup_service import auto_build_lineup

PREFERRED = ["4-3-3","4-2-3-1","4-4-2","4-1-4-1","3-5-2","3-4-3","4-3-1-2","4-2-2-2"]


def choose_ai_formation(rng: random.Random) -> str:
    return rng.choice(PREFERRED)


def generate_ai_lineup(team_api_id: int, team_name: str, squad: list[dict[str, Any]], rng: random.Random, formation: str | None = None):
    formation = formation or choose_ai_formation(rng)
    for f in [formation] + [x for x in PREFERRED if x!=formation] + SUPPORTED_FORMATIONS:
        try:
            return auto_build_lineup(team_api_id, team_name, squad, formation=f)
        except Exception:
            continue
    raise RuntimeError(f"Could not build lineup for {team_name}")


def generate_ai_tactics(rng: random.Random, style: str | None = None) -> dict[str, Any]:
    t = default_tactics()
    style = style or rng.choice(["balanced","possession","press","counter","defensive","attacking"])
    if style=="possession":
        t["attacking"].update({"mentality":"balanced","build_up":"short","passing_directness":"short","possession_style":"patient"})
        t["defensive"].update({"pressing_intensity":"medium","compactness":"high"})
    elif style=="press":
        t["attacking"].update({"mentality":"positive","attacking_transitions":"fast"})
        t["defensive"].update({"defensive_line":"high","pressing_intensity":"high","counterpressing":True})
    elif style=="counter":
        t["attacking"].update({"mentality":"balanced","build_up":"direct","counterattacking":True,"attacking_transitions":"fast"})
        t["defensive"].update({"defensive_line":"deep","pressing_intensity":"low","compactness":"high","defensive_block":"low"})
    elif style=="defensive":
        t["attacking"].update({"mentality":"cautious","counterattacking":True})
        t["defensive"].update({"defensive_line":"deep","compactness":"high","defensive_block":"low"})
    elif style=="attacking":
        t["attacking"].update({"mentality":"attacking","attacking_width":"wide","attacking_transitions":"fast"})
        t["defensive"].update({"defensive_line":"high","pressing_intensity":"medium"})
    return t


def decide_ai_break_actions(state: MatchState, side: Side, rng: random.Random | None = None) -> dict[str, Any]:
    rng = rng or random.Random((state.rng_seed or 0) + state.minute + (101 if side == "home" else 203))
    team = state.team(side)
    opp = state.team(state.opp_side(side))
    diff = team.score - opp.score
    minute = state.minute
    actions = {"substitutions": [], "tactics_updates": {}, "notes": []}
    on_pitch = [ps for ps in state.player_states.values() if ps.team_side == side and ps.on_pitch and not ps.red_card]
    bench = [ps for ps in state.player_states.values() if ps.team_side == side and not ps.on_pitch and not ps.red_card and not ps.injured and ps.substituted_out_minute is None]

    # Substitutions: freshness, performance, tactical balance, game state (fair logic for both sides)
    cands = []
    for ps in on_pitch:
        s = 0.0
        if ps.stamina < 48:
            s += (48 - ps.stamina) * 0.07
        if ps.stamina < 32:
            s += 1.4
        if ps.rating < 5.9 and ps.minutes_played >= 20:
            s += (5.9 - ps.rating) * 0.55
        if ps.yellow_cards >= 1 and minute >= 68 and ps.position != "GK":
            s += 0.35
        if ps.position == "GK":
            s *= 0.15
        cands.append((s, ps))
    cands.sort(key=lambda x: x[0], reverse=True)

    desired = 0
    top_score = cands[0][0] if cands else 0.0
    tired_or_poor = any((ps.stamina < 42 or (ps.rating < 5.8 and ps.minutes_played >= 25)) for _, ps in cands[:6])
    if state.pending_break == "halftime":
        if top_score > 0.8 or tired_or_poor:
            desired = 1
        elif diff != 0:
            desired = 1 if rng.random() < 0.55 else 0
        else:
            desired = 1 if rng.random() < 0.40 else 0
    elif state.pending_break == "break_60":
        if top_score > 0.7 or tired_or_poor or diff != 0:
            desired = 1
        else:
            desired = 1 if rng.random() < 0.55 else 0
        # occasional double change when chasing and bench has options
        if diff < 0 and (top_score > 0.9 or tired_or_poor) and rng.random() < 0.35:
            desired = 2
    elif state.pending_break == "break_75":
        if diff < 0:
            desired = 2 if (top_score > 0.6 or tired_or_poor or rng.random() < 0.75) else 1
        elif diff == 0:
            desired = 2 if (top_score > 1.0 and tired_or_poor) else (1 if (top_score > 0.65 or rng.random() < 0.75) else 0)
        else:
            desired = 1 if (top_score > 0.85 or tired_or_poor or rng.random() < 0.55) else 0

    desired = min(desired, max(0, 5 - team.substitutions_made), len(bench), 3)
    used_off = set()
    used_on = set()
    # If we intend to sub but no one meets threshold, lower bar to make a realistic tactical/freshness change.
    effective_floor = 0.35
    if desired > 0 and not any(sc >= 0.35 for sc, _ in cands):
        effective_floor = -1.0

    for s, off in cands:
        if len(actions["substitutions"]) >= desired:
            break
        if off.player_api_id in used_off or s < effective_floor:
            continue
        # Avoid pointless keeper swaps and avoid random subs with no signal when floor was lowered.
        if effective_floor < 0 and off.position == "GK":
            continue
        opts = []
        for b in bench:
            if b.player_api_id in used_on:
                continue
            fit = 2.2 if b.position == off.position else (1.0 if b.position in {"MID", "DEF", "FWD"} else 0.0)
            fit += b.stamina * 0.018
            # Tactical intent by game state (symmetric rules for both teams)
            if diff < 0 and minute >= 60 and b.position in {"FWD", "MID"}:
                fit += 0.7
            if diff > 0 and minute >= 70 and b.position in {"DEF", "MID"}:
                fit += 0.45
            if diff == 0 and minute >= 75 and b.position in {"FWD", "MID"}:
                fit += 0.35
            opts.append((fit, b))
        opts.sort(key=lambda x: x[0], reverse=True)
        if not opts:
            continue
        on = opts[0][1]
        actions["substitutions"].append({
            "off_player_id": off.player_api_id, "off_name": off.name,
            "on_player_id": on.player_api_id, "on_name": on.name,
            "reason": "fresh legs and tactical balance" if s >= 0.8 else "tactical adjustment",
        })
        used_off.add(off.player_api_id)
        used_on.add(on.player_api_id)

    # Tactical updates based primarily on match state and team needs (balanced/fair)
    tu = {"attacking": {}, "defensive": {}}
    if diff < 0:
        if minute >= 75:
            tu["attacking"].update({"mentality": "attacking", "attacking_transitions": "fast", "attacking_width": "wide", "counterattacking": False})
            tu["defensive"].update({"defensive_line": "high", "pressing_intensity": "high", "counterpressing": True})
            actions["notes"].append("chasing the game")
        elif minute >= 60:
            tu["attacking"].update({"mentality": "positive", "attacking_transitions": "balanced"})
            tu["defensive"].update({"pressing_intensity": "medium"})
            actions["notes"].append("pushing for an equaliser")
        else:
            tu["attacking"].update({"mentality": "positive", "attacking_transitions": "balanced", "attacking_width": "wide"})
            tu["defensive"].update({"pressing_intensity": "medium"})
            actions["notes"].append("responding after going behind")
    elif diff > 0:
        if minute >= 75:
            tu["attacking"].update({"mentality": "cautious", "counterattacking": True, "attacking_transitions": "fast"})
            tu["defensive"].update({"defensive_line": "standard", "compactness": "high", "defensive_block": "mid", "pressing_intensity": "medium"})
            actions["notes"].append("protecting the lead")
        elif minute >= 60:
            tu["attacking"].update({"mentality": "balanced", "counterattacking": True})
            tu["defensive"].update({"compactness": "high"})
            actions["notes"].append("managing the advantage")
        else:
            tu["attacking"].update({"mentality": "balanced", "counterattacking": True})
            tu["defensive"].update({"compactness": "high", "defensive_block": "mid"})
            actions["notes"].append("protecting the lead with control")
    else:
        if minute >= 75:
            tu["attacking"].update({"mentality": "positive", "attacking_transitions": "fast"})
            tu["defensive"].update({"pressing_intensity": "medium"})
            actions["notes"].append("seeking a winner")
        elif minute >= 60:
            tu["attacking"].update({"mentality": "positive", "attacking_transitions": "balanced"})
            tu["defensive"].update({"pressing_intensity": "medium"})
            actions["notes"].append("pushing for a winner")
        else:
            # HT level game: small tactical tidy-up based on game flow
            tu["attacking"].update({"mentality": "balanced", "attacking_transitions": "balanced"})
            tu["defensive"].update({"compactness": "medium"})
            actions["notes"].append("halftime tactical adjustment")

    my_on = len(on_pitch)
    opp_on = len([ps for ps in state.player_states.values() if ps.team_side == state.opp_side(side) and ps.on_pitch and not ps.red_card])
    if my_on < opp_on:
        tu["defensive"].update({"compactness": "high", "defensive_block": "low", "pressing_intensity": "low"})
        tu["attacking"].update({"mentality": "cautious", "counterattacking": True})
        actions["notes"].append("adapting to numerical disadvantage")
    elif my_on > opp_on and diff <= 0:
        tu["attacking"].update({"mentality": "positive", "attacking_width": "wide"})
        actions["notes"].append("using extra player advantage")

    tu = {k: v for k, v in tu.items() if v}
    actions["tactics_updates"] = tu
    return actions


async def decide_ai_break_actions_llm(state: MatchState, side: Side, llm_service, rng: random.Random | None = None) -> dict[str, Any]:
    """LLM-driven AI manager decision for break subs/tactics. Falls back to deterministic on failure."""
    rng = rng or random.Random((state.rng_seed or 0) + state.minute + (101 if side == "home" else 203))
    # Build context
    team = state.team(side)
    opp = state.team(state.opp_side(side))
    on_pitch = [ps for ps in state.player_states.values() if ps.team_side == side and ps.on_pitch and not ps.red_card]
    bench = [ps for ps in state.player_states.values() if ps.team_side == side and not ps.on_pitch and not ps.red_card and not ps.injured and ps.substituted_out_minute is None]
    used_subs = int(getattr(team, "substitutions_made", 0) or 0)
    subs_left = max(0, 5 - used_subs)

    def _p(ps):
        return {
            "id": int(ps.player_api_id),
            "name": ps.name,
            "pos": ps.position,
            "rating": round(float(getattr(ps, "rating", 6.5) or 6.5), 1),
            "stamina": round(float(getattr(ps, "stamina", 100) or 100), 1),
            "goals": int(getattr(ps, "goals", 0) or 0),
            "assists": int(getattr(ps, "assists", 0) or 0),
            "yellow": int(getattr(ps, "yellow_cards", 0) or 0),
            "minutes": int(getattr(ps, "minutes_played", 0) or 0),
        }

    payload = {
        "match": {
            "minute": int(getattr(state, "minute", 0) or 0),
            "phase": str(getattr(state, "phase", "")),
            "break": str(getattr(state, "pending_break", "")),
            "score": {"for": int(team.score), "against": int(opp.score)},
            "team": team.team.name,
            "opponent": opp.team.name,
            "formation": (team.lineup.formation if team.lineup else ""),
            "tactics": team.tactics or {},
            "subs_made": used_subs,
            "subs_left": subs_left,
        },
        "on_pitch": [_p(ps) for ps in on_pitch],
        "bench": [_p(ps) for ps in bench],
    }

    import json, re
    sys = (
        "You are a real football manager making in-match decisions during a live match break. "
        "Return ONLY valid JSON. No markdown. "
        "Make realistic substitutions and tactical changes based on score, minute, stamina, player ratings, yellow cards/injuries risk, momentum, and bench options. "
        "Be decisive: if players are tired (low stamina), underperforming (low rating), on a yellow card, or the game state demands a change, make substitutions. "
        "Use 0-3 subs max this break and never exceed subs_left. "
        "Also adjust tactics when the scoreline/game state calls for it (chasing game, protecting lead, seeking winner, managing red card). "
        "Only use player IDs from on_pitch for off_player_id and bench for on_player_id. "
        "Do not invent players. "
        "JSON schema: {\"substitutions\":[{\"off_player_id\":int,\"on_player_id\":int,\"reason\":str}],"
        "\"tactics_updates\":{\"attacking\":{...},\"defensive\":{...}},\"notes\":[str]}"
    )
    user = "Decide break actions for this team:\n" + json.dumps(payload, ensure_ascii=False)
    try:
        resp = await llm_service.chat(
            [{"role":"system","content":sys},{"role":"user","content":user}],
            temperature=0.4,
            max_tokens=500,
        )
    except Exception:
        resp = None
    if not resp:
        return decide_ai_break_actions(state, side, rng)

    # Parse JSON
    data = None
    try:
        m = re.search(r"\{.*\}", resp, flags=re.DOTALL)
        if m:
            data = json.loads(m.group(0))
    except Exception:
        data = None
    if not isinstance(data, dict):
        return decide_ai_break_actions(state, side, rng)

    # Validate/sanitize
    on_ids = {int(ps.player_api_id) for ps in on_pitch}
    bench_ids = {int(ps.player_api_id) for ps in bench}
    by_id = {int(ps.player_api_id): ps for ps in (on_pitch + bench)}
    used_off = set()
    used_on = set()
    subs = []
    for item in (data.get("substitutions") or [])[:max(0, min(3, subs_left))]:
        if not isinstance(item, dict):
            continue
        try:
            off_id = int(item.get("off_player_id"))
            on_id = int(item.get("on_player_id"))
        except Exception:
            continue
        if off_id not in on_ids or on_id not in bench_ids:
            continue
        if off_id in used_off or on_id in used_on:
            continue
        off = by_id.get(off_id)
        on = by_id.get(on_id)
        if not off or not on:
            continue
        subs.append({
            "off_player_id": off_id,
            "off_name": off.name,
            "on_player_id": on_id,
            "on_name": on.name,
            "reason": str(item.get("reason") or "tactical change")[:120],
        })
        used_off.add(off_id)
        used_on.add(on_id)

    tactics_updates = data.get("tactics_updates") if isinstance(data.get("tactics_updates"), dict) else {}
    # sanitize tactics updates to known shapes only
    safe_tu: dict[str, Any] = {}
    for section in ("attacking", "defensive"):
        sec = tactics_updates.get(section)
        if isinstance(sec, dict):
            clean = {}
            for k, v in sec.items():
                if not isinstance(k, str):
                    continue
                if isinstance(v, (str, int, float, bool)):
                    clean[k[:40]] = v
            if clean:
                safe_tu[section] = clean

    notes = data.get("notes") if isinstance(data.get("notes"), list) else []
    notes = [str(x)[:120] for x in notes if str(x).strip()][:4]

    # If LLM gave nothing useful, fallback to deterministic
    if not subs and not safe_tu and not notes:
        return decide_ai_break_actions(state, side, rng)

    return {"substitutions": subs, "tactics_updates": safe_tu, "notes": notes}
