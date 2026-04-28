#!/usr/bin/env python3
"""test_parameter_space.py — comprehensive tests for the mutation engine."""
import sys, copy
sys.path.insert(0, "/home/cryptonarratives/work/autoresearch_orchestrator")
from tools.parameter_space import ParameterSpace, MutationEngine, build_defaults

# 1. ParameterSpace cage
print("=== 1. ParameterSpace cage tests ===")
PS = {
    "turnover_threshold": {"type": "float", "min": 0.5, "max": 5.0, "default": 1.5},
    "cooldown_hours":     {"type": "float", "min": 6,  "max": 168, "default": 72},
    "oi_basket_n":        {"type": "int",   "min": 10, "max": 300, "default": 150},
    "exit_horizons":      {"type": "list",  "min_len": 1, "max_len": 5,
                            "item_type": {"type": "int", "min": 1, "max": 168},
                            "default": [6, 24, 48]},
    "symbol_filter":      {"type": "str",   "default": None, "required": False},
    "rationale":          {"type": "str",   "default": "", "required": True},
}

ps = ParameterSpace(PS)

# 1a valid
ok = ps.validate({"turnover_threshold": 2.0, "cooldown_hours": 12,
                  "oi_basket_n": 50, "exit_horizons": [6, 24],
                  "rationale": "test"})
assert ok == [], f"expected empty, got {ok}"
print("  1a PASS: valid params accepted")

# 1b out of range
err = ps.validate({"turnover_threshold": 10.0})
assert any("5.0" in e for e in err)
print("  1b PASS: ceiling enforced")

# 1c wrong type
err2 = ps.validate({"turnover_threshold": "foo", "cooldown_hours": 12,
                    "oi_basket_n": 50, "exit_horizons": [6], "rationale": "x"})
assert any("float" in e for e in err2)
print("  1c PASS: type enforced")

# 2. Default builder
print("\n=== 2. Default builder ===")
defaults = build_defaults(PS)
assert defaults["turnover_threshold"] == 1.5
assert defaults["exit_horizons"] == [6, 24, 48]
assert defaults["oi_basket_n"] == 150
print("  2 PASS:", defaults)

# 3. Mutation operators
print("\n=== 3. Mutation operators ===")
engine = MutationEngine(PS)
base = copy.deepcopy(defaults)

# 3a multiply + clamp
res, log = engine.apply(base, [{"operator": "multiply", "field": "turnover_threshold", "factor": 2.5}])
assert res["turnover_threshold"] == 3.75, f"got {res['turnover_threshold']}"
print("  3a PASS: multiply 1.5*2.5 = 3.75")

# 3b shift + ceil clamp
res2, log2 = engine.apply(base, [{"operator": "shift", "field": "oi_basket_n", "amount": 200}])
assert res2["oi_basket_n"] == 300, f"expected clamp at 300, got {res2['oi_basket_n']}"
print("  3b PASS: shift clamped at ceiling (200+150=350 -> 300)")

# 3c replace
res3, log3 = engine.apply(base, [{"operator": "replace", "field": "cooldown_hours", "value": 48}])
assert res3["cooldown_hours"] == 48
print("  3c PASS: replace")

# 3d subset
res4, log4 = engine.apply(base, [{"operator": "subset", "field": "exit_horizons", "subset": [6, 48]}])
assert res4["exit_horizons"] == [6, 48]
print("  3d PASS: subset")

# 3e shift_date
base5 = copy.deepcopy(defaults)
base5["time_range"] = {"start": "2023-06-01", "end": "2023-09-01"}
PS2 = copy.deepcopy(PS)
PS2["time_range:start"] = {"type": "date"}
engine2 = MutationEngine(PS2)
res5, log5 = engine2.apply(base5, [{"operator": "shift_date", "field": "time_range:start", "days": 30}])
assert res5["time_range"]["start"] == "2023-07-01", f"got {res5['time_range']['start']}"
print("  3e PASS: shift_date")

# 4. Chained mutations
print("\n=== 4. Chained mutations ===")
base4 = copy.deepcopy(defaults)
res6, log6 = engine.apply(
    base4,
    [
        {"operator": "multiply", "field": "turnover_threshold", "factor": 1.2},
        {"operator": "shift",     "field": "oi_basket_n",       "amount": 20},
        {"operator": "subset",    "field": "exit_horizons",    "subset": [24, 48]},
    ]
)
assert abs(res6["turnover_threshold"] - 1.8) < 1e-9, f"got {res6['turnover_threshold']}"
assert res6["oi_basket_n"] == 170, f"got {res6['oi_basket_n']}"
assert res6["exit_horizons"] == [24, 48]
print("  4 PASS: all three mutations applied")

# 5. Multi-mutation clamping
print("\n=== 5. Aggressive clamping ===")
res7, log7 = engine.apply(base, [{"operator": "multiply", "field": "turnover_threshold", "factor": 100}])
assert res7["turnover_threshold"] == 5.0
print("  5 PASS: multiply 1.5*100 clamped to 5.0")

# 6. Unknown operator
res8, log8 = engine.apply(base, [{"operator": "warp", "field": "turnover_threshold"}])
assert any("unknown operator" in l.lower() for l in log8)
print("  6 PASS: unknown operator rejected")

# 7. Missing field
res9, log9 = engine.apply(base, [{"operator": "multiply", "field": "nonexistent", "factor": 2}])
assert any("error" in l.lower() for l in log9)
print("  7 PASS: missing field caught")

print("\nALL PARAMETER_SPACE TESTS PASSED")
