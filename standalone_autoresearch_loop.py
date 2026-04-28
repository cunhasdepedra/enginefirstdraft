#!/usr/bin/env python3
"""standalone_autoresearch_loop.py
───────────────────────────────────────────────────────────────────
Standalone Python loop that drives Afonso ↔ Peter research rounds.

No Hermes CLI needed. Instead, this script itself IS the agent.
It:
  1. Generates a prompt for Afonso
  2. Sends prompt to AI API (OpenRouter/any compatible endpoint)
  3. Captures JSON proposal
  4. Writes proposal to PostgreSQL & logs
  5. Generates audit prompt for Peter
  6. Sends to AI API
  7. Captures audit result
  8. If approved → runs code; if rejected → revises

Configure via the CONFIG dict below or environment variables.
───────────────────────────────────────────────────────────────────"""

import os, sys, json, time, textwrap, re, subprocess, logging, random
from datetime import datetime
from pathlib import Path

import psycopg2
from psycopg2.extras import RealDictCursor

# ────────────────────── CONFIG ──────────────────────
CONFIG = {
    "dsn": os.getenv("AUTORESEARCH_DSN", "postgresql:///cryptonarratives"),
    "api_base": os.getenv("OPENROUTER_BASE", "https://openrouter.ai/api/v1"),
    "api_key": os.getenv("OPENROUTER_API_KEY", ""),
    "model_afonso": os.getenv("MODEL_AFONSO", "anthropic/claude-3.5-sonnet"),
    "model_peter":  os.getenv("MODEL_PETER",  "openai/gpt-4o-mini"),
    "max_rounds":   int(os.getenv("MAX_ROUNDS", "10")),
    "workspace":    Path(os.getenv("WORKSPACE",
                                    "/home/cryptonarratives/work/volumeturnovermultiple")),
    "artifacts_dir": Path(os.getenv("ARTIFACTS_DIR",
                                    "/home/cryptonarratives/work/volumeturnovermultiple/artifacts")),
    "auto_execute": os.getenv("AUTO_EXECUTE", "false").lower() == "true",
    "log_file":     Path(os.getenv("AUTORESEARCH_LOG",
                                    str(Path.home() / "autoresearch_loop.log"))),
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(CONFIG["log_file"]),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger("standalone_loop")

# ────────────────────── API ──────────────────────
def api_chat(model: str, messages: list, max_tokens: int = 4096, temperature: float = 0.7) -> str:
    """Call OpenRouter-compatible chat completions endpoint."""
    import requests
    if not CONFIG["api_key"]:
        raise RuntimeError("OPENROUTER_API_KEY not set")
    resp = requests.post(
        f"{CONFIG['api_base']}/chat/completions",
        headers={
            "Authorization": f"Bearer {CONFIG['api_key']}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://localhost",
            "X-Title": "Autoresearch"
        },
        json={
            "model": model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
        },
        timeout=120
    )
    resp.raise_for_status()
    data = resp.json()
    return data["choices"][0]["message"]["content"]

# ────────────────────── DB helpers ──────────────────────
def get_conn(**kw):
    conn = psycopg2.connect(CONFIG["dsn"], **kw)
    conn.set_isolation_level(psycopg2.extensions.ISOLATION_LEVEL_AUTOCOMMIT)
    return conn

def db_init_experiment(round_no: int) -> int:
    conn = get_conn()
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute(
        "INSERT INTO experiments (round, proposing_agent, proposed_params) VALUES (%s,%s,%s) RETURNING id",
        (round_no, "afonso", json.dumps({"status": "init"}))
    )
    exp_id = cur.fetchone()["id"]
    conn.close()
    return exp_id

def db_update_experiment(exp_id: int, status: str, params: dict = None, results: dict = None):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute(
        "UPDATE experiments SET status=%s, proposed_params=COALESCE(%s,proposed_params), results=COALESCE(%s,results), updated_at=now() WHERE id=%s",
        (status, json.dumps(params) if params else None, json.dumps(results) if results else None, exp_id)
    )
    conn.close()

def db_log_turn(exp_id: int, round_no: int, agent: str, action: str, payload: dict, result: dict = None):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute(
        """INSERT INTO agent_turns (experiment_id,round,agent_name,action,payload,result_json)
           VALUES (%s,%s,%s,%s,%s,%s)""",
        (exp_id, round_no, agent, action, json.dumps(payload), json.dumps(result) if result else None)
    )
    conn.close()

# ────────────────────── PROMPT GENERATORS ──────────────────────

def prompt_afonso_propose(round_no: int, prior_feedback: str = "") -> list:
    sys_msg = textwrap.dedent("""\
        You are Afonso, a quantitative-finance researcher specialising in
        cryptocurrency discrete episode discovery. Your job is to PROPOSE
        exactly one new experiment per round.

        Constraints:
        • Workspace: /home/cryptonarratives/work/volumeturnovermultiple
        • Data: 5-minute Binance bars (2023–2025) in /home/cryptonarratives/cryptodata
        • Turnover = 24h rolling quote_volume / open_interest snapshot
        • Prefer sum_open_interest_value, fallback to sum_open_interest
        • OI basket: low open-interest symbols ranked by peak-OI-distance
        • The discovered episodes are threshold-crossing events. Sharpe at 48h is primary.
        • Discrete episode discovery only — no continuous portfolio weighting.

        Output a single compact JSON object (last 30 lines of your reply):
        {
          "symbol_filter": "... or null",
          "time_range": {"start":"YYYY-MM-DD","end":"YYYY-MM-DD"},
          "oi_basket_n": int,
          "turnover_threshold": float,
          "cooldown_hours": float,
          "exit_horizons": [6,24,48],
          "rationale": "...",
          "expected_output_dir": "artifacts/run_YYYYMMDD_HHMMSS"
        }
    """)
    user_msg = f"Round {round_no}. Propose the next experiment."
    if prior_feedback:
        user_msg += f"\n\nPRIOR FEEDBACK (Peter's audit):\n{prior_feedback}\n\nRevise accordingly."
    return [
        {"role": "system", "content": sys_msg},
        {"role": "user", "content": user_msg}
    ]

def prompt_peter_audit(round_no: int, proposal: dict, exp_id: int) -> list:
    sys_msg = textwrap.dedent("""\
        You are Peter, senior quant researcher. AUDIT Afonso's proposal.

        Criteria:
        1.  Numerical sanity: date range spans ≥ 3 months, thresholds are positive,
            horizons are standard [6,24,48].
        2.  Feasibility: does the discovery-engine CLI support these parameters?  Are symbols
            available in the parquet files?
        3.  Novelty: not a direct repeat of a prior experiment in this project.
        4.  Edge cases: OI data gaps, turnover spiking on delisting, etc.

        Verdict: print APPROVED or REJECTED on its own line.
        If REJECTED, list concise bullet flaws and a specific revision suggestion.
    """)
    user_msg = f"Round {round_no}, experiment {exp_id}\nProposal JSON:\n```json\n{json.dumps(proposal,indent=2)}\n```"
    return [
        {"role": "system", "content": sys_msg},
        {"role": "user", "content": user_msg}
    ]

def prompt_afonso_execute(round_no: int, proposal: dict, exp_id: int) -> list:
    sys_msg = textwrap.dedent("""\
        You are Afonso. Your proposal has been APPROVED.
        Generate the EXACT shell command-line invocation to run the discrete
        episode discovery-engine in the workspace.  Prefer the existing CLI entrypoint.

        Return your command as a single code block:
        ```bash
cd /home/cryptonarratives/work/volumeturnovermultiple && ...
```
        After the command, provide a one-line JSON confirmation with the expected
        output directory path.
    """)
    user_msg = f"Round {round_no}, experiment {exp_id}\nApproved proposal:\n```json\n{json.dumps(proposal,indent=2)}\n```"
    return [
        {"role": "system", "content": sys_msg},
        {"role": "user", "content": user_msg}
    ]

def prompt_peter_report(round_no: int, proposal: dict, exp_id: int, run_output: str) -> list:
    sys_msg = textwrap.dedent("""\
        You are Peter. Summarise the completed experiment as a Markdown report.
        Include: hypothesis, method, 6h/24h/48h metrics, 'best square' (48h row,
        greatest sample size first, Sharpe tie-break), and advice for the next round.
        Return the report content inside a Markdown code block.
    """)
    user_msg = f"Round {round_no}, experiment {exp_id}\n```json\n{json.dumps(proposal,indent=2)}\n```\n\nExecution output:\n```\n{run_output[:8000]}\n```"
    return [
        {"role": "system", "content": sys_msg},
        {"role": "user", "content": user_msg}
    ]

# ────────────────────── UTILS ──────────────────────

def extract_json(text: str) -> dict:
    """Grab the last top-level JSON object from the text."""
    candidates = list(re.finditer(r'\{[\s\S]*?\}', text))
    for m in reversed(candidates):
        try:
            return json.loads(m.group(0))
        except json.JSONDecodeError:
            continue
    raise ValueError("No valid JSON object found in response")

def save_report(round_no: int, exp_id: int, content: str):
    CONFIG["artifacts_dir"].mkdir(parents=True, exist_ok=True)
    path = CONFIG["artifacts_dir"] / f"exp_{exp_id}_report.md"
    path.write_text(content, encoding="utf-8")
    logger.info("[REPORT] saved %s", path)
    return path

# ────────────────────── MAIN LOOP ──────────────────────

def run_loop(max_rounds: int = None):
    max_rounds = max_rounds or CONFIG["max_rounds"]
    logger.info("[LOOP] starting for %s rounds", max_rounds)

    prior_feedback = ""
    for r in range(1, max_rounds + 1):
        logger.info("=== ROUND %s ===", r)
        exp_id = db_init_experiment(r)

        # 1) Afonso proposes
        logger.info("[AFONSO] proposing experiment %s", exp_id)
        afonso_msgs = prompt_afonso_propose(r, prior_feedback)
        try:
            afonso_reply = api_chat(CONFIG["model_afonso"], afonso_msgs)
        except Exception as exc:
            logger.error("[AFONSO] API error: %s", exc)
            prior_feedback = f"API error: {exc}. Please retry."
            time.sleep(10)
            continue
        db_log_turn(exp_id, r, "afonso", "propose", {"raw": afonso_reply})
        try:
            proposal = extract_json(afonso_reply)
        except ValueError as exc:
            logger.error("[AFONSO] JSON parse failure: %s", exc)
            prior_feedback = f"Your response did not contain valid compact JSON. Error: {exc}"
            db_update_experiment(exp_id, "rejected", results={"error": str(exc)})
            continue
        db_update_experiment(exp_id, "proposed", params=proposal)
        logger.info("[AFONSO] proposal keys: %s", list(proposal.keys()))

        # 2) Peter audits
        logger.info("[PETER] auditing experiment %s", exp_id)
        peter_msgs = prompt_peter_audit(r, proposal, exp_id)
        try:
            peter_reply = api_chat(CONFIG["model_peter"], peter_msgs, max_tokens=2048, temperature=0.2)
        except Exception as exc:
            logger.error("[PETER] API error: %s", exc)
            prior_feedback = f"Audit API error: {exc}. Treating as rejected."
            db_update_experiment(exp_id, "rejected")
            continue
        db_log_turn(exp_id, r, "peter", "audit", {"raw": peter_reply})
        approved = "APPROVED" in peter_reply.upper()
        logger.info("[PETER] verdict: %s", "APPROVED" if approved else "REJECTED")

        if not approved:
            # strip the verdict line for feedback
            lines = [ln for ln in peter_reply.splitlines() if not ln.strip().upper().startswith("REJECTED")]
            prior_feedback = "\n".join(lines[-10:])
            db_update_experiment(exp_id, "rejected", results={"audit": prior_feedback})
            continue

        db_update_experiment(exp_id, "approved")
        prior_feedback = ""  # reset

        # 3) Afonso generates run command
        logger.info("[AFONSO] generating run command for %s", exp_id)
        exec_msgs = prompt_afonso_execute(r, proposal, exp_id)
        try:
            exec_reply = api_chat(CONFIG["model_afonso"], exec_msgs, max_tokens=2048)
        except Exception as exc:
            logger.error("[AFONSO] exec API error: %s", exc)
            db_update_experiment(exp_id, "rejected", results={"error": str(exc)})
            continue
        db_log_turn(exp_id, r, "afonso", "run", {"raw": exec_reply})
        # Extract shell command from code block
        cmd_match = re.search(r'```bash\n(.*?)```', exec_reply, re.DOTALL)
        cmd = cmd_match.group(1).strip() if cmd_match else None
        if not cmd:
            prior_feedback = "The execution command was missing or malformed. Check your code-block formatting."
            db_update_experiment(exp_id, "rejected", results={"error": "no bash block"})
            continue

        # 4) Execute command (if auto_execute enabled)
        run_output = "(auto_execute disabled)"
        if CONFIG["auto_execute"]:
            logger.info("[RUN] executing: %s", cmd[:120])
            try:
                proc = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=300, cwd=CONFIG["workspace"])
                run_output = f"STDOUT:\n{proc.stdout}\n\nSTDERR:\n{proc.stderr}\n\nRC={proc.returncode}"
                logger.info("[RUN] rc=%s stdout_len=%s", proc.returncode, len(proc.stdout))
            except subprocess.TimeoutExpired:
                run_output = "TIMEOUT after 300s"
                logger.error("[RUN] timeout")
            except Exception as exc:
                run_output = f"Exception: {exc}"
                logger.error("[RUN] exception: %s", exc)
        db_log_turn(exp_id, r, "afonso", "execute_result", {"cmd": cmd, "output_preview": run_output[:2000]})

        # 5) Peter generates report
        logger.info("[PETER] generating report for %s", exp_id)
        report_msgs = prompt_peter_report(r, proposal, exp_id, run_output)
        try:
            report_reply = api_chat(CONFIG["model_peter"], report_msgs, max_tokens=4096)
        except Exception as exc:
            logger.error("[PETER] report API error: %s", exc)
            report_reply = f"Report generation failed: {exc}"
        report_match = re.search(r'```markdown\n(.*?)```', report_reply, re.DOTALL)
        report_md = report_match.group(1) if report_match else report_reply
        report_path = save_report(r, exp_id, report_md)
        db_log_turn(exp_id, r, "peter", "report", {"raw": report_reply[:2000]}, result={"report_path": str(report_path)})

        # Update experiment with results path
        db_update_experiment(exp_id, "complete", results={"report_path": str(report_path)})

        logger.info("[ROUND %s] COMPLETE  experiment=%s  report=%s", r, exp_id, report_path)
        time.sleep(2)

    logger.info("[LOOP] finished %s rounds", max_rounds)

# ────────────────────── CLI ──────────────────────
if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--rounds", type=int, default=None)
    ap.add_argument("--one-shot", action="store_true", help="run one full round then exit")
    ap.add_argument("--auto-execute", action="store_true", help="actually run shell commands")
    args = ap.parse_args()
    if args.auto_execute:
        CONFIG["auto_execute"] = True
        logger.info("AUTO_EXECUTE enabled")
    if args.one_shot:
        CONFIG["max_rounds"] = 1
    run_loop(max_rounds=args.rounds)
