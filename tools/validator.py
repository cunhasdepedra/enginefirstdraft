#!/usr/bin/env python3
"""validator.py — schema validation for agent outputs (Stage 4 aware)

Hardened validation with specific error messages so agents know exactly
what to fix on revision.

Now also validates against parameter_space if provided.
"""

import json
from typing import List, Optional

# ------------------------------------------------------------------
# Stage-1: hardcoded schema (keys + types + minimal value checks)
# ------------------------------------------------------------------
REQUIRED_PROPOSAL_KEYS = {
    "symbol_filter": (str,),
    "time_range": (dict,),
    "oi_basket_n": (int,),
    "turnover_threshold": (int, float),
    "cooldown_hours": (int, float),
    "exit_horizons": (list,),
    "rationale": (str,),
    "expected_output_dir": (str,),
}

def validate_proposal(d: dict, strict: bool = True) -> List[str]:
    """Returns empty list if valid; otherwise list of specific error strings."""
    errors = []
    if not isinstance(d, dict):
        return ["Top-level value is not a JSON object"]

    for key, expected_types in REQUIRED_PROPOSAL_KEYS.items():
        if key not in d:
            errors.append(f"Missing required key: '{key}'")
            continue
        val = d[key]
        # Allow null for symbol_filter
        if key == "symbol_filter" and val is None:
            continue
        if not isinstance(val, expected_types):
            type_names = "|".join(t.__name__ for t in expected_types)
            errors.append(f"'{key}' must be {type_names}, got {type(val).__name__}")
            continue
        # value-level checks
        if key == "time_range" and isinstance(val, dict):
            for sub in ("start", "end"):
                if sub not in val:
                    errors.append(f"time_range missing '{sub}'")
            if "start" in val and "end" in val:
                start = str(val["start"])
                end = str(val["end"])
                if not (len(start) == 10 and start[4] == '-' and start[7] == '-'):
                    errors.append("time_range.start does not look like YYYY-MM-DD")
                if not (len(end) == 10 and end[4] == '-' and end[7] == '-'):
                    errors.append("time_range.end does not look like YYYY-MM-DD")
        if key in ("turnover_threshold", "cooldown_hours") and isinstance(val, (int, float)):
            if val <= 0:
                errors.append(f"'{key}' must be positive, got {val}")
        if key == "oi_basket_n" and isinstance(val, int):
            if val < 1:
                errors.append(f"'{key}' must be >= 1, got {val}")
        if key == "expected_output_dir" and isinstance(val, str):
            if not val.startswith("artifacts/"):
                errors.append(f"'{key}' must start with 'artifacts/', got '{val}'")
        if key == "exit_horizons" and isinstance(val, list):
            for i, v in enumerate(val):
                if not isinstance(v, int) or v <= 0:
                    errors.append(f"exit_horizons[{i}] must be a positive int, got {v}")
        if key == "rationale" and isinstance(val, str):
            if len(val.strip()) < 5:
                errors.append("rationale is too short (< 5 chars)")

    # Stage 4: if parameter_space is present in d, use it too
    if "parameter_space" in d and isinstance(d["parameter_space"], dict):
        from tools.parameter_space import ParameterSpace
        ps = ParameterSpace(d["parameter_space"])
        errors.extend(ps.validate(d))

    return errors


def validate_audit_response(text: str) -> tuple:
    """Parse Peter's verdict.

    Returns:
        (approved: bool, notes: str, raw: str)
    """
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return (False, "Empty response", text)
    first = lines[0].upper()
    notes = "\n".join(lines[1:]) if len(lines) > 1 else ""
    if first.startswith("APPROVED"):
        return (True, notes, text)
    elif first.startswith("REJECTED"):
        return (False, notes, text)
    # fuzzy
    joined = " ".join(lines[:3]).upper()
    if "APPROVED" in joined:
        return (True, notes, text)
    if "REJECTED" in joined:
        return (False, notes, text)
    return (False, f"Verdict unclear (first line: {lines[0]})", text)
