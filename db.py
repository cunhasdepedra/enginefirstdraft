#!/usr/bin/env python3
"""db.py — PostgreSQL bridge (schema v1)

Thin, focused module: ONLY DB operations. No agent logic, no validation.
Targets the reformed schema: theses, proposals, backtest_runs, agent_turns.
"""

import os, json, logging, select
from datetime import datetime
from typing import Optional, List, Dict

import psycopg2
from psycopg2.extras import RealDictCursor
from psycopg2.extensions import ISOLATION_LEVEL_AUTOCOMMIT

logger = logging.getLogger("db")

DSN = os.getenv("AUTORESEARCH_DSN", "postgresql:///cryptonarratives")

# ────────────────────── connection helpers ──────────────────────

def get_conn() -> psycopg2.extensions.connection:
    conn = psycopg2.connect(DSN)
    conn.set_isolation_level(ISOLATION_LEVEL_AUTOCOMMIT)
    return conn

def listen_new_turn(conn) -> None:
    with conn.cursor() as cur:
        cur.execute("LISTEN new_turn;")
    logger.info("LISTEN new_turn active on %s", DSN)

# ────────────────────── row fetch ──────────────────────

def fetch_turn(conn, turn_id: int) -> Optional[Dict]:
    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute("SELECT * FROM agent_turns WHERE id = %s", (turn_id,))
        return cur.fetchone()

def fetch_proposal(conn, proposal_id: int) -> Optional[Dict]:
    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute("SELECT * FROM proposals WHERE id = %s", (proposal_id,))
        return cur.fetchone()

def fetch_thesis(conn, thesis_id: int) -> Optional[Dict]:
    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute("SELECT * FROM theses WHERE id = %s", (thesis_id,))
        return cur.fetchone()

def fetch_prior_proposals(conn, proposal_id: int, limit: int = 3) -> List[Dict]:
    """Return prior rounds for the same proposal, newest first."""
    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        # first resolve thesis_id so we pull from the same thesis
        proposal = fetch_proposal(conn, proposal_id)
        thesis_id = proposal["thesis_id"] if proposal else None
        cur.execute(
            """SELECT * FROM proposals
               WHERE thesis_id = %s AND agent_name = 'afonso' AND action = 'propose'
               ORDER BY round DESC LIMIT %s""",
            (thesis_id, limit)
        )
        return cur.fetchall()

def fetch_last_audit(conn, proposal_id: int) -> Optional[Dict]:
    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(
            """SELECT * FROM agent_turns
               WHERE proposal_id = %s AND agent_name = 'peter' AND action = 'audit'
               ORDER BY id DESC LIMIT 1""",
            (proposal_id,)
        )
        return cur.fetchone()

def fetch_recent_summaries(conn, limit: int = 5) -> List[Dict]:
    """Return recently completed proposals for context."""
    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(
            """SELECT * FROM proposals
               WHERE status IN ('approved', 'complete')
               ORDER BY id DESC LIMIT %s""",
            (limit,)
        )
        return cur.fetchall()

def fetch_proposal_lineage(conn, proposal_id: int) -> List[Dict]:
    """Walk parent_id chain from proposal to root thesis seed. Root first."""
    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(
            """WITH RECURSIVE chain AS (
                  SELECT * FROM proposals WHERE id = %s
                  UNION ALL
                  SELECT p.* FROM proposals p
                  INNER JOIN chain c ON p.id = c.parent_id
               )
               SELECT * FROM chain ORDER BY id ASC""",
            (proposal_id,)
        )
        return cur.fetchall()

# ────────────────────── insert / update ──────────────────────

def insert_thesis(cur, name: str, thesis_yaml: dict,
                  parameter_space: dict = None,
                  must_use: list = None, must_not_change: list = None) -> int:
    cur.execute(
        """INSERT INTO theses (name, thesis_yaml, parameter_space, must_use, must_not_change)
           VALUES (%s, %s, %s, %s, %s) RETURNING id""",
        (name, json.dumps(thesis_yaml),
         json.dumps(parameter_space) if parameter_space else None,
         must_use or [], must_not_change or [])
    )
    return cur.fetchone()["id"]

def insert_proposal(cur, thesis_id: int, round_no: int,
                    proposing_agent: str, params: dict,
                    parent_id: int = None, proposed_code: str = None) -> int:
    cur.execute(
        """INSERT INTO proposals (thesis_id, parent_id, round, proposing_agent,
                                 proposed_params, proposed_code, status)
           VALUES (%s, %s, %s, %s, %s, %s, 'proposed') RETURNING id""",
        (thesis_id, parent_id, round_no, proposing_agent,
         json.dumps(params), proposed_code)
    )
    return cur.fetchone()["id"]

