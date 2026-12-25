"""Safe inert configuration loader for updates-notify."""

from __future__ import annotations

import os
import re
import shlex
import stat
from pathlib import Path
from typing import Any

DEFAULT_CONF_PATH = Path("/etc/conditional-reboot.conf.d/99-local.conf")

DEFAULT_CONFIG: dict[str, Any] = {
    "NTFY_URL": "https://ntfy.sh",
    "NTFY_TOPIC": "",
    "NTFY_ALERTS_TOPIC": "",
    "NTFY_REBOOT_TOPIC": "",
    "NTFY_CONTROL_TOPIC": "",
    "NTFY_CMD_TOPIC": "",
    "NTFY_TOKEN": "",
    "NTFY_VALID_USER": "",
    "HC_PING_URL": "",
    "FLEET_SECRET": "",
    "FLEET_SECRET_PREVIOUS": "",
    "FLEET_SECRET_CREATED_DATE": "0",
    "MAINTENANCE_WINDOW_START": "02:00",
    "MAINTENANCE_WINDOW_END": "05:00",
    "REBOOT_DELAY_MINUTES": "5",
    "BLOCKED_PROCESSES": [
        "apt",
        "apt-get",
        "dpkg",
        "unattended-upgrade",
        "dnf",
        "yum",
        "rpm",
        "check-updates",
        "backup_job",
        "db_migration",
        "rsync",
    ],
    "APPLY_UPDATES_RUNNER": "/usr/local/bin/apply-all-updates.sh",
    "NONCE_STORE_PATH": "",
}


class ConfigSecurityError(Exception):
    """Raised when configuration file permissions or ownership violate security requirements."""


def get_config_string(config: dict[str, Any], key: str) -> str:
    """Return a trimmed string setting, rejecting malformed container values."""
    value = config.get(key, "")
    if value is None:
        return ""
    if not isinstance(value, str):
        raise TypeError(f"{key} must be a string, got {type(value).__name__}")
    return value.strip()


def parse_inert_line(line: str) -> tuple[str, Any] | None:
    """Parse a single line as inert KEY=VALUE or KEY=( "a" "b" ) without shell execution."""
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return None

    match = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", stripped)
    if not match:
        return None

    key = match.group(1)
    val_part = match.group(2).strip()

    # Handle Bash array: ( "item1" "item2" )
    if val_part.startswith("(") and val_part.endswith(")"):
        inner = val_part[1:-1].strip()
        items = shlex.split(inner) if inner else []
        return key, items

    # Handle quoted or unquoted string value
    if (val_part.startswith('"') and val_part.endswith('"')) or (
        val_part.startswith("'") and val_part.endswith("'")
    ):
        val = val_part[1:-1]
    elif val_part.startswith('"'):
        # Check if there is an inline comment after closing quote
        end_idx = val_part.find('"', 1)
        if end_idx != -1:
            val = val_part[1:end_idx]
        else:
            val = val_part[1:]
    elif val_part.startswith("'"):
        end_idx = val_part.find("'", 1)
        if end_idx != -1:
            val = val_part[1:end_idx]
        else:
            val = val_part[1:]
    else:
        # Strip any unquoted trailing inline comment
        comment_idx = val_part.find("#")
        if comment_idx != -1:
            val = val_part[:comment_idx].strip()
        else:
            val = val_part

    return key, val


def load_config(
    conf_path: str | Path | None = None,
    enforce_perms: bool | None = None,
) -> dict[str, Any]:
    """Load and parse configuration without shell execution.

    Args:
        conf_path: Path to configuration file (defaults to DEFAULT_CONF_PATH).
        enforce_perms: If True, require ownership uid==0 and permissions 0600.
                       Defaults to True if running as root (geteuid() == 0).

    Returns:
        Dictionary containing configuration settings.
    """
    path = Path(conf_path) if conf_path is not None else DEFAULT_CONF_PATH
    if enforce_perms is None:
        enforce_perms = os.geteuid() == 0

    config = dict(DEFAULT_CONFIG)

    if not path.is_file():
        return config

    st = path.stat()
    if enforce_perms:
        if st.st_uid != 0:
            raise ConfigSecurityError(
                f"Config file '{path}' must be owned by root (uid=0), but is owned by uid={st.st_uid}"
            )
        mode = st.st_mode
        if (mode & 0o077) != 0:
            raise ConfigSecurityError(
                f"Config file '{path}' has unsafe permissions {oct(stat.S_IMODE(mode))} "
                f"(must be 0600 or stricter, no group/world access)"
            )

    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            parsed = parse_inert_line(line)
            if parsed:
                k, v = parsed
                config[k] = v

    return config


