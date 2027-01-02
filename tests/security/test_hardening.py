"""Defensive security regression suite for updates-notify.

CRITICAL ENVIRONMENT NOTICE:
This suite contains defensive regression tests, property-based input validation
harnesses, and concurrency stress tests authorized solely for execution inside
an isolated sandbox VM (e.g. <sacrificial-vm-host>) or unprivileged local loopback environment.

Execution Gate:
Requires RUN_SECURITY_TESTS=1 (or legacy RUN_ADVERSARIAL_TESTS=1) in the environment.

Covers:
1. Negative input & tamper verification (HMAC bit-flips, malformed headers, timestamp skew).
2. NonceStore replay prevention regression testing inside and outside expiration windows.
3. parse_inert_line property fuzzing (asserting subshell execution canaries are never triggered).
4. Concurrency & load stress testing (lock contention, race conditions, memory stability).
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import secrets
import shutil
import socket
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

# Ensure src/ is on sys.path for direct test discovery
src_dir = Path(__file__).resolve().parent.parent.parent / "src"
if str(src_dir) not in sys.path:
    sys.path.insert(0, str(src_dir))

from updates_notify.config import parse_inert_line
from updates_notify.crypto import (
    FUTURE_DRIFT_TOLERANCE_SECONDS,
    MAX_TTL_SECONDS,
    NonceStore,
    compute_hmac,
    create_signed_payload,
    verify_payload,
)
from updates_notify.listener import _upgrade_lock, process_event, trigger_upgrade_runner


def check_security_test_gate() -> None:
    if (
        os.environ.get("RUN_SECURITY_TESTS") != "1"
        and os.environ.get("RUN_ADVERSARIAL_TESTS") != "1"
    ):
        raise unittest.SkipTest(
            "Defensive security regression tests skipped by default; set RUN_SECURITY_TESTS=1 to run"
        )


check_adversarial_gate = check_security_test_gate


class SecurityTamperResistanceTests(unittest.TestCase):
    """Negative tests for payload verification, tamper detection, and fail-closed security."""

    @classmethod
    def setUpClass(cls) -> None:
        check_security_test_gate()

    def setUp(self) -> None:
        self.test_dir = tempfile.mkdtemp(prefix="adv_payload_")
        self.nonce_file = Path(self.test_dir) / "consumed_nonces.json"
        self.nonce_store = NonceStore(self.nonce_file)
        self.host = socket.gethostname().split(".")[0]
        self.secret = secrets.token_hex(32)
        self.now = int(time.time())
        self.config: dict[str, Any] = {
            "GROUP_SECRET": self.secret,
            "GROUP_SECRET_PREVIOUS": "",
            "GROUP_SECRET_CREATED_DATE": str(self.now),
            "NTFY_VALID_USER": "authorized_operator",
        }

    def tearDown(self) -> None:
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_verify_payload_malformed_token_structures(self) -> None:
        """Reject payloads with incorrect token counts, missing fields, or invalid commands."""
        bad_structures = (
            "",
            "apply_updates",
            f"apply_updates:{self.host}",
            f"apply_updates:{self.host}:{self.now}",
            f"apply_updates:{self.host}:{self.now}:seed_only",
            f"apply_updates:{self.host}:{self.now}:seed:sig:extra_field",
            f"restart_host:{self.host}:{self.now}:seed:sig",
            f"rm_rf:{self.host}:{self.now}:seed:sig",
            f"apply_updates::{self.now}:seed:sig",  # empty host
            f"apply_updates: :{self.now}:seed:sig",  # whitespace host
            f"apply_updates:*:{self.now}:seed:sig",  # wildcard host
            f":{self.host}:{self.now}:seed:sig",  # missing command
        )
        for bad in bad_structures:
            with self.subTest(payload=bad):
                valid, reason = verify_payload(
                    bad,
                    self.config,
                    my_hostname=self.host,
                    nonce_store=self.nonce_store,
                    current_time=self.now,
                )
                self.assertFalse(valid, f"Malformed payload accepted: {bad}")
                self.assertTrue(len(reason) > 0)

    def test_verify_payload_hostname_mismatch(self) -> None:
        """Payload targeted at a different host is rejected fail-closed."""
        foreign_host = f"{self.host}-other"
        payload = create_signed_payload(self.secret, foreign_host, self.now)
        valid, reason = verify_payload(
            payload,
            self.config,
            my_hostname=self.host,
            nonce_store=self.nonce_store,
            current_time=self.now,
        )
        self.assertFalse(valid)
        self.assertIn("Target host mismatch", reason)

    def test_verify_payload_hmac_bit_flips(self) -> None:
        """Any single character alteration in the HMAC digest invalidates the payload."""
        seed = secrets.token_hex(8)
        sig = compute_hmac(self.secret, self.host, self.now, seed)

        # Test bit-flips across different positions in the 64-char hex string
        positions = [0, 1, 31, 32, 62, 63]
        for pos in positions:
            orig_char = sig[pos]
            flipped_char = "0" if orig_char != "0" else "1"
            tampered_sig = sig[:pos] + flipped_char + sig[pos + 1 :]
            tampered_payload = (
                f"apply_updates:{self.host}:{self.now}:{seed}:{tampered_sig}"
            )

            with self.subTest(position=pos):
                valid, reason = verify_payload(
                    tampered_payload,
                    self.config,
                    my_hostname=self.host,
                    nonce_store=self.nonce_store,
                    current_time=self.now,
                )
                self.assertFalse(valid, f"Tampered HMAC accepted at index {pos}")
                self.assertIn("Invalid HMAC signature", reason)

    def test_verify_payload_seed_tampering(self) -> None:
        """Altering the random seed while keeping the original signature fails verification."""
        seed = "0123456789abcdef"
        sig = compute_hmac(self.secret, self.host, self.now, seed)
        tampered_seed = "0123456789abcdeg"
        tampered_payload = f"apply_updates:{self.host}:{self.now}:{tampered_seed}:{sig}"

        valid, reason = verify_payload(
            tampered_payload,
            self.config,
            my_hostname=self.host,
            nonce_store=self.nonce_store,
            current_time=self.now,
        )
        self.assertFalse(valid)
        self.assertIn("Invalid HMAC signature", reason)

    def test_verify_payload_timestamp_skew_and_boundaries(self) -> None:
        """Verify strict 24-hour expiration TTL and 300-second future drift boundaries."""
        seed = secrets.token_hex(8)

        # 1. Past expiration edge cases (TTL = 86400s)
        exact_expired = self.now - MAX_TTL_SECONDS - 1
        sig = compute_hmac(self.secret, self.host, exact_expired, seed)
        payload = f"apply_updates:{self.host}:{exact_expired}:{seed}:{sig}"
        valid, reason = verify_payload(
            payload, self.config, my_hostname=self.host, current_time=self.now
        )
        self.assertFalse(valid)
        self.assertIn("expired", reason.lower())

        # Far past timestamps
        for past_ts in (self.now - 200000, 0, -1, -999999):
            sig_past = compute_hmac(self.secret, self.host, past_ts, seed)
            p_past = f"apply_updates:{self.host}:{past_ts}:{seed}:{sig_past}"
            valid, reason = verify_payload(
                p_past, self.config, my_hostname=self.host, current_time=self.now
            )
            self.assertFalse(valid)
            self.assertTrue(
                "expired" in reason.lower() or "malformed" in reason.lower()
            )

        # 2. Future drift edge cases (tolerance = 300s)
        future_over = self.now + FUTURE_DRIFT_TOLERANCE_SECONDS + 1
        sig_future = compute_hmac(self.secret, self.host, future_over, seed)
        p_future = f"apply_updates:{self.host}:{future_over}:{seed}:{sig_future}"
        valid, reason = verify_payload(
            p_future, self.config, my_hostname=self.host, current_time=self.now
        )
        self.assertFalse(valid)
        self.assertIn("future", reason.lower())

    def test_verify_payload_non_canonical_timestamp_formats(self) -> None:
        """Reject non-canonical timestamp encodings (+123, 0123, decimals, scientific)."""
        seed = secrets.token_hex(8)
        malformed_timestamps = (
            f"+{self.now}",
            f"0{self.now}",
            f" {self.now} ",
            f"{self.now}.0",
            "1e9",
            f"{self.now}L",
            "now",
        )
        for ts_str in malformed_timestamps:
            sig = compute_hmac(self.secret, self.host, self.now, seed)
            payload = f"apply_updates:{self.host}:{ts_str}:{seed}:{sig}"
            valid, reason = verify_payload(
                payload, self.config, my_hostname=self.host, current_time=self.now
            )
            self.assertFalse(valid, f"Non-canonical timestamp accepted: {ts_str}")
            self.assertIn("Malformed timestamp", reason)

    def test_verify_payload_invalid_secret_types(self) -> None:
        """Invalid non-string GROUP_SECRET configurations fail closed cleanly without crashing."""
        seed = secrets.token_hex(8)
        payload = f"apply_updates:{self.host}:{self.now}:{seed}:fake_sig"
        for bad_secret in (["secret_in_list"], {"key": "secret"}, 12345, None):
            bad_config = dict(self.config)
            bad_config["GROUP_SECRET"] = bad_secret
            valid, reason = verify_payload(
                payload, bad_config, my_hostname=self.host, current_time=self.now
            )
            self.assertFalse(valid)
            self.assertTrue(
                "must be a string" in reason
                or "Configuration error" in reason
                or "not configured" in reason,
                f"Unexpected reason: {reason}",
            )

    def test_process_event_malformed_json_and_types(self) -> None:
        """process_event safely rejects non-dict structures and malformed JSON."""
        bad_events = (
            "not json at all",
            "{unclosed json",
            "[1, 2, 3]",
            '"just a string"',
            "42",
            "null",
            json.dumps({"event": "open"}),
            json.dumps({"event": "keepalive"}),
            json.dumps({"event": "message", "message": 12345}),
            json.dumps({"event": "message", "message": ["array_message"]}),
            json.dumps({"event": "message", "message": None}),
        )
        for event in bad_events:
            with self.subTest(event=event):
                accepted, reason = process_event(event, self.config)
                self.assertFalse(accepted)
                self.assertTrue(len(reason) > 0)


class SecurityNonceReplayTests(unittest.TestCase):
    """Regression testing for NonceStore replay prevention inside and outside time windows."""

    @classmethod
    def setUpClass(cls) -> None:
        check_security_test_gate()

    def setUp(self) -> None:
        self.test_dir = tempfile.mkdtemp(prefix="adv_nonce_")
        self.nonce_file = Path(self.test_dir) / "consumed_nonces.json"
        self.nonce_store = NonceStore(self.nonce_file)
        self.host = socket.gethostname().split(".")[0]
        self.secret = secrets.token_hex(32)
        self.now = int(time.time())
        self.config = {
            "GROUP_SECRET": self.secret,
            "GROUP_SECRET_PREVIOUS": "",
            "GROUP_SECRET_CREATED_DATE": str(self.now),
        }

    def tearDown(self) -> None:
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_replay_prevention_inside_window(self) -> None:
        """Posting duplicate nonce tokens within the valid 24h window is strictly rejected."""
        seed = "test_nonce_seed_1"
        payload = create_signed_payload(self.secret, self.host, self.now, seed)

        # 1. First verification: must succeed
        valid1, reason1 = verify_payload(
            payload,
            self.config,
            my_hostname=self.host,
            nonce_store=self.nonce_store,
            current_time=self.now,
        )
        self.assertTrue(valid1, f"First consume failed: {reason1}")

        # 2. Second verification immediately: must fail
        valid2, reason2 = verify_payload(
            payload,
            self.config,
            my_hostname=self.host,
            nonce_store=self.nonce_store,
            current_time=self.now,
        )
        self.assertFalse(valid2, "Immediate replay was accepted!")
        self.assertIn("Replay detected", reason2)

        # 3. Third verification 60 seconds later: must still fail
        valid3, reason3 = verify_payload(
            payload,
            self.config,
            my_hostname=self.host,
            nonce_store=self.nonce_store,
            current_time=self.now + 60,
        )
        self.assertFalse(valid3, "Delayed replay inside TTL window was accepted!")
        self.assertIn("Replay detected", reason3)

    def test_replay_outside_window_fails_closed(self) -> None:
        """Payloads outside the 24h window fail closed and cannot bypass replay checks."""
        # Payload timestamp is 25 hours in the past
        past_ts = self.now - 90000
        seed = "stale_nonce_seed_2"
        stale_payload = create_signed_payload(self.secret, self.host, past_ts, seed)

        # Attempting to verify the stale payload fails due to timestamp expiration
        valid, reason = verify_payload(
            stale_payload,
            self.config,
            my_hostname=self.host,
            nonce_store=self.nonce_store,
            current_time=self.now,
        )
        self.assertFalse(valid)
        self.assertIn("expired", reason.lower())

        # Seed the store with old entries and verify pruning
        old_store_data = {
            "old_seed_1:sig1": past_ts,
            "old_seed_2:sig2": past_ts - 5000,
        }
        self.nonce_store.save(old_store_data)

        # Consuming a new entry prunes entries older than 86400s
        new_payload = create_signed_payload(
            self.secret, self.host, self.now, "fresh_seed"
        )
        valid_new, _ = verify_payload(
            new_payload,
            self.config,
            my_hostname=self.host,
            nonce_store=self.nonce_store,
            current_time=self.now,
        )
        self.assertTrue(valid_new)

        loaded = self.nonce_store.load()
        self.assertNotIn(
            "old_seed_1:sig1", loaded, "Expired nonce was not pruned from store"
        )
        self.assertNotIn(
            "old_seed_2:sig2", loaded, "Expired nonce was not pruned from store"
        )


class SecurityConfigParserFuzzTests(unittest.TestCase):
    """Property fuzz testing parse_inert_line with subshells, injection canaries, and malformed quotes."""

    @classmethod
    def setUpClass(cls) -> None:
        check_security_test_gate()

    def setUp(self) -> None:
        self.canary_dir = tempfile.mkdtemp(prefix="adv_canary_")

    def tearDown(self) -> None:
        shutil.rmtree(self.canary_dir, ignore_errors=True)

    def test_parse_inert_line_subshell_execution_canaries(self) -> None:
        """Prove command substitution syntax is never executed by parse_inert_line."""
        canary1 = Path(self.canary_dir) / "subshell_touched_1"
        canary2 = Path(self.canary_dir) / "backtick_touched_2"
        canary3 = Path(self.canary_dir) / "pipe_touched_3"
        canary4 = Path(self.canary_dir) / "redir_touched_4"
        canary5 = Path(self.canary_dir) / "array_touched_5"
        canary6 = Path(self.canary_dir) / "subshell_touched_6"

        fuzz_lines = (
            f'PARAM1="$(touch {canary1})"',
            f"PARAM2=`touch {canary2}`",
            f'PARAM3="test | touch {canary3}"',
            f'PARAM4="test > {canary4}"',
            f"PARAM5=safe_val; touch {canary1}",
            f"PARAM6=safe_val && touch {canary2}",
            f'PARAM7="$(touch {canary6})"',
            "PARAM8=$((1 + 1))",
            f'BLOCKED_PROCESSES=( "apt" "$(touch {canary5})" "dpkg" )',
        )

        for line in fuzz_lines:
            with self.subTest(line=line):
                res = parse_inert_line(line)
                self.assertIsNotNone(res)

        # Assert ZERO canary files were touched/created
        self.assertFalse(
            canary1.exists(), "Command substitution $(touch ...) was executed!"
        )
        self.assertFalse(
            canary2.exists(), "Backtick substitution `touch ...` was executed!"
        )
        self.assertFalse(canary3.exists(), "Pipeline was executed!")
        self.assertFalse(canary4.exists(), "Redirection was executed!")
        self.assertFalse(canary5.exists(), "Array subshell was executed!")
        self.assertFalse(canary6.exists(), "Canary 6 subshell was executed!")

    def test_parse_inert_line_quoting_and_metacharacter_fuzz(self) -> None:
        """Fuzz with unterminated quotes, mixed quotes, escaped quotes, and newlines."""
        fuzz_cases = [
            (
                'UNTERMINATED_DOUBLE="unclosed value',
                "UNTERMINATED_DOUBLE",
                "unclosed value",
            ),
            (
                "UNTERMINATED_SINGLE='unclosed value",
                "UNTERMINATED_SINGLE",
                "unclosed value",
            ),
            ("NESTED_QUOTES=\"'inner'\"", "NESTED_QUOTES", "'inner'"),
            ("NESTED_DOUBLE='\"inner\"'", "NESTED_DOUBLE", '"inner"'),
            ('ESCAPED_QUOTES="foo\\"bar"', "ESCAPED_QUOTES", 'foo\\"bar'),
            ('EMPTY_DOUBLE=""', "EMPTY_DOUBLE", ""),
            ("EMPTY_SINGLE=''", "EMPTY_SINGLE", ""),
            ('WITH_COMMENT="val" # comment', "WITH_COMMENT", "val"),
            ("UNQUOTED_COMMENT=val # comment", "UNQUOTED_COMMENT", "val"),
            (
                'SPECIALS="!@#$%^&*()-=_+[]{}|;:,.<>?"',
                "SPECIALS",
                "!@#$%^&*()-=_+[]{}|;:,.<>?",
            ),
            ("BLOCKED_PROCESSES=( 'a' 'b' 'c' )", "BLOCKED_PROCESSES", ["a", "b", "c"]),
            ("BLOCKED_PROCESSES=()", "BLOCKED_PROCESSES", []),
            ("BLOCKED_PROCESSES=( )", "BLOCKED_PROCESSES", []),
        ]

        for line, expected_key, expected_val in fuzz_cases:
            with self.subTest(line=line):
                parsed = parse_inert_line(line)
                self.assertIsNotNone(parsed)
                assert parsed is not None
                k, v = parsed
                self.assertEqual(k, expected_key)
                self.assertEqual(v, expected_val)


class SecurityConcurrencyStressTests(unittest.TestCase):
    """Concurrency and load stress testing against lock contention and replay races."""

    @classmethod
    def setUpClass(cls) -> None:
        check_security_test_gate()

    def setUp(self) -> None:
        self.test_dir = tempfile.mkdtemp(prefix="adv_stress_")
        self.nonce_file = Path(self.test_dir) / "consumed_nonces.json"
        self.host = socket.gethostname().split(".")[0]
        self.secret = secrets.token_hex(32)
        self.now = int(time.time())
        self.config = {
            "GROUP_SECRET": self.secret,
            "GROUP_SECRET_PREVIOUS": "",
            "GROUP_SECRET_CREATED_DATE": str(self.now),
        }

    def tearDown(self) -> None:
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_concurrent_nonce_race_condition(self) -> None:
        """30 concurrent threads attempting to consume the EXACT SAME nonce must result in 1 success."""
        payload = create_signed_payload(self.secret, self.host, self.now, "race_seed_1")
        concurrency = 30
        results: list[tuple[bool, str]] = []

        def _worker() -> tuple[bool, str]:
            # Each thread uses a fresh NonceStore instance to test inter-instance file locks
            store = NonceStore(self.nonce_file)
            return verify_payload(
                payload,
                self.config,
                my_hostname=self.host,
                nonce_store=store,
                current_time=self.now,
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as executor:
            futures = [executor.submit(_worker) for _ in range(concurrency)]
            for f in concurrent.futures.as_completed(futures):
                results.append(f.result())

        successes = [r for r in results if r[0] is True]
        failures = [r for r in results if r[0] is False]

        self.assertEqual(
            len(successes),
            1,
            f"Expected exactly 1 thread to succeed, but {len(successes)} succeeded!",
        )
        self.assertEqual(len(failures), concurrency - 1)
        for _, reason in failures:
            self.assertIn("Replay detected", reason)

    def test_concurrent_upgrade_lock_contention(self) -> None:
        """Simultaneous runner triggers are dropped cleanly while _upgrade_lock is held."""
        # Acquire upgrade lock to simulate a running package manager update
        acquired = _upgrade_lock.acquire(blocking=False)
        self.assertTrue(acquired)

        try:
            # 20 concurrent triggers while lock is held
            concurrency = 20
            with concurrent.futures.ThreadPoolExecutor(
                max_workers=concurrency
            ) as executor:
                futures = [
                    executor.submit(
                        trigger_upgrade_runner, script_path="/bin/true", timeout=5.0
                    )
                    for _ in range(concurrency)
                ]
                for f in concurrent.futures.as_completed(futures):
                    # Must not throw exceptions or deadlock
                    f.result()
        finally:
            _upgrade_lock.release()

    def test_event_stream_load_stress_and_stability(self) -> None:
        """Stream a high-volume barrage of 500 mixed/malformed events without memory leak or crash."""
        event_count = 500
        events: list[str] = []

        for i in range(event_count):
            if i % 5 == 0:
                events.append("invalid json line {")
            elif i % 5 == 1:
                events.append(json.dumps({"event": "keepalive"}))
            elif i % 5 == 2:
                # Oversized junk message (16KB)
                events.append(
                    json.dumps(
                        {
                            "event": "message",
                            "message": "apply_updates:junk:" + ("A" * 16384),
                        }
                    )
                )
            elif i % 5 == 3:
                # Tampered signature
                events.append(
                    json.dumps(
                        {
                            "event": "message",
                            "message": f"apply_updates:{self.host}:{self.now}:seed:{'0' * 64}",
                        }
                    )
                )
            else:
                # Non-dict event
                events.append(json.dumps(["malformed", "list", "event"]))

        processed_count = 0
        store = NonceStore(self.nonce_file)

        start_time = time.time()
        for raw in events:
            accepted, _reason = process_event(
                raw,
                self.config,
                my_hostname=self.host,
                nonce_store=store,
                current_time=self.now,
            )
            self.assertFalse(accepted, f"Malformed event was accepted: {raw[:50]}")
            processed_count += 1

        elapsed = time.time() - start_time
        self.assertEqual(processed_count, event_count)
        # 500 events should process in under 1 second in pure Python
        self.assertLess(
            elapsed, 2.0, f"Processing 500 events took too long: {elapsed:.2f}s"
        )


# Backward-compatibility aliases
AdversarialPayloadTests = SecurityTamperResistanceTests
AdversarialNonceReplayTests = SecurityNonceReplayTests
AdversarialConfigParserFuzzTests = SecurityConfigParserFuzzTests
AdversarialConcurrencyAndStressTests = SecurityConcurrencyStressTests


if __name__ == "__main__":
    unittest.main()
