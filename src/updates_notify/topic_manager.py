"""Topic and secret lifecycle manager (replaces generate-topic.sh)."""

from __future__ import annotations

import datetime
import os
import re
import secrets
import shutil
import time
from pathlib import Path

from updates_notify.crypto import NonceStore
from updates_notify.storage import atomic_write

ID_PATTERN = re.compile(r"^[a-zA-Z0-9._-]+$")
NTFY_USER_PATTERN = re.compile(r"^[-_.+@a-zA-Z0-9]+$")


def validate_identifier(val: str, field_name: str) -> None:
    if not val:
        raise ValueError(f"{field_name} cannot be empty.")
    if not ID_PATTERN.match(val):
        raise ValueError(
            f"Invalid {field_name} '{val}'. Use only letters, numbers, dots, hyphens, and underscores."
        )


def validate_username(user: str) -> None:
    if not user:
        raise ValueError("NTFY username cannot be empty.")
    if not NTFY_USER_PATTERN.match(user):
        raise ValueError(
            f"Invalid NTFY username '{user}'. Use only letters, numbers, dots, hyphens, underscores, pluses, and @."
        )


def validate_group_name(group: str) -> None:
    validate_identifier(group, "System group name")
    if len(group) > 39:
        raise ValueError(
            f"System group name '{group}' is too long ({len(group)} chars). "
            f"Maximum allowed is 39 characters so NTFY topics do not exceed 64 chars."
        )


def create_backup(target_path: Path) -> Path:
    """Create timestamped .bak backup with 0600 permissions."""
    timestamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_path = target_path.with_name(f"{target_path.name}.{timestamp}.bak")
    shutil.copy2(target_path, backup_path)
    try:
        os.chmod(backup_path, 0o600)
    except OSError:
        pass
    return backup_path


def set_config_variable(content: str, key: str, value: str) -> str:
    """Update or append a KEY=\"VALUE\" line in configuration text.

    The replacement is applied via a lambda so the value is treated literally:
    re.sub would otherwise interpret backslash escapes (\\1, \\g<...>) in it.
    """
    if not isinstance(value, str):
        raise TypeError("Config value must be a string")
    if any(char in value for char in ('"', "\\", "\n", "\r")):
        raise ValueError(
            "Config value cannot contain double quotes, backslashes, or newlines"
        )

    pattern = re.compile(rf"^[ \t]*#?[ \t]*{re.escape(key)}=.*$", re.MULTILINE)
    replacement = f'{key}="{value}"'
    if pattern.search(content):
        return pattern.sub(lambda _m: replacement, content, count=1)
    else:
        newline = "" if content.endswith("\n") or not content else "\n"
        return f"{content}{newline}{replacement}\n"


def remove_config_variable(content: str, key: str) -> str:
    """Remove a KEY=... line from configuration text."""
    pattern = re.compile(rf"^[ \t]*#?[ \t]*{re.escape(key)}=.*$(\r?\n)?", re.MULTILINE)
    return pattern.sub("", content)


def extract_config_variable(content: str, key: str) -> str | None:
    """Extract string value of KEY=... if present."""
    match = re.search(
        rf"^[ \t]*{re.escape(key)}=[\"']?(.*?)[\"']?[ \t]*$", content, re.MULTILINE
    )
    return match.group(1) if match else None


def get_default_config_path(group: str) -> Path:
    """Resolve canonical external XDG configuration destination (~/.config/updates-notify/site-conf/<group>/99-local.conf)."""
    xdg_raw = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg_raw).expanduser().resolve() if xdg_raw else Path.home() / ".config"
    config_root = base / "updates-notify"
    try:
        config_root.mkdir(parents=True, exist_ok=True)
        os.chmod(config_root, 0o700)
    except OSError:
        pass
    site_dir = config_root / "site-conf" / group
    try:
        site_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(site_dir, 0o755)
    except OSError:
        pass
    return site_dir / "99-local.conf"


