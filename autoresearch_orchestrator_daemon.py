#!/usr/bin/env python3
"""autoresearch_orchestrator_daemon.py
───────────────────────────────────────────────────────────────────
PostgreSQL LISTEN/NOTIFY orchestrator for turn-taking agent
research loops.

No Hermes CLI interactivity — the daemon receives turn notifications,
spawns agents via subprocess, and writes results back to PostgreSQL.
Start under tmux or systemd:   python3 autoresearch_orchestrator_daemon.py
───────────────────────────────────────────────────────────────────"""

import os, sys, json, time, subprocess, select, textwrap, logging
from datetime import datetime
from pathlib import Path

import psycopg2
from psycopg2.extras import RealDictCursor

# ---------------------------------------------------------------------------
# SETTINGS
# ---------------------------------------------------------------------------
DSN           = os.getenv("AUTORESEARCH_DSN", "postgresql:///cryptonarratives")
AGENT_TIMEOUT = int(os.getenv("AGENT_TIMEOUT", "600"))     # seconds
POLL_INTERVAL = float(os.getenv("POLL_INTERVAL", "5"))       # fallback poll (sec)
LOG_PATH      = Path(os.getenv("AUTORESEARCH_LOG",
                              str(Path.home() / "autoresearch_daemon.log")))
WORKSPACE     = Path("/home/cryptonarratives/work/volumeturnovermultiple")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.FileHandler(LOG_PATH), logging.StreamHandler()]
)
logger = logging.getLogger("orchestrator")

# ---------------------------------------------------------------------------
# HELPERS
# ---------------------------------------------------------------------------

def get_conn(**kw):
    conn = psycopg2.connect(DSN, **kw)
    conn.set_isolation_level(psycopg2.extensions.ISOLATION_LEVEL_AUTOCOMMIT)
    return conn

def log_turn(cursor, experiment_id: int, round_no: int, agent_name: str,
             action: str, payload: dict, result: dict = None):
    payload.setdefault("timestamp_utc", datetime.utcnow().isoformat())
    cursor.execute(
        """INSERT INTO agent_turns
           (experiment_id, round, agent_name, action, payload, result_json)
           VALUES (%s, %s, %s, %s, %s, %s)
           RETURNING id""",
        (experiment_id, round_no, agent_name, action,
         json.dumps(payload), json.dumps(result) if result else None)
    )
    turn_id = cursor.fetchone()[0]
    return turn_id

def run_agent(agent_name: str, directive: str, timeout: int = AGENT_TIMEOUT) -> dict:
    """Invoke the agent via subprocess (non-interactive).

    Expects a Hermes-compatible agent that prints a single JSON object
    as its last line when run with --autonomous flag.  If that fails,
    captures stdout + stderr and returns wrapped dict.
    """
    # Hermes does not natively support --autonomous, so here we run hermes
    # interactively injecting the directive via stdin.  This is a shim until
    # a proper API exists.
    hermes_cmd = ["hermes", "--profile", agent_name, "chat"]

    logger.info("[RUN_AGENT] %s  directive_chars=%s", agent_name, len(directive))
    t0 = time.time()
    try:
        proc = subprocess.run(
            hermes_cmd,
            input=directive + "\n/quit\n",
            capture_output=True,
            text=True,
            timeout=timeout,
            cwd=WORKSPACE
        )
        elapsed = time.time() - t0
        stdout_tail = proc.stdout.strip().splitlines()[-50:]
        return {
            "ok": proc.returncode == 0,
            "returncode": proc.returncode,
            "elapsed_sec": round(elapsed, 2),
            "stdout_tail": stdout_tail,
            "stderr_tail": proc.stderr.strip().splitlines()[-20:] if proc.stderr else [],
            "full_stdout_len": len(proc.stdout)
        }
    except subprocess.TimeoutExpired as exc:
        return {
            "ok": False,
            "error": "timeout",
            "timeout_sec": timeout,
            "stdout_tail": (exc.stdout or "").strip().splitlines()[-50:],
            "stderr_tail": (exc.stderr or "").strip().splitlines()[-20:]
        }
    except Exception as exc:
        return {"ok": False, "error": str(exc)}

def next_agent_turn(cursor, turn_row: dict, audit_notes: str = None,
                    results: dict = None, status: str = None):
    """After a step completes, insert the next turn row + NOTIFY."""
    action_map = {
        "propose": "audit",
        "audit":   "run",
        "run":     "report",
        "report":  "complete"
    }
    current_action = turn_row["action"]
    next_action = action_map.get(current_action, "complete")

    next_agent = "peter" if turn_row["agent_name"] == "afonso" else "afonso"

    payload = {
        "prev_turn_id": turn_row["id"],
        "prev_action": current_action,
        "prev_agent": turn_row["agent_name"],
        "notes": audit_notes,
        "status": status,
        "results": results,
        "timestamp_utc": datetime.utcnow().isoformat()
    }

    cursor.execute(
        """INSERT INTO agent_turns
           (experiment_id, round, agent_name, action, payload)
           VALUES (%s, %s, %s, %s, %s)
           RETURNING id""",
        (turn_row["experiment_id"], turn_row["round"], next_agent, next_action,
         json.dumps(payload))
    )
    new_id = cursor.fetchone()[0]
    logger.info("[NEXT_TURN] id=%s agent=%s action=%s", new_id, next_agent, next_action)
    return new_id

