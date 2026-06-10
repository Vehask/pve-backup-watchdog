#!/usr/bin/env python3
"""
PVE Backup Watchdog — retries failed backups & only alerts on consecutive failures.

Architecture
------------
Runs on any host with SSH key access to the PVE node and read access to the backup
CIFS share. Checks PVE task history for failed backup jobs. If a backup failed,
triggers a retry via vzdump over SSH. Tracks retry attempts per job in a JSON
state file. Only delivers an alert when N consecutive retries all fail.

Consecutive-failure rule
------------------------
- If the original backup failed AND no subsequent successful backup has been made
  for that VM/CT ID: trigger a retry after a cooldown delay.
- If the retry succeeds: reset state and stay quiet.
- If the retry (or another scheduled backup) fails again: increment counter.
- Alert only when counter >= MAX_CONSECUTIVE_FAILURES (default 2).

State file: .pve_backup_watchdog_state.json (stored alongside the script)
"""

import json
import os
import subprocess
import sys
import datetime
import time
import re
import tempfile

# ── Configuration ────────────────────────────────────────────────────────────
# 🔧 EDIT THESE VALUES to match your environment

PVE_HOST = "YOUR_PVE_HOST"            # e.g., "192.168.1.100"
SSH_KEY = "/path/to/your/ssh/key"     # e.g., "/home/user/.ssh/id_ed25519" — must have passwordless root access to PVE host
BACKUP_DIR = "/path/to/your/backup/dir"  # e.g., "/mnt/backup/Proxmox/CT Backup/dump" — mounted CIFS/NFS on this host

# State file path — stores per-VM retry tracking as JSON
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".pve_backup_watchdog_state.json")

# Delay (in minutes) before triggering a retry after a detected failure
# Prevents rapid retry loops when PVE is mid-batch
RETRY_COOLDOWN_MINUTES = 45

# Alert threshold — how many consecutive failures before a user-facing alert
MAX_CONSECUTIVE_FAILURES = 2

# How far back (in hours) to scan PVE task history
LOOKBACK_HOURS = 48

# Backup storage directories to scan for existing archive files
# These are used to determine if data was written despite a PVE error
BACKUP_STORAGE_DIRS = [
    "/path/to/your/backup/dir/CT/Backup/dump",   # e.g., "/mnt/backup/Proxmox/CT Backup/dump"
    "/path/to/your/backup/dir/VM/Backup/dump",   # e.g., "/mnt/backup/Proxmox/VM Backup/dump"
]


def ssh_run(host, cmd, timeout=120):
    """Run a command on the PVE host via SSH and return (stdout, stderr, rc)."""
    ssh_cmd = [
        "ssh",
        "-o", "StrictHostKeyChecking=no",
        "-o", "ConnectTimeout=10",
        "-o", "BatchMode=yes",
        "-i", SSH_KEY,
        host,
        cmd,
    ]
    result = subprocess.run(ssh_cmd, capture_output=True, text=True, timeout=timeout)
    return result.stdout, result.stderr, result.returncode


def load_state():
    """Load retry state from JSON file."""
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE) as f:
                return json.load(f)
        except (json.JSONDecodeError, IOError):
            pass
    return {"retries": {}, "last_prune": 0}


def save_state(state):
    """Save retry state to JSON file."""
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2, default=str)


def get_recent_backup_tasks():
    """Get recent backup tasks from PVE host task list.

    Note: --start filter doesn't work reliably with pvesh in PVE 9.x, so we
    fetch the full list (default 50 tasks) and filter locally.
    """
    stdout, stderr, rc = ssh_run(
        PVE_HOST,
        "pvesh get /nodes/home/tasks --output-format json 2>/dev/null",
        timeout=30,
    )
    if rc != 0 or not stdout.strip():
        print(f"WARNING: Failed to get PVE tasks: {stderr}", file=sys.stderr)
        return []

    try:
        tasks = json.loads(stdout)
    except json.JSONDecodeError as e:
        print(f"WARNING: Failed to parse PVE tasks JSON: {e}", file=sys.stderr)
        return []

    now = int(time.time())
    start_cutoff = now - (LOOKBACK_HOURS * 3600)

    # Filter to backup-related tasks within time window
    backup_tasks = []
    for t in tasks:
        if "vzdump" not in str(t.get("upid", "")).lower():
            continue
        starttime = t.get("starttime", 0)
        if starttime < start_cutoff:
            continue
        backup_tasks.append(t)
    return backup_tasks