def generate_new_config_text(
    group: str,
    user: str,
    hex_prefix: str,
    group_secret: str,
    created_ts: int,
) -> str:
    alerts_topic = f"{hex_prefix}-{group}-alerts"
    reboot_topic = f"{hex_prefix}-{group}-reboot"
    control_topic = f"{hex_prefix}-{group}-control"

    return f"""# Configuration Schema Version: 1.0
SCHEMA_VERSION="1.0"

# Host Telemetry & Notification Overrides
# Deploy to /etc/conditional-reboot.conf.d/99-local.conf (chmod 600, root:root)

# NTFY Fleet Topics (3-Channel Architecture: <16_HEX_PREFIX>-<SYSTEM_GROUP>-<SUBTOPIC>)
# Max topic length: 64 characters (alphanumeric, dashes, underscores)
# NTFY_ALERTS_TOPIC:  Urgent failures (systemd crashes, update failures). ALSO target for Healthchecks.io watchdog!
# NTFY_REBOOT_TOPIC:  Reboot notifications (scheduled, deferred, and boot success confirmation)
# NTFY_CONTROL_TOPIC: Outstanding updates, remote action buttons, and command listener
NTFY_ALERTS_TOPIC="{alerts_topic}"
NTFY_REBOOT_TOPIC="{reboot_topic}"
NTFY_CONTROL_TOPIC="{control_topic}"

# Legacy fallback (used only if 3-topic channels above are unset)
# NTFY_TOPIC="{control_topic}"

NTFY_TOKEN="your-token-here"

# Healthchecks.io Ping URL (Note: In Healthchecks.io dashboard, configure NTFY integration pointing to NTFY_ALERTS_TOPIC)
HC_PING_URL="https://hc-ping.com/your-uuid-here"

# Optional: Dedicated NTFY command topic for remote action button triggers (defaults to NTFY_CONTROL_TOPIC)
# NTFY_CMD_TOPIC="{control_topic}"

# Required: Restrict remote action triggers to a verified publisher username (NTFY JSON stream ACL)
NTFY_VALID_USER="{user}"

# Cryptographic secret for HMAC-SHA256 signing of remote action buttons
GROUP_SECRET="{group_secret}"
GROUP_SECRET_CREATED_DATE="{created_ts}"
# GROUP_SECRET_PREVIOUS=""

# Maintenance Constraints & Safety Locks
MAINTENANCE_WINDOW_START="02:00"
MAINTENANCE_WINDOW_END="05:00"
REBOOT_DELAY_MINUTES="5"
BLOCKED_PROCESSES=("apt" "apt-get" "dpkg" "unattended-upgrade" "dnf" "yum" "rpm" "check-updates" "backup_job" "db_migration" "rsync")
"""


def generate_or_update_topic(
    group: str,
    user: str,
    output_path: str | Path | None = None,
    repo_dir: Path | None = None,
) -> Path:
    """Generate or update site configuration strictly preserving existing secrets and topics."""
    validate_group_name(group)
    validate_username(user)

    if output_path is not None:
        target = Path(output_path)
    elif repo_dir is not None:
        target = repo_dir / "site-conf" / group / "99-local.conf"
    else:
        target = get_default_config_path(group)

    target = target.resolve()

    if not target.is_file():
        hex_prefix = secrets.token_hex(8)
        group_secret = secrets.token_hex(32)
        created_ts = int(time.time())
        content = generate_new_config_text(
            group, user, hex_prefix, group_secret, created_ts
        )
        atomic_write(target, content)
        print(f"==> Site configuration generated successfully: {target}")
        print(f"    Alerts Topic:  {hex_prefix}-{group}-alerts")
        print(f"    Reboot Topic:  {hex_prefix}-{group}-reboot")
        print(f"    Control Topic: {hex_prefix}-{group}-control")
        return target

    # File exists: update while strictly preserving existing values
    backup = create_backup(target)
    print(f"-> Created backup: {backup}")

    with open(target, "r", encoding="utf-8") as f:
        content = f.read()

    hex_prefix = secrets.token_hex(8)

    # 1. Topics
    if not extract_config_variable(content, "NTFY_ALERTS_TOPIC"):
        content = set_config_variable(
            content, "NTFY_ALERTS_TOPIC", f"{hex_prefix}-{group}-alerts"
        )
    if not extract_config_variable(content, "NTFY_REBOOT_TOPIC"):
        content = set_config_variable(
            content, "NTFY_REBOOT_TOPIC", f"{hex_prefix}-{group}-reboot"
        )
    if not extract_config_variable(content, "NTFY_CONTROL_TOPIC"):
        content = set_config_variable(
            content, "NTFY_CONTROL_TOPIC", f"{hex_prefix}-{group}-control"
        )

    # 2. Secret
    if not extract_config_variable(content, "GROUP_SECRET"):
        new_secret = secrets.token_hex(32)
        now_ts = int(time.time())
        content = set_config_variable(content, "GROUP_SECRET", new_secret)
        content = set_config_variable(content, "GROUP_SECRET_CREATED_DATE", str(now_ts))

    # 3. User
    if user != "your-ntfy-username":
        content = set_config_variable(content, "NTFY_VALID_USER", user)

    atomic_write(target, content)
    print(f"==> Configuration updated successfully: {target}")
    return target


