#!/usr/bin/env python3
"""prompt_builder.py — compose Afonso / Peter prompts with thesis context (Options B + C)

All prompt composition lives here.  No raw string concatenation scattered in
orchestrator.py.  The prompts/ directory is the source of truth for static
text; this module injects dynamic data (thesis YAML, prior audits, lineage,
parameter space).
"""

from pathlib import Path
from typing import Optional, Dict, List
import json
import re

BASE_DIR = Path(__file__).parent.resolve()
PROMPT_DIR = BASE_DIR / "prompts"


def _slurp(name: str) -> str:
    path = PROMPT_DIR / name
    return path.read_text(encoding="utf-8") if path.exists() else ""


# ── helpers ──

def _render_list(items: Optional[List[str]]) -> str:
    if not items:
        return "(none)"
    return "\n".join(f"  - {x}" for x in items)


def _format_thesis_yaml(thesis: dict) -> str:
    """Pretty-print thesis YAML for embedding in prompts."""
    return json.dumps(thesis.get("thesis_yaml", {}) if thesis else {}, indent=2)


def _format_mechanism(thesis: dict) -> str:
    """One-sentence thesis mechanism for Peter."""
    ty = thesis.get("thesis_yaml") or {} if thesis else {}
    return ty.get("mechanism", "threshold-crossing turnover spike on low-OI basket")


def _format_parameter_space(thesis: dict) -> str:
    """Pretty-print the typed parameter space for Afonso."""
    ps = thesis.get("parameter_space") if thesis else {}
    return json.dumps(ps, indent=2) if ps else "{}"


# ── Afonso (Stage 4: mutation instructions) ──

def compose_afonso_prompt(turn_row: dict,
                          thesis: Optional[dict] = None,
                          feedback: str = "") -> str:
    """Build Afonso's propose/revise prompt (returns MUTATION INSTRUCTIONS).

    Parameters
    ----------
    turn_row : dict
        agent_turns row (action, round, payload, etc.)
    thesis : dict or None
        theses row with thesis_yaml, parameter_space, must_use, must_not_change.
    feedback : str
        Prior audit feedback (empty on first round).
    """
    template = _slurp("afonso_proposer.md")

    thesis_yaml = _format_thesis_yaml(thesis)
    ps_text     = _format_parameter_space(thesis)
    must_use    = _render_list(thesis.get("must_use", [])) if thesis else "(none)"
    must_not    = _render_list(thesis.get("must_not_change", [])) if thesis else "(none)"

    # Replace template markers
    template = template.replace("{{THESIS_YAML}}", thesis_yaml)
    template = template.replace("{{PARAMETER_SPACE}}", ps_text)
    template = template.replace("{{MUST_USE_LIST}}", must_use)
    template = template.replace("{{MUST_NOT_CHANGE_LIST}}", must_not)

    parts = [template, ""]

    if feedback:
        parts.append(f"PRIOR AUDIT FEEDBACK:\n{feedback}\n")

    parts.append(
        f"\n=== YOUR TURN ===\nReturn your mutation instructions for ROUND {turn_row['round']}. "
        f"Only a JSON object inside a markdown code block."
    )
    return "\n".join(parts)


# ── Peter ──

def compose_peter_prompt(turn_row: dict,
                         thesis: Optional[dict] = None,
                         proposal: Optional[dict] = None) -> str:
    """Build Peter's audit prompt with thesis context.

    Uses templating markers {{THESIS_YAML}}, {{MUST_USE_LIST}},
    {{MUST_NOT_CHANGE_LIST}}, {{THESIS_MECHANISM}} in the prompt file.
    """
    template = _slurp("peter_auditor.md")

    thesis_yaml = _format_thesis_yaml(thesis)
    must_use = _render_list(thesis.get("must_use", [])) if thesis else "(none)"
    must_not = _render_list(thesis.get("must_not_change", [])) if thesis else "(none)"
    mechanism = _format_mechanism(thesis)

    # Replace template markers
    template = template.replace("{{THESIS_YAML}}", thesis_yaml)
    template = template.replace("{{MUST_USE_LIST}}", must_use)
    template = template.replace("{{MUST_NOT_CHANGE_LIST}}", must_not)
    template = template.replace("{{THESIS_MECHANISM}}", mechanism)

    # Embed the concrete proposal JSON
    raw = json.dumps(proposal, indent=2) if proposal else "NO PROPOSAL"

    parts = [
        template,
        "",
        "=== PROPOSAL TO AUDIT ===",
        f"```json\n{raw}\n```",
        "",
        "=== YOUR TURN ===\nDeliver APPROVED or REJECTED with specific flaws."
    ]
    return "\n".join(parts)


# ── Runner / Report prompts ──

def compose_runner_prompt(proposal: dict, thesis: Optional[dict] = None) -> str:
    """Prompt for the RUN phase (Afonso executing an APPROVED proposal)."""
    params = proposal.get("proposed_params") if proposal else {}
    return (
        "You are Afonso. Your proposal has been APPROVED.\n\n"
        f"```json\n{json.dumps(params, indent=2)}\n```\n\n"
        "Generate the exact shell command to run the vturnover CLI discovery-engine. "
        "Return the command inside a bash code block."
    )


def compose_report_prompt(run_output: str, proposal: dict,
                          thesis: Optional[dict] = None) -> str:
    """Prompt for the REPORT phase (Peter summarising results)."""
    return (
        "You are Peter. Summarise the completed experiment as a Markdown report.\n\n"
        f"Approved proposal:\n```json\n{json.dumps(proposal, indent=2)}\n```\n\n"
        f"Execution output:\n```\n{run_output[:8000]}\n```\n\n"
        "Return the report content inside a Markdown code block."
    )