def insert_backtest_run(cur, proposal_id: int, horizon_h: int = None,
                        sharpe: float = None, avg_return: float = None,
                        n_episodes: int = None, max_dd: float = None,
                        metrics_json: dict = None, artifacts_dir: str = None) -> int:
    cur.execute(
        """INSERT INTO backtest_runs
           (proposal_id, horizon_h, sharpe, avg_return, n_episodes,
            max_dd, metrics_json, artifacts_dir)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
           RETURNING id""",
        (proposal_id, horizon_h, sharpe, avg_return, n_episodes,
         max_dd, json.dumps(metrics_json) if metrics_json else None,
         artifacts_dir)
    )
    return cur.fetchone()["id"]

def insert_turn(cur, proposal_id: int, round_no: int, agent_name: str,
                action: str, payload: dict, result_json: dict = None,
                parent_turn_id: int = None, audit_notes: str = None,
                batch_id: int = None) -> int:
    cur.execute(
        """INSERT INTO agent_turns
           (proposal_id, round, agent_name, action, payload, result_json,
            parent_turn_id, audit_notes, batch_id)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
           RETURNING id""",
        (proposal_id, round_no, agent_name, action,
         json.dumps(payload), json.dumps(result_json) if result_json else None,
         parent_turn_id, audit_notes, batch_id)
    )
    return cur.fetchone()["id"]

def update_turn_result(cur, turn_id: int, result: dict) -> None:
    cur.execute(
        "UPDATE agent_turns SET result_json = %s WHERE id = %s",
        (json.dumps(result), turn_id)
    )

def update_proposal_status(cur, proposal_id: int, status: str,
                           params: dict = None, results: dict = None,
                           audit_notes: str = None) -> None:
    cur.execute(
        """UPDATE proposals
           SET status=%s,
               proposed_params=COALESCE(%s, proposed_params),
               results=COALESCE(%s, results),
               audit_notes=COALESCE(%s, audit_notes),
               updated_at=now()
           WHERE id=%s""",
        (status,
         json.dumps(params) if params else None,
         json.dumps(results) if results else None,
         audit_notes, proposal_id)
    )

def mark_turn_ack(cur, turn_id: int) -> None:
    cur.execute(
        "UPDATE agent_turns SET acknowledged = true, processed_at = NOW() WHERE id = %s",
        (turn_id,)
    )

# ────────────────────── pending poll (fallback) ──────────────────────

def get_pending_turn(conn, grace_seconds: int = 5) -> Optional[Dict]:
    """Pick oldest unacknowledged turn older than grace_seconds."""
    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(
            """SELECT * FROM agent_turns
               WHERE acknowledged = false
                 AND created_at < NOW() - INTERVAL '%s seconds'
               ORDER BY id ASC
               LIMIT 1""",
            (grace_seconds,)
        )
        return cur.fetchone()

def get_next_turn_number(conn, proposal_id: int) -> int:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT COALESCE(MAX(round), 0) + 1 FROM agent_turns WHERE proposal_id = %s",
            (proposal_id,)
        )
        return cur.fetchone()[0] or 1

def fetch_turn(conn, turn_id: int) -> Optional[dict]:
    """Fetch a single turn row by id."""
    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute("SELECT * FROM agent_turns WHERE id = %s", (turn_id,))
        return cur.fetchone()

def update_turn_result(cur, turn_id: int, result: dict) -> None:
    """Write the agent response JSON into the turn row."""
    cur.execute(
        "UPDATE agent_turns SET result_json = %s WHERE id = %s",
        (json.dumps(result), turn_id)
    )

# ────────────────────── notify utilities ──────────────────────

def wait_for_notify(conn, timeout_sec: float = 30.0) -> bool:
    """Block until a NOTIFY arrives or timeout. Returns True if notify received."""
    readable, _, _ = select.select([conn], [], [], timeout_sec)
    if readable:
        conn.poll()
        return True
    return False

def drain_notifies(conn) -> List:
    """Pop and return all pending pg_notify payloads."""
    conn.poll()
    out = []
    while conn.notifies:
        n = conn.notifies.pop(0)
        out.append(n.payload)
    return out

# ---------------------------------------------------------------------------
# CLI helper
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    import sys
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "status":
        c = get_conn()
        with c.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT count(*) AS n FROM proposals")
            np = cur.fetchone()["n"]
            cur.execute("SELECT count(*) AS n FROM theses")
            nt = cur.fetchone()["n"]
            cur.execute("SELECT count(*) AS n FROM agent_turns")
            na = cur.fetchone()["n"]
            cur.execute("SELECT count(*) AS n FROM backtest_runs")
            nb = cur.fetchone()["n"]
            cur.execute("SELECT agent_name, action, count(*) AS n FROM agent_turns GROUP BY agent_name, action")
            rows = cur.fetchall()
        print(f"proposals:      {np}")
        print(f"theses:         {nt}")
        print(f"agent_turns:    {na}")
        print(f"backtest_runs:  {nb}")
        for r in rows:
            print(f"  {r['agent_name']} {r['action']}: {r['n']}")
