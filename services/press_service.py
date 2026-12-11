from __future__ import annotations

import json
import logging
import random
from typing import Any

from db.database import Database, utc_now_iso

logger = logging.getLogger(__name__)


def _score(state: Any) -> tuple[int, int]:
    try:
        return int(state.home.score), int(state.away.score)
    except Exception:
        return 0, 0


def _event_player(e: Any) -> str | None:
    p = getattr(e, "payload", None) or {}
    for k in ("player_name", "name", "scorer_name", "taker_name", "off_name", "on_name"):
        v = p.get(k)
        if v:
            return str(v)
    return None


def generate_press_questions(state: Any, report: dict[str, Any] | None = None) -> dict[str, Any]:
    report = report or {}
    home = getattr(state.home.team, "name", "Home")
    away = getattr(state.away.team, "name", "Away")
    hs, aws = _score(state)
    total = hs + aws
    diff = abs(hs - aws)
    winner = home if hs > aws else (away if aws > hs else None)
    loser = away if hs > aws else (home if aws > hs else None)
    events = list(getattr(state, "events", []) or [])

    def _etype(e):
        return str(getattr(e, "event_type", "") or "")

    def _minute(e):
        try:
            return int(getattr(e, "minute", 0) or 0)
        except Exception:
            return 0

    goals = [e for e in events if _etype(e) in ("goal", "penalty_scored", "own_goal")]
    reds = [e for e in events if _etype(e) in ("red_card", "second_yellow")]
    yellows = [e for e in events if _etype(e) == "yellow_card"]
    pens = [e for e in events if _etype(e) in ("penalty_scored", "penalty_missed", "penalty_saved", "penalty_awarded")]
    injuries = [e for e in events if _etype(e) in ("injury", "injury_return")]
    subs = [e for e in events if _etype(e) == "substitution"]
    own_goals = [e for e in events if _etype(e) == "own_goal" or (isinstance(getattr(e, "payload", None), dict) and (getattr(e, "payload", {}) or {}).get("own_goal"))]
    late_goal = next((e for e in goals if _minute(e) >= 85), None)
    first_goal = goals[0] if goals else None
    clean_sheet = (hs == 0 or aws == 0)
    stats = (report or {}).get("stats") or {}
    home_poss = stats.get("possession_home")
    away_poss = stats.get("possession_away")
    home_shots = stats.get("shots_home")
    away_shots = stats.get("shots_away")
    home_sot = stats.get("shots_on_target_home")
    away_sot = stats.get("shots_on_target_away")
    home_xg = stats.get("xg_home")
    away_xg = stats.get("xg_away")

    # Build goal timeline by side to detect comebacks/blown leads
    timeline = []
    h, a = 0, 0
    for g in goals:
        side = getattr(g, "team_side", None)
        if side == "home":
            h += 1
        elif side == "away":
            a += 1
        timeline.append((h, a, _minute(g), side, _event_player(g)))
    comeback_team = None
    blown_lead_team = None
    if winner and timeline:
        winner_side = "home" if hs > aws else "away"
        loser_side = "away" if winner_side == "home" else "home"
        was_behind = any((sc_h < sc_a if winner_side == "home" else sc_a < sc_h) for sc_h, sc_a, _, _, _ in timeline)
        if was_behind:
            comeback_team = winner
            blown_lead_team = loser

    # goal scorers
    scorer_counts = {}
    for g in goals:
        nm = _event_player(g)
        if nm:
            scorer_counts[nm] = scorer_counts.get(nm, 0) + 1
    brace_player = next((n for n, c in scorer_counts.items() if c == 2), None)
    hattrick_player = next((n for n, c in scorer_counts.items() if c >= 3), None)

    rng = random.Random(str(getattr(state, "id", "")) + f"{hs}-{aws}-press")
    match_id = str(getattr(state, "id", ""))

    # Build a rich pool and pick 4 distinct questions
    pool: list[str] = []
    if winner and diff >= 3:
        pool.append(
            f"{winner} secured a dominant {hs}-{aws} win over {loser}. Looking beyond the scoreline, which tactical decisions or individual performances set the tone, and how do you keep the squad grounded after such a convincing result?"
        )
    if winner and diff == 1:
        pool.append(
            f"It finished {home} {hs}-{aws} {away} in a tight contest. From your perspective, what was the decisive moment that swung the match, and how do you assess your team's game management in the final stages under pressure?"
        )
    if not winner:
        pool.append(
            f"The match ended {home} {hs}-{aws} {away}. Considering the balance of play, do you feel your side created enough clear chances to win, and what specific adjustments will you make before the next fixture?"
        )
    if comeback_team and blown_lead_team:
        pool.append(
            f"{comeback_team} came back to beat {blown_lead_team} {hs}-{aws}. What changed after falling behind — mentality, shape, or personnel — and what does this comeback say about your group's character?"
        )
    if late_goal:
        p = _event_player(late_goal) or "a late goal"
        m = _minute(late_goal)
        pool.append(
            f"There was late drama at {m}' with {p} involved in a decisive moment in the {home} {hs}-{aws} {away} result. How did you see the team's mentality in that period, and what instructions did you give before that final phase?"
        )
    if reds:
        p = _event_player(reds[0])
        m = _minute(reds[0])
        who = f" involving {p}" if p else ""
        pool.append(
            f"A red card incident{who} around {m}' had a major influence on {home} {hs}-{aws} {away}. How did that change your tactical plan, and do you think your team adapted well to the numerical shift?"
        )
    if pens:
        miss = any(_etype(e) in ("penalty_missed", "penalty_saved") for e in pens)
        if miss:
            pool.append(
                f"Penalty moments were decisive in {home} {hs}-{aws} {away}, including a missed/saved penalty. How do you assess the penalty decisions and the psychological impact on your players after that moment?"
            )
        else:
            pool.append(
                f"Penalty incidents were a major talking point in {home} {hs}-{aws} {away}. What is your assessment of the penalty decisions, your players' composure in those moments, and how you prepare for high-pressure situations like that?"
            )
    if own_goals:
        pool.append(
            f"An own goal affected the {home} {hs}-{aws} {away} scoreline. How did your team respond emotionally and tactically after that setback, and what did you say to settle the players?"
        )
    if hattrick_player:
        pool.append(
            f"{hattrick_player} scored a hat-trick in {home} {hs}-{aws} {away}. How important was that individual performance to your game plan, and how do you keep that player performing at this level?"
        )
    elif brace_player:
        pool.append(
            f"{brace_player} scored twice in {home} {hs}-{aws} {away}. Was that movement/finishing something you targeted in the tactical plan, and how did the team create those chances for him?"
        )
    if clean_sheet and winner:
        pool.append(
            f"{winner} kept a clean sheet in the {hs}-{aws} result. How satisfied are you with the defensive structure and pressing coordination, and was that solidity planned specifically for {loser}'s threats?"
        )
    if total == 0:
        pool.append(
            f"It finished goalless between {home} and {away}. Was this mainly down to disciplined defending, a lack of cutting edge in the final third, or the match tempo not suiting your attacking players?"
        )
    if first_goal:
        p = _event_player(first_goal) or "the opener"
        m = _minute(first_goal)
        pool.append(
            f"The opening goal ({p}, {m}') shaped the flow of {home} {hs}-{aws} {away}. How important was that moment in your game plan, and did the match unfold the way you expected after going ahead or falling behind?"
        )
    if home_poss is not None and away_poss is not None:
        try:
            hp = float(home_poss); ap = float(away_poss)
        except Exception:
            hp = ap = None
        if hp is not None and ap is not None:
            pool.append(
                f"The possession battle finished around {home_poss}-{away_poss} in {home} {hs}-{aws} {away}. Do you feel your side controlled the right areas of the pitch, and what does this tell you about your midfield balance and build-up play?"
            )
            if winner and ((winner == home and ap > hp + 8) or (winner == away and hp > ap + 8)):
                pool.append(
                    f"{winner} won despite seeing less of the ball in {home} {hs}-{aws} {away}. Was that a deliberate low-possession game plan, and which defensive or transition moments were key?"
                )
            if winner and ((winner == home and hp < ap - 8) or (winner == away and ap < hp - 8)):
                pool.append(
                    f"{winner} dominated possession but still had to manage the game carefully in {home} {hs}-{aws} {away}. How close was the performance to your ideal control model, and where can the team be sharper?"
                )
    if home_shots is not None and away_shots is not None:
        pool.append(
            f"Shot count and chance quality were under scrutiny in {home} {hs}-{aws} {away} (shots {home_shots}-{away_shots}). Are you satisfied with the chances created, or do you think your team needs to be more ruthless and creative in the final third?"
        )
    if home_sot is not None and away_sot is not None:
        pool.append(
            f"On-target chances told part of the story in {home} {hs}-{aws} {away} (shots on target {home_sot}-{away_sot}). Did your team create the right kind of chances, and how do you rate the finishing and goalkeeper performance?"
        )
    if home_xg is not None and away_xg is not None:
        pool.append(
            f"The xG picture ({home_xg}-{away_xg}) compared with the {hs}-{aws} scoreline raises questions. Do you think the result matched the performance, and what does that say about your team's efficiency at both ends?"
        )
    if subs:
        pool.append(
            f"There were {len(subs)} substitution(s) in {home} {hs}-{aws} {away}. How much did your changes affect the rhythm and tactical balance, and was there one substitution that changed the game most?"
        )
    if injuries:
        pool.append(
            f"Injuries/fitness concerns appeared during {home} {hs}-{aws} {away}. What is the latest update on the affected players, and how will that influence your rotation and tactical choices in the next match?"
        )
    if yellows or reds:
        total_cards = len(yellows) + len(reds)
        pool.append(
            f"Discipline was a factor with {total_cards} card(s) in {home} {hs}-{aws} {away}. Are you concerned about your team's aggression and decision-making in duels, and how will you manage suspensions or caution risks going forward?"
        )
    if total >= 5:
        pool.append(
            f"It was an open, high-scoring game ({home} {hs}-{aws} {away}, {total} goals). Did the chaos suit your plan, or are you worried about the defensive control your team lost?"
        )
    if winner and diff == 1 and late_goal:
        pool.append(
            f"The {hs}-{aws} scoreline stayed on a knife-edge until late on. What pleased you most about your side's concentration under pressure, and what nearly went wrong?"
        )

    # Always-available detailed fallbacks
    pool.append(
        f"After {home} {hs}-{aws} {away}, what was the most important tactical lesson you take from this match, and which specific area do you want to improve immediately in training?"
    )
    pool.append(
        f"Looking at the overall performance in {home} {hs}-{aws} {away}, which player or unit impressed you most, and where did you feel the team fell short of your standards?"
    )
    pool.append(
        f"With this {home} {hs}-{aws} {away} result in mind, how does this affect your short-term objectives and dressing-room message for the next fixture?"
    )
    pool.append(
        f"How do you assess your team's in-game adjustments in {home} {hs}-{aws} {away} — especially the changes made at key moments — and what would you do differently if you replayed this match?"
    )

    # Deduplicate preserving order
    seen = set()
    uniq = []
    for q in pool:
        q = str(q or "").strip()
        k = q.lower()
        if k and k not in seen:
            seen.add(k)
            uniq.append(q)

    rng.shuffle(uniq)
    questions = uniq[:4]
    while len(questions) < 4:
        questions.append(f"After {home} {hs}-{aws} {away}, what is your message to the supporters and what must improve next?")

    return {
        "questions": questions,
        "question": questions[0],
        "home_team": home,
        "away_team": away,
        "home_score": hs,
        "away_score": aws,
        "match_id": match_id,
    }


