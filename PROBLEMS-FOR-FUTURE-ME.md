# Problems for Future Me

This file tracks deferred technical debt, transition migrations, and future cleanups for `updates-notify`.

---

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
