"""End-to-End integration tests for updates-notify against local NTFY test server."""

from __future__ import annotations

import io
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path

from updates_notify import cli, listener, telemetry
from updates_notify.config import load_config
from updates_notify.crypto import create_signed_payload

REPO_ROOT = Path(__file__).resolve().parent.parent


def find_ntfy_manager() -> Path | None:
    env_path = os.environ.get("NTFY_MANAGER_PATH")
    if env_path:
        p = Path(env_path).expanduser().resolve()
        if p.is_file() and os.access(p, os.X_OK):
            return p

    sibling = (REPO_ROOT.parent / "ntfy-config" / "admin" / "ntfy-manager.py").resolve()
    if sibling.is_file():
        return sibling

    home_project = (
        Path.home() / "Projects" / "ntfy-config" / "admin" / "ntfy-manager.py"
    ).resolve()
    if home_project.is_file():
        return home_project

    in_path = shutil.which("ntfy-manager.py") or shutil.which("ntfy-manager")
    if in_path:
        return Path(in_path)

    return None


class EndToEndNTFYTests(unittest.TestCase):
    """Full wire tests against an unprivileged, loopback NTFY daemon."""

    manager_bin: Path
    base_url: str
    port: int
    user: str
    token: str
    started_daemon: bool = False
    temp_dir: str
    conf_path: Path
    marker_path: Path
    runner_path: Path
    alerts_topic: str
    reboot_topic: str
    control_topic: str
    fleet_secret: str
    host: str
    config: dict

    @classmethod
    def setUpClass(cls) -> None:
        mgr = find_ntfy_manager()
        if not mgr:
            raise unittest.SkipTest(
                "ntfy-manager.py not found; clone ../ntfy-config to run end-to-end tests"
            )
        cls.manager_bin = mgr

        # Check if already running
        status_res = subprocess.run(
            [sys.executable, str(cls.manager_bin), "status", "--test"],
            capture_output=True,
            text=True,
            check=False,
        )
        if status_res.returncode != 0:
            cls.started_daemon = True
            setup_res = subprocess.run(
                [sys.executable, str(cls.manager_bin), "setup", "--test", "--json"],
                capture_output=True,
                text=True,
                check=False,
            )
            if setup_res.returncode != 0:
                raise unittest.SkipTest(
                    f"Could not setup/start test ntfy instance: {setup_res.stderr}"
                )
            try:
                data = json.loads(setup_res.stdout.strip())
            except json.JSONDecodeError as e:
                raise unittest.SkipTest(f"Failed to parse ntfy setup JSON: {e}") from e
        else:
            # Already running; get details via setup --test --json
            setup_res = subprocess.run(
                [sys.executable, str(cls.manager_bin), "setup", "--test", "--json"],
                capture_output=True,
                text=True,
                check=False,
            )
            try:
                data = json.loads(setup_res.stdout.strip())
            except json.JSONDecodeError as e:
                raise unittest.SkipTest(f"Failed to parse ntfy setup JSON: {e}") from e

        cls.base_url = data["base_url"]
        cls.port = int(data["port"])
        cls.user = data["user"]
        cls.token = data["token"]

        # Temporary test environment directory
        cls.temp_dir = tempfile.mkdtemp(prefix="un_e2e_")
        tmp = Path(cls.temp_dir)
        cls.marker_path = tmp / "runner_marker.txt"
        cls.runner_path = tmp / "test_runner.sh"
        cls.conf_path = tmp / "99-local.conf"
        nonces_path = tmp / "consumed_nonces.json"

        # Sentinel upgrade runner
        runner_content = f"""#!/bin/sh
echo "TRIGGERED at $(date +%s)" > "{cls.marker_path}"
exit 0
"""
        cls.runner_path.write_text(runner_content, encoding="utf-8")
        cls.runner_path.chmod(0o755)

        prefix = secrets.token_hex(8)
        cls.alerts_topic = f"{prefix}-e2e-alerts"
        cls.reboot_topic = f"{prefix}-e2e-reboot"
        cls.control_topic = f"{prefix}-e2e-control"
        cls.fleet_secret = secrets.token_hex(32)
        cls.host = socket.gethostname().split(".")[0]
        now = int(time.time())

        # Config file
        conf_content = f"""# E2E Test configuration
NTFY_URL="{cls.base_url}"
NTFY_TOKEN="{cls.token}"
NTFY_VALID_USER="your-ntfy-username"
NTFY_ALERTS_TOPIC="{cls.alerts_topic}"
NTFY_REBOOT_TOPIC="{cls.reboot_topic}"
NTFY_CONTROL_TOPIC="{cls.control_topic}"
NTFY_CMD_TOPIC="{cls.control_topic}"
FLEET_SECRET="{cls.fleet_secret}"
FLEET_SECRET_CREATED_DATE="{now}"
NONCE_STORE_PATH="{nonces_path}"
APPLY_UPDATES_RUNNER="{cls.runner_path}"
MAINTENANCE_WINDOW_START="00:00"
MAINTENANCE_WINDOW_END="23:59"
REBOOT_DELAY_MINUTES="0"
"""
        cls.conf_path.write_text(conf_content, encoding="utf-8")
        cls.conf_path.chmod(0o600)
        cls.config = load_config(str(cls.conf_path), enforce_perms=False)

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.temp_dir, ignore_errors=True)
        if cls.started_daemon:
            subprocess.run(
                [sys.executable, str(cls.manager_bin), "shutdown", "--test"],
                capture_output=True,
                check=False,
            )

    def _poll_events(self, topic: str) -> list[dict]:
        """Poll the NTFY server for accumulated messages on a topic."""
        url = f"{self.base_url}/{topic}/json?poll=1"
        req = urllib.request.Request(
            url,
            headers={
                "Authorization": f"Bearer {self.token}",
                "User-Agent": "updates-notify-e2e",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                content = resp.read().decode("utf-8")
        except (urllib.error.URLError, OSError, TimeoutError) as e:
            self.fail(f"Polling {url} failed: {e}")

        events = []
        for line in content.splitlines():
            line = line.strip()
            if line:
                try:
                    events.append(json.loads(line))
                except json.JSONDecodeError:
                    pass
        return events

    def test_01_alerts_telemetry_wire(self) -> None:
        """Alert notification is pushed to NTFY and received over the wire."""
        sent = telemetry.send_ntfy(
            channel="alerts",
            title="Disk Capacity Warning",
            message="Root partition / is at 94% usage.",
            priority="urgent",
            config=self.config,
        )
        self.assertTrue(sent, "send_ntfy failed for alerts channel")

        events = self._poll_events(self.alerts_topic)
        self.assertTrue(events, f"No events received on {self.alerts_topic}")
        last_event = events[-1]
        self.assertEqual(last_event.get("topic"), self.alerts_topic)
        self.assertEqual(last_event.get("message"), "Root partition / is at 94% usage.")
        self.assertIn("Disk Capacity Warning", last_event.get("title", ""))
        self.assertEqual(last_event.get("priority"), 5)

    def test_02_reboot_telemetry_wire(self) -> None:
        """Reboot notification is pushed to NTFY and received over the wire."""
        sent = telemetry.send_ntfy(
            channel="reboot",
            title="Reboot Scheduled",
            message="Kernel update requires reboot at 03:00.",
            priority="default",
            config=self.config,
        )
        self.assertTrue(sent, "send_ntfy failed for reboot channel")

        events = self._poll_events(self.reboot_topic)
        self.assertTrue(events, f"No events received on {self.reboot_topic}")
        last_event = events[-1]
        self.assertEqual(last_event.get("topic"), self.reboot_topic)
        self.assertIn("Kernel update requires reboot", last_event.get("message", ""))
        self.assertIn("Reboot Scheduled", last_event.get("title", ""))

    def test_03_action_button_wire(self) -> None:
        """Control notification includes signed action button in NTFY headers."""
        action = cli.build_apply_updates_action(self.config, include_token=False)
        self.assertIsNotNone(action)
        assert action is not None
        self.assertNotIn("Authorization", action)
        self.assertIn(f"{self.base_url}/{self.control_topic}", action)
        self.assertIn(f"body=apply_updates:{self.host}:", action)

        sent = telemetry.send_ntfy(
            channel="control",
            title="Outstanding Updates",
            message="4 security packages are pending.",
            actions=action,
            config=self.config,
        )
        self.assertTrue(sent, "send_ntfy failed for control channel")

        events = self._poll_events(self.control_topic)
        self.assertTrue(events, f"No events received on {self.control_topic}")
        last_event = events[-1]
        self.assertEqual(last_event.get("topic"), self.control_topic)
        actions = last_event.get("actions", [])
        self.assertTrue(actions, "Actions array was missing from NTFY message")
        first_act = actions[0]
        self.assertEqual(first_act.get("action"), "http")
        self.assertIn("Apply Updates", first_act.get("label", ""))
        self.assertIn(f"apply_updates:{self.host}:", first_act.get("body", ""))

    def test_04_listener_wire_execution(self) -> None:
        """Listener stream receives command over loopback HTTP and triggers runner."""
        stop_event = threading.Event()
        listener_thread = threading.Thread(
            target=listener.run_listener,
            kwargs={
                "config_path": str(self.conf_path),
                "enforce_perms": False,
                "stop_event": stop_event,
                "stream_timeout": 5.0,
            },
            daemon=True,
        )
        listener_thread.start()
        time.sleep(0.5)

        try:
            self.marker_path.unlink(missing_ok=True)

            # Generate valid signed payload
            payload = create_signed_payload(self.fleet_secret, self.host)

            # Publish command to control topic
            post_req = urllib.request.Request(
                f"{self.base_url}/{self.control_topic}",
                data=payload.encode("utf-8"),
                headers={
                    "Authorization": f"Bearer {self.token}",
                    "User-Agent": "updates-notify-e2e",
                },
                method="POST",
            )
            with urllib.request.urlopen(post_req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)

            # Wait up to 5 seconds for listener to receive and execute runner
            deadline = time.time() + 5.0
            while time.time() < deadline:
                if self.marker_path.is_file():
                    break
                time.sleep(0.1)

            self.assertTrue(
                self.marker_path.is_file(),
                "Sentinel runner marker was not created by listener",
            )
        finally:
            stop_event.set()
            listener_thread.join(timeout=2.0)

    def test_05_listener_rejects_replay_on_wire(self) -> None:
        """Replaying an identical signed payload with consumed nonce is rejected."""
        stop_event = threading.Event()
        listener_thread = threading.Thread(
            target=listener.run_listener,
            kwargs={
                "config_path": str(self.conf_path),
                "enforce_perms": False,
                "stop_event": stop_event,
                "stream_timeout": 5.0,
            },
            daemon=True,
        )
        listener_thread.start()
        time.sleep(0.5)

        try:
            # 1. First trigger
            self.marker_path.unlink(missing_ok=True)
            payload = create_signed_payload(self.fleet_secret, self.host)

            post_req = urllib.request.Request(
                f"{self.base_url}/{self.control_topic}",
                data=payload.encode("utf-8"),
                headers={"Authorization": f"Bearer {self.token}"},
                method="POST",
            )
            with urllib.request.urlopen(post_req, timeout=5):
                pass

            deadline = time.time() + 5.0
            while time.time() < deadline and not self.marker_path.is_file():
                time.sleep(0.1)
            self.assertTrue(self.marker_path.is_file(), "First execution failed")

            # 2. Reset marker and replay the exact same payload
            self.marker_path.unlink()

            replay_req = urllib.request.Request(
                f"{self.base_url}/{self.control_topic}",
                data=payload.encode("utf-8"),
                headers={"Authorization": f"Bearer {self.token}"},
                method="POST",
            )
            with urllib.request.urlopen(replay_req, timeout=5):
                pass

            # Give listener 1 second to receive and process
            time.sleep(1.0)
            self.assertFalse(
                self.marker_path.is_file(),
                "Replay payload was wrongly accepted and executed the runner!",
            )
        finally:
            stop_event.set()
            listener_thread.join(timeout=2.0)

    def test_06_listener_rejects_tampered_payload_on_wire(self) -> None:
        """Tampered payload signature is rejected over live event stream."""
        stop_event = threading.Event()
        listener_thread = threading.Thread(
            target=listener.run_listener,
            kwargs={
                "config_path": str(self.conf_path),
                "enforce_perms": False,
                "stop_event": stop_event,
                "stream_timeout": 5.0,
            },
            daemon=True,
        )
        listener_thread.start()
        time.sleep(0.5)

        try:
            self.marker_path.unlink(missing_ok=True)
            now = int(time.time())
            tampered = f"apply_updates:{self.host}:{now}:fake_seed:{'0' * 64}"

            post_req = urllib.request.Request(
                f"{self.base_url}/{self.control_topic}",
                data=tampered.encode("utf-8"),
                headers={"Authorization": f"Bearer {self.token}"},
                method="POST",
            )
            with urllib.request.urlopen(post_req, timeout=5):
                pass

            time.sleep(1.0)
            self.assertFalse(
                self.marker_path.is_file(),
                "Tampered payload was accepted and executed the runner!",
            )
        finally:
            stop_event.set()
            listener_thread.join(timeout=2.0)

    def test_07_cli_commands_wire(self) -> None:
        """CLI action-btn and notify subcommands interact properly with live wire."""
        # Test CLI action-btn
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli.main(["action-btn", "--config", str(self.conf_path)])
        self.assertEqual(code, 0)
        out = buf.getvalue().strip()
        self.assertIn("🚀 Apply Updates", out)
        self.assertIn(f"{self.base_url}/{self.control_topic}", out)

        # Test CLI notify
        code = cli.main(
            [
                "notify",
                "--channel",
                "alerts",
                "--title",
                "CLI Notification Test",
                "--message",
                "Dispatched via CLI subcommand",
                "--config",
                str(self.conf_path),
            ]
        )
        self.assertEqual(code, 0)

        events = self._poll_events(self.alerts_topic)
        self.assertTrue(events)
        found = any(
            "Dispatched via CLI subcommand" in e.get("message", "") for e in events
        )
        self.assertTrue(found, "CLI notification not found on NTFY topic")


if __name__ == "__main__":
    unittest.main()
