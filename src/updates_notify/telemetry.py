"""NTFY and Healthchecks.io telemetry dispatcher using urllib.request."""

from __future__ import annotations

import socket
import syslog
from typing import Any
import urllib.error
import urllib.request

from updates_notify.config import (
    get_alerts_topic,
    get_control_topic,
    get_reboot_topic,
)


def log_syslog(tag: str, msg: str) -> None:
    try:
        syslog.openlog(tag, syslog.LOG_PID, syslog.LOG_USER)
        syslog.syslog(syslog.LOG_INFO, msg)
    except (OSError, syslog.error):
        pass


def get_host_identifier() -> str:
    try:
        return socket.gethostname().split(".")[0]
    except (OSError, socket.error):
        return "host"


def send_ntfy(
    channel: str = "alerts",
    title: str = "System Alert",
    message: str = "No message body provided.",
    priority: str = "default",
    actions: str | None = None,
    config: dict[str, Any] | None = None,
) -> bool:
    """Send push notification via NTFY with in-memory Bearer token."""
    if config is None:
        from updates_notify.config import load_config

        config = load_config()

    ch = channel.lower()
    if ch == "alerts":
        topic = get_alerts_topic(config)
    elif ch == "reboot":
        topic = get_reboot_topic(config)
    elif ch == "control":
        topic = get_control_topic(config)
    else:
        topic = str(config.get("NTFY_TOPIC") or "")

    if not topic:
        return False

    server = str(config.get("NTFY_URL") or "https://ntfy.sh").rstrip("/")
    url = f"{server}/{topic}"

    host = get_host_identifier()
    host_tag = f"[{host}]"
    if host_tag not in title and f"[{socket.gethostname()}]" not in title:
        title = f"{host_tag} {title}"

    # Format message with real newlines
    formatted_message = message.replace("\\n", "\n")

    headers = {
        "Title": title,
        "Priority": priority,
    }

    token = str(config.get("NTFY_TOKEN") or "").strip()
    if token and token != "your-token-here":
        headers["Authorization"] = f"Bearer {token}"

    if actions:
        headers["Actions"] = actions

    data = formatted_message.encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")

    log_syslog(
        "ntfy-dispatch",
        f"[{channel}->{topic}] Priority='{priority}' Title='{title}'",
    )

    try:
        with urllib.request.urlopen(req, timeout=15):
            return True
    except urllib.error.URLError as e:
        log_syslog("ntfy-dispatch", f"ERROR: NTFY dispatch to {url} failed: {e}")
        return False
    except (OSError, TimeoutError) as e:
        log_syslog("ntfy-dispatch", f"ERROR: Unexpected dispatch exception: {e}")
        return False


def ping_hc(
    status: str | None = None,
    config: dict[str, Any] | None = None,
) -> bool:
    """Ping Healthchecks.io monitoring URL with optional status."""
    if config is None:
        from updates_notify.config import load_config

        config = load_config()

    hc_url = str(config.get("HC_PING_URL") or "").strip()
    if not hc_url or hc_url.endswith("your-uuid-here"):
        return False

    target_url = hc_url.rstrip("/")
    if status:
        target_url = f"{target_url}/{status.lstrip('/')}"

    log_syslog(
        "hc-dispatch",
        f"Status='{status or 'success'}' URL='{target_url}'",
    )

    req = urllib.request.Request(target_url, headers={"User-Agent": "updates-notify/2.0"})
    try:
        with urllib.request.urlopen(req, timeout=10):
            return True
    except urllib.error.URLError as e:
        log_syslog("hc-dispatch", f"ERROR: Healthchecks ping failed: {e}")
        return False
    except (OSError, TimeoutError) as e:
        log_syslog("hc-dispatch", f"ERROR: Healthchecks unexpected exception: {e}")
        return False
