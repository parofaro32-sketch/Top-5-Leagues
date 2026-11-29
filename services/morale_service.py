from __future__ import annotations

import json
import logging
import random
from typing import Any

from db.database import Database, utc_now_iso

logger = logging.getLogger(__name__)

MORALE_MIN = 0
MORALE_MAX = 100
MORALE_DEFAULT = 50


def clamp_morale(value: int | float) -> int:
    try:
        v = int(round(float(value)))
    except Exception:
        v = MORALE_DEFAULT
    return max(MORALE_MIN, min(MORALE_MAX, v))


def morale_level(morale: int) -> str:
    m = clamp_morale(morale)
    if m >= 90:
        return "Extremely Happy"
    if m >= 75:
        return "Happy"
    if m >= 50:
        return "Content"
    if m >= 30:
        return "Unhappy"
    if m >= 10:
        return "Very Unhappy"
    return "Extremely Unhappy"


def morale_emoji(morale: int) -> str:
    m = clamp_morale(morale)
    if m >= 90:
        return "🟢"
    if m >= 75:
        return "🙂"
    if m >= 50:
        return "😐"
    if m >= 30:
        return "☹️"
    if m >= 10:
        return "😠"
    return "🔴"


def morale_performance_multiplier(morale: int) -> float:
    """Small, capped modifier. Never drastic; never changes base attributes."""
    m = clamp_morale(morale)
    if m >= 90:
        return 1.03
    if m >= 75:
        return 1.015
    if m >= 50:
        return 1.0
    if m >= 30:
        return 0.985
    if m >= 10:
        return 0.97
    return 0.955


def morale_consistency_delta(morale: int) -> float:
    """Small additive modifier to decision/consistency rolls (engine-specific use)."""
    m = clamp_morale(morale)
    if m >= 90:
        return 0.02
    if m >= 75:
        return 0.01
    if m >= 50:
        return 0.0
    if m >= 30:
        return -0.01
    if m >= 10:
        return -0.02
    return -0.03


