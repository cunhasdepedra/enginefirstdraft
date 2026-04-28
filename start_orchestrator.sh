#!/usr/bin/env bash
# start_orchestrator.sh — launch orchestrator daemon in a tmux session

cd /home/cryptonarratives/work/volumeturnovermultiple/autoresearch_orchestrator

export AUTORESEARCH_DSN="postgresql:///cryptonarratives"
export ORCHESTRATOR_LOG="/home/cryptonarratives/autoresearch.log"
export AGENT_TIMEOUT="300"
export NOTIFY_TIMEOUT="15"

# Create tmux session
tmux new-session -d -s autoresearch -x 160 -y 40 \
    "python3 orchestrator.py daemon"

echo "Orchestrator started in tmux session: autoresearch"
echo "Attach with:  tmux attach -t autoresearch"
echo "Watch logs:   tail -f /home/cryptonarratives/autoresearch.log"
echo ""
echo "To bootstrap first experiment:"
echo "  python3 orchestrator.py init --round 1"