class PressService:
    def __init__(self, db: Database):
        self.db = db

    async def create_for_match(self, *, state: Any, report: dict[str, Any] | None, channel_id: int | None, guild_id: int | None) -> dict[str, Any] | None:
        rows = await self.create_for_match_all(
            state=state, report=report, channel_id=channel_id, guild_id=guild_id,
            home_manager_id=None, away_manager_id=None,
        )
        return rows[0] if rows else None

    async def _resolve_manager_user_id(self, *, season_id: str | None, team_api_id: int, fallback_manager_id: int | None) -> int | None:
        if fallback_manager_id is not None:
            try:
                uid = int(fallback_manager_id)
                if uid > 0:
                    return uid
            except Exception:
                pass
        if not season_id or not team_api_id:
            return None
        try:
            row = await self.db.fetchone(
                "SELECT manager_user_id FROM season_teams WHERE season_id=? AND team_api_id=?",
                (str(season_id), int(team_api_id)),
            )
            if row:
                d = dict(row)
                uid = d.get("manager_user_id")
                if uid is not None:
                    uid_i = int(uid)
                    if uid_i > 0:
                        return uid_i
        except Exception:
            logger.exception("Failed to resolve press manager for season=%s team=%s", season_id, team_api_id)
        return None

    async def create_for_match_all(
        self,
        *,
        state: Any,
        report: dict[str, Any] | None,
        channel_id: int | None,
        guild_id: int | None,
        home_manager_id: int | None = None,
        away_manager_id: int | None = None,
    ) -> list[dict[str, Any]]:
        """Create press conferences for selected managers only.

        - manager vs manager: one conference per manager (2 total)
        - manager vs bot: one conference for the human manager
        - bot vs bot: none
        """
        try:
            q = generate_press_questions(state, report)
            season_id = getattr(state, "season_id", None)
            league_key = getattr(state, "league_key", None)
            match_id = str(q.get("match_id") or getattr(state, "id", "") or "")

            # Prefer explicit manager IDs (match session), then submission, then season_teams.
            sub = getattr(state, "submission", None) or {}
            home_tid = int(getattr(getattr(state, "home", None).team, "api_id", 0) or 0) if getattr(state, "home", None) else 0
            away_tid = int(getattr(getattr(state, "away", None).team, "api_id", 0) or 0) if getattr(state, "away", None) else 0
            home_fallback = home_manager_id if home_manager_id is not None else sub.get("home_manager_id")
            away_fallback = away_manager_id if away_manager_id is not None else sub.get("away_manager_id")

            home_mgr = await self._resolve_manager_user_id(season_id=str(season_id) if season_id else None, team_api_id=home_tid, fallback_manager_id=home_fallback)
            away_mgr = await self._resolve_manager_user_id(season_id=str(season_id) if season_id else None, team_api_id=away_tid, fallback_manager_id=away_fallback)

            # Mode detection: explicit managers win; fall back to match mode.
            mode = str(getattr(state, "mode", "") or "")
            if home_mgr and away_mgr:
                targets = [("home", home_mgr), ("away", away_mgr)]
            elif home_mgr:
                targets = [("home", home_mgr)]
            elif away_mgr:
                targets = [("away", away_mgr)]
            elif mode == "manager_vs_manager":
                # No resolvable manager IDs - do not create open press for random users.
                return []
            elif mode == "manager_vs_bot":
                return []
            else:
                return []

            created: list[dict[str, Any]] = []
            for side, mgr_uid in targets:
                t = state.home if side == "home" else state.away
                team_api_id = int(getattr(t.team, "api_id", 0) or 0)
                team_name = str(getattr(t.team, "name", "Team") or "Team")
                # Each manager gets their own 3-question set.
                q_side = generate_press_questions(state, report)
                questions = q_side.get("questions") or [q_side.get("question") or "What are your thoughts on the match?"]
                ctx = dict(q_side)
                ctx["target_side"] = side
                ctx["target_manager_user_id"] = int(mgr_uid)
                cur = await self.db.execute(
                    """INSERT INTO press_conferences(match_id,season_id,guild_id,channel_id,league_key,team_api_id,team_name,manager_user_id,question,context_json,status,created_at,updated_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?, 'open', ?,?)""",
                    (match_id, str(season_id) if season_id else None, guild_id, channel_id, league_key, team_api_id, team_name, int(mgr_uid), json.dumps(questions), json.dumps(ctx), utc_now_iso(), utc_now_iso()),
                )
                pid = cur.lastrowid
                row = await self.db.fetchone("SELECT * FROM press_conferences WHERE id=?", (int(pid),))
                created.append(dict(row) if row else {"id": pid, "manager_user_id": int(mgr_uid), "team_name": team_name, "question": json.dumps(questions), "context_json": json.dumps(ctx)})
            return created
        except Exception:
            logger.exception("Failed to create press conferences")
            return []
