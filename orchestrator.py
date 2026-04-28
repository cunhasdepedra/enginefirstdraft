#!/usr/bin/env python3
"""orchestrator.py v1 — thesis-aware drift-guarded orchestrator

PostgreSQL LISTEN/NOTIFY driven.  Afonso proposes, thesis_lock gates,
Peter audits.  Drift is caught before LLM calls are wasted.

Start under tmux:
    python3 orchestrator.py daemon

Bootstrap first proposal:
    python3 orchestrator.py init

Environment:
    AUTORESEARCH_DSN
    ORCHESTRATOR_LOG
    COOLDOWN_SEC            (default 300)
    MAX_CONSECUTIVE_ERRORS  (default 3)
"""

import os, sys, json, time, logging
from datetime import datetime
from pathlib import Path

import psycopg2
from psycopg2.extras import RealDictCursor

from tools import hermes_runner, extractors, validator, thesis_lock, selector
from tools import prompt_builder
from tools.parameter_space import ParameterSpace, MutationEngine, build_defaults
import db
import batch_manager

# ────────────────────── CONFIG ──────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(os.getenv("ORCHESTRATOR_LOG",
                                      str(Path.home() / "autoresearch.log"))),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger("orchestrator")

NOTIFY_TIMEOUT = float(os.getenv("NOTIFY_TIMEOUT", "15.0"))
COOLDOWN_SEC   = int(os.getenv("COOLDOWN_SEC", "300"))
MAX_ERRORS     = int(os.getenv("MAX_CONSECUTIVE_ERRORS", "3"))
DEFAULT_THESIS_ID = int(os.getenv("DEFAULT_THESIS_ID", "1"))
BATCH_SIZE     = int(os.getenv("BATCH_SIZE", "4"))
TARGET_K       = int(os.getenv("TARGET_K", "2"))


_consecutive_errors = 0

# ────────────────────── SESSION LOOKUP ──────────────────────

def get_latest_session(cur, proposal_id: int, agent_name: str) -> str | None:
    """Return last known hermes session_id for this proposal/agent.
    Must use result_json IS NOT NULL to avoid unprocessed turns."""
    cur.execute(
        """SELECT result_json FROM agent_turns
           WHERE proposal_id=%s AND agent_name=%s
             AND result_json IS NOT NULL
           ORDER BY id DESC LIMIT 1""",
        (proposal_id, agent_name)
    )
    row = cur.fetchone()
    if not row:
        return None
    data = row.get("result_json")
    if not data:
        return None
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except (json.JSONDecodeError, TypeError):
            return None
    if isinstance(data, dict):
        return data.get("session_id")
    return None

# ────────────────────── TURN PROCESSORS ──────────────────────

def _mark_error(cur, proposal_id: int, turn_id: int, exc: Exception) -> None:
    global _consecutive_errors
    _consecutive_errors += 1
    logger.exception("[TURN] error on turn=%s proposal=%s: %s", turn_id, proposal_id, exc)
    try:
        db.update_proposal_status(cur, proposal_id, "error",
            results={"error": str(exc), "at": datetime.utcnow().isoformat()})
        db.update_turn_result(cur, turn_id, {"ok": False, "error": str(exc)})
    except Exception:
        pass
    if _consecutive_errors >= MAX_ERRORS:
        logger.critical("FATAL: %d consecutive errors — halting daemon", _consecutive_errors)
        raise RuntimeError("Too many consecutive errors — shutting down")

