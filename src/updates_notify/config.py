"""Safe inert configuration loader for updates-notify."""

import os
import re
import shlex
import stat
from pathlib import Path
from typing import Any, Dict, Optional, Union

DEFAULT_CONF_PATH = Path("/etc/conditional-reboot.conf.d/99-local.conf")

DEFAULT_CONFIG: Dict[str, Any] = {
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
}


class ConfigSecurityError(Exception):
    """Raised when configuration file permissions or ownership violate security requirements."""


def parse_inert_line(line: str) -> Optional[tuple]:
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
    conf_path: Optional[Union[str, Path]] = None,
    enforce_perms: Optional[bool] = None,
) -> Dict[str, Any]:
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


def get_alerts_topic(config: Dict[str, Any]) -> str:
    return str(config.get("NTFY_ALERTS_TOPIC") or config.get("NTFY_TOPIC") or "")


def get_reboot_topic(config: Dict[str, Any]) -> str:
    return str(config.get("NTFY_REBOOT_TOPIC") or config.get("NTFY_TOPIC") or "")


def get_control_topic(config: Dict[str, Any]) -> str:
    return str(
        config.get("NTFY_CONTROL_TOPIC")
        or config.get("NTFY_CMD_TOPIC")
        or config.get("NTFY_TOPIC")
        or ""
    )


def get_cmd_topic(config: Dict[str, Any]) -> str:
    return str(
        config.get("NTFY_CMD_TOPIC")
        or config.get("NTFY_CONTROL_TOPIC")
        or (f"{config['NTFY_TOPIC']}-cmd" if config.get("NTFY_TOPIC") else "")
    )
