#!/usr/bin/env python3
"""selector.py — batch selection logic (the HoF + diversity engine)

After a batch of N proposals is audited, we pick K winners.
Rules are hardcoded but pluggable.
"""

import json
from typing import List, Dict, Optional
import logging

logger = logging.getLogger("selector")


def score_proposal(p: dict) -> float:
    """Single-number heuristic score.

    Uses existing backtest_runs if available; otherwise falls back
    to param-space novelty vs. the parent.
    """
    results = p.get("results") or {}
    # If we have structured backtest metrics, use the best Sharpe
    if results.get("best_sharpe"):
        return float(results["best_sharpe"])

    # No backtest yet — use audit notes as a weak heuristic (not ideal,
    # but avoids blocking). In practice Stage 3 only selects after RUN.
    ns = p.get("audit_notes", "")
    if "APPROVED" in ns.upper():
        return 1.0
    return 0.0


def similarity(p1: dict, p2: dict) -> float:
    """Simple Jaccard-like similarity on parameter keys + values."""
    a = set(json.dumps({k: v}, sort_keys=True)
            for k, v in (p1.get("proposed_params") or {}).items())
    b = set(json.dumps({k: v}, sort_keys=True)
            for k, v in (p2.get("proposed_params") or {}).items())
    if not a or not b:
        return 0.0
    union = a | b
    if not union:
        return 1.0
    return len(a & b) / len(union)


def select_winners(proposals: List[dict],
                   k: int = 2,
                   diversity_weight: float = 0.3,
                   min_sharpe: float = None) -> List[dict]:
    """Select top K proposals from an audited batch.

    Algorithm (greedy diversity-aware selection):
      1. Filter out rejected / error / below-threshold.
      2. Rank by score(proposal).
      3. Pick highest-scorer, then iteratively pick the candidate that
         maximises  score - diversity_weight * max_sim_to_already_selected.

    Parameters
    ----------
    proposals : list of proposal rows (dicts with proposed_params, status, results, audit_notes)
    k : number of winners
    diversity_weight : 0.0 = pure greedy on score; 1.0 = force diversity
    min_sharpe : optional hard floor

    Returns
    -------
    winners : list of proposal dicts (may be < k if not enough pass)
    """
    # 1. Filter approved / complete only, optionally Sharpe floor
    pool = [p for p in proposals if p.get("status") in ("approved", "complete")]
    if min_sharpe is not None:
        pool = [p for p in pool
                if (p.get("results") or {}).get("best_sharpe", -999) >= min_sharpe]
    if not pool:
        logger.warning("[SELECT] empty pool after filtering")
        return []
    if len(pool) <= k:
        logger.info("[SELECT] pool size %d <= k %d, returning all", len(pool), k)
        return pool

    # 2. Greedy diversity-aware selection
    selected = []
    remaining = list(pool)

    # Pick highest-scorer first
    remaining.sort(key=score_proposal, reverse=True)
    best = remaining.pop(0)
    selected.append(best)

    # Then diversity-penalised greedy
    while len(selected) < k and remaining:
        best_next = None
        best_score = -float('inf')
        for cand in remaining:
            s = score_proposal(cand)
            max_sim = max(similarity(cand, sel) for sel in selected)
            penalised = s - diversity_weight * max_sim
            if penalised > best_score:
                best_score = penalised
                best_next = cand
        if best_next is None:
            break
        selected.append(best_next)
        remaining.remove(best_next)

    logger.info("[SELECT] picked %d / %d  pool=%d", len(selected), k, len(pool))
    return selected


def pick_seed_for_next_batch(taken: List[dict],
                             thesis: dict,
                             all_past: List[dict] = None) -> Optional[int]:
    """After a batch, choose which approved proposal becomes the parent for
    the next batch's branching.

    Strategy: pick the highest-scoring approved proposal, tie-break on
    diversity from already selected.
    """
    if not taken:
        return None
    taken.sort(key=lambda p: (score_proposal(p), -similarity(p, p)), reverse=True)
    return taken[0].get("id")