# ---------------------------------------------------------------------------
# MAIN DAEMON LOOP
# ---------------------------------------------------------------------------

def daemon():
    conn = get_conn()
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("LISTEN new_turn;")
    logger.info("[DAEMON] LISTEN new_turn on %s", DSN)

    while True:
        # Wait for NOTIFY (with a periodic poll fallback so we survive
        # disconnects or missed events).
        readable, _, _ = select.select([conn], [], [], POLL_INTERVAL)
        if readable:
            conn.poll()
            while conn.notifies:
                n = conn.notifies.pop(0)
                handle_notify(cur, n.payload)
        else:
            # fallback poll: any un-acknowledged turns older than 5s
            poll_pending(cur)

def handle_notify(cur, payload_str: str):
    payload = json.loads(payload_str)
    turn_id = payload["turn_id"]
    logger.info("[NOTIFY] turn_id=%s agent=%s action=%s",
                turn_id, payload.get("agent_name"), payload.get("action"))
    process_turn(cur, turn_id)

def poll_pending(cur):
    """Catch any rows that arrived without a NOTIFY (rare, but safe)."""
    cur.execute(
        """SELECT * FROM agent_turns
           WHERE acknowledged = false
             AND created_at < NOW() - INTERVAL '5 seconds'
           ORDER BY id ASC
           LIMIT 1"""
    )
    row = cur.fetchone()
    if row:
        logger.info("[POLL] picked up pending turn_id=%s", row["id"])
        process_turn(cur, row["id"])

def process_turn(cur, turn_id: int):
    cur.execute("SELECT * FROM agent_turns WHERE id = %s", (turn_id,))
    row = cur.fetchone()
    if not row:
        logger.warning("[PROCESS] turn_id=%s vanished", turn_id)
        return

    if row["acknowledged"]:
        logger.info("[PROCESS] turn_id=%s already ack'd, skip", turn_id)
        return

    # Mark as being worked on
    cur.execute(
        "UPDATE agent_turns SET acknowledged = true, processed_at = now() WHERE id = %s",
        (turn_id,)
    )

    agent  = row["agent_name"]
    action = row["action"]
    payload = row["payload"]
    exp_id = row["experiment_id"]
    round_no = row["round"]

    # Prepare directive
    if action == "propose":
        directive = directive_propose(payload, round_no)
    elif action == "audit":
        directive = directive_audit(payload, round_no, exp_id)
    elif action == "run":
        directive = directive_run(payload, round_no, exp_id)
    elif action == "report":
        directive = directive_report(payload, round_no, exp_id)
    else:
        logger.info("[PROCESS] terminal action=%s for turn_id=%s", action, turn_id)
        return

    # Invoke the agent
    result = run_agent(agent, directive)

    # Save result back into the same row
    cur.execute(
        "UPDATE agent_turns SET result_json = %s WHERE id = %s",
        (json.dumps(result), turn_id)
    )

    # Determine next step logic based on audit
    if action == "audit":
        approved = result.get("ok") and "APPROVED" in "\n".join(result.get("stdout_tail", []))
        if approved:
            cur.execute(
                "UPDATE experiments SET status='approved', audit_notes=%s WHERE id = %s",
                ("\n".join(result.get("stdout_tail", [])), exp_id)
            )
            next_agent_turn(cur, row, status="approved")
        else:
            cur.execute(
                "UPDATE experiments SET status='rejected', audit_notes=%s WHERE id = %s",
                ("\n".join(result.get("stdout_tail", [])), exp_id)
            )
            # back to proposer for revision
            next_agent_turn(cur, row, status="rejected")
    elif action in ("run", "report"):
        next_agent_turn(cur, row, status="done")
    else:
        # propose -> always goes to audit
        next_agent_turn(cur, row)

# ---------------------------------------------------------------------------
# DIRECTIVE BUILDERS
# ---------------------------------------------------------------------------

