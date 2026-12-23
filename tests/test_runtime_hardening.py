"""Regression tests for listener robustness and persistent replay protection."""

from __future__ import annotations

import json
import multiprocessing
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

SRC_DIR = Path(__file__).resolve().parent.parent / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from updates_notify import listener
from updates_notify.crypto import (
    NonceStore,
    compute_hmac,
    create_signed_payload,
    verify_payload,
)
from updates_notify.storage import atomic_write


def _consume_in_process(path, nonce_key, barrier, queue):
    try:
        store = NonceStore(path)
        barrier.wait(timeout=5)
        queue.put(store.consume(nonce_key, int(time.time())))
    except (OSError, RuntimeError, TypeError, ValueError) as e:
        queue.put(f"{type(e).__name__}: {e}")


class FakeResponse:
    def __init__(self, lines):
        self.lines = lines

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def __iter__(self):
        return iter(self.lines)


class ListenerRobustnessTests(unittest.TestCase):
    def test_malformed_events_return_clean_rejections(self):
        events = (
            "[1,2]",
            "42",
            "null",
            '{"event":"message","message":42}',
            '{"event":"message","message":["x"]}',
            '{"event":"message","message":{"x":1}}',
        )
        for event in events:
            with self.subTest(event=event):
                accepted, _reason = listener.process_event(event, {})
                self.assertFalse(accepted)

    def _listener_config(self, secret, now):
        return {
            "NTFY_URL": "https://ntfy.example",
            "NTFY_CMD_TOPIC": "control-topic",
            "NTFY_VALID_USER": "operator",
            "NTFY_TOKEN": "",
            "FLEET_SECRET": secret,
            "FLEET_SECRET_PREVIOUS": "",
            "FLEET_SECRET_CREATED_DATE": str(now),
        }

    def test_stream_continues_from_malformed_line_to_valid_event(self):
        now = int(time.time())
        secret = "a" * 64
        host = socket.gethostname().split(".")[0]
        payload = create_signed_payload(secret, host, now, "valid-seed")
        event = {
            "event": "message",
            "username": "operator",
            "message": payload,
        }
        response = FakeResponse([b"[1,2]\n", json.dumps(event).encode("utf-8") + b"\n"])
        trigger = MagicMock()

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(
                listener,
                "load_config",
                return_value=self._listener_config(secret, now),
            ),
            patch.object(
                listener,
                "NonceStore",
                return_value=NonceStore(Path(tmp) / "nonces.json"),
            ),
            patch.object(listener.urllib.request, "urlopen", return_value=response),
            patch.object(listener, "trigger_upgrade_runner", trigger),
            patch.object(listener, "log_syslog"),
            patch.object(listener.time, "sleep", side_effect=SystemExit(0)),
            self.assertRaises(SystemExit),
        ):
            listener.run_listener("ignored", enforce_perms=False)

        trigger.assert_called_once_with()

    def test_per_line_exception_is_logged_and_does_not_stop_stream(self):
        response = FakeResponse([b"bad\n", b"good\n"])
        trigger = MagicMock()
        logs = []
        config = {
            "NTFY_URL": "https://ntfy.example",
            "NTFY_CMD_TOPIC": "control-topic",
            "NTFY_VALID_USER": "",
            "NTFY_TOKEN": "",
        }
        with (
            patch.object(listener, "load_config", return_value=config),
            patch.object(listener, "NonceStore", return_value=MagicMock()),
            patch.object(listener.urllib.request, "urlopen", return_value=response),
            patch.object(
                listener,
                "process_event",
                side_effect=[ValueError("bad event"), (True, "ok")],
            ),
            patch.object(listener, "trigger_upgrade_runner", trigger),
            patch.object(
                listener,
                "log_syslog",
                side_effect=lambda tag, msg, logs=logs: logs.append(msg),
            ),
            patch.object(listener.time, "sleep", side_effect=SystemExit(0)),
            self.assertRaises(SystemExit),
        ):
            listener.run_listener("ignored", enforce_perms=False)

        trigger.assert_called_once_with()
        self.assertTrue(any("continuing" in msg for msg in logs))

    def test_placeholder_acl_and_token_warn_at_startup(self):
        logs = []
        config = {
            "NTFY_URL": "https://ntfy.example",
            "NTFY_CMD_TOPIC": "control-topic",
            "NTFY_VALID_USER": "your-ntfy-username",
            "NTFY_TOKEN": "your-token-here",
        }
        with (
            patch.object(listener, "load_config", return_value=config),
            patch.object(listener, "NonceStore", return_value=MagicMock()),
            patch.object(listener.urllib.request, "urlopen", side_effect=SystemExit(0)),
            patch.object(
                listener,
                "log_syslog",
                side_effect=lambda tag, msg: logs.append(msg),
            ),
            self.assertRaises(SystemExit),
        ):
            listener.run_listener("ignored", enforce_perms=False)

        joined = "\n".join(logs)
        self.assertIn("publisher ACL is DISABLED", joined)
        self.assertIn("HMAC verification remains required", joined)
        self.assertIn("NTFY_TOKEN is the shipped placeholder", joined)

    def test_runner_timeout_kills_reaps_and_releases_lock(self):
        reaped = threading.Event()

        class FakeProc:
            pid = 4242
            returncode = -9

            def __init__(self):
                self.calls = []

            def communicate(self, *args, **kwargs):
                self.calls.append((args, kwargs))
                if "timeout" in kwargs:
                    raise subprocess.TimeoutExpired("runner", kwargs["timeout"])
                reaped.set()
                return ("", None)

        proc = FakeProc()
        popen = MagicMock(return_value=proc)
        killpg = MagicMock()
        logs = []
        with (
            patch.object(listener.subprocess, "Popen", popen),
            patch.object(listener.os, "killpg", killpg),
            patch.object(
                listener,
                "log_syslog",
                side_effect=lambda tag, msg: logs.append(msg),
            ),
        ):
            listener.trigger_upgrade_runner(timeout=0.25)
            self.assertTrue(reaped.wait(2))
            deadline = time.monotonic() + 2
            while True:
                if listener._upgrade_lock.acquire(blocking=False):
                    listener._upgrade_lock.release()
                    break
                if time.monotonic() >= deadline:
                    self.fail("upgrade lock was not released")
                time.sleep(0.01)

        self.assertEqual(proc.calls[0][1]["timeout"], 0.25)
        self.assertTrue(popen.call_args.kwargs["start_new_session"])
        killpg.assert_called_once_with(proc.pid, listener.signal.SIGKILL)
        self.assertTrue(any("killed and reaped" in msg for msg in logs))


