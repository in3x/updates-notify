"""Regression tests for CLI secret handling and telemetry redaction."""

from __future__ import annotations

import argparse
import contextlib
import io
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock, patch

SRC_DIR = Path(__file__).resolve().parent.parent / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from updates_notify import cli, telemetry, topic_manager
from updates_notify.crypto import NonceStore


class ActionDispatchTests(unittest.TestCase):
    def setUp(self):
        self.config = {
            "NTFY_URL": "https://ntfy.example",
            "NTFY_CMD_TOPIC": "control-topic",
            "NTFY_CONTROL_TOPIC": "control-topic",
            "NTFY_TOKEN": "secret-token-123",
            "FLEET_SECRET": "a" * 64,
        }

    def test_action_btn_redacts_by_default_and_requires_opt_in(self):
        with (
            patch.object(cli, "load_config", return_value=self.config),
            patch.object(cli, "get_host_identifier", return_value="host"),
        ):
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                result = cli.main(["action-btn"])
            self.assertEqual(result, 0)
            self.assertNotIn("secret-token-123", stdout.getvalue())
            self.assertNotIn("headers.Authorization", stdout.getvalue())

            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                result = cli.main(["action-btn", "--include-token"])
            self.assertEqual(result, 0)
            self.assertIn("secret-token-123", stdout.getvalue())

    def test_notify_builds_authenticated_action_without_stdout(self):
        send = MagicMock(return_value=True)
        stdout = io.StringIO()
        with (
            patch.object(cli, "load_config", return_value=self.config),
            patch.object(cli, "get_host_identifier", return_value="host"),
            patch.object(cli, "send_ntfy", send),
            contextlib.redirect_stdout(stdout),
        ):
            result = cli.main(
                [
                    "notify",
                    "--apply-action",
                    "--channel",
                    "control",
                    "--title",
                    "Updates",
                    "--message",
                    "Pending",
                ]
            )

        self.assertEqual(result, 0)
        self.assertEqual(stdout.getvalue(), "")
        action = send.call_args.kwargs["actions"]
        self.assertIn("headers.Authorization=Bearer secret-token-123", action)
        self.assertIn("body=apply_updates:host:", action)

    def test_action_btn_rejects_array_secret_cleanly(self):
        config = dict(self.config, FLEET_SECRET=["x"])
        stderr = io.StringIO()
        with (
            patch.object(cli, "load_config", return_value=config),
            patch.object(cli, "get_host_identifier", return_value="host"),
            contextlib.redirect_stderr(stderr),
        ):
            result = cli.main(["action-btn"])
        self.assertEqual(result, 1)
        self.assertIn("FLEET_SECRET must be a string", stderr.getvalue())

    def test_unknown_subcommand_uses_defensive_parser_error(self):
        parser = MagicMock()
        parser.parse_args.return_value = argparse.Namespace(subcommand="future")
        parser.error.side_effect = SystemExit(2)
        with (
            patch.object(cli, "build_parser", return_value=parser),
            self.assertRaises(SystemExit),
        ):
            cli.main([])
        parser.error.assert_called_once_with("Unknown subcommand: future")

    def test_generation_and_rotation_do_not_print_secret_prefixes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            conf = root / "site-conf" / "group" / "99-local.conf"
            nonce_store = NonceStore(root / "nonces.json")
            old_secret = "ab" * 32
            new_secret = "cd" * 32

            output = io.StringIO()
            with (
                patch.object(
                    topic_manager.secrets,
                    "token_hex",
                    side_effect=lambda size: "01" * size if size == 8 else "ab" * size,
                ),
                contextlib.redirect_stdout(output),
            ):
                topic_manager.generate_or_update_topic(
                    "group", "operator", output_path=conf
                )
            self.assertNotIn(old_secret[:16], output.getvalue())

            output = io.StringIO()
            with (
                patch.object(
                    topic_manager.secrets, "token_hex", return_value=new_secret
                ),
                contextlib.redirect_stdout(output),
            ):
                topic_manager.rotate_secret(
                    "group", config_file=conf, nonce_store=nonce_store
                )
            self.assertNotIn(old_secret[:16], output.getvalue())
            self.assertNotIn(new_secret[:16], output.getvalue())

            output = io.StringIO()
            with (
                patch.object(
                    topic_manager.secrets, "token_hex", return_value=new_secret
                ),
                contextlib.redirect_stdout(output),
            ):
                topic_manager.rotate_secret(
                    "group",
                    config_file=conf,
                    emergency=True,
                    nonce_store=nonce_store,
                )
            self.assertNotIn(new_secret[:16], output.getvalue())


class TelemetryTests(unittest.TestCase):
    def test_hc_uuid_is_redacted_on_success_and_error(self):
        url = "https://hc-ping.com/abc-uuid-123"
        for outcome in ("success", "error"):
            with self.subTest(outcome=outcome):
                logs = []
                if outcome == "success":
                    urlopen = MagicMock(return_value=MagicMock())
                else:
                    urlopen = MagicMock(
                        side_effect=urllib.error.URLError(f"failed: {url}")
                    )
                with (
                    patch.object(
                        telemetry,
                        "log_syslog",
                        side_effect=lambda tag, msg, logs=logs: logs.append(msg),
                    ),
                    patch.object(telemetry.urllib.request, "urlopen", urlopen),
                ):
                    result = telemetry.ping_hc("fail", config={"HC_PING_URL": url})

                self.assertEqual(result, outcome == "success")
                joined = "\n".join(logs)
                self.assertIn("https://hc-ping.com/<redacted>", joined)
                self.assertNotIn("abc-uuid-123", joined)
                if outcome == "success":
                    request = urlopen.call_args.args[0]
                    self.assertEqual(request.full_url, f"{url}/fail")

    def test_utf8_headers_survive_http_client_latin1_encoding(self):
        urlopen = MagicMock(return_value=MagicMock())
        config = {"NTFY_ALERTS_TOPIC": "alerts-topic", "NTFY_TOKEN": ""}
        with (
            patch.object(telemetry.urllib.request, "urlopen", urlopen),
            patch.object(telemetry, "get_host_identifier", return_value="host"),
        ):
            self.assertTrue(
                telemetry.send_ntfy(
                    title="🚀 Updates",
                    actions="http, 🚀 Apply Updates, https://ntfy.example/topic",
                    config=config,
                )
            )

        request = urlopen.call_args.args[0]
        for header, expected in (
            ("Title", "[host] 🚀 Updates"),
            ("Actions", "http, 🚀 Apply Updates, https://ntfy.example/topic"),
        ):
            encoded = request.get_header(header)
            self.assertEqual(encoded.encode("latin-1").decode("utf-8"), expected)

    def test_placeholder_token_warns_and_disables_authorization(self):
        logs = []
        urlopen = MagicMock(return_value=MagicMock())
        config = {
            "NTFY_ALERTS_TOPIC": "alerts-topic",
            "NTFY_TOKEN": "your-token-here",
        }
        with (
            patch.object(
                telemetry,
                "log_syslog",
                side_effect=lambda tag, msg: logs.append(msg),
            ),
            patch.object(telemetry.urllib.request, "urlopen", urlopen),
        ):
            self.assertTrue(telemetry.send_ntfy(config=config))

        self.assertTrue(any("WARNING" in msg for msg in logs))
        request = urlopen.call_args.args[0]
        self.assertFalse(request.has_header("Authorization"))


if __name__ == "__main__":
    unittest.main()
