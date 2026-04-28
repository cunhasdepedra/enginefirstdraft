#!/usr/bin/env python3
"""test_thesis_lock.py — standalone test of the deterministic gate."""
import json, sys
sys.path.insert(0, "/home/cryptonarratives/work/autoresearch_orchestrator")

from tools import thesis_lock

# Minimal thesis matching DB row
thesis = {
    "must_use": ["turnover_threshold", "oi_basket_n", "time_range:start"],
    "must_not_change": ["exit_horizons"],
    "parameter_space": {
        "turnover_threshold": {"type": "float", "min": 0.5, "default": 1.5},
        "exit_horizons": {"type": "list", "default": [6, 24, 48]}
    },
    "thesis_yaml": {"mechanism": "threshold-crossing turnover spike on low-OI basket"}
}

parent = {"proposed_params": {"turnover_threshold": 1.5, "exit_horizons": [6, 24, 48]}}

# --- Test 1: PASS ---
ok, errs = thesis_lock.validate(
    {"turnover_threshold": 2.0, "oi_basket_n": 60,
     "exit_horizons": [6,24,48], "time_range": {"start": "2023-01-01"}},
    thesis, parent_proposal=parent
)
assert ok is True, f"expected pass, got {errs}"
print("TEST 1 PASS: lock allows mutation within bounds")

# --- Test 2: FAIL missing must_use ---
ok2, errs2 = thesis_lock.validate(
    {"oi_basket_n": 60, "exit_horizons": [6,24,48]},
    thesis, parent_proposal=parent
)
assert ok2 is False, "expected failure on missing key"
assert any("turnover_threshold" in e for e in errs2)
print("TEST 2 PASS: lock catches missing must_use key")

# --- Test 3: FAIL changed locked param ---
ok3, errs3 = thesis_lock.validate(
    {"turnover_threshold": 2.0, "oi_basket_n": 60, "exit_horizons": [6,24]},
    thesis, parent_proposal=parent
)
assert ok3 is False, "expected failure on must_not_change"
assert any("exit_horizons" in e for e in errs3)
print("TEST 3 PASS: lock catches must_not_change violation")

# --- Test 4: PASS with missing must_use wildcard "time_range:" ---
ok4, errs4 = thesis_lock.validate(
    {"turnover_threshold": 2.0, "oi_basket_n": 60,
     "exit_horizons": [6,24,48], "time_range": {"start": "2023-01-01", "end": "2024-01-01"}},
    thesis, parent_proposal=parent
)
assert ok4 is True, f"expected pass, got {errs4}"
print("TEST 4 PASS: lock accepts time_range subkey present")

# --- Test 5: missing time_range container ---
thesis5 = {"must_use": ["time_range:"], "must_not_change": [], "parameter_space": {}}
ok5, errs5 = thesis_lock.validate(
    {"some": "thing"},
    thesis5, parent_proposal=None
)
assert ok5 is False
assert any("time_range" in e for e in errs5)
print("TEST 5 PASS: lock catches missing container wildcard")

print("\nALL THESIS_LOCK TESTS PASSED")
