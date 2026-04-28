#!/usr/bin/env python3
"""end_to_end_stage4.py — simulated full Stage 4 flow without LLM calls.

Tests:
  1. Create a batch
  2. Create proposals anchored to thesis_id=1 + parent=None
  3. Simulate Afonso "LLM response" with mutation instructions
  4. Bake mutations via MutationEngine
  5. Validate baked params via thesis_lock + validator
  6. Simulate Peter audit
  7. Advance batch → select winners
  8. Clean up
"""
import sys
sys.path.insert(0, "/home/cryptonarratives/work/autoresearch_orchestrator")

import db, batch_manager
from tools import extractors, validator, thesis_lock, selector
from tools.parameter_space import MutationEngine, build_defaults
from psycopg2.extras import RealDictCursor
import json, copy

conn = db.get_conn()


def _run_sim():
    print("=== STAGE 4 END-TO-END SIMULATION ===\n")

    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        # --- Fetch thesis ---
        cur.execute("SELECT * FROM theses WHERE id = 1")
        thesis = cur.fetchone()
        ps = thesis["parameter_space"] if thesis else {}
        print(f"Thesis: {thesis['name']}")
        print(f"  must_use: {thesis['must_use']}")

        # --- 1. Create batch ---
        batch_id = batch_manager.create_batch(
            cur, thesis_id=1, round_no=77,
            batch_size=3, target_k=1, parent_proposal_id=None
        )
        conn.commit()
        print(f"\n1. BATCH CREATED: id={batch_id}")

        # --- 2. Create 3 proposals (same seed, different branches) ---
        defaults = build_defaults(ps)
        pids = []
        for i in range(3):
            pid = db.insert_proposal(
                cur, 1, 77, "afonso",
                defaults, parent_id=None
            )
            pids.append(pid)
            cur.execute("UPDATE proposals SET batch_id = %s WHERE id = %s",
                        (batch_id, pid))
            db.insert_turn(
                cur, pid, 77, "afonso", "propose",
                {"batch_id": batch_id, "idx": i}, batch_id=batch_id
            )
        conn.commit()
        print(f"2. PROPOSALS CREATED: {pids}")

        # --- 3. Simulate Afonso proposing mutations ---
        fake_llm_responses = [
            {"mutations": [{"operator": "multiply", "field": "turnover_threshold", "factor": 1.5}],
             "rationale": "Increase turnover sensitivity."},
            {"mutations": [{"operator": "shift", "field": "oi_basket_n", "amount": -30}],
             "rationale": "Smaller basket for higher selectivity."},
            {"mutations": [{"operator": "replace", "field": "cooldown_hours", "value": 48}],
             "rationale": "Tighter cooldown."},
        ]

        for i, pid in enumerate(pids):
            # Simulate: extract JSON from fake LLM response
            mutation_dict = fake_llm_responses[i]
            instructions = mutation_dict["mutations"]
            rationale = mutation_dict["rationale"]

            # Bake
            seed = copy.deepcopy(defaults)
            engine = MutationEngine(ps)
            baked, log = engine.apply(seed, instructions)
            print(f"\n  3.{i+1} Proposal {pid}: baked={json.dumps(baked, indent=2)}")
            print(f"      mutation_log: {log}")

            # Validate
            errors = validator.validate_proposal(baked)
            if errors:
                print(f"      VALIDATION ERRORS: {errors}")
                continue

            # Thesis lock
            cur.execute("SELECT * FROM proposals WHERE id = %s", (pid,))
            parent = cur.fetchone()
            ok, lock_errs = thesis_lock.validate(baked, thesis, parent_proposal=parent)
            if not ok:
                print(f"      LOCK ERRORS: {lock_errs}")
                # update status
                db.update_proposal_status(
                    cur, pid, "rejected",
                    params={"baked": baked, "rationale": rationale}
                )
                continue

            # Write baked params → audit
            proposed = {**baked, "rationale": rationale}
            db.update_proposal_status(cur, pid, "proposed", params=proposed)
            db.insert_turn(cur, pid, 77, "peter", "audit",
                           {"proposal": proposed}, batch_id=batch_id)
            print(f"      → AUDIT TURN CREATED")

        conn.commit()

        # --- 4. Simulate Peter auditing all 3 ---
        for i, pid in enumerate(pids):
            cur.execute(
                """UPDATE proposals SET status = 'approved',
                   results = '{\"best_sharpe\": 1.0}'::jsonb
                   WHERE id = %s""",
                (pid,)
            )
            cur.execute(
                """UPDATE agent_turns SET acknowledged = true,
                   processed_at = now()
                   WHERE proposal_id = %s AND action = 'audit'""",
                (pid,)
            )
        conn.commit()
        print("\n4. ALL 3 AUDITED → approved")

        # --- 5. Advance batch → selecting ---
        batch_manager.advance_batch(conn, cur, batch_id, selector.select_winners, db)
        conn.commit()
        cur.execute("SELECT status FROM batches WHERE id = %s", (batch_id,))
        st = cur.fetchone()["status"]
        assert st == "running", f"expected running, got {st}"
        print(f"\n5. BATCH ADVANCED TO: {st}")

        # --- 6. Verify run turns created ---
        cur.execute(
            """SELECT COUNT(*) AS n FROM agent_turns
               WHERE batch_id = %s AND action = 'run'""",
            (batch_id,)
        )
        run_count = cur.fetchone()["n"]
        print(f"6. RUN TURNS CREATED: {run_count}")
        assert run_count == 1, f"expected 1 run, got {run_count}"

        # --- 7. Clean up ---
        cur.execute("DELETE FROM agent_turns WHERE batch_id = %s", (batch_id,))
        cur.execute("DELETE FROM proposals WHERE batch_id = %s", (batch_id,))
        cur.execute("DELETE FROM batches WHERE id = %s", (batch_id,))
        conn.commit()
        print(f"\n7. CLEANUP: removed batch {batch_id}")

    print("\nALL STAGE 4 END-TO-END TESTS PASSED")


if __name__ == "__main__":
    _run_sim()
