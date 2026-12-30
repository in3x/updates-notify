# Specification & Runbook: `ntfy-config` Repository

This runbook instructs a Zed coding agent to construct the standalone **`ntfy-config`** repository from scratch under `/home/eric/Projects/ntfy-config`.

---

## 1. Architectural Role & Separation of Concerns

### Problem & Invariant
`updates-notify` is an operational client and notification pipeline. It must not duplicate the server installer, lifecycle manager, and configuration merger.

- **`ntfy-config` (This new repository)**: Sole owner of NTFY server management, APT/deb system installation, two-stage site configuration, user/token provisioning, and the daemon lifecycle.
- **Dual Operating Modes**:
  1. **Production / System Mode (`deploy.sh` / `--system`)**: Installs the official `ntfy` `.deb` package from `archive.ntfy.sh`, uses package-managed paths (`/etc/ntfy/server.yml`, `/var/lib/ntfy`, `/var/cache/ntfy`, and the package's `ntfy` systemd service), and applies site configuration overrides.
  2. **User / Test Mode (`admin/ntfy-manager.py` / `--test`)**: Manages unprivileged local instances inside `~/.local` for developer workstations, loopback testing, and test suites.

### Ownership & Test-Mode Contract
- `ntfy-config` and `updates-notify` remain independent repositories.
- Production `ntfy` is installed globally via the `archive.ntfy.sh` `.deb` package (with systemd) before `updates-notify` is installed.
- `updates-notify` consumes `ntfy-config` **only in test mode** to spin up, target, and tear down an isolated local `ntfy` instance.
- Test mode must isolate: binary/state dir (`~/.local/share/ntfy-config/test-instance/`), bind address (`127.0.0.1:<port>`), PID file, and SQLite DBs; it must never modify `/etc/ntfy` or touch the system `ntfy` service.

---

## 2. Target Repository Topology

```text
/home/eric/Projects/ntfy-config/
├── README.md
├── AGENTS.md                          # Symlinked or copied project engineering standards
├── deploy.sh                          # Production deployment script (APT / deb system mode)
├── admin/
│   ├── ntfy-manager.py               # Unified management CLI (install, setup, shutdown, status, config, destroy)
│   └── site-profile.sh               # Two-stage site configuration generator (conf/ -> site-conf/<site>/)
├── conf/
│   └── server.yml.example            # Canonical upstream server configuration template
├── site-conf/                         # Concrete site configurations (gitignored or committed per site)
│   └── .gitkeep
├── units/
│   └── ntfy.service.d/               # Systemd drop-in override templates (do not replace package unit)
│       └── override.conf.example
├── tests/
│   └── test_ntfy_manager.py          # Unit & CLI tests for ntfy-manager
└── .gitignore
```

---

## 3. Core Component Specifications

### A. Unified CLI: `admin/ntfy-manager.py`
Executable Python 3.9+ script using standard library only (`urllib.request`, `tarfile`, `hashlib`, `subprocess`, `argparse`, `shutil`, `signal`, `json`).

#### Mandatory Mode Declaration & Config Path Resolution
To eliminate ambiguity between production system daemons and local test daemons, commands must **strictly require** an explicit, mutually exclusive mode flag: either `--test` (alias `--user`) OR `--system`.

- **Strict Invariant**: There is NO implicit default mode. An invocation without either `--test` or `--system` must fail with an informative usage error:
  ```python
  mode_group = parser.add_mutually_exclusive_group(required=True)
  mode_group.add_argument(
      "--test",
      "--user",
      dest="mode",
      action="store_const",
      const="test",
      help="Operate in unprivileged user/test mode (~/.local)",
  )
  mode_group.add_argument(
      "--system",
      dest="mode",
      action="store_const",
      const="system",
      help="Operate in production system mode (/etc/ntfy, /usr/local)",
  )
  ```
- **Default Config Resolution by Mode**:
  - In `--test` mode: Automatically resolves to `~/.local/share/ntfy-config/test-instance/server.yml`.
  - In `--system` mode: Automatically resolves to `/etc/ntfy/server.yml`.
- **Custom Config Override**: Operators may pass `-c` / `--config <path>` to override the mode default, but are never forced to supply it when using standard paths.
- **Internal Subcommand Isolation**: Whenever `ntfy-manager.py` calls external `ntfy` commands (`user add`, `token add`, `access`), it must automatically pass `-c <resolved_config>` and set `NTFY_CONFIG_FILE=<resolved_config>` in the environment so user-mode runs never fall back to `/etc/ntfy/server.yml`.

#### Subcommands:

1. **`install`** (binary management):
   - Requires `--test` OR `--system`.
   - Detects architecture (`x86_64` $\rightarrow$ `amd64`, `aarch64` $\rightarrow$ `arm64`).
   - Fetches latest release metadata from `https://api.github.com/repos/binwiederhier/ntfy/releases/latest`.
   - Downloads official `checksums.txt` and verifies SHA-256 of `ntfy_<version>_linux_<arch>.tar.gz`.
   - **Tarball Extraction Guard**: Extracts using `tf.extractall(work, filter="data")` on Python 3.12+ (with fallback for older Python versions) to prevent path traversal and silence deprecation warnings.
   - Extracts binary to `~/.local/bin/ntfy` (when `--test` is specified) or `/usr/local/bin/ntfy` (when `--system` is specified).
   - Uses `conf/server.yml.example` as the reference template and saves an upstream snapshot to `server.yml.upstream`.
   - Idempotent: Skips download if current installed version matches target version (override with `-f`/`--force`).

2. **`setup` (alias `start`)**:
   - Requires `--test` OR `--system`.
   - Ensures binary is present for the requested mode (auto-installs if missing).
   - Flags: `--port` (default `2586` for test), `-c`/`--config`, `--json` (in test mode).
   - **Order of Operations**:
     1. Generates `server.yml` with port binding (`127.0.0.1:<port>` for test).
     2. Launches background process `ntfy serve -c <resolved_config>`, writes PID to `ntfy.pid`, logs to `ntfy.log`.
     3. Polls `http://127.0.0.1:<port>/v1/health` until HTTP 200 OK.
     4. **User & Token Provisioning (After Server Start)**: Only after `/v1/health` confirms the server is running (which initializes the SQLite `user.db` schema), executes:
        ```bash
        NTFY_PASSWORD=test-password-123 ntfy user add -c <resolved_config> --role=admin --ignore-exists eric@in3x.io
        ntfy token add -c <resolved_config> --label=test-token eric@in3x.io
        ```
     5. In `--test` mode, writes `test.env` (mode `0600`) exporting:
        ```bash
        export NTFY_TEST_URL="http://127.0.0.1:<port>"
        export NTFY_TEST_PORT="<port>"
        export NTFY_TEST_USER="eric@in3x.io"
        export NTFY_TEST_TOKEN="tk_..."
        export NTFY_TEST_PID="<pid>"
        ```
     6. If `--json` is passed, outputs a single machine-readable JSON object and suppresses human tables:
        ```json
        {
          "base_url": "http://127.0.0.1:2586",
          "port": 2586,
          "pid": 12345,
          "state_dir": "/home/eric/.local/share/ntfy-config/test-instance",
          "user": "eric@in3x.io",
          "token": "tk_...",
          "env_file": "/home/eric/.local/share/ntfy-config/test-instance/test.env"
        }
        ```
     7. If `--json` is omitted, prints structured human connection table.

3. **`shutdown` (alias `stop`)**:
   - Requires `--test` OR `--system`.
   - In `--test` mode: Reads PID from PID file, sends `SIGTERM`, waits up to 5 seconds for clean exit, falls back to `SIGKILL`, and cleans up PID file.
   - In `--system` mode: Executes `systemctl stop ntfy`.

4. **`status`**:
   - Requires `--test` OR `--system`.
   - In `--test` mode: Inspects user binary, test PID, running state, and `/v1/health` response.
   - In `--system` mode: Inspects system binary, `systemctl is-active ntfy`, and `/v1/health` response.
   - Returns exit code 0 if healthy, 1 if stopped or unresponsive.

5. **`config`**:
   - Requires `--test` OR `--system`.
   - Compares the resolved active `server.yml` against `conf/server.yml.example` and `server.yml.upstream`.
   - Warns about deprecated/removed keys and reports newly available upstream keys.

6. **`destroy` (aliases `clean`, `cleanup`)**:
   - Requires `--test` OR `--system`.
   - In `--test` mode:
     - Shuts down test daemon if running.
     - Default: Removes binary and runtime databases/logs/tokens (`cache.db*`, `user.db*`, `ntfy.pid`, `ntfy.log`, `test.env`), but **preserves `server.yml`**.
     - Flag `--all` / `--purge`: Completely purges the entire test state directory and all local test configuration files.
   - In `--system` mode:
     - Prompts for confirmation before stopping system service and removing `/etc/ntfy` data.

---

### B. Two-Stage Site Configuration (`admin/site-profile.sh` & `conf/`)
Follows the `site-conf-pattern`:
1. `conf/server.yml.example`: Canonical template with sensible defaults.
2. `admin/site-profile.sh <site>`:
   - Takes `<site>` as CLI argument `$1`, or presents an interactive selection menu if omitted.
   - Stage 1: Initializes or updates `site-conf/<site>/server.yml` from `conf/server.yml.example`, preserving site-specific secrets and custom overrides.

---

### C. System Deployment (`deploy.sh`)
Root/system deployment runner for Debian/Ubuntu using the official APT repository:
1. **Architecture & Pre-flight**:
   - Verifies root/sudo privileges.
   - Dynamically resolves architecture:
     ```bash
     ARCH="$(dpkg --print-architecture)"
     ```
2. **APT Repository & Keyring Setup**:
   - Configures `/etc/apt/keyrings/ntfy.gpg` and `/etc/apt/sources.list.d/ntfy.list`:
     ```bash
     install -d -m 0755 /etc/apt/keyrings
     curl -fsSL https://archive.ntfy.sh/apt/pubkey.gpg | gpg --dearmor -o /etc/apt/keyrings/ntfy.gpg
     echo "deb [arch=${ARCH} signed-by=/etc/apt/keyrings/ntfy.gpg] https://archive.ntfy.sh/apt/ * *" > /etc/apt/sources.list.d/ntfy.list
     ```
3. **Package Installation & Port 80 Collision Handling**:
   - Runs `apt-get update` and `apt-get install -y ntfy`.
   - Lets the package's default systemd unit attempt normal startup on port 80.
   - **Port Collision Check**:
     If `systemctl is-active ntfy` fails because port 80 is already occupied (e.g. by nginx, caddy, or another service):
     - Automatically creates a drop-in override `/etc/systemd/system/ntfy.service.d/override.conf`:
       ```ini
       [Service]
       ExecStart=
       ExecStart=/usr/bin/ntfy serve --listen-http :8080
       ```
     - Runs `systemctl daemon-reload` and `systemctl restart ntfy`.
     - Logs a clear warning to the operator:
       ```text
       [!] Warning: Port 80 was occupied. Applied systemd override to port 8080 (/etc/systemd/system/ntfy.service.d/override.conf).
           Configure a reverse proxy / gateway filter if public port 80/443 ingress is desired.
       ```
4. **Site Configuration Merge**:
   - Merges `site-conf/<site>/server.yml` into `/etc/ntfy/server.yml` (mode `0600 root:ntfy` or `root:root`).
   - Restarts `ntfy` and verifies `systemctl is-active ntfy` and `http://127.0.0.1:<port>/v1/health`.

---

## 4. Execution Steps for the Building Agent

1. **Initialize Repository**:
   ```bash
   mkdir -p /home/eric/Projects/ntfy-config
   cd /home/eric/Projects/ntfy-config
   jj git init
   ```
2. **Scaffold Structure**:
   Create `admin/`, `conf/`, `site-conf/`, `units/ntfy.service.d/`, and `tests/`. Add `site-conf/*` (except `!.gitkeep`) to `.gitignore`.
3. **Implement Scripts**:
   - Author `admin/ntfy-manager.py` (`chmod 0755`) adhering strictly to standard library purity.
   - Author `conf/server.yml.example`.
   - Author `admin/site-profile.sh` and `deploy.sh`.
   - Author `units/ntfy.service.d/override.conf.example`.
4. **Validation**:
   - Lint with `/home/eric/.local/bin/ruff check admin tests`.
   - Format with `/home/eric/.local/bin/ruff format admin tests`.
   - Run `unittest` against `tests/test_ntfy_manager.py` using isolated temp dirs.
   - Test mode failure without explicit flag: Execute `./admin/ntfy-manager.py setup` with no flags, assert exit status != 0 and usage error requiring `--test` or `--system`.
   - Execute `./admin/ntfy-manager.py install --test` and `./admin/ntfy-manager.py setup --test --json`.
   - Verify `http://127.0.0.1:2586/v1/health` responds HTTP 200.
   - Verify `test.env` exports correct variables and mode is `0600`.
   - Execute `./admin/ntfy-manager.py status --test`.
   - Execute `./admin/ntfy-manager.py shutdown --test`.
   - Execute `./admin/ntfy-manager.py destroy --test` (and verify config preservation).
   - Execute `./admin/ntfy-manager.py destroy --test --all`.
5. **VCS Record**:
   - Execute `jj describe -m "Initial scaffold: standalone ntfy-config repository"`
   - Execute `jj new`
   - Execute `jj bookmark set main -r @-`
