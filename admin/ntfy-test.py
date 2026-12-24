#!/usr/bin/env python3
"""Local NTFY Test Server Management (Install, Setup, Shutdown, Status, Config Migration).

Manages an unprivileged, local NTFY test daemon in ~/.local for testing updates-notify.
Downloads official standalone releases (tar.gz) from binwiederhier/ntfy on GitHub,
verifies SHA256 checksums, and manages the daemon lifecycle on loopback.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, NoReturn

REPO = "binwiederhier/ntfy"
USER_AGENT = "updates-notify/ntfy-test-manager"

DEFAULT_PORT = 2586
TEST_USER = "eric@in3x.io"
TEST_PASSWORD = "test-password-123"

LOCAL_BIN_DIR = Path.home() / ".local" / "bin"
NTFY_BIN = LOCAL_BIN_DIR / "ntfy"
STATE_DIR = Path.home() / ".local" / "share" / "updates-notify" / "test-ntfy"
PID_FILE = STATE_DIR / "ntfy.pid"
LOG_FILE = STATE_DIR / "ntfy.log"
CONFIG_FILE = STATE_DIR / "server.yml"
UPSTREAM_CONFIG_FILE = STATE_DIR / "server.yml.upstream"
AUTH_FILE = STATE_DIR / "user.db"
CACHE_FILE = STATE_DIR / "cache.db"
TOKEN_FILE = STATE_DIR / "test-token.txt"


def log(msg: str) -> None:
    print(f"[+] {msg}")


def warn(msg: str) -> None:
    print(f"[!] Warning: {msg}", file=sys.stderr)


def error_exit(msg: str) -> NoReturn:
    print(f"[-] Error: {msg}", file=sys.stderr)
    sys.exit(1)


def detect_target_arch() -> str:
    machine = os.uname().machine
    if sys.platform == "linux" or os.uname().sysname == "Linux":
        if machine in ("x86_64", "amd64"):
            return "amd64"
        if machine in ("aarch64", "arm64"):
            return "arm64"
    error_exit(f"Unsupported platform/architecture: {os.uname().sysname} {machine}")


def fetch_release_metadata(tag: str | None = None) -> tuple[str, dict[str, Any]]:
    """Fetch release JSON from GitHub API."""
    if tag:
        url = f"https://api.github.com/repos/{REPO}/releases/tags/{tag}"
    else:
        url = f"https://api.github.com/repos/{REPO}/releases/latest"

    log(f"Checking GitHub for ntfy releases ({url})...")
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        resolved_tag = data.get("tag_name", "") or (tag or "")
        return resolved_tag, data
    except (urllib.error.URLError, json.JSONDecodeError, OSError) as e:
        error_exit(f"Could not retrieve release metadata from GitHub API: {e}")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def fetch_checksums(tag: str, release_data: dict[str, Any] | None) -> dict[str, str]:
    """Fetch official checksums.txt from release assets."""
    checksums_url = None
    if release_data:
        for asset in release_data.get("assets", []):
            if asset.get("name") == "checksums.txt":
                checksums_url = asset.get("browser_download_url")
                break

    if not checksums_url:
        checksums_url = (
            f"https://github.com/{REPO}/releases/download/{tag}/checksums.txt"
        )

    req = urllib.request.Request(checksums_url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            content = resp.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, OSError) as e:
        error_exit(f"Could not download checksums.txt from {checksums_url}: {e}")

    sums: dict[str, str] = {}
    for line in content.splitlines():
        parts = line.strip().split()
        if len(parts) >= 2:
            sums[parts[1].lstrip("*")] = parts[0].lower()
    return sums


def current_ntfy_version() -> str | None:
    if not NTFY_BIN.is_file() or not os.access(NTFY_BIN, os.X_OK):
        return None
    try:
        res = subprocess.run(
            [str(NTFY_BIN), "--version"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        # Typically "ntfy 2.39.0 (052c966)..."
        match = re.search(r"ntfy\s+(?:version\s+)?v?([0-9.]+)", res.stdout)
        if match:
            return match.group(1)
    except (OSError, subprocess.SubprocessError) as e:
        warn(f"Could not read version from {NTFY_BIN}: {e}")
    return None


def extract_top_level_yaml_keys(text: str) -> set[str]:
    """Extract top-level YAML keys (both active and commented example keys)."""
    keys: set[str] = set()
    for line in text.splitlines():
        line = line.strip()
        m = re.match(r"^(?:#\s*)?([a-z0-9_-]+):", line)
        if m:
            key = m.group(1)
            if not key.startswith("http") and not key.startswith("base"):
                keys.add(key)
    return keys


def migrate_config(active_path: Path, upstream_path: Path) -> None:
    """Compare upstream server.yml template with active test config, performing additive migration."""
    if not active_path.is_file() or not upstream_path.is_file():
        return

    active_text = active_path.read_text(encoding="utf-8")
    upstream_text = upstream_path.read_text(encoding="utf-8")

    active_keys = extract_top_level_yaml_keys(active_text)
    upstream_keys = extract_top_level_yaml_keys(upstream_text)

    # Check for deprecated / removed keys
    missing_upstream = active_keys - upstream_keys
    for k in sorted(missing_upstream):
        warn(
            f"Active config key '{k}' was not found in upstream ntfy template; it may be deprecated."
        )

    # Check for newly introduced keys
    new_in_upstream = upstream_keys - active_keys
    if new_in_upstream:
        log(
            f"Upstream introduced {len(new_in_upstream)} new configuration key(s) not in local config."
        )


def install_ntfy(version: str | None = None, force: bool = False) -> tuple[Path, str]:
    """Download, verify, and install standalone ntfy binary to ~/.local/bin/ntfy."""
    arch = detect_target_arch()
    tag, release_data = fetch_release_metadata(version)
    target_ver = tag.lstrip("v")

    cur_ver = current_ntfy_version()
    if not force and cur_ver is not None and cur_ver == target_ver:
        log(f"ntfy is already up to date ({cur_ver} at {NTFY_BIN}).")
        return NTFY_BIN, cur_ver

    filename = f"ntfy_{target_ver}_linux_{arch}.tar.gz"
    download_url = f"https://github.com/{REPO}/releases/download/{tag}/{filename}"

    checksums = fetch_checksums(tag, release_data)
    expected_sum = checksums.get(filename)
    if not expected_sum:
        error_exit(f"Checksum for {filename} not found in official checksums.txt")

    with tempfile.TemporaryDirectory() as work_dir:
        work = Path(work_dir)
        archive_path = work / filename

        log(f"Downloading {download_url}...")
        req = urllib.request.Request(download_url, headers={"User-Agent": USER_AGENT})
        try:
            with (
                urllib.request.urlopen(req, timeout=120) as resp,
                open(archive_path, "wb") as f,
            ):
                shutil.copyfileobj(resp, f)
        except (urllib.error.URLError, OSError) as e:
            error_exit(f"Failed to download {download_url}: {e}")

        actual_sum = sha256_file(archive_path)
        if actual_sum != expected_sum:
            error_exit(
                f"SHA256 mismatch for {filename}:\n  Expected: {expected_sum}\n  Got:      {actual_sum}"
            )
        log(f"SHA256 verified successfully: {actual_sum[:16]}...")

        # Extract binary and upstream server.yml
        log(f"Extracting archive to {LOCAL_BIN_DIR}...")
        LOCAL_BIN_DIR.mkdir(parents=True, exist_ok=True)
        STATE_DIR.mkdir(parents=True, exist_ok=True)

        staged_bin = LOCAL_BIN_DIR / f".ntfy.{os.getpid()}.tmp"
        extracted_binary = False

        with tarfile.open(archive_path, "r:gz") as tf:
            for member in tf.getmembers():
                if member.name.endswith("/ntfy"):
                    extracted = tf.extractfile(member)
                    if extracted:
                        with open(staged_bin, "wb") as out_f:
                            shutil.copyfileobj(extracted, out_f)
                        staged_bin.chmod(0o755)
                        extracted_binary = True
                elif member.name.endswith("server/server.yml"):
                    extracted_yml = tf.extractfile(member)
                    if extracted_yml:
                        with open(UPSTREAM_CONFIG_FILE, "wb") as yml_out:
                            shutil.copyfileobj(extracted_yml, yml_out)

        if not extracted_binary:
            staged_bin.unlink(missing_ok=True)
            error_exit("Archive did not contain 'ntfy' binary.")

        os.replace(staged_bin, NTFY_BIN)

    installed_ver = current_ntfy_version() or target_ver
    log(f"Installed ntfy {installed_ver} successfully at {NTFY_BIN}")

    if CONFIG_FILE.is_file() and UPSTREAM_CONFIG_FILE.is_file():
        migrate_config(CONFIG_FILE, UPSTREAM_CONFIG_FILE)

    return NTFY_BIN, installed_ver


def generate_test_config(port: int) -> None:
    """Generate default test configuration for local loopback testing."""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    content = f"""# Local ntfy test server configuration
