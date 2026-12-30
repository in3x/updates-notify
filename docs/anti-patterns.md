# Good Ideas That Really Aren't (Anti-Patterns & Architectural Decisions)

This document captures design discussions, architectural proposals, and seemingly good ideas that were evaluated, tested against real-world operations, and intentionally rejected.

Documenting rejected proposals prevents future developers, maintainers, and AI agents from re-litigating settled trade-offs or introducing well-intentioned changes that compromise simplicity, security, or reliability.

---

## 1. Configurable Per-Alert Topic Mappings

### The Proposal
Instead of hardcoding alerts into three fixed channels (`ALERTS`, `REBOOT`, `CONTROL`), allow administrators to configure per-event topic variables in `99-local.conf` (e.g., `TOPIC_SYSTEMD_FAILURE`, `TOPIC_BOOT_SUCCESS`, `TOPIC_REBOOT_DEFERRED`, `TOPIC_PENDING_UPDATES`).

### Why It Sounded Good
- **Maximum Granularity**: Operators could split individual events into separate NTFY topics (e.g. routing post-boot audit logs into a compliance channel).
- **Muting Unwanted Alerts**: Operators could silence noisy warnings (like `reboot deferred`) by leaving a specific event variable empty.
- **Custom Flexibility**: Allowed power users to define any routing topology they wanted without editing scripts.

### Why It's Actually a Bad Idea

1. **Breaks the "Observer vs. Admin" Security Boundary**:
   The 3-channel architecture enforces a strict security wall:
   - Observers on `...-alerts` see notifications but **never** see or receive action triggers.
   - Interactive root action buttons (`[🚀 Apply Updates]`) exist **exclusively** on `...-control`.
   If per-event routing were configurable, an administrator or automated script could inadvertently route pending update notifications to an observer channel. This would leak cryptographically signed root action triggers to unauthorized devices. Keeping routing hardcoded in the scripts guarantees that action buttons can *never* leak outside the Control topic.

2. **Configuration Bloat & Fragility**:
   Instead of configuring 3 topic URLs and a token, `99-local.conf` would balloon by 8–12 additional variables. Every added variable increases cognitive load, surface area for typos, and the likelihood of silently dropped alerts.

3. **Cognitive Debt for AI Agents & Human Operators**:
   When routing is fragmented across dozens of override variables, both human operators and LLM coding agents lose confidence in how an alert is routed. Troubleshooting requires tracing through multiple layers of fallback code to determine which variable took precedence.

4. **Listener-Publisher Topic Drift**:
   The background daemon (`remote-update-listener.service`) must listen on the exact same topic where action buttons are published. Allowing independent topic variables for the action button and the listener creates a coupling trap where a configuration typo completely breaks remote updates.

5. **Upgrades Become Unreliable**:
   `deploy.sh` maintains a safe configuration merge engine. Reconciling a matrix of 12+ per-event override variables between upstream templates and existing site configurations dramatically increases diff noise and merge conflicts.

### The Better Solution
**An Authoritative 3-Topic Contract:**
The codebase adheres strictly to an immutable 3-topic registry:
- **`NTFY_ALERTS_TOPIC`**: All failures, emergencies, crashes, and Healthchecks watchdog down events (Observer Stream).
- **`NTFY_REBOOT_TOPIC`**: All restart lifecycle events (scheduled reboots, deferrals, boot success confirmations).
- **`NTFY_CONTROL_TOPIC`**: All update notifications, digests, action buttons, and remote listener traffic.

If an operator wants fine-grained filtering (e.g., muting `reboot deferred` notices or highlighting only specific servers), they leverage **NTFY's native client-side filters** (filtering by priority, host tag `[hostname]`, or title regex) directly on their mobile device or desktop app. The server code remains simple, robust, and deterministic.

---

## 2. Dynamic Version Fallback Guessing on RHEL

### The Proposal
When determining the major release of an Enterprise Linux host (`rpm -E %rhel`), default to version `9` if macro evaluation returns empty or fails (e.g. `rhel_ver="${rhel_ver:-9}"`).

### Why It Sounded Good
- Avoided crashing the installer on minimal environments where RPM macro expansion might be absent.
- Provided a "graceful" best-effort installation.