class CryptoAndNonceTests(unittest.TestCase):
    def test_unsigned_table_and_both_signed_formats(self):
        now = int(time.time())
        secret = "d" * 64
        config = {
            "FLEET_SECRET": secret,
            "FLEET_SECRET_PREVIOUS": "",
            "FLEET_SECRET_CREATED_DATE": str(now),
        }
        for payload in (
            "apply_all_updates",
            "apply_updates",
            "apply_updates:host",
            "apply_updates_host",
            "apply_updates:",
            "apply_updates_",
            "apply_updates::",
        ):
            with self.subTest(payload=payload):
                valid, _reason = verify_payload(
                    payload, config, my_hostname="host", current_time=now
                )
                self.assertFalse(valid)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            five_part = create_signed_payload(secret, "host", now, "seed")
            valid, reason = verify_payload(
                five_part,
                config,
                my_hostname="host",
                nonce_store=NonceStore(root / "five.json"),
                current_time=now,
            )
            self.assertTrue(valid, reason)

            signature = compute_hmac(secret, "host", now)
            four_part = f"apply_updates:host:{now}:{signature}"
            valid, reason = verify_payload(
                four_part,
                config,
                my_hostname="host",
                nonce_store=NonceStore(root / "four.json"),
                current_time=now,
            )
            self.assertTrue(valid, reason)

    def test_array_secrets_are_cleanly_rejected(self):
        valid, reason = verify_payload(
            "apply_updates:h:1:2:3", {"FLEET_SECRET": ["x"]}, my_hostname="h"
        )
        self.assertFalse(valid)
        self.assertIn("FLEET_SECRET must be a string", reason)

        now = int(time.time())
        config = {
            "FLEET_SECRET": "secret",
            "FLEET_SECRET_PREVIOUS": ["x"],
            "FLEET_SECRET_CREATED_DATE": str(now),
        }
        valid, reason = verify_payload(
            f"apply_updates:h:{now}:seed:bad",
            config,
            my_hostname="h",
            current_time=now,
        )
        self.assertFalse(valid)
        self.assertIn("FLEET_SECRET_PREVIOUS must be a string", reason)

    def test_corrupt_nonce_store_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nonces.json"
            path.write_text("{not json", encoding="utf-8")
            store = NonceStore(path)
            with self.assertRaises(ValueError):
                store.load()

            now = int(time.time())
            secret = "b" * 64
            config = {
                "FLEET_SECRET": secret,
                "FLEET_SECRET_PREVIOUS": "",
                "FLEET_SECRET_CREATED_DATE": str(now),
            }
            payload = create_signed_payload(secret, "host", now, "seed")
            valid, reason = verify_payload(
                payload,
                config,
                my_hostname="host",
                nonce_store=store,
                current_time=now,
            )
            self.assertFalse(valid)
            self.assertIn("Replay protection unavailable", reason)

    def test_atomic_writes_fsync_file_and_parent_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch("updates_notify.storage.os.fsync") as fsync:
                atomic_write(root / "config.conf", "KEY=value\n")
                NonceStore(root / "nonces.json").save({"nonce": 1})
            self.assertEqual(fsync.call_count, 4)
            self.assertEqual(stat.S_IMODE((root / "config.conf").stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE((root / "nonces.json").stat().st_mode), 0o600)

    def test_thread_instances_consume_same_nonce_only_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nonces.json"
            barrier = threading.Barrier(3)
            results = []
            errors = []

            def consume():
                store = NonceStore(path)
                try:
                    barrier.wait()
                    results.append(store.consume("shared", int(time.time())))
                except (OSError, RuntimeError, TypeError, ValueError) as e:
                    errors.append(e)

            threads = [threading.Thread(target=consume) for _ in range(2)]
            for thread in threads:
                thread.start()
            barrier.wait()
            for thread in threads:
                thread.join(timeout=5)

            self.assertEqual(errors, [])
            self.assertEqual(sorted(results), [False, True])
            lock_path = path.with_name(f"{path.name}.lock")
            self.assertEqual(stat.S_IMODE(lock_path.stat().st_mode), 0o600)

    def test_processes_consume_same_nonce_only_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nonces.json"
            context = multiprocessing.get_context("fork")
            barrier = context.Barrier(2)
            queue = context.Queue()
            processes = [
                context.Process(
                    target=_consume_in_process,
                    args=(path, "shared", barrier, queue),
                )
                for _ in range(2)
            ]
            for process in processes:
                process.start()
            for process in processes:
                process.join(timeout=10)
                self.assertEqual(process.exitcode, 0)

            results = [queue.get(timeout=2) for _ in processes]
            self.assertEqual(sum(result is True for result in results), 1, results)
            self.assertEqual(sum(result is False for result in results), 1, results)


if __name__ == "__main__":
    unittest.main()
