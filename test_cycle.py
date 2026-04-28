#!/usr/bin/env python3
"""test_cycle.py — run one full propose→audit→run cycle manually
For debugging before daemonizing.
"""

import sys, os, json
sys.path.insert(0, "/home/cryptonarratives/work/volumeturnovermultiple/autoresearch_orchestrator")

import orchestrator as orch
import db

conn = db.get_conn()
with conn.cursor(cursor_factory=orch.psycopg2.extras.RealDictCursor) as cur:
    # Init experiment and turn
    exp_id = db.insert_experiment(cur, 1, "afonso", {"status": "test"})
    turn_id = db.insert_turn(cur, exp_id, 1, "afonso", "propose", {"status": "test"})
    print(f"Created experiment={exp_id} turn={turn_id}")

    # Fetch and process propose
    row = db.fetch_turn(conn, turn_id)
    print(f"\n=== BEFORE PROPOSE ===")
    print(f"Turn: id={row['id']} action={row['action']} agent={row['agent_name']} ack={row['acknowledged']}")

    orch.handle_turn(conn, cur, row)

    # Check what happened
    cur.execute("SELECT * FROM agent_turns WHERE experiment_id = %s ORDER BY id", (exp_id,))
    rows = cur.fetchall()
    print(f"\n=== AFTER PROPOSE ===")
    for r in rows:
        print(f"  turn_id={r['id']} agent={r['agent_name']} action={r['action']} ack={r['acknowledged']}")

    # If audit turn exists, process it
    audit_rows = [r for r in rows if r["action"] == "audit" and not r["acknowledged"]]
    if audit_rows:
        audit = audit_rows[-1]
        print(f"\n=== BEFORE AUDIT (turn={audit['id']}) ===")
        orch.handle_turn(conn, cur, audit)

        cur.execute("SELECT * FROM agent_turns WHERE experiment_id = %s ORDER BY id", (exp_id,))
        rows = cur.fetchall()
        print(f"\n=== AFTER AUDIT ===")
        for r in rows:
            print(f"  turn_id={r['id']} agent={r['agent_name']} action={r['action']} ack={r['acknowledged']}")

    # Check experiment status
    exp = db.fetch_experiment(conn, exp_id)
    print(f"\n=== EXPERIMENT STATUS ===")
    print(f"  id={exp['id']} status={exp['status']} round={exp['round']}")
    pp = exp['proposed_params']
    pp_str = json.dumps(pp)[:300] if pp else "None"
    print(f"  proposed_params={pp_str}")

print("\n=== TEST COMPLETE ===")
