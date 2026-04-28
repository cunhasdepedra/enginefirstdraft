#!/usr/bin/env python3
"""json_demo.py — proves the orchestrator pattern

Run this to see how an agent response is captured, validated,
and safely inserted into PostgreSQL by CODE, not by the agent.
"""

import os, sys, json, re, textwrap
from datetime import datetime

import psycopg2
from psycopg2.extras import RealDictCursor

DSN = "postgresql:///cryptonarratives"

# ────────────────────── SIMULATE AFONSO (LLM OUTPUT) ──────────────────────

def fake_afonso_response(round_no: int, prior_feedback="") -> str:
    """This is what the LLM returns — RAW TEXT, not a DB insert."""
    return textwrap.dedent(f"""\
        Round {round_no} proposal:

        I will study the low-OI basket with a turnover threshold of 1.8.
        The data spans 2023-06 to 2025-06. Symbols: BTCUSDT, ETHUSDT.

        ```json
        {{
          "symbol_filter": "BTCUSDT,ETHUSDT",
          "time_range": {{"start":"2023-06-01","end":"2025-06-01"}},
          "oi_basket_n": 50,
          "turnover_threshold": 1.8,
          "cooldown_hours": 72,
          "rationale": "Testing 1.8x turnover on top-2 symbols",
          "expected_output_dir": "artifacts/run_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
        }}
        ```
    """)

# ────────────────────── ORCHESTRATOR: VALIDATE JSON ──────────────────────

REQUIRED_KEYS = {
    "symbol_filter": str,
    "time_range": dict,
    "oi_basket_n": int,
    "turnover_threshold": (int, float),
    "cooldown_hours": (int, float),
    "rationale": str,
    "expected_output_dir": str,
}

def extract_json(text: str) -> dict:
    """Grab the last top-level JSON object from raw LLM output."""
    # Look for ```json ... ``` blocks first
    block_match = re.search(r'```json\s*(.*?)```', text, re.DOTALL)
    if block_match:
        try:
            return json.loads(block_match.group(1))
        except json.JSONDecodeError:
            pass
    # Fallback: find any bare { ... } object
    for m in reversed(list(re.finditer(r'\{[\s\S]*?\}', text))):
        try:
            return json.loads(m.group(0))
        except json.JSONDecodeError:
            continue
    raise ValueError("No valid JSON found in response")

def validate_proposal(d: dict) -> list:
    """Returns list of errors. Empty list = valid."""
    errors = []
    for key, expected_type in REQUIRED_KEYS.items():
        if key not in d:
            errors.append(f"Missing required key: '{key}'")
            continue
        val = d[key]
        if expected_type == dict and not isinstance(val, dict):
            errors.append(f"'{key}' must be a dict, got {type(val).__name__}")
        elif expected_type == str and not isinstance(val, str):
            errors.append(f"'{key}' must be a str, got {type(val).__name__}")
        elif expected_type == int and not isinstance(val, int):
            errors.append(f"'{key}' must be an int, got {type(val).__name__}")
        elif expected_type == (int, float) and not isinstance(val, (int, float)):
            errors.append(f"'{key}' must be numeric, got {type(val).__name__}")
        elif expected_type == (int, float) and val <= 0:
            errors.append(f"'{key}' must be positive, got {val}")
    # extra sanity checks
    if "time_range" in d and isinstance(d["time_range"], dict):
        for sub in ("start", "end"):
            if sub not in d["time_range"]:
                errors.append(f"time_range missing '{sub}'")
    return errors

# ────────────────────── ORCHESTRATOR: WRITE TO POSTGRES ──────────────────────

def save_to_db(round_no: int, agent: str, action: str, payload: dict, result: dict = None):
    conn = psycopg2.connect(DSN)
    conn.set_isolation_level(psycopg2.extensions.ISOLATION_LEVEL_AUTOCOMMIT)
    cur = conn.cursor(cursor_factory=RealDictCursor)

    # ensure experiment exists (simplified)
    cur.execute(
        "INSERT INTO experiments (round, proposing_agent, proposed_params) VALUES (%s,%s,%s) RETURNING id",
        (round_no, agent, json.dumps(payload))
    )
    exp_id = cur.fetchone()["id"]

    cur.execute(
        """INSERT INTO agent_turns (experiment_id, round, agent_name, action, payload, result_json)
           VALUES (%s, %s, %s, %s, %s, %s)""",
        (exp_id, round_no, agent, action, json.dumps(payload), json.dumps(result) if result else None)
    )
    conn.close()
    return exp_id

# ────────────────────── MAIN DEMO ──────────────────────

if __name__ == "__main__":
    print("=" * 60)
    print("DEMO: Agent → Orchestrator → PostgreSQL")
    print("=" * 60)

    # Step 1: agent produces raw text
    raw = fake_afonso_response(round_no=1)
    print("\n--- RAW AGENT OUTPUT (first 300 chars) ---")
    print(raw[:300])

    # Step 2: orchestrator extracts JSON
    try:
        proposal = extract_json(raw)
        print("\n--- EXTRACTED JSON ---")
        print(json.dumps(proposal, indent=2))
    except ValueError as exc:
        print(f"\n❌ JSON EXTRACTION FAILED: {exc}")
        sys.exit(1)

    # Step 3: validate schema
    errors = validate_proposal(proposal)
    if errors:
        print(f"\n❌ VALIDATION FAILED:")
        for e in errors:
            print(f"   - {e}")
        sys.exit(1)
    else:
        print(f"\n✅ SCHEMA VALID PASSED")

    # Step 4: orchestrator writes to PostgreSQL
    exp_id = save_to_db(round_no=1, agent="afonso", action="propose",
                         payload=proposal)
    print(f"\n✅ INSERTED INTO experiments.id={exp_id}")
    print("   The AGENT never touched PostgreSQL. CODE did.")
