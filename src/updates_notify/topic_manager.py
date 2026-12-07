"""Topic and secret lifecycle manager (replaces generate-topic.sh)."""

from __future__ import annotations

import datetime
import os
import re
import secrets
import shutil
import tempfile
import time
from pathlib import Path

from updates_notify.crypto import NonceStore

ID_PATTERN = re.compile(r"^[a-zA-Z0-9._-]+$")


def validate_identifier(val: str, field_name: str) -> None:
    if not val:
        raise ValueError(f"{field_name} cannot be empty.")
    if not ID_PATTERN.match(val):
        raise ValueError(
            f"Invalid {field_name} '{val}'. Use only letters, numbers, dots, hyphens, and underscores."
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


def atomic_write(target_path: Path, content: str) -> None:
    """Write content to target path atomically via tempfile + os.replace() with 0600 permissions."""
    parent = target_path.parent
    parent.mkdir(parents=True, exist_ok=True)

    tmp_fd, tmp_path = tempfile.mkstemp(
        dir=parent, prefix=f"{target_path.name}_", suffix=".tmp"
    )
    try:
        os.fchmod(tmp_fd, 0o600)
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as f:
            f.write(content)
        os.replace(tmp_path, target_path)
        try:
            os.chmod(target_path, 0o600)
        except OSError:
            pass
    except (OSError, UnicodeEncodeError):
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise


def set_config_variable(content: str, key: str, value: str) -> str:
    """Update or append a KEY=\"VALUE\" line in configuration text.

    The replacement is applied via a lambda so the value is treated literally:
    re.sub would otherwise interpret backslash escapes (\\1, \\g<...>) in it.
    """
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
    match = re.search(rf"^[ \t]*{re.escape(key)}=[\"']?(.*?)[\"']?[ \t]*$", content, re.MULTILINE)
    return match.group(1) if match else None


def generate_new_config_text(
    group: str,
    user: str,
    hex_prefix: str,
    fleet_secret: str,
    created_ts: int,
) -> str:
    alerts_topic = f"{hex_prefix}-{group}-alerts"
    reboot_topic = f"{hex_prefix}-{group}-reboot"
    control_topic = f"{hex_prefix}-{group}-control"

    return f"""# Host Telemetry & Notification Overrides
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
FLEET_SECRET="{fleet_secret}"
FLEET_SECRET_CREATED_DATE="{created_ts}"
# FLEET_SECRET_PREVIOUS=""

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
    validate_identifier(user, "NTFY username")

    if output_path is not None:
        target = Path(output_path)
    else:
        base = repo_dir if repo_dir else Path.cwd()
        target = base / "site-conf" / group / "99-local.conf"

    target = target.resolve()

    if not target.is_file():
        hex_prefix = secrets.token_hex(8)
        fleet_secret = secrets.token_hex(32)
        created_ts = int(time.time())
        content = generate_new_config_text(
            group, user, hex_prefix, fleet_secret, created_ts
        )
        atomic_write(target, content)
        print(f"==> Site configuration generated successfully: {target}")
        print(f"    Alerts Topic:  {hex_prefix}-{group}-alerts")
        print(f"    Reboot Topic:  {hex_prefix}-{group}-reboot")
        print(f"    Control Topic: {hex_prefix}-{group}-control")
        print(f"    Fleet Secret:  {fleet_secret[:16]}... (256-bit)")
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
    if not extract_config_variable(content, "FLEET_SECRET"):
        new_secret = secrets.token_hex(32)
        now_ts = int(time.time())
        content = set_config_variable(content, "FLEET_SECRET", new_secret)
        content = set_config_variable(
            content, "FLEET_SECRET_CREATED_DATE", str(now_ts)
        )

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
    """Rotate fleet secret (routine 24h grace or immediate emergency revocation)."""
    validate_group_name(group)

    if config_file is not None:
        target = Path(config_file).resolve()
    else:
        base = repo_dir if repo_dir else Path.cwd()
        candidate = base / "site-conf" / group / "99-local.conf"
        if candidate.is_file():
            target = candidate.resolve()
        elif Path("/etc/conditional-reboot.conf.d/99-local.conf").is_file():
            target = Path("/etc/conditional-reboot.conf.d/99-local.conf").resolve()
        else:
            raise FileNotFoundError(
                f"Configuration file not found for group '{group}'. Looked in {candidate} and /etc/conditional-reboot.conf.d/99-local.conf"
            )

    backup = create_backup(target)
    print(f"-> Created backup: {backup}")

    with open(target, "r", encoding="utf-8") as f:
        content = f.read()

    old_secret = extract_config_variable(content, "FLEET_SECRET") or ""
    new_secret = secrets.token_hex(32)
    now_ts = int(time.time())

    if emergency:
        print(f"==> ⚠️  PERFORMING EMERGENCY SECRET ROTATION FOR '{group}'...")
        # Purge previous secret and compromised current secret
        content = remove_config_variable(content, "FLEET_SECRET_PREVIOUS")
        content = remove_config_variable(content, "FLEET_SECRET")
        content = set_config_variable(content, "FLEET_SECRET", new_secret)
        content = set_config_variable(
            content, "FLEET_SECRET_CREATED_DATE", str(now_ts)
        )
        content = set_config_variable(content, "FLEET_SECRET_PREVIOUS", "")

        # Clear consumed nonces store
        if nonce_store is None:
            nonce_store = NonceStore()
        nonce_store.clear()
        print("   Cleared persistent replay nonces store.")
    else:
        print(f"==> Performing routine secret rotation for '{group}' (24h grace window)...")
        if old_secret:
            content = set_config_variable(
                content, "FLEET_SECRET_PREVIOUS", old_secret
            )
        content = set_config_variable(content, "FLEET_SECRET", new_secret)
        content = set_config_variable(
            content, "FLEET_SECRET_CREATED_DATE", str(now_ts)
        )

    atomic_write(target, content)
    print(f"    Config file:      {target}")
    print(f"    New Fleet Secret: {new_secret[:16]}... (256-bit)")
    if emergency:
        print("    Previous Secret:  PURGED & REVOKED (zero grace window)")
    else:
        print(f"    Previous Secret:  {old_secret[:16]}... (valid for next 24 hours)")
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
