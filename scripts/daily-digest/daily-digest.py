#!/usr/bin/env python3
# Daily 09:00 health digest: Arcadia capacity, named-drive health, SnapRAID
# sync/verification, active backup layers and Tdarr jobs.
from datetime import datetime, timedelta, timezone
import glob
import json
import os
import sqlite3
import subprocess
import sys
import time
from types import SimpleNamespace
from zoneinfo import ZoneInfo

sys.path.insert(0, "/opt/homelab/scripts/homelab-events")
from homelab_events.delivery.digest_delivery import enqueue_rendered_digest  # noqa: E402
from homelab_events.enrichment.cerberus_enrichment import digest_briefs  # noqa: E402
from homelab_events.delivery.digest_query import open_incidents  # noqa: E402
from homelab_events.store.ledger import Ledger  # noqa: E402
from homelab_events.policy.notify_gate import load_policy  # noqa: E402

EVENT_ROOT = "/opt/homelab/scripts/homelab-events"
EVENT_CLI = EVENT_ROOT + "/homelab_events/producers/producer_cli.py"
EVENT_DB = "/opt/homelab/data/homelab-events/events.db"
EVENT_SPOOL = "/opt/homelab/data/homelab-events/spool"
EVENT_POLICY = "/opt/homelab/scripts/homelab-events/config/policy.yaml"
TDARR_JOB_REPORTS_DIR = "/opt/homelab/data/tdarr/server/Tdarr/DB2/JobReports"
SERVER_BACKUP_DIR = "/mnt/atlas/p2_backups/server"
MINECRAFT_BACKUP_DIR = "/mnt/atlas/p2_backups/minecraft"
DB_BACKUP_DIR = "/mnt/atlas/p2_backups/databases"
FRESH_HOURS = 30  # backup layers run nightly; allow slack for late/retried runs


def record_digest_event(status):
    """Record the enqueue outcome; transport outcome belongs to the worker."""
    severity = "info" if status == "success" else "warning"
    message = (
        "Daily health digest was queued for bounded delivery."
        if status == "success"
        else "Daily health digest could not be queued."
    )
    command = [
        sys.executable,
        EVENT_CLI,
        "--mode", "canonical",
        "--source", "daily-digest",
        "--host", "legion",
        "--service", "daily-digest",
        "--resource", "homelab-alerts",
        "--event-name", "daily_digest_enqueue",
        "--status", status,
        "--severity", severity,
        "--page-policy", "digest",
        "--message", message,
        "--dedupe-key", "daily-digest/legion/delivery",
        "--db", EVENT_DB,
        "--spool", EVENT_SPOOL,
        "--policy", EVENT_POLICY,
    ]
    try:
        subprocess.run(
            command,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=8,
            check=False,
            env={**os.environ, "PYTHONPATH": EVENT_ROOT},
        )
    except (OSError, subprocess.SubprocessError):
        pass


def _fmt_open_age(first_seen, now=None):
    try:
        start = datetime.fromisoformat(first_seen.replace("Z", "+00:00"))
    except ValueError:
        return "since ?"
    now = now or datetime.now(timezone.utc)
    secs = max(0, int((now - start).total_seconds()))
    days, rem = divmod(secs, 86400)
    hours = rem // 3600
    ist = start.astimezone(ZoneInfo("Asia/Kolkata")).strftime("%d %b %H:%M IST")
    age = f"{days}d {hours}h" if days else f"{hours}h" if hours else f"{rem // 60}m"
    return f"since {ist} ({age})"


