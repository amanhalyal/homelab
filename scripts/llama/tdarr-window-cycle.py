#!/usr/bin/env python3
"""Runs once nightly, triggered by tdarr-window-cycle.timer at 01:00 IST
(matches Tdarr's own enabled node schedule, which only allows transcode/
healthcheck workers in the 01-02 bucket -- confirmed live via its API and
against a week of real job-report timestamps).

Stops the Cerberus GPU worker immediately at 01:00 (safe on a fixed clock --
Tdarr's schedule mechanically can't dispatch a job before then). Then waits
for Tdarr to actually go idle -- not just the clock hitting 02:00 -- so a
long-running job is not interrupted by a later on-demand model start. The
worker remains stopped after the window; the Cerberus enrichment drain starts
it only when queued events need a brief.
"""
import json
import subprocess
import time
import urllib.request

TDARR_URL = "http://127.0.0.1:8265/api/v2/get-nodes"
POLL_SECONDS = 20
GRACE_SECONDS = 3 * 60          # let Tdarr actually pick up a queued job before trusting "idle"
IDLE_CONFIRMATIONS = 2          # consecutive idle polls required before calling it done
MAX_WAIT_SECONDS = 3 * 60 * 60  # fail open: never leave the classifier down more than 3h

CLASSIFIER = "llama-worker"


def tdarr_busy():
    try:
        with urllib.request.urlopen(TDARR_URL, timeout=5) as r:
            nodes = json.loads(r.read())
    except Exception:
        return None  # unknown -- don't let an API hiccup count as an idle confirmation
    return any(node.get("workers") for node in nodes.values())


def svc(action, name):
    subprocess.run(["systemctl", "--user", action, name])


def main():
    svc("stop", CLASSIFIER)

    time.sleep(GRACE_SECONDS)

    waited = GRACE_SECONDS
    idle_streak = 0
    while waited < MAX_WAIT_SECONDS:
        busy = tdarr_busy()
        if busy is False:
            idle_streak += 1
            if idle_streak >= IDLE_CONFIRMATIONS:
                break
        else:
            idle_streak = 0
        time.sleep(POLL_SECONDS)
        waited += POLL_SECONDS

    # Cerberus is on-demand. Do not restart it here: doing so defeats the
    # idle VRAM policy and makes the nightly Tdarr window an accidental model
    # scheduler. The enrichment drain is the sole starter.


if __name__ == "__main__":
    main()
