### Stage 2 — Thesis lock + thesis-aware prompts (2026-04-28)

Goal: drift stops by construction. Deterministic gate first, LLM gate second.

NEW FILES
  tools/thesis_lock.py        — deterministic fidelity check (must_use / must_not_change)
  tools/prompt_builder.py     — composes prompts with thesis context injected

PROMPT CHANGES
  prompts/peter_auditor.md    — updated with {{THESIS_YAML}}, {{MUST_USE_LIST}},
                                 {{MUST_NOT_CHANGE_LIST}}, {{THESIS_MECHANISM}}
                                 markers. Peter now audits for thesis fidelity.

NEW FLOW IN process_propose():
  OLD: Afonso proposes → extract JSON → validator → create audit turn
  NEW: Afonso proposes → extract JSON → validator → thesis_lock.validate()
         → if lock FAILS: auto-reject, NO audit turn created (LLM call saved)
         → if lock PASSES: create audit turn (Peter now sees thesis context)

ORCHESTRATOR.PY CHANGES:
  - Imports: +import prompt_builder, +import thesis_lock
  - compose_afonso_prompt(): uses prompt_builder.compose_afonso_prompt()
  - compose_peter_prompt(): uses prompt_builder.compose_peter_prompt()
  - process_propose(): adds thesis_fetch + parent_fetch + lock check
  - db.fetch_experiment() → db.fetch_proposal()
  - db.update_experiment_status() → db.update_proposal_status()
  - db.insert_turn() uses proposal_id (not experiment_id)
  - cmd_init() creates a proposal anchored to thesis_id=1

VERIFICATION:
  python3 tools/thesis_lock.py    → unit-test sanity pass
  python3 orchestrator.py status  → shows proposals table
  python3 db.py status            → shows proposals: 13, theses: 1
