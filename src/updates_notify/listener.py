"""Hardened NTFY JSON event stream listener daemon with ACL and async worker."""

from __future__ import annotations

import json
import socket
import subprocess
import threading
import time
from typing import Any
import urllib.error
import urllib.request

from updates_notify.config import get_cmd_topic, load_config
from updates_notify.crypto import NonceStore, verify_payload
from updates_notify.telemetry import log_syslog

_upgrade_lock = threading.Lock()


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

    # Ignore keepalive, open, or non-message events
    event_type = payload.get("event")
    if event_type != "message":
        return False, f"Ignored non-message event type: '{event_type}'"

    # 1. Fail-Closed Publisher Access Control (ACL)
    expected_user = str(config.get("NTFY_VALID_USER") or "").strip()
    if expected_user and expected_user != "your-ntfy-username":
        sender_user = payload.get("username")
        if not sender_user or sender_user != expected_user:
            return (
                False,
                f"SECURITY VIOLATION: Unauthorized publisher '{sender_user}' (expected '{expected_user}')",
            )

    msg = payload.get("message", "")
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
) -> bool:
    """Invoke the upgrade runner in a non-blocking background thread protected by a lock."""
    if _upgrade_lock.locked():
        log_syslog(
            "remote-listener",
            "Upgrade execution already in progress. Ignoring duplicate trigger.",
        )
        return False

    def _worker():
        if not _upgrade_lock.acquire(blocking=False):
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
            )
            out, _ = proc.communicate()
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
    return True


def run_listener(
    config_path: str | None = None,
    enforce_perms: bool | None = None,
) -> None:
    """Run persistent NTFY JSON event stream listener daemon."""
    config = load_config(config_path, enforce_perms=enforce_perms)
    cmd_topic = get_cmd_topic(config)

    if not cmd_topic:
        log_syslog(
            "remote-listener", "NTFY command topic is not configured. Exiting."
        )
        return

    server = str(config.get("NTFY_URL") or "https://ntfy.sh").rstrip("/")
    stream_url = f"{server}/{cmd_topic}/json"
    expected_user = config.get("NTFY_VALID_USER")

    log_syslog(
        "remote-listener",
        f"Starting hardened NTFY remote listener on topic '{cmd_topic}'...",
    )
    if expected_user and expected_user != "your-ntfy-username":
        log_syslog(
            "remote-listener",
            f"Publisher ACL enabled. Enforcing sender username='{expected_user}'.",
        )

    nonce_store = NonceStore()
    backoff_delay = 2

    while True:
        headers = {}
        token = str(config.get("NTFY_TOKEN") or "").strip()
        if token and token != "your-token-here":
            headers["Authorization"] = f"Bearer {token}"

        req = urllib.request.Request(stream_url, headers=headers)
        log_syslog("remote-listener", f"Connecting to event stream: {stream_url}")

        try:
            with urllib.request.urlopen(req, timeout=60) as response:
                log_syslog("remote-listener", "Connected to event stream successfully.")
                backoff_delay = 2

                for raw_line in response:
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue

                    accepted, reason = process_event(
                        line,
                        config=config,
                        nonce_store=nonce_store,
                    )
                    if accepted:
                        log_syslog("remote-listener", f"ACCEPTED: {reason}")
                        trigger_upgrade_runner()
                    else:
                        if "SECURITY VIOLATION" in reason:
                            log_syslog("remote-listener", reason)

        except (urllib.error.URLError, socket.timeout, ConnectionResetError) as e:
            log_syslog(
                "remote-listener",
                f"Stream disconnected ({e}). Reconnecting in {backoff_delay}s...",
            )
        except (OSError, socket.error) as e:
            log_syslog(
                "remote-listener",
                f"Unexpected listener exception ({e}). Reconnecting in {backoff_delay}s...",
            )

        time.sleep(backoff_delay)
        backoff_delay = min(backoff_delay * 2, 60)
