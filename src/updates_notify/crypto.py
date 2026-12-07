"""Cryptographic verification, single-pass HMAC-SHA256, and persistent replay protection."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import socket
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

DEFAULT_NONCE_FILE = Path("/var/lib/updates-notify/consumed_nonces.json")
MAX_TTL_SECONDS = 86400
FUTURE_DRIFT_TOLERANCE_SECONDS = 300


def compute_hmac(
    secret: str,
    host: str,
    timestamp: int | str,
    seed: str | None = None,
) -> str:
    """Compute single-pass HMAC-SHA256 digest strictly in memory."""
    if seed is not None:
        data = f"{host}:{timestamp}:{seed}".encode()
    else:
        data = f"{host}:{timestamp}".encode()
    return hmac.new(secret.encode("utf-8"), data, hashlib.sha256).hexdigest()


def compute_legacy_multi_round_hmac(
    secret: str,
    host: str,
    timestamp: int | str,
    seed: str,
    rounds: int = 16,
) -> str:
    """Compute legacy multi-round stretched HMAC for backwards compatibility."""
    data = f"{host}:{timestamp}:{seed}".encode()
    digest = hmac.new(secret.encode("utf-8"), data, hashlib.sha256).hexdigest()
    for r in range(2, rounds + 1):
        step_data = f"{digest}:{seed}:{r}".encode()
        digest = hmac.new(secret.encode("utf-8"), step_data, hashlib.sha256).hexdigest()
    return digest


def create_signed_payload(
    secret: str,
    host: str,
    timestamp: int | None = None,
    seed: str | None = None,
) -> str:
    """Generate a single-pass HMAC-SHA256 authenticated command payload."""
    if timestamp is None:
        timestamp = int(time.time())
    if seed is None:
        seed = secrets.token_hex(8)
    sig = compute_hmac(secret, host, timestamp, seed)
    return f"apply_updates:{host}:{timestamp}:{seed}:{sig}"


class NonceStore:
    """Persistent replay protection store backed by an atomic 0600 JSON file."""

    def __init__(self, path: str | Path | None = None) -> None:
        if path is not None:
            self.path = Path(path)
        else:
            env_override = os.environ.get("UPDATES_NOTIFY_NONCE_FILE")
            self.path = Path(env_override) if env_override else DEFAULT_NONCE_FILE
        self._lock = threading.Lock()

    def load(self) -> dict[str, int]:
        if not self.path.is_file():
            return {}
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return {str(k): int(v) for k, v in data.items()}
        except (OSError, json.JSONDecodeError, ValueError):
            pass
        return {}

    def is_consumed(self, nonce_key: str) -> bool:
        nonces = self.load()
        return nonce_key in nonces

    def consume(
        self,
        nonce_key: str,
        timestamp: int,
        max_age: int = MAX_TTL_SECONDS,
        current_time: int | None = None,
    ) -> bool:
        """Check if nonce has been consumed; if not, persist it and prune stale entries.

        Returns:
            True if nonce was fresh and successfully recorded, False if already consumed.
        """
        with self._lock:
            nonces = self.load()
            if nonce_key in nonces:
                return False

            now = int(time.time()) if current_time is None else current_time
            # Prune entries older than max_age
            pruned = {k: v for k, v in nonces.items() if (now - v) <= max_age}
            pruned[nonce_key] = timestamp

            self.save(pruned)
            return True

    def save(self, nonces: dict[str, int]) -> None:
        parent = self.path.parent
        try:
            parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass

        target_dir = parent if parent.is_dir() else None
        tmp_fd, tmp_path = tempfile.mkstemp(
            dir=target_dir, prefix="nonces_", suffix=".tmp"
        )
        try:
            os.fchmod(tmp_fd, 0o600)
            with os.fdopen(tmp_fd, "w", encoding="utf-8") as f:
                json.dump(nonces, f, indent=2)
            os.replace(tmp_path, self.path)
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
        except (OSError, json.JSONDecodeError):
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
            raise

    def clear(self) -> None:
        """Purge all recorded nonces (e.g. during emergency secret rotation)."""
        self.save({})


def _parse_canonical_timestamp(raw: str) -> int | None:
    """Parse a decimal Unix timestamp, rejecting non-canonical forms.

    int() accepts '+123', ' 123', '0123' etc., but the HMAC is computed over the
    literal string, so only the exact canonical decimal form may verify.
    """
    if not raw.isdigit() or str(int(raw)) != raw:
        return None
    return int(raw)


def verify_payload(
    payload: str,
    config: dict[str, Any],
    my_hostname: str | None = None,
    nonce_store: NonceStore | None = None,
    current_time: int | None = None,
) -> tuple[bool, str]:
    """Verify an incoming NTFY message payload against ACL, HMAC, TTL, and replay nonces.

    Returns:
        (is_valid, reason_str)
    """
    # 1. Unconditional FLEET_SECRET requirement & rejection of unsigned commands
    if (
        payload
        in (
            "apply_all_updates",
            "apply_updates",
        )
        or payload.startswith(("apply_updates:", "apply_updates_"))
        and payload.count(":") < 2
    ):
        return (
            False,
            "Unsigned payloads rejected: FLEET_SECRET is unconditionally required",
        )

    fleet_secret = config.get("FLEET_SECRET", "").strip()
    if not fleet_secret:
        return False, "FLEET_SECRET is required but not configured on this host"

    # 2. Host Target Matching
    if my_hostname is None:
        full_host = socket.gethostname()
        short_host = full_host.split(".")[0]
        allowed_hosts = {full_host.lower(), short_host.lower()}
    else:
        allowed_hosts = {my_hostname.lower(), my_hostname.split(".")[0].lower()}

    # Parse supported formats
    # 4-part: apply_updates:<host>:<ts>:<seed>:<sig>
    # 3-part: apply_updates:<host>:<ts>:<sig>
    parts = payload.strip().split(":")
    if len(parts) == 5 and parts[0] == "apply_updates":
        target_host = parts[1]
        cmd_ts = _parse_canonical_timestamp(parts[2])
        if cmd_ts is None:
            return False, "Malformed timestamp in command payload"
        seed = parts[3]
        cmd_sig = parts[4]
    elif len(parts) == 4 and parts[0] == "apply_updates":
        target_host = parts[1]
        cmd_ts = _parse_canonical_timestamp(parts[2])
        if cmd_ts is None:
            return False, "Malformed timestamp in command payload"
        seed = None
        cmd_sig = parts[3]
    else:
        return False, f"Unrecognized command payload format: '{payload}'"

    if target_host.lower() not in allowed_hosts:
        return (
            False,
            f"Target host mismatch: '{target_host}' does not match '{list(allowed_hosts)}'",
        )

    # 3. Expiration Check (Anti-Stale / Anti-Replay TTL)
    now = int(time.time()) if current_time is None else current_time
    age = now - cmd_ts
    if age > MAX_TTL_SECONDS:
        return False, f"Command payload expired (age: {age}s > {MAX_TTL_SECONDS}s)"
    if age < -FUTURE_DRIFT_TOLERANCE_SECONDS:
        return (
            False,
            f"Command payload timestamp is in the future (age: {age}s < -{FUTURE_DRIFT_TOLERANCE_SECONDS}s)",
        )

    # 4. Cryptographic HMAC Verification with 24h grace window for rotated secrets
    prev_secret = config.get("FLEET_SECRET_PREVIOUS", "").strip()
    try:
        created_date = int(config.get("FLEET_SECRET_CREATED_DATE") or 0)
    except (ValueError, TypeError):
        created_date = 0

    sig_valid = False

    # Check active FLEET_SECRET
    expected_sig = compute_hmac(fleet_secret, target_host, cmd_ts, seed)
    if hmac.compare_digest(cmd_sig.lower(), expected_sig.lower()):
        sig_valid = True
    elif seed is not None:
        # Check legacy multi-round stretch
        legacy_sig = compute_legacy_multi_round_hmac(
            fleet_secret, target_host, cmd_ts, seed
        )
        if hmac.compare_digest(cmd_sig.lower(), legacy_sig.lower()):
            sig_valid = True

    # Check previous secret within 24h grace window
    if not sig_valid and prev_secret and (now - created_date) <= MAX_TTL_SECONDS:
        expected_prev_sig = compute_hmac(prev_secret, target_host, cmd_ts, seed)
        if hmac.compare_digest(cmd_sig.lower(), expected_prev_sig.lower()):
            sig_valid = True
        elif seed is not None:
            legacy_prev_sig = compute_legacy_multi_round_hmac(
                prev_secret, target_host, cmd_ts, seed
            )
            if hmac.compare_digest(cmd_sig.lower(), legacy_prev_sig.lower()):
                sig_valid = True

    if not sig_valid:
        return False, "Invalid HMAC signature"

    # 5. Persistent Replay Nonce Verification
    if nonce_store is None:
        nonce_store = NonceStore()

    nonce_key = f"{seed}:{cmd_sig}" if seed is not None else f"{cmd_ts}:{cmd_sig}"
    if not nonce_store.consume(
        nonce_key, cmd_ts, max_age=MAX_TTL_SECONDS, current_time=now
    ):
        return False, f"Replay detected: nonce '{nonce_key}' already consumed"

    return True, "Valid payload"
