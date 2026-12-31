# Automated Security Patching & Reboot Orchestration

Unintentional, cloud-independent micro-automation stack for system updates for both security and outstanding packages, supporting Ubuntu (22.04+) and RHEL (9+). Baseline requirements: Linux with Python 3.9+ (standard library only).

Machines are organized into **groups** that share 3 NTFY topics (`alerts`, `reboot`, `control`) plus a Healthchecks.io watchdog. Security patches install automatically; reboots happen only inside a maintenance window and only when safe; everything else reports to your phone via ntfy.

---

## Quick Start

Get one machine fully managed in four steps. Run steps 1–2 once per **group** (on your workstation); run step 3 on **each machine** you want managed.

### 1. Generate the group configuration (once per group, on your workstation)

```bash
./runners/generate-topic.sh homelab admin@example.com
# Writes ~/.config/updates-notify/site-conf/homelab/99-local.conf (chmod 0600)
```

This creates the 3 NTFY topics and a 256-bit `FLEET_SECRET` (HMAC signing key) for the group. Then edit the generated file and add your `NTFY_TOKEN` and `HC_PING_URL`:

```bash
nano ~/.config/updates-notify/site-conf/homelab/99-local.conf
```

> Secrets and profiles live in `~/.config/updates-notify/site-conf/`, **outside** the git repository (zero-secret repo standard).
> 
> **For more detail:** See [The N+1 Token & Healthchecks Watchdog Architecture](docs/design.md#the-n1-token--healthchecks-watchdog-architecture) and [Cryptographic HMAC-SHA256 Action Buttons](docs/security.md#3-cryptographic-hmac-sha256-action-buttons).

### 2. Deploy to a machine (per machine, as root)

Deploy directly by specifying your group name:
```bash
sudo ./deploy.sh homelab
```

Or run without arguments to select interactively from a numbered menu of existing groups:
```bash
sudo ./deploy.sh
```

`deploy.sh` installs dependencies automatically (or you can pre-install them manually — see [Prerequisites](#prerequisites)), builds the zipapp into `/opt/updates-notify/libexec/updates-notify.pyz`, installs the runners into `/opt/updates-notify/bin/`, symlinks the CLI into `/usr/local/bin/`, renders the reboot timer from the maintenance window, and enables the systemd timers. If `etckeeper` is installed, it stages and commits `/etc` automatically.

> **For more detail:** See [Automated Dependency Provisioning & Safe etckeeper Detection](docs/design.md#automated-dependency-provisioning-safe-etckeeper-detection).

### 3. Wire up notifications for the group

1. In ntfy, create the 3 reserved topics from `99-local.conf` with permissions:
   - `NTFY_ALERTS_TOPIC` / `NTFY_REBOOT_TOPIC`: you can publish+subscribe, everyone can subscribe.
   - `NTFY_CONTROL_TOPIC`: only you can publish+subscribe (action buttons live here).
2. In Healthchecks.io, create one access token named `<group> watchdog`; set the NTFY integration topic to the group's alerts topic and the token to that value.

### 4. Per-machine configuration (per machine, as root)

Edit `/etc/conditional-reboot.conf.d/99-local.conf` on each machine and set:

- `NTFY_TOKEN` — a machine-specific ntfy access token (create one per host, labeled `<host> pw-dc-topics`).
- `HC_PING_URL` — a new Healthchecks check per machine, named `pw-<host>-failsafe`.

> **For more detail:** See [The N+1 Token & Healthchecks Watchdog Architecture](docs/design.md#the-n1-token--healthchecks-watchdog-architecture) for complete field mapping and credential partitioning rules.

### 5. Verify it is working (per machine)

Run through these checks on the managed host to confirm timers, package overrides, notification channels, and log auditing are operational.

#### A. Confirm systemd timers are active

Check the status of the reboot evaluation timer:
```bash
sudo systemctl status conditional-reboot.timer
```

On Ubuntu / Debian, verify that your local unattended-upgrades overrides are loaded:
```bash
apt-config dump | grep -i "Unattended-Upgrade::"
```

On Enterprise Linux / RHEL, verify that `dnf-automatic` is scheduled:
```bash
sudo systemctl status dnf-automatic.timer
```

#### B. Test notifications & telemetry dispatch

Send a test failure alert to verify the message arrives in your alerts topic:
```bash
sudo /usr/local/bin/systemd-failure-notify.sh "test-service.service"
```

Verify that the notification dispatch was recorded in syslog:
```bash
sudo journalctl -t conditional-reboot -n 20
```

Simulate an in-window execution check using `faketime` to test process and user locks without waiting for the maintenance window:
```bash
sudo faketime '03:30:00' /usr/local/bin/conditional-reboot.sh
```

Inspect the audit log to see why reboots were deferred or permitted:
```bash
sudo cat /var/log/reboot-blocks.log
```

#### C. Test remote actions & the listener daemon

Trigger an outstanding updates scan manually (if upgradable packages exist, this dispatches a `📦 Updates Available` notification to your control topic with an interactive `[🚀 Apply Updates]` button):
```bash
sudo /usr/local/bin/check-updates.sh
```

Verify the scan results in syslog:
```bash
sudo journalctl -t check-updates -n 20 --no-pager
```

Confirm that the background listener daemon is active and waiting for commands:
```bash
sudo systemctl status remote-update-listener.service
```

Stream live incoming events and command execution on the listener daemon:
```bash
sudo journalctl -u remote-update-listener -f
```

Test the upgrade runner directly (applies packages and sends status telemetry):
```bash
sudo /usr/local/bin/apply-all-updates.sh
```

Inspect the package upgrade history log:
```bash
sudo tail -n 30 /var/log/package-upgrades.log
```

> **For more detail:** See the [Verification, Telemetry Auditing & Troubleshooting Runbook](docs/design.md#verification-telemetry-auditing--troubleshooting-runbook).

That's it — the machine now gets automatic security updates, maintenance-window reboots, and ntfy/Healthchecks alerts.

---

## Day-2 Operations

### Updating updates-notify itself

Sync the new code to the machine (peer jj remote or rsync), then re-run the installer — it is idempotent and rebuilds everything:

```bash
sudo ./deploy.sh homelab
```

### When to restart systemd services

Only one unit needs a manual restart after changes: the persistent listener.

| Action taken | Restart needed? | Command |
| :--- | :--- | :--- |
| Edited blocked processes, reboot delay, or Healthchecks URL in `99-local.conf` | ❌ No (read fresh on next run) | — |
| Edited maintenance-window start/end | ✅ Timer re-render | `sudo ./deploy.sh <group>` |
| Rotated `FLEET_SECRET` or changed `NTFY_CONTROL_TOPIC` | ✅ Yes | `sudo systemctl restart remote-update-listener.service` |
| Updated `updates-notify.pyz` / `remote-update-listener.sh` | ✅ Yes | `sudo systemctl restart remote-update-listener.service` |
| Ran `updates-notify topic --rotate-secret` | ✅ Handled automatically | — |
| Ran `sudo ./deploy.sh <group>` | ✅ Handled (reloads systemd, renders timer, restarts listener) | — |

> **For more detail:** See [Systemd Service Lifecycle & Daemon Execution Model](docs/design.md#systemd-service-lifecycle--daemon-execution-model).

### Rotating secrets

For routine zero-downtime rotation (keeps the prior secret valid for a 24-hour grace window to accept pending action buttons):
```bash
updates-notify topic --rotate-secret homelab
```

For emergency rotation (immediate revocation of all past secrets and replay nonce cache flush):
```bash
updates-notify topic --rotate-emergency homelab
```

> **For more detail:** See [Secret Rotation Lifecycle](docs/security.md#10-secret-rotation-lifecycle-routine-vs-emergency).

### Validating a change end-to-end

Test individual subsystems manually to verify telemetry, execution logic, and logging:

Send a manual telemetry dispatch:
```bash
sudo /usr/local/bin/systemd-failure-notify.sh "test-service.service"
```

Simulate an in-window reboot evaluation using `faketime`:
```bash
sudo faketime '03:30:00' /usr/local/bin/conditional-reboot.sh
```

Execute the package upgrade runner directly:
```bash
sudo /usr/local/bin/apply-all-updates.sh
```

Generate the weekly pending updates digest manually:
```bash
sudo /usr/local/bin/pending-updates-digest.sh
```

Inspect recent reboot telemetry in syslog:
```bash
sudo journalctl -t conditional-reboot -n 20
```

Inspect the package upgrade history log:
```bash
sudo tail -n 30 /var/log/package-upgrades.log
```

> **For more detail:** See the [Verification, Telemetry Auditing & Troubleshooting Runbook](docs/design.md#verification-telemetry-auditing--troubleshooting-runbook).

---

## Reference

### Features

- **Cross-Distribution Support**: Ubuntu/Debian (`apt`, `unattended-upgrades`) and RHEL/CentOS (`dnf`, `dnf-automatic`, `needs-restarting`), Ubuntu 22.04+ / RHEL 9+, Python 3.9+ baseline.
- **Security and outstanding updates monitoring**: daily scan for pending upgrades with counts and summaries.
- **Interactive NTFY action buttons**: trigger remote non-interactive upgrades (`[🚀 Apply All Updates]`) from a notification — no SSH needed. See [Notification Timing & NTFY Action Buttons](docs/design.md#notification-timing-ntfy-action-buttons).
- **3-topic channels** (`alerts` / `reboot` / `control`) so critical alarms override Do-Not-Disturb. See [3-Topic Fleet Architecture & Watchdog Routing](docs/design.md#3-topic-fleet-architecture--watchdog-routing).
- **Post-boot confirmation telemetry** reporting kernel version and uptime when a node returns.
- **Safety-first reboot orchestration**: maintenance windows, no active non-root SSH users, blocked-task checks, package-manager lock checks. See [Collision Prevention & Orchestration Safety](docs/design.md#collision-prevention--orchestration-safety).
- **Concurrency locks** (`flock` on `/run/apply-all-updates.lock` and `/run/conditional-reboot.lock`).
- **Multi-condition audit & in-window silent retries**: logs blocking conditions to `/var/log/reboot-blocks.log`, retries every 15 minutes inside the window.
- **5-minute pre-reboot grace period** with cancel via `shutdown -c`.
- **Package-level audit logging** of reboot-triggering packages (`/run/reboot-required.pkgs`, `needs-restarting`).
- **Failure quarantine**: halts automated reboots after a failed install and alerts ntfy + Healthchecks.io.
- **Decoupled pipelines** (scan vs reboot evaluation). See [Pipeline Architecture](docs/design.md#pipeline-architecture--decoupled-design).
- **Safe config deployment**: `deploy.sh` merges template options without clobbering local values; timestamped `.YYYYMMDD-HHMMSS.bak` backups.
- **Cryptographic remote security**: in-memory HMAC-SHA256 action buttons, persistent nonce store (`/var/lib/updates-notify/consumed_nonces.json`, 0600, 86400s pruning), 24h TTL, fail-closed `NTFY_VALID_USER` ACL, `clear=true` auto-dismiss. See the [Security Architecture & Hardening Guide](docs/security.md).
- **Dual-key secret rotation** (`--rotate-secret` / `--rotate-emergency`).
- **Systemd failure monitoring** (`failure-notification@.service`, 600s per-unit cooldown, journal capture).
- **FHS-compliant self-contained install** under `/opt/updates-notify/` (`bin/`, `libexec/`) with symlinks in `/usr/local/bin/` and SELinux `restorecon`.

### Command / CLI Reference

Commands use `/etc/conditional-reboot.conf.d/99-local.conf` by default; `--config <path>` selects another file. Root is required when reading that root-only file or changing system state.

| Command | Purpose and side effects | Privileges and example |
| :--- | :--- | :--- |
| `sudo ./deploy.sh [--yes] [group]` | Local installer: builds zipapp into `/opt`, installs runners, renders timer, merges config, and enables systemd units. | Root: `sudo ./deploy.sh homelab` |
| `./deploy.sh <group> [user@]target-host` | Remote deploy: syncs repository to remote host via rsync and runs `sudo ./deploy.sh --yes <group>` over SSH. | Workstation user: `./deploy.sh homelab ubuntu@<target-host>` |
| `./deploy.sh <group> --fetch-config [user@]target-host` | Read-only remote inspection: fetches remote `/etc/conditional-reboot.conf.d/99-local.conf` and saves locally as `<profile>.remote`. | Workstation user: `./deploy.sh homelab --fetch-config <target-host>` |
| `./deploy.sh <group> --diff-config [user@]target-host` | Read-only remote inspection: diffs remote `/etc/conditional-reboot.conf.d/99-local.conf` against local site configuration. | Workstation user: `./deploy.sh homelab --diff-config <target-host>` |
| `updates-notify listen [--config <path>] [--no-enforce-perms]` | Runs the persistent NTFY listener; verified commands may start the upgrade runner. | `sudo updates-notify listen` |
| `updates-notify notify --channel <channel> --title <title> --message <text> [--priority <priority>] [--actions <actions> \| --apply-action] [--config <path>]` | Sends a notification; `--apply-action` builds the signed action in memory without printing its token. | `sudo updates-notify notify --apply-action --channel control --title "Updates" --message "Pending"` |
| `updates-notify hc [status] [--config <path>]` | Pings Healthchecks; logs only a redacted destination. | `sudo updates-notify hc fail` |
| `updates-notify action-btn [--include-token] [--config <path>]` | Prints a redacted action by default; `--include-token` exposes the bearer token on stdout (interactive use only). | `updates-notify action-btn --config <path>` |
| `updates-notify export-reboot-config [--config <path>]` | Validates reboot settings and prints safely quoted Bash assignments; does not modify files. | `sudo updates-notify export-reboot-config` |
| `updates-notify reboot-timer --template <path> [--config <path>]` | Prints a rendered timer; does not install it (`deploy.sh` does). | `sudo updates-notify reboot-timer --template ./units/conditional-reboot.timer > /tmp/conditional-reboot.timer` |
| `updates-notify set --config <path> <key> <value>` | Atomically writes a 0600 config value; rejects double quotes, backslashes, newlines. | `sudo updates-notify set --config /etc/conditional-reboot.conf.d/99-local.conf REBOOT_DELAY_MINUTES 9` |
| `updates-notify topic <group> <user> [output]` | Generates 3-channel topics and site profile. | `updates-notify topic <group> <user> [output-path]` |
| `updates-notify topic --rotate-secret \| --rotate-emergency <group> [config]` | Rotates fleet secrets and atomically updates config; emergency also purges nonces. | `sudo updates-notify topic --rotate-secret <group>` |
| `./admin/ntfy-test.py install [-v <tag>] [-f]` | Installs standalone `ntfy` binary via `ntfy-config` to `~/.local/bin/ntfy`. | `./admin/ntfy-test.py install` |
| `./admin/ntfy-test.py setup [-p <port>] [--json]` | Configures a loopback test ntfy instance and writes a test config (0600). | `./admin/ntfy-test.py setup` |
| `./admin/ntfy-test.py shutdown` | Stops the local test daemon. | `./admin/ntfy-test.py shutdown` |
| `./admin/ntfy-test.py status [-p <port>]` | Reports binary/daemon/config status. | `./admin/ntfy-test.py status` |
| `./admin/ntfy-test.py config` | Additive config check between local `server.yml` and upstream template. | `./admin/ntfy-test.py config` |
| `./admin/ntfy-test.py destroy [--all]` | Stops daemon, cleans binaries/runtime; `--all` also removes config. | `./admin/ntfy-test.py destroy` |
| `./admin/ntfy-test.py test [-v] [-p <port>]` | Full end-to-end test suite against the local test daemon. | `./admin/ntfy-test.py test` |

### Validation & Testing (development)

Audit Python code for errors, invalid syntax, and import hygiene using ruff linter:
```bash
/home/eric/.local/bin/ruff check src admin tests
```

Check code formatting compliance. Run this check during development or pre-commit audits to ensure consistency without touching files. If formatting drift is reported, run without `--check` (`/home/eric/.local/bin/ruff format src admin tests`) to reformat files automatically:
```bash
/home/eric/.local/bin/ruff format --check src admin tests
```

Run the unit test suite:
```bash
python3 -m unittest discover -s tests -v
```

Execute the local end-to-end integration test suite against loopback NTFY:
```bash
./admin/ntfy-test.py test -v
```

Build the standalone executable zipapp:
```bash
./runners/build-zipapp.sh
```

---

## Detail

### Architecture: Semantic Role Separation (`runners/` vs `src/updates_notify/`)

```text
updates-notify/
├── runners/                   # OS Execution Layer (Bash) -> /opt/updates-notify/bin/
│   ├── apply-all-updates.sh   # Low-level package managers, flock locks, etckeeper
│   ├── conditional-reboot.sh  # Multi-condition safety audits, pgrep -x, shutdown
│   ├── check-updates.sh       # Distro package state queries
│   ├── post-boot-notify.sh    # Kernel & uptime boot confirmation
│   ├── systemd-failure-notify.sh # Service crash traps, cooldown, journalctl
│   └── common-telemetry.sh    # Thin delegation wrappers
│
├── src/
│   └── updates_notify/        # Control Plane (Python 3.9+ Stdlib) -> updates-notify.pyz
│       ├── config.py          # Safe inert config loader (no source/eval, 0600 root check)
│       ├── crypto.py          # Constant-time HMAC-SHA256 & persistent NonceStore
│       ├── listener.py        # Streaming ntfy JSON daemon with fail-closed ACL & worker lock
│       ├── telemetry.py       # urllib.request HTTP headers & in-memory tokens
│       ├── topic_manager.py   # Structured topic generation & secret rotation
│       └── cli.py             # Unified CLI (listen, notify, hc, action-btn, topic)
│
├── admin/
│   └── ntfy-test.py           # Test manager integrating with ntfy-config (~/.local)
│
├── deploy.sh                  # Installer: builds zipapp to /opt, symlinks into /usr/local/bin
└── units/                     # Systemd services & timers targeting /usr/local/bin symlinks
```

- **`runners/` — OS Execution Layer (Bash)**: direct interaction with OS primitives — package managers (`apt-get`, `dpkg`, `dnf`, `rpm`), kernel locks (`exec 9>/run/*.lock; flock -n 9`), process inspection (`pgrep -x`), shutdown commands (`shutdown -r +5`). Installed to `/opt/updates-notify/bin/`, symlinked to `/usr/local/bin/`.
- **`src/updates_notify/` — Control Plane (Python 3.9+ pure stdlib)**: security boundaries, persistent state, crypto, and network streaming — the things that are fragile and security-sensitive in Bash. Compiled by `runners/build-zipapp.sh` into `/opt/updates-notify/libexec/updates-notify.pyz`, symlinked to `/usr/local/bin/updates-notify`.
- **`admin/` — Development & local test infrastructure**: `ntfy-test.py` consumes `ntfy-config`'s `admin/ntfy-manager.py` strictly in test mode (`--test`) for isolated loopback daemons (`127.0.0.1:2586`) and end-to-end tests. Production ntfy servers are managed by the standalone `ntfy-config` repo; `admin/` is test-only.

### Prerequisites (manual alternative)

`deploy.sh` resolves dependencies automatically (CRB/EPEL on RHEL family; checks existing `etckeeper` init and preserves its history — see [Automated Dependency Provisioning](docs/design.md#automated-dependency-provisioning-safe-etckeeper-detection)). To pre-install manually:

- **RHEL 9/10+ & clones (Rocky, Alma, CentOS Stream)**: enable CRB (`subscription-manager repos --enable codeready-builder-...` / `sudo FORCE_DNF=1 crb enable` / `dnf config-manager --set-enabled crb`), enable EPEL (`dnf install -y epel-release` or the fedoraproject URL), then `dnf install -y python3 python3-pip dnf-plugins-core etckeeper git openssl curl faketime` (RHEL 10+) or `dnf-utils dnf-automatic` instead on RHEL 9; init `etckeeper` if `/etc/.git` doesn't exist.
- **Ubuntu 22.04+ / Debian 12+**: `apt-get update -qq`, `apt-get install -y python3 python3-pip unattended-upgrades etckeeper git openssl curl faketime`, init `etckeeper` if needed.

### How it works, in one paragraph

A daily `check-updates` timer scans for pending packages and posts a digest with an action button to the `control` topic. The persistent `remote-update-listener` verifies the HMAC signature, TTL, and nonce of any incoming command and can launch `apply-all-updates.sh` (flock-protected). Security patches install via `unattended-upgrades` / `dnf-automatic` with local overrides. `conditional-reboot` evaluates reboot needs only inside the maintenance window, checks for active SSH users / blocked processes / package-manager locks, and schedules `shutdown -r +5` with a 5-minute alert — deferring cleanly when anything is blocked. All failures and reboots report to the `alerts` topic and Healthchecks.io.

### Why not Ansible?

Scale and complexity: Ansible has a scaling-*down* problem. updates-notify covers automatic security updates, optional non-security updates, automatic reboots, success/failure notifications, and small fleets that aren't on one network — at much lower complexity. Above ~15–20 machines, consider Ansible combined with updates-notify.

### Why the name?

Blame Gemini. (It knew I'm banned from naming children and animals in 38 states.)

### License

GNU Affero General Public License v3.0 or later (AGPL-3.0-or-later). See [`LICENSE`](LICENSE).
