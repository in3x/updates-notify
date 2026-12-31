# updates-notify — Agent Context

One-paragraph orientation for an agent opening this repo cold. Read `README.md` for the full manual; this file is the map, not the manual.

## What this project is

A cloud-independent, Linux-only (Ubuntu 22.04+ / RHEL 9+, Python 3.9+ stdlib) automation
stack for unattended security patching and reboot orchestration, coordinated over a
self-hosted ntfy server. A workstation generates per-group configs and secrets; each
managed machine runs systemd timers/services that check for updates, notify via ntfy
(3 topics: `alerts`, `reboot`, `control`), accept HMAC-signed remote action buttons, and
conditionally reboot inside a maintenance window after safety checks.

## Two planes (important mental model)

- **Workstation / admin plane**: clone of this repo + `~/.config/updates-notify/site-conf/<group>/99-local.conf`.
  Only runs config/key tooling (`runners/generate-topic.sh`, `updates-notify topic ...`).
  Nothing daemonizes here. It can also be a managed machine — just deploy to it like any
  other host (`./deploy.sh <group> localhost`).
- **Managed machine / runtime plane**: runs the runners and listener under systemd.
  Deployed from the workstation with `./deploy.sh <group> [user@]target-host` (rsync +
  SSH + remote `sudo ./deploy.sh --yes <group>`). The target's on-disk
  `/etc/conditional-reboot.conf.d/99-local.conf` stays authoritative; the pushed site
  profile is only merged into it.

## Layout

- `deploy.sh` — the entry point. Local mode: `sudo ./deploy.sh [--yes] <group>`.
  Remote mode: `./deploy.sh <group> [user@]target-host`.
  Read-only remote config inspection: `./deploy.sh <group> --fetch-config|--diff-config [user@]target-host`
  (uses `sudo -n cat` / `sudo -S cat` over SSH; password via `SUDO_PASSWORD` or
  `SUDO_PASSWORD_FILE` — never commit passwords).
- `runners/` — Bash OS-execution layer installed to `/opt/updates-notify/bin/`:
  `check-updates.sh`, `apply-all-updates.sh`, `conditional-reboot.sh` (logind
  `IdleHint` idle detection, `who` fallback), `post-boot-notify.sh`,
  `remote-update-listener.sh`, `systemd-failure-notify.sh`, `pending-updates-digest.sh`,
  `generate-topic.sh`, `migrate-topics.sh`, `build-zipapp.sh`, telemetry helpers.
- `src/updates_notify/` — Python 3.9+ stdlib package, built into
  `/opt/updates-notify/libexec/updates-notify.pyz`, symlinked to `/usr/local/bin/updates-notify`.
  CLI subcommands: `listen`, `topic` (incl. `--rotate-secret` / `--rotate-emergency`),
  `send`, `ntfy-test` helpers live in `admin/` (`dependencies.sh`, `ntfy-test.py`).
- `units/` — systemd units/timers installed to `/etc/systemd/system/`:
  `check-updates.timer`, `conditional-reboot.timer`, `pending-updates-digest.timer`,
  `post-boot-notify.service`, `remote-update-listener.service`, `failure-notification@.service`.
- `conf/99-local.conf.example` — template for the per-machine config merged into
  `/etc/conditional-reboot.conf.d/99-local.conf`.
- `admin/` — workstation-side admin commands: `dependencies.sh` (prerequisite packages),
  `ntfy-test.py` (ntfy connectivity test).
- `apt/`, `dnf/` — distro-specific hooks. `tests/` — pytest suite (incl. `tests/security/`
  gated behind `RUN_SECURITY_TESTS=1`). `docs/` — `design.md`, `security.md`,
  `anti-patterns.md`, ntfy-config runbook.
- `site-conf/` — gitignored local profiles (never commit; real profiles live in
  `~/.config/updates-notify/site-conf/`). `PROBLEMS-FOR-FUTURE-ME.md` tracks deferred debt.

## Conventions & invariants (from zed-standards AGENTS.md, symlinked here)

- VCS is **jj**, never git, never over SSH: `jj --no-pager ...`. Ship =
  `jj describe -m "..."` → `jj new` → `jj bookmark set main -r @-` →
  `jj git push --remote origin --bookmark main`.
- Hyphens in all file/dir names except Python modules (`test_*.py`, `__init__.py`).
- Bash: `set -euo pipefail`, dynamic `REPO_DIR`, `bash -n` to validate.
  Python: `/home/eric/.local/bin/ruff check` + `format` must pass.
- Secrets/profiles live outside the repo (XDG `~/.config/updates-notify/site-conf/`,
  `0600` files). Zero-secret repo standard — never write tokens/passwords/IPs into files.
  Docs use `<symbolic-placeholders>` like `<target-host>`.
- Remote testing: target host from `jj git remote list` `target` row or `target-switch --current`;
  run tests over `ssh "$TARGET_HOST" ...`; make all edits locally in WSL, never on the remote.
- Never mutate config files with `sed` interpolation of raw user input — use the
  literal-writing merge helpers already in `deploy.sh` (`merge_config_settings` preserves
  live secrets over placeholders).
- Skills in `.agents/skills/` (symlink to zed-standards) apply: site-conf-pattern,
  script-conventions, python-script-conventions, jj-workflow, ruff-linting, repo-logs,
  defensive-testing (for `tests/security/`), vm-provisioner-pattern.

## Current state / open items

- `README.md` is the canonical quick-start-first manual with single-command copy blocks and deep-dive links into `docs/`.
- Remote deploy + `--fetch-config`/`--diff-config` in `deploy.sh` were live-verified
  against a test VM (services active, config merged, etckeeper committed).
- Known limitation logged in `PROBLEMS-FOR-FUTURE-ME.md` style: remote sudo may need a
  password on fresh targets — pass `SUDO_PASSWORD_FILE=/path/to/pw` (mode 0600, delete after).