def directive_propose(payload: dict, round_no: int) -> str:
    # For Afonso: generate a new experiment proposal
    return textwrap.dedent(f"""\
        You are Afonso, a quantitative-finance researcher.

        ROUND {round_no}. Your task is to PROPOSE exactly one new experiment
        for the workspace {WORKSPACE.name}.  The experiment MUST be a
        discrete episode discovery-engine experiment (symbol basket, threshold crossing,
        peak-OI-distance ranking) on the 5-minute Binance dataset.

        Constraints:
        - Use ONLY symbols and time-frames available in /home/cryptonarratives/cryptodata
        - Keep OI basket definition consistent with the codebase
        - Prefer mean_ratio over peak_ratio (sustained pressure)
        - Propose specific thresholds; justify numerically

        Return your proposal as a single JSON object (last line of output):
        {{"symbol_filter": "...", "start_date": "...", "end_date": "...",
         "oi_threshold": float, "turnover_multiple": float,
         "rationale": "...", "proposed_code": "..."}}
    """)

def directive_audit(payload: dict, round_no: int, exp_id: int) -> str:
    # For Peter: review the proposal
    return textwrap.dedent(f"""\
        You are Peter, a senior quantitative-finance researcher.

        ROUND {round_no}, experiment {exp_id}.  Afonso has proposed an
        experiment.  AUDIT the rationale, numerical sanity, and code quality.

        Rules:
        - If you APPROVE, print a line containing APPROVED and a concise
          justification.
        - If you REJECT, print a line containing REJECTED, list the flaws,
          and specify what Afonso must revise.
        - Base your audit strictly on the data schema and known constraints
          (5-min bars, 24h rolling turnover, OI snapshot).

        The experiment proposal is available in the `experiments` table
        under id={exp_id}.  You may query it via SQL if you open a psql
        connection or read the PostgreSQL table directly.
    """)

def directive_run(payload: dict, round_no: int, exp_id: int) -> str:
    return textwrap.dedent(f"""\
        You are Afonso. Experiment {exp_id} has been APPROVED.
        EXECUTE it using the existing CLI discovery-engine in workspace {WORKSPACE}.

        Steps:
        1. Read experiment parameters from experiments.id={exp_id}
        2. Run the discrete episode discovery-engine with those parameters
        3. Capture surface-analysis results and Sharpe ratios
        4. Save outputs to the artifacts directory
        5. Return a JSON summary: {{"sharpe_48h": float, "return_48h": float,
           "n_episodes": int, "output_path": "...", "notes": "..."}}
    """)

def directive_report(payload: dict, round_no: int, exp_id: int) -> str:
    return textwrap.dedent(f"""\
        You are Peter. Experiment {exp_id} has finished executing.
        GENERATE a concise Markdown report summarising:
        - hypothesis, method, key metrics at 6h/24h/48h
        - the 'best square' (48h horizon, greatest sample size, Sharpe tie-break)
        - actionable advice for the next round

        Write the report to artifacts/reports/exp_{exp_id}_report.md
        and return only a JSON confirmation:
        {{"report_path": "artifacts/reports/exp_{exp_id}_report.md"}}
    """)

# ---------------------------------------------------------------------------
# CLI ENTRYPOINTS
# ---------------------------------------------------------------------------

def cmd_init_experiment(symbol_filter: str = None, rounds: int = 10):
    """Bootstrap the first experiment + first turn manually."""
    conn = get_conn()
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute(
        """INSERT INTO experiments (round, proposing_agent, proposed_params)
           VALUES (%s, %s, %s) RETURNING id""",
        (1, "afonso", json.dumps({"symbol_filter": symbol_filter or "all", "rounds": rounds}))
    )
    exp_id = cur.fetchone()["id"]
    cur.execute(
        """INSERT INTO agent_turns (experiment_id, round, agent_name, action, payload)
           VALUES (%s, %s, %s, %s, %s)""",
        (exp_id, 1, "afonso", "propose", json.dumps({"goal": "init", "rounds": rounds}))
    )
    logger.info("[INIT] experiment_id=%s rounds=%s", exp_id, rounds)
    print(f"INIT experiment_id={exp_id}")

def cmd_status():
    conn = get_conn()
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("SELECT * FROM experiments ORDER BY id DESC LIMIT 10")
    print("EXPERIMENTS:")
    for r in cur.fetchall():
        print(f"  id={r['id']} round={r['round']} agent={r['proposing_agent']} "
              f"status={r['status']} created_at={r['created_at']}")
    cur.execute("SELECT * FROM agent_turns ORDER BY id DESC LIMIT 10")
    print("\nAGENT TURNS:")
    for r in cur.fetchall():
        print(f"  id={r['id']} exp={r['experiment_id']} round={r['round']} "
              f"agent={r['agent_name']} action={r['action']} ack={r['acknowledged']}")

# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="Autoresearch Orchestrator Daemon")
    ap.add_argument("command", choices=["daemon", "init", "status"])
    ap.add_argument("--symbol-filter", default=None)
    ap.add_argument("--rounds", type=int, default=10)
    args = ap.parse_args()

    if args.command == "daemon":
        try:
            daemon()
        except KeyboardInterrupt:
            logger.info("[DAEMON] shutting down")
    elif args.command == "init":
        cmd_init_experiment(args.symbol_filter, args.rounds)
    elif args.command == "status":
        cmd_status()
