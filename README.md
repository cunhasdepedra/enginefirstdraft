# Autoresearch Orchestrator

PostgreSQL LISTEN/NOTIFY powered back-and-forth infrastructure for two Hermes agents
(Afonso=proposer, Peter=auditor).

## Architecture

```
    ┌──────────────────────────────────────────────────────────────┐
    │  PostgreSQL (cryptonarratives)                                │
    │  ┌───────────────┐  ┌───────────────┐                       │
    │  │ experiments   │  │ agent_turns   │  LISTEN/NOTIFY       │
    │  │ id SERIAL     │  │ id            │  new_turn channel     │
    │  │ status        │  │ agent_name    │                       │
    │  │ proposed_jsonb│  │ action        │                       │
    │  └───────────────┘  └───────────────┘                       │
    └──────────────────────────────────────────────────────────────┘
           ▲                    │  ▲
           │  reads / inserts   │  │ NOTIFY via trigger
           │                    │  │
    ┌──────┴────────────────────┴───┴──────────────────────┐
    │  orchestrator.py (Python daemon, single tmux pane)      │
    │                                                         │
    │   LISTEN new_turn ──┐                                   │
    │                     ▼                                   │
    │   fetch row → determine agent/action                    │
    │      │                                                  │
    │      ├── afonso "propose"                               │
    │      │     1. build prompt (context from prior audits)  │
    │      │     2. subprocess: hermes --profile afonso -q     │
    │      │     3. clean stdout → extract JSON               │
    │      │     4. validate schema                          │
    │      │     5. INSERT next turn (peter audit)            │
    │      │                                                   │
    │      └── peter "audit"                                  │
    │            1. build prompt (proposal JSON embedded)     │
    │            2. subprocess: hermes --profile peter -q     │
    │            3. clean stdout → APPROVED/REJECTED          │
    │            4. IF approved → INSERT run turn              │
    │            5. IF rejected → INSERT new propose (revision)│
    │                                                           │
    │   Agents NEVER touch PostgreSQL — only text in, text out. │
    └─────────────────────────────────────────────────────────┘
```

## Files

| File | Role |
|------|------|
| `orchestrator.py` | Main daemon + CLI (daemon, init, status, once) |
| `db.py` | PostgreSQL bridge, all INSERT/SELECT wrapped |
| `tools/hermes_runner.py` | Subprocess wrapper for `hermes --profile {name} chat -q` |
| `tools/extractors.py` | Extract JSON / APPROVED-REJECTED from Hermes stdout |
| `tools/validator.py` | Schema validation for proposals, verdict parsing for audits |
| `prompts/afonso_proposer.md` | System prompt forcing JSON output |
| `prompts/peter_auditor.md` | System prompt forcing APPROVED/REJECTED |
| `schema.sql` | PostgreSQL schema with LISTEN/NOTIFY triggers |
| `test_cycle.py` | Standalone propose→audit→run test (no daemon needed) |
| `start_orchestrator.sh` | tmux launcher |

## Usage

### 1. One-shot test (recommended for verifying the loop)
```bash
cd /home/cryptonarratives/work/volumeturnovermultiple/autoresearch_orchestrator
python3 test_cycle.py
```
Runs: propose → audit → (run placeholder). Ends after one round.

### 2. Init a fresh experiment
```bash
python3 orchestrator.py init --round 1
```
Inserts `experiment` + first `agent_turns` row (propose).
No NOTIFY loop; just a waiting row in the table.

### 3. Process one waiting turn manually
```bash
python3 orchestrator.py once --turn-id N
```
Fetches turn N, dispatches the correct agent, writes result back,
and inserts the next turn (triggering NOTIFY for the daemon).

### 4. Start the daemon
```bash
bash start_orchestrator.sh   # launches tmux session 'autoresearch'
# or:
python3 orchestrator.py daemon # foreground, blocks forever
```

The daemon LISTENs on `new_turn`. Every INSERT into `agent_turns` fires
a PostgreSQL trigger that sends NOTIFY → daemon wakes → processes turn →
inserts next turn → next NOTIFY → next agent wakes.

### 5. Watch logs
```bash
tail -f /home/cryptonarratives/autoresearch.log
tmux attach -t autoresearch   # if running under tmux
```

### 6. Check database state
```bash
python3 orchestrator.py status
# or:
psql "postgresql:///cryptonarratives" -c "SELECT * FROM experiments;"
```

## How It Works

1. **Afonso never sees PostgreSQL.** His prompt includes the system instructions,
   prior audit feedback, and recent experiments. He returns ONLY a JSON code block.

2. **Orchestrator extracts the JSON** from Hermes session transcript (handles
   inline markdown rendering, control characters, bare objects).

3. **Validator enforces the schema.** If `oi_basket_n` is missing or
   `turnover_threshold` is negative, the proposal is invalidated BEFORE
   Peter is ever called.

4. **Peter never sees PostgreSQL.** His prompt embeds the JSON proposal.
   He returns ONLY "APPROVED" or "REJECTED" as the first word.

5. **If APPROVED, run is scheduled.** If REJECTED, Afonso gets a new turn
   with the feedback injected into his prompt (revision loop).

## Environment Variables

| Variable | Default | Purpose |
|----------|---------|---------|
| `AUTORESEARCH_DSN` | `postgresql:///cryptonarratives` | PostgreSQL connection |
| `ORCHESTRATOR_LOG` | `~/autoresearch.log` | Log file |
| `AGENT_TIMEOUT` | `240` | Max seconds per Hermes call |
| `NOTIFY_TIMEOUT` | `15` | Timeout for LISTEN wait |

## Next Steps

- The `RUN` phase is currently a placeholder. It should invoke the actual
  vturnover discovery-engine CLI, capture CSV outputs, and save results.
- Add a `REPORT` phase for Peter to summarize results and feed back into
  the next round's context.
- Add `--auto-execute` flag that actually runs discovery-engine commands vs `--dry-run`.
- The daemon is currently foreground-only. Convert to `systemd --user` if
  needed for headless operation.

---

### Schema v1 Migration (2026-04-28)

Old `experiments` renamed to `experiments_old`.
New tables:
  - `theses`        — seed definition (immutable)
  - `proposals`     — replaces experiments, with `thesis_id` FK + `parent_id` lineage
  - `backtest_runs` — structured metrics per run (sharpe, avg_return, n_episodes, max_dd)
  - `agent_turns`   — enriched with `proposal_id`, `parent_turn_id`, `audit_notes`

Existing data migrated: 13 proposals (thesis_id=1), 35 turns updated.
See `schema_v1.sql`.
