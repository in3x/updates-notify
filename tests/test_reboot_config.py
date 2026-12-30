"""Integration tests for reboot config exports, timers, and config writers."""

from __future__ import annotations

import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from updates_notify.config import (
    DEFAULT_CONFIG,
    load_config,
    render_reboot_config_export,
    render_reboot_timer,
)
from updates_notify.topic_manager import set_config_key


def reboot_config(**overrides):
    config = dict(DEFAULT_CONFIG)
    config["BLOCKED_PROCESSES"] = list(DEFAULT_CONFIG["BLOCKED_PROCESSES"])
    config.update(overrides)
    return config


class RebootConfigTests(unittest.TestCase):
    def setUp(self):
        self.template = (REPO_ROOT / "units" / "conditional-reboot.timer").read_text(
            encoding="utf-8"
        )

    def test_export_preserves_values_without_executing_array_contents(self):
        with tempfile.TemporaryDirectory() as tmp:
            canary = Path(tmp) / "should-not-exist"
            malicious = f"$(touch {canary})"
            blocked = ["apt", "two words", malicious, "single'quote"]
            exported = render_reboot_config_export(
                reboot_config(
                    MAINTENANCE_WINDOW_START="22:00",
                    MAINTENANCE_WINDOW_END="06:00",
                    REBOOT_DELAY_MINUTES="9",
                    BLOCKED_PROCESSES=blocked,
                )
            )
            script = exported + (
                '\nprintf "%s\\n" "$MAINTENANCE_WINDOW_START" '
                '"$MAINTENANCE_WINDOW_END" "$REBOOT_DELAY_MINUTES" '
                '"${BLOCKED_PROCESSES[@]}"\n'
            )
            result = subprocess.run(
                ["bash", "-c", script], text=True, capture_output=True, check=False
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                result.stdout.splitlines(), ["22:00", "06:00", "9", *blocked]
            )
            self.assertFalse(canary.exists())

    def test_invalid_reboot_values_are_rejected(self):
        invalid_values = (
            {"MAINTENANCE_WINDOW_START": ["22:00"]},
            {"MAINTENANCE_WINDOW_START": "24:00"},
            {
                "MAINTENANCE_WINDOW_START": "02:00",
                "MAINTENANCE_WINDOW_END": "02:00",
            },
            {"REBOOT_DELAY_MINUTES": "-1"},
            {"REBOOT_DELAY_MINUTES": []},
            {"BLOCKED_PROCESSES": "apt"},
            {"BLOCKED_PROCESSES": [""]},
            {"BLOCKED_PROCESSES": ["bad\nprocess"]},
            {"BLOCKED_PROCESSES": [42]},
        )
        for overrides in invalid_values:
            with (
                self.subTest(overrides=overrides),
                self.assertRaises((TypeError, ValueError)),
            ):
                render_reboot_config_export(reboot_config(**overrides))

    def test_default_timer_slots_match_default_window(self):
        rendered = render_reboot_timer(reboot_config(), self.template)
        calendars = [
            line for line in rendered.splitlines() if line.startswith("OnCalendar=")
        ]
        self.assertEqual(
            calendars,
            [
                "OnCalendar=*-*-* 02:00,15,30,45:00",
                "OnCalendar=*-*-* 03:00,15,30,45:00",
                "OnCalendar=*-*-* 04:00,15,30,45:00",
            ],
        )

    def test_overnight_timer_slots_cover_both_sides_of_midnight(self):
        rendered = render_reboot_timer(
            reboot_config(
                MAINTENANCE_WINDOW_START="22:00", MAINTENANCE_WINDOW_END="06:00"
            ),
            self.template,
        )
        calendars = [
            line for line in rendered.splitlines() if line.startswith("OnCalendar=")
        ]
        self.assertEqual(len(calendars), 8)
        for hour in ("22", "23", "00", "01", "02", "03", "04", "05"):
            self.assertIn(f"OnCalendar=*-*-* {hour}:00,15,30,45:00", calendars)
        self.assertFalse(any(" 06:" in line for line in calendars))

    def test_unaligned_window_uses_inner_quarter_hour_slots(self):
        rendered = render_reboot_timer(
            reboot_config(
                MAINTENANCE_WINDOW_START="02:07", MAINTENANCE_WINDOW_END="03:07"
            ),
            self.template,
        )
        self.assertIn("OnCalendar=*-*-* 02:15,30,45:00", rendered)
        self.assertIn("OnCalendar=*-*-* 03:00:00", rendered)
        self.assertNotIn("02:00,15", rendered)
        self.assertNotIn("03:15", rendered)

        with self.assertRaises(ValueError):
            render_reboot_timer(
                reboot_config(
                    MAINTENANCE_WINDOW_START="02:01",
                    MAINTENANCE_WINDOW_END="02:10",
                ),
                self.template,
            )

    def test_shell_window_predicate_handles_overnight_and_boundaries(self):
        common = REPO_ROOT / "runners" / "common-telemetry.sh"
        cases = (
            ("23:00", "22:00", "06:00", True),
            ("03:00", "22:00", "06:00", True),
            ("12:00", "22:00", "06:00", False),
            ("22:00", "22:00", "06:00", True),
            ("06:00", "22:00", "06:00", False),
            ("03:00", "02:00", "05:00", True),
            ("02:00", "02:00", "05:00", True),
            ("05:00", "02:00", "05:00", False),
            ("06:00", "02:00", "05:00", False),
        )
        for current, start, end, expected in cases:
            with self.subTest(current=current, start=start, end=end):
                result = subprocess.run(
                    [
                        "bash",
                        "-c",
                        'source "$1"; is_in_maintenance_window "$2" "$3" "$4"',
                        "_",
                        str(common),
                        current,
                        start,
                        end,
                    ],
                    check=False,
                )
                self.assertEqual(result.returncode == 0, expected)