base-url: http://127.0.0.1:{port}
listen-http: 127.0.0.1:{port}
cache-file: {CACHE_FILE}
auth-file: {AUTH_FILE}
auth-default-access: read-write
log-level: DEBUG
"""
    CONFIG_FILE.write_text(content, encoding="utf-8")
    CONFIG_FILE.chmod(0o600)
    log(f"Generated test configuration at {CONFIG_FILE} (port {port})")


def get_running_pid() -> int | None:
    if not PID_FILE.is_file():
        return None
    try:
        pid = int(PID_FILE.read_text(encoding="utf-8").strip())
        # Check if process is still alive
        os.kill(pid, 0)
        return pid
    except (ValueError, OSError):
        PID_FILE.unlink(missing_ok=True)
        return None


def wait_for_health(port: int, timeout_s: float = 10.0) -> bool:
    deadline = time.time() + timeout_s
    url = f"http://127.0.0.1:{port}/v1/health"
    while time.time() < deadline:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=1.0) as resp:
                if resp.status == 200:
                    return True
        except (urllib.error.URLError, OSError):
            time.sleep(0.2)
    return False


def setup_test_server(port: int = DEFAULT_PORT) -> int:
    """Ensure binary exists, generate configuration, start server, and provision test user."""
    if not NTFY_BIN.is_file():
        log("ntfy binary not found in ~/.local/bin/ntfy; installing latest...")
        install_ntfy()

    existing_pid = get_running_pid()
    if existing_pid:
        if wait_for_health(port, timeout_s=1.0):
            log(
                f"ntfy test server is already running (PID: {existing_pid}, port: {port})."
            )
            return 0
        else:
            log(f"Stale PID {existing_pid} found; stopping...")
            shutdown_test_server()

    generate_test_config(port)

    log(f"Starting ntfy server on 127.0.0.1:{port}...")
    with open(LOG_FILE, "a", encoding="utf-8") as log_fd:
        proc = subprocess.Popen(
            [str(NTFY_BIN), "serve", "--config", str(CONFIG_FILE)],
            stdout=log_fd,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )

    PID_FILE.write_text(str(proc.pid), encoding="utf-8")
    log(f"Spawned ntfy process (PID: {proc.pid}), waiting for readiness...")

    if not wait_for_health(port, timeout_s=10.0):
        error_exit(
            f"ntfy server failed to become ready within 10 seconds. Check logs at {LOG_FILE}"
        )

    log("ntfy server is ready and responding to health checks.")

    # Provision test user: eric@in3x.io
    log(f"Provisioning test user '{TEST_USER}'...")
    env = os.environ.copy()
    env["NTFY_PASSWORD"] = TEST_PASSWORD
    subprocess.run(
        [
            str(NTFY_BIN),
            "user",
            "add",
            "--role=admin",
            "--ignore-exists",
            TEST_USER,
        ],
        env=env,
        check=False,
        capture_output=True,
    )

    # Provision test token
    token_proc = subprocess.run(
        [str(NTFY_BIN), "token", "add", "--label=test-token", TEST_USER],
        capture_output=True,
        text=True,
        check=False,
    )
    token = ""
    for line in token_proc.stdout.splitlines():
        if line.startswith("tk_"):
            token = line.strip()
            break
    if token:
        TOKEN_FILE.write_text(token, encoding="utf-8")
        TOKEN_FILE.chmod(0o600)
        log(f"Created test access token: {token[:8]}... (stored in {TOKEN_FILE})")

    print("\n" + "=" * 60)
    print("NTFY Test Server Ready")
    print(f"  URL:      http://127.0.0.1:{port}")
    print(f"  PID:      {proc.pid}")
    print(f"  User:     {TEST_USER}")
    print(f"  Password: {TEST_PASSWORD}")
    if token:
        print(f"  Token:    {token}")
    print(f"  Config:   {CONFIG_FILE}")
    print(f"  Logs:     {LOG_FILE}")
    print("=" * 60 + "\n")
    return 0


def shutdown_test_server() -> int:
    """Stop the running local ntfy server cleanly."""
    pid = get_running_pid()
    if not pid:
        log("No running ntfy test server found.")
        PID_FILE.unlink(missing_ok=True)
        return 0

    log(f"Stopping ntfy test server (PID: {pid})...")
    try:
        os.kill(pid, signal.SIGTERM)
        for _ in range(50):
            time.sleep(0.1)
            try:
                os.kill(pid, 0)
            except OSError:
                break
        else:
            warn(f"Process {pid} did not exit cleanly; sending SIGKILL...")
            os.kill(pid, signal.SIGKILL)
    except OSError as e:
        warn(f"Process termination encountered: {e}")

    PID_FILE.unlink(missing_ok=True)
    log("ntfy test server stopped successfully.")
    return 0


def status_test_server(port: int = DEFAULT_PORT) -> int:
    """Check and print status of local test server."""
    pid = get_running_pid()
    ver = current_ntfy_version()
    healthy = wait_for_health(port, timeout_s=1.0) if pid else False

    print("NTFY Test Server Status:")
    print(f"  Binary:  {NTFY_BIN} ({'installed v' + ver if ver else 'NOT INSTALLED'})")
    print(
        f"  State:   {'RUNNING' if healthy else ('STALE/DEAD' if pid else 'STOPPED')}"
    )
    if pid:
        print(f"  PID:     {pid}")
        print(f"  URL:     http://127.0.0.1:{port}")
        print(f"  Health:  {'OK (200)' if healthy else 'UNRESPONSIVE'}")
        print(f"  Config:  {CONFIG_FILE}")
        print(f"  Logs:    {LOG_FILE}")
    return 0 if healthy else 1


def destroy_test_server(purge_config: bool = False) -> int:
    """Destroy installed binaries and runtime files.

    If purge_config is False (default):
        Removes the ntfy binary and all runtime databases/logs/tokens,
        but leaves the configuration file (server.yml) in ~/.local intact.
    If purge_config is True (--all / --purge):
        Completely removes everything, including configuration files.
    """
    shutdown_test_server()

    # 1. Remove binary from ~/.local/bin
    if NTFY_BIN.is_file() or NTFY_BIN.is_symlink():
        log(f"Removing binary: {NTFY_BIN}")
        NTFY_BIN.unlink(missing_ok=True)
    else:
        log(f"Binary {NTFY_BIN} not present.")

    # 2. Clean state directory in ~/.local/share
    if STATE_DIR.is_dir():
        if purge_config:
            log(f"Purging entire state and configuration directory: {STATE_DIR}")
            shutil.rmtree(STATE_DIR, ignore_errors=True)
            log(
                "Complete cleanup finished (all binaries, runtime data, and configs removed)."
            )
        else:
            log(
                f"Cleaning runtime data in {STATE_DIR} (preserving {CONFIG_FILE.name})..."
            )
            for item in STATE_DIR.iterdir():
                if item.name == CONFIG_FILE.name:
                    continue
                if item.is_dir():
                    shutil.rmtree(item, ignore_errors=True)
                else:
                    item.unlink(missing_ok=True)
            log(f"Runtime data removed. Configuration preserved at: {CONFIG_FILE}")
    else:
        log(f"State directory {STATE_DIR} not present.")

    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Local NTFY Test Server Manager (for updates-notify testing)"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # install
    cmd_install = sub.add_parser(
        "install", help="Download and install ntfy binary to ~/.local/bin"
    )
    cmd_install.add_argument(
        "-v", "--version", help="Specific tag/version (e.g. v2.39.0)"
    )
    cmd_install.add_argument(
        "-f", "--force", action="store_true", help="Force reinstall even if current"
    )

    # setup / start
    cmd_setup = sub.add_parser(
        "setup", aliases=["start"], help="Setup and start ntfy test daemon on loopback"
    )
    cmd_setup.add_argument(
        "-p",
        "--port",
        type=int,
        default=DEFAULT_PORT,
        help=f"Listen port (default: {DEFAULT_PORT})",
    )

    # shutdown / stop
    sub.add_parser(
        "shutdown", aliases=["stop"], help="Stop the running ntfy test daemon"
    )

    # status
    cmd_status = sub.add_parser("status", help="Show test daemon status")
    cmd_status.add_argument(
        "-p",
        "--port",
        type=int,
        default=DEFAULT_PORT,
        help=f"Listen port (default: {DEFAULT_PORT})",
    )

    # config
    sub.add_parser(
        "config",
        help="Compare local configuration with upstream template for additive migration",
    )

    # destroy / clean / cleanup
    cmd_destroy = sub.add_parser(
        "destroy",
        aliases=["clean", "cleanup"],
        help="Destroy installed binaries and runtime data (leaves config intact by default)",
    )
    cmd_destroy.add_argument(
        "--all",
        "--purge",
        dest="purge",
        action="store_true",
        help="Complete cleanup: remove config file (server.yml) as well",
    )

    args = parser.parse_args()

    if args.command == "install":
        install_ntfy(version=args.version, force=args.force)
        return 0
    elif args.command in ("setup", "start"):
        return setup_test_server(port=args.port)
    elif args.command in ("shutdown", "stop"):
        return shutdown_test_server()
    elif args.command in ("destroy", "clean", "cleanup"):
        return destroy_test_server(purge_config=args.purge)
    elif args.command == "status":
        return status_test_server(port=args.port)
    elif args.command == "config":
        if not UPSTREAM_CONFIG_FILE.is_file():
            install_ntfy(force=False)
        migrate_config(CONFIG_FILE, UPSTREAM_CONFIG_FILE)
        return 0

    return 0


if __name__ == "__main__":
    sys.exit(main())
