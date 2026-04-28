#!/usr/bin/env python3
"""orchestrator.py — PostgreSQL LISTEN/NOTIFY agent orchestrator

State-machine based back-and-forth for Afonso (proposer) and Peter (auditor).
PostgreSQL is the shared state. Hermes profiles are the thinkers.

CRITICAL CONTRACT: no turn is created until the previous one is fully resolved.
No phantom turns exist in the database.

Start under tmux:
    python3 orchestrator.py daemon

Bootstrap first experiment:
    python3 orchestrator.py init

Watch status:
    python3 orchestrator.py status

Environment:
    AUTORESEARCH_DSN   → PostgreSQL connection string
    ORCHESTRATOR_LOG   → log file path
    COOLDOWN_SEC       → seconds between completed experiments (default 300)
    MAX_CONSECUTIVE_ERRORS → abort after this many errors (default 3)
"""

import os, sys, json, time, logging
from datetime import datetime, timedelta
from pathlib import Path

import psycopg2
from psycopg2.extras import RealDictCursor

from tools import hermes_runner, extractors, validator
import db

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
COOLDOWN_SEC = int(os.getenv("COOLDOWN_SEC", "300"))
MAX_ERRORS   = int(os.getenv("MAX_CONSECUTIVE_ERRORS", "3"))

BASE_DIR   = Path(__file__).parent.resolve()
PROMPT_DIR = BASE_DIR / "prompts"

_consecutive_errors = 0

# ────────────────────── PROMPT BUILDERS ──────────────────────

def _slurp(path: Path) -> str:
    return path.read_text(encoding="utf-8") if path.exists() else ""

def compose_afonso_prompt(conn, turn_row: dict) -> str:
    sys_prompt = _slurp(PROMPT_DIR / "afonso_proposer.md")
    parts = [sys_prompt, ""]
    parts.append(f"ROUND: {turn_row['round']}  |  EXPERIMENT: {turn_row['experiment_id']}")
    if turn_row.get("payload"):
        payload = turn_row["payload"]
        if isinstance(payload, str):
            payload = json.loads(payload)
        fb = payload.get("feedback")
        if fb:
            parts.append(f"\nPETER'S AUDIT FEEDBACK TO ADDRESS:\n{fb}")
    parts.append(
        f"\n=== YOUR TURN ===\nPropose the next experiment "
        f"for ROUND {turn_row['round']}. Return a JSON code block."
    )
    return "\n".join(parts)

def compose_peter_prompt(conn, turn_row: dict) -> str:
    sys_prompt = _slurp(PROMPT_DIR / "peter_auditor.md")
    payload = turn_row.get("payload") or {}
    if isinstance(payload, dict) and "proposal" in payload:
        raw = json.dumps(payload["proposal"], indent=2)
    else:
        exp = db.fetch_experiment(conn, turn_row["experiment_id"])
        raw = json.dumps(exp["proposed_params"], indent=2) if exp else "NO PROPOSAL"
    return "\n".join([
        sys_prompt, "",
        f"=== PROPOSAL TO AUDIT ===\n{raw}", "",
        "=== YOUR TURN ===\nDeliver APPROVED or REJECTED with specific flaws."
    ])

def compose_runner_prompt(conn, turn_row: dict) -> str:
    exp = db.fetch_experiment(conn, turn_row["experiment_id"])
    params = exp["proposed_params"] if exp else {}
    return (
        "You are Afonso. Your proposal has been APPROVED.\n\n"
        f"```json\n{json.dumps(params, indent=2)}\n```\n\n"
        "Generate the exact shell command to run the vturnover CLI discovery-engine. "
        "Return the command inside a bash code block."
    )

# ────────────────────── SESSION LOOKUP ──────────────────────