def process_propose(conn, cur, turn_row: dict) -> None:
    """Afonso proposes mutation instructions → bake into concrete params.

    Stage 4: Afonso returns {"mutations": [...], "rationale": "..."}.
    We deterministically bake mutations → concrete params → thesis_lock.
    """
    proposal_id = turn_row["proposal_id"]
    round_no    = turn_row["round"]
    turn_id     = turn_row["id"]

    logger.info("[PROPOSE] proposal=%s round=%s turn=%s", proposal_id, round_no, turn_id)

    # --- Thesis context ---
    proposal = db.fetch_proposal(conn, proposal_id)
    if not proposal:
        logger.error("[PROPOSE] proposal %s not found", proposal_id)
        db.update_turn_result(cur, turn_id, {"ok": False, "error": "proposal not found"})
        return

    thesis = db.fetch_thesis(conn, proposal["thesis_id"]) if proposal.get("thesis_id") else None
    if not thesis:
        logger.warning("[PROPOSE] no thesis for proposal %s, proceeding without lock",
                        proposal_id)
        thesis = {}

    parent = db.fetch_proposal(conn, proposal["parent_id"]) if proposal.get("parent_id") else None

    # --- Seed parameters ---
    parameter_space = thesis.get("parameter_space") or {}
    if parent and parent.get("proposed_params"):
        seed_params = parent["proposed_params"]
    else:
        seed_params = build_defaults(parameter_space)

    # --- Feedback from prior rejection ---
    payload = turn_row.get("payload") or {}
    if isinstance(payload, str):
        payload = json.loads(payload)
    feedback = payload.get("feedback", "")

    # --- Compose + run Afonso ---
    prompt = prompt_builder.compose_afonso_prompt(turn_row, thesis, feedback)
    session_id = get_latest_session(cur, proposal_id, "afonso")
    raw = hermes_runner.run_hermes("afonso", prompt, session_id=session_id)
    db.update_turn_result(cur, turn_id, raw)

    # --- Extract JSON (mutation instructions) ---
    text = raw.get("clean_response", raw.get("stdout", ""))
    mutation_dict = extractors.extract_json(text)

    if mutation_dict is None:
        logger.error("[PROPOSE] no JSON extracted for proposal=%s", proposal_id)
        db.update_proposal_status(cur, proposal_id, "rejected",
                                  params={"parse_error": text[-500:]})
        return

    if not isinstance(mutation_dict, dict):
        logger.error("[PROPOSE] JSON is not a dict for proposal=%s", proposal_id)
        db.update_proposal_status(cur, proposal_id, "rejected",
                                  params={"parse_error": text[-200:]})
        return

    instructions = mutation_dict.get("mutations")
    rationale    = mutation_dict.get("rationale", "")

    if not isinstance(instructions, list) or len(instructions) == 0:
        logger.error("[PROPOSE] missing 'mutations' array for proposal=%s", proposal_id)
        db.update_proposal_status(cur, proposal_id, "rejected",
                                  params={"parse_error": "missing mutations array"})
        return

    # --- BAKE mutations → concrete params ---
    engine = MutationEngine(parameter_space)
    baked, log = engine.apply(seed_params, instructions)
    logger.info("[PROPOSE] baked %d mutations → keys=%s", len(instructions), list(baked.keys()))

    # --- Structural validation (keys + types + ranges) ---
    errors = validator.validate_proposal(baked)
    if errors:
        logger.error("[PROPOSE] validation failed: %s", errors)
        db.update_proposal_status(cur, proposal_id, "rejected",
                                  params={"baked": baked, "mutation_log": log, "errors": errors})
        return

    # --- THESIS LOCK (deterministic) ---
    ok, lock_errors = thesis_lock.validate(baked, thesis, parent_proposal=parent)
    if not ok:
        logger.error("[PROPOSE] THESIS LOCK REJECTED: %s", lock_errors)
        db.update_proposal_status(
            cur, proposal_id, "rejected",
            params={"baked": baked, "mutation_log": log},
            audit_notes="; ".join(lock_errors)
        )
        db.insert_turn(
            cur, proposal_id, round_no + 1, "afonso", "propose",
            {"feedback": f"Thesis lock violation: {lock_errors}", "status": "revision"},
            parent_turn_id=turn_id
        )
        logger.info("[PROPOSE] LOCK → revision round=%s", round_no + 1)
        return

    # --- Advance to LLM audit ---
    proposed_params = {**baked, "rationale": rationale}
    db.update_proposal_status(cur, proposal_id, "proposed", params=proposed_params)
    db.insert_turn(cur, proposal_id, round_no, "peter", "audit",
                   {"proposal": proposed_params}, parent_turn_id=turn_id)
    logger.info("[PROPOSE] OK → audit created")
    _consecutive_errors = 0

def process_audit(conn, cur, turn_row: dict) -> None:
    """Peter audits → store → create run or revision turn."""
    proposal_id = turn_row["proposal_id"]
    round_no    = turn_row["round"]
    turn_id     = turn_row["id"]

    logger.info("[AUDIT] proposal=%s round=%s turn=%s", proposal_id, round_no, turn_id)

    # --- Thesis context ---
    proposal = db.fetch_proposal(conn, proposal_id)
    thesis = db.fetch_thesis(conn, proposal["thesis_id"]) if proposal else None
    proposed_params = proposal.get("proposed_params") if proposal else {}

    session_id = get_latest_session(cur, proposal_id, "peter")

    # --- Compose + run Peter ---
    prompt = prompt_builder.compose_peter_prompt(turn_row, thesis, proposed_params)
    raw = hermes_runner.run_hermes("peter", prompt, session_id=session_id)
    db.update_turn_result(cur, turn_id, raw)

    # --- Parse verdict ---
    text = raw.get("clean_response", raw.get("stdout", ""))
    approved, notes, _ = validator.validate_audit_response(text)
    logger.info("[AUDIT] approved=%s notes=%s", approved, notes[:200])

    if approved:
        db.update_proposal_status(
            cur, proposal_id, "approved",
            audit_notes=notes[:1000]
        )
        db.insert_turn(cur, proposal_id, round_no, "afonso", "run",
                       {"status": "approved"}, parent_turn_id=turn_id)
        logger.info("[AUDIT] APPROVED → run created")
    else:
        db.update_proposal_status(
            cur, proposal_id, "rejected",
            audit_notes=notes[:1000]
        )
        db.insert_turn(
            cur, proposal_id, round_no + 1, "afonso", "propose",
            {"feedback": notes, "status": "revision"},
            parent_turn_id=turn_id
        )
        logger.info("[AUDIT] REJECTED → revision round=%s", round_no + 1)
    _consecutive_errors = 0

