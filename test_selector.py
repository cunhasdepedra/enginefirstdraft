#!/usr/bin/env python3
"""test_selector.py — unit tests for batch winner selection."""
import sys
sys.path.insert(0, "/home/cryptonarratives/work/autoresearch_orchestrator")
from tools import selector

# --- Mock proposals ---
def _p(sid, status, params, results=None, audit=""):
    return {
        "id": sid, "status": status,
        "proposed_params": params,
        "results": results or {},
        "audit_notes": audit
    }

proposals = [
    _p(1, "approved", {"turnover_threshold": 1.5, "oi_basket_n": 50},
       results={"best_sharpe": 1.2}),
    _p(2, "approved", {"turnover_threshold": 2.0, "oi_basket_n": 60},
       results={"best_sharpe": 0.8}),
    _p(3, "approved", {"turnover_threshold": 1.5, "oi_basket_n": 50},
       results={"best_sharpe": 1.5}),
    _p(4, "rejected", {"turnover_threshold": 3.0, "oi_basket_n": 10}),
]

# Test 1: rejected filtered out
w = selector.select_winners(proposals, k=3)
ids = [p["id"] for p in w]
assert 4 not in ids, "rejected should be filtered"
assert len(w) == 3, f"expected 3, got {len(w)}"
print("TEST 1 PASS: rejected filtered")

# Test 2: diversity penalty forces different params
w2 = selector.select_winners(proposals, k=2, diversity_weight=1.0)
ids2 = [p["id"] for p in w2]
assert 3 in ids2, "best sharpe should be in"
assert 2 in ids2, "diversity should pick param-wise different"
print("TEST 2 PASS: diversity picks different params")

# Test 3: pure greedy ignores diversity
w3 = selector.select_winners(proposals, k=2, diversity_weight=0.0)
ids3 = [p["id"] for p in w3]
assert 3 in ids3 and 1 in ids3, "pure greedy should pick top 2 sharpe"
print("TEST 3 PASS: pure greedy picks by score")

# Test 4: min_sharpe floor
w4 = selector.select_winners(proposals, k=3, min_sharpe=1.3)
ids4 = [p["id"] for p in w4]
assert ids4 == [3], "only proposal 3 passes floor"
print("TEST 4 PASS: min_sharpe floor")

# Test 5: empty pool
w5 = selector.select_winners([], k=2)
assert w5 == [], "empty pool returns []"
print("TEST 5 PASS: empty pool")

# Test 6: pick_seed_for_next_batch
seed = selector.pick_seed_for_next_batch(w2, thesis={})
assert seed in (2, 3), f"unexpected seed {seed}"
print("TEST 6 PASS: seed selection")

print("\nALL SELECTOR TESTS PASSED")
