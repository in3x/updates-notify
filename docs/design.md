# Automated Security Patching & Reboot Orchestration
Design notes.

## Repository Layout & Architectural Role Separation

The codebase is organized into two distinct operational and architectural tiers:

```text
updates-notify/
├── runners/                   # OS Execution Layer (Bash) -> installed to /opt/updates-notify/bin/
│   ├── apply-all-updates.sh   # Full non-interactive package upgrade runner with flock lock
│   ├── conditional-reboot.sh  # Multi-condition reboot evaluation, exact process matching, flock lock
│   ├── check-updates.sh       # Daily pending update scanner and action button dispatcher
│   ├── pending-updates-digest.sh # Weekly digest notifier
│   ├── post-boot-notify.sh    # Startup service confirming boot success, running kernel, and uptime
│   ├── systemd-failure-notify.sh # Service failure notification dispatcher with 600s cooldown
│   ├── build-zipapp.sh        # Automated builder packaging src/updates_notify into updates-notify.pyz
│   ├── common-telemetry.sh    # Thin backward-compatible wrapper delegating to updates-notify.pyz
│   ├── remote-update-listener.sh # Backward-compatible wrapper delegating to updates-notify.pyz listen
│   ├── generate-topic.sh      # Backward-compatible wrapper delegating to updates-notify.pyz topic
│   └── apt-post-install-telemetry.sh # Post-install hook for APT hosts
│
├── src/
│   └── updates_notify/        # Control Plane Package (Python 3.9+ Stdlib) -> updates-notify.pyz
│       ├── config.py          # Inert config loader (validates 0600 permissions & root ownership without source)
│       ├── crypto.py          # Single-pass HMAC-SHA256, 24h rotation window, persistent NonceStore
│       ├── telemetry.py       # In-memory ntfy and Healthchecks.io dispatcher using urllib.request
│       ├── listener.py        # Streaming ntfy JSON daemon with fail-closed ACL & async worker lock
│       ├── topic_manager.py   # Structured topic and fleet secret lifecycle manager (atomic config updates)
│       └── cli.py             # Unified CLI entrypoint (listen, notify, hc, action-btn, topic, --version)
│
├── admin/
│   └── ntfy-test.py           # Test manager integrating with ntfy-config (~/.local, loopback port 2586)
│
├── deploy.sh                  # Root installer (builds zipapp to /opt, installs runners, creates symlinks)
├── conf/                      # Upstream canonical configuration templates (99-local.conf.example)
├── site-conf/                 # Concrete site profiles per environment (excluded from Git)
├── units/                     # Canonical systemd service and timer definitions
├── apt/apt.conf.d/            # Debian/Ubuntu package manager local overrides
├── dnf/                       # RHEL/CentOS package manager local overrides
├── tests/                     # Security, wire integration, and adversarial regression suites
├── docs/anti-patterns.md      # Summary of evaluated and rejected architectural anti-patterns
└── PROBLEMS-FOR-FUTURE-ME.md  # Operational backlog, technical debt, and future design challenges

---

### Architectural Tier 1: The OS Execution Layer (`runners/` — Bash)
- **Primary Domain**: Interfacing directly with Linux kernel primitives, systemd units, and package managers.
- **Why Bash**: OS execution runners need synchronous execution, direct file descriptor manipulation for kernel flock locks (`exec 9>/run/*.lock; flock -n 9`), native package manager execution (`apt-get`, `dpkg`, `dnf`), process inspection (`pgrep -x`), and invocation of system shutdown tools (`shutdown -r +5`).
- **Deployment**: Installed self-contained into `/opt/updates-notify/bin/` with entrypoint symlinks in `/usr/local/bin/`.

### Architectural Tier 2: The Control Plane (`src/updates_notify/` — Python 3.9+ Stdlib)
- **Primary Domain**: High-level state management, security boundaries, cryptography, and network streaming.
- **Why Python Standard Library**: Stateful HTTP streaming, constant-time cryptographic verification (`hmac.compare_digest`), persistent atomic JSON stores (`/var/lib/updates-notify/consumed_nonces.json`), and safe inert config parsing without `source` or `eval` are robust and secure in Python. Requiring zero third-party `pip` packages ensures complete independence from external package registries.
- **Deployment**: Compiled by `runners/build-zipapp.sh` into a standalone zipapp executable at `/opt/updates-notify/libexec/updates-notify.pyz` and symlinked to `/usr/local/bin/updates-notify`.

### Architectural Tier 3: Management & Developer Testing Layer (`admin/` — Python 3.9+ Stdlib)
- **Primary Domain**: Workstation test isolation, local daemon management, and integration test infrastructure.
- **Role**: Operates strictly unprivileged inside `~/.local/`, integrating directly with `ntfy-config` (`admin/ntfy-manager.py`) in `--test` mode. Launches loopback test daemons on `127.0.0.1:2586`, provisions test identities (`eric@in3x.io`), generates dedicated `updates-notify` test configurations (`~/.local/share/updates-notify/test-config/99-local.conf`, mode `0600`), and drives automated end-to-end integration tests (`tests/test_end_to_end.py`).
- **Separation**: Decoupled from production server configuration (`ntfy-config`), ensuring client testing requires no root access or system modifications.

---

## Pipeline Architecture & Decoupled Design

The system splits package management and reboot orchestration into two decoupled, independent pipelines to avoid mixing update notifications with reboot lifecycles:

```mermaid
graph TD
    subgraph P1 ["1. Outstanding Updates Pipeline (Daily @ 08:00)"]
        A[check-updates.timer] --> B[check-updates.sh]
        B --> C{Pending Updates?}
        C -->|Yes| D[Dispatch NTFY: Updates Available + Action Button]
        C -->|No| E[Log: Clean & Ping Healthchecks]
    end
```    
```mermaid
    subgraph P2 ["2. Conditional Reboot Pipeline (Deploy-Rendered Window)"]
        F[conditional-reboot.timer] --> G[conditional-reboot.sh]
        G --> H{Reboot Required?}
        H -->|No| I[Log: No Reboot Required]
        H -->|Yes| J{Safety Checks: Window, Sessions, Locks}
        J -->|Blocked| K[Dispatch NTFY: Reboot Deferred]
        J -->|Passed| L[Dispatch NTFY: Reboot Scheduled]
        L --> M[Execute shutdown -r +5]
    end
```

### Key Architectural Separation

| Pipeline | Trigger / Schedule | Responsibility | Telemetry Output |
| :--- | :--- | :--- | :--- |
| **Outstanding Updates** | `check-updates.timer` (Daily @ 08:00) | Scans repositories for available packages waiting to be upgraded. | `📦 Updates Available` (includes interactive `[🚀 Apply All Updates]` button). |
| **Conditional Reboot** | `conditional-reboot.timer` (deploy-rendered 15-minute slots inside the configured window) | Evaluates post-installation reboot flags (`/run/reboot-required` / `needs-restarting -r`). | `🔄 Reboot Scheduled` (when safe) or `ℹ️ Reboot Deferred` (when blocked). |

#### Why Decouple These Pipelines?
1. **Systems with Available Updates That Do Not Require a Reboot**: A host can have pending package upgrades without needing a restart. Decoupling ensures you are alerted to pending updates without false reboot warnings.
2. **Systems Needing a Reboot with No Further Updates**: A host that installed a kernel patch during an automated cycle may have zero outstanding updates but still needs a clean reboot.
3. **Collision Safety**: Keeping update scanning independent from reboot execution ensures maintenance windows are reserved strictly for safe reboot orchestration.

---

## 3-Topic Fleet Architecture & Watchdog Routing

To avoid alert fatigue, enforce strict separation between observers and administrators, and enable tailored notification policies across mobile and desktop devices, the pipeline routes notifications through three distinct functional channels under a unified group namespace:

### Endpoint Naming Format
All NTFY endpoints are structured using a high-entropy 16-character random hex prefix coupled with the site's dynamic system group name:
```text
https://ntfy.sh/<16_RANDOM_HEX_CHARS>-<SYSTEM_GROUP_NAME>-<SUBTOPIC>
```
*Note: NTFY topics are strictly flat namespaces (max 64 characters: `a-z`, `A-Z`, `0-9`, `-`, `_`). The subtopic suffix (`-alerts`, `-reboot`, `-control`) is joined via hyphens, ensuring compliance with NTFY HTTP API routing.*

```mermaid
graph TD
    subgraph Alerts_Channel ["1. Alerts Topic: ...-<SYSTEM_GROUP_NAME>-alerts (Urgent / Alarm)"]
        A1[systemd-failure-notify.sh] --> A[Observer / Alerts Stream]
        A2[Script Crashes / failure_handler] --> A
        A3[Failed Package Installations] --> A
        A4["Healthchecks.io Watchdog (Down Event)"] -.-> A
    end

    subgraph Reboot_Channel ["2. Reboot Topic: ...-<SYSTEM_GROUP_NAME>-reboot (High Priority Chime)"]
        R1[conditional-reboot.sh: Scheduled in 5m] --> R[Reboot Lifecycle Stream]
        R2[conditional-reboot.sh: Deferred] --> R
        R3[post-boot-notify.sh: Boot Successful] --> R
    end

    subgraph Control_Channel ["3. Control Topic: ...-<SYSTEM_GROUP_NAME>-control (Action Buttons & Listener)"]
        C1[check-updates.sh: Updates Available] --> C[Control & Action Stream]
        C2[Interactive Apply Updates Buttons] --> C
        C3[remote-update-listener.sh Listener] <--> C
    end
```

### Channel Routing & Purpose

| Subtopic | Topic Format | Intended Purpose | Urgency Level | Access & Security Model |
| :--- | :--- | :--- | :--- | :--- |
| **`alerts`** | `<hex>-<group>-alerts` | Critical service crashes, update failures, pipeline errors. | **Max / Urgent** | **Observer Stream**: Dedicated to monitoring and visibility. Observers can see system status without seeing action triggers or buttons. Anyone attempting unauthorized execution on this stream is blocked. **Designated target for Healthchecks.io watchdog down events.** |
| **`reboot`** | `<hex>-<group>-reboot` | Scheduled reboots (5m countdown), deferral notices, and post-boot startup confirmations. | **High** | Alerts operators when a reboot is pending or confirms when a node has successfully returned online. |
| **`control`** | `<hex>-<group>-control` | Outstanding update digests, interactive `[🚀 Apply Updates]` buttons, and the listener daemon. | **Default** | **Strict Access Control**: Dedicated exclusively to interactive triggers and command execution. Protected via mandatory `NTFY_VALID_USER` credentials, 16-round HMAC-SHA256 signatures, single-use nonces, and `clear=true` auto-dismissal. |

### Channel Allocation Map

| Channel | Target Subtopic | Associated Messages & Triggers | Priority | Source Script / Service |
| :--- | :--- | :--- | :--- | :--- |
| **Alerts** | `<hex>-<group>-alerts` | • `🚨 Systemd Execution Failure`<br>• `❌ Updates Failed`<br>• `⚠️ Reboot Aborted`<br>• `🚨 Pipeline Failure`<br>• Healthchecks.io watchdog down/timeout alerts | `urgent` | • `systemd-failure-notify.sh`<br>• `apply-all-updates.sh`<br>• `conditional-reboot.sh`<br>• `common-telemetry.sh` (`failure_handler`)<br>• Healthchecks.io integration |
| **Reboot** | `<hex>-<group>-reboot` | • `🔄 Reboot Scheduled` (5m countdown)<br>• `ℹ️ Reboot Deferred` (active user sessions, outside window, process/file locks)<br>• `✅ Boot Successful` (system back online) | `high` / `default` | • `conditional-reboot.sh`<br>• `post-boot-notify.sh` |
| **Control** | `<hex>-<group>-control` | • `📦 Updates Available`<br>• `📦 Weekly Updates Digest`<br>• `⏳ Updates In Progress`<br>• `✅ Updates Completed`<br>• `[🚀 Apply Updates]` action button POST target<br>• `remote-update-listener.sh` subscription stream | `default` (min priority on button click) | • `check-updates.sh`<br>• `pending-updates-digest.sh`<br>• `apply-all-updates.sh`<br>• `common-telemetry.sh`<br>• `remote-update-listener.sh` |

### Fleet Multi-Host Differentiation
On shared topics spanning multiple machines:
- **Title Prefixing**: All telemetry messages automatically prepend `[<hostname>]` (e.g. `[pond] 🔄 Reboot Scheduled`).
- **Targeted Action Payloads**: Remote action buttons embed target host IDs (`apply_updates:<hostname>:...`) so other nodes sharing the topic ignore non-targeted commands.
- **Security Violation Auditing**: All apparent security violations (unauthorized publishers, forged HMAC signatures, replayed nonces, expired commands) are explicitly logged to syslog with `SECURITY VIOLATION:`.

---

## Collision Prevention & Orchestration Safety

The pipeline guarantees that conditional reboots and package upgrades never collide:

1. **Non-Blocking Concurrency Locks (`flock`)**:
   - `apply-all-updates.sh` acquires a dedicated kernel file lock (`exec 9>/run/apply-all-updates.lock; flock -n 9 || exit 0`) immediately on startup.
   - `conditional-reboot.sh` acquires its own lock (`exec 9>/run/conditional-reboot.lock; flock -n 9 || exit 0`).
   - If a duplicate run is triggered while an instance is active, subsequent invocations exit cleanly without race conditions.

2. **Process-Level Inspection**:
   - `conditional-reboot.sh` inspects the system process table for active package managers (`apt`, `apt-get`, `dpkg`, `unattended-upgrade`, `dnf`, `yum`, `rpm`, `check-updates`, `apply-all-updates`) using exact name matching (`pgrep -x`) so process arguments (e.g. text editing config files) never trigger false blocks.
   - If any upgrade or check is active, `conditional-reboot.sh` logs `Blocked process is active. Deferring reboot.` and defers without scheduling a restart.

3. **Filesystem Lock Inspection**:
   - `conditional-reboot.sh` checks package manager lock files (such as `/var/lib/dpkg/lock-frontend` on Debian/Ubuntu, `/run/lock/libdnf5` on RHEL 10, `/var/lib/dnf/rpmdb_lock.pid` and `/var/cache/dnf/*_lock.pid` on RHEL 9) using `fuser`. If a lock is held by an active process, reboot is deferred.

4. **Pre-Reboot Grace Delay**:
   - When all safety checks pass, `conditional-reboot.sh` dispatches a high-priority `🔄 Reboot Scheduled` notification and schedules `shutdown -r +5` (5-minute countdown).
   - This grace period gives operators time to cancel an automated reboot (`sudo shutdown -c`) if needed.

5. **Failure Flag Quarantine & Non-Package Isolation**:
   - If package installation encounters an error, the pipeline sets `/run/package-update.failed`.
   - `conditional-reboot.sh` refuses to restart the machine until the failure flag is resolved by a subsequent successful run.
   - The generic unit crash notifier (`systemd-failure-notify.sh`) does **not** touch `/run/package-update.failed` when reporting failures of unrelated system services, avoiding false package quarantine blocks. It enforces a 600-second per-unit cooldown (`/run/updates-notify/fail-cooldown-<sanitized_unit>`) and appends the last 10 lines of `journalctl -u <unit>` directly to the alert.

6. **Multi-Condition Audit & Persistent Logging**:
   - Instead of exiting on the first failing check, `conditional-reboot.sh` executes a full multi-condition inspection across all safety dimensions:
     - **Hard Blocks**: `package_failure` flag, active package manager locks (`dpkg`, `libdnf5`, `rpmdb`), blocked background processes (`borg`, `rsync`).
     - **Soft Blocks**: `outside_window`, active interactive user sessions (`user_sessions` with UID, terminal PTY, and origin IP).
   - Records the complete audit snapshot to `/var/log/reboot-blocks.log`, syslog, and the NTFY notification body.
   - For design analysis on future session whitelisting and bypass mechanics, see [Problems for Future Me](../PROBLEMS-FOR-FUTURE-ME.md).

7. **In-Window Silent Retries (15-Minute Evaluations)**:
   - `deploy.sh` renders `conditional-reboot.timer` from the active maintenance window. The default 02:00–05:00 window produces quarter-hour slots from 02:00 through 04:45; overnight windows produce calendars on both sides of midnight. Start is inclusive and end is exclusive.
   - `conditional-reboot.sh` validates and imports the current config on every run. Window or array values that cannot be represented safely are rejected instead of silently ignored.
   - When a block is encountered inside the window, it sends **exactly one** detailed alert at the start of the blockage (`reboot_deferred_reported`) and continues retrying silently every 15 minutes.
   - If a transient condition clears (e.g. backup job completes, idle SSH terminal disconnects), the next 15-minute retry detects a clean state and initiates the reboot automatically.

---

## Notification Timing & NTFY Action Buttons

The pipeline supports remote action buttons via NTFY (e.g. `[🚀 Apply All Updates]`):

- **Delayed Execution**:
  If a notification arrives at 3:00 AM and you tap the action button at 3:00 PM (12 hours later), it works seamlessly. The NTFY action button issues a live HTTP request to your host's listener at the exact moment you tap it.
- **Real-Time State Evaluation**:
  When the action button triggers `apply-all-updates.sh`, the script evaluates package status live against current repositories.
- **Reboot Independence**:
  If a reboot occurs between receiving the notification and pressing the button, the system state remains clean (since `/run` flags reside on `tmpfs`). Tapping the button post-reboot simply queries the package manager; if updates were already applied, it safely reports that 0 packages need upgrading.
- **Fail-Closed Publisher Verification (ACL)**:
  `listener.py` connects to the structured `/json` stream instead of `/raw`. If `NTFY_VALID_USER` is configured, messages lacking `"username"` (anonymous events) or with mismatched usernames are rejected fail-closed with a security log warning.
- **Non-Blocking Asynchronous Worker**:
  Verified update commands invoke `/usr/local/bin/apply-all-updates.sh` in a non-blocking background thread with a mutex lock, ensuring long-running package downloads and installations never block the active HTTP event stream.

---

## Automated Dependency Provisioning & Safe etckeeper Detection

### 1. Automated Cross-Platform Dependency Provisioning

To enable zero-touch bootstrapping across heterogeneous fleets, `deploy.sh` automates the dependency and repository resolution process:

- **Preflight Python 3.9+ Verification**:
  - Validates `python3 >= 3.9` runtime availability.
  - Checks required modules, attempting installation via OS package managers first (`apt-get` / `dnf`), with automatic fallback to `pip3 install --user --break-system-packages` if an OS package is unavailable.
- **RHEL Ecosystem (RHEL 9+, CentOS Stream, Rocky Linux, AlmaLinux)**:
  - **Dynamic Version Detection**: Extracts the active major version at runtime from `/etc/os-release` (`VERSION_ID`), with `rpm -E %rhel` fallback, cleanly validating an integer (`9`, `10`, etc.) across bare-metal and virtual Enterprise Linux hosts (RHEL 8 is unsupported).
  - **CodeReady Linux Builder (CRB)**: Automatically activates the CRB repository, which is required to satisfy upstream package dependencies for EPEL tools:
    - On registered RHEL nodes: `subscription-manager repos --enable codeready-builder-for-rhel-${rhel_ver}-$(arch)-rpms`
    - On RHEL clones / standard DNF systems: `crb enable` or `dnf config-manager --set-enabled crb`
  - **EPEL Provisioning**: Automatically installs the Extra Packages for Enterprise Linux (EPEL) configuration package if not already registered, ensuring `etckeeper` is installable.
  - **Core Tools**: Resolves and installs missing core requirements (`dnf-utils` or `dnf-plugins-core`, `dnf-automatic`, `etckeeper`, `git`, `openssl`, `curl`, `faketime`).
- **Debian / Ubuntu Ecosystem (Ubuntu 22.04+, Debian 12+)**:
  - Automatically updates package indexes and installs missing dependencies (`unattended-upgrades`, `etckeeper`, `git`, `openssl`, `curl`, `faketime`) using `DEBIAN_FRONTEND=noninteractive`.

---

### 2. Safe `etckeeper` Repository Detection & VCS Preservation

Managing `/etc` in version control is critical for infrastructure stability, but automated installers often risk re-initializing and overwriting existing repositories. The deployment pipeline enforces strict VCS safety checks:

```mermaid
graph TD
    A[Inspect etckeeper binary] -->|Present| B{Check VCS Directory in /etc}
    A -->|Missing| C[Log warning & proceed without /etc tracking]
    B -->|/etc/.git, .hg, or .bzr exists| D[Existing Repo Detected]
    B -->|No VCS dir found| E[Uninitialized Repo]
    D --> F[Preserve Existing History]
    F --> G[Run etckeeper pre-install: Stage changes]
    E --> H[Run etckeeper init]
    H --> I[Configure default git author if missing]
    I --> J[Run initial baseline commit]
    G --> K[Deploy updates-notify components]
    J --> K
    K --> L[Run etckeeper post-install: Commit changes]
```

#### Safety Guarantees:
1. **Zero-Destruction Guarantee**: `deploy.sh` checks for the presence of `/etc/.git`, `/etc/.hg`, or `/etc/.bzr`. If an existing VCS repository is found, `etckeeper init` is **never** executed, preserving all past commit history, remotes, branches, and custom hooks.
2. **Pre-Deployment Staging**: If an initialized repository is detected, `deploy.sh` calls `etckeeper pre-install` prior to writing any files, ensuring that any uncommitted local system modifications are staged.
3. **Safe First-Time Initialization**: If `etckeeper` was newly installed or never initialized, the script initializes the repository and creates an initial baseline commit before applying pipeline changes.
4. **Post-Deployment Audit Commit**: Once deployment completes successfully, `etckeeper post-install` commits the exact file additions and permission changes made by `deploy.sh`.

---

### 3. Idempotent Configuration Merging & Default Reference Annotations

To keep production nodes synchronized with upstream configuration template improvements without clobbering host-specific values:
- **Site-Specific Group Staging (`site-conf/<system-group-name>/`)**: Host and group configurations are staged locally in `site-conf/<group>/99-local.conf` and excluded from version control via `.gitignore`.
- **Automated Configuration Generator (`generate-topic.sh`)**: Generates pre-populated site configurations containing two separate, independent cryptographic items: a high-entropy NTFY topic name (for public endpoints) and an isolated 256-bit `FLEET_SECRET` (for private HMAC-SHA256 payload signing).
- **Group-Targeted Deployments (`deploy.sh <system-group-name>`)**: Extracts site configuration from `site-conf/<group>/` and merges it into the operational `/etc/conditional-reboot.conf.d/99-local.conf`.
- **Reference Default Commenting**: When a setting exists in the template (`99-local.conf.example`), `deploy.sh` ensures that exactly one `# Default: <template_setting>` line is placed directly above the node's local active assignment, separated by clean blank-line spacing.
- **Upstream Default Sync**: If an upstream default changes in a future release, subsequent deployments update the `# Default:` comment to reflect the new reference value while strictly leaving the host's custom setting below it untouched.
- **New & Optional Settings**: Any newly introduced parameters (including commented optional parameters like `NTFY_CMD_TOPIC` or `NTFY_VALID_USER`) are automatically appended with their accompanying documentation blocks.
- **Pre-Modification Backups**: Creates timestamped backups (`.YYYYMMDD-HHMMSS.bak`, retaining up to 3) before making any modifications.