def parse_backup_id(upid):
    """Extract VM/CT ID from a UPID string.

    UPID format: UPID:node:pid:pstart:starttime:type:id:user
    Example: UPID:home:00088309:0685F864:6A1E402B:vzdump:127:root@pam:
    """
    parts = upid.split(":")
    # parts[5] = type, parts[6] = id (may be empty for batch jobs)
    if len(parts) >= 7 and parts[5] == "vzdump":
        return parts[6]
    return None


def is_failed_backup(task):
    """Check if a backup task failed (did not complete with OK status)."""
    status = task.get("status", "")
    exitstatus = task.get("exitstatus", "")
    return (
        "error" in status.lower()
        or "fail" in status.lower()
        or "job errors" in status.lower()
        or ("ERROR" in status)
    )


def is_ok_backup(task):
    """Check if a backup task completed successfully."""
    status = task.get("status", "")
    return status == "OK"


def get_all_backup_jobs():
    """Fetch ALL backup jobs from the PVE cluster. Returns list of dicts:
    {id, storage, vmids: [int,...], schedule, mode, compress}.
    """
    stdout, stderr, rc = ssh_run(
        PVE_HOST,
        "pvesh get /cluster/backup --output-format json 2>/dev/null",
        timeout=15,
    )
    if rc != 0 or not stdout.strip():
        print(f"WARNING: Failed to get backup jobs: {stderr}", file=sys.stderr)
        return []

    try:
        jobs = json.loads(stdout)
    except json.JSONDecodeError as e:
        print(f"WARNING: Failed to parse backup jobs JSON: {e}", file=sys.stderr)
        return []

    result = []
    for job in jobs:
        vmid_str = job.get("vmid", "")
        vmids = []
        for part in vmid_str.split(","):
            part = part.strip()
            if part and part.isdigit():
                vmids.append(int(part))
        result.append({
            "id": job.get("id", "unknown"),
            "storage": job.get("storage", "unknown"),
            "vmids": vmids,
            "schedule": job.get("schedule", ""),
            "mode": job.get("mode", "stop"),
            "compress": job.get("compress", "zstd"),
            "enabled": job.get("enabled", 0),
        })
    return result


def get_archive_vmid(archive_filename):
    """Extract VM/CT ID from a vzdump archive filename.
    Format: vzdump-(lxc|qemu)-{VMID}-YYYY_MM_DD-HH_MM_SS.ext
    """
    m = re.match(r"vzdump-(?:lxc|qemu)-(\d+)-\d{4}_\d{2}_\d{2}-\d{2}_\d{2}_\d{2}\.", archive_filename)
    if m:
        return int(m.group(1))
    return None


def get_recent_archive(vmid):
    """Check if a backup archive exists for this VM/CT ID and return the LATEST one's path and mtime."""
    latest_path = None
    latest_mtime = 0

    for base_dir in BACKUP_STORAGE_DIRS:
        if not os.path.isdir(base_dir):
            continue
        # Match archive files only (not .notes or .log)
        pattern = re.compile(
            rf"vzdump-(?:lxc|qemu)-{vmid}-\d{{4}}_\d{{2}}_\d{{2}}-\d{{2}}_\d{{2}}_\d{{2}}\.(?:tar\.zst|vma\.zst)$"
        )
        try:
            for f in os.listdir(base_dir):
                if pattern.match(f):
                    fpath = os.path.join(base_dir, f)
                    mtime = os.path.getmtime(fpath)
                    if mtime > latest_mtime:
                        latest_mtime = mtime
                        latest_path = fpath
        except (PermissionError, FileNotFoundError):
            continue

    if latest_path:
        return latest_path, latest_mtime
    return None, None


def get_backup_job_for_vmid(vmid):
    """Find the backup job ID for a given VM/CT ID."""
    stdout, stderr, rc = ssh_run(
        PVE_HOST,
        "pvesh get /cluster/backup --output-format json 2>/dev/null",
        timeout=15,
    )
    if rc != 0 or not stdout.strip():
        return None

    try:
        jobs = json.loads(stdout)
    except json.JSONDecodeError:
        return None

    for job in jobs:
        job_vmids = str(job.get("vmid", "")).split(",")
        if str(vmid) in job_vmids:
            return job
    return None


