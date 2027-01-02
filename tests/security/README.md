# Defensive Security Regression Suite

This directory contains defensive regression tests, property-based input sanitization harnesses, and concurrency stress tests for the `updates-notify` pipeline.

---

## Execution Environment & Sandbox Isolation

> **CRITICAL ENVIRONMENT NOTICE:**  
> This defensive regression test suite is designed and authorized solely for execution against an isolated, disposable virtual machine sandbox (`<sacrificial-vm-host>`) or an unprivileged local loopback environment.
>
> - **Mandatory Target VM & Liveness Gate:** A named target VM must be configured via `target-switch` (or `$TARGET_HOST`) and pass an active SSH reachability check before execution.
> - **Zero Destructive Payloads:** Command substitution and boundary validation canaries are benign and strictly scoped to temporary scratch directories on `<sacrificial-vm-host>` (`touch "$CANARY_DIR/..."`). Destructive commands are strictly prohibited.
> - **Explicit Opt-In Gate:** The test runner automatically skips this suite unless the `RUN_SECURITY_TESTS=1` (or `RUN_ADVERSARIAL_TESTS=1`) environment variable is explicitly set.

---

## Running the Suite

### 1. Default Behavior (Opted Out)
Without `RUN_SECURITY_TESTS=1`, routine test discovery cleanly skips this suite:
```bash
python3 -m unittest discover -s tests -v
# tests/security/test_hardening.py ... skipped
```

### 2. Explicit Execution (Opted In on `<sacrificial-vm-host>`)

1. Select your disposable sandbox VM via `target-switch` and verify reachability:
   ```bash
   target-switch <sacrificial-vm-host>
   ```

2. Run the suite via the test manager from WSL:
   ```bash
   RUN_SECURITY_TESTS=1 ./admin/ntfy-test.py test -v
   ```

3. Or invoke unittest directly over SSH on `<sacrificial-vm-host>`:
   ```bash
   ssh "$TARGET_HOST" "cd /home/ubuntu/Projects/updates-notify && RUN_SECURITY_TESTS=1 python3 -m unittest tests.security.test_hardening -v"
   ```

---

## Defensive Invariants Tested

The suite verifies four core security boundaries:

1. **Cryptographic Tamper Resistance (`SecurityTamperResistanceTests`)**:
   - Bit-flip sensitivity in 64-character HMAC digests and random seeds.
   - Fail-closed rejection of malformed token structures, extra fields, and command mismatches.
   - Strict 24-hour expiration TTL enforcement (`now - 86401s` rejected).
   - Strict 300-second future drift tolerance boundary enforcement.
   - Non-canonical timestamp parsing rejection (`+123`, `0123`, decimals, scientific notation).
   - Safe fail-closed error handling when `GROUP_SECRET` is non-string or malformed.
   - Event processor rejection of invalid JSON, non-dict payloads, and non-string messages.

2. **Token Replay Prevention (`SecurityNonceReplayTests`)**:
   - `NonceStore` persistent disk store prevents re-use of consumed nonces inside the 24-hour window.
   - Immediate and delayed duplicate command submissions are rejected.
   - Expired nonces (>24h) fail closed on timestamp evaluation and are purged on store compaction.

3. **Inert Configuration Parser Immunity (`SecurityConfigParserFuzzTests`)**:
   - `parse_inert_line` property fuzzing with subshell syntax (`$()`, `` `...` ``), pipelines, and redirects.
   - Proves zero shell commands are executed (canary markers never created).
   - Fuzzed with unterminated quotes, mixed single/double quotes, escape sequences, and inline comments.

4. **Concurrency & Load Contention Resilience (`SecurityConcurrencyStressTests`)**:
   - 30 concurrent threads competing to consume the exact same nonce; verifies file-level locks permit exactly 1 success and 29 replay rejections.
   - 20 concurrent runner triggers during active upgrade lock contention; verifies duplicate executions are safely dropped without deadlock.
   - 500-event rapid load barrage (mixed malformed JSON, oversized payloads, tampered signatures) processed without memory leaks or crashes.