def open_incidents_block(db_path=None, now=None):
    """Ledger incidents that are still open, read-only. This is how a
    long-running problem (e.g. a host that stays down for days) reaches the
    digest. None when nothing is open or the ledger is unreadable (the digest
    itself must still send)."""
    try:
        conn = sqlite3.connect(f"file:{db_path or EVENT_DB}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            incidents = open_incidents(SimpleNamespace(connection=conn))
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        return None
    if not incidents:
        return None
    out = ["OPEN INCIDENTS (not yet resolved)"]
    ordered = sorted(incidents, key=lambda i: i["first_seen"])
    for item in ordered[:10]:
        text = (item["message"].splitlines() or [item["event"]])[0][:90]
        out.append("  [%s] %s on %s - %s - %s" % (
            item["severity"], item["event"], item["host"],
            _fmt_open_age(item["first_seen"], now), text))
    if len(ordered) > 10:
        out.append("  ... and %d more" % (len(ordered) - 10))
    return "\n".join(out)


def storage_snapshot():
    try:
        with open('/var/cache/homelab-storage/status.json') as stream:
            data=json.load(stream)
        return data if time.time()-data.get('observed_at',0)<300 else {}
    except (OSError,ValueError):
        return {}


def storage_block():
    data=storage_snapshot()
    if not data:return 'Arcadia / SnapRAID: telemetry unavailable or stale'
    s=data['snapraid'];pool=data['drives']['arcadia']
    lines=['Storage (Legion): Atlas + Aegir = Arcadia; Argus = parity only']
    if pool['present']:
        lines.append(f"Arcadia: {fmt_size(pool['available_bytes'])} free; {fmt_size(pool['used_bytes'])} used")
    else:lines.append('Arcadia: MOUNT UNAVAILABLE')
    lines.append('SnapRAID: '+s['detail'])
    if s.get('percent') is not None:
        lines.append(f"  {s['percent']}% complete; approximately {s['eta_seconds']/3600:.1f}h remaining")
    lines.append('  Initial full verification: '+('PASSED' if s['initial_verified'] else 'NOT YET CONFIRMED'))
    lines.append('  Last parity sync: '+(fmt_age(s['last_sync'])+' ago' if s['last_sync'] else 'none'))
    lines.append('  Last full scrub: '+(fmt_age(s['last_full_scrub'])+' ago' if s['last_full_scrub'] else 'no successful full scrub yet'))
    paused=[name for name,value in data.get('backups_paused',{}).items() if value]
    if paused:lines.append('  Backup rotation temporarily paused: '+', '.join(paused))
    return '\n'.join(lines)


def drive_block(name, drive):
    data=storage_snapshot();d=data.get('drives',{}).get(drive,{})
    if not d.get('present'):return name+'\nMount: unavailable or telemetry stale'
    if not d.get('smart_available'):return name+'\nSMART: unavailable (not assumed healthy)'
    a=d['smart'];lines=[name,'SMART: '+('PASS' if a['passed'] else 'FAIL'),
        f"Temp: {a.get('temperature','?')}°C",
        f"Reallocated / pending / uncorrectable: {a.get('reallocated','?')} / {a.get('pending','?')} / {a.get('uncorrectable','?')}",
        f"CRC count: {a.get('crc_errors','?')} (cumulative)"]
    if 'power_on_hours' in a:lines.append(f"Power-on: {a['power_on_hours']}h")
    return '\n'.join(lines)


def fmt_size(n):
    value=float(n)
    for unit in ('B','KiB','MiB','GiB','TiB'):
        if value<1024 or unit=='TiB':return f'{value:.1f}{unit}'
        value/=1024


def fmt_age(mtime):
    age_h = (time.time() - mtime) / 3600
    if age_h < 24:
        return f"{age_h:.0f}h"
    return f"{age_h / 24:.0f}d"


def newest_artifact(dest_dir, pattern):
    """(basename, size_bytes, mtime) of the newest file matching pattern, or None."""
    files = glob.glob(os.path.join(dest_dir, pattern))
    if not files:
        return None
    path = max(files, key=os.path.getmtime)
    st = os.stat(path)
    return os.path.basename(path), st.st_size, st.st_mtime


def docker_log_ok(container):
    """Return the latest backup result from a container's recent log.

    True means a backup completed, ``"unchanged"`` means the container
    intentionally skipped because its source fingerprint did not change, and
    False means the latest result was an explicit backup error. None means the
    log does not contain a recognizable result.
    """
    try:
        out = subprocess.run(
            ["docker", "logs", "--tail", "40", container],
            capture_output=True, text=True, timeout=15,
        ).stdout
    except Exception:
        return None
    positions = {
        "complete": out.rfind("Backup complete."),
        "unchanged": out.rfind("No changes since last backup, skipping."),
        "error": max(out.rfind("ERROR: gzip -t failed"), out.rfind("ERROR: tar failed")),
    }
    latest_kind, latest_position = max(positions.items(), key=lambda item: item[1])
    if latest_position == -1:
        return None
    if latest_kind == "unchanged":
        return "unchanged"
    return latest_kind == "complete"


def tar_backup_layer(label, container, dest_dir, pattern):
    info = newest_artifact(dest_dir, pattern)
    if info is None:
        return f"{label} FAILED (no artifact found in {dest_dir})", True
    name, size, mtime = info
    fresh = (time.time() - mtime) / 3600 < FRESH_HOURS
    data=storage_snapshot()
    if data.get("backups_paused",{}).get(container):
        return f"{label} PAUSED (parity verification; latest {name}, {fmt_size(size)}, {fmt_age(mtime)})", False
    log_ok = docker_log_ok(container)
    if log_ok == "unchanged":
        return (
            f"{label} SKIPPED (unchanged; {name}, {fmt_size(size)}, {fmt_age(mtime)})",
            False,
        )
    failed = not fresh or log_ok is False
    status = "FAILED" if failed else "PASS"
    return f"{label} {status} ({name}, {fmt_size(size)}, {fmt_age(mtime)})", failed


def db_backup_layer():
    patterns = [
        ("immich", "immich-*.dump.gz"),
        ("nextcloud", "nextcloud-*.dump.gz"),
        ("kanbn", "kanbn-*.dump.gz"),
    ]
    parts = []
    mtimes = []
    missing = False
    for name, pat in patterns:
        info = newest_artifact(DB_BACKUP_DIR, pat)
        if info is None:
            parts.append(f"{name} missing")
            missing = True
        else:
            _, size, mtime = info
            parts.append(f"{name} {fmt_size(size)}")
            mtimes.append(mtime)
    err_failed = any(
        os.path.getsize(f) > 0 for f in glob.glob("/run/db-backup/db-backup-*.err")
    )
    fresh = bool(mtimes) and (time.time() - min(mtimes)) / 3600 < FRESH_HOURS
    failed = missing or err_failed or not fresh
    status = "FAILED" if failed else "PASS"
    age_txt = fmt_age(min(mtimes)) if mtimes else "?"
    return f"databases {status} ({' · '.join(parts)}, {age_txt})", failed


def vault_latch_layer():
    info = None
    vault_dirs = glob.glob("/media/LATCH/vault") + glob.glob("/media/*/LATCH/vault")
    for vault_dir in vault_dirs:
        info = newest_artifact(vault_dir, "vault-*.age")
        if info:
            break
    if info is None:
        # Pendrive not currently mounted - vault-latch.sh is silent in this
        # case by design, so this isn't a failure, just not applicable today.
        return "vault-latch SKIPPED (pendrive not mounted)", False
    name, size, mtime = info
    fresh = (time.time() - mtime) / 3600 < FRESH_HOURS
    status = "PASS" if fresh else "FAILED"
    return f"vault-latch {status} ({name}, {fmt_size(size)}, {fmt_age(mtime)})", not fresh


def backups_block():
    entries = [
        tar_backup_layer("server", "backup", SERVER_BACKUP_DIR, "backup-*.tar.gz"),
        tar_backup_layer("minecraft", "minecraft-backup", MINECRAFT_BACKUP_DIR, "minecraft-backup-*.tar.gz"),
        db_backup_layer(),
        vault_latch_layer(),
    ]
    lines = ["Backups:"] + [f"  {text}" for text, _ in entries]
    any_failed = any(failed for _, failed in entries)
    return "\n".join(lines), any_failed


def transcode_source_file(report_path):
    # The worker logs the source path once near the top of the report, e.g.
    # Worker[last-liger]:[Step W01] Received file, original: "/media/tv/...mkv"
    marker = 'Received file, original: "'
    try:
        with open(report_path, encoding="utf-8", errors="ignore") as f:
            for line in f:
                idx = line.find(marker)
                if idx != -1:
                    start = idx + len(marker)
                    end = line.find('"', start)
                    if end != -1:
                        return line[start:end]
                    break
    except OSError:
        pass
    return None


def transcode_block():
    # Tdarr writes one report file per job under JobReports/<fileId>/, named
    # "<fileId>()<version>()<jobType>()<workerId>()<timestampMs>.txt" - no API
    # call needed, the filename alone tells us type and completion time.
    cutoff = time.time() - 24 * 3600
    jobs = []
    if os.path.isdir(TDARR_JOB_REPORTS_DIR):
        for root, _, files in os.walk(TDARR_JOB_REPORTS_DIR):
            for fname in files:
                fields = fname.split("()")
                if len(fields) < 5 or fields[2] != "transcode":
                    continue
                try:
                    ts = int(fields[4].rsplit(".", 1)[0]) / 1000
                except ValueError:
                    continue
                if ts >= cutoff:
                    jobs.append((ts, transcode_source_file(os.path.join(root, fname))))

    count = len(jobs)
    lines = [f"Transcoding (last 24h): {count} job{'s' if count != 1 else ''} completed"]
    for _, path in sorted(jobs):
        if path:
            title = path[len("/media/"):] if path.startswith("/media/") else path
        else:
            title = "(source file unknown)"
        lines.append(f"  - {title}")
    return "\n".join(lines)


def digest_window(now=None):
    """Return the most recent completed 09:00--09:00 IST window in UTC."""
    current = now or datetime.now(ZoneInfo("Asia/Kolkata"))
    if current.tzinfo is None:
        current = current.replace(tzinfo=ZoneInfo("Asia/Kolkata"))
    local_now = current.astimezone(ZoneInfo("Asia/Kolkata"))
    end = local_now.replace(hour=9, minute=0, second=0, microsecond=0)
    if local_now < end:
        end -= timedelta(days=1)
    start = end - timedelta(days=1)
    return (
        start.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
        end.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
    )


TRIAGE_MAX_ITEMS = 5


def triage_block(start, end):
    """Advisory briefs written by the local model for digest-routed events.

    Grouped by event so a flapping monitor yields one line, newest brief first.
    Any failure returns nothing: the digest never depends on the model.
    """
    try:
        ledger = Ledger(EVENT_DB, read_only=True)
        try:
            briefs = digest_briefs(ledger, start, end)
        finally:
            ledger.close()
    except Exception:
        return ""
    groups = {}
    for brief in briefs:  # ascending by time, so later briefs replace earlier ones
        if brief.get("status") == "resolved":
            continue  # a recovery needs no triage; the incident block covers it
        key = (brief["host"], brief["service"], brief["resource"], brief["event"])
        count = groups[key][0] + 1 if key in groups else 1
        groups[key] = (count, brief)
    if not groups:
        return ""
    ordered = sorted(groups.items(), key=lambda item: item[1][1]["observed_at"], reverse=True)
    lines = ["Triage notes (local model, advisory):"]
    for (host, service, resource, event), (count, brief) in ordered[:TRIAGE_MAX_ITEMS]:
        times = f" x{count}" if count > 1 else ""
        lines.append(f"  - {host}/{service} {resource} {event}{times}: {brief.get('what', '')}")
        detail = " ".join(part for part in (
            f"Since: {brief['since']}." if brief.get("since") else "",
            f"Check: {brief['check']}." if brief.get("check") else "",
        ) if part)
        if detail:
            lines.append(f"    {detail}")
    hidden = len(ordered) - TRIAGE_MAX_ITEMS
    if hidden > 0:
        lines.append(f"  (+{hidden} more in the ledger)")
    return "\n".join(lines)


def render_digest(window=None):
    backups_text, backups_failed = backups_block()
    parts = []
    open_text = open_incidents_block()
    if open_text:
        parts += [open_text, ""]
    triage_text = triage_block(*(window or digest_window()))
    if triage_text:
        parts += [triage_text, ""]
    parts += [
        storage_block(), "",
        backups_text, "",
        drive_block("ATLAS (Legion, data)", "atlas"), "",
        drive_block("AEGIR (Legion, data)", "aegir"), "",
        drive_block("ARGUS (Legion, parity)", "argus"), "",
        transcode_block(),
    ]
    return "\n".join(parts), backups_failed


def main():
    start, end = digest_window()
    message, backups_failed = render_digest((start, end))
    if "--preview" in sys.argv:
        print(message)
        return
    policy = load_policy(EVENT_POLICY)
    ledger = Ledger(EVENT_DB, critical_topic=policy.critical_topic)
    try:
        enqueue_rendered_digest(
            ledger,
            start,
            end,
            message=message,
            now=time.time(),
            topic=policy.digest_topic,
            title="Daily Health Digest",
            counts={"backup_failures": int(bool(backups_failed))},
        )
    except Exception:
        record_digest_event("failure")
        raise
    finally:
        ledger.close()
    record_digest_event("success")


if __name__ == "__main__":
    main()
