"""Automated Security & Regression Test Suite for updates-notify."""

from __future__ import annotations

import shutil
import socket
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path

# Ensure src/ is on sys.path for direct test discovery
src_dir = Path(__file__).resolve().parent.parent / "src"
if str(src_dir) not in sys.path:
    sys.path.insert(0, str(src_dir))

from updates_notify.config import ConfigSecurityError, load_config
from updates_notify.crypto import (
    MAX_TTL_SECONDS,
    NonceStore,
    compute_hmac,
    create_signed_payload,
    verify_payload,
)
from updates_notify.listener import process_event
from updates_notify.topic_manager import generate_or_update_topic, rotate_secret


class TestConfigSecurity(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.conf_path = Path(self.test_dir) / "99-local.conf"

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_reject_insecure_permissions(self):
        """Reject 0644 or group/world readable/writable permissions when enforce_perms=True."""
        with open(self.conf_path, "w") as f:
            f.write('FLEET_SECRET="testsecret"\n')
        self.conf_path.chmod(0o644)

        with self.assertRaises(ConfigSecurityError):
            load_config(self.conf_path, enforce_perms=True)

        # 0600 must pass if uid==0 (or simulate uid check)
        self.conf_path.chmod(0o600)
        # When uid check matches current user or when testing mode
        mode = self.conf_path.stat().st_mode
        self.assertEqual(mode & 0o077, 0)

    def test_inert_parsing_no_shell_execution(self):
        """Verify $(touch ...) inside config values is parsed as literal string without shell execution."""
        canary_file = Path(self.test_dir) / "should_never_exist.tmp"
        array_canary = Path(self.test_dir) / "array_never_exist.tmp"

        if canary_file.exists():
            canary_file.unlink()
        if array_canary.exists():
            array_canary.unlink()

        content = f"""# Test configuration
TEST_PARAM="$(touch {canary_file})"
BLOCKED_PROCESSES=("apt" "dpkg" "$(touch {array_canary})")
REGULAR_VAR="safe_value"
"""
        with open(self.conf_path, "w") as f:
            f.write(content)

        cfg = load_config(self.conf_path, enforce_perms=False)

        # File must NEVER have been touched/created by subshell
        self.assertFalse(canary_file.exists(), "Command substitution was executed!")
        self.assertFalse(
            array_canary.exists(), "Array command substitution was executed!"
        )

        # Values must remain literal strings
        self.assertEqual(cfg["TEST_PARAM"], f"$(touch {canary_file})")
        self.assertIn(f"$(touch {array_canary})", cfg["BLOCKED_PROCESSES"])
        self.assertEqual(cfg["REGULAR_VAR"], "safe_value")


class TestHMACAndRotation(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.nonce_file = Path(self.test_dir) / "nonces.json"
        self.nonce_store = NonceStore(self.nonce_file)
        self.host = socket.gethostname().split(".")[0]
        self.secret = "11223344556677889900aabbccddeeff11223344556677889900aabbccddeeff"
        self.config = {
            "FLEET_SECRET": self.secret,
            "FLEET_SECRET_PREVIOUS": "",
            "FLEET_SECRET_CREATED_DATE": str(int(time.time())),
        }

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_valid_signature_passes(self):
        ts = int(time.time())
        seed = "abcdef0123456789"
        payload = create_signed_payload(self.secret, self.host, ts, seed)
        valid, reason = verify_payload(
            payload, self.config, my_hostname=self.host, nonce_store=self.nonce_store
        )
        self.assertTrue(valid, f"Verification failed unexpectedly: {reason}")

    def test_tampered_signature_fails(self):
        ts = int(time.time())
        seed = "abcdef0123456789"
        sig = compute_hmac(self.secret, self.host, ts, seed)
        # Tamper the last character of the signature
        tampered_sig = sig[:-1] + ("0" if sig[-1] != "0" else "1")
        payload = f"apply_updates:{self.host}:{ts}:{seed}:{tampered_sig}"

        valid, reason = verify_payload(
            payload, self.config, my_hostname=self.host, nonce_store=self.nonce_store
        )
        self.assertFalse(valid)
        self.assertIn("Invalid HMAC signature", reason)

    def test_expired_timestamp_fails(self):
        now = int(time.time())
        expired_ts = now - (MAX_TTL_SECONDS + 10)
        seed = "abcdef0123456789"
        payload = create_signed_payload(self.secret, self.host, expired_ts, seed)

        valid, reason = verify_payload(
            payload,
            self.config,
            my_hostname=self.host,
            nonce_store=self.nonce_store,
            current_time=now,
        )
        self.assertFalse(valid)
        self.assertIn("expired", reason.lower())

    def test_future_timestamp_fails(self):
        now = int(time.time())
        future_ts = now + 400
        seed = "abcdef0123456789"
        payload = create_signed_payload(self.secret, self.host, future_ts, seed)

        valid, reason = verify_payload(
            payload,
            self.config,
            my_hostname=self.host,
            nonce_store=self.nonce_store,
            current_time=now,
        )
        self.assertFalse(valid)
        self.assertIn("future", reason.lower())

    def test_non_canonical_timestamp_rejected(self):
        """'+123'/'0123' parse to the same int but must not verify against a signature."""
        now = int(time.time())
        seed = "abcdef0123456789"
        sig = compute_hmac(self.secret, self.host, now, seed)
        for bad_ts in (f"+{now}", f"0{now}", f" {now}"):
            payload = f"apply_updates:{self.host}:{bad_ts}:{seed}:{sig}"
            valid, reason = verify_payload(
                payload,
                self.config,
                my_hostname=self.host,
                nonce_store=self.nonce_store,
                current_time=now,
            )
            self.assertFalse(valid, f"Non-canonical timestamp '{bad_ts}' was accepted")
            self.assertIn("Malformed timestamp", reason)

    def test_secret_rotation_grace_window(self):
        now = int(time.time())
        prev_secret = "oldoldoldoldoldoldoldoldoldoldoldoldoldoldoldoldoldoldoldoldold1"
        active_secret = (
            "newnewnewnewnewnewnewnewnewnewnewnewnewnewnewnewnewnewnewnewnew1"
        )

        config = {
            "FLEET_SECRET": active_secret,
            "FLEET_SECRET_PREVIOUS": prev_secret,
            "FLEET_SECRET_CREATED_DATE": str(
                now - 3600
            ),  # Rotated 1 hour ago (within 24h)
        }

        # Payload signed with previous secret
        payload_prev = create_signed_payload(prev_secret, self.host, now, "seedprev1")
        valid, reason = verify_payload(
            payload_prev,
            config,
            my_hostname=self.host,
            nonce_store=self.nonce_store,
            current_time=now,
        )
        self.assertTrue(
            valid, f"Previous secret within 24h should be accepted, failed: {reason}"
        )

        # Now test when rotation was 25 hours ago (> 86400s)
        config_expired_rotation = {
            "FLEET_SECRET": active_secret,
            "FLEET_SECRET_PREVIOUS": prev_secret,
            "FLEET_SECRET_CREATED_DATE": str(now - 90000),  # Rotated 25h ago
        }
        payload_prev_expired = create_signed_payload(
            prev_secret, self.host, now, "seedprev2"
        )
        valid, reason = verify_payload(
            payload_prev_expired,
            config_expired_rotation,
            my_hostname=self.host,
            nonce_store=self.nonce_store,
            current_time=now,
        )
        self.assertFalse(
            valid, "Previous secret beyond 24h grace window must be rejected"
        )
        self.assertIn("Invalid HMAC signature", reason)


class TestPersistentReplayProtection(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.nonce_file = Path(self.test_dir) / "consumed_nonces.json"
        self.host = socket.gethostname().split(".")[0]
        self.secret = "99887766554433221100ffeeddccbbaa99887766554433221100ffeeddccbbaa"
        self.config = {
            "FLEET_SECRET": self.secret,
            "FLEET_SECRET_PREVIOUS": "",
            "FLEET_SECRET_CREATED_DATE": str(int(time.time())),
        }

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_nonce_persists_across_fresh_instances(self):
        """Verify consumed nonces survive simulated daemon restart / reboot."""
        ts = int(time.time())
        seed = "unique_seed_12345"
        payload = create_signed_payload(self.secret, self.host, ts, seed)

        # Instance 1 consumes it
        store1 = NonceStore(self.nonce_file)
        valid1, reason1 = verify_payload(
            payload, self.config, my_hostname=self.host, nonce_store=store1
        )
        self.assertTrue(valid1, f"First verification failed: {reason1}")

        # Instance 2 (fresh instance after restart reading from disk)
        store2 = NonceStore(self.nonce_file)
        valid2, reason2 = verify_payload(
            payload, self.config, my_hostname=self.host, nonce_store=store2
        )
        self.assertFalse(valid2, "Replay was not caught by fresh NonceStore instance!")
        self.assertIn("Replay detected", reason2)

    def test_prune_entries_older_than_max_age(self):
        """Verify entries older than 86400s are pruned during consume."""
        now = int(time.time())
        store = NonceStore(self.nonce_file)

        # Seed the store with an old entry (>86400s old) and a recent entry
        initial_data = {
            "old_seed:oldsig": now - 95000,
            "recent_seed:recentsig": now - 3600,
        }
        store.save(initial_data)

        # Consume a new entry
        consumed = store.consume(
            "fresh_seed:freshsig", now, max_age=MAX_TTL_SECONDS, current_time=now
        )
        self.assertTrue(consumed)

        reloaded = store.load()
        self.assertNotIn("old_seed:oldsig", reloaded, "Stale entry was not pruned!")
        self.assertIn(
            "recent_seed:recentsig", reloaded, "Valid recent entry was wrongly pruned!"
        )
        self.assertIn("fresh_seed:freshsig", reloaded, "New entry was not recorded!")


class TestFailClosedACL(unittest.TestCase):
    def setUp(self):
        self.host = socket.gethostname().split(".")[0]
        self.secret = "aabbccddeeff00112233445566778899aabbccddeeff00112233445566778899"
        self.test_dir = tempfile.mkdtemp()
        self.nonce_file = Path(self.test_dir) / "nonces.json"
        self.nonce_store = NonceStore(self.nonce_file)
        self.config = {
            "NTFY_VALID_USER": "authorized_operator",
            "FLEET_SECRET": self.secret,
            "FLEET_SECRET_PREVIOUS": "",
            "FLEET_SECRET_CREATED_DATE": str(int(time.time())),
        }

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_upstream_ntfy_event_without_username_authenticates_via_hmac(self):
        """Events from upstream NTFY omit 'username' (json:"-") and must authenticate via HMAC."""
        ts = int(time.time())
        payload = create_signed_payload(self.secret, self.host, ts, "seed_anon")
        event = {
            "event": "message",
            "message": payload,
            # 'username' is intentionally omitted by upstream NTFY
        }

        accepted, reason = process_event(
            event,
            self.config,
            my_hostname=self.host,
            nonce_store=self.nonce_store,
        )
        self.assertTrue(
            accepted, f"HMAC-signed event without username was rejected: {reason}"
        )

    def test_mismatched_username_rejected(self):
        """Events with unauthorized publisher username must be rejected."""
        ts = int(time.time())
        payload = create_signed_payload(self.secret, self.host, ts, "seed_hacker")
        event = {
            "event": "message",
            "username": "rogue_user",
            "message": payload,
        }

        accepted, reason = process_event(
            event,
            self.config,
            my_hostname=self.host,
            nonce_store=self.nonce_store,
        )
        self.assertFalse(accepted)
        self.assertIn("Unauthorized publisher 'rogue_user'", reason)

    def test_authorized_username_accepted(self):
        """Events with authorized publisher username must be processed."""
        ts = int(time.time())
        payload = create_signed_payload(self.secret, self.host, ts, "seed_ok")
        event = {
            "event": "message",
            "username": "authorized_operator",
            "message": payload,
        }

        accepted, reason = process_event(
            event,
            self.config,
            my_hostname=self.host,
            nonce_store=self.nonce_store,
        )
        self.assertTrue(accepted, f"Authorized publisher was rejected: {reason}")

    def test_authorized_email_username_accepted(self):
        """Events with email-format publisher username must be processed."""
        email_config = dict(self.config)
        email_config["NTFY_VALID_USER"] = "eric@in3x.io"
        ts = int(time.time())
        payload = create_signed_payload(self.secret, self.host, ts, "seed_email")
        event = {
            "event": "message",
            "username": "eric@in3x.io",
            "message": payload,
        }

        accepted, reason = process_event(
            event,
            email_config,
            my_hostname=self.host,
            nonce_store=self.nonce_store,
        )
        self.assertTrue(accepted, f"Email publisher was rejected: {reason}")


class TestUnsignedRejection(unittest.TestCase):
    def setUp(self):
        self.host = socket.gethostname().split(".")[0]
        self.secret = "1111222233334444555566667777888899990000aaaabbbbccccddddeeeeffff"
        self.config = {
            "FLEET_SECRET": self.secret,
            "FLEET_SECRET_PREVIOUS": "",
            "FLEET_SECRET_CREATED_DATE": str(int(time.time())),
        }

    def test_apply_all_updates_unconditionally_rejected(self):
        valid, reason = verify_payload(
            "apply_all_updates", self.config, my_hostname=self.host
        )
        self.assertFalse(valid)
        self.assertIn("Unsigned payloads rejected", reason)

    def test_unsigned_host_payload_rejected(self):
        valid, reason = verify_payload(
            f"apply_updates:{self.host}", self.config, my_hostname=self.host
        )
        self.assertFalse(valid)
        self.assertIn("Unsigned payloads rejected", reason)

        valid_underscore, _ = verify_payload(
            f"apply_updates_{self.host}", self.config, my_hostname=self.host
        )
        self.assertFalse(valid_underscore)


class TestTopicManagerLifecycle(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.nonce_file = Path(self.test_dir) / "nonces.json"
        self.nonce_store = NonceStore(self.nonce_file)

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_set_config_key_metacharacter_safe(self):
        """set_config_key must write values literally: no sed/re.sub escape injection."""
        from updates_notify.topic_manager import set_config_key

        conf_file = Path(self.test_dir) / "99-local.conf"
        conf_file.write_text("NTFY_TOKEN=old\nHC_PING_URL=https://hc-ping.com/abc\n")

        nasty = "tok|with&special$()"
        set_config_key(conf_file, "NTFY_TOKEN", nasty)
        set_config_key(conf_file, "NEW_KEY", "a&b|c$()")

        content = conf_file.read_text()
        self.assertIn(f'NTFY_TOKEN="{nasty}"', content)
        self.assertIn('NEW_KEY="a&b|c$()"', content)
        self.assertNotIn("NTFY_TOKEN=old", content)
        self.assertEqual(stat.S_IMODE(conf_file.stat().st_mode), 0o600)
        loaded = load_config(conf_file, enforce_perms=False)
        self.assertEqual(loaded["NTFY_TOKEN"], nasty)
        self.assertEqual(loaded["NEW_KEY"], "a&b|c$()")

    def test_set_config_key_rejects_unsafe_quoting_without_mutation(self):
        from updates_notify.topic_manager import set_config_key

        conf_file = Path(self.test_dir) / "99-local.conf"
        original = 'NTFY_TOKEN="old"\n'
        conf_file.write_text(original)

        for value in ('x"\nFLEET_SECRET="evil', "back\\slash", "line\rbreak"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    set_config_key(conf_file, "NTFY_TOKEN", value)
                self.assertEqual(conf_file.read_text(), original)

    def test_generate_and_rotate_lifecycle(self):
        conf_file = Path(self.test_dir) / "site-conf" / "mygroup" / "99-local.conf"

        # 1. Generate
        generate_or_update_topic("mygroup", "testuser", output_path=conf_file)
        self.assertTrue(conf_file.is_file())
        st = conf_file.stat()
        self.assertEqual(stat.S_IMODE(st.st_mode), 0o600)

        with open(conf_file) as f:
            c1 = f.read()
        self.assertIn('NTFY_VALID_USER="testuser"', c1)
        self.assertIn("NTFY_ALERTS_TOPIC=", c1)
        self.assertIn("NTFY_REBOOT_TOPIC=", c1)
        self.assertIn("NTFY_CONTROL_TOPIC=", c1)
        self.assertEqual(c1.count("NTFY_CONTROL_TOPIC="), 1)

        # 2. Routine rotate
        rotate_secret(
            "mygroup",
            config_file=conf_file,
            emergency=False,
            nonce_store=self.nonce_store,
        )
        with open(conf_file) as f:
            c2 = f.read()
        self.assertIn("FLEET_SECRET_PREVIOUS=", c2)

        # 3. Emergency rotate
        self.nonce_store.consume("nonce1", int(time.time()))
        self.assertTrue(self.nonce_store.is_consumed("nonce1"))

        rotate_secret(
            "mygroup",
            config_file=conf_file,
            emergency=True,
            nonce_store=self.nonce_store,
        )
        with open(conf_file) as f:
            c3 = f.read()
        self.assertIn('FLEET_SECRET_PREVIOUS=""', c3)
        self.assertFalse(
            self.nonce_store.is_consumed("nonce1"),
            "Emergency rotation must purge nonces!",
        )

    def test_validate_username_accepts_valid_ntfy_usernames(self):
        """NTFY allows letters, digits, dots, hyphens, underscores, pluses, and @."""
        from updates_notify.topic_manager import validate_username

        valid_usernames = [
            "eric@in3x.io",
            "user+tag@domain.com",
            "operator",
            "user.name",
            "user-name",
            "user_name",
            "user+alerts",
            "12345",
            "a.b-c_d+e@f.org",
        ]
        for username in valid_usernames:
            with self.subTest(username=username):
                try:
                    validate_username(username)
                except ValueError as e:
                    self.fail(f"Valid username '{username}' was rejected: {e}")

    def test_validate_username_rejects_invalid_usernames(self):
        """Invalid characters and empty usernames must be rejected."""
        from updates_notify.topic_manager import validate_username

        invalid_usernames = [
            "",
            "user name",
            "user;cmd",
            "user\nname",
            'user"quote',
            "user\\slash",
            "user/slash",
            "user*wildcard",
            "user$var",
            "user#hash",
            "user!bang",
        ]
        for username in invalid_usernames:
            with (
                self.subTest(username=username),
                self.assertRaises(ValueError),
            ):
                validate_username(username)

    def test_generate_topic_with_email_username(self):
        """Topic generation must accept and correctly store email-format usernames."""
        conf_file = Path(self.test_dir) / "site-conf" / "emailgroup" / "99-local.conf"

        generate_or_update_topic("emailgroup", "eric@in3x.io", output_path=conf_file)
        self.assertTrue(conf_file.is_file())
        st = conf_file.stat()
        self.assertEqual(stat.S_IMODE(st.st_mode), 0o600)

        content = conf_file.read_text(encoding="utf-8")
        self.assertIn('NTFY_VALID_USER="eric@in3x.io"', content)

        loaded = load_config(conf_file, enforce_perms=False)
        self.assertEqual(loaded["NTFY_VALID_USER"], "eric@in3x.io")


if __name__ == "__main__":
    unittest.main()
