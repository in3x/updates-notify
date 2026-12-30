"""Hardened NTFY JSON event stream listener daemon with ACL and async worker."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import threading
import time
import urllib.error
import urllib.request
from typing import Any

from updates_notify.config import get_cmd_topic, get_config_string, load_config
from updates_notify.crypto import NonceStore, verify_payload
from updates_notify.telemetry import log_syslog

_upgrade_lock = threading.Lock()
UPGRADE_RUNNER_TIMEOUT_SECONDS = 4 * 60 * 60


def process_event(
    event_data: str | dict[str, Any],
    config: dict[str, Any],
    my_hostname: str | None = None,
    nonce_store: NonceStore | None = None,
    current_time: int | None = None,
) -> tuple[bool, str]:
    """Process and authenticate an incoming NTFY JSON stream event.

    Returns:
        (is_accepted, reason)
    """
    if isinstance(event_data, str):
        try:
            payload = json.loads(event_data)
        except (json.JSONDecodeError, ValueError, UnicodeDecodeError) as e:
            return False, f"JSON parse error: {e}"
    else:
        payload = event_data

    if not isinstance(payload, dict):
        return False, "Invalid event payload: expected a JSON object"

    # Ignore keepalive, open, or non-message events
    event_type = payload.get("event")
    if event_type != "message":
        return False, f"Ignored non-message event type: '{event_type}'"

    # 1. Publisher Access Control (ACL)
    # Upstream NTFY explicitly omits publisher identities from subscriber JSON streams
    # (User string `json:"-"`). However, if an authenticating reverse proxy or custom broker
    # forwards a 'username' attribute, verify that it matches expected_user.
    try:
        expected_user = get_config_string(config, "NTFY_VALID_USER")
    except (TypeError, ValueError) as e:
        return False, f"Invalid publisher ACL configuration: {e}"
    if expected_user and expected_user != "your-ntfy-username":
        sender_user = payload.get("username")
        if sender_user and sender_user != expected_user:
            return (
                False,
                f"SECURITY VIOLATION: Unauthorized publisher '{sender_user}' (expected '{expected_user}')",
            )

    msg = payload.get("message", "")
    if not isinstance(msg, str):
        return False, "Invalid message content: expected a string"
    if not msg:
        return False, "Empty message content"

    # 2. Cryptographic payload verification
    valid, reason = verify_payload(
        msg,
        config=config,
        my_hostname=my_hostname,
        nonce_store=nonce_store,
        current_time=current_time,
    )
    if not valid:
        return False, f"SECURITY VIOLATION: {reason}"

    return True, f"Verified message: {msg}"


def trigger_upgrade_runner(
    script_path: str = "/usr/local/bin/apply-all-updates.sh",
    timeout: float = UPGRADE_RUNNER_TIMEOUT_SECONDS,
) -> None:
    """Invoke the upgrade runner in a non-blocking background thread protected by a lock."""

    def _worker():
        if not _upgrade_lock.acquire(blocking=False):
            log_syslog(
                "remote-listener",
                "Upgrade execution already in progress. Ignoring duplicate trigger.",
            )
            return
        try:
            log_syslog(
                "remote-listener", f"Starting package upgrade runner: {script_path}"
            )
            proc = subprocess.Popen(
                [script_path],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                start_new_session=True,
            )
            try:
                out, _ = proc.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                except OSError:
                    proc.kill()
                proc.communicate()
                log_syslog(
                    "remote-listener",
                    f"ERROR: {script_path} exceeded {timeout}s; killed and reaped.",
                )
                return
            if proc.returncode != 0:
                summary = out[-300:].replace("\n", " ") if out else "no output"
                log_syslog(
                    "remote-listener",
                    f"ERROR: {script_path} failed (code {proc.returncode}): {summary}",
                )
            else:
                log_syslog(
                    "remote-listener",
                    f"Package upgrade runner {script_path} completed successfully.",
                )
        except (OSError, subprocess.SubprocessError) as e:
            log_syslog(
                "remote-listener",
                f"ERROR: Failed executing upgrade runner {script_path}: {e}",
            )
        finally:
            _upgrade_lock.release()

    t = threading.Thread(target=_worker, name="upgrade-worker", daemon=True)
    t.start()


def run_listener(
    config_path: str | None = None,
    enforce_perms: bool | None = None,
    runner_path: str | None = None,
    stop_event: threading.Event | None = None,
    max_events: int | None = None,
    stream_timeout: float = 60.0,
) -> None:
    """Run persistent NTFY JSON event stream listener daemon."""
    config = load_config(config_path, enforce_perms=enforce_perms)
    cmd_topic = get_cmd_topic(config)

    if not cmd_topic:
        log_syslog("remote-listener", "NTFY command topic is not configured. Exiting.")
        return

    server = str(config.get("NTFY_URL") or "https://ntfy.sh").rstrip("/")
    stream_url = f"{server}/{cmd_topic}/json"
    try:
        expected_user = get_config_string(config, "NTFY_VALID_USER")
        token = get_config_string(config, "NTFY_TOKEN")
    except (TypeError, ValueError) as e:
        log_syslog("remote-listener", f"Invalid listener configuration: {e}")
        return

    effective_runner = runner_path or str(
        config.get("APPLY_UPDATES_RUNNER") or "/usr/local/bin/apply-all-updates.sh"
    )

    log_syslog(
        "remote-listener",
        f"Starting hardened NTFY remote listener on topic '{cmd_topic}'...",
    )
    if expected_user == "your-ntfy-username":
        log_syslog(
            "remote-listener",
            "WARNING: NTFY_VALID_USER is the shipped placeholder; publisher ACL is "
            "DISABLED. HMAC verification remains required.",
        )
    elif expected_user:
        log_syslog(
            "remote-listener",
            f"Publisher ACL enabled for '{expected_user}' (when forwarded by broker); "
            "HMAC signature verification strictly required for all payloads.",
        )
    else:
        log_syslog(
            "remote-listener",
            "WARNING: NTFY_VALID_USER is unset; publisher ACL is DISABLED. "
            "HMAC verification remains required.",
        )
    if token == "your-token-here":
        log_syslog(
            "remote-listener",
            "WARNING: NTFY_TOKEN is the shipped placeholder; Authorization is disabled.",
        )

    nonce_path = config.get("NONCE_STORE_PATH")
    nonce_store = NonceStore(path=str(nonce_path)) if nonce_path else NonceStore()
    backoff_delay = 2
    events_count = 0

    while True:
        if stop_event and stop_event.is_set():
            break

        headers = {}
        if token and token != "your-token-here":
            headers["Authorization"] = f"Bearer {token}"

        req = urllib.request.Request(stream_url, headers=headers)
        log_syslog("remote-listener", f"Connecting to event stream: {stream_url}")

        try:
            with urllib.request.urlopen(req, timeout=stream_timeout) as response:
                log_syslog("remote-listener", "Connected to event stream successfully.")
                backoff_delay = 2

                for raw_line in response:
                    if stop_event and stop_event.is_set():
                        return

                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue

                    try:
                        accepted, reason = process_event(
                            line,
                            config=config,
                            nonce_store=nonce_store,
                        )
                    # Remote input must never terminate the listener; this
                    # broad boundary is intentional and logged per event.
                    except Exception as e:  # noqa: BLE001
                        log_syslog(
                            "remote-listener",
                            f"ERROR: Event processing failed ({type(e).__name__}: {e}); "
                            "continuing.",
                        )
                        continue

                    events_count += 1
                    if accepted:
                        log_syslog("remote-listener", f"ACCEPTED: {reason}")
                        if (
                            effective_runner
                            and effective_runner
                            != "/usr/local/bin/apply-all-updates.sh"
                        ):
                            trigger_upgrade_runner(script_path=effective_runner)
                        else:
                            trigger_upgrade_runner()
                    else:
                        if "SECURITY VIOLATION" in reason:
                            log_syslog("remote-listener", reason)

                    if max_events is not None and events_count >= max_events:
                        return

        except (TimeoutError, urllib.error.URLError, ConnectionResetError) as e:
            if stop_event and stop_event.is_set():
                break
            log_syslog(
                "remote-listener",
                f"Stream disconnected ({e}). Reconnecting in {backoff_delay}s...",
            )
        except OSError as e:
            if stop_event and stop_event.is_set():
                break
            log_syslog(
                "remote-listener",
                f"Unexpected listener exception ({e}). Reconnecting in {backoff_delay}s...",
            )

        if stop_event and stop_event.is_set():
            break

        time.sleep(backoff_delay)
        backoff_delay = min(backoff_delay * 2, 60)
