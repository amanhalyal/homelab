#!/usr/bin/env python3
"""Alert classifier: tier-1 rules + critical gate + tier-2 local Nemotron 3.5 Bolt E4B.

Originally the pre-filter for the legacy homelab-alerts path. That path was retired
with the event ledger, and this module is now the classification battery behind the
weekly Cerberus self-test and llama/evaluate-model.py.

Usage:
  filter_alert.py <title> <body>        -> prints one line: IGNORE|INVESTIGATE|CRITICAL <reason>
  filter_alert.py --replay <file>       -> replay a JSON-lines dump of ntfy messages, print decision table
  filter_alert.py --self-test           -> classify a fixed battery of known alerts

Exit code 0 = decision made; 2 = tier-2 unavailable (caller should forward).
"""
import json
import os
import re
import subprocess
import sys
import time
import urllib.request

# Cerberus is served on demand by llama-swap, which loads the model on the
# first request (about 70 s cold) and unloads it after two idle minutes.
LLAMA_URL = os.environ.get("LLAMA_URL", "http://127.0.0.1:8082/v1/chat/completions")
MODEL = os.environ.get("LLAMA_MODEL", "bolt")
TIMEOUT = 30
WARM_TIMEOUT = 180
SLOW_WARN_SECONDS = 5

# Pre-digest brief prompt and schema. The live path now uses the ledger enrichment
# (homelab-events/cerberus_enrichment.py); evaluate-model.py still scores this prompt.
DIGEST_SYSTEM_PROMPT = (
    "You are writing a terse incident brief for a sysadmin agent that will decide "
    "whether to act on a homelab alert. Given the alert (and optionally a recent "
    "container log tail), reply with ONLY a JSON object: "
    '{"what": "<what changed, one line>", "since": "<how long/since when, from the alert>", '
    '"check": "<the single most useful thing to check first>"}. '
    "No speculation beyond what the alert or logs actually show. "
    "Examples: "
    "Alert 'speedtest-tracker Up [Uptime-Kuma]' -> "
    '{"what": "speedtest-tracker recovered", "since": "just now, recovery notice", '
    '"check": "confirm no other monitors are flapping"}. '
    "Alert 'Nextcloud Down [Uptime-Kuma]', body 'timeout of 48000ms exceeded' -> "
    '{"what": "Nextcloud unreachable, health check timing out", "since": "since this alert fired", '
    '"check": "docker logs nextcloud-app for errors"}. '
    "Alert '[FIRING] BatteryDraining', body 'Citadel battery draining while on AC' -> "
    '{"what": "Citadel battery draining despite being on AC", "since": "since this alert fired", '
    '"check": "check the AC adapter/charging port connection on Citadel"}.'
)

BRIEF_RESPONSE_FORMAT = {
    "type": "json_schema",
    "json_schema": {
        "name": "pre_digest_brief",
        "schema": {
            "type": "object",
            "properties": {
                "what": {"type": "string"},
                "since": {"type": "string"},
                "check": {"type": "string"},
            },
            "required": ["what", "since", "check"],
        },
    },
}

TIER2_RESPONSE_FORMAT = {
    "type": "json_schema",
    "json_schema": {
        "name": "tier2_verdict",
        "schema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["investigate", "ignore"]},
                "reason": {"type": "string"},
            },
            "required": ["action", "reason"],
        },
    },
}

# Raw tier2 completion from the most recent call, for --self-test's
# thinking-token-leak check (module-level since self_test() runs many
# classify() calls in one process; reset before each call).
_LAST_TIER2_RAW = {"content": None, "message": None}

# --- Tier 1: zero-token rules -------------------------------------------------
TIER1_DROP = [re.compile(p, re.IGNORECASE) for p in [
    r"Up \[Uptime-Kuma\]",        # Kuma recovery pings
    r"\[RESOLVED\]",              # alertmanager resolution notices
    r"digest",                    # daily digest (belt and braces)
    r"Citadel is back",           # recovery watchdog's own notification (self-explanatory)
    r"self-heal",                 # conn-watch action notices (already self-describing)
    r"^(?:DB Backup|Backup OK|Minecraft Backup OK)\s+.*\b(?:OK|PASS|complete|completed)\b",
    r"^Backup complete\b",
]]
TIER1_KEEP = [re.compile(p, re.IGNORECASE) for p in [
    r"Down \[Uptime-Kuma\]",
    r"\[FIRING\]",
]]

