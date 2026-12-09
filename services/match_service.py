from __future__ import annotations

import asyncio
import inspect
import json
import logging
import random
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

logger = logging.getLogger(__name__)

from engine.ai_manager import decide_ai_break_actions, decide_ai_break_actions_llm, generate_ai_lineup, generate_ai_tactics
from engine.match_engine import MatchEngine
from engine.models import Lineup, MatchState, Player, Team, default_tactics, new_match_id
from engine.report import break_status, full_time_report
from db.database import Database


@dataclass
class ActiveMatchSession:
    state: MatchState
    engine: MatchEngine
    db: Database
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    home_manager_id: int | None = None
    away_manager_id: int | None = None
    commentary_channel_id: int | None = None
    status_message_id: int | None = None
    persist: bool = True

    async def save(self) -> None:
        if not self.persist:
            return
        try:
            await self.db.save_match({
                "id": self.state.id,
                "guild_id": self.state.guild_id,
                "channel_id": self.state.channel_id,
                "message_id": self.state.message_id,
                "home_team_api_id": self.state.home.team.api_id,
                "away_team_api_id": self.state.away.team.api_id,
                "home_team_name": self.state.home.team.name,
                "away_team_name": self.state.away.team.name,
                "mode": self.state.mode,
                "status": self.state.status,
                "current_minute": self.state.minute,
                "phase": self.state.phase,
                "state": self.state.to_dict(),
                "season_id": self.state.season_id,
                "fixture_id": self.state.fixture_id,
                "league_key": self.state.league_key,
                "competition_type": self.state.competition_type,
            })
            await self.db.upsert_match_participant(match_id=self.state.id, side="home", team_api_id=self.state.home.team.api_id, manager_user_id=self.home_manager_id, is_bot=self.home_manager_id is None)
            await self.db.upsert_match_participant(match_id=self.state.id, side="away", team_api_id=self.state.away.team.api_id, manager_user_id=self.away_manager_id, is_bot=self.away_manager_id is None)
        except Exception:
            logger.exception("MATCH_SERVICE save failed match_id=%s", self.state.id)

    def recover_manager_ids(self) -> bool:
        """Recover manager IDs from submission/mode when session fields are missing."""
        changed = False
        try:
            sub = self.state.submission if isinstance(self.state.submission, dict) else {}
            mode_hint = str(sub.get("match_mode") or self.state.mode or "")
            if mode_hint not in ("manager_vs_bot", "manager_vs_manager"):
                return False
            for side, attr in (("home", "home_manager_id"), ("away", "away_manager_id")):
                cur = getattr(self, attr, None)
                if cur is not None:
                    try:
                        if int(cur) > 0:
                            continue
                    except Exception:
                        pass
                    setattr(self, attr, None)
                    cur = None
                raw = sub.get(f"{side}_manager_id")
                if raw is not None:
                    try:
                        iv = int(raw)
                        if iv > 0:
                            setattr(self, attr, iv)
                            changed = True
                    except Exception:
                        pass
            # Keep submission in sync
            if isinstance(self.state.submission, dict):
                sub = self.state.submission
            if sub.get("home_manager_id") != self.home_manager_id:
                sub["home_manager_id"] = self.home_manager_id
                changed = True
            if sub.get("away_manager_id") != self.away_manager_id:
                sub["away_manager_id"] = self.away_manager_id
                changed = True
            # If we recovered managers, ensure mode is not bot_vs_bot
            if self.home_manager_id or self.away_manager_id:
                new_mode = "manager_vs_manager" if self.home_manager_id and self.away_manager_id else "manager_vs_bot"
                if str(self.state.mode) != new_mode:
                    logger.warning("MATCH_SERVICE recover_manager_ids corrected mode %s->%s match_id=%s", self.state.mode, new_mode, self.state.id)
                    self.state.mode = new_mode
                if sub.get("match_mode") != new_mode:
                    sub["match_mode"] = new_mode
                    changed = True
            self.state.submission = sub
        except Exception:
            logger.exception("MATCH_SERVICE recover_manager_ids failed match_id=%s", getattr(self.state, "id", None))
        return changed

    async def append_events(self, events: list[dict[str, Any]]) -> None:
        if not self.persist:
            return
        for ev in events:
            try:
                await self.db.append_match_event(
                    match_id=self.state.id, seq=ev.get("seq"), minute=ev.get("minute", 0), extra_minute=ev.get("extra_minute", 0), phase=ev.get("phase"),
                    event_type=ev.get("event_type"), team_side=ev.get("team_side"), player_api_id=ev.get("player_api_id"),
                    payload=ev.get("payload") or {}, commentary=ev.get("commentary"), public_payload=ev.get("public_payload") or ev.get("payload") or {},
                )
            except Exception:
                logger.exception("MATCH_SERVICE append_event failed match_id=%s seq=%s", self.state.id, ev.get("seq"))

    async def start_if_setup(self) -> list[dict[str, Any]]:
        """Start the match (emit kickoff) if still in setup. Returns kickoff events."""
        async with self.lock:
            if self.state.status != "setup":
                return []
            if not self.is_setup_complete():
                missing = ", ".join(self.missing_submissions()) or "unknown"
                logger.info("MATCH_SERVICE start blocked - setup incomplete match_id=%s missing=%s", self.state.id, missing)
                return []
            out = self.engine.start()
            if inspect.isawaitable(out):
                out = await out
            await self.append_events(out)
            await self.save()
            return out

    async def start_and_simulate_until_break(self, tick_callback: Callable[[list[dict[str, Any]]], Awaitable[None]] | None = None) -> list[dict[str, Any]]:
        async with self.lock:
            if not self.is_setup_complete():
                missing = ", ".join(self.missing_submissions()) or "unknown"
                logger.info("MATCH_SERVICE start blocked - setup incomplete match_id=%s missing=%s", self.state.id, missing)
                return []
            out = self.engine.start() if self.state.status == "setup" else []
            if inspect.isawaitable(out):
                out = await out
            await self.append_events(out)
            if tick_callback and out:
                try:
                    await tick_callback(out)
                except Exception:
                    logger.exception("MATCH_SERVICE tick_callback failed (start) match_id=%s", self.state.id)
            try:
                if inspect.iscoroutinefunction(getattr(self.engine, "simulate_until_break_or_end", None)):
                    step = await self.engine.simulate_until_break_or_end()
                else:
                    loop = asyncio.get_running_loop()
                    step = await loop.run_in_executor(None, self.engine.simulate_until_break_or_end)
                out.extend(step.events)
                await self.append_events(step.events)
                if tick_callback and step.events:
                    try:
                        await tick_callback(step.events)
                    except Exception:
                        logger.exception("MATCH_SERVICE tick_callback failed (step) match_id=%s", self.state.id)
            except Exception:
                logger.exception("MATCH_SERVICE simulate_until_break_or_end failed match_id=%s", self.state.id)
            await self.save()
            return out

    async def continue_after_break(self, tick_callback: Callable[[list[dict[str, Any]]], Awaitable[None]] | None = None) -> list[dict[str, Any]]:
        async with self.lock:
            try:
                evs = self.engine.resume_after_break()
                if inspect.isawaitable(evs):
                    evs = await evs
            except Exception:
                logger.exception("MATCH_SERVICE resume_after_break failed match_id=%s", self.state.id)
                evs = []
            await self.append_events(evs)
            if tick_callback and evs:
                try:
                    await tick_callback(evs)
                except Exception:
                    logger.exception("MATCH_SERVICE tick_callback failed (resume) match_id=%s", self.state.id)
            try:
                if inspect.iscoroutinefunction(getattr(self.engine, "simulate_until_break_or_end", None)):
                    step = await self.engine.simulate_until_break_or_end()
                else:
                    loop = asyncio.get_running_loop()
                    step = await loop.run_in_executor(None, self.engine.simulate_until_break_or_end)
                evs.extend(step.events)
                await self.append_events(step.events)
                if tick_callback and step.events:
                    try:
                        await tick_callback(step.events)
                    except Exception:
                        logger.exception("MATCH_SERVICE tick_callback failed (continue_step) match_id=%s", self.state.id)
            except Exception:
                logger.exception("MATCH_SERVICE continue simulate failed match_id=%s", self.state.id)
            await self.save()
            return evs

    async def apply_break_actions(self, side: str, substitutions: list[dict[str, Any]] | None = None, tactics_updates: dict[str, Any] | None = None, summary: str | None = None, mark_done: bool = True) -> list[dict[str, Any]]:
        async with self.lock:
            evs: list[dict[str, Any]] = []
            for sub in (substitutions or []):
                evs.append(self.engine.apply_substitution(side, int(sub["off_player_id"]), int(sub["on_player_id"]), reason=sub.get("reason")))
            if tactics_updates or summary:
                # Security: strictly normalize tactics and sanitize summary; drop outcome-manipulation keys
                try:
                    from services.tactics_service import normalize_tactics, sanitize_tactics_summary
                    tactics_updates = normalize_tactics(tactics_updates or {})
                    summary = sanitize_tactics_summary(summary)
                except Exception:
                    tactics_updates = {}
                    summary = None
                evs.append(self.engine.apply_tactical_change(side, tactics_updates or {}, summary=summary))
            if mark_done:
                self.engine.mark_break_decision(side, True)
            await self.append_events(evs)
            await self.save()
            return evs

    async def _decide_ai_actions_for_side(self, side: str) -> dict[str, Any]:
        # Prefer LLM-driven manager decisions for bot sides; fallback to deterministic.
        llm = getattr(self, "llm_service", None)
        if llm is not None and getattr(llm, "enabled", False):
            try:
                actions = await decide_ai_break_actions_llm(self.state, side, llm)
                if isinstance(actions, dict):
                    return actions
            except Exception:
                logger.exception("LLM AI break decision failed side=%s match_id=%s", side, getattr(self.state, "id", None))
        return decide_ai_break_actions(self.state, side)

    async def auto_resolve_ai_sides_if_ready(self) -> list[dict[str, Any]]:
        async with self.lock:
            self.recover_manager_ids()
            evs: list[dict[str, Any]] = []
            if self.home_manager_id is None and not self.state.home_break_decision_done and self.state.pending_break:
                actions = await self._decide_ai_actions_for_side("home")
                for sub in actions.get("substitutions", []):
                    try:
                        evs.append(self.engine.apply_substitution("home", int(sub["off_player_id"]), int(sub["on_player_id"]), reason=sub.get("reason") or "tactical/freshness"))
                    except Exception:
                        pass
                if actions.get("tactics_updates") or actions.get("notes"):
                    try:
                        notes = actions.get("notes") or []
                        base = ", ".join(notes) if notes else "AI tactical adjustment"
                        if actions.get("tactics_updates"):
                            summary = f"AI tactical adjustment ({base})" if notes else "AI tactical adjustment"
                        else:
                            summary = f"AI assessment ({base})"
                        evs.append(self.engine.apply_tactical_change("home", actions.get("tactics_updates") or {}, summary=summary))
                    except Exception:
                        pass
                self.engine.mark_break_decision("home", True)
            if self.away_manager_id is None and not self.state.away_break_decision_done and self.state.pending_break:
                actions = await self._decide_ai_actions_for_side("away")
                for sub in actions.get("substitutions", []):
                    try:
                        evs.append(self.engine.apply_substitution("away", int(sub["off_player_id"]), int(sub["on_player_id"]), reason=sub.get("reason") or "tactical/freshness"))
                    except Exception:
                        pass
                if actions.get("tactics_updates") or actions.get("notes"):
                    try:
                        notes = actions.get("notes") or []
                        base = ", ".join(notes) if notes else "AI tactical adjustment"
                        if actions.get("tactics_updates"):
                            summary = f"AI tactical adjustment ({base})" if notes else "AI tactical adjustment"
                        else:
                            summary = f"AI assessment ({base})"
                        evs.append(self.engine.apply_tactical_change("away", actions.get("tactics_updates") or {}, summary=summary))
                    except Exception:
                        pass
                self.engine.mark_break_decision("away", True)
            if evs:
                await self.append_events(evs)
            await self.save()
            return evs

    def side_submission_complete(self, side: str) -> bool:
        sub = self.state.submission or {}
        return bool(sub.get(f"{side}_lineup_submitted")) and bool(sub.get(f"{side}_tactics_submitted"))

    def is_setup_complete(self) -> bool:
        self.recover_manager_ids()
        # Bots are always complete; humans must submit lineup + tactics
        home_ok = self.home_manager_id is None or self.side_submission_complete("home")
        away_ok = self.away_manager_id is None or self.side_submission_complete("away")
        return home_ok and away_ok

    def missing_submissions(self) -> list[str]:
        self.recover_manager_ids()
        missing = []
        for side, mgr in (("home", self.home_manager_id), ("away", self.away_manager_id)):
            if mgr is None:
                continue
            if not self.side_submission_complete(side):
                missing.append(side)
        return missing

    def is_ready_to_resume(self) -> bool:
        self.recover_manager_ids()
        if self.state.pending_break is None:
            return False
        home_ok = self.state.home_break_decision_done or self.home_manager_id is None
        away_ok = self.state.away_break_decision_done or self.away_manager_id is None
        return home_ok and away_ok

    def break_status(self) -> dict[str, Any]:
        return break_status(self.state)

    async def persist_player_stats(self) -> bool:
        """Persist player match/career stats once. Returns True if persisted now."""
        sub = self.state.submission or {}
        if sub.get("stats_persisted"):
            return False
        if self.state.status != "finished":
            return False
        from engine.report import man_of_the_match
        motm = man_of_the_match(self.state) or {}
        motm_name = motm.get("name")
        comp = sub.get("competition") or self.state.home.team.league_name or "Friendly"
        for side in ("home", "away"):
            team = self.state.team(side)
            opp = self.state.team(self.state.opp_side(side))
            team_goals = team.score
            opp_goals = opp.score
            result = "D"
            if team_goals > opp_goals: result = "W"
            elif team_goals < opp_goals: result = "L"
            clean_sheet = 1 if opp_goals == 0 else 0
            for ps in self.state.player_states.values():
                if ps.team_side != side:
                    continue
                if not (ps.on_pitch or ps.minutes_played > 0 or ps.substituted_in_minute is not None or ps.is_starter):
                    continue
                started = 1 if ps.is_starter else 0
                minutes = int(ps.minutes_played or 0)
                if minutes <= 0 and (ps.on_pitch or ps.is_starter or ps.substituted_in_minute is not None):
                    end_min = int(getattr(self.state, "minute", 90) or 90)
                    if self.state.status == "finished":
                        end_min = max(end_min, 90)
                    end_min = min(max(end_min, 1), 130)
                    if ps.is_starter:
                        start_min = 0
                    elif ps.substituted_in_minute is not None:
                        start_min = max(0, int(ps.substituted_in_minute))
                    else:
                        start_min = 0
                    if ps.substituted_out_minute is not None:
                        out_min = max(start_min, int(ps.substituted_out_minute))
                    elif ps.on_pitch or ps.is_starter or ps.substituted_in_minute is not None:
                        out_min = end_min
                    else:
                        out_min = start_min
                    minutes = max(0, min(end_min, out_min) - start_min)
                    if minutes <= 0 and (ps.on_pitch or ps.is_starter or ps.substituted_in_minute is not None):
                        minutes = max(1, end_min - start_min)
                is_motm = 1 if motm_name and ps.name == motm_name else 0
                cs = 1 if (clean_sheet and ps.position == "GK" and minutes > 0) else 0
                row = {
                    "player_api_id": int(ps.player_api_id),
                    "match_id": self.state.id,
                    "team_api_id": team.team.api_id,
                    "opponent_api_id": opp.team.api_id,
                    "season": None,
                    "competition": comp,
                    "started": started,
                    "minutes_played": minutes,
                    "goals": int(ps.goals or 0),
                    "assists": int(ps.assists or 0),
                    "yellow_cards": int(ps.yellow_cards or 0),
                    "red_cards": 1 if ps.red_card else 0,
                    "clean_sheets": cs,
                    "saves": int(ps.saves or 0),
                    "rating": float(ps.rating or 0.0),
                    "motm": is_motm,
                    "result": result,
                }
                try:
                    await self.db.record_player_match_history(row)
                except Exception:
                    logger.exception("Failed to record player match history player=%s match=%s", ps.player_api_id, self.state.id)
                try:
                    patch = {
                        "name": ps.name,
                        "current_team_api_id": team.team.api_id,
                        "matches_played": 1 if minutes > 0 or ps.on_pitch or ps.substituted_in_minute is not None or ps.is_starter else 0,
                        "starts": started,
                        "minutes_played": minutes,
                        "goals": int(ps.goals or 0),
                        "assists": int(ps.assists or 0),
                        "yellow_cards": int(ps.yellow_cards or 0),
                        "red_cards": 1 if ps.red_card else 0,
                        "clean_sheets": cs,
                        "saves": int(ps.saves or 0),
                        "rating_sum": float(ps.rating or 0.0),
                        "rating_count": 1 if minutes > 0 or ps.is_starter else 0,
                        "potm_awards": is_motm,
                        "rating_progression_entry": {"match_id": self.state.id, "rating": float(ps.rating or 0.0), "date": self.state.public_stats.get("finished_at")},
                    }
                    if patch["matches_played"] or patch["rating_count"]:
                        await self.db.upsert_player_career_stats(int(ps.player_api_id), patch)
                except Exception:
                    logger.exception("Failed to upsert career stats player=%s match=%s", ps.player_api_id, self.state.id)
        sub["stats_persisted"] = True
        await self.save()
        return True

    def report(self) -> dict[str, Any]:
        return full_time_report(self.state)