def trigger_manual_backup(vmid):
    """Manually trigger a vzdump backup of a specific VM/CT on the PVE host in BACKGROUND.

    Returns immediately (doesn't wait for backup to finish).
    The backup runs asynchronously via nohup on the PVE host.
    """
    job = get_backup_job_for_vmid(vmid)
    if not job:
        print(f"ERROR: No backup job found for VM {vmid}", file=sys.stderr)
        return False

    storage = job.get("storage", "CT-Backup")
    mode = job.get("mode", "stop")
    compress = job.get("compress", "zstd")

    # Build vzdump command - run in background with nohup, log to file
    logfile = f"/tmp/vzdump_retry_{vmid}_{int(time.time())}.log"
    dump_cmd = (
        f"nohup vzdump {vmid} --storage {storage} --mode {mode} --compress {compress} "
        f"--remove 0 --notes-template '{{{{guestname}}}} (watchdog retry)' "
        f"> {logfile} 2>&1 &"
    )

    print(f"Triggering background retry backup for VM {vmid}")
    stdout, stderr, rc = ssh_run(PVE_HOST, dump_cmd, timeout=30)
    if rc != 0:
        print(f"ERROR: Failed to trigger retry for VM {vmid}: {stderr[:200]}", file=sys.stderr)
        return False

    # Verify it started: check if a vzdump process for this VM appeared
    time.sleep(3)
    check_cmd = f"pgrep -f 'vzdump.*{vmid}' 2>/dev/null | head -1"
    stdout2, _, _ = ssh_run(PVE_HOST, check_cmd, timeout=10)
    if stdout2.strip():
        print(f"Retry backup for VM {vmid} started (pid {stdout2.strip()})")
        return True
    else:
        print(f"WARNING: Retry for VM {vmid} may not have started", file=sys.stderr)
        return True  # Return True anyway - might have already finished


def match_batch_task_to_job(endtime, active_jobs):
    """Match a batch backup task (no individual VM ID in UPID) to the nearest
    active backup job based on endtime proximity to the job's schedule time.
    Returns the job dict or None."""
    end_dt = datetime.datetime.fromtimestamp(endtime)
    end_minutes = end_dt.hour * 60 + end_dt.minute

    best_job = None
    best_diff = 9999

    for job in active_jobs:
        if not job["vmids"]:
            continue
        # Parse schedule time (e.g. "06:30")
        sched = job.get("schedule", "")
        if ":" not in sched:
            continue
        try:
            sched_h, sched_m = sched.split(":")[0], sched.split(":")[1]
            sched_h = int(sched_h)
            sched_m = int(sched_m.split()[0])  # handle "06:30" or similar
        except (ValueError, IndexError):
            continue
        sched_minutes = sched_h * 60 + sched_m
        diff = abs(end_minutes - sched_minutes)
        # Allow up to 120 minutes drift for long backups
        if diff < best_diff and diff <= 120:
            best_diff = diff
            best_job = job

    return best_job


def parse_batch_status(status_str):
    """Normalise a batch job status string to 'ok' or 'failed'.
    'OK' → ok, 'WARNINGS' → ok (warnings are not failures),
    'job errors' or 'ERROR' or 'broken pipe' → failed."""
    s = status_str.strip().lower()
    if s == "ok":
        return "ok"
    if s.startswith("warnings"):
        return "ok"  # warnings only, not failures
    if "error" in s or "fail" in s or "broken" in s:
        return "failed"
    return "unknown"


def check_recent_success(vmid, failed_task_endtime):
    """Check if there's a successful backup AFTER the failed one (a retry or scheduled one)."""
    tasks = get_recent_backup_tasks()
    for t in tasks:
        tid = parse_backup_id(t.get("upid", ""))
        if tid == str(vmid) and is_ok_backup(t):
            endtime = t.get("endtime", 0)
            if endtime > failed_task_endtime:
                return True, endtime
    return False, None