def get_latest_session(cur, experiment_id: int, agent_name: str) -> str | None:
    """Return the last known hermes session_id for this experiment/agent.
    Must use result_json IS NOT NULL to avoid unprocessed turns."""
    cur.execute(
        """SELECT result_json FROM agent_turns
           WHERE experiment_id=%s AND agent_name=%s
             AND result_json IS NOT NULL
           ORDER BY id DESC LIMIT 1""",
        (experiment_id, agent_name)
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

def _mark_error(cur, exp_id: int, turn_id: int, exc: Exception) -> None:
    global _consecutive_errors
    _consecutive_errors += 1
    logger.exception("[TURN] error on turn=%s exp=%s: %s", turn_id, exp_id, exc)
    try:
        db.update_experiment_status(cur, exp_id, "error", results={"error": str(exc), "at": datetime.utcnow().isoformat()})
        db.update_turn_result(cur, turn_id, {"ok": False, "error": str(exc)})
    except Exception:
        pass
    if _consecutive_errors >= MAX_ERRORS:
        logger.critical("FATAL: %d consecutive errors — halting daemon", _consecutive_errors)
        raise RuntimeError("Too many consecutive errors — shutting down")

def process_propose(conn, cur, turn_row: dict) -> None:
    """Afonso proposes → validate → store → create Peter audit turn."""
    exp_id   = turn_row["experiment_id"]
    round_no = turn_row["round"]
    turn_id  = turn_row["id"]

    logger.info("[PROPOSE] exp=%s round=%s turn=%s", exp_id, round_no, turn_id)
    session_id = get_latest_session(cur, exp_id, "afonso")

    prompt = compose_afonso_prompt(conn, turn_row)
    raw    = hermes_runner.run_hermes("afonso", prompt, session_id=session_id)
    db.update_turn_result(cur, turn_id, raw)

    # Contract check 1: Afonso must return a JSON block
    text = raw.get("clean_response", raw.get("stdout", ""))
    proposal = extractors.extract_json(text)

    if proposal is None:
        logger.error("[PROPOSE] no JSON extracted for exp=%s", exp_id)
        db.update_experiment_status(cur, exp_id, "rejected", params={"parse_error": text[-500:]})
        return  # Do NOT create audit turn. This experiment is dead.

    # Contract check 2: schema validation
    errors = validator.validate_proposal(proposal)
    if errors:
        logger.error("[PROPOSE] validation failed: %s", errors)
        db.update_experiment_status(cur, exp_id, "rejected", params=proposal)
        return  # Do NOT create audit turn.

    # Proposal is solid — advance state and create audit turn
    db.update_experiment_status(cur, exp_id, "proposed", params=proposal)
    db.insert_turn(cur, exp_id, round_no, "peter", "audit",
                   {"proposal": proposal})
    logger.info("[PROPOSE] OK → audit created")
    _consecutive_errors = 0

def process_audit(conn, cur, turn_row: dict) -> None:
    """Peter audits → store → create run or revision turn."""
    exp_id   = turn_row["experiment_id"]
    round_no = turn_row["round"]
    turn_id  = turn_row["id"]

    logger.info("[AUDIT] exp=%s round=%s turn=%s", exp_id, round_no, turn_id)
    session_id = get_latest_session(cur, exp_id, "peter")

    prompt = compose_peter_prompt(conn, turn_row)
    raw    = hermes_runner.run_hermes("peter", prompt, session_id=session_id)
    db.update_turn_result(cur, turn_id, raw)

    text = raw.get("clean_response", raw.get("stdout", ""))
    approved, notes, _ = validator.validate_audit_response(text)
    logger.info("[AUDIT] approved=%s notes=%s", approved, notes[:200])

    if approved:
        db.update_experiment_status(cur, exp_id, "approved", results={"audit_notes": notes[:1000]})
        db.insert_turn(cur, exp_id, round_no, "afonso", "run", {"status": "approved"})
        logger.info("[AUDIT] APPROVED → run created")
    else:
        db.update_experiment_status(cur, exp_id, "rejected", results={"audit_notes": notes[:1000]})
        db.insert_turn(cur, exp_id, round_no + 1, "afonso", "propose",
                        {"feedback": notes, "status": "revision"})
        logger.info("[AUDIT] REJECTED → revision round=%s", round_no + 1)
    _consecutive_errors = 0

def process_run(conn, cur, turn_row: dict) -> None:
    """Execute approved experiment. Placeholder — auto-completes."""
    exp_id   = turn_row["experiment_id"]
    round_no = turn_row["round"]
    turn_id  = turn_row["id"]

    logger.info("[RUN] exp=%s round=%s turn=%s", exp_id, round_no, turn_id)

    # In future: dispatch Afonso to generate CLI command, actually run it, surface
    # For now, auto-complete with a marker
    db.update_experiment_status(
        cur, exp_id, "complete",
        results={"run_status": "placeholder", "executed_at": datetime.utcnow().isoformat()}
    )
    db.update_turn_result(cur, turn_id, {"ok": True, "note": "placeholder"})
    logger.info("[RUN] placeholder complete exp=%s", exp_id)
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
        _mark_error(cur, row["experiment_id"], row["id"], exc)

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
        "SELECT updated_at FROM experiments WHERE status = 'complete' ORDER BY updated_at DESC LIMIT 1"
    )
    row = cur.fetchone()
    if not row:
        return False
    elapsed = (datetime.utcnow() - row["updated_at"]).total_seconds()
    if elapsed < COOLDOWN_SEC:
        logger.info("[COOLDOWN] %ds remaining before next experiment", COOLDOWN_SEC - int(elapsed))
        return True
    return False