class MatchService:
    def __init__(self, db: Database, llm_service=None):
        self.db = db
        self.llm_service = llm_service
        self.sessions: dict[str, ActiveMatchSession] = {}

    def _players_from_squad(self, squad: list[dict[str, Any]], team_api_id: int) -> list[Player]:
        out = []
        from engine.models import PlayerAttributes
        for p in squad:
            attrs = p.get("attributes") or {}
            raw_alt = p.get("alt_positions") or p.get("alternative_positions") or p.get("secondary_positions") or []
            if isinstance(raw_alt, str):
                raw_alt = [x.strip() for x in raw_alt.split(",") if x.strip()]
            alt_positions = [str(x).strip() for x in raw_alt if str(x).strip()] if isinstance(raw_alt, list) else []
            out.append(Player(
                api_id=int(p.get("api_id") or p.get("id") or 0),
                name=p.get("name") or "Unknown",
                team_api_id=team_api_id,
                position=(p.get("position") or "MID").upper(),
                detailed_position=p.get("detailed_position"),
                alt_positions=alt_positions,
                number=p.get("number"),
                nationality=p.get("nationality"),
                age=p.get("age"),
                photo=p.get("photo"),
                injured=bool(p.get("injured", False)),
                attributes=PlayerAttributes.from_dict(attrs),
            ))
        return out

    async def create_session(self, *, guild_id: int | None, channel_id: int | None, mode: str,
                             home_team: dict[str, Any], away_team: dict[str, Any], home_squad: list[dict[str, Any]], away_squad: list[dict[str, Any]],
                             home_lineup: Lineup | None = None, away_lineup: Lineup | None = None,
                             home_tactics: dict[str, Any] | None = None, away_tactics: dict[str, Any] | None = None,
                             home_manager_id: int | None = None, away_manager_id: int | None = None,
                             home_custom_players: list[dict[str, Any]] | None = None, away_custom_players: list[dict[str, Any]] | None = None,
                             season_id: str | None = None, fixture_id: int | None = None, league_key: str | None = None, competition_type: str = "friendly",
                             matchday: int | None = None) -> ActiveMatchSession:
        import logging
        _log = logging.getLogger(__name__)
        rng = random.Random()
        ht = Team(api_id=int(home_team["api_id"]), name=home_team.get("name", "Home"), league_id=home_team.get("league_id"), league_name=home_team.get("league_name"), country=home_team.get("country"), logo=home_team.get("logo"), short_name=home_team.get("short_name") or home_team.get("code"))
        at = Team(api_id=int(away_team["api_id"]), name=away_team.get("name", "Away"), league_id=away_team.get("league_id"), league_name=away_team.get("league_name"), country=away_team.get("country"), logo=away_team.get("logo"), short_name=away_team.get("short_name") or away_team.get("code"))
        from services.lineup_service import auto_build_lineup

        # Normalize mode against manager IDs to avoid silent bot-vs-bot drift
        if home_manager_id is not None:
            try: home_manager_id = int(home_manager_id)
            except Exception: home_manager_id = None
        if away_manager_id is not None:
            try: away_manager_id = int(away_manager_id)
            except Exception: away_manager_id = None
        if home_manager_id is not None and home_manager_id <= 0: home_manager_id = None
        if away_manager_id is not None and away_manager_id <= 0: away_manager_id = None
        if home_manager_id and away_manager_id and int(home_manager_id) == int(away_manager_id):
            logger.warning("create_session: same manager on both sides (%s) - dropping away manager", home_manager_id)
            away_manager_id = None
        expected_mode = "bot_vs_bot"
        if home_manager_id and away_manager_id:
            expected_mode = "manager_vs_manager"
        elif home_manager_id or away_manager_id:
            expected_mode = "manager_vs_bot"
        if str(mode or "") != expected_mode:
            logger.warning("create_session: mode corrected %s -> %s (home_mgr=%s away_mgr=%s)", mode, expected_mode, home_manager_id, away_manager_id)
            mode = expected_mode

        home_needs_human = home_manager_id is not None and home_lineup is None
        away_needs_human = away_manager_id is not None and away_lineup is None

        # For human managers, build a temporary internal placeholder ONLY for engine init.
        # It is never exposed and the match cannot start until the manager submits a real lineup.
        if home_lineup is not None:
            hl = home_lineup
        elif home_needs_human:
            hl = auto_build_lineup(ht.api_id, ht.name, home_squad, "4-3-3")
        else:
            hl = generate_ai_lineup(ht.api_id, ht.name, home_squad, rng)
        if away_lineup is not None:
            al = away_lineup
        elif away_needs_human:
            al = auto_build_lineup(at.api_id, at.name, away_squad, "4-3-3")
        else:
            al = generate_ai_lineup(at.api_id, at.name, away_squad, rng)

        def _lu_diag(label: str, lu: Lineup):
            try:
                ids = [int(e.player_api_id) for e in (lu.starters or [])]
                names = [str(e.name).strip().lower() for e in (lu.starters or [])]
                dup_ids = [x for i, x in enumerate(ids) if x in ids[:i]]
                dup_names = [x for i, x in enumerate(names) if x and x in names[:i]]
                _log.info("SESSION_LINEUP %s formation=%s starters=%s bench=%s dup_ids=%s dup_names=%s", label, lu.formation, len(lu.starters or []), len(lu.bench or []), dup_ids[:5], dup_names[:5])
            except Exception:
                _log.exception("SESSION_LINEUP diag failed %s", label)
        _lu_diag(f"home:{ht.name}", hl)
        _lu_diag(f"away:{at.name}", al)

        htac = home_tactics or (generate_ai_tactics(rng) if home_manager_id is None else default_tactics())
        atac = away_tactics or (generate_ai_tactics(rng) if away_manager_id is None else default_tactics())
        home_players = self._players_from_squad(home_squad, ht.api_id) + self._players_from_squad(home_custom_players or [], ht.api_id)
        away_players = self._players_from_squad(away_squad, at.api_id) + self._players_from_squad(away_custom_players or [], at.api_id)
        # Load morale (persistent, game-logic controlled). Default 50 for missing.
        morale_map: dict[int, int] = {}
        try:
            from services.morale_service import MoraleService
            ms = MoraleService(self.db)
            all_ids = [int(p.api_id) for p in (home_players + away_players) if getattr(p, "api_id", None)]
            morale_rows = await ms.get_many(all_ids)
            morale_map = {int(pid): int((row or {}).get("morale", 50)) for pid, row in morale_rows.items()}
        except Exception:
            _log.exception("Failed to load morale map for match; defaulting to neutral")
            morale_map = {}
        use_llm_engine = bool(getattr(self.llm_service, "enabled", False))
        if use_llm_engine:
            from engine.llm_match_engine import LLMMatchEngine
            engine = LLMMatchEngine.initialize(
                match_id=new_match_id(), guild_id=guild_id, channel_id=channel_id, mode=mode,
                home_team=ht, away_team=at, home_lineup=hl, away_lineup=al,
                home_tactics=htac, away_tactics=atac,
                home_players=home_players, away_players=away_players,
                llm_service=self.llm_service,
                season_id=season_id, fixture_id=fixture_id, matchday=matchday, league_key=league_key, competition_type=competition_type,
                morale_map=morale_map,
            )
        else:
            engine = MatchEngine.initialize(
                match_id=new_match_id(), guild_id=guild_id, channel_id=channel_id, mode=mode,
                home_team=ht, away_team=at, home_lineup=hl, away_lineup=al,
                home_tactics=htac, away_tactics=atac,
                home_players=home_players, away_players=away_players,
                season_id=season_id, fixture_id=fixture_id, matchday=matchday, league_key=league_key, competition_type=competition_type,
                morale_map=morale_map,
            )
        session = ActiveMatchSession(state=engine.state, engine=engine, db=self.db, home_manager_id=home_manager_id, away_manager_id=away_manager_id)
        # Season/competition linkage
        session.state.season_id = season_id
        session.state.fixture_id = fixture_id
        session.state.matchday = matchday
        session.state.league_key = league_key
        session.state.competition_type = competition_type or "friendly"
        # Submission / setup tracking
        sub = session.state.submission
        sub.setdefault("competition", "League" if competition_type == "league" else "Friendly")
        sub.setdefault("match_type", "League" if competition_type == "league" else "Friendly")
        sub["match_mode"] = mode
        sub["home_manager_id"] = home_manager_id
        sub["away_manager_id"] = away_manager_id
        if matchday is not None:
            sub["matchday"] = matchday
        if fixture_id is not None:
            sub["fixture_id"] = fixture_id
        sub["home_team_name"] = ht.name
        sub["away_team_name"] = at.name
        sub.setdefault("stadium", home_team.get("venue_name") or home_team.get("venue") or f"{ht.name} Stadium")
        sub.setdefault("timeout_policy", "cancel")  # configurable: cancel | forfeit | admin
        sub.setdefault("home_lineup_submitted", not home_needs_human)
        sub.setdefault("away_lineup_submitted", not away_needs_human)
        sub.setdefault("home_tactics_submitted", home_manager_id is None)
        sub.setdefault("away_tactics_submitted", away_manager_id is None)
        sub.setdefault("home_submitted_at", None)
        sub.setdefault("away_submitted_at", None)
        sub.setdefault("deadline_at", None)
        sub.setdefault("initial_deadline_seconds", 20 * 60)
        sub.setdefault("extension_seconds", 10 * 60)
        sub.setdefault("stats_persisted", False)
        if use_llm_engine:
            sub["engine_type"] = "llm"
        self.sessions[engine.state.id] = session
        await session.save()
        return session

    def get(self, match_id: str) -> ActiveMatchSession | None:
        return self.sessions.get(match_id)

    async def load_from_db(self, match_id: str) -> ActiveMatchSession | None:
        if match_id in self.sessions:
            return self.sessions[match_id]
        row = await self.db.get_match(match_id)
        if not row:
            return None
        state = MatchState.from_dict(self.db.loads(row["state_json"]))
        sub = state.submission or {}
        use_llm_engine = str(sub.get("engine_type") or "") == "llm" and bool(getattr(self.llm_service, "enabled", False))
        if use_llm_engine:
            from engine.llm_match_engine import LLMMatchEngine
            engine = LLMMatchEngine(state, llm_service=self.llm_service)
        else:
            engine = MatchEngine(state)
        home_manager_id = None
        away_manager_id = None
        try:
            participants = await self.db.get_match_participants(match_id)
            for part in participants:
                pd = dict(part)
                side = pd.get("side")
                uid = pd.get("manager_user_id")
                is_bot = bool(pd.get("is_bot"))
                if side == "home":
                    home_manager_id = int(uid) if uid is not None and not is_bot else None
                elif side == "away":
                    away_manager_id = int(uid) if uid is not None and not is_bot else None
        except Exception:
            logger.exception("MATCH_SERVICE failed to load participants match_id=%s", match_id)
        # Fallback to submission/state hints when participants are missing or stale
        try:
            sub0 = state.submission if isinstance(state.submission, dict) else {}
            mode0 = str(sub0.get("match_mode") or state.mode or "")
            if home_manager_id is None:
                raw = sub0.get("home_manager_id")
                if raw is not None:
                    try:
                        iv = int(raw)
                        if iv > 0 and mode0 in ("manager_vs_bot", "manager_vs_manager"):
                            home_manager_id = iv
                    except Exception:
                        pass
            if away_manager_id is None:
                raw = sub0.get("away_manager_id")
                if raw is not None:
                    try:
                        iv = int(raw)
                        if iv > 0 and mode0 in ("manager_vs_bot", "manager_vs_manager"):
                            away_manager_id = iv
                    except Exception:
                        pass
        except Exception:
            pass
        # Normalize mode vs recovered manager IDs
        try:
            if home_manager_id or away_manager_id:
                correct_mode = "manager_vs_manager" if home_manager_id and away_manager_id else "manager_vs_bot"
                if str(state.mode) != correct_mode:
                    logger.warning("MATCH_SERVICE load_from_db corrected mode %s->%s match_id=%s", state.mode, correct_mode, match_id)
                    state.mode = correct_mode
        except Exception:
            pass
        session = ActiveMatchSession(state=state, engine=engine, db=self.db, home_manager_id=home_manager_id, away_manager_id=away_manager_id)
        # Keep submission context in sync for LLM engine / restart recovery
        try:
            sub = session.state.submission or {}
            sub.setdefault("match_mode", session.state.mode)
            sub["home_manager_id"] = home_manager_id
            sub["away_manager_id"] = away_manager_id
            if session.state.matchday is not None:
                sub.setdefault("matchday", session.state.matchday)
            sub.setdefault("home_team_name", session.state.home.team.name)
            sub.setdefault("away_team_name", session.state.away.team.name)
            session.state.submission = sub
        except Exception:
            pass
        self.sessions[match_id] = session
        return session
