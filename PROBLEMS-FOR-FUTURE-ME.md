# Problems for Future Me

This file tracks deferred technical debt, transition migrations, and future cleanups for `updates-notify`.

---

- [ ] Audit `tests/` for non-Python scripts/helpers using underscores (e.g., `*.sh`) and rename to hyphens (`-`), preserving underscores only on `test_*.py` modules per `AGENTS.md`.


### [2026-12-25] Modernize generate-topic.sh to Target XDG Configuration (~/.config/updates-notify)

- **Issue**: `generate-topic.sh` and `src/updates_notify/topic_manager.py` currently default their output target to the legacy repo-local directory:
  `site-conf/<group>/99-local.conf`
  This contradicts the zero-secret repository standard codified in `zed-standards/skills/site-conf-pattern/SKILL.md`, where concrete configurations and secrets must reside outside the repository under `~/.config/updates-notify/` (or `$XDG_CONFIG_HOME/updates-notify/`).
- **Context & Vision**:
  - Update `src/updates_notify/topic_manager.py` (lines ~159 and ~230) and `src/updates_notify/cli.py` (line ~158) so that when no explicit output file is passed, the default target resolves to:
    `$XDG_CONFIG_HOME/updates-notify/site-conf/<group>/99-local.conf`
    (falling back to `~/.config/updates-notify/site-conf/<group>/99-local.conf`).
  - Update `runners/generate-topic.sh` usage/help text and documentation references (`README.md`, `docs/ntfy-config-specification-runbook.md`).
  - Ensure the target XDG directory is created with mode `0755` and the generated `99-local.conf` file is written with mode `0600` (since it contains fleet HMAC secrets).
- **Why Deferred**: Core focus is currently on central platform tooling and host bootstrap in `zed-standards`. Existing local test instances already ignore `site-conf/` in `.gitignore`.
- **Trigger for Future Me**: When starting the next sprint or feature loop on `updates-notify`.

---

### COPY-PASTE PROMPT FOR DUMB / LOW-POWERED CODING AGENT

Paste the following block into a fresh thread in the `updates-notify` workspace:

```text
You are a precision coding agent. Update updates-notify so that generate-topic outputs to the external XDG configuration directory instead of the legacy in-repo site-conf/ directory:

1. In `src/updates_notify/topic_manager.py`:
   - Replace repo-local `base / "site-conf" / group / "99-local.conf"` defaults in `generate_topics()` and `rotate_secret()` with:
     ```python
     def get_default_config_path(group: str) -> Path:
         xdg_raw = os.environ.get("XDG_CONFIG_HOME", "").strip()
         base = Path(xdg_raw).expanduser().resolve() if xdg_raw else Path.home() / ".config"
         return base / "updates-notify" / "site-conf" / group / "99-local.conf"
     ```
   - Ensure the parent directory is created with `0755` permissions and the file is written with `0600` permissions (because it contains HMAC fleet secrets).

2. In `src/updates_notify/cli.py`:
   - Update the help message for `--output` / `output` argument from `site-conf/<group>/99-local.conf` to `~/.config/updates-notify/site-conf/<group>/99-local.conf (or $XDG_CONFIG_HOME)`.

3. In `runners/generate-topic.sh`:
   - Update the `show_help()` text and default examples to reference `~/.config/updates-notify/site-conf/<group>/99-local.conf`.

4. In `runners/build-zipapp.sh`:
   - Rebuild the zipapp: `./runners/build-zipapp.sh`

5. Verification:
   - Run tests: `python3 -m unittest discover tests`
   - Run linter: `/home/eric/.local/bin/ruff check .` and `/home/eric/.local/bin/ruff format .`
   - Test CLI invocation: `python3 -m updates_notify.cli topic test-group test@example.com` and verify the file is written to `~/.config/updates-notify/site-conf/test-group/99-local.conf` with `0600` mode. Clean up the test file afterwards.
```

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
