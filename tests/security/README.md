# Security & Adversarial Test Suite

This directory contains defensive regression tests, parser fuzzing harnesses, and concurrency stress tests for the `updates-notify` pipeline.

---

## Execution Environment & Sandbox Isolation

> **CRITICAL ENVIRONMENT NOTICE:**  
> This adversarial test suite is designed and authorized solely for execution inside an isolated, disposable virtual machine sandbox (e.g. `<sacrificial-vm-host>`) or an unprivileged local loopback container.
>
> - **Loopback-Only Defaults:** All network assertions bind exclusively to `127.0.0.1` or ephemeral local sockets. No external endpoints are contacted.
> - **Zero Destructive Payloads:** Command-injection and parser fuzzing canaries are benign and strictly scoped to temporary scratch directories (`touch "$CANARY_DIR/..."`). Destructive commands (`rm`, `dd`, fork bombs, reverse shells) are strictly prohibited.
> - **Explicit Opt-In Gate:** The test runner automatically skips this suite unless the `RUN_ADVERSARIAL_TESTS=1` environment variable is explicitly set.

---

## Running the Suite

### 1. Default Behavior (Opted Out)
Without the gate variable, routine test discovery cleanly skips this suite:
```bash
python3 -m unittest discover -s tests -v
# tests/security/test_adversarial.py ... skipped
```

### 2. Explicit Execution (Opted In)
To run the full security and adversarial test suite on `<sacrificial-vm-host>` or local developer loopback:
```bash
RUN_ADVERSARIAL_TESTS=1 python3 -m unittest discover -s tests -v
```

Or run the security suite directly:
```bash
RUN_ADVERSARIAL_TESTS=1 python3 -m unittest tests.security.test_adversarial -v
```

Or via the test manager:
```bash
./admin/ntfy-test.py test -v
```

---

## Security Invariants Tested

The suite verifies four core security boundaries:

1. **Cryptographic Tamper Resistance (`AdversarialPayloadTests`)**:
   - Bit-flip sensitivity in 64-character HMAC digests and random seeds.
   - Fail-closed rejection of malformed token structures, extra fields, and command mismatches.
   - Strict 24-hour expiration TTL enforcement (`now - 86401s` rejected).
   - Strict 300-second future drift tolerance boundary enforcement.
   - Non-canonical timestamp parsing rejection (`+123`, `0123`, decimals, scientific notation).
   - Safe fail-closed error handling when `FLEET_SECRET` is non-string or malformed.
   - Event processor rejection of invalid JSON, non-dict payloads, and non-string messages.

2. **Replay Attack Prevention (`AdversarialNonceReplayTests`)**:
   - `NonceStore` persistent disk store prevents re-use of consumed nonces inside the 24-hour window.
   - Immediate and delayed duplicate command submissions are rejected.
   - Expired nonces (>24h) fail closed on timestamp evaluation and are purged on store compaction.

3. **Inert Configuration Parser Immunity (`AdversarialConfigParserFuzzTests`)**:
   - `parse_inert_line` fuzzed with subshell executions (`$()`, `` `...` ``), pipelines, and redirects.
   - Proves zero shell commands are executed (canary markers never created).
   - Fuzzed with unterminated quotes, mixed single/double quotes, escape sequences, and inline comments.

4. **Concurrency & Load Contention (`AdversarialConcurrencyAndStressTests`)**:
   - 30 concurrent threads competing to consume the exact same nonce; verifies file-level locks permit exactly 1 success and 29 replay rejections.
   - 20 concurrent runner triggers during active upgrade lock contention; verifies duplicate executions are safely dropped without deadlock.
   - 500-event rapid-fire load barrage (mixed malformed JSON, oversized payloads, tampered signatures) processed without memory leaks or crashes.
