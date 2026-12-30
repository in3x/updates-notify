# Problems for Future Me

This file tracks deferred technical debt, transition migrations, and future cleanups for `updates-notify`.

---

- [x] Audit `tests/` for non-Python scripts/helpers using underscores: verified clean, all files are Python modules `test_*.py` and `README.md`.
- [x] Modernize `generate-topic.sh` and `topic_manager.py` to target external XDG configuration (`~/.config/updates-notify/site-conf/<group>/99-local.conf`) with `0755` directory and `0600` file modes. Deploy.sh updated with matching XDG and SUDO_USER resolution.
- [x] [2026-11-25] User Session Disambiguation & Intelligent Whitelisting: Implemented in `runners/conditional-reboot.sh` via `loginctl` session inspection and `IdleHint` detection (ignoring idle sessions in-window, with `who` fallback).

---

### [2026-11-25] Two-Tier Soft Block Bypassing & Phased Terminal Warning Broadcasts (Opt-Out Model)

- **The Dilemma & Decisions**:
  When updates require a reboot during the maintenance window (02:00–05:00), transient conditions (such as an idle SSH terminal left open overnight) historically deferred the restart.
  - *Hard Blocks*: Safety-critical conditions that must NEVER be bypassed (active package manager locks, database migrations, prior installation failure flags).
  - *Soft Blocks (Idle Sessions)*: Automatically waived inside the nightly window via `loginctl` `IdleHint=yes` detection without requiring human button taps.
  - *Anti-Pattern Decisions*: Rejected 5-minute mobile push countdowns and 24-hour TTLs on power-altering buttons (Anti-Patterns #9, #10, #11). If an override mechanism is built, it must use the **Opt-Out Model** (schedule reboot at window end with `[🛑 Defer 24h]` button) or ephemeral 15-minute grace windows.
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