### Why It's Actually a Bad Idea
- **Cross-Version Repository Pollution**: RHEL 10 and RHEL 9 have incompatible repository channels (CRB 10 vs 9, EPEL 10 vs 9). Guessing version `9` on a RHEL 10 node installs incorrect EPEL release RPMs, pointing the system to packages compiled against older glibc/kernel ABIs.
- **Package Manager Breakage**: RHEL 10 uses DNF 5 and removes `dnf-automatic` and `dnf-utils` entirely. If the installer assumes RHEL 9, it attempts to install obsolete packages, crashing the installation midway and leaving half-configured state.

### The Better Solution
**Fail Fast with Clear Diagnostics:**
Read the major version cleanly from `/etc/os-release` (`VERSION_ID`), validate that it is an unambiguous positive integer (`^[0-9]+$`), and halt immediately with an actionable error if the OS version cannot be verified. Never guess operating system releases.

---

## 3. Embedding Secrets in Public Topic Names

### The Proposal
Derive the public NTFY topic name directly from the local cryptographic secret (`FLEET_SECRET`) to ensure unique, unguessable URLs.

### Why It Sounded Good
- Reduced the number of generated secrets to a single value.
- Guaranteed that every topic name was cryptographically unique.

### Why It's Actually a Bad Idea
- **Public vs. Private Exposure**: Topic names are visible in plaintext URLs, HTTP reverse-proxy logs, browser histories, and push notification payloads.
- **Compromising the Signing Key**: If the topic name contains or is derived from `FLEET_SECRET`, anyone observing network traffic immediately gains the private key needed to forge HMAC-SHA256 update commands.

### The Better Solution
**Complete Cryptographic Separation:**
`generate-topic.sh` generates two independent, unrelated values:
- A high-entropy public topic namespace for message routing (`<16-hex>-<group>-<subtopic>`).
- An isolated 256-bit private key (`FLEET_SECRET`) locked down with `chmod 0600 root:root` that is never transmitted, exposed in URLs, or derived from topic strings.

---

## 4. Hierarchical Subtopics with Slashes in NTFY

### The Proposal
Use forward slashes in topic names to represent nested subtopics under a group namespace (e.g., `https://ntfy.sh/<hex>-<group>/alerts` or `/control`).

### Why It Sounded Good
- Followed intuitive directory/REST-style hierarchical naming.
- Visual clarity when organizing groups and subtopics.

### Why It's Actually a Bad Idea
- **NTFY API Routing Conflict**: NTFY treats the URL path following the topic name as HTTP API endpoints (such as `/json`, `/raw`, `/sse`, `/auth`). Topic names containing slashes disrupt endpoint parsing on NTFY servers.
- **Flat Namespace Constraint**: NTFY strictly requires topic names to be flat strings consisting solely of alphanumeric characters, hyphens (`-`), and underscores (`_`), with a maximum length of 64 characters.

### The Better Solution
**Prefix-Based Flat Topics (`<16_hex>-<group>-<subtopic>`):**
Use hyphens to separate the random hex prefix, system group name, and subtopic suffix (`-alerts`, `-reboot`, `-control`). Validate at generation and migration time that the total length never exceeds 64 characters (`validate_topic_name`).

---

## 5. Restricting Third-Party Authentication Usernames to Hostname/Identifier Regexes

### The Proposal
Reuse the generic identifier regular expression (`^[a-zA-Z0-9._-]+$`) used for system group names and config keys to validate publisher usernames (`NTFY_VALID_USER`).

### Why It Sounded Good
- Code reuse: avoids defining multiple validation functions or regex patterns.
- Keeps names alphanumeric and clean.

### Why It's Actually a Bad Idea
- **Upstream Identity Mismatch**: Third-party authentication systems frequently allow email addresses or special identifier characters as usernames. In NTFY, upstream defines `allowedUsernameRegex = ^[-_.+@a-zA-Z0-9]+$`. An operator registering on an NTFY server with `user@domain.com` or `user+tag@domain.com` is legitimately authenticated by the server with that exact username.
- **False Rejections**: Conflating internal variable/topic naming constraints with external identity formats causes spurious deployment failures during interactive setup (`deploy.sh`), preventing authenticated operators from completing installation.