def process_run(conn, cur, turn_row: dict) -> None:
    """Execute approved proposal. Placeholder — auto-completes."""
    proposal_id = turn_row["proposal_id"]
    round_no    = turn_row["round"]
    turn_id     = turn_row["id"]

    logger.info("[RUN] proposal=%s round=%s turn=%s", proposal_id, round_no, turn_id)

    # TODO: invoke actual discovery-engine CLI and capture outputs
    db.update_proposal_status(
        cur, proposal_id, "complete",
        results={"run_status": "placeholder", "executed_at": datetime.utcnow().isoformat()}
    )
    db.update_turn_result(cur, turn_id, {"ok": True, "note": "placeholder"})
    logger.info("[RUN] placeholder complete proposal=%s", proposal_id)
    _consecutive_errors = 0

# ────────────────────── MAIN DISPATCH ──────────────────────

def handle_turn(conn, cur, row: dict) -> None:
    action = row.get("action")
    if row.get("acknowledged"):
        logger.debug("[SKIP] turn=%s already ack'd", row["id"])
        return

    db.mark_turn_ack(cur, row["id"])

    try:
        if action == "propose":
            process_propose(conn, cur, row)
        elif action == "audit":
            process_audit(conn, cur, row)
        elif action == "run":
            process_run(conn, cur, row)
        else:
            logger.warning("[SKIP] unknown action=%s turn=%s", action, row["id"])
    except Exception as exc:
        _mark_error(cur, row.get("proposal_id"), row["id"], exc)

def handle_turn_by_id(conn, cur, turn_id: int) -> None:
    row = db.fetch_turn(conn, turn_id)
    if not row:
        logger.warning("[TURN] turn_id=%s vanished", turn_id)
        return
    handle_turn(conn, cur, row)

# ────────────────────── COOLDOWN ──────────────────────

def _cooldown_active(cur) -> bool:
    if COOLDOWN_SEC <= 0:
        return False
    cur.execute(
        "SELECT updated_at FROM proposals WHERE status = 'complete' ORDER BY updated_at DESC LIMIT 1"
    )
    row = cur.fetchone()
    if not row:
        return False
    elapsed = (datetime.utcnow() - row["updated_at"]).total_seconds()
    if elapsed < COOLDOWN_SEC:
        logger.info("[COOLDOWN] %ds remaining before next proposal", COOLDOWN_SEC - int(elapsed))
        return True
    return False

# ────────────────────── DAEMON ──────────────────────

def daemon():
    conn = db.get_conn()
    db.listen_new_turn(conn)
    logger.info("═" * 60)
    logger.info("ORCHESTRATOR v1 + branching started")
    logger.info("PostgreSQL DSN: %s", db.DSN)
    logger.info("Cooldown:       %ds", COOLDOWN_SEC)
    logger.info("Max errors:     %d", MAX_ERRORS)
    logger.info("Batch size:     %d", BATCH_SIZE)
    logger.info("Target K:     %d", TARGET_K)
    logger.info("═" * 60)

    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        while True:
            try:
                got = db.wait_for_notify(conn, timeout_sec=NOTIFY_TIMEOUT)
                if not got:
                    pending = db.get_pending_turn(conn, grace_seconds=5)
                    if pending:
                        logger.info("[POLL] picked up pending turn_id=%s action=%s",
                                    pending["id"], pending["action"])
                        handle_turn(conn, cur, pending)
                        # After each processed turn, try advancing any ready batches
                        _maybe_advance_batches(conn, cur)
                    continue

                payloads = db.drain_notifies(conn)
                for payload in payloads:
                    try:
                        data = json.loads(payload)
                        tid = data["turn_id"]
                        logger.info("[NOTIFY] turn_id=%s agent=%s action=%s batch=%s",
                                    tid, data.get("agent_name"), data.get("action"),
                                    data.get("batch_id"))
                        handle_turn_by_id(conn, cur, tid)
                        # After each processed turn, try advancing any ready batches
                        _maybe_advance_batches(conn, cur)
                    except Exception as exc:
                        logger.error("[NOTIFY] parse/handle error on %s: %s", payload, exc)

            except KeyboardInterrupt:
                logger.info("[SHUTDOWN] KeyboardInterrupt")
                break
            except Exception as exc:
                logger.exception("[DAEMON] top-level error: %s", exc)
                time.sleep(5)

    logger.info("[SHUTDOWN] daemon exited")

