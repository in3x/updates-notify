# Automated Security Patching & Reboot Orchestration

Unintentional, cloud-independent micro-automation stack for system updates for both security and outstanding packages, supporting Ubuntu (22.04+) and RHEL (9+). Baseline requirements: Linux with Python 3.9+ (standard library only).

## Features

- **Cross-Distribution Support**: Native support for Ubuntu/Debian (`apt`, `unattended-upgrades`) and RHEL/CentOS (`dnf`, `dnf-automatic`, `needs-restarting`) on Ubuntu 22.04+ and RHEL 9+ (Python 3.9+ baseline).
- **Python 3.9+ Pure Stdlib Control Plane**: Stateless and stateful network streaming, cryptographic verification, and topic lifecycle management are packaged in a zero-dependency Python 3.9+ package (`updates_notify/`) and deployed into `/opt/updates-notify/libexec/updates-notify.pyz` with symlinks into `/usr/local/bin/` (and `/usr/local/libexec/`), preserving thin backward-compatible Bash wrappers.
- **FHS-Compliant Self-Contained Deployment**: Installed self-contained into `/opt/updates-notify/` (`bin/`, `libexec/`), with clean entrypoint symlinks in `/usr/local/bin/` and automatic SELinux security context restoration (`restorecon`).
- **Security and Outstanding Updates Monitoring**: Scans repositories daily for pending upgrades with detailed package counts and summaries.
- **Interactive NTFY Action Buttons**: Trigger remote, non-interactive package upgrades (`[🚀 Apply All Updates]`) directly from mobile or desktop notifications without opening SSH. Design notes are found at: [Notification Timing & NTFY Action Buttons](docs/design.md#notification-timing-ntfy-action-buttons)
- **3-Topic Notification Channels**: Routes messages to dedicated topics (`alerts`, `reboot`, and `control`) so critical alarms override Do-Not-Disturb while daily updates remain quiet. See design notes: [3-Topic Fleet Architecture & Watchdog Routing](docs/design.md#3-topic-fleet-architecture--watchdog-routing).
- **Post-Boot Confirmation Telemetry**: Startup service (`post-boot-notify.service`) dispatches an immediate confirmation to the reboot topic when a node returns online, reporting kernel version and uptime.
- **Safety-First Reboot Orchestration**: Enforces strict maintenance windows, verifies absence of active non-root SSH users, checks blocked background tasks, and verifies package manager locks before restarting. Design notes are found at: [Collision Prevention & Orchestration Safety](docs/design.md#collision-prevention--orchestration-safety).
- **Concurrency Locks**: Uses kernel-level non-blocking file locks (`flock`) on `/run/apply-all-updates.lock` and `/run/conditional-reboot.lock` to prevent parallel execution collisions.
- **Multi-Condition Audit & In-Window Silent Retries**: Audits all active blocking conditions without early exit, logs historical snapshots to `/var/log/reboot-blocks.log`, and retries silently every 15 minutes during the maintenance window to reboot automatically as soon as transient blocks clear.
- **5-Minute Pre-Reboot Grace Period**: Broadcasts high-priority alert notifications before reboot, giving operators time to cancel (`shutdown -c`) if needed.
- **Package-Level Audit Logging**: Identifies and logs the specific packages triggering the reboot need (from `/run/reboot-required.pkgs` or `needs-restarting`).
- **Failure Quarantine & Alerting**: Halts automated reboots if prior package installations failed, dispatching urgent alerts to NTFY and Healthchecks.io.
- **Decoupled Pipelines**: Separates pending update scanning from conditional reboot evaluation, preventing false alarms and execution collisions. Design notes are found at: [Pipeline Architecture & Decoupled Design documentation](docs/design.md#pipeline-architecture--decoupled-design).
- **Safe Configuration Deployment**: `deploy.sh` merges new template options into active configs without overwriting local customizations, creating timestamped backups (`.YYYYMMDD-HHMMSS.bak`, Configurable backup retention count.).
- **Cryptographic Remote Security**: Single-pass in-memory HMAC-SHA256 signed action buttons, persistent replay protection store (`/var/lib/updates-notify/consumed_nonces.json`, `0600` with 86400s pruning), 24-hour expiration TTL, fail-closed `NTFY_VALID_USER` ACL, and `clear=true` notification auto-dismissal allow safe execution over public notification channels. See the [Security Architecture & Hardening Guide](docs/security.md).
- **Dual-Key Secret Rotation**: Seamless zero-downtime routine rotation (`--rotate-secret`) and immediate-lockout emergency rotation (`--rotate-emergency`) built into `updates-notify topic` and `generate-topic.sh`.
- **Systemd Failure Monitoring**: Generic systemd failure notification unit (`failure-notification@.service`) that alerts on service crashes across your fleet, featuring a 600-second per-unit cooldown and journal log capture.
- **Topic Generation Utility**: Built-in CLI tool (`updates-notify topic` or `generate-topic.sh`) to produce unique, high-entropy NTFY topic names and site configurations.

## Architecture: Semantic Role Separation (`runners/` vs `src/updates_notify/`)

The repository explicitly separates concerns into two distinct architectural layers:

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

### 1. `runners/` — The OS Execution Layer (Bash)
- **Role**: Direct interaction with Linux operating system primitives, distribution package managers, kernel state, and systemd units.
- **Why Bash**: OS runners require synchronous access to native distribution tools (`apt-get`, `dpkg`, `dnf`, `rpm`), kernel locks (`exec 9>/run/*.lock; flock -n 9`), process inspection (`pgrep -x`), and system shutdown commands (`shutdown -r +5`).
- **Production Location**: Installed to `/opt/updates-notify/bin/` and symlinked to `/usr/local/bin/`.

### 2. `src/updates_notify/` — The Control Plane (Python 3.9+ Pure Stdlib)
- **Role**: Security boundaries, persistent state management, cryptographic signing/verification, and network streaming.
- **Why Python (Zero Dependencies)**: Stateful streaming, JSON parsing, constant-time HMAC comparison (`hmac.compare_digest`), persistent atomic disk stores (`/var/lib/updates-notify/consumed_nonces.json`), and safe inert config parsing are notoriously fragile and security-sensitive in Bash. Python eliminates shell injection and token leakage vectors while requiring zero external `pip` dependencies.
- **Production Location**: Compiled by `runners/build-zipapp.sh` into `/opt/updates-notify/libexec/updates-notify.pyz` and symlinked to `/usr/local/bin/updates-notify`.

### 3. `admin/` — Development & Local Test Infrastructure (Python 3.9+ Pure Stdlib)
- **Role**: Developer workstation isolation, loopback daemon management, and integration test infrastructure.
- **Integration with `ntfy-config`**: Consumes `ntfy-config`'s `admin/ntfy-manager.py` strictly in test mode (`--test`) to manage isolated loopback daemons (`127.0.0.1:2586`), provision test identities (`eric@in3x.io`), generate dedicated `updates-notify` test configurations (`~/.local/share/updates-notify/test-config/99-local.conf`, `0600`), and drive end-to-end integration tests.
- **Production Decoupling**: Production NTFY servers are managed by the standalone `ntfy-config` repository via system packages and systemd; `updates-notify` uses `admin/` solely for local integration testing.

---
## Why not Ansible? 

It's a matter of scale and complexity. Ansible has a scaling down problem and is relatively complex. The more I dug into it, the more I realized I would have to create many of the infrastructure scripts that I have here. 

Updates-notify solves the problem of:
- Automatic security updates.
- Optional installation non-security updates.
- Automatic rebooting.
- Notification of success or failure of various operations.
- Relatively low complexity of install and configuration.
- Handling a relatively small number of machines that do not have to be on the same network. 

If I had more than 15–20 machines to keep up to date, then I would look at Ansible, combined with some of the capabilities of updates-notify. 

## Why did I name it what I did? 

I'm blaming Gemini for this one. On the other hand, I think it knew that I am banned from naming children and animals in 38 states.

---
## Deployment Steps

The deployment process is as automated as one reasonably can. The deployment process breaks into 4 distinct areas:
- Prerequisite installation
- Site configuration
- Actual deployment
- Per-machine configuration 

### Prerequisites

> **Automatic Dependency Resolution:** The `deploy.sh` script automatically detects your distribution, provisions required repositories (CRB / EPEL on RHEL family), and installs all missing dependencies (`unattended-upgrades`, `dnf-utils` / `dnf-plugins-core`, `dnf-automatic` on RHEL 9, `etckeeper`, `git`, `openssl`, `curl`, `faketime`). It also checks whether `etckeeper` is already initialized so existing `/etc` version control history is strictly preserved. See design notes: [Automated Dependency Provisioning & Safe etckeeper Detection](docs/design.md#automated-dependency-provisioning-safe-etckeeper-detection).

If you prefer to pre-install dependencies manually before deploying:

- **RHEL 9 / 10+ & Clones (Rocky, Alma, CentOS Stream):**
    ```bash
    # 1. Resolve RHEL major version (9, 10, etc.) from /etc/os-release
    rhel_ver=$(. /etc/os-release && echo "${VERSION_ID%%.*}")

    # 2. Enable CodeReady Linux Builder (CRB)
    if command -v subscription-manager >/dev/null 2>&1; then
        sudo subscription-manager repos --enable "codeready-builder-for-rhel-${rhel_ver}-$(arch)-rpms"
    elif command -v crb >/dev/null 2>&1; then
        sudo FORCE_DNF=1 /usr/bin/crb enable
    else
        sudo dnf config-manager --set-enabled crb 2>/dev/null
    fi

    # 3. Enable EPEL (required for etckeeper)
    sudo dnf install -y epel-release 2>/dev/null || \
    sudo dnf install -y "https://dl.fedoraproject.org/pub/epel/epel-release-latest-${rhel_ver}.noarch.rpm"

    # 4. Install Python 3.9+, package utilities, version control, cryptographic, and testing tools
    if (( rhel_ver >= 10 )); then
        sudo dnf install -y python3 python3-pip dnf-plugins-core etckeeper git openssl curl faketime
    else
        sudo dnf install -y python3 python3-pip dnf-utils dnf-automatic etckeeper git openssl curl faketime
    fi

    # 5. Initialize etckeeper (only if /etc/.git does not already exist)
    if [[ ! -d /etc/.git && ! -d /etc/.hg && ! -d /etc/.bzr ]]; then
        sudo etckeeper init
        sudo etckeeper commit "Initial etckeeper commit prior to deployment"
    fi
    ```

- **Ubuntu / Debian Hosts (Ubuntu 22.04+, Debian 12+):**
    ```bash
    # 1. Update package indexes
    sudo apt-get update -qq

    # 2. Install Python 3.9+, unattended upgrades, version control, cryptographic, and testing tools
    sudo apt-get install -y python3 python3-pip unattended-upgrades etckeeper git openssl curl faketime

    # 3. Initialize etckeeper (only if /etc/.git does not already exist)
    if [[ ! -d /etc/.git && ! -d /etc/.hg && ! -d /etc/.bzr ]]; then
        sudo etckeeper init
        sudo etckeeper commit "Initial etckeeper commit prior to deployment"
    fi
    ```

---

### 1. Generate Site Configuration

Use `generate-topic.sh` to generate a site configuration populated with the 3-topic fleet architecture using a flat, prefix-based namespace (`https://ntfy.sh/<16_HEX_PREFIX>-<SYSTEM_GROUP>-<SUBTOPIC>`) and an independent 256-bit `FLEET_SECRET` (for HMAC signing, never shared or derived from the topics). Providing a valid `ntfy-valid-user` is mandatory to enforce access control. Configurations are created outside the repository under your user's XDG directory:

```bash
# Syntax: ./runners/generate-topic.sh <system-group-name> <ntfy-valid-user> [output-file]

./runners/generate-topic.sh homelab admin@example.com
# Output: Writes to ~/.config/updates-notify/site-conf/homelab/99-local.conf (chmod 0600)
```

This generates three dedicated flat subtopics (strictly validated against NTFY's 64-character limit):
1. **Alerts Topic (`<hex>-<group>-alerts`):** Observer stream dedicated to critical alarms, systemd execution failures, package update errors, and Healthchecks.io watchdog down events. Configured for maximum urgency (`urgent`). Observers cannot see or trigger action buttons.
2. **Reboot Topic (`<hex>-<group>-reboot`):** Dedicated to scheduled reboots (5-minute countdowns), deferrals, and post-boot startup confirmations.
3. **Control Topic (`<hex>-<group>-control`):** Dedicated exclusively to outstanding update digests, the background listener daemon (`remote-update-listener.service`), and interactive `[🚀 Apply Updates]` action buttons. Access is strictly controlled.

Edit `~/.config/updates-notify/site-conf/homelab/99-local.conf` to add your `NTFY_TOKEN` and `HC_PING_URL`:

```bash
nano ~/.config/updates-notify/site-conf/homelab/99-local.conf
```

_(Note: Secrets and configuration profiles reside in `~/.config/updates-notify/site-conf/` outside the git repository, upholding the zero-secret repository standard.)_


---

### 2. Execute Deployment Script

Run `deploy.sh` as `root`. You can provide your system group name directly, or run it without arguments to interactively choose an existing configuration from `~/.config/updates-notify/site-conf/` or create a new system group configuration directly from the menu:

```bash
# Syntax: sudo ./deploy.sh [system-group-name]

# Direct execution:
sudo ./deploy.sh homelab

# Or interactive menu selection (choose existing group or select 'n' to create a new one):
sudo ./deploy.sh
```

_If `etckeeper` is installed, the script automatically stages `/etc` prior to deployment and commits all changes upon completion._

---

### 3. Configuring The notifications and watchdog timeout. .

This updates-notify package organizes sets of machines into groups. Each group shares 3 NTFY 
topics between all of the machines in the group. Each machine has its own health check timer. 
Each health check timer is integrated with email and ntfy clients. The ntfy client in health 
check is connected to the group's alerts topic.

Each connection to ntfy channels requires an access token. Each machine in the group gets its 
own access token and uses that token to speak to all 3 of the shared topics. The health checks 
in the ntfy integration use a single token for all of the checks in a given group. This 
works out to N+1 NTFY access tokens, and N health check timers.

When the watchdog timer fires, it will send an ntfy message through the common alerts 
channel for any machine.

#### Starting Health checks configuration

1. On setup of the health checks NTFY integration
  1. Create a ntfy access token named <group name> watchdog. 
  1. In healthchecks.io's NTFY integration settings
    1. The topic should be the name of the group's alerts topic.
    1. Set the access token to the `<group name>` watchdog token value.

#### Starting NTFY configuration

1. Create NTFY Reserved topics for each topic in `~/.config/updates-notify/site-conf/<group-name>/99-local.conf` with permissions:
  1. NTFY_ALERTS_TOPIC: I can publish and subscribe, everyone can subscribe
  1. NTFY_REBOOT_TOPIC: I can publish and subscribe, everyone can subscribe
  1. NTFY_CONTROL_TOPIC: Only I can publish and subscribe

#### NTFY and Health checks set up

1. Edit /etc/conditional-reboot.conf.d/99-local.conf
1. For each machine in the system group,
   1. ntfy setup
      1. Create a machine-specific access token labeled `<host> pw-dc-topics` (create access token)
      1. Copy the machine-specific token into NTFY_TOKEN
   1. health checks setup
      1. Create a new check (add check)
      1. Name check: `pw-<host>-failsafe`
      1. Copy the ping URL into HC_PING_URL
    
### 4. Verify Package Managers & Systemd Timers

Verify that systemd timers are active and package managers merge your local configuration overrides:

```bash
# Check systemd timer status
sudo systemctl status conditional-reboot.timer

# Ubuntu / Debian: Verify effective Unattended-Upgrade rules
apt-config dump | grep -i "Unattended-Upgrade::"

# RHEL: Verify dnf-automatic schedule and service
sudo systemctl status dnf-automatic.timer
```

---

### 5. Validate Telemetry & Reboot Logic

Verify notification dispatches and test conditional reboot evaluation under simulated conditions:

```bash
# 1. Test manual telemetry dispatch
sudo /usr/local/bin/systemd-failure-notify.sh "test-service.service"

# 2. Verify telemetry dispatch in system logs
sudo journalctl -t conditional-reboot -n 20

# 3. Simulate an in-window execution check using libfaketime
sudo faketime '03:30:00' /usr/local/bin/conditional-reboot.sh
```

---

### 6. Validate Outstanding Updates & Remote Action Triggering

Test the optional/outstanding updates discovery pipeline, remote action buttons, and background listener:

```bash
# 1. Trigger the outstanding updates scan manually
# If upgradable packages exist, this dispatches a "📦 Updates Available" 
# notification to NTFY_CONTROL_TOPIC with the interactive [🚀 Apply Updates] button.
sudo /usr/local/bin/check-updates.sh

# 2. Verify scan results in system logs
sudo journalctl -t check-updates -n 20 --no-pager

# 3. Verify the remote command listener daemon is active and listening
sudo systemctl status remote-update-listener.service

# 4. Monitor live incoming command events on the listener
sudo journalctl -u remote-update-listener -f

# 5. Test the upgrade runner directly (applies packages and sends status telemetry)
sudo /usr/local/bin/apply-all-updates.sh

# 6. Inspect package upgrade log file
sudo tail -n 30 /var/log/package-upgrades.log

# 7. Test the weekly Friday updates digest
sudo /usr/local/bin/pending-updates-digest.sh
```
## security methods
This section will enumerate what you need to do when different security events arise and how to remedy them. 

#### Rotating Secrets

Rotate keys periodically or in emergencies using the CLI tool (`updates-notify topic` or `./runners/generate-topic.sh`):

```bash
# Routine zero-downtime rotation (24h grace window for pending buttons):
updates-notify topic --rotate-secret homelab
# Or via wrapper: ./runners/generate-topic.sh --rotate-secret homelab

# Emergency rotation (immediate revocation and replay cache flush):
updates-notify topic --rotate-emergency homelab
# Or via wrapper: ./runners/generate-topic.sh --rotate-emergency homelab
```

---

## When to Restart Systemd Services

The systemd units in `updates-notify` fall into two distinct categories: **oneshot services** (which spawn, execute, and exit) and **one persistent daemon** (`remote-update-listener.service`).

### 1. The Only Service Requiring Restarts: `remote-update-listener.service`

Because `remote-update-listener` runs continuously in the background holding a live connection to NTFY, it keeps its configuration in memory.

Restart it only when:
- **Credentials or topics change in `99-local.conf`**:
  - Rotated `FLEET_SECRET`
  - Changed `NTFY_CONTROL_TOPIC`, `NTFY_TOKEN`, or `NTFY_VALID_USER`
- **Listener code or zipapp is updated on disk**:
  - Modified `/usr/local/libexec/updates-notify.pyz`, `/usr/local/bin/remote-update-listener.sh`, or `/usr/local/bin/common-telemetry.sh`

```bash
sudo systemctl restart remote-update-listener.service
```

### 2. One-Shot Services and Fresh Configuration

* `conditional-reboot.service`
* `check-updates.service`
* `pending-updates-digest.service`
* `post-boot-notify.service`
* `failure-notification@.service`

These services do not run in the background. Systemd starts them fresh whenever their scheduled timer triggers, and they exit upon completion. Changes to blocked processes, reboot delay, and Healthchecks URLs in `99-local.conf` are validated and read from disk on the next run. Maintenance-window values are also read fresh, but changing the window requires a new timer rendering as described below.

### 3. Rendering and Reloading Timers (`*.timer`)

[`deploy.sh`](#deploysh) renders `OnCalendar=` entries from the active maintenance window using [`units/conditional-reboot.timer`](#unitsconditional-reboottimer) as its template, installs the result, and restarts `conditional-reboot.timer`. After changing `MAINTENANCE_WINDOW_START` or `MAINTENANCE_WINDOW_END`, rerun:

```bash
sudo ./deploy.sh <group>
```

Windows may cross midnight. The start is inclusive and the end is exclusive. Evaluations occur at 15-minute slots inside the window; a window containing no such slot is rejected rather than silently skipping reboots.

### Quick Reference Checklist

| Action Taken | Restart Required? | Command |
| :--- | :--- | :--- |
| **Edited blocked processes, reboot delay, or Healthchecks URL in `99-local.conf`** | ❌ **No** | Nothing (validated and read fresh on next run). |
| **Edited maintenance-window start/end in `99-local.conf`** | ✅ **Timer rendering required** | `sudo ./deploy.sh <group>` |
| **Rotated `FLEET_SECRET` or changed `NTFY_CONTROL_TOPIC`** | ✅ **Yes** | `sudo systemctl restart remote-update-listener.service` |
| **Edited scripts (`conditional-reboot.sh`, `check-updates.sh`)** | ❌ **No** | Nothing (read fresh on next run). |
| **Updated `updates-notify.pyz` or `remote-update-listener.sh`** | ✅ **Yes** | `sudo systemctl restart remote-update-listener.service` |
| **Ran `updates-notify topic --rotate-secret`** | ✅ **Handled** | The script prompts and restarts it automatically. |
| **Ran `sudo ./deploy.sh <group>`** | ✅ **Handled** | [`deploy.sh`](#deploysh) reloads systemd, renders the timer, and restarts the listener. |
| **Changed the timer template** | ✅ **Yes** | `sudo ./deploy.sh <group>` |

### Command / CLI Reference

Commands use `/etc/conditional-reboot.conf.d/99-local.conf` by default. `--config <path>` selects another file. Root is required when reading that root-only file or changing system state.

| Command | Purpose and side effects | Privileges and example |
| :--- | :--- | :--- |
| `updates-notify listen [--config <path>] [--no-enforce-perms]` | Runs the persistent NTFY listener; verified commands may start the upgrade runner. | Normally root: `sudo updates-notify listen` |
| `updates-notify notify --channel <channel> --title <title> --message <text> [--priority <priority>] [--actions <actions> \| --apply-action] [--config <path>]` | Sends a notification. `--apply-action` builds the signed, authenticated action in memory without printing its token. | Root for the default config: `sudo updates-notify notify --apply-action --channel control --title "Updates" --message "Pending"` |
| `updates-notify hc [status] [--config <path>]` | Pings Healthchecks; logs only a redacted destination. | Root for the default config: `sudo updates-notify hc fail` |
| `updates-notify action-btn [--include-token] [--config <path>]` | Prints a redacted action by default. `--include-token` deliberately exposes the bearer token on stdout for interactive use only. | `updates-notify action-btn --config <path>`; avoid `--include-token` in automation |
| `updates-notify export-reboot-config [--config <path>]` | Validates reboot settings and prints safely quoted Bash assignments; does not modify files. | `sudo updates-notify export-reboot-config` |
| `updates-notify reboot-timer --template <path> [--config <path>]` | Prints a timer rendered for the active window; does not install it. [`deploy.sh`](#deploysh) performs installation and restart. | `sudo updates-notify reboot-timer --template ./units/conditional-reboot.timer > /tmp/conditional-reboot.timer` |
| `updates-notify set --config <path> <key> <value>` | Atomically writes a 0600 config value; rejects double quotes, backslashes, and newlines before mutation. | `sudo updates-notify set --config /etc/conditional-reboot.conf.d/99-local.conf REBOOT_DELAY_MINUTES 9` |
| `updates-notify topic <group> <user> [output]` | Generates 3-channel topics and site profile; `<user>` is required (or run [`./runners/generate-topic.sh`](#runnersgenerate-topicsh)). | `updates-notify topic <group> <user> [output-path]` |
| `updates-notify topic --rotate-secret \| --rotate-emergency <group> [config]` | Rotates fleet secrets and atomically updates config; emergency mode also purges nonces. | Normally root: `sudo updates-notify topic --rotate-secret <group>` |
| [`./admin/ntfy-test.py`](#adminntfy-testpy) `install [-v <tag>] [-f]` | Installs standalone `ntfy` binary via `ntfy-config` to `~/.local/bin/ntfy`. | User space: `./admin/ntfy-test.py install` |
| [`./admin/ntfy-test.py`](#adminntfy-testpy) `setup [-p <port>] [--json]` | Configures loopback test instance via `ntfy-config`, spawns daemon, verifies health, and writes `updates-notify` test config (`99-local.conf` mode 0600) and `test.env`. | User space: `./admin/ntfy-test.py setup` |
| [`./admin/ntfy-test.py`](#adminntfy-testpy) `shutdown` | Gracefully stops the running local test daemon. | User space: `./admin/ntfy-test.py shutdown` |
| [`./admin/ntfy-test.py`](#adminntfy-testpy) `status [-p <port>]` | Reports binary installation, daemon running state, PID, `/v1/health`, and `updates-notify` test config status. | User space: `./admin/ntfy-test.py status` |
| [`./admin/ntfy-test.py`](#adminntfy-testpy) `config` | Performs additive configuration check between local `server.yml` and upstream template via `ntfy-config`. | User space: `./admin/ntfy-test.py config` |
| [`./admin/ntfy-test.py`](#adminntfy-testpy) `destroy [--all]` | Stops daemon and cleans binaries and runtime data; `--all` also removes local configuration files and test environment. | User space: `./admin/ntfy-test.py destroy` |
| [`./admin/ntfy-test.py`](#adminntfy-testpy) `test [-v] [-p <port>]` | Executes the full end-to-end integration test suite (`tests/test_end_to_end.py`) against the local NTFY test daemon (auto-starts daemon if stopped). | User space: `./admin/ntfy-test.py test` |

## Validation & Testing

```bash
# 1. Python Linting & Formatting
/home/eric/.local/bin/ruff check src admin tests
/home/eric/.local/bin/ruff format --check src admin tests

# 2. Complete Unit & End-to-End Test Suite
python3 -m unittest discover -s tests -v

# 3. Direct End-to-End Test Execution via ntfy-test
./admin/ntfy-test.py test -v

# 4. Build Standalone Zipapp
./runners/build-zipapp.sh
```

## License

This project is licensed under the **GNU Affero General Public License v3.0 or later** (AGPL-3.0-or-later). See the [`LICENSE`](LICENSE) file for the full license text.