# --- Critical gate ----------------------------------------------------------
# Zero-token regexes, so a critical alert never waits on the model. Everything
# else that is ambiguous goes to tier 2, and tier-1 drops stay dropped.
CRITICAL_KEEP = [re.compile(p, re.IGNORECASE) for p in [
    r"DockerContainer(Down|Flapping)",   # Prometheus: any container down/crash-looping
    r"disk-watch.*\d+% used",            # disk-watch: a filesystem over threshold
    r"DB Backup.*(fail|error)",          # db-backup.sh failure notice
    r"HeimdallHealthcheckStale",         # Prometheus: Citadel healthcheck timer stopped reporting (2026-08-26 SSH outage went digest-only)
]]


def is_critical(title, body):
    t = f"{title} {body}"
    return any(p.search(t) for p in CRITICAL_KEEP)

SYSTEM_PROMPT = (
    "You are an alert triage classifier for a homelab (Docker stack, Prometheus, "
    "Uptime Kuma, custom watchdogs). Decide whether an engineer needs to investigate. "
    "Rules: "
    "(1) 'ignore' ONLY for clearly benign notices: recovery/up messages, expected "
    "restarts (watchtower image updates), informational pings from watchdogs that "
    "already describe the action taken, routine backups succeeding, [RESOLVED] notices. "
    "(2) 'investigate' for anything that looks like a real problem: services down, "
    "crash loops, OOM kills, failed backups, disk/RAM/thermal thresholds, unknown "
    "alerts. (3) When in doubt, choose 'investigate'. "
    "Examples: "
    "Alert 'speedtest-tracker Up [Uptime-Kuma]' -> "
    "{\"action\": \"ignore\", \"reason\": \"recovery ping, already back up\"}. "
    "Alert 'Nextcloud Down [Uptime-Kuma]' -> "
    "{\"action\": \"investigate\", \"reason\": \"service down, needs attention\"}. "
    "Alert '[FIRING] BatteryDraining: Citadel battery draining while on AC' -> "
    "{\"action\": \"investigate\", \"reason\": \"unusual pattern, not an outage but worth a look\"}. "
    "Reply with ONLY a JSON object: {\"action\": \"investigate\"|\"ignore\", \"reason\": \"<one short line>\"}."
)


def tier1(title, body):
    t = f"{title} {body}"
    for p in TIER1_DROP:
        if p.search(t):
            return "ignore", "tier1-rule"
    for p in TIER1_KEEP:
        if p.search(t):
            return "investigate", "tier1-rule"
    return None, None


def tier2(title, body):
    payload = {
        "model": MODEL,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": f"Alert title: {title}\nAlert body: {body}"},
        ],
        "temperature": 0.0,
        "max_tokens": 80,
        "response_format": TIER2_RESPONSE_FORMAT,
    }
    req = urllib.request.Request(
        LLAMA_URL, data=json.dumps(payload).encode(), method="POST",
        headers={"Content-Type": "application/json"})
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        d = json.loads(r.read())
    dt = time.time() - t0
    if dt > SLOW_WARN_SECONDS:
        print(f"tier2: slow request ({dt:.1f}s) for {title!r}", file=sys.stderr)
    msg = d["choices"][0]["message"]
    txt = msg["content"]
    _LAST_TIER2_RAW["content"] = txt
    _LAST_TIER2_RAW["message"] = msg

    action = reason = None
    try:
        parsed = json.loads(txt)
        action, reason = parsed.get("action"), parsed.get("reason")
    except json.JSONDecodeError:
        pass
    if action is None:
        # last-resort backstop if json_schema decoding ever falls back to prose
        m = re.search(r'\{"action"\s*:\s*"(\w+)"[^}]*"reason"\s*:\s*"([^"]*)"', txt)
        if m:
            action, reason = m.group(1), m.group(2)
    if action is None:
        return "investigate", f"unparseable model reply: {txt[:60]!r}"
    if action not in ("investigate", "ignore"):
        print(f"tier2: unexpected action {action!r} from model, treating as investigate", file=sys.stderr)
        return "investigate", reason or f"unexpected action {action!r}"
    return action, reason or ""


def classify(title, body):
    a, r = tier1(title, body)
    if a == "ignore":
        return a, r
    if is_critical(title, body):
        return "critical", "critical-rule"
    if a == "investigate":  # tier1 keep (Kuma Down, [FIRING]) but not critical
        return a, r
    try:
        return tier2(title, body)
    except Exception as e:
        return "investigate", f"tier2-unavailable ({type(e).__name__})"


