#!/usr/bin/env python3
"""batch_manager.py — batch-lifecycle coordinator for branching loops.

A batch = N parallel proposals off the same seed, audited in parallel,
selected into K winners, then run.

State machine per batch:
  collecting   → N proposals created
  auditing     → all N audited (approved / rejected)
  selecting    → selector picks K winners
  running      → run turns for K winners
  complete     → all runs finished, seed chosen for next batch
  halt         → terminal error or user signal
"""

import json, logging
from typing import List, Optional, Dict
from datetime import datetime

logger = logging.getLogger("batch_manager")


def create_batch(cur, thesis_id: int, round_no: int,
                 batch_size: int = 4, target_k: int = 2,
                 parent_proposal_id: int = None) -> int:
    """Insert a new batch row and return its id."""
    cur.execute(
        """INSERT INTO batches (thesis_id, round, batch_size, target_k,
                              parent_proposal_id, status)
           VALUES (%s, %s, %s, %s, %s, 'collecting')
           RETURNING id""",
        (thesis_id, round_no, batch_size, target_k, parent_proposal_id)
    )
    return cur.fetchone()["id"]


def fetch_batch(conn, batch_id: int) -> Optional[Dict]:
    with conn.cursor(cursor_factory=__import__('psycopg2').extras.RealDictCursor) as cur:
        cur.execute("SELECT * FROM batches WHERE id = %s", (batch_id,))
        return cur.fetchone()


def update_batch_status(cur, batch_id: int, status: str,
                        results: dict = None) -> None:
    cur.execute(
        """UPDATE batches
           SET status = %s, results = COALESCE(%s, results),
               completed_at = CASE WHEN %s IN ('complete', 'halt') THEN now() ELSE completed_at END
           WHERE id = %s""",
        (status, json.dumps(results) if results else None,
         status, batch_id)
    )


def get_batch_proposal_ids(cur, batch_id: int) -> List[int]:
    cur.execute("SELECT id FROM proposals WHERE batch_id = %s ORDER BY id", (batch_id,))
    return [r["id"] for r in cur.fetchall()]


def get_pending_audits(cur, batch_id: int) -> List[Dict]:
    cur.execute(
        """SELECT t.* FROM agent_turns t
           INNER JOIN proposals p ON t.proposal_id = p.id
           WHERE p.batch_id = %s AND t.acknowledged = false AND t.action = 'audit'
           ORDER BY t.id""",
        (batch_id,)
    )
    return cur.fetchall()


def is_batch_ready_for_select(cur, batch_id: int) -> bool:
    """All proposals in the batch have been audited (status != 'proposed')."""
    cur.execute(
        """SELECT COUNT(*) AS total,
               COUNT(*) FILTER (WHERE status NOT IN ('proposed','collecting')) AS decided
           FROM proposals WHERE batch_id = %s""",
        (batch_id,)
    )
    row = cur.fetchone()
    return row["total"] > 0 and row["total"] == row["decided"]


def advance_batch(conn, cur, batch_id: int, selector_fn, db_module) -> None:
    """Called when the daemon notices a batch may be ready to advance.

    This is a state-machine step that transitions the batch forward
    without blocking the NOTIFY loop.
    """
    batch = fetch_batch(conn, batch_id)
    if not batch:
        return
    status = batch["status"]
    logger.info("[BATCH] id=%s status=%s", batch_id, status)

    if status == "collecting":
        # All proposals should already be inserted when the batch was created.
        # Transition → auditing
        update_batch_status(cur, batch_id, "auditing")
        logger.info("[BATCH] id=%s → auditing", batch_id)

    elif status == "auditing":
        if is_batch_ready_for_select(cur, batch_id):
            # Fetch proposals with results
            cur.execute(
                """SELECT * FROM proposals WHERE batch_id = %s""",
                (batch_id,)
            )
            proposals = cur.fetchall()
            # SELECT K winners
            k = batch["target_k"]
            winners = selector_fn(proposals, k=k)
            winner_ids = [w["id"] for w in winners]
            update_batch_status(
                cur, batch_id, "selecting",
                results={"winner_ids": winner_ids, "pool_size": len(proposals)}
            )
            # Create run turns for winners
            for w in winners:
                db_module.insert_turn(
                    cur, w["id"], batch["round"] + 1, "afonso", "run",
                    {"status": "approved", "batch_id": batch_id}
                )
            logger.info("[BATCH] id=%s → selecting  winners=%s", batch_id, winner_ids)
            update_batch_status(cur, batch_id, "running")

    elif status == "running":
        # Check if all run turns for this batch are ack'd
        cur.execute(
            """SELECT COUNT(*) AS total,
                   COUNT(*) FILTER (WHERE acknowledged = true) AS done
               FROM agent_turns
               WHERE batch_id = %s AND action = 'run'""",
            (batch_id,)
        )
        row = cur.fetchone()
        if row["total"] > 0 and row["total"] == row["done"]:
            update_batch_status(cur, batch_id, "complete")
            logger.info("[BATCH] id=%s → complete", batch_id)

    elif status in ("complete", "halt"):
        logger.debug("[BATCH] id=%s terminal, nothing to do", batch_id)


def start_next_batch(cur, thesis_id: int, round_no: int,
                     previous_batch_id: int, selector_fn, db_module,
                     batch_size: int = 4, target_k: int = 2) -> int:
    """After a batch completes, choose the seed and spawn the next batch.

    Returns the new batch_id.
    """
    # Fetch the previous batch's winners
    cur.execute(
        """SELECT results FROM batches WHERE id = %s""",
        (previous_batch_id,)
    )
    row = cur.fetchone()
    results = row.get("results") or {} if row else {}
    winner_ids = results.get("winner_ids", [])

    # Pick seed = highest-scoring winner
    seed_id = None
    if winner_ids:
        cur.execute(
            """SELECT id, results FROM proposals
               WHERE id = ANY(%s)""",
            (winner_ids,)
        )
        winners = cur.fetchall()
        seed_id = selector_fn.pick_seed_for_next_batch(winners, thesis={})

    parent_id = seed_id if seed_id else None

    new_batch_id = create_batch(
        cur, thesis_id, round_no, batch_size=batch_size,
        target_k=target_k, parent_proposal_id=parent_id
    )
    logger.info("[BATCH] new batch=%s parent_seed=%s", new_batch_id, parent_id)

    # Create N propose turns, all anchored to the SAME parent seed
    for i in range(batch_size):
        pid = db_module.insert_proposal(
            cur, thesis_id, round_no, "afonso",
            {"status": "branch_init", "branch_idx": i},
            parent_id=parent_id
        )
        # tag proposal with batch id
        cur.execute("UPDATE proposals SET batch_id = %s WHERE id = %s",
                    (new_batch_id, pid))
        db_module.insert_turn(
            cur, pid, round_no, "afonso", "propose",
            {"status": "branch_init", "branch_idx": i, "batch_id": new_batch_id},
            parent_turn_id=None
        )
    return new_batch_id
