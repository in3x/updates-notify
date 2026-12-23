# Audit Findings — updates-notify

- **Scope group:** `cli-and-imports` (CLI entrypoint, module imports/wiring, runtime control flow on CLI paths)
- **Prompt applied:** `docs/AUDIT_PROMPT` (repo: `updates-notify`)
- **Mode:** read-only audit. No source files modified in this pass.

## Import & wiring check (negative result)

- `ruff check --select F401,F811,E722 src/` passes clean: no unused or missing imports.
- `urllib.error` is correctly imported in both `listener.py` and `telemetry.py` (explicitly called out by the prompt).
- No circular import: `updates_notify/__init__.py` defines only `__version__`; `cli.py`'s `from updates_notify import __version__` is safe.
- `python3 -m updates_notify.cli` entrypoint used by `deploy.sh:68` is valid (`__main__` guard present).

## Prioritized findings table

| Severity | File:Line | Category | Root Cause | Concrete Fix |
|---|---|---|---|---|
| Medium | `src/updates_notify/cli.py:125` | Secret leak in CLI status output | `handle_action_btn` prints the NTFY action string including `headers.Authorization=Bearer <NTFY_TOKEN>` to stdout. Runners capture this via command substitution (`runners/common-telemetry.sh:68`, `get_apply_updates_action`), so the bearer token can land in `set -x` traces, shell logs, or copy-paste. | Print the action without the `Authorization` header by default; add an opt-in `--include-token` flag for interactive use. Alternatively emit a redacted form (`Bearer ***`). |
| Medium | `src/updates_notify/telemetry.py:122` | Secret leak in logs (via `hc` CLI subcommand) | `ping_hc` syslogs the full `HC_PING_URL`, which embeds the Healthchecks.io UUID secret: `URL='{target_url}'`. Reachable via `updates-notify hc [status]`. | Log only scheme + host (e.g. `https://hc-ping.com/<redacted>/<status>`); never log the UUID path segment. |
| Low | `src/updates_notify/topic_manager.py:286,290` | Partial secret leak in CLI output | `rotate_secret` (reachable via `updates-notify topic --rotate-secret/--rotate-emergency`) prints the first 16 hex chars (64 bits) of the new and previous `FLEET_SECRET` to stdout, which is captured in deployment/automation logs. | Drop the secret prefix from stdout entirely, or print it only when stdout is a TTY (`sys.stdout.isatty()`). |
| Low | `src/updates_notify/cli.py:202` | Dead code / unreachable branch | Final `return 0` in `main()` is unreachable: argparse restricts `subcommand` to the defined choices (or `None`, handled earlier), and every defined subcommand branch returns. | Remove the trailing `return 0`, or replace with `parser.error(f"Unknown subcommand: {args.subcommand}")` as a defensive default. |
| Low | `src/updates_notify/cli.py:113` | Unguarded type assumption | `config.get("FLEET_SECRET", "").strip()` in `handle_action_btn` assumes a `str`. `parse_inert_line` can return a list for `KEY=( ... )` values, so a malformed `FLEET_SECRET=("x")` crashes `action-btn` with `AttributeError` instead of a clean error. | Use `str(config.get("FLEET_SECRET") or "").strip()` (same pattern already used for `NTFY_TOKEN`/`NTFY_URL` in the same function). |

## Safe jj change grouping

All findings belong to a single group:

- **`cli/imports`** — `cli.py` (token-in-output, dead `return 0`, unguarded `.strip()`), `telemetry.py` (hc URL redaction), `topic_manager.py` (secret-prefix print). One jj change; all are output/logging behavior changes with no protocol or on-disk format impact.

Out-of-scope observations for other groups (noted, not detailed here): `listener.py:97` `proc.communicate()` has no timeout (a hung runner holds `_upgrade_lock` forever → belongs to protocol/runtime group).

## Exact tests required before closing each item

1. **action-btn token leak** — unit test: config with `NTFY_TOKEN="secret-token-123"`, `NTFY_CMD_TOPIC` set; call `main(["action-btn"])` capturing stdout; assert `"secret-token-123" not in stdout` by default and `in stdout` with `--include-token`.
2. **hc URL redaction** — unit test: monkeypatch `updates_notify.telemetry.log_syslog` to capture messages; call `ping_hc("fail", config={"HC_PING_URL": "https://hc-ping.com/abc-uuid-123"})` with `urlopen` mocked; assert captured log contains `hc-ping.com` but not `abc-uuid-123`.
3. **rotate secret prefix** — unit test: capture stdout of `rotate_secret(...)` against a temp config; assert neither `new_secret[:16]` nor `old_secret[:16]` appears in output (non-TTY capture).
4. **dead return** — branch-coverage test invoking each subcommand (`listen`/`notify`/`hc`/`action-btn`/`topic`/`set` with mocked handlers) plus `main([])`; assert `main()` never falls through to the trailing return (or simply delete it and rely on existing tests passing).
5. **unguarded FLEET_SECRET** — unit test: config file containing `FLEET_SECRET=("x")`; call `handle_action_btn()`; assert it returns `0` (unsigned path) instead of raising `AttributeError`.

Regression fixture: existing `tests/test_security.py` suite must remain green after all fixes (especially `TestTopicManagerLifecycle` and `TestFailClosedACL`).