def replay(path):
    import datetime
    rows = []
    for line in open(path):
        line = line.strip()
        if not line:
            continue
        try:
            m = json.loads(line)
        except json.JSONDecodeError:
            continue
        if m.get("event") != "message":
            continue
        title = str(m.get("title", "") or "")
        body = str(m.get("message", "") or "")
        rows.append((m.get("time"), title, body))
    print(f"replaying {len(rows)} messages\n")
    stats = {"investigate": 0, "ignore": 0}
    for ts, title, body in rows:
        a, r = classify(title, body)
        stats[a] += 1
        tstr = datetime.datetime.fromtimestamp(ts).strftime("%m-%d %H:%M") if ts else "?"
        mark = "LIVE" if a == "critical" else ("KEEP" if a == "investigate" else "drop")
        print(f"{mark:4} [{tstr}] {title[:45]:45} -> {a} ({r[:50]})")
    print(f"\n== would-forward: {stats['investigate']} | would-drop: {stats['ignore']} ==")


SELF_TEST = [
    ("speedtest-tracker Up [Uptime-Kuma]", "200 - OK", "ignore"),
    ("Nextcloud Down [Uptime-Kuma]", "timeout of 48000ms exceeded", "investigate"),
    ("[FIRING] DockerContainerFlapping", "Container crash-looping on legion: speedtest-tracker", "critical"),
    ("[RESOLVED] HeimdallHealthcheckStale", "healthcheck hasn't reported in over 10 minutes", "ignore"),
    ("Citadel is back", "Citadel responded to ping again after 42 min down", "ignore"),
    ("Citadel link self-heal", "Tailscale offline (gw OK) - restarting tailscaled...", "ignore"),
    ("DB Backup", "OK - immich, nextcloud, kanbn backed up (1.2G total)", "ignore"),
    ("disk-watch", "WARNING: /mnt/atlas 92% used", "critical"),
    ("[FIRING] BatteryDraining", "Citadel battery draining while on AC", "investigate"),
    ("[FIRING] DockerContainerDown", "Container down on legion: immich-server", "critical"),
    ("DB Backup", "FAILED - immich pg_dump errored", "critical"),
    ("[FIRING] HeimdallHealthcheckStale", "heimdall_healthcheck_last_run_timestamp stale for over 15m", "critical"),
]


def warm_up():
    """Load the model before the battery so a cold start is not a failure."""
    payload = {"model": MODEL, "messages": [{"role": "user", "content": "ok"}], "max_tokens": 1}
    req = urllib.request.Request(
        LLAMA_URL, data=json.dumps(payload).encode(), method="POST",
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=WARM_TIMEOUT):
            return True
    except Exception as e:
        print(f"  !! model unreachable at {LLAMA_URL}: {type(e).__name__}")
        return False


def self_test():
    # An unreachable model must fail the battery. Its fallback ("investigate")
    # equals the expected answer for the tier-2 cases, so without this check the
    # test passed for weeks with nothing listening (2026-11/12).
    ok = bad = leaks = 0
    model_up = warm_up()
    for title, body, want in SELF_TEST:
        _LAST_TIER2_RAW["content"] = None
        _LAST_TIER2_RAW["message"] = None
        a, r = classify(title, body)
        mark = "PASS" if a == want else "FAIL"
        if r.startswith("tier2-unavailable") or not model_up:
            mark = "FAIL"
        raw = _LAST_TIER2_RAW["content"]
        msg = _LAST_TIER2_RAW["message"] or {}
        if raw is not None and ("<think>" in raw or "reasoning_content" in msg):
            mark = "FAIL"
            leaks += 1
            print(f"  !! thinking-token leak in tier2 response: {raw[:80]!r}")
        ok += (mark == "PASS")
        bad += (mark != "PASS")
        print(f"{mark} want={want:11} got={a:11} | {title[:50]} | {r[:45]}")
    suffix = f" ({leaks} thinking-token leak(s))" if leaks else ""
    print(f"\n== {ok}/{ok+bad} passed ==" + suffix)


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "--replay":
        replay(sys.argv[2])
    elif len(sys.argv) >= 2 and sys.argv[1] == "--self-test":
        self_test()
    elif len(sys.argv) >= 3:
        a, r = classify(sys.argv[1], sys.argv[2])
        print(f"{a.upper()} {r}")
    else:
        print(__doc__)
        sys.exit(1)