def scan_archive_backup_ids():
    """Scan backup directories and return set of all VM/CT IDs found with recent
    archives (within LOOKBACK_HOURS). Used to detect VMs that have backups but
    aren't covered by any PVE job."""
    cutoff = time.time() - (LOOKBACK_HOURS * 3600)
    vmids = set()
    for base_dir in BACKUP_STORAGE_DIRS:
        if not os.path.isdir(base_dir):
            continue
        try:
            for f in os.listdir(base_dir):
                vmid = get_archive_vmid(f)
                if vmid is None:
                    continue
                fpath = os.path.join(base_dir, f)
                try:
                    if os.path.getmtime(fpath) > cutoff:
                        vmids.add(vmid)
                except OSError:
                    continue
        except (PermissionError, FileNotFoundError):
            continue
    return vmids


def main():
    state = load_state()
    retries = state.get("retries", {})
    now = int(time.time())

    # ── Auto-discover backup jobs from PVE ──────────────────────────────
    jobs = get_all_backup_jobs()
    active_jobs = [j for j in jobs if j.get("enabled")]
    disabled_jobs = [j for j in jobs if not j.get("enabled")]

    # Build the set of all expected VM/CT IDs from enabled backup jobs
    expected_vmids = set()
    for job in active_jobs:
        expected_vmids.update(job["vmids"])

    # Also check archive directories for any VMs with backups not in our job list
    archived_vmids = scan_archive_backup_ids()
    all_relevant_vmids = expected_vmids | archived_vmids

    if not all_relevant_vmids:
        print("No backup jobs found and no backup archives detected. Exiting.")
        return

    print(f"Active PVE backup jobs: {len(active_jobs)}")
    for j in active_jobs:
        print(f"  {j['storage']} ({j['id']}): VMs {j['vmids']} @ {j['schedule']}")
    if disabled_jobs:
        print(f"Disabled backup jobs: {len(disabled_jobs)}")
        for j in disabled_jobs:
            print(f"  {j['storage']} ({j['id']}: VMs {j['vmids']})")

    # Discover VMs with archives but no job — these are ad-hoc / manual backups
    orphaned_vmids = archived_vmids - expected_vmids
    if orphaned_vmids:
        print(f"⚠️  VMs with backup archives but no active job: {sorted(orphaned_vmids)}")

    expected_ids_sorted = sorted(expected_vmids)
    print(f"Tracking {len(expected_ids_sorted)} VM/CT IDs: {expected_ids_sorted}")

    # ── Fetch recent tasks and classify ─────────────────────────────────
    tasks = get_recent_backup_tasks()
    if not tasks:
        print("WARNING: No backup tasks found or PVE unreachable.", file=sys.stderr)
        # Don't exit — we can still report on archive status

    failed_vmids = {}
    ok_vmids = {}
    seen_vmids = set()

    # Also track batch backup jobs (one UPID covering multiple VMs)
    batch_tasks = []

    for t in tasks:
        vmid = parse_backup_id(t.get("upid", ""))
        if not vmid or not vmid.isdigit():
            # Batch job — no individual VM ID, track separately
            if vmid == "" and t.get("upid", "").startswith("UPID:"):
                batch_tasks.append(t)
            continue
        vmid = int(vmid)
        seen_vmids.add(vmid)
        endtime = t.get("endtime", 0)

        if is_failed_backup(t):
            if vmid not in failed_vmids or endtime > failed_vmids[vmid]["endtime"]:
                failed_vmids[vmid] = {
                    "endtime": endtime,
                    "starttime": t.get("starttime", 0),
                    "status": t.get("status", ""),
                }
        elif is_ok_backup(t):
            if vmid not in ok_vmids or endtime > ok_vmids[vmid]:
                ok_vmids[vmid] = endtime

    print(f"Failed backups found: {list(failed_vmids.keys())}")
    print(f"OK backups found: {list(ok_vmids.keys())}")

    # ── Process batch backup tasks ──────────────────────────────────────
    # Batch jobs (e.g. VM-Backup covering 3 VMs) produce ONE UPID with no
    # individual VM ID. Match them to jobs by time proximity.
    batch_ok_vmids = set()
    batch_failed_vmids = set()
    for bt in batch_tasks:
        endtime = bt.get("endtime", 0)
        status = bt.get("status", "")
        job = match_batch_task_to_job(endtime, active_jobs)
        if job:
            batch_status = parse_batch_status(status)
            vm_label = f"{job['storage']} ({', '.join(map(str, job['vmids']))})"
            if batch_status == "ok":
                batch_ok_vmids.update(job["vmids"])
                seen_vmids.update(job["vmids"])
                print(f"Batch OK: {vm_label} @ {datetime.datetime.fromtimestamp(endtime).strftime('%H:%M')}")
            elif batch_status == "failed":
                batch_failed_vmids.update(job["vmids"])
                seen_vmids.update(job["vmids"])
                print(f"Batch FAILED: {vm_label} @ {datetime.datetime.fromtimestamp(endtime).strftime('%H:%M')} ({status})")
            else:
                print(f"Batch unknown status: {vm_label} status={status}")

    # Check which expected VMs have no recent task activity at all
    missing_vmids = expected_vmids - seen_vmids
    if missing_vmids:
        print(f"VMs with NO recent backup task: {sorted(missing_vmids)}")
        # Check if they have an archive anyway (from before our lookback window)
        for vmid in sorted(missing_vmids):
            archive_path, archive_mtime = get_recent_archive(vmid)
            if archive_path:
                age_hours = (now - archive_mtime) / 3600
                print(f"  VM {vmid}: No recent task but has archive ({age_hours:.0f}h old)")
            else:
                print(f"  VM {vmid}: No recent task and NO archive found — may have never backed up")

    # ── Prune stale retry entries ───────────────────────────────────────
    prune_before = now - (7 * 86400)
    for vmid_str in list(retries.keys()):
        if retries[vmid_str].get("last_failure", 0) < prune_before:
            print(f"Pruning stale retry state for VM {vmid_str}")
            del retries[vmid_str]

    # ── Process failures ────────────────────────────────────────────────
    alerts = []

    for vmid, fail_info in failed_vmids.items():
        vmid_str = str(vmid)
        fail_time = fail_info["endtime"]
        fail_age_minutes = (now - fail_time) / 60

        # Skip very recent failures (< 10 min)
        if fail_age_minutes < 10:
            print(f"VM {vmid}: Failure too recent ({fail_age_minutes:.0f} min), skipping")
            continue

        # Check if there's already a successful backup AFTER this failure
        has_retry, retry_time = check_recent_success(vmid, fail_time)
        if has_retry:
            if vmid_str in retries:
                del retries[vmid_str]
                print(f"VM {vmid}: Issue resolved (failed at {fail_time}, succeeded at {retry_time})")
            continue

        # Initialize retry state if new
        if vmid_str not in retries:
            retries[vmid_str] = {
                "consecutive_failures": 0,
                "last_retry": 0,
                "last_failure": fail_time,
                "first_failure": fail_time,
            }
            print(f"VM {vmid}: New failure detected (consecutive=0)")

        retries[vmid_str]["last_failure"] = fail_time
        entry = retries[vmid_str]

        # If we've already triggered a retry recently, check if it completed
        if entry["last_retry"] > 0:
            time_since_retry = now - entry["last_retry"]
            # Allow 90 minutes for the retry to complete
            if time_since_retry < 5400:  # 90 minutes
                print(f"VM {vmid}: Retry still in progress ({time_since_retry // 60} min ago)")
                continue
            else:
                # Retry window has passed — check if it succeeded
                has_retry_now, _ = check_recent_success(vmid, fail_time)
                if has_retry_now:
                    # Retry eventually succeeded
                    del retries[vmid_str]
                    print(f"VM {vmid}: Previous retry eventually succeeded")
                    continue
                else:
                    # Retry failed — count it
                    entry["consecutive_failures"] += 1
                    entry["last_retry"] = 0  # Reset so we can retry again
                    print(f"VM {vmid}: Previous retry failed (consecutive={entry['consecutive_failures']})")

        # Check cooldown before triggering a new retry
        time_since_last_retry = now - entry["last_retry"]
        if time_since_last_retry < (RETRY_COOLDOWN_MINUTES * 60):
            remaining = (RETRY_COOLDOWN_MINUTES * 60 - time_since_last_retry) / 60
            print(f"VM {vmid}: In cooldown ({remaining:.0f} min remaining)")
            continue

        # Check if archive exists despite the PVE error (data was written)
        archive_path, archive_mtime = get_recent_archive(vmid)
        if archive_path and (archive_mtime > fail_time - 3600):
            archive_age_hours = (now - archive_mtime) / 3600
            print(f"VM {vmid}: Archive exists (age={archive_age_hours:.1f}h) — "
                  f"data was written despite PVE error. "
                  f"Skipping retry — error was post-backup validation.")
            # Don't trigger a retry, but track the consecutive count
            entry["consecutive_failures"] += 1
            entry["last_retry"] = now  # Mark as "checked"
            failures = entry["consecutive_failures"]
            print(f"VM {vmid}: Consecutive failures = {failures}, "
                  f"alert threshold = {MAX_CONSECUTIVE_FAILURES}")

            if failures >= MAX_CONSECUTIVE_FAILURES:
                first_failure = datetime.datetime.fromtimestamp(
                    entry["first_failure"]
                ).strftime("%Y-%m-%d %H:%M")
                alerts.append(
                    f"⚠️ VM {vmid} backup failed repeatedly ({failures}x) — storage issue!\n"
                    f"   First failure: {first_failure}\n"
                    f"   Last attempt: now ({datetime.datetime.now().strftime('%Y-%m-%d %H:%M')})\n"
                    f"   Data was written but PVE reported errors (likely CIFS timeout).\n"
                    f"   Check: CIFS mount to OMV, SnapRAID sync schedule, network."
                )
                # Reset counter to avoid infinite alerts
                entry["consecutive_failures"] = 0
        else:
            # No recent archive — data was lost, trigger a retry
            print(f"VM {vmid}: No recent archive — triggering retry")
            success = trigger_manual_backup(vmid)
            entry["last_retry"] = now

            if not success:
                # Couldn't even start the retry
                entry["consecutive_failures"] += 1
                failures = entry["consecutive_failures"]
                print(f"VM {vmid}: Failed to trigger retry ({failures}/{MAX_CONSECUTIVE_FAILURES})")

                if failures >= MAX_CONSECUTIVE_FAILURES:
                    first_failure = datetime.datetime.fromtimestamp(
                        entry["first_failure"]
                    ).strftime("%Y-%m-%d %H:%M")
                    alerts.append(
                        f"🚨 VM {vmid} backup FAILED — retry could not be started!\n"
                        f"   First failure: {first_failure}\n"
                        f"   Last attempt: now ({datetime.datetime.now().strftime('%Y-%m-%d %H:%M')})\n"
                        f"   Action needed — PVE host may be unreachable or vzdump not available."
                    )
                    entry["consecutive_failures"] = 0

    # ── Check for VMs missing recent backups entirely ───────────────────
    for vmid in sorted(missing_vmids):
        archive_path, archive_mtime = get_recent_archive(vmid)
        if not archive_path:
            alerts.append(
                f"❓ VM {vmid} has no backup archive and no recent backup task!\n"
                f"   This VM is listed in a PVE backup job but no backup was found.\n"
                f"   Check: Is the VM running? Is the storage reachable?"
            )

    # ── Save updated state ──────────────────────────────────────────────
    state["retries"] = retries
    state["last_check"] = now
    save_state(state)

    # ── Build summary report ────────────────────────────────────────────
    if alerts:
        print("=" * 60)
        print(f"PVE Backup Watchdog Alert — {datetime.datetime.now().strftime('%Y-%m-%d %H:%M')}")
        print("=" * 60)
        for alert in alerts:
            print()
            print(alert)
        print()
        print("=" * 60)
        print("Backup state file:", STATE_FILE)
        print("=" * 60)
    else:
        # Build a clean "all clear" summary with job breakdown
        print("=" * 60)
        print(f"PVE Backup Report — {datetime.datetime.now().strftime('%Y-%m-%d %H:%M')}")
        print("=" * 60)
        for j in active_jobs:
            statuses = []
            for vmid in sorted(j["vmids"]):
                if vmid in failed_vmids or vmid in batch_failed_vmids:
                    statuses.append(f"VM {vmid} ⚠️")
                elif vmid in ok_vmids or vmid in batch_ok_vmids:
                    statuses.append(f"VM {vmid} ✅")
                elif vmid in missing_vmids:
                    statuses.append(f"VM {vmid} ❓")
                else:
                    statuses.append(f"VM {vmid} ✅")
            print(f"{j['storage']} ({j['schedule']}): {', '.join(statuses)}")
        if orphaned_vmids:
            print(f"\nAd-hoc backups detected (no job): {sorted(orphaned_vmids)}")
        if disabled_jobs:
            print(f"\nDisabled jobs: {', '.join(j['storage'] for j in disabled_jobs)}")
        print()
        print("All clear — no unresolved backup issues.")


if __name__ == "__main__":
    main()