def rotate_secret(
    group: str,
    config_file: str | Path | None = None,
    emergency: bool = False,
    repo_dir: Path | None = None,
    nonce_store: NonceStore | None = None,
) -> Path:
    """Rotate group secret (routine 24h grace or immediate emergency revocation)."""
    validate_group_name(group)

    if config_file is not None:
        target = Path(config_file).resolve()
    else:
        candidates = []
        if repo_dir is not None:
            candidates.append(repo_dir / "site-conf" / group / "99-local.conf")
        candidates.append(get_default_config_path(group))
        candidates.append(Path.cwd() / "site-conf" / group / "99-local.conf")
        candidates.append(Path("/etc/conditional-reboot.conf.d/99-local.conf"))

        found = None
        for candidate in candidates:
            if candidate.is_file():
                found = candidate.resolve()
                break

        if found is not None:
            target = found
        else:
            looked = ", ".join(str(c) for c in candidates)
            raise FileNotFoundError(
                f"Configuration file not found for group '{group}'. Looked in: {looked}"
            )

    backup = create_backup(target)
    print(f"-> Created backup: {backup}")

    with open(target, "r", encoding="utf-8") as f:
        content = f.read()

    old_secret = extract_config_variable(content, "GROUP_SECRET") or ""
    new_secret = secrets.token_hex(32)
    now_ts = int(time.time())

    if emergency:
        print(f"==> ⚠️  PERFORMING EMERGENCY SECRET ROTATION FOR '{group}'...")
        # Purge previous secret and compromised current secret
        content = remove_config_variable(content, "GROUP_SECRET_PREVIOUS")
        content = remove_config_variable(content, "GROUP_SECRET")
        content = set_config_variable(content, "GROUP_SECRET", new_secret)
        content = set_config_variable(content, "GROUP_SECRET_CREATED_DATE", str(now_ts))
        content = set_config_variable(content, "GROUP_SECRET_PREVIOUS", "")

        # Clear consumed nonces store
        if nonce_store is None:
            nonce_store = NonceStore()
        nonce_store.clear()
        print("   Cleared persistent replay nonces store.")
    else:
        print(
            f"==> Performing routine secret rotation for '{group}' (24h grace window)..."
        )
        if old_secret:
            content = set_config_variable(content, "GROUP_SECRET_PREVIOUS", old_secret)
        content = set_config_variable(content, "GROUP_SECRET", new_secret)
        content = set_config_variable(content, "GROUP_SECRET_CREATED_DATE", str(now_ts))

    atomic_write(target, content)
    print(f"    Config file:      {target}")
    if emergency:
        print("    Previous Secret:  PURGED & REVOKED (zero grace window)")
    return target


def set_config_key(config_path: str | Path, key: str, value: str) -> Path:
    """Set KEY=\"VALUE\" in a config file atomically, preserving 0600 perms.

    Used by deploy.sh to write secrets (tokens, URLs) without shell/sed
    metacharacter injection. Returns the path written.
    """
    validate_identifier(key, "Config key")
    target = Path(config_path)
    content = target.read_text(encoding="utf-8") if target.is_file() else ""
    new_content = set_config_variable(content, key, value)
    atomic_write(target, new_content)
    return target