# ────────────────────── DAEMON ──────────────────────

def daemon():
    conn = db.get_conn()
    db.listen_new_turn(conn)
    logger.info("═" * 60)
    logger.info("ORCHESTRATOR started")
    logger.info("PostgreSQL DSN: %s", db.DSN)
    logger.info("Cooldown:       %ds", COOLDOWN_SEC)
    logger.info("Max errors:     %d", MAX_ERRORS)
    logger.info("═" * 60)

    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        while True:
            try:
                # Wait for NOTIFY or poll
                got = db.wait_for_notify(conn, timeout_sec=NOTIFY_TIMEOUT)
                if not got:
                    # If nothing pending, maybe start the next experiment after cooldown
                    pending = db.get_pending_turn(conn, grace_seconds=5)
                    if pending:
                        logger.info("[POLL] picked up pending turn_id=%s action=%s",
                                    pending["id"], pending["action"])
                        handle_turn(conn, cur, pending)
                    continue

                # A turn was signalled — process it
                payloads = db.drain_notifies(conn)
                for payload in payloads:
                    try:
                        data = json.loads(payload)
                        tid = data["turn_id"]
                        logger.info("[NOTIFY] turn_id=%s agent=%s action=%s",
                                    tid, data.get("agent_name"), data.get("action"))
                        handle_turn_by_id(conn, cur, tid)
                    except Exception as exc:
                        logger.error("[NOTIFY] parse/handle error on %s: %s", payload, exc)

            except KeyboardInterrupt:
                logger.info("[SHUTDOWN] KeyboardInterrupt")
                break
            except Exception as exc:
                logger.exception("[DAEMON] top-level error: %s", exc)
                time.sleep(5)

    logger.info("[SHUTDOWN] daemon exited")

# ────────────────────── CLI COMMANDS ──────────────────────

def cmd_init(round_no: int = 1):
    conn = db.get_conn()
    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        exp_id = db.insert_experiment(cur, round_no, "afonso", {"status": "init"})
        turn_id = db.insert_turn(cur, exp_id, round_no, "afonso", "propose",
                                   {"status": "init"})
    logger.info("[INIT] experiment=%s turn=%s", exp_id, turn_id)
    print(f"INIT  experiment_id={exp_id}  turn_id={turn_id}")

def cmd_status():
    conn = db.get_conn()
    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        print("\n═══ EXPERIMENTS ═══")
        cur.execute("""
            SELECT id, round, proposing_agent, status, created_at, updated_at
            FROM experiments ORDER BY id DESC LIMIT 10
        """)
        for r in cur.fetchall():
            print(f"  id={r['id']} round={r['round']} agent={r['proposing_agent']} status={r['status']} updated={r['updated_at']}")

        print("\n═══ AGENT TURNS ═══")
        cur.execute("""
            SELECT id, experiment_id, round, agent_name, action, acknowledged, created_at
            FROM agent_turns ORDER BY id DESC LIMIT 15
        """)
        for r in cur.fetchall():
            stat = r['acknowledged']
            print(f"  id={r['id']} exp={r['experiment_id']} round={r['round']} agent={r['agent_name']} action={r['action']} ack={stat} {r['created_at']}")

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
    ap = argparse.ArgumentParser(description="Autoresearch Agent Orchestrator")
    ap.add_argument("command", choices=["daemon", "init", "status", "once"])
    ap.add_argument("--round", type=int, default=1)
    ap.add_argument("--turn-id", type=int, default=None)
    args = ap.parse_args()

    if args.command == "daemon":
        daemon()
    elif args.command == "init":
        cmd_init(args.round)
    elif args.command == "status":
        cmd_status()
    elif args.command == "once":
        if args.turn_id is None:
            print("Usage: orchestrator.py once --turn-id N")
            sys.exit(1)
        cmd_once(args.turn_id)
