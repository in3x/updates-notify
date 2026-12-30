# Problems for Future Me

This file tracks deferred technical debt, transition migrations, and future cleanups for `updates-notify`.

---

- [x] Audit `tests/` for non-Python scripts/helpers using underscores: verified clean, all files are Python modules `test_*.py` and `README.md`.
- [x] Modernize `generate-topic.sh` and `topic_manager.py` to target external XDG configuration (`~/.config/updates-notify/site-conf/<group>/99-local.conf`) with `0755` directory and `0600` file modes. Deploy.sh updated with matching XDG and SUDO_USER resolution.

---

### [2026-11-25] User Session Disambiguation & Intelligent Whitelisting (`logind` Session Classes)

- **The Dilemma**:
  When automated security updates require a reboot, the pipeline checks for active user sessions to avoid abruptly terminating interactive work. However, determining what constitutes a "real human sitting at an interactive prompt" versus a background service account is deceptively difficult.
- **Why Naive Approaches Fail**:
  1. *Parsing `/etc/passwd` and UID Ranges (`5000-6000`, `!fred`, `!123`)*:
     - Cross-distribution fragmentation: Ubuntu/Debian assign standard UIDs starting at `1000`; older EL started at `500`; enterprise LDAP/AD domains map UIDs into `1000000+`.
     - Daemon overlap: Service daemons (CI runners, containers) often receive UIDs $\ge 1000$ or have interactive shells.
     - Fragile negative logic: Building Bash parsers for range/negation expressions introduces high cognitive debt and edge-case bugs.
  2. *Parsing Raw `who` Output*:
     - `who` displays utmp/wtmp records without showing if a session is actively typing, idle for hours, or detached inside a terminal multiplexer (`tmux`/`screen`).
- **Proposed Architectural Solution**:
  Leverage `systemd-logind` session classes via `loginctl list-sessions --no-legend`:
  - `class=user` with a PTY (`pts/*` or `tty*`): A real human session connected via SSH or local console.
  - `class=background` without a TTY: Background processes, cron jobs, or user service units (`gitlab-runner`, `systemd --user`).
- **Current Data-Gathering Strategy**:
  `conditional-reboot.sh` logs active username, UID (`id -u <user>`), terminal device (`pts/*`), and remote origin IP to `/var/log/reboot-blocks.log`. Once sufficient empirical data across fleet nodes is collected, implement rule evaluation based on `loginctl`.

---

### [2026-11-25] Two-Tier Soft Block Bypassing & Phased Terminal Warning Broadcasts

- **The Dilemma**:
  When updates require a reboot during the maintenance window (02:00–05:00), transient conditions (such as an idle SSH terminal left open overnight or a delayed backup job) can defer the restart. An administrator needs a way to distinguish:
  1. *Hard Blocks*: Safety-critical conditions that must NEVER be bypassed (active package manager locks, database migrations, prior installation failure flags).
  2. *Auto-Waived Soft Blocks*: Conditions the automated nightly window is pre-approved to ignore (e.g. idle user sessions on non-critical workstations).
  3. *Manual-Only Soft Blocks*: Conditions the automated window will not bypass on its own, but an administrator can explicitly override via an action button on `NTFY_CONTROL_TOPIC`.
- **Planned Two-Tier Policy**:
  - `BLOCKED_PROCESSES=(...)`: Hard blocks. Strictly non-overridable.
  - `IGNORE_WINDOW_BLOCKS=("user_sessions")`: Auto-waived inside the nightly window with a 15-minute grace reboot.
  - `MANUAL_BYPASS_PERMITTED_BLOCKS=("outside_window" "user_sessions")`: Requires admin to tap `[⚠️ Bypass Soft Blocks & Reboot in 15m]` on the Control channel.
- **The 15-Minute Broadcast & Remote Cancellation Pattern**:
  When a soft block is bypassed:
  1. *Phased Terminal Warnings*: Broadcaster issues terminal `wall` messages to all logged-in users at **15m, 10m, 5m, 3m, and 1m**, giving active users time to save work.
  2. *Remote Cancellation*: A signed `[🛑 Cancel Reboot]` action button is published to `NTFY_CONTROL_TOPIC`, allowing remote abort (`shutdown -c`) without SSH.
