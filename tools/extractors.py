#!/usr/bin/env python3
"""extractors.py — parse structured data from raw LLM text output

Every agent returns TEXT (markdown, prose, code blocks). These functions
are the ONLY place that parses that text into data structures.

Hermes `chat -q` returns the entire session transcript.  The orchestrator
cleans this via `hermes_runner.extract_agent_region()` before passing
the text here.  This module assumes the input is already the agent's
raw response text (possibly with markdown formatting).
"""

import json, re
from typing import Optional


def _try_bare_objects(text: str) -> list[dict]:
    """Find all top-level balanced-brace JSON objects anywhere in text."""
    objs = []
    for m in re.finditer(r'\{', text):
        start = m.start()
        end = -1
        depth = 0
        for i, ch in enumerate(text[start:], start=start):
            if ch == '{':
                depth += 1
            elif ch == '}':
                depth -= 1
                if depth == 0:
                    end = i + 1
                    break
        if end > start:
            try:
                obj = json.loads(text[start:end], strict=False)
                if isinstance(obj, dict):
                    objs.append(obj)
            except Exception:
                continue
    return objs


def _select_largest(objs: list[dict]) -> Optional[dict]:
    """Return the dict with the most keys; tie-break on serialized size."""
    if not objs:
        return None
    objs.sort(key=lambda o: (len(o), len(json.dumps(o, separators=(',', ':')))),
              reverse=True)
    return objs[0]


def extract_json(text: str) -> Optional[dict]:
    """Grab the best JSON object from raw text.

    Strategy:
    1. Markdown ```json blocks (cleanest when agents obey markdown)
    2. Bare balanced-brace objects anywhere in text (catches raw inline JSON)
    3. Return the largest valid dict by key count.
    """
    if not text or not text.strip():
        return None

    candidates = []

    # 1. Markdown code blocks
    for m in re.finditer(r'```json\s*(.*?)```', text, re.DOTALL):
        try:
            obj = json.loads(m.group(1), strict=False)
            if isinstance(obj, dict):
                candidates.append(obj)
        except json.JSONDecodeError:
            continue

    # 2. Fallback: bare objects anywhere
    if not candidates:
        candidates = _try_bare_objects(text)

    return _select_largest(candidates)


def extract_verdict(text: str) -> tuple[str, str]:
    """Extract APPROVED/REJECTED verdict from Peter's audit output.

    Returns:
        ("APPROVED"|"REJECTED", notes)
    """
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return ("REJECTED", "Empty response from auditor")

    # First line exact match
    first = lines[0].upper()
    if first.startswith("APPROVED"):
        return ("APPROVED", "\n".join(lines[1:]))
    if first.startswith("REJECTED"):
        return ("REJECTED", "\n".join(lines[1:]))

    # Fuzzy: scan first 5 lines
    for i, ln in enumerate(lines[:5]):
        up = ln.upper()
        if "APPROVED" in up:
            return ("APPROVED", "\n".join(lines[i + 1:]))
        if "REJECTED" in up:
            return ("REJECTED", "\n".join(lines[i + 1:]))

    # Deep fallback: maybe the verdict is inside a JSON object
    obj = extract_json(text)
    if isinstance(obj, dict) and "verdict" in obj:
        v = str(obj["verdict"]).upper()
        if v in ("APPROVED", "REJECTED"):
            return (v, str(obj.get("notes", "")))

    return ("REJECTED", f"Verdict unclear (first line: {lines[0]})")


if __name__ == "__main__":
    import sys
    data = sys.stdin.read()
    obj = extract_json(data)
    if obj:
        print(json.dumps(obj, indent=2))
    else:
        print("No JSON found")
