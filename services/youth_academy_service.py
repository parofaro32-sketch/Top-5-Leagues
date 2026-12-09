from __future__ import annotations

import json
import logging
import random
import uuid
from typing import Any

from db.database import Database, utc_now_iso

logger = logging.getLogger(__name__)

ACADEMY_LEVELS = {
    1: {"capacity": 8, "upgrade_cost": 0, "dev_mult": 1.00, "scout_quality": 1.00, "label": "Basic"},
    2: {"capacity": 10, "upgrade_cost": 5_000_000, "dev_mult": 1.05, "scout_quality": 1.05, "label": "Improved"},
    3: {"capacity": 12, "upgrade_cost": 12_000_000, "dev_mult": 1.10, "scout_quality": 1.10, "label": "Advanced"},
    4: {"capacity": 14, "upgrade_cost": 25_000_000, "dev_mult": 1.16, "scout_quality": 1.15, "label": "Elite"},
    5: {"capacity": 16, "upgrade_cost": 45_000_000, "dev_mult": 1.22, "scout_quality": 1.20, "label": "World Class"},
}

SCOUTING_REGIONS = {
    "local": {"cost": 250_000, "label": "Local", "quality_bonus": 0.0},
    "national": {"cost": 500_000, "label": "National", "quality_bonus": 0.01},
    "europe": {"cost": 1_000_000, "label": "Europe", "quality_bonus": 0.02},
    "south_america": {"cost": 1_200_000, "label": "South America", "quality_bonus": 0.02},
    "africa": {"cost": 900_000, "label": "Africa", "quality_bonus": 0.015},
    "asia": {"cost": 900_000, "label": "Asia", "quality_bonus": 0.015},
    "worldwide": {"cost": 2_000_000, "label": "Worldwide", "quality_bonus": 0.03},
}

TRAINING_FOCUSES = {
    "balanced": "Balanced",
    "technical": "Technical",
    "attacking": "Attacking",
    "defensive": "Defensive",
    "physical": "Physical",
}

FIRST_NAMES = [
    "Luca","Mateo","Noah","Leo","Elias","Jonas","Hugo","Louis","Theo","Arthur","Milan","Finn","Oscar","Sami","Amir","Yusuf","Daniel","Alex",
    "Samuel","Gabriel","Rafael","Diego","Lucas","Nico","Marco","Enzo","Ivan","Adrian","Tomas","Bruno","Kai","Rayan","Ibrahim","Omar","Kenji",
    "Haruto","Minho","Aiden","Jayden","Malik","Kofi","Emeka","Tariq","Zane","Joel","Felix","Victor","Arman","Dario","Nils"
]
LAST_NAMES = [
    "Silva","Santos","Ferreira","Costa","Mendes","Rossi","Bianchi","Moretti","Dubois","Laurent","Martin","Novak","Horvat","Kowalski","Nowak",
    "Petrov","Ivanov","Haddad","Rahman","Diallo","Mensah","Okafor","Ndlovu","Kim","Tanaka","Suzuki","Park","Singh","Khan","Ali","Hassan",
    "Johnson","Williams","Brown","Taylor","Anderson","Muller","Schmidt","Weber","Fischer","Johansson","Lindgren","Sato","Yamada","Moreno",
    "Alvarez","Romero","Vega","Rojas","Castro","Benitez"
]
NATIONALITIES = [
    "England","France","Spain","Germany","Italy","Portugal","Netherlands","Belgium","Brazil","Argentina","Uruguay","Colombia","Mexico","USA",
    "Nigeria","Ghana","Senegal","Morocco","Egypt","Japan","South Korea","Croatia","Serbia","Poland","Denmark","Sweden","Norway","Ireland"
]

POS_POOLS = ["GK","DEF","DEF","MID","MID","MID","FWD","FWD"]
ALT_MAP = {
    "GK": [],
    "DEF": ["LB","RB","CB","DM"],
    "MID": ["CM","AM","DM","LW","RW"],
    "FWD": ["ST","LW","RW","AM"],
}


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