class ConfigWriterTests(unittest.TestCase):
    def test_safe_metacharacters_and_single_quotes_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            conf = Path(tmp) / "99-local.conf"
            conf.write_text('NTFY_TOKEN="old"\n', encoding="utf-8")
            value = "single'quote|&$()"
            set_config_key(conf, "NTFY_TOKEN", value)
            loaded = load_config(conf, enforce_perms=False)
            self.assertEqual(loaded["NTFY_TOKEN"], value)
            self.assertEqual(stat.S_IMODE(conf.stat().st_mode), 0o600)

    def test_migration_uses_safe_writer_and_preserves_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "runners").mkdir()
            script = root / "runners" / "migrate-topics.sh"
            shutil.copy2(REPO_ROOT / "runners" / "migrate-topics.sh", script)
            (root / "src").symlink_to(SRC_DIR, target_is_directory=True)
            conf_dir = root / "site-conf" / "group"
            conf_dir.mkdir(parents=True)
            conf = conf_dir / "99-local.conf"
            conf.write_text(
                'NTFY_ALERTS_TOPIC="pw-group-alerts-0123456789abcdef"\n'
                'NTFY_REBOOT_TOPIC="pw-group-reboot-0123456789abcdef"\n'
                'NTFY_CONTROL_TOPIC="pw-group-control-0123456789abcdef"\n',
                encoding="utf-8",
            )
            conf.chmod(0o600)

            result = subprocess.run(
                ["bash", str(script), "group"],
                input="Y\n",
                text=True,
                capture_output=True,
                cwd=root,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            loaded = load_config(conf, enforce_perms=False)
            self.assertEqual(
                loaded["NTFY_ALERTS_TOPIC"], "0123456789abcdef-group-alerts"
            )
            self.assertEqual(
                loaded["NTFY_REBOOT_TOPIC"], "0123456789abcdef-group-reboot"
            )
            self.assertEqual(
                loaded["NTFY_CONTROL_TOPIC"], "0123456789abcdef-group-control"
            )
            self.assertEqual(stat.S_IMODE(conf.stat().st_mode), 0o600)

    def test_migration_rejects_metacharacter_group_before_mutation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "runners").mkdir()
            script = root / "runners" / "migrate-topics.sh"
            shutil.copy2(REPO_ROOT / "runners" / "migrate-topics.sh", script)
            (root / "src").symlink_to(SRC_DIR, target_is_directory=True)
            group = "bad|group"
            conf_dir = root / "site-conf" / group
            conf_dir.mkdir(parents=True)
            conf = conf_dir / "99-local.conf"
            original = 'NTFY_ALERTS_TOPIC="pw-group-alerts-0123456789abcdef"\n'
            conf.write_text(original, encoding="utf-8")

            result = subprocess.run(
                ["bash", str(script), group],
                input="Y\n",
                text=True,
                capture_output=True,
                cwd=root,
                check=False,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(conf.read_text(encoding="utf-8"), original)

    def test_deploy_merge_preserves_host_credentials_and_places_schema_version_at_top(
        self,
    ):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_conf = root / "src.conf"
            dest_conf = root / "dest.conf"
            src_conf.write_text(
                "# Configuration Schema Version: 1.0\n"
                'SCHEMA_VERSION="1.0"\n\n'
                "# NTFY Fleet Topics\n"
                'NTFY_ALERTS_TOPIC="new-prefix-alerts"\n'
                'NTFY_REBOOT_TOPIC="new-prefix-reboot"\n'
                'NTFY_CONTROL_TOPIC="new-prefix-control"\n'
                'NTFY_TOKEN="your-token-here"\n'
                'FLEET_SECRET="new_fleet_secret"\n'
                'MAINTENANCE_WINDOW_START="02:00"\n'
                'NEW_OPTION="enabled"\n',
                encoding="utf-8",
            )
            dest_conf.write_text(
                "# Existing host config\n"
                'NTFY_ALERTS_TOPIC="host-alerts-custom"\n'
                'NTFY_REBOOT_TOPIC="host-reboot-custom"\n'
                'NTFY_CONTROL_TOPIC="host-control-custom"\n'
                'NTFY_TOKEN="tk_real_token"\n'
                'FLEET_SECRET="host_fleet_secret"\n'
                'MAINTENANCE_WINDOW_START="04:00"\n',
                encoding="utf-8",
            )
            deploy_script = REPO_ROOT / "deploy.sh"
            bash_cmd = (
                f'source <(sed "/^ensure_python_dependencies/,$d" {deploy_script}); '
                f'source <(sed -n "/^# Check if a configuration value/,/^# 4. Install Executable/p" {deploy_script} | sed "$d"); '
                f'merge_config_settings "{src_conf}" "{dest_conf}" 3'
            )
            subprocess.run(
                ["bash", "-c", bash_cmd],
                capture_output=True,
                text=True,
                check=True,
            )
            content = dest_conf.read_text(encoding="utf-8")
            lines = [line.strip() for line in content.splitlines() if line.strip()]

            # 1. SCHEMA_VERSION must be at the very top (first setting)
            self.assertEqual(lines[0], "# Configuration Schema Version: 1.0")
            self.assertEqual(lines[1], 'SCHEMA_VERSION="1.0"')

            # 2. Host credentials must be strictly preserved
            self.assertIn('NTFY_ALERTS_TOPIC="host-alerts-custom"', content)
            self.assertIn('NTFY_REBOOT_TOPIC="host-reboot-custom"', content)
            self.assertIn('NTFY_CONTROL_TOPIC="host-control-custom"', content)
            self.assertIn('NTFY_TOKEN="tk_real_token"', content)
            self.assertIn('FLEET_SECRET="host_fleet_secret"', content)

            # 3. Reference default comment placed above custom window, but custom value kept
            self.assertIn('# Default: MAINTENANCE_WINDOW_START="02:00"', content)
            self.assertIn('MAINTENANCE_WINDOW_START="04:00"', content)

            # 4. New option added
            self.assertIn('NEW_OPTION="enabled"', content)


if __name__ == "__main__":
    unittest.main()
