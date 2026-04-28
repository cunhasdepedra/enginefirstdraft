#!/usr/bin/env python3
"""test_stage3_integration.py — end-to-end batch lifecycle test.

Runs entirely within PostgreSQL, no LLM calls. Validates:
  1. Branch creation (N proposals + N turns)
  2. Turn processing (simulate propose → audit)
  3. Batch advancement (collecting → auditing → selecting → running)
  4. Seed selection for next batch
"""

import sys
sys.path.insert(0, "/home/cryptonarratives/work/autoresearch_orchestrator")

import db, batch_manager
from tools import selector
from psycopg2.extras import RealDictCursor

conn = db.get_conn()

def _fake_proposal(batch_id, idx):
    """Return a mock proposal dict matching DB row format."""
    return {
        "id": 1000 + idx,
        "status": "approved",
        "proposed_params": {"turnover_threshold": 1.5 + idx * 0.1,
                            "oi_basket_n": 50 + idx * 10},
        "results": {"best_sharpe": 1.0 + idx * 0.2},
        "audit_notes": "APPROVED"
    }

def test_batch_lifecycle():
    print("=== INTEGRATION TEST: Batch Lifecycle ===\n")

    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        # --- 1. CREATE BATCH ---
        batch_id = batch_manager.create_batch(
            cur, thesis_id=1, round_no=99,
            batch_size=4, target_k=2,
            parent_proposal_id=None
        )
        conn.commit()
        print(f"1. CREATE BATCH: id={batch_id}")

        # --- 2. SEED BATCH WITH PROPOSALS ---
        pids = []
        for i in range(4):
            pid = db.insert_proposal(
                cur, 1, 99, "afonso",
                {"turnover_threshold": 1.5 + i * 0.2, "oi_basket_n": 50 + i * 5},
                parent_id=None
            )
            pids.append(pid)
            cur.execute("UPDATE proposals SET batch_id = %s WHERE id = %s",
                        (batch_id, pid))
            db.insert_turn(
                cur, pid, 99, "afonso", "propose",
                {"batch_id": batch_id, "idx": i},
                batch_id=batch_id
            )
        conn.commit()
        print(f"2. SEED PROPOSALS: {pids}")

        # --- 3. VERIFY COLLECTING → AUDITING ---
        batch_manager.advance_batch(conn, cur, batch_id, selector.select_winners, db)
        conn.commit()
        cur.execute("SELECT status FROM batches WHERE id = %s", (batch_id,))
        st = cur.fetchone()["status"]
        assert st == "auditing", f"expected auditing, got {st}"
        print(f"3. ADVANCED TO: {st}")

        # --- 4. SIMULATE AUDIT COMPLETION ---
        cur.execute(
            """UPDATE proposals SET status = 'approved', results = '{\"best_sharpe\":1.5}'::jsonb
               WHERE batch_id = %s""",
            (batch_id,)
        )
        conn.commit()

        # --- 5. ADVANCE TO SELECTING → RUNNING ---
        batch_manager.advance_batch(conn, cur, batch_id, selector.select_winners, db)
        conn.commit()
        cur.execute("SELECT status FROM batches WHERE id = %s", (batch_id,))
        st2 = cur.fetchone()["status"]
        assert st2 in ("running", "complete"), f"unexpected status {st2}"
        print(f"5. ADVANCED TO: {st2}")

        # --- 6. VERIFY RUN TURNS WERE CREATED ---
        cur.execute(
            "SELECT COUNT(*) AS n FROM agent_turns WHERE batch_id = %s AND action = 'run'",
            (batch_id,)
        )
        run_count = cur.fetchone()["n"]
        assert run_count == 2, f"expected 2 run turns, got {run_count}"
        print(f"6. RUN TURNS CREATED: {run_count}")

        # --- 7. CLEANUP ---
        cur.execute("DELETE FROM agent_turns WHERE batch_id = %s", (batch_id,))
        cur.execute("DELETE FROM proposals WHERE batch_id = %s", (batch_id,))
        cur.execute("DELETE FROM batches WHERE id = %s", (batch_id,))
        conn.commit()
        print(f"7. CLEANUP: removed batch {batch_id}")

    print("\nALL STAGE 3 INTEGRATION TESTS PASSED")

if __name__ == "__main__":
    test_batch_lifecycle()