### The Better Solution
**Domain-Specific Identity Validators (`validate_username` vs `validate_identifier`):**
Separate internal namespace validation (`validate_group_name`, `validate_identifier`) from external platform identity validation (`validate_username`), matching the exact regex used by the upstream service (`^[-_.+@a-zA-Z0-9]+$`).

---

## 6. Embedding Full Server Packaging into Client Pipelines

### The Proposal
Embed complete server installation, APT `.deb` package configuration, and systemd service management directly into client consumer repositories like `updates-notify`.

### Why It Sounded Good
- "One repo does everything": developers can set up the server and client from a single codebase.

### Why It's Actually a Bad Idea
- **Violates Separation of Concerns**: `updates-notify` is an operational client and notification dispatcher. Bundling server packaging clutters the client codebase with unrelated server dependencies, APT repositories, and system service units.
- **Requires Root Privileges for Development/Testing**: Full server packaging requires `sudo` / `root` to install system packages and open ports, complicating local development and CI testing.
- **Code Duplication Across Fleets**: Every tool in a fleet needing an NTFY server would end up reinventing or copying the server installer.

### The Better Solution
**Dedicated Appliance Repository + Unprivileged Local Test Daemon:**
1. A dedicated repository (`ntfy-config`) owns production server packaging (`deploy.sh`), APT repositories, systemd units, and two-stage site profiles (`site-conf/<site>/server.yml`).
2. Client repositories maintain only a lightweight, unprivileged test manager (`admin/ntfy-test.py`) that operates strictly inside `~/.local` on a loopback port, avoiding any system modifications.

---

## 7. Implicit Operating Modes on Multi-Context Tools

### The Proposal
Allow management tools that operate in multiple contexts (e.g. production system mode vs. local test mode) to implicitly infer or default their mode based on whether the script runs as root or whether `/etc` exists.

### Why It Sounded Good
- Saves typing a flag like `--system` or `--test`.

### Why It's Actually a Bad Idea
- **Accidental State Mutation**: An operator intending to test locally could accidentally mutate production system configuration or trigger production systemd service restarts if the tool guesses "system mode".
- **Cryptic Permission Failures**: An unprivileged run that guesses system mode fails with `Permission denied` when it should have operated cleanly in `~/.local`.

### The Better Solution
**Mandatory, Mutually Exclusive Mode Flags:**
Require an explicit `--system` or `--test` flag on all operational commands with no implicit fallback. Each mode resolves its own sensible default paths (e.g. `/etc/ntfy/server.yml` for system, `~/.local/share/.../server.yml` for test), ensuring deterministic, zero-magic execution.

---

## 8. Relying on Upstream Pub/Sub Brokers to Forward Client Identity for Host-Side Authorization

### The Proposal
Require that every command received over an NTFY pub/sub JSON event stream contain a `"username"` field, and have the host-side listener reject any incoming event where `payload.get("username")` does not match `NTFY_VALID_USER`.

### Why It Sounded Good
- It felt like "defense-in-depth": restricting remote action triggers to a specific authorized NTFY username on both the server gateway and the host listener.
- It matched artificial mock tests where test payloads manually injected `{"username": "authorized_operator"}`.

### Why It's Actually a Bad Idea
- **Upstream Identity Suppression**: Upstream NTFY intentionally suppresses client identity and sender IP addresses from subscriber JSON event streams (`User string json:"-"` and `Sender netip.Addr json:"-"` in `heckel.io/ntfy/v2/model`). By design, legitimate subscribers on `/<topic>/json` receive `username: null`.
- **False Rejections (Broken Production)**: Setting `NTFY_VALID_USER` to any real username causes the listener to reject 100% of authentic action button clicks from the NTFY web UI and mobile apps with `SECURITY VIOLATION: Unauthorized publisher 'None'`.
- **Security Theater**: Even if a pub/sub broker forwarded an unauthenticated string attribute like `"username": "user"`, verifying an unsigned JSON string on an untrusted channel provides zero cryptographic authenticity. Anyone capable of publishing to the topic could simply forge the string.