def get_alerts_topic(config: dict[str, Any]) -> str:
    return str(config.get("NTFY_ALERTS_TOPIC") or config.get("NTFY_TOPIC") or "")


def get_reboot_topic(config: dict[str, Any]) -> str:
    return str(config.get("NTFY_REBOOT_TOPIC") or config.get("NTFY_TOPIC") or "")


def get_control_topic(config: dict[str, Any]) -> str:
    return str(
        config.get("NTFY_CONTROL_TOPIC")
        or config.get("NTFY_CMD_TOPIC")
        or config.get("NTFY_TOPIC")
        or ""
    )


def get_cmd_topic(config: dict[str, Any]) -> str:
    return str(
        config.get("NTFY_CMD_TOPIC")
        or config.get("NTFY_CONTROL_TOPIC")
        or (f"{config['NTFY_TOPIC']}-cmd" if config.get("NTFY_TOPIC") else "")
    )


def _reboot_config_values(
    config: dict[str, Any],
) -> tuple[str, str, str, list[str]]:
    """Validate and normalize the settings consumed by conditional-reboot.sh."""
    start = get_config_string(config, "MAINTENANCE_WINDOW_START")
    end = get_config_string(config, "MAINTENANCE_WINDOW_END")
    for key, value in (
        ("MAINTENANCE_WINDOW_START", start),
        ("MAINTENANCE_WINDOW_END", end),
    ):
        if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value):
            raise ValueError(f"{key} must be a zero-padded HH:MM time, got {value!r}")
    if start == end:
        raise ValueError("Maintenance window start and end must be different")

    raw_delay = get_config_string(config, "REBOOT_DELAY_MINUTES")
    if not re.fullmatch(r"[0-9]+", raw_delay):
        raise ValueError("REBOOT_DELAY_MINUTES must be a non-negative integer")
    delay = str(int(raw_delay))

    blocked = config.get("BLOCKED_PROCESSES", DEFAULT_CONFIG["BLOCKED_PROCESSES"])
    if not isinstance(blocked, list) or any(
        not isinstance(item, str) for item in blocked
    ):
        raise ValueError("BLOCKED_PROCESSES must be an array of strings")
    for item in blocked:
        if not item or any(ord(char) < 32 or ord(char) == 127 for char in item):
            raise ValueError(
                "BLOCKED_PROCESSES entries must be non-empty printable strings"
            )

    return start, end, delay, blocked


def render_reboot_config_export(config: dict[str, Any]) -> str:
    """Render validated settings as inert, safely quoted Bash assignments."""
    start, end, delay, blocked = _reboot_config_values(config)
    blocked_export = " ".join(shlex.quote(item) for item in blocked)
    return (
        f"MAINTENANCE_WINDOW_START={shlex.quote(start)}\n"
        f"MAINTENANCE_WINDOW_END={shlex.quote(end)}\n"
        f"REBOOT_DELAY_MINUTES={shlex.quote(delay)}\n"
        f"BLOCKED_PROCESSES=({blocked_export})\n"
    )


def _time_to_minutes(value: str) -> int:
    hours, minutes = value.split(":")
    return int(hours) * 60 + int(minutes)


def render_reboot_timer(config: dict[str, Any], template: str) -> str:
    """Replace template calendars with 15-minute slots inside the configured window."""
    start, end, _delay, _blocked = _reboot_config_values(config)
    start_minutes = _time_to_minutes(start)
    end_minutes = _time_to_minutes(end)
    if end_minutes < start_minutes:
        end_minutes += 24 * 60

    current = ((start_minutes + 14) // 15) * 15
    slots: list[int] = []
    while current < end_minutes:
        slots.append(current % (24 * 60))
        current += 15
    if not slots:
        raise ValueError("Maintenance window contains no 15-minute timer slot")

    slots_by_hour: dict[int, list[int]] = {}
    for slot in slots:
        slots_by_hour.setdefault(slot // 60, []).append(slot % 60)
    calendars = [
        f"OnCalendar=*-*-* {hour:02d}:"
        + ",".join(f"{minute:02d}" for minute in minutes)
        + ":00"
        for hour, minutes in slots_by_hour.items()
    ]

    lines = template.splitlines()
    calendar_indexes = [
        index for index, line in enumerate(lines) if line.startswith("OnCalendar=")
    ]
    if not calendar_indexes:
        raise ValueError("Timer template must contain at least one OnCalendar= line")
    insert_at = calendar_indexes[0]
    lines = [line for line in lines if not line.startswith("OnCalendar=")]
    lines[insert_at:insert_at] = calendars
    ending = "\n" if template.endswith("\n") else ""
    return "\n".join(lines) + ending