def _maybe_advance_batches(conn, cur):
    """After any turn completes, check if any batch is ready to advance."""
    try:
        cur.execute(
            """SELECT id FROM batches
               WHERE status IN ('collecting','auditing','running')"""
        )
        for row in cur.fetchall():
            batch_manager.advance_batch(conn, cur, row["id"], selector.select_winners, db)
    except Exception:
        pass  # Non-fatal: will retry on next turn


# ────────────────────── CLI COMMANDS ──────────────────────

def cmd_branch(round_no: int = 1, branch_size: int = None, target_k: int = None):
    """Bootstrap a new batch: create N parallel proposals off the seed thesis."""
    branch_size = branch_size or BATCH_SIZE
    target_k    = target_k or TARGET_K
    conn = db.get_conn()
    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        batch_id = batch_manager.start_next_batch(
            cur, DEFAULT_THESIS_ID, round_no, None,
            selector, db, batch_size=branch_size, target_k=target_k
        )
    logger.info("[BRANCH] batch=%s size=%s k=%s", batch_id, branch_size, target_k)
    print(f"BRANCH  batch_id={batch_id}  size={branch_size}  k={target_k}")

def cmd_status():
    conn = db.get_conn()
    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        print("\n═══ BATCHES ═══")
        cur.execute("""
            SELECT id, thesis_id, round, batch_size, target_k, parent_proposal_id,
                   status, created_at, completed_at
            FROM batches ORDER BY id DESC LIMIT 8
        """)
        for r in cur.fetchall():
            print(f"  id={r['id']} thesis={r['thesis_id']} round={r['round']} "
                  f"size={r['batch_size']} k={r['target_k']} "
                  f"parent={r['parent_proposal_id']} status={r['status']}")

        print("\n═══ PROPOSALS ═══")
        cur.execute("""
            SELECT id, thesis_id, parent_id, batch_id, round, proposing_agent, status,
                   created_at, updated_at
            FROM proposals ORDER BY id DESC LIMIT 12
        """)
        for r in cur.fetchall():
            print(f"  id={r['id']} t={r['thesis_id']} parent={r['parent_id']} "
                  f"batch={r['batch_id']} round={r['round']} "
                  f"agent={r['proposing_agent']} status={r['status']} "
                  f"updated={r['updated_at']}")

        print("\n═══ AGENT TURNS ═══")
        cur.execute("""
            SELECT id, proposal_id, batch_id, round, agent_name, action,
                   acknowledged, created_at
            FROM agent_turns ORDER BY id DESC LIMIT 15
        """)
        for r in cur.fetchall():
            stat = r['acknowledged']
            print(f"  id={r['id']} prop={r['proposal_id']} batch={r['batch_id']} "
                  f"round={r['round']} agent={r['agent_name']} action={r['action']} "
                  f"ack={stat} {r['created_at']}")

def cmd_once(turn_id: int):
    conn = db.get_conn()
    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        row = db.fetch_turn(conn, turn_id)
        if not row:
            print(f"Turn {turn_id} not found")
            return
        print(f"Processing turn_id={turn_id} action={row['action']} agent={row['agent_name']}")
        handle_turn(conn, cur, row)
        print("Done.")

# ────────────────────── ENTRYPOINT ──────────────────────

if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="Autoresearch Agent Orchestrator v1 + branching")
    sub = ap.add_subparsers(dest="command", required=True)

    p_daemon = sub.add_parser("daemon", help="start the background loop")

    p_branch = sub.add_parser("branch", help="start a new batch off the seed thesis")
    p_branch.add_argument("--round", type=int, default=1)
    p_branch.add_argument("--size", type=int, default=BATCH_SIZE)
    p_branch.add_argument("--k", type=int, default=TARGET_K)

    p_status = sub.add_parser("status", help="show database state")

    p_once = sub.add_parser("once", help="process a single turn by id")
    p_once.add_argument("--turn-id", type=int, required=True)

    args = ap.parse_args()

    if args.command == "daemon":
        daemon()
    elif args.command == "branch":
        cmd_branch(args.round, branch_size=args.size, target_k=args.k)
    elif args.command == "status":
        cmd_status()
    elif args.command == "once":
        cmd_once(args.turn_id)