### The Better Solution
**Broker-Side Gateway ACLs + Host-Side Cryptographic HMAC Verification:**
1. **Layer 1 (Gateway Access Control)**: Enforce publisher permissions at the NTFY server edge (`ntfy access <user> <topic> write-only`), rejecting unauthorized publishers with HTTP 401/403 before messages are broadcast.
2. **Layer 2 (Zero-Trust Cryptographic Payload Verification)**: The host listener relies on 256-bit HMAC-SHA256 signatures (`FLEET_SECRET`), single-use nonces (`consumed_nonces.json`), 24-hour expiration TTLs, and explicit host-tag targeting.
3. If an upstream proxy or broker explicitly forwards a verified username attribute, the listener validates it; if omitted (standard upstream NTFY behavior), it relies on the cryptographic HMAC signature to prove authenticity.

---

## 9. Using 24-Hour TTLs on Action Buttons That Alter Machine Power State

### The Proposal
Use the same standard 24-hour expiration window (`TTL=86400s`) for power management action buttons (e.g. `[⚠️ Force Reboot]`) as used for routine package update digests.

### Why It Sounded Good
- Simplicity: reuses the single canonical TTL constant across all signed payloads.
- Ensures the button doesn't prematurely expire if the operator is busy.

### Why It's Actually a Bad Idea
- **The "Zombie Button" Danger**: A deferred reboot notification sent at 02:00 AM remains cryptographically valid until 02:00 AM the next day. An operator checking their phone at 2:00 PM during business hours can accidentally tap the stale notification, instantly rebooting a live production node mid-day.
- **State Drift**: By the time an operator taps a 12-hour-old reboot button, the system state may have completely changed (e.g. an unattended upgrade is running, or critical tasks started).

### The Better Solution
**Ephemeral Power Management Lifecycles (10–15 Minute Max TTL):**
Power state alteration buttons must be short-lived (10–15 minutes max, matching the active retry cycle). If not clicked within that narrow window, the token self-invalidates, preventing accidental disruption during later operational hours.

---

## 10. Using Tight (<15 Min) Mobile Push Countdowns for Safety-Critical Abort Windows

### The Proposal
Schedule an aggressive 5-minute countdown (`shutdown -r +5`) and push a `[🛑 Cancel Reboot]` action button to the operator's mobile notification drawer so they can stop it if needed.

### Why It Sounded Good
- Keeps maintenance reboots fast and snappy.
- Gives the operator an "undo" off-ramp.

### Why It's Actually a Bad Idea
- **Mobile Push Latency & Doze Modes**: Mobile OS battery management (Android Doze, APNs throttling, local polling delays) frequently delays notification display by 1 to 3 minutes.
- **The Panic Window**: An "undo" button that arrives at minute 3:30 of a 5-minute window leaves the operator with under 90 seconds to unlock their phone, locate the alert, and tap the button.
- **Race with Service Teardown**: In the final minute of a `shutdown` sequence, systemd begins killing user units, including the remote listener daemon itself. A cancellation tap sent during late shutdown stages will be dropped.

### The Better Solution
**15-Minute Minimum Remote Grace Windows or Automated In-Window Reboots:**
For remote cancellation workflows, provide a minimum of **15 minutes** (`shutdown -r +15`). Even better, automate in-window reboots using intelligent idle detection (`logind` session classes) so manual override buttons aren't required at 3:00 AM in the first place.

---

## 11. Exposing Action or Delay Links via Terminal `wall` Broadcasts to Unprivileged Users

### The Proposal
Include interactive delay links or action trigger tokens in system-wide terminal `wall` messages so logged-in users can tap to postpone a pending reboot.

### Why It Sounded Good
- Courtesy: gives active users an easy way to say "wait, I'm working here, don't reboot yet."

### Why It's Actually a Bad Idea
- **Privilege Escalation & Denial of Service**: Any unprivileged local user, automated cron job, or compromised service account reading the PTY stream can extract the link and delay security patches indefinitely, denying critical security reboots.
- **Token Leakage**: Broadcasting control URLs or signed action tokens across all active pseudoterminals exposes privileged management tokens to every local process on the machine.
- **Pervasive Silencing**: Most modern desktop terminal emulators default to `mesg n`, meaning `wall` broadcasts are dropped silently anyway.

### The Better Solution
**Privilege-Gated Control Feeds & Strict Daemon Locks:**
Keep interactive triggers strictly within authenticated admin channels (`NTFY_CONTROL_TOPIC`). Users on the host prevent reboots through approved programmatic locks (e.g. systemd inhibitors, active non-idle `logind` sessions, or registered lock files), never via exposed interactive broadcast URLs.