class MoraleService:
    def __init__(self, db: Database):
        self.db = db

    async def ensure_player(self, player_api_id: int) -> dict[str, Any]:
        row = await self.db.fetchone("SELECT * FROM player_morale WHERE player_api_id=?", (int(player_api_id),))
        if row:
            return dict(row)
        now = utc_now_iso()
        await self.db.execute(
            """INSERT OR IGNORE INTO player_morale(player_api_id,morale,trend,reason,last_event_at,meta_json,updated_at)
               VALUES(?,50,'stable','Initialized at neutral morale',NULL,?,?)""",
            (int(player_api_id), json.dumps({"history": []}), now),
        )
        row = await self.db.fetchone("SELECT * FROM player_morale WHERE player_api_id=?", (int(player_api_id),))
        return dict(row) if row else {"player_api_id": int(player_api_id), "morale": 50, "trend": "stable", "reason": "Initialized at neutral morale"}

    async def get_morale(self, player_api_id: int) -> int:
        r = await self.ensure_player(player_api_id)
        return clamp_morale(r.get("morale", MORALE_DEFAULT))

    async def get_many(self, player_api_ids: list[int]) -> dict[int, dict[str, Any]]:
        ids = [int(x) for x in player_api_ids if x]
        if not ids:
            return {}
        placeholders = ",".join("?" for _ in ids)
        rows = await self.db.fetchall(f"SELECT * FROM player_morale WHERE player_api_id IN ({placeholders})", ids)
        out = {int(dict(r)["player_api_id"]): dict(r) for r in rows}
        for pid in ids:
            if pid not in out:
                out[pid] = await self.ensure_player(pid)
        return out

    async def adjust_morale(
        self,
        *,
        player_api_id: int,
        delta: int,
        reason: str,
        source: str = "system",
        match_id: str | None = None,
        max_abs_delta: int = 12,
    ) -> dict[str, Any]:
        pid = int(player_api_id)
        cur = await self.ensure_player(pid)
        old = clamp_morale(cur.get("morale", MORALE_DEFAULT))
        d = int(delta)
        if d > max_abs_delta:
            d = max_abs_delta
        if d < -max_abs_delta:
            d = -max_abs_delta
        new = clamp_morale(old + d)
        actual_delta = new - old
        trend = "stable"
        if actual_delta > 0:
            trend = "rising"
        elif actual_delta < 0:
            trend = "falling"

        now = utc_now_iso()
        meta = {}
        try:
            meta = json.loads(cur.get("meta_json") or "{}")
        except Exception:
            meta = {}
        history = meta.get("history")
        if not isinstance(history, list):
            history = []
        history.append({"at": now, "delta": actual_delta, "from": old, "to": new, "reason": reason, "source": source, "match_id": match_id})
        meta["history"] = history[-30:]
        meta["last_source"] = source

        # Progressive dissatisfaction concerns (game-logic controlled)
        concern = None
        try:
            concern = self._evaluate_concern(meta, morale=new, delta=actual_delta, reason=reason, source=source)
        except Exception:
            logger.exception("Morale concern evaluation failed player=%s", pid)

        await self.db.execute(
            """UPDATE player_morale
               SET morale=?, trend=?, reason=?, last_event_at=?, meta_json=?, updated_at=?
               WHERE player_api_id=?""",
            (new, trend, str(reason)[:300], now, json.dumps(meta), now, pid),
        )
        try:
            await self.db.execute(
                """INSERT INTO player_morale_events(player_api_id,match_id,delta,morale_after,reason,source,created_at)
                   VALUES(?,?,?,?,?,?,?)""",
                (pid, match_id, actual_delta, new, str(reason)[:300], str(source)[:64], now),
            )
        except Exception:
            logger.exception("Failed to insert morale event player=%s", pid)

        out = {"player_api_id": pid, "old": old, "new": new, "delta": actual_delta, "trend": trend, "reason": reason}
        if concern:
            out["concern"] = concern
        return out

    def _evaluate_concern(self, meta: dict[str, Any], *, morale: int, delta: int, reason: str, source: str) -> dict[str, Any] | None:
        """Progressive, rare concern generation based on sustained low morale. Mutates meta in place."""
        streak = int(meta.get("low_streak") or 0)
        if int(morale) < 50:
            streak += 1 if source == "post_match" else 0
        elif int(morale) >= 60:
            streak = max(0, streak - 2)
        else:
            streak = max(0, streak - 1)
        meta["low_streak"] = streak

        concern = meta.get("concern") if isinstance(meta.get("concern"), dict) else None
        now = utc_now_iso()
        # Only trigger concerns from meaningful post-match updates
        if source == "post_match":
            new_concern = None
            if int(morale) < 30 and streak >= 4 and not concern:
                new_concern = {"type": "wants_more_playing_time", "label": "Wants more playing time", "severity": "medium", "created_at": now}
            if int(morale) < 20 and streak >= 6:
                new_concern = {"type": "unhappy_with_role", "label": "Unhappy with squad role", "severity": "high", "created_at": now}
            if int(morale) < 15 and streak >= 8:
                new_concern = {"type": "requests_contract_discussion", "label": "Requests contract discussion", "severity": "high", "created_at": now}
            if int(morale) < 10 and streak >= 10:
                new_concern = {"type": "wants_to_leave", "label": "Wants to leave the club", "severity": "critical", "created_at": now}
            # Occasionally escalate transfer request
            if int(morale) < 10 and streak >= 12:
                new_concern = {"type": "transfer_request", "label": "Requests transfer listing", "severity": "critical", "created_at": now}

            if new_concern:
                # do not spam same concern; escalate only
                old_type = str((concern or {}).get("type") or "")
                if old_type != new_concern["type"]:
                    concern = new_concern
                    meta["concern"] = concern
                    ch = meta.get("concern_history")
                    if not isinstance(ch, list):
                        ch = []
                    ch.append({**concern, "morale": int(morale), "streak": streak})
                    meta["concern_history"] = ch[-20:]

        # Clear concern when morale recovers
        if int(morale) >= 65 and concern:
            meta["resolved_concern"] = concern
            meta["concern"] = None
            concern = None
        return meta.get("concern")

    @staticmethod
    def _role_expectation(ovr: float) -> str:
        if ovr >= 84:
            return "crucial"
        if ovr >= 78:
            return "important"
        if ovr >= 72:
            return "rotation"
        return "squad"

    async def apply_post_match_morale(self, session: Any) -> list[dict[str, Any]]:
        """Update morale for featured players once per match. Idempotent via submission flag."""
        try:
            state = getattr(session, "state", session)
            sub = getattr(state, "submission", None) or {}
            if sub.get("morale_applied"):
                return []
            if str(getattr(state, "status", "")) != "finished":
                return []

            match_id = str(getattr(state, "id", "") or "")
            changes: list[dict[str, Any]] = []

            for side in ("home", "away"):
                team = state.team(side)
                opp = state.team(state.opp_side(side))
                team_goals = int(getattr(team, "score", 0) or 0)
                opp_goals = int(getattr(opp, "score", 0) or 0)
                result = "D"
                if team_goals > opp_goals:
                    result = "W"
                elif team_goals < opp_goals:
                    result = "L"

                # determine squad role by overall
                side_players = [ps for ps in state.player_states.values() if ps.team_side == side]
                # map ovr
                ovr_map: dict[int, float] = {}
                for ps in side_players:
                    p = state.players_index.get(state.player_key(side, int(ps.player_api_id)))
                    if p:
                        try:
                            ovr_map[int(ps.player_api_id)] = float(p.attributes.overall(p.position))
                        except Exception:
                            ovr_map[int(ps.player_api_id)] = 65.0
                    else:
                        ovr_map[int(ps.player_api_id)] = 65.0

                for ps in side_players:
                    pid = int(ps.player_api_id)
                    minutes = int(ps.minutes_played or 0)
                    featured = bool(ps.on_pitch or minutes > 0 or ps.is_starter or ps.substituted_in_minute is not None)
                    ovr = float(ovr_map.get(pid, 65.0))
                    role = self._role_expectation(ovr)
                    delta = 0
                    reasons: list[str] = []

                    # Playing time / selection
                    if featured:
                        if minutes >= 60:
                            delta += 2 if role in ("crucial", "important") else 1
                            reasons.append("Played significant minutes")
                        elif minutes > 0:
                            delta += 1
                            reasons.append("Got minutes")
                        if ps.is_starter:
                            delta += 1
                            reasons.append("Started the match")
                    else:
                        # benched/not used
                        if role == "crucial":
                            delta -= 4
                            reasons.append("Crucial player left unused")
                        elif role == "important":
                            delta -= 3
                            reasons.append("Important player benched")
                        elif role == "rotation":
                            delta -= 1
                            reasons.append("Rotation player not used")
                        else:
                            delta -= 0

                    # Match result / team form contribution
                    if result == "W":
                        delta += 2 if featured else 1
                        reasons.append("Team win")
                    elif result == "D":
                        delta += 0 if featured else 0
                        reasons.append("Draw")
                    else:
                        delta -= 2 if featured else 1
                        reasons.append("Team loss")

                    # Individual performance
                    goals = int(ps.goals or 0)
                    assists = int(ps.assists or 0)
                    rating = float(ps.rating or 6.5)
                    if goals > 0:
                        delta += min(3, goals)
                        reasons.append(f"Scored {goals}")
                    if assists > 0:
                        delta += min(2, assists)
                        reasons.append(f"Assisted {assists}")
                    if rating >= 8.0:
                        delta += 2
                        reasons.append("Excellent rating")
                    elif rating >= 7.2:
                        delta += 1
                        reasons.append("Good rating")
                    elif rating > 0 and rating < 5.5 and featured:
                        delta -= 2
                        reasons.append("Poor rating")
                    elif rating > 0 and rating < 6.2 and featured:
                        delta -= 1
                        reasons.append("Below-par rating")

                    # Cards / discipline
                    if int(ps.yellow_cards or 0) > 0:
                        delta -= 1
                    if getattr(ps, "red_card", False):
                        delta -= 3
                        reasons.append("Sent off")

                    # Injury
                    if getattr(ps, "injured", False):
                        delta -= 2
                        reasons.append("Injured during match")

                    # cap per-match delta
                    if delta > 8:
                        delta = 8
                    if delta < -8:
                        delta = -8

                    # no-op for unused deep squad with no strong event
                    if delta == 0 and not reasons:
                        continue

                    reason = "; ".join(reasons[:4]) if reasons else "Post-match update"
                    try:
                        res = await self.adjust_morale(
                            player_api_id=pid,
                            delta=delta,
                            reason=reason,
                            source="post_match",
                            match_id=match_id,
                            max_abs_delta=8,
                        )
                        if res.get("delta", 0) != 0:
                            changes.append(res)
                    except Exception:
                        logger.exception("Failed morale update player=%s match=%s", pid, match_id)

            sub["morale_applied"] = True
            try:
                # persist the flag on session
                if hasattr(session, "save"):
                    await session.save()
            except Exception:
                pass
            return changes
        except Exception:
            logger.exception("apply_post_match_morale failed")
            return []

    async def build_squad_morale_report(self, team_api_id: int, season: int) -> list[dict[str, Any]]:
        rows = await self.db.fetchall(
            """
            SELECT
                p.api_id,
                COALESCE(NULLIF(TRIM(p.name), ''), NULLIF(TRIM(pcs.name), ''), '') AS name,
                p.position,
                p.overall,
                p.team_api_id,
                p.updated_at
            FROM players p
            LEFT JOIN (
                SELECT player_api_id, MAX(name) AS name
                FROM player_career_stats
                GROUP BY player_api_id
            ) pcs ON pcs.player_api_id = p.api_id
            WHERE p.team_api_id=? AND p.season=?
            ORDER BY COALESCE(p.overall, 0) DESC, COALESCE(NULLIF(TRIM(p.name), ''), NULLIF(TRIM(pcs.name), ''), '') ASC, p.api_id ASC
            """,
            (int(team_api_id), int(season)),
        )
        players = [dict(r) for r in rows]

        # Dedupe by api_id (keep best/most recent row) and by normalized name as safety.
        dedup: dict[int, dict[str, Any]] = {}
        for p in players:
            pid = int(p.get("api_id") or 0)
            if pid <= 0:
                continue
            raw_name = str(p.get("name") or "").strip()
            raw_name = " ".join(raw_name.split())
            if not raw_name:
                continue
            prev = dedup.get(pid)
            if prev is None:
                dedup[pid] = p
                continue
            # Prefer row with higher overall, then newer updated_at, then longer name
            p_ovr = float(p.get("overall") or 0)
            prev_ovr = float(prev.get("overall") or 0)
            p_upd = str(p.get("updated_at") or "")
            prev_upd = str(prev.get("updated_at") or "")
            if p_ovr > prev_ovr or (p_ovr == prev_ovr and p_upd > prev_upd) or (p_ovr == prev_ovr and p_upd == prev_upd and len(raw_name) > len(str(prev.get("name") or ""))):
                dedup[pid] = p

        cleaned_players = []
        name_seen_map: dict[str, list[dict[str, Any]]] = {}
        for pid, p in dedup.items():
            raw_name = str(p.get("name") or "").strip()
            raw_name = " ".join(raw_name.split())
            norm = raw_name.lower()
            if not norm or norm in {"unknown", "none", "null", "n/a"}:
                continue
            if norm.isdigit():
                continue

            p["_clean_name"] = raw_name
            prevs = name_seen_map.get(norm, [])
            is_dup = False
            for prev_same in prevs:
                same_pos = str(prev_same.get("position") or "").upper() == str(p.get("position") or "").upper()
                try:
                    same_ovr = abs(float(prev_same.get("overall") or 0) - float(p.get("overall") or 0)) <= 1
                except Exception:
                    same_ovr = False
                if same_pos and same_ovr:
                    # Likely duplicate row for the same player; keep the better one.
                    prev_ovr = float(prev_same.get("overall") or 0)
                    cur_ovr = float(p.get("overall") or 0)
                    prev_upd = str(prev_same.get("updated_at") or "")
                    cur_upd = str(p.get("updated_at") or "")
                    if cur_ovr > prev_ovr or (cur_ovr == prev_ovr and cur_upd > prev_upd):
                        cleaned_players = [x for x in cleaned_players if int(x.get("api_id") or 0) != int(prev_same.get("api_id") or 0)]
                        cleaned_players.append(p)
                        name_seen_map[norm] = [x if int(x.get("api_id") or 0) != int(prev_same.get("api_id") or 0) else p for x in prevs]
                    is_dup = True
                    break
            if is_dup:
                continue

            cleaned_players.append(p)
            name_seen_map.setdefault(norm, []).append(p)

        cleaned_players.sort(key=lambda x: (-float(x.get("overall") or 0), str(x.get("_clean_name") or "").lower(), int(x.get("api_id") or 0)))

        ids = list(dict.fromkeys(int(p.get("api_id") or 0) for p in cleaned_players if int(p.get("api_id") or 0) > 0))
        morale_map = await self.get_many(ids) if ids else {}
        report = []
        for p in cleaned_players:
            pid = int(p.get("api_id") or 0)
            m = morale_map.get(pid) or {"morale": 50, "trend": "stable", "reason": "Neutral"}
            morale_val = clamp_morale(m.get("morale", 50))
            concern = None
            try:
                meta = json.loads(m.get("meta_json") or "{}")
                c = meta.get("concern")
                if isinstance(c, dict):
                    concern = str(c.get("label") or c.get("type") or "")
            except Exception:
                concern = None
            report.append({
                "player_api_id": pid,
                "name": str(p.get("_clean_name") or p.get("name") or "Unknown").strip(),
                "position": str(p.get("position") or "?").upper(),
                "overall": p.get("overall"),
                "morale": morale_val,
                "level": morale_level(morale_val),
                "trend": str(m.get("trend") or "stable"),
                "reason": str(m.get("reason") or "No recent events"),
                "concern": concern,
            })
        return report

    def reaction_for(self, *, player_name: str, morale: int, reason: str) -> str:
        """Safe fallback reaction (no LLM required)."""
        m = clamp_morale(morale)
        r = (reason or "").strip()
        if m >= 75:
            templates = [
                f"{player_name}: \"I'm really enjoying my football here. The manager trusts me, and things are going well.\"",
                f"{player_name}: \"The mood is good and I'm focused on keeping this momentum going.\"",
            ]
        elif m >= 50:
            templates = [
                f"{player_name}: \"I'm staying professional and ready. I just want to keep helping the team.\"",
                f"{player_name}: \"Things are steady right now. I’m focused on my job and improving.\"",
            ]
        elif m >= 30:
            templates = [
                f"{player_name}: \"I've been frustrated lately. I need more opportunities to prove what I can do.\"",
                f"{player_name}: \"I'm not fully satisfied with my situation, but I'm trying to stay ready.\"",
            ]
        else:
            templates = [
                f"{player_name}: \"I'm seriously disappointed with my situation at the club. I need clarity about my future.\"",
                f"{player_name}: \"It's hard right now. I want to play and feel important to the team.\"",
            ]
        msg = random.choice(templates)
        if r:
            msg += f"\n*Reason:* {r[:180]}"
        return msg
