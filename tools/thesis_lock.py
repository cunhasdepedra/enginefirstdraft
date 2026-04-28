#!/usr/bin/env python3
"""thesis_lock.py — deterministic thesis-fidelity guard (Option A)

Runs BEFORE the LLM audit.  Catches drift by construction.
No LLM call wasted on proposals that violate the thesis cage.
"""

from typing import List, Tuple, Optional


def _safe_get(d: Optional[dict], key: str):
    if not d:
        return None
    # Support nested key notation: "time_range:start"
    parts = key.split(":", 1)
    val = d.get(parts[0])
    if len(parts) == 2 and isinstance(val, dict):
        val = val.get(parts[1])
    return val


def check_must_use(params: dict, must_use: List[str]) -> List[str]:
    """Return error strings for every missing must_use key."""
    errors = []
    for key in must_use or []:
        if key.endswith(":"):
            # wildcard: presence of any sub-key under this prefix
            prefix = key.rstrip(":")
            container = params.get(prefix)
            if not isinstance(container, dict) or not container:
                errors.append(f"must_use '{key}': missing or empty '{prefix}' container")
        else:
            if _safe_get(params, key) is None:
                errors.append(f"must_use '{key}': absent from proposal")
    return errors


def check_must_not_change(params: dict,
                          reference_params: dict,
                          must_not_change: List[str]) -> List[str]:
    """Return error strings for every must_not_change key that differs from reference."""
    errors = []
    if not reference_params:
        return errors
    for key in must_not_change or []:
        old = _safe_get(reference_params, key)
        new = _safe_get(params, key)
        if old != new:
            errors.append(
                f"must_not_change '{key}': was {old!r}, now {new!r}"
            )
    return errors


def validate(proposal_params: dict,
             thesis: dict,
             parent_proposal: Optional[dict] = None) -> Tuple[bool, List[str]]:
    """Deterministic thesis-fidelity check.

    Parameters
    ----------
    proposal_params : dict
        The JSONB `proposed_params` from the new proposal row.
    thesis : dict
        The row from the `theses` table (must_use, must_not_change, parameter_space).
    parent_proposal : dict, optional
        The parent proposal row (used as reference for must_not_change).
        If None and thesis['must_not_change'] is non-empty, falls back to
        thesis defaults if available in parameter_space (type/min/max).

    Returns
    -------
    (ok, errors) : (bool, list)
        ok=True → lock passed, proceed to LLM audit.
        ok=False → auto-reject, do NOT create audit turn.
    """
    errors = []

    # --- must_use ---
    # Stage-4 keys injected by the pipeline (not part of the thesis cage)
    strip_keys = {"rationale", "mutations", "mutation_log", "baked"}
    stripped = {k: v for k, v in proposal_params.items() if k not in strip_keys}
    errors.extend(
        check_must_use(stripped, thesis.get("must_use") or [])
    )

    # --- parameter_space bounds check ---
    ps = thesis.get("parameter_space") or {}
    if ps:
        from tools.parameter_space import ParameterSpace as PSClass
        cage = PSClass(ps)
        errors.extend(cage.validate(stripped))

    # --- must_not_change ---
    mnc = thesis.get("must_not_change") or []
    if mnc:
        ref_params = None
        if parent_proposal:
            ref_params = parent_proposal.get("proposed_params") or {}
        else:
            # Fallback: build synthetic defaults from parameter_space
            ps = thesis.get("parameter_space") or {}
            ref_params = {}
            for k, spec in ps.items():
                if isinstance(spec, dict) and "default" in spec:
                    ref_params[k] = spec["default"]
                elif isinstance(spec, dict) and "type" in spec:
                    t = spec["type"]
                    if t == "int":
                        ref_params[k] = spec.get("min", 0)
                    elif t == "float":
                        ref_params[k] = float(spec.get("min", 0.0))
                    elif t == "bool":
                        ref_params[k] = True
                    elif t == "str":
                        ref_params[k] = ""
                    else:
                        ref_params[k] = None
                else:
                    ref_params[k] = None
        errors.extend(
            check_must_not_change(proposal_params, ref_params, mnc)
        )

    return (len(errors) == 0, errors)


if __name__ == "__main__":
    # sanity
    t = {
        "must_use": ["turnover_threshold", "oi_basket_n", "time_range:start"],
        "must_not_change": ["exit_horizons"],
        "parameter_space": {
            "turnover_threshold": {"type": "float", "min": 0.5, "default": 1.5},
            "exit_horizons": {"type": "list", "default": [6, 24, 48]}
        }
    }
    ok, errs = validate(
        {"turnover_threshold": 2.0, "oi_basket_n": 50, "time_range": {"start": "2023-01-01"}, "exit_horizons": [6, 24]},
        t
    )
    print("ok:", ok, "errs:", errs)
    ok2, errs2 = validate(
        {"oi_basket_n": 50},  # missing turnover_threshold
        t
    )
    assert not ok2, "should fail"
    assert any("turnover_threshold" in e for e in errs2)
    print("all checks pass")
