#!/usr/bin/env python3
"""hermes_runner.py — thin wrapper to invoke hermes --profile chat -q

Adaptive watchdog (no fixed timeout):
  - Fast proposal (~30 s) finishes naturally.
  - Long reasoning (> 5 min) stays alive while Hermes session file
    keeps updating (tokens streaming).
  - Hung API call is detected when the session file stops changing
    for > 90 seconds and gets killed.
  - Brand-new sessions (no --resume) get a 120-second boot grace.

Output extraction keeps hermes_runner contract: only the latest
agent response is returned, not the full transcript.
"""

import os, sys, json, subprocess, re, time
from pathlib import Path


def extract_agent_region(stdout: str) -> str | None:
    """Extract only the latest agent response from a Hermes session transcript."""
    init_match = None
    for m in re.finditer(r'Initializing agent[.]{3}', stdout):
        init_match = m
    if not init_match:
        return None

    search_start = init_match.end()
    resume_after = re.search(r'Resume this session', stdout[search_start:])
    end = search_start + resume_after.start() if resume_after else len(stdout)
    region = stdout[init_match.end():end]

    lines = [ln for ln in region.splitlines() if ln.strip()]
    if lines and any(c in lines[0] for c in ('─', '╭', '┌', '╔')):
        lines.pop(0)
    if lines and any(c in lines[-1] for c in ('─', '╰', '┘', '╝')):
        lines.pop()
    return "\n".join(lines)


def extract_session_id(stdout: str) -> str | None:
    """Extract Hermes session ID from stdout."""
    m = re.search(r'--resume\s+([0-9]+_[0-9]+_[0-9a-f]+)', stdout)
    if m:
        return m.group(1)
    m = re.search(r'Session:\s+([0-9]+_[0-9]+_[0-9a-f]+)', stdout)
    if m:
        return m.group(1)
    return None


def run_hermes(profile: str, user_prompt: str, timeout: int = 1800,
               workspace: str = None, session_id: str = None) -> dict:
    """Run hermes --profile {profile} chat -q with adaptive watchdog.

    Parameters
    ----------
    profile      Hermes profile name (afonso, peter, ...)
    user_prompt  Full prompt text.
    timeout      Absolute ceiling (default 1800 = 30 min)
    session_id   Resume prior session so conversation history survives.
    """
    cmd = ["hermes", "--profile", profile]
    if session_id:
        cmd.extend(["--resume", session_id])
    cmd.extend(["chat", "-q", user_prompt])

    t0 = time.time()
    try:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, cwd=workspace or os.getcwd()
        )
    except Exception as exc:
        return {"ok": False, "error": str(exc),
                "elapsed_sec": round(time.time() - t0, 2),
                "session_id": session_id}

    sess_file = (Path.home() / f".hermes/profiles/{profile}/sessions/{session_id}.json"
                 if session_id else None)
    last_seen_mtime = 0
    last_change_time = time.time()
    hung = False
    # --- adaptive watchdog ---
    while proc.poll() is None:
        elapsed = time.time() - t0
        if elapsed > timeout:
            proc.kill()
            hung = True
            break

        now = time.time()
        changed = False

        if sess_file and sess_file.exists():
            try:
                mtime = sess_file.stat().st_mtime
                if mtime > last_seen_mtime:
                    changed = True
                    last_seen_mtime = mtime
            except OSError:
                pass

        if changed:
            last_change_time = now
        elif (now - last_change_time) > 90:
            # Brand-new sessions get longer boot grace (120 s)
            if not session_id and elapsed < 120:
                pass  # still booting / creating session file
            else:
                proc.kill()
                hung = True
                break

        time.sleep(10)

    stdout, stderr = proc.communicate(timeout=30)
    elapsed = time.time() - t0

    turn_text = extract_agent_region(stdout)
    raw_tail = "\n".join(stdout.splitlines()[-40:])
    detected_session = extract_session_id(stdout)

    return {
        "ok": proc.returncode == 0 and not hung,
        "returncode": proc.returncode,
        "stdout": stdout,
        "stderr": stderr,
        "elapsed_sec": round(elapsed, 2),
        "clean_response": turn_text if turn_text else raw_tail,
        "session_id": detected_session if detected_session else session_id,
        "hung": hung,
        "command": " ".join(cmd)
    }
