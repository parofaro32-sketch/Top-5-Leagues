#!/usr/bin/env python3
"""One-off repair: revert named players back to Free Agents (team_api_id=9000001).

Usage (on hoster, from repo root):
  python scripts/revert_free_agents.py --db /home/container/football_bot.sqlite3 --names "Lionel Messi,Cristiano Ronaldo"
  python scripts/revert_free_agents.py --db /home/container/football_bot.sqlite3 --names "Lionel Messi,Cristiano Ronaldo" --apply

Dry-run by default. --apply performs DB writes.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
from datetime import datetime, timezone


FREE_AGENT_TEAM_ID = 9000001


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def find_players(conn: sqlite3.Connection, name: str) -> list[dict]:
    rows = conn.execute(
        """
        SELECT p.*, st.team_name AS season_team_name
        FROM players p
        LEFT JOIN season_teams st ON st.team_api_id = p.team_api_id AND CAST(st.season_id AS TEXT) IN (
            SELECT CAST(id AS TEXT) FROM seasons WHERE season_year = p.season
        )
        WHERE LOWER(p.name) = LOWER(?)
        ORDER BY p.season DESC, p.updated_at DESC
        """,
        (name.strip(),),
    ).fetchall()
    cols = [d[0] for d in conn.execute("SELECT p.*, '' as season_team_name FROM players p LIMIT 0").description] if False else None
    # simpler: use row_factory
    return [dict(r) for r in rows]


def find_players_simple(conn: sqlite3.Connection, name: str) -> list[dict]:
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT * FROM players WHERE LOWER(name)=LOWER(?) ORDER BY season DESC, updated_at DESC",
        (name.strip(),),
    ).fetchall()
    return [dict(r) for r in rows]


def table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1", (table,)
    ).fetchone()
    return bool(row)


def find_latest_confirmed_transfer(conn: sqlite3.Connection, player_api_id: int, to_team_api_id: int, season_year: int) -> dict | None:
    if not table_exists(conn, "season_transfers"):
        return None
    conn.row_factory = sqlite3.Row
    # season_transfers stores season_id (text) - join seasons for year when possible
    q = """
        SELECT t.*
        FROM season_transfers t
        LEFT JOIN seasons s ON CAST(s.id AS TEXT) = CAST(t.season_id AS TEXT)
        WHERE t.player_api_id=? AND t.to_team_api_id=? AND t.status='confirmed'
        ORDER BY t.updated_at DESC, t.id DESC
        LIMIT 20
    """
    rows = conn.execute(q, (int(player_api_id), int(to_team_api_id))).fetchall()
    for r in rows:
        d = dict(r)
        # prefer matching season year via meta or season table
        try:
            meta = json.loads(d.get("meta_json") or "{}")
        except Exception:
            meta = {}
        sy = meta.get("season_year")
        if sy is not None and int(sy) == int(season_year):
            return d
    for r in rows:
        d = dict(r)
        # if no year info, take the latest
        return d
    return None


def revert_player(conn: sqlite3.Connection, player_row: dict, apply: bool) -> dict:
    player_api_id = int(player_row["api_id"])
    season_year = int(player_row["season"])
    old_team_id = int(player_row["team_api_id"])
    name = str(player_row.get("name") or player_api_id)

    if old_team_id == FREE_AGENT_TEAM_ID:
        return {"player": name, "season": season_year, "status": "already_free_agent"}

    transfer = find_latest_confirmed_transfer(conn, player_api_id, old_team_id, season_year)
    season_id = str(transfer.get("season_id")) if transfer and transfer.get("season_id") else None
    fee = int((transfer or {}).get("fee") or 0)
    wage = int((transfer or {}).get("wage") or 0)
    signing_bonus = int((transfer or {}).get("signing_bonus") or 0)

    report = {
        "player": name,
        "player_api_id": player_api_id,
        "season": season_year,
        "from_team_api_id": old_team_id,
        "to_free_agent_team_id": FREE_AGENT_TEAM_ID,
        "matched_transfer_id": (transfer or {}).get("id"),
        "season_id": season_id,
        "fee": fee,
        "wage": wage,
        "signing_bonus": signing_bonus,
    }

    if not apply:
        report["status"] = "dry_run"
        return report

    now = utc_now_iso()
    conn.execute("BEGIN IMMEDIATE")
    try:
        # Move player row in players table (PK includes team_api_id)
        old_rows = conn.execute(
            "SELECT * FROM players WHERE api_id=? AND season=? AND team_api_id=?",
            (player_api_id, season_year, old_team_id),
        ).fetchall()
        moved = 0
        for r in old_rows:
            pd = dict(r)
            conn.execute(
                "DELETE FROM players WHERE api_id=? AND team_api_id=? AND season=?",
                (player_api_id, old_team_id, season_year),
            )
            pd["team_api_id"] = FREE_AGENT_TEAM_ID
            # keep wage as-is; do not invent
            cols = list(pd.keys())
            placeholders = ",".join(["?"] * len(cols))
            col_sql = ",".join(cols)
            # upsert by PK
            updates = ",".join([f"{c}=excluded.{c}" for c in cols if c not in ("api_id", "team_api_id", "season")])
            conn.execute(
                f"INSERT INTO players ({col_sql}) VALUES ({placeholders}) "
                f"ON CONFLICT(api_id, team_api_id, season) DO UPDATE SET {updates}",
                [pd[c] for c in cols],
            )
            moved += 1

        if moved == 0:
            # fallback: move any row for player/season
            any_rows = conn.execute(
                "SELECT * FROM players WHERE api_id=? AND season=? ORDER BY updated_at DESC",
                (player_api_id, season_year),
            ).fetchall()
            for r in any_rows:
                pd = dict(r)
                src_tid = int(pd.get("team_api_id") or 0)
                if src_tid == FREE_AGENT_TEAM_ID:
                    continue
                conn.execute(
                    "DELETE FROM players WHERE api_id=? AND team_api_id=? AND season=?",
                    (player_api_id, src_tid, season_year),
                )
                pd["team_api_id"] = FREE_AGENT_TEAM_ID
                cols = list(pd.keys())
                placeholders = ",".join(["?"] * len(cols))
                col_sql = ",".join(cols)
                updates = ",".join([f"{c}=excluded.{c}" for c in cols if c not in ("api_id", "team_api_id", "season")])
                conn.execute(
                    f"INSERT INTO players ({col_sql}) VALUES ({placeholders}) "
                    f"ON CONFLICT(api_id, team_api_id, season) DO UPDATE SET {updates}",
                    [pd[c] for c in cols],
                )
                moved += 1
                old_team_id = src_tid
                break

        # season_player_stats
        if season_id and table_exists(conn, "season_player_stats"):
            sps_rows = conn.execute(
                "SELECT * FROM season_player_stats WHERE season_id=? AND player_api_id=? AND team_api_id=?",
                (season_id, player_api_id, old_team_id),
            ).fetchall()
            for r in sps_rows:
                sd = dict(r)
                conn.execute(
                    "DELETE FROM season_player_stats WHERE season_id=? AND team_api_id=? AND player_api_id=?",
                    (season_id, old_team_id, player_api_id),
                )
                sd["team_api_id"] = FREE_AGENT_TEAM_ID
                cols = list(sd.keys())
                placeholders = ",".join(["?"] * len(cols))
                col_sql = ",".join(cols)
                updates = ",".join([f"{c}=excluded.{c}" for c in cols if c not in ("season_id", "team_api_id", "player_api_id")])
                conn.execute(
                    f"INSERT INTO season_player_stats ({col_sql}) VALUES ({placeholders}) "
                    f"ON CONFLICT(season_id, team_api_id, player_api_id) DO UPDATE SET {updates}",
                    [sd[c] for c in cols],
                )

        # career stats
        if table_exists(conn, "player_career_stats"):
            conn.execute(
                "UPDATE player_career_stats SET current_team_api_id=?, updated_at=? WHERE player_api_id=?",
                (FREE_AGENT_TEAM_ID, now, player_api_id),
            )

        # mark transfer reverted (do not delete history)
        if transfer and table_exists(conn, "season_transfers"):
            tid = int(transfer["id"])
            conn.execute(
                "UPDATE season_transfers SET status='reverted', note=COALESCE(note,'') || ?, updated_at=? WHERE id=?",
                (" [reverted-to-free-agent-by-script]", now, tid),
            )
            # reverse budgets best-effort
            if season_id and table_exists(conn, "season_teams"):
                total_cost = max(0, fee) + max(0, signing_bonus)
                if total_cost > 0 or wage > 0:
                    conn.execute(
                        """UPDATE season_teams SET
                           transfer_budget = COALESCE(transfer_budget,0) + ?,
                           wage_budget = COALESCE(wage_budget,0) + ?,
                           updated_at=?
                           WHERE season_id=? AND team_api_id=?""",
                        (total_cost, max(0, wage), now, season_id, old_team_id),
                    )
                from_team_api_id = transfer.get("from_team_api_id")
                if from_team_api_id is not None and int(from_team_api_id) != FREE_AGENT_TEAM_ID and fee > 0:
                    conn.execute(
                        """UPDATE season_teams SET
                           transfer_budget = MAX(0, COALESCE(transfer_budget,0) - ?),
                           updated_at=?
                           WHERE season_id=? AND team_api_id=?""",
                        (max(0, fee), now, season_id, int(from_team_api_id)),
                    )

        # record a player_transfers audit row
        if table_exists(conn, "player_transfers"):
            conn.execute(
                """INSERT INTO player_transfers(player_api_id,from_team_api_id,to_team_api_id,season,transfer_date,transfer_type,note,created_at)
                   VALUES(?,?,?,?,?,?,?,?)""",
                (player_api_id, old_team_id, FREE_AGENT_TEAM_ID, season_year, now[:10], "admin_revert", "Reverted to free agent by script", now),
            )

        conn.commit()
        report["status"] = "reverted"
        report["rows_moved"] = moved
        return report
    except Exception as e:
        conn.rollback()
        report["status"] = "error"
        report["error"] = f"{type(e).__name__}: {e}"
        return report


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="./football_bot.sqlite3", help="Path to sqlite DB")
    ap.add_argument("--names", required=True, help="Comma-separated player names")
    ap.add_argument("--apply", action="store_true", help="Apply changes (default is dry-run)")
    args = ap.parse_args()

    names = [n.strip() for n in args.names.split(",") if n.strip()]
    conn = sqlite3.connect(args.db, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        results = []
        for name in names:
            rows = find_players_simple(conn, name)
            if not rows:
                results.append({"player": name, "status": "not_found"})
                continue
            # revert latest-season rows that are not free agents
            latest_season = max(int(r["season"]) for r in rows)
            candidates = [dict(r) for r in rows if int(r["season"]) == latest_season]
            for row in candidates:
                results.append(revert_player(conn, row, apply=args.apply))
        print(json.dumps({"apply": bool(args.apply), "results": results}, indent=2, ensure_ascii=False))
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