class YouthAcademyService:
    def __init__(self, db: Database):
        self.db = db

    async def ensure_academy(self, season_id: str, team_api_id: int) -> dict[str, Any]:
        row = await self.db.fetchone("SELECT * FROM youth_academies WHERE season_id=? AND team_api_id=?", (str(season_id), int(team_api_id)))
        if row:
            return dict(row)
        now = utc_now_iso()
        await self.db.execute(
            """INSERT OR IGNORE INTO youth_academies(season_id,team_api_id,level,capacity,coaching,scouting_level,balance,last_intake_at,last_dev_tick_at,meta_json,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (str(season_id), int(team_api_id), 1, 8, 1, 1, 0, None, None, json.dumps({}), now),
        )
        row = await self.db.fetchone("SELECT * FROM youth_academies WHERE season_id=? AND team_api_id=?", (str(season_id), int(team_api_id)))
        return dict(row) if row else {"season_id": str(season_id), "team_api_id": int(team_api_id), "level": 1, "capacity": 8}

    async def get_academy(self, season_id: str, team_api_id: int) -> dict[str, Any]:
        return await self.ensure_academy(season_id, team_api_id)

    async def list_youth_players(self, season_id: str, team_api_id: int, *, include_all: bool = False) -> list[dict[str, Any]]:
        if include_all:
            rows = await self.db.fetchall(
                "SELECT * FROM youth_players WHERE season_id=? AND team_api_id=? ORDER BY status ASC, overall DESC, age ASC, name ASC",
                (str(season_id), int(team_api_id)),
            )
        else:
            rows = await self.db.fetchall(
                "SELECT * FROM youth_players WHERE season_id=? AND team_api_id=? AND status='academy' ORDER BY overall DESC, age ASC, name ASC",
                (str(season_id), int(team_api_id)),
            )
        return [dict(r) for r in rows]

    def _new_player_api_id(self) -> int:
        # 80,000,000+ range to avoid collisions with real player IDs
        return 80_000_000 + random.randint(1, 9_999_999)

    async def _unique_player_api_id(self) -> int:
        for _ in range(30):
            pid = self._new_player_api_id()
            row = await self.db.fetchone("SELECT 1 FROM youth_players WHERE player_api_id=? LIMIT 1", (pid,))
            if row:
                continue
            row2 = await self.db.fetchone("SELECT 1 FROM players WHERE api_id=? LIMIT 1", (pid,))
            if row2:
                continue
            return pid
        raise RuntimeError("Failed to generate unique youth player id")

    def _generate_name(self, rng: random.Random) -> str:
        return f"{rng.choice(FIRST_NAMES)} {rng.choice(LAST_NAMES)}"

    def _generate_player(self, rng: random.Random, *, region: str, academy_level: int) -> dict[str, Any]:
        age = rng.randint(15, 18)
        pos = rng.choice(POS_POOLS)
        alt = []
        pool = [p for p in ALT_MAP.get(pos, []) if p != pos]
        if pool and rng.random() < 0.55:
            alt = [rng.choice(pool)]
            if rng.random() < 0.15 and len(pool) > 1:
                extra = rng.choice([x for x in pool if x not in alt])
                alt.append(extra)

        # Realistic distribution: most modest, few elite
        roll = rng.random()
        if roll < 0.60:
            potential = rng.uniform(62, 74)
        elif roll < 0.90:
            potential = rng.uniform(74, 82)
        elif roll < 0.985:
            potential = rng.uniform(82, 88)
        else:
            potential = rng.uniform(88, 93)  # rare wonderkid

        # Region/academy give small nudge, not guarantees
        potential += SCOUTING_REGIONS.get(region, {}).get("quality_bonus", 0.0) * 100 * 0.15
        potential += max(0, int(academy_level) - 1) * 0.3
        potential = _clamp(potential, 60, 94)

        base_ovr = rng.uniform(45, 58) + (age - 15) * rng.uniform(1.5, 3.0)
        base_ovr = _clamp(base_ovr, 45, min(68, potential - 5))
        dev_rate = rng.uniform(0.85, 1.25)
        height = 185 if pos == "GK" else (183 if pos == "DEF" else (179 if pos == "MID" else 180))
        height += rng.randint(-6, 6)
        foot = rng.choice(["Right", "Right", "Right", "Left", "Both"])

        # Simple attribute set compatible with engine attributes
        def a(base):
            return int(_clamp(base + rng.randint(-8, 8), 25, 75))
        attrs = {
            "passing": a(base_ovr),
            "shooting": a(base_ovr - (8 if pos == "GK" else 0)),
            "finishing": a(base_ovr - (5 if pos in {"DEF", "GK"} else 0)),
            "dribbling": a(base_ovr),
            "pace": a(base_ovr),
            "acceleration": a(base_ovr),
            "strength": a(base_ovr),
            "stamina": a(base_ovr + 5),
            "positioning": a(base_ovr),
            "tackling": a(base_ovr - (5 if pos == "FWD" else 0)),
            "interceptions": a(base_ovr - (5 if pos == "FWD" else 0)),
            "defensive_awareness": a(base_ovr - (8 if pos == "FWD" else 0)),
            "creativity": a(base_ovr),
            "crossing": a(base_ovr),
            "heading": a(base_ovr),
            "goalkeeping": a(55 if pos == "GK" else 10),
            "decision_making": a(base_ovr),
            "composure": a(base_ovr - 2),
        }

        return {
            "name": self._generate_name(rng),
            "age": age,
            "dob": f"{2026 - age}-{rng.randint(1,12):02d}-{rng.randint(1,28):02d}",
            "nationality": rng.choice(NATIONALITIES),
            "position": pos,
            "alt_positions": alt,
            "overall": round(base_ovr, 1),
            "potential": round(potential, 1),
            "height_cm": height,
            "weight_kg": rng.randint(62, 86),
            "preferred_foot": foot,
            "attributes": attrs,
            "development_rate": round(dev_rate, 3),
            "personality": rng.choice(["Ambitious", "Professional", "Calm", "Driven", "Resilient", "Confident"]),
        }

    def _generate_fair_prospect(self, rng: random.Random, *, academy_level: int = 1) -> dict[str, Any]:
        """Generate a fair, no-bias random youth prospect (for scouting/camp seeding)."""
        age = rng.randint(15, 18)
        pos = rng.choice(POS_POOLS)
        alt = []
        pool = [p for p in ALT_MAP.get(pos, []) if p != pos]
        if pool and rng.random() < 0.55:
            alt = [rng.choice(pool)]
            if rng.random() < 0.15 and len(pool) > 1:
                extra = rng.choice([x for x in pool if x not in alt])
                alt.append(extra)

        # Fair/no-bias ranges: OVR and POT are random within bounded ranges.
        base_ovr = rng.uniform(52.0, 68.0)
        # small academy level effect only (not team bias) - keep mild
        base_ovr += max(0, int(academy_level) - 1) * 0.3
        base_ovr = float(_clamp(base_ovr, 52.0, 70.0))
        potential = rng.uniform(max(base_ovr + 4.0, 65.0), 88.0)
        potential = float(_clamp(potential, 65.0, 90.0))

        height = rng.randint(165, 198)
        if pos == "GK":
            height = rng.randint(182, 200)
        foot = rng.choice(["right", "right", "right", "left", "both"])
        dev_rate = rng.uniform(0.85, 1.25)

        def a(v: float) -> int:
            return int(_clamp(v + rng.uniform(-4, 4), 35, 92))

        attrs = {
            "passing": a(base_ovr),
            "shooting": a(base_ovr),
            "finishing": a(base_ovr - (5 if pos in {"DEF", "GK"} else 0)),
            "dribbling": a(base_ovr),
            "pace": a(base_ovr),
            "acceleration": a(base_ovr),
            "strength": a(base_ovr),
            "stamina": a(base_ovr + 4),
            "positioning": a(base_ovr),
            "tackling": a(base_ovr - (4 if pos == "FWD" else 0)),
            "interceptions": a(base_ovr - (4 if pos == "FWD" else 0)),
            "defensive_awareness": a(base_ovr - (6 if pos == "FWD" else 0)),
            "creativity": a(base_ovr),
            "crossing": a(base_ovr),
            "heading": a(base_ovr),
            "goalkeeping": a(55 if pos == "GK" else 10),
            "decision_making": a(base_ovr),
            "composure": a(base_ovr - 1),
        }

        return {
            "name": self._generate_name(rng),
            "age": age,
            "dob": f"{2026 - age}-{rng.randint(1,12):02d}-{rng.randint(1,28):02d}",
            "nationality": rng.choice(NATIONALITIES),
            "position": pos,
            "alt_positions": alt,
            "overall": round(base_ovr, 1),
            "potential": round(potential, 1),
            "height_cm": height,
            "weight_kg": rng.randint(62, 86),
            "preferred_foot": foot,
            "attributes": attrs,
            "development_rate": round(dev_rate, 3),
            "personality": rng.choice(["Ambitious", "Professional", "Calm", "Driven", "Resilient", "Confident"]),
        }

    async def seed_team_prospects(self, *, season_id: str, team_api_id: int, count: int = 5, source: str = "youth_camp_seed") -> dict[str, Any]:
        """Create N fair random prospects for a team (no bias). Skips duplicates by generated identity."""
        season_id = str(season_id)
        team_api_id = int(team_api_id)
        count = max(1, min(int(count), 25))
        created: list[dict[str, Any]] = []
        existing_rows = await self.db.fetchall(
            "SELECT name, player_api_id FROM youth_players WHERE season_id=? AND team_api_id=?",
            (season_id, team_api_id),
        )
        existing_names = {str((dict(r) if r else {}).get("name") or "").strip().lower() for r in (existing_rows or [])}
        existing_ids = {int((dict(r) if r else {}).get("player_api_id") or 0) for r in (existing_rows or [])}

        for i in range(count):
            # unique RNG per prospect
            rng = random.Random(f"{season_id}:{team_api_id}:{source}:{uuid.uuid4().hex}:{i}")
            gen = None
            # ensure unique name within team batch
            for _ in range(20):
                cand = self._generate_fair_prospect(rng, academy_level=1)
                nm = str(cand.get("name") or "").strip().lower()
                if nm and nm not in existing_names:
                    gen = cand
                    existing_names.add(nm)
                    break
            if gen is None:
                continue

            player_api_id = await self._unique_player_api_id()
            while player_api_id in existing_ids:
                player_api_id = await self._unique_player_api_id()
            existing_ids.add(player_api_id)

            now = utc_now_iso()
            pot = float(gen["potential"])
            reveal_low = max(60.0, round(pot - rng.uniform(4, 8), 1))
            reveal_high = min(94.0, round(pot + rng.uniform(4, 8), 1))
            await self.db.execute(
                """INSERT INTO youth_players(
                    player_api_id,season_id,team_api_id,name,age,dob,nationality,position,alt_positions,overall,potential,
                    revealed_potential_low,revealed_potential_high,scouting_stage,height_cm,weight_kg,preferred_foot,
                    attributes_json,training_focus,development_progress,development_rate,personality,status,matches_played,goals,assists,created_at,updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    int(player_api_id), season_id, team_api_id, gen["name"], int(gen["age"]), gen["dob"], gen["nationality"], gen["position"],
                    json.dumps(gen["alt_positions"]), float(gen["overall"]), float(gen["potential"]),
                    reveal_low, reveal_high, "initial",
                    int(gen["height_cm"]), int(gen["weight_kg"]), gen["preferred_foot"],
                    json.dumps(gen["attributes"]), "balanced", 0.0, float(gen["development_rate"]), gen["personality"], "academy",
                    0, 0, 0, now, now,
                ),
            )
            created.append({"player_api_id": player_api_id, "name": gen["name"], "age": gen["age"], "position": gen["position"], "overall": gen["overall"], "potential_low": reveal_low, "potential_high": reveal_high})
        return {"ok": True, "created": created, "count": len(created), "team_api_id": team_api_id}

    async def seed_all_teams_prospects(self, *, season_id: str, count_per_team: int = 5) -> dict[str, Any]:
        """Seed fair random prospects for every team in the season (and ensure academy rows)."""
        season_id = str(season_id)
        count_per_team = max(1, min(int(count_per_team), 10))
        team_rows = await self.db.fetchall("SELECT team_api_id, team_name FROM season_teams WHERE season_id=? ORDER BY team_name ASC", (season_id,))
        if not team_rows:
            # fallback to teams table
            team_rows = await self.db.fetchall("SELECT api_id AS team_api_id, name AS team_name FROM teams ORDER BY name ASC")
        total = 0
        per_team: list[dict[str, Any]] = []
        for tr in team_rows:
            td = dict(tr)
            tid = int(td.get("team_api_id") or 0)
            if not tid:
                continue
            try:
                await self.ensure_academy(season_id, tid)
            except Exception:
                pass
            res = await self.seed_team_prospects(season_id=season_id, team_api_id=tid, count=count_per_team)
            n = int(res.get("count") or 0)
            total += n
            per_team.append({"team_api_id": tid, "team_name": td.get("team_name"), "count": n})
        return {"ok": True, "teams": len(per_team), "total_created": total, "per_team": per_team}

    async def scout_player(self, *, season_id: str, team_api_id: int, user_id: int | None, region: str = "local") -> dict[str, Any]:
        season_id = str(season_id)
        team_api_id = int(team_api_id)
        region = str(region or "local").lower()
        if region not in SCOUTING_REGIONS:
            region = "local"
        cost = int(SCOUTING_REGIONS[region]["cost"])

        # Pre-generate player outside DB transaction to keep lock time short.
        rng = random.Random(uuid.uuid4().hex)
        gen = self._generate_player(rng, region=region, academy_level=1)

        async with self.db.transaction():
            academy = await self.ensure_academy(season_id, team_api_id)
            # Recompute generation with actual academy level (cheap, deterministic enough not needed; just use level).
            gen = self._generate_player(rng, region=region, academy_level=int(academy.get("level") or 1))

            count_row = await self.db.fetchone(
                "SELECT COUNT(*) AS c FROM youth_players WHERE season_id=? AND team_api_id=? AND status='academy'",
                (season_id, team_api_id),
            )
            academy_count = int((dict(count_row) if count_row else {}).get("c") or 0)
            if academy_count >= int(academy.get("capacity") or 8):
                return {"ok": False, "reason": "academy_full"}

            st = await self.db.fetchone("SELECT * FROM season_teams WHERE season_id=? AND team_api_id=?", (season_id, team_api_id))
            if not st:
                return {"ok": False, "reason": "season_team_not_found"}
            std = dict(st)
            budget = int(std.get("transfer_budget") or 0)
            if budget < cost:
                return {"ok": False, "reason": "insufficient_funds", "cost": cost, "budget": budget}

            await self.db.execute(
                "UPDATE season_teams SET transfer_budget = COALESCE(transfer_budget,0) - ?, updated_at=? WHERE season_id=? AND team_api_id=?",
                (cost, utc_now_iso(), season_id, team_api_id),
            )

            player_api_id = await self._unique_player_api_id()
            now = utc_now_iso()

            pot = float(gen["potential"])
            reveal_low = max(60.0, round(pot - rng.uniform(4, 8), 1))
            reveal_high = min(94.0, round(pot + rng.uniform(4, 8), 1))

            await self.db.execute(
                """INSERT INTO youth_players(
                    player_api_id,season_id,team_api_id,name,age,dob,nationality,position,alt_positions,overall,potential,
                    revealed_potential_low,revealed_potential_high,scouting_stage,height_cm,weight_kg,preferred_foot,
                    attributes_json,training_focus,development_progress,development_rate,personality,status,matches_played,goals,assists,created_at,updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    int(player_api_id), season_id, team_api_id, gen["name"], int(gen["age"]), gen["dob"], gen["nationality"], gen["position"],
                    json.dumps(gen["alt_positions"]), float(gen["overall"]), float(gen["potential"]),
                    reveal_low, reveal_high, "initial",
                    int(gen["height_cm"]), int(gen["weight_kg"]), gen["preferred_foot"],
                    json.dumps(gen["attributes"]), "balanced", 0.0, float(gen["development_rate"]), gen["personality"], "academy",
                    0, 0, 0, now, now,
                ),
            )
            yp_row = await self.db.fetchone("SELECT * FROM youth_players WHERE player_api_id=?", (int(player_api_id),))
            yp = dict(yp_row) if yp_row else {"player_api_id": player_api_id, **gen}

            await self.db.execute(
                """INSERT INTO youth_scouting_jobs(season_id,team_api_id,user_id,region,stage,status,cost,target_youth_player_id,result_json,created_at,completes_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (season_id, team_api_id, user_id, region, "initial", "completed", cost, int(yp.get("id") or 0), json.dumps({"player_api_id": player_api_id}), now, now, now),
            )

        return {"ok": True, "player": yp, "cost": cost, "region": region, "stage": "initial"}

    async def scout_existing(self, *, season_id: str, team_api_id: int, user_id: int | None, youth_player_id: int) -> dict[str, Any]:
        season_id = str(season_id); team_api_id = int(team_api_id); youth_player_id = int(youth_player_id)
        async with self.db.transaction():
            row = await self.db.fetchone("SELECT * FROM youth_players WHERE id=? AND season_id=? AND team_api_id=? AND status='academy'", (youth_player_id, season_id, team_api_id))
            if not row:
                return {"ok": False, "reason": "not_found"}
            yp = dict(row)
            stage = str(yp.get("scouting_stage") or "unscouted")
            if stage == "detailed":
                return {"ok": True, "player": yp, "already_detailed": True, "cost": 0}

            cost = 350_000 if stage == "unscouted" else 200_000
            st = await self.db.fetchone("SELECT * FROM season_teams WHERE season_id=? AND team_api_id=?", (season_id, team_api_id))
            if not st:
                return {"ok": False, "reason": "season_team_not_found"}
            std = dict(st)
            budget = int(std.get("transfer_budget") or 0)
            if budget < cost:
                return {"ok": False, "reason": "insufficient_funds", "cost": cost, "budget": budget}
            now = utc_now_iso()
            await self.db.execute(
                "UPDATE season_teams SET transfer_budget = COALESCE(transfer_budget,0) - ?, updated_at=? WHERE season_id=? AND team_api_id=?",
                (cost, now, season_id, team_api_id),
            )

            pot = float(yp.get("potential") or 70)
            rng = random.Random(f"{yp.get('player_api_id')}:{now}:{uuid.uuid4().hex}")
            if stage == "unscouted":
                low = max(60.0, round(pot - rng.uniform(4, 8), 1))
                high = min(94.0, round(pot + rng.uniform(4, 8), 1))
                new_stage = "initial"
            else:
                low = max(60.0, round(pot - rng.uniform(1.5, 3.5), 1))
                high = min(94.0, round(pot + rng.uniform(1.5, 3.5), 1))
                new_stage = "detailed"
            await self.db.execute(
                "UPDATE youth_players SET revealed_potential_low=?, revealed_potential_high=?, scouting_stage=?, updated_at=? WHERE id=?",
                (low, high, new_stage, now, youth_player_id),
            )
            await self.db.execute(
                """INSERT INTO youth_scouting_jobs(season_id,team_api_id,user_id,region,stage,status,cost,target_youth_player_id,result_json,created_at,completes_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (season_id, team_api_id, user_id, "existing", new_stage, "completed", cost, youth_player_id, json.dumps({"new_stage": new_stage}), now, now, now),
            )
            row2 = await self.db.fetchone("SELECT * FROM youth_players WHERE id=?", (youth_player_id,))
            player = dict(row2) if row2 else yp
        return {"ok": True, "player": player, "cost": cost, "stage": new_stage}

    async def set_training_focus(self, *, season_id: str, team_api_id: int, youth_player_id: int, focus: str) -> dict[str, Any]:
        focus = str(focus or "balanced").lower().strip()
        if focus not in TRAINING_FOCUSES:
            return {"ok": False, "reason": "invalid_focus"}
        row = await self.db.fetchone("SELECT * FROM youth_players WHERE id=? AND season_id=? AND team_api_id=? AND status='academy'", (int(youth_player_id), str(season_id), int(team_api_id)))
        if not row:
            return {"ok": False, "reason": "not_found"}
        await self.db.execute("UPDATE youth_players SET training_focus=?, updated_at=? WHERE id=?", (focus, utc_now_iso(), int(youth_player_id)))
        d = dict(row); d["training_focus"] = focus
        return {"ok": True, "player": d}

    async def upgrade_academy(self, *, season_id: str, team_api_id: int) -> dict[str, Any]:
        season_id = str(season_id); team_api_id = int(team_api_id)
        async with self.db.transaction():
            ac = await self.ensure_academy(season_id, team_api_id)
            level = int(ac.get("level") or 1)
            if level >= 5:
                return {"ok": False, "reason": "max_level", "academy": ac}
            next_level = level + 1
            cost = int(ACADEMY_LEVELS[next_level]["upgrade_cost"])
            st = await self.db.fetchone("SELECT * FROM season_teams WHERE season_id=? AND team_api_id=?", (season_id, team_api_id))
            if not st:
                return {"ok": False, "reason": "season_team_not_found"}
            std = dict(st)
            budget = int(std.get("transfer_budget") or 0)
            if budget < cost:
                return {"ok": False, "reason": "insufficient_funds", "cost": cost, "budget": budget}
            now = utc_now_iso()
            await self.db.execute(
                "UPDATE season_teams SET transfer_budget = COALESCE(transfer_budget,0) - ?, updated_at=? WHERE season_id=? AND team_api_id=?",
                (cost, now, season_id, team_api_id),
            )
            cap = int(ACADEMY_LEVELS[next_level]["capacity"])
            await self.db.execute(
                "UPDATE youth_academies SET level=?, capacity=?, coaching=?, scouting_level=?, updated_at=? WHERE season_id=? AND team_api_id=?",
                (next_level, cap, next_level, next_level, now, season_id, team_api_id),
            )
            ac2 = await self.ensure_academy(season_id, team_api_id)
        return {"ok": True, "academy": ac2, "cost": cost, "old_level": level, "new_level": next_level}

    def _focus_attribute_weights(self, focus: str) -> dict[str, float]:
        if focus == "technical":
            return {"passing": 1.5, "dribbling": 1.6, "creativity": 1.4, "composure": 1.2, "decision_making": 1.2}
        if focus == "attacking":
            return {"shooting": 1.6, "finishing": 1.7, "crossing": 1.2, "pace": 1.1, "positioning": 1.2}
        if focus == "defensive":
            return {"tackling": 1.6, "interceptions": 1.5, "defensive_awareness": 1.6, "strength": 1.2, "positioning": 1.2}
        if focus == "physical":
            return {"pace": 1.5, "acceleration": 1.5, "strength": 1.5, "stamina": 1.4, "heading": 1.1}
        return {"passing": 1.1, "dribbling": 1.1, "decision_making": 1.1, "stamina": 1.1, "positioning": 1.1}

    async def tick_development(self, *, season_id: str, team_api_id: int) -> dict[str, Any]:
        """Apply a small development tick (idempotent-ish by time guard)."""
        ac = await self.ensure_academy(season_id, team_api_id)
        now = utc_now_iso()
        last = str(ac.get("last_dev_tick_at") or "")
        # simple guard: don't tick more than once per 20 hours
        try:
            from datetime import datetime, timezone
            if last:
                last_dt = datetime.fromisoformat(last.replace("Z", "+00:00"))
                if (datetime.now(timezone.utc) - last_dt).total_seconds() < 20 * 3600:
                    return {"ok": True, "skipped": "cooldown"}
        except Exception:
            pass

        players = await self.list_youth_players(season_id, team_api_id)
        level = int(ac.get("level") or 1)
        dev_mult = float(ACADEMY_LEVELS.get(level, ACADEMY_LEVELS[1])["dev_mult"])
        changed = 0
        for yp in players:
            try:
                age = int(yp.get("age") or 16)
                ovr = float(yp.get("overall") or 55)
                pot = float(yp.get("potential") or ovr)
                if ovr >= pot or age >= 21:
                    continue
                rate = float(yp.get("development_rate") or 1.0)
                focus = str(yp.get("training_focus") or "balanced")
                # small, gradual growth
                age_factor = 1.15 if age <= 17 else (1.0 if age <= 19 else 0.7)
                gain = random.uniform(0.05, 0.35) * rate * dev_mult * age_factor
                # diminishing returns near potential
                gap = max(0.0, pot - ovr)
                gain *= _clamp(gap / 12.0, 0.15, 1.0)
                new_ovr = min(pot, round(ovr + gain, 2))
                if new_ovr <= ovr:
                    continue

                attrs = {}
                try:
                    attrs = json.loads(yp.get("attributes_json") or "{}")
                except Exception:
                    attrs = {}
                weights = self._focus_attribute_weights(focus)
                for k, w in weights.items():
                    if k in attrs:
                        attrs[k] = int(_clamp(int(attrs.get(k) or 50) + (1 if random.random() < 0.35 * w else 0), 20, 95))
                # tiny general attribute drift
                for k in list(attrs.keys()):
                    if random.random() < 0.08:
                        attrs[k] = int(_clamp(int(attrs.get(k) or 50) + 1, 20, 95))

                prog = float(yp.get("development_progress") or 0.0) + gain
                await self.db.execute(
                    "UPDATE youth_players SET overall=?, attributes_json=?, development_progress=?, updated_at=? WHERE id=?",
                    (new_ovr, json.dumps(attrs), round(prog, 3), now, int(yp["id"])),
                )
                changed += 1
            except Exception:
                logger.exception("Youth dev tick failed player_id=%s", yp.get("id"))

        await self.db.execute(
            "UPDATE youth_academies SET last_dev_tick_at=?, updated_at=? WHERE season_id=? AND team_api_id=?",
            (now, now, str(season_id), int(team_api_id)),
        )
        return {"ok": True, "changed": changed, "count": len(players)}

    async def release_player(self, *, season_id: str, team_api_id: int, youth_player_id: int) -> dict[str, Any]:
        row = await self.db.fetchone(
            "SELECT * FROM youth_players WHERE id=? AND season_id=? AND team_api_id=? AND status='academy'",
            (int(youth_player_id), str(season_id), int(team_api_id)),
        )
        if not row:
            return {"ok": False, "reason": "not_found"}
        now = utc_now_iso()
        await self.db.execute(
            "UPDATE youth_players SET status='released', released_at=?, updated_at=? WHERE id=?",
            (now, now, int(youth_player_id)),
        )
        return {"ok": True, "player": dict(row)}

    async def promote_player(self, *, season_id: str, team_api_id: int, season_year: int, youth_player_id: int) -> dict[str, Any]:
        """Promote youth player to senior squad. Safe and idempotent-ish."""
        row = await self.db.fetchone(
            "SELECT * FROM youth_players WHERE id=? AND season_id=? AND team_api_id=? AND status='academy'",
            (int(youth_player_id), str(season_id), int(team_api_id)),
        )
        if not row:
            return {"ok": False, "reason": "not_found"}
        yp = dict(row)
        player_api_id = int(yp.get("player_api_id") or 0)
        if not player_api_id:
            return {"ok": False, "reason": "invalid_player"}

        # Prevent duplicates in senior players table for this season/team
        existing = await self.db.fetchone(
            "SELECT 1 FROM players WHERE api_id=? AND team_api_id=? AND season=? LIMIT 1",
            (player_api_id, int(team_api_id), int(season_year)),
        )
        if existing:
            # mark promoted to keep state consistent
            await self.db.execute("UPDATE youth_players SET status='promoted', promoted_at=?, updated_at=? WHERE id=?", (utc_now_iso(), utc_now_iso(), int(youth_player_id)))
            return {"ok": True, "already_promoted": True, "player_api_id": player_api_id}

        attrs = {}
        try:
            attrs = json.loads(yp.get("attributes_json") or "{}")
        except Exception:
            attrs = {}
        alt_positions = []
        try:
            alt_positions = json.loads(yp.get("alt_positions") or "[]")
        except Exception:
            alt_positions = []

        now = utc_now_iso()
        player_row = {
            "api_id": player_api_id,
            "name": yp.get("name"),
            "firstname": str(yp.get("name") or "").split(" ")[0],
            "lastname": " ".join(str(yp.get("name") or "").split(" ")[1:]) or None,
            "age": int(yp.get("age") or 16),
            "dob": yp.get("dob"),
            "nationality": yp.get("nationality"),
            "photo": None,
            "position": yp.get("position") or "MID",
            "detailed_position": None,
            "alt_positions": alt_positions,
            "number": None,
            "injured": False,
            "height_cm": yp.get("height_cm"),
            "weight_kg": yp.get("weight_kg"),
            "preferred_foot": yp.get("preferred_foot"),
            "overall": float(yp.get("overall") or 55),
            "potential": float(yp.get("potential") or 70),
            "status": "active",
            "market_value": None,
            "wage": None,
            "attributes": attrs,
            "statistics": {"youth_academy": True, "promoted_from_youth": True},
            "raw": {"source": "youth_academy", "youth_player_id": int(youth_player_id)},
        }
        try:
            from services.transfer_market_service import TransferMarketService
            player_row["market_value"] = int(TransferMarketService.fair_market_value({**player_row, "market_value": None, "team_api_id": int(team_api_id)}))
            player_row["wage"] = int(TransferMarketService.fair_wage_weekly({**player_row, "wage": None, "team_api_id": int(team_api_id)}))
        except Exception:
            pass

        async with self.db.transaction():
            await self.db.upsert_players([player_row], int(team_api_id), int(season_year))
            await self.db.execute(
                "UPDATE youth_players SET status='promoted', promoted_at=?, updated_at=? WHERE id=?",
                (now, now, int(youth_player_id)),
            )
        return {"ok": True, "player_api_id": player_api_id, "player": yp}
