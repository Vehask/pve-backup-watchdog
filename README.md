# PVE Backup Watchdog

Automatically retries failed Proxmox VE backup jobs and only alerts on **consecutive** failures. Designed to tolerate transient storage/network issues without spamming you.

## What It Does

- **Checks PVE task history** for failed backup jobs (vzdump) within the last `LOOKBACK_HOURS` (default: 48)
- **Triggers retries** via SSH by running `vzdump` on the PVE host for each failed VM/CT
- **Tracks state** in a JSON file — remembers per-VM retry history across runs
- **Only alerts after N consecutive failures** (default: 2) — transient issues auto-resolve
- **Detects "false positives"** — if a backup archive exists despite a PVE error (e.g., CIFS timeout during post-backup validation), it won't retry but still tracks the failure
- **Handles batch jobs** — matches single UPID batch tasks to the correct backup job by schedule proximity
- **Reports on missing VMs** — detects VMs in backup jobs with no recent archive at all

## Prerequisites

- **SSH key** with passwordless root access to the PVE host
- The PVE host must have `vzdump` and `pvesh` installed (they're standard on Proxmox VE)
- The machine running the watchdog must have **read access** to the backup storage (mounted CIFS/NFS share)
- Python 3.6+

## Dependencies

- Python 3.6+
- Standard library only: `json`, `os`, `subprocess`, `sys`, `datetime`, `time`, `re`, `tempfile`
- `ssh` (OpenSSH client) accessible via `subprocess`

No pip packages required. Zero external dependencies.

## Setup

### 1. Clone / download

```bash
git clone https://github.com/Vehask/pve-backup-watchdog.git
cd pve-backup-watchdog
```

### 2. Edit configuration

Open `pve-backup-watchdog.py` and update the configuration section at the top:

```python
PVE_HOST = "YOUR_PVE_HOST"                  # IP/hostname of your Proxmox VE node
SSH_KEY = "/path/to/your/ssh/key"           # SSH key with root access to PVE
BACKUP_DIR = "/path/to/your/backup/dir"     # Local mount point of your backup storage

RETRY_COOLDOWN_MINUTES = 45                 # Wait before retry after a failure
MAX_CONSECUTIVE_FAILURES = 2               # Alert after this many failures in a row
LOOKBACK_HOURS = 48                         # How far back to scan PVE tasks

BACKUP_STORAGE_DIRS = [                      # Directories to scan for existing archives
    "/path/to/your/backup/dir/CT/Backup/dump",
    "/path/to/your/backup/dir/VM/Backup/dump",
]
```

### 3. Verify SSH access

Test that the watchdog can reach your PVE host:

```bash
ssh -i /path/to/your/ssh/key -o BatchMode=yes root@YOUR_PVE_HOST "pvesh get /cluster/backup --output-format json"
```

### 4. Mount backup storage

Ensure your backup storage is mounted (the watchdog reads archive files to detect existing backups):

```bash
ls /path/to/your/backup/dir/CT/Backup/dump/
```

If you use CIFS, add to `/etc/fstab`:
```
//YOUR_NAS/backups  /mnt/backup  cifs  credentials=/etc/.smb-credentials,uid=0,gid=0,noexec,soft  0  0
```

### 5. First run

```bash
./pve-backup-watchdog.py
```

The script is idempotent — run it as many times as you want. State is persisted in `.pve_backup_watchdog_state.json` (same directory as the script).

## Cron Configuration

Run every 15 minutes for timely detection and retry:

```bash
# Edit crontab
crontab -e

# Add:
*/15 * * * * /path/to/pve-backup-watchdog/pve-backup-watchdog.py >> /var/log/pve-backup-watchdog.log 2>&1
```

Or with a systemd timer:

```ini
# /etc/systemd/system/pve-backup-watchdog.service
[Unit]
Description=PVE Backup Watchdog

[Service]
Type=oneshot
ExecStart=/path/to/pve-backup-watchdog/pve-backup-watchdog.py
```

```ini
# /etc/systemd/system/pve-backup-watchdog.timer
[Unit]
Description=PVE Backup Watchdog (every 15 min)

[Timer]
OnCalendar=*:0/15
Persistent=true

[Install]
WantedBy=timers.target
```

```bash
systemctl daemon-reload
systemctl enable --now pve-backup-watchdog.timer
```

## How It Works — Architecture

```
┌─────────────────────────────────────────────────┐
│              Watchdog Host                       │
│                                                  │
│  ┌─────────────────────────────────┐             │
│  │  pve-backup-watchdog.py         │             │
│  │                                 │             │
│  │  1. Load state from JSON        │             │
│  │  2. SSH → pvesh get tasks      │◄──── SSH ───┼──── PVE Host
│  │  3. Classify failed/ok backups │             │     (vzdump, pvesh)
│  │  4. Check archive directories   │             │
│  │  5. Trigger retry via SSH       │◄──── SSH ───┼──── vzdump <vmid>
│  │  6. Track results in state file │             │
│  │  7. Output alert or all-clear   │             │
│  └─────────────────────────────────┘             │
│                                                  │
│  ┌─────────────────────────────────┐             │
│  │  Backup Storage (CIFS/NFS)      │             │
│  │  /mnt/backup/Proxmox/.../dump/  │◄─ mounted ──┼──── NAS / OMV
│  │  ├── vzdump-lxc-100-...tar.zst  │             │
│  │  └── vzdump-qemu-200-...tar.zst │             │
│  └─────────────────────────────────┘             │
│                                                  │
│  ┌─────────────────────────────────┐             │
│  │  State file                     │             │
│  │  .pve_backup_watchdog_state.json│             │
│  └─────────────────────────────────┘             │
└─────────────────────────────────────────────────┘
```

### Decision Flow

```
PVE Task History
       │
       ▼
  ┌─────────┐
  │ Failed? │──No──► Skip/OK
  └────┬────┘
       │Yes
       ▼
  ┌─────────────────┐
  │ Success after   │──Yes──► Reset state, no alert
  │ failure?        │
  └─────────────────┘
       │No
       ▼
  ┌─────────────────┐
  │ In cooldown?    │──Yes──► Skip, wait
  │ (< 45 min)      │
  └─────────────────┘
       │No
       ▼
  ┌─────────────────┐
  │ Archive exists  │──Yes──► Don't retry (data safe)
  │ despite error?  │        Track consecutive count
  └─────────────────┘
       │No            │ Alert if ≥ threshold
       ▼
  ┌─────────────────┐
  │ Trigger retry    │
  │ via vzdump SSH   │
  └─────────────────┘
       │
       ▼
  ┌─────────────────┐
  │ Consecutive ≥ N?│──Yes──► 🚨 ALERT
  └─────────────────┘
       │No
       ▼
     Wait for next run
```

### State File Format

```json
{
  "retries": {
    "100": {
      "consecutive_failures": 2,
      "last_retry": 1735689600,
      "last_failure": 1735689000,
      "first_failure": 1735685400
    },
    "101": {
      "consecutive_failures": 0,
      "last_retry": 0,
      "last_failure": 1735689000,
      "first_failure": 1735689000
    }
  },
  "last_check": 1735689600
}
```

### Key Design Decisions

| Decision | Rationale |
|----------|-----------|
| **Consecutive failure threshold** (default: 2) | Prevents alert fatigue from transient network/CIFS glitches |
| **45-minute cooldown** | Prevents retry storms when PVE is mid-batch |
| **10-minute initial debounce** | Ignores failures that just happened — the job might still be running or about to be retried by PVE itself |
| **Archive-exists check** | PVE sometimes reports errors even though data was written (CIFS timeout during post-backup validation) |
| **SSH-based retry** (not API) | `vzdump` via SSH runs exactly like a real PVE backup — same options, same storage, same compression |
| **Batch job matching** | PVE batch jobs (one UPID covering multiple VMs) are matched to jobs by schedule-time proximity |

## Alert Types

| Icon | Condition | Meaning |
|------|-----------|---------|
| ⚠️ | Archive exists but PVE errors (≥N times) | Storage issue — data was written but something is wrong with the mount |
| 🚨 | Retry couldn't be started (≥N times) | PVE host unreachable, SSH broken, or vzdump not available |
| ❓ | VM has no backup archive *and* no recent task | VM may not be running, or storage is completely inaccessible |

## Log Output

When healthy, the script produces output like:
```
Active PVE backup jobs: 2
  CT-Backup (backup-ct): VMs [100, 101, 102] @ 06:30
  VM-Backup (backup-vm): VMs [200, 201] @ 07:00
Tracking 5 VM/CT IDs: [100, 101, 102, 200, 201]
OK backups found: [100, 101, 102, 200, 201]
============================================================
PVE Backup Report — 2025-01-01 06:45
============================================================
CT-Backup (06:30): VM 100 ✅, VM 101 ✅, VM 102 ✅
VM-Backup (07:00): VM 200 ✅, VM 201 ✅

All clear — no unresolved backup issues.
```

When a failure is detected:
```
Failed backups found: [100]
VM 100: New failure detected (consecutive=0)
VM 100: No recent archive — triggering retry
Triggering background retry backup for VM 100
Retry backup for VM 100 started (pid 12345)
```

After consecutive failures:
```
Failed backups found: [100]
VM 100: Previous retry failed (consecutive=2)
============================================================
PVE Backup Watchdog Alert — 2025-01-01 08:00
============================================================

🚨 VM 100 backup FAILED — retry could not be started!
   First failure: 2025-01-01 06:32
   Last attempt: now (2025-01-01 08:00)
   Action needed — PVE host may be unreachable or vzdump not available.
```

## Troubleshooting

| Symptom | Likely Cause | Fix |
|---------|-------------|-----|
| `WARNING: Failed to get PVE tasks` | SSH not working | Verify key and `BatchMode=yes` SSH access to PVE host |
| `No backup tasks found` | PVE tasks empty or unreachable | Run `pvesh get /nodes/home/tasks --output-format json` on PVE directly |
| Retry not triggered | Cooldown period active | Wait 45 minutes or delete state file |
| False alert about missing archive | `BACKUP_STORAGE_DIRS` misconfigured | Ensure paths match your actual mount layout |
| `No recent archive — triggering retry` repeatedly | Backup failing consistently | Check PVE storage health and vzdump logs on PVE host |
