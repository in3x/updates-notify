#!/usr/bin/env bash
set -euo pipefail

# 1. REGISTER BOOTSTRAP TRAP BEFORE ANY SOURCING OR PATH EXPANSION
trap 'echo "Fatal: Deploy script failed on line $LINENO" >&2; exit 1' ERR

# Non-interactive mode (set by remote deploy): overwrite differing files instead
# of prompting, and read answers from $1=group only.
ASSUME_YES=0

# Detect repository root directory
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

show_help() {
    cat <<EOF
Usage:
  Local deploy (run ON the managed machine, as root):
    sudo $0 [--yes] <system-group-name>

  --yes / -y   non-interactive: overwrite differing files automatically
               (remote deploys always pass this)

  Remote deploy (run on the WORKSTATION; target just needs SSH + passwordless sudo):
    $0 <system-group-name> [user@]target-host

  Read-only remote config inspection (workstation side):
    $0 <system-group-name> --fetch-config [user@]target-host   # save remote 99-local.conf as <local-profile>.remote
    $0 <system-group-name> --diff-config  [user@]target-host   # diff remote vs local 99-local.conf

Remote deploy syncs this repository to ~/Projects/updates-notify on the target
(rsync, excluding .git/.jj) and then runs 'sudo ./deploy.sh <group>' there over SSH.
The on-disk config on the target (/etc/conditional-reboot.conf.d/99-local.conf) stays
authoritative: the site profile is only merged into it, never overwritten wholesale.
EOF
}

# --- Argument parsing: <group> [target-host] [--fetch-config|--diff-config] ---
FETCH_CONFIG=0
DIFF_CONFIG=0
POSITIONAL=()
while [[ $# -gt 0 ]]; do
    case "$1" in
        -h|--help) show_help; exit 0 ;;
        -y|--yes) ASSUME_YES=1; shift ;;
        --fetch-config) FETCH_CONFIG=1; shift ;;
        --diff-config)  DIFF_CONFIG=1; shift ;;
        --) shift; while [[ $# -gt 0 ]]; do POSITIONAL+=("$1"); shift; done ;;
        -*) echo "Error: unknown option '$1'" >&2; show_help >&2; exit 1 ;;
        *) POSITIONAL+=("$1"); shift ;;
    esac
done
set -- "${POSITIONAL[@]}"

SYSTEM_GROUP_ARG="${1:-}"
TARGET_HOST="${2:-}"

# Remote config inspection modes run on the workstation as a normal user.
if [[ $FETCH_CONFIG -eq 1 || $DIFF_CONFIG -eq 1 ]]; then
    if [[ -z "${SYSTEM_GROUP_ARG}" || -z "${TARGET_HOST}" ]]; then
        echo "Error: --fetch-config/--diff-config need <group> and [user@]target-host" >&2
        show_help >&2
        exit 1
    fi
    LOCAL_CONF="$(get_site_conf_path "${SYSTEM_GROUP_ARG}" 2>/dev/null || true)"
    [[ -f "${LOCAL_CONF}" ]] || LOCAL_CONF="${XDG_CONFIG_HOME:-$HOME/.config}/updates-notify/site-conf/${SYSTEM_GROUP_ARG}/99-local.conf"
    REMOTE_CONF="/etc/conditional-reboot.conf.d/99-local.conf"
    TMP_REMOTE="$(mktemp /tmp/updates-notify-remote-99-local.XXXXXX.conf)"
    trap 'rm -f "${TMP_REMOTE}"' EXIT
    echo "-> Fetching ${REMOTE_CONF} from ${TARGET_HOST} (read-only)..."
    pw=""
    if [[ -n "${SUDO_PASSWORD:-}" ]]; then
        pw="${SUDO_PASSWORD}"
    elif [[ -n "${SUDO_PASSWORD_FILE:-}" && -f "${SUDO_PASSWORD_FILE}" ]]; then
        pw="$(cat "${SUDO_PASSWORD_FILE}")"
    fi
    if [[ -n "${pw}" ]]; then
        printf '%s\n' "${pw}" | ssh "${TARGET_HOST}" "sudo -S -p '' cat '${REMOTE_CONF}'" > "${TMP_REMOTE}" || {
            echo "Error: could not fetch remote config (need SSH access; sudo password required)." >&2
            exit 1
        }
    else
        ssh "${TARGET_HOST}" "sudo -n cat '${REMOTE_CONF}'" > "${TMP_REMOTE}" 2>/dev/null || {
            echo "Error: could not fetch remote config (passwordless sudo required, or set SUDO_PASSWORD/SUDO_PASSWORD_FILE)." >&2
            exit 1
        }
    fi
    if [[ $FETCH_CONFIG -eq 1 ]]; then
        DEST="${LOCAL_CONF}.remote"
        cp "${TMP_REMOTE}" "${DEST}"
        chmod 0600 "${DEST}"
        echo "-> Saved remote config to ${DEST}"
        echo "   Compare with the local profile:  diff ${LOCAL_CONF} ${DEST}"
    else
        if [[ ! -f "${LOCAL_CONF}" ]]; then
            echo "Error: local profile ${LOCAL_CONF} not found." >&2
            exit 1
        fi
        echo "-> Diff of local profile vs remote config on ${TARGET_HOST}:"
        diff -u "${LOCAL_CONF}" "${TMP_REMOTE}" || true
    fi
    exit 0
fi

# --- Remote deploy mode: workstation -> target over SSH ---
if [[ -n "${TARGET_HOST}" ]]; then
    if [[ $EUID -eq 0 ]]; then
        echo "Error: remote deploy must run as a normal user on the workstation (uses SSH), not root." >&2
        exit 1
    fi
    if [[ -z "${SYSTEM_GROUP_ARG}" ]]; then
        show_help >&2
        exit 1
    fi
    echo "-> Remote deploy of group '${SYSTEM_GROUP_ARG}' to ${TARGET_HOST}"
    echo "-> Syncing repository to ${TARGET_HOST}:~/Projects/updates-notify ..."
    ssh "${TARGET_HOST}" "mkdir -p ~/Projects"
    # site-conf/ is gitignored, so protect it from --delete; the profile for this
    # group is pushed explicitly right after.
    rsync -az --delete --exclude='.git' --exclude='.jj' --exclude='__pycache__' \
        --filter='P site-conf/' \
        "${REPO_DIR}/" "${TARGET_HOST}:~/Projects/updates-notify/"

    # Push the workstation's site profile for this group so the remote installer
    # can merge it into /etc/conditional-reboot.conf.d/99-local.conf (on-disk stays
    # authoritative). Path mirrors get_site_conf_path on the target.
    LOCAL_PROFILE=""
    for cand in \
        "${XDG_CONFIG_HOME:-$HOME/.config}/updates-notify/site-conf/${SYSTEM_GROUP_ARG}/99-local.conf" \
        "${REPO_DIR}/site-conf/${SYSTEM_GROUP_ARG}/99-local.conf"; do
        [[ -f "${cand}" ]] && LOCAL_PROFILE="${cand}" && break
    done
    if [[ -f "${LOCAL_PROFILE}" ]]; then
        echo "-> Pushing site profile ${LOCAL_PROFILE} to ${TARGET_HOST} ..."
        ssh "${TARGET_HOST}" "mkdir -p ~/Projects/updates-notify/site-conf/${SYSTEM_GROUP_ARG}"
        scp -q "${LOCAL_PROFILE}" "${TARGET_HOST}:~/Projects/updates-notify/site-conf/${SYSTEM_GROUP_ARG}/99-local.conf"
    else
        echo "-> No local site profile for '${SYSTEM_GROUP_ARG}'; remote must already have one (or the menu will offer to create it)."
    fi

    echo "-> Running installer on ${TARGET_HOST} ..."
    # Feed the sudo password through stdin on the remote side (ssh -S), so no
    # TTY is needed: local stdin (or SUDO_PASSWORD_FILE) -> remote sudo -S.
    pw=""
    if [[ -n "${SUDO_PASSWORD:-}" ]]; then
        pw="${SUDO_PASSWORD}"
    elif [[ -n "${SUDO_PASSWORD_FILE:-}" && -f "${SUDO_PASSWORD_FILE}" ]]; then
        pw="$(cat "${SUDO_PASSWORD_FILE}")"
    fi
    if [[ -n "${pw}" ]]; then
        printf '%s\n' "${pw}" | ssh "${TARGET_HOST}" "sudo -S -p '' ~/Projects/updates-notify/deploy.sh --yes '${SYSTEM_GROUP_ARG}'"
    else
        ssh -t "${TARGET_HOST}" "sudo ~/Projects/updates-notify/deploy.sh --yes '${SYSTEM_GROUP_ARG}'"
    fi
    echo "==> Remote deployment to ${TARGET_HOST} complete!"
    exit 0
fi

# Ensure root privileges (local mode only)
if [[ $EUID -ne 0 ]]; then
   echo "Error: This deployment script must be run as root." >&2
   exit 1
fi

# Helper: interactively create a new system group configuration
get_site_conf_path() {
    local group="$1"
    local candidates=()

    # 1. Check invoking sudo user's ~/.config
    if [[ -n "${SUDO_USER:-}" && "${SUDO_USER}" != "root" ]]; then
        local user_home
        user_home="$(getent passwd "${SUDO_USER}" | cut -d: -f6)"
        if [[ -n "${user_home}" ]]; then
            candidates+=("${user_home}/.config/updates-notify/site-conf/${group}/99-local.conf")
            candidates+=("${user_home}/.config/updates-notify/site-conf/${group}")
        fi
    fi

    # 2. Check XDG_CONFIG_HOME or current ~/.config
    local xdg_base="${XDG_CONFIG_HOME:-${HOME}/.config}"
    candidates+=("${xdg_base}/updates-notify/site-conf/${group}/99-local.conf")
    candidates+=("${xdg_base}/updates-notify/site-conf/${group}")

    # 3. Legacy repo-local fallback
    candidates+=("${REPO_DIR}/site-conf/${group}/99-local.conf")
    candidates+=("${REPO_DIR}/site-conf/${group}")

    for cand in "${candidates[@]}"; do
        if [[ -f "${cand}" ]]; then
            echo "${cand}"
            return 0
        fi
    done

    for cand in "${candidates[@]}"; do
        if [[ -d "${cand}" ]]; then
            echo "${cand}"
            return 0
        fi
    done

    # Default to preferred XDG path
    if [[ -n "${SUDO_USER:-}" && "${SUDO_USER}" != "root" ]]; then
        local user_home
        user_home="$(getent passwd "${SUDO_USER}" | cut -d: -f6)"
        echo "${user_home}/.config/updates-notify/site-conf/${group}/99-local.conf"
    else
        echo "${xdg_base}/updates-notify/site-conf/${group}/99-local.conf"
    fi
}

create_new_group_interactive() {
    local new_group=""
    while true; do
        read -r -p "Enter new system group name: " new_group
        if [[ -z "${new_group}" ]]; then
            echo "System group name cannot be empty."
            continue
        fi
        if [[ ! "${new_group}" =~ ^[a-zA-Z0-9_-]+$ ]]; then
            echo "Invalid name. Use only letters, numbers, hyphens, and underscores."
            continue
        fi
        if (( ${#new_group} > 39 )); then
            echo "Name too long (${#new_group} chars). Maximum allowed is 39 characters."
            continue
        fi
        break
    done

    local new_user=""
    while true; do
        read -r -p "Enter your NTFY username (for publisher access control): " new_user
        if [[ -z "${new_user}" || "${new_user}" == "your-ntfy-username" ]]; then
            echo "A valid NTFY username is required to enforce access control."
            continue
        fi
        if [[ ! "${new_user}" =~ ^[-_.+@a-zA-Z0-9]+$ ]]; then
            echo "Invalid username '${new_user}'. Use only letters, numbers, dots, hyphens, underscores, pluses, and @."
            continue
        fi
        break
    done

    "${REPO_DIR}/runners/generate-topic.sh" "${new_group}" "${new_user}"

    local conf_path
    conf_path="$(get_site_conf_path "${new_group}")"

    echo ""
    read -r -p "Enter NTFY machine access token (or press Enter to configure later): " input_token
    if [[ -n "${input_token}" ]]; then
        pyz_set_config "${conf_path}" "NTFY_TOKEN" "${input_token}"
    fi

    read -r -p "Enter Healthchecks.io ping URL (or press Enter to configure later): " input_hc
    if [[ -n "${input_hc}" ]]; then
        pyz_set_config "${conf_path}" "HC_PING_URL" "${input_hc}"
    fi

    SYSTEM_GROUP="${new_group}"
}

# Dispatch to the Python control plane without shell/sed metacharacter risks.
# Uses the repo src/ tree (this checkout) so freshly edited code is what runs.
pyz_set_config() {
    local conf_path="$1" key="$2" value="$3"
    PYTHONPATH="${REPO_DIR}/src" python3 -m updates_notify.cli set --config "${conf_path}" "${key}" "${value}"
}

# Preflight Python 3.9+ Dependency Verification
ensure_python_dependencies() {
    echo "-> Preflight: Verifying Python 3.9+ runtime and dependencies..."

    # 1. Ensure python3 is installed
    if ! command -v python3 >/dev/null 2>&1; then
        echo "   Installing python3..."
        if command -v apt-get >/dev/null 2>&1; then
            export DEBIAN_FRONTEND=noninteractive
            apt-get update -qq
            apt-get install -y python3 python3-pip
        elif command -v dnf >/dev/null 2>&1; then
            dnf install -y python3 python3-pip
        else
            echo "Error: Neither apt-get nor dnf found. Cannot install python3." >&2
            exit 1
        fi
    fi

    # Verify python3 version >= 3.9
    local py_ok
    py_ok=$(python3 -c 'import sys; print(1 if sys.version_info >= (3, 9) else 0)' 2>/dev/null || echo 0)
    if [[ "${py_ok}" != "1" ]]; then
        echo "Error: Python 3.9+ is required, but $(python3 --version 2>&1) was found." >&2
        exit 1
    fi

    # 2. Iterate through required modules: <import_name>:<debian_pkg>:<rhel_pkg>:<pip_pkg>
    local -a required_modules=(
        "urllib.request:python3:python3:urllib3"
        "json:python3:python3:json"
        "hmac:python3:python3:hmac"
        "hashlib:python3:python3:hashlib"
        "secrets:python3:python3:secrets"
        "zipapp:python3:python3:zipapp"
    )

    for entry in "${required_modules[@]}"; do
        IFS=":" read -r mod_import deb_pkg rhel_pkg pip_pkg <<< "${entry}"
        if ! python3 -c "import ${mod_import}" >/dev/null 2>&1; then
            echo "   Missing Python module '${mod_import}'. Attempting installation via OS package manager..."
            local installed_via_os=0

            if command -v apt-get >/dev/null 2>&1 && [[ -n "${deb_pkg}" ]]; then
                export DEBIAN_FRONTEND=noninteractive
                if apt-get install -y "${deb_pkg}" >/dev/null 2>&1; then
                    installed_via_os=1
                fi
            elif command -v dnf >/dev/null 2>&1 && [[ -n "${rhel_pkg}" ]]; then
                if dnf install -y "${rhel_pkg}" >/dev/null 2>&1; then
                    installed_via_os=1
                fi
            fi

            # Fall back to pip3 install --user only if no OS package was available/successful
            if (( installed_via_os == 0 )) || ! python3 -c "import ${mod_import}" >/dev/null 2>&1; then
                echo "   OS package install unavailable or failed. Falling back to pip3 install --user..."
                if command -v pip3 >/dev/null 2>&1; then
                    local pip_flags=("--user")
                    if pip3 install --help 2>&1 | grep -q -- '--break-system-packages'; then
                        pip_flags+=("--break-system-packages")
                    fi
                    pip3 install "${pip_flags[@]}" "${pip_pkg}"
                else
                    echo "Error: pip3 is not installed to install '${pip_pkg}'." >&2
                    exit 1
                fi
            fi

            # Re-test module import
            if ! python3 -c "import ${mod_import}" >/dev/null 2>&1; then
                echo "Error: Failed to satisfy Python dependency '${mod_import}'." >&2
                exit 1
            fi
        fi
    done

    echo "   [OK] Python 3.9+ runtime and dependencies verified."
}

echo "==> Deploying updates-notify pipeline to system..."

# Preflight runs before the site menu: create_new_group_interactive already
# invokes generate-topic.sh (python3) and pyz_set_config below.
ensure_python_dependencies

# Require or select system group configuration
SYSTEM_GROUP="${SYSTEM_GROUP_ARG:-}"
echo "    System Group: (selecting...)"

if [[ -z "${SYSTEM_GROUP}" ]]; then
    if [[ ! -t 0 ]]; then
        echo "Error: Non-interactive terminal and no system group argument provided." >&2
        echo "Usage: sudo $0 <system-group-name>   (local)" >&2
        echo "       $0 <system-group-name> [user@]target-host   (remote)" >&2
        exit 1
    fi

    shopt -s nullglob
    available_groups=()
    local search_roots=()

    if [[ -n "${SUDO_USER:-}" && "${SUDO_USER}" != "root" ]]; then
        local user_home
        user_home="$(getent passwd "${SUDO_USER}" | cut -d: -f6)"
        [[ -n "${user_home}" && -d "${user_home}/.config/updates-notify/site-conf" ]] && search_roots+=("${user_home}/.config/updates-notify/site-conf")
    fi
    local xdg_base="${XDG_CONFIG_HOME:-${HOME}/.config}"
    [[ -d "${xdg_base}/updates-notify/site-conf" ]] && search_roots+=("${xdg_base}/updates-notify/site-conf")
    [[ -d "${REPO_DIR}/site-conf" ]] && search_roots+=("${REPO_DIR}/site-conf")

    for s_root in "${search_roots[@]}"; do
        for dir in "${s_root}"/*/; do
            dir_name="$(basename "${dir}")"
            conf_files=("${dir}"*.conf)
            if (( ${#conf_files[@]} > 0 )); then
                local exists=0
                for g in "${available_groups[@]}"; do
                    [[ "${g}" == "${dir_name}" ]] && exists=1 && break
                done
                [[ ${exists} -eq 0 ]] && available_groups+=("${dir_name}")
            fi
        done
    done
    shopt -u nullglob

    if (( ${#available_groups[@]} == 0 )); then
        echo "No existing site configurations found."
        read -r -p "Create a new system group configuration now? [Y/n]: " create_choice
        create_choice="${create_choice:-Y}"
        if [[ "${create_choice}" =~ ^[Yy]$ ]]; then
            create_new_group_interactive
        else
            echo "Deployment cancelled by user." >&2
            exit 0
        fi
    else
        echo "No system group specified. Available configurations:"
        for i in "${!available_groups[@]}"; do
            echo "  $(( i + 1 ))) ${available_groups[i]}"
        done
        echo "  n) Create a new system group configuration"
        echo ""

        while true; do
            read -r -p "Select a configuration to deploy [1-${#available_groups[@]}, 'n' to create new, 'q' to quit]: " selection
            if [[ "${selection}" =~ ^[Qq]$ ]]; then
                echo "Deployment cancelled by user." >&2
                exit 0
            fi
            if [[ "${selection}" =~ ^[Nn]$ ]]; then
                create_new_group_interactive
                break
            fi
            if [[ "${selection}" =~ ^[0-9]+$ ]] && (( selection >= 1 && selection <= ${#available_groups[@]} )); then
                SYSTEM_GROUP="${available_groups[$(( selection - 1 ))]}"
                break
            else
                echo "Invalid selection. Please enter a number between 1 and ${#available_groups[@]}, or 'n' to create new."
            fi
        done
    fi
fi

echo "    System Group: ${SYSTEM_GROUP}"

# 2. Check and Automatically Install Prerequisites (RHEL/Ubuntu)
echo "-> Checking and ensuring prerequisites are installed..."

if [[ -f /etc/redhat-release ]]; then
    if [[ -f /etc/os-release ]]; then
        rhel_ver=$(. /etc/os-release && echo "${VERSION_ID%%.*}")
    else
        rhel_ver=$(rpm -E %rhel 2>/dev/null)
    fi

    if [[ ! "${rhel_ver}" =~ ^[0-9]+$ ]]; then
        echo "Error: Unable to detect valid RHEL major version from /etc/os-release or rpm." >&2
        echo "Cannot safely configure repositories and dependencies. Aborting deployment." >&2
        exit 1
    fi

    echo "   Detected RHEL major version: ${rhel_ver}"

    MISSING_RHEL_PKGS=()
    if ! command -v needs-restarting >/dev/null 2>&1 && ! (command -v dnf >/dev/null 2>&1 && dnf needs-restarting --help >/dev/null 2>&1); then
        if (( rhel_ver >= 10 )); then
            MISSING_RHEL_PKGS+=("dnf-plugins-core")
        else
            MISSING_RHEL_PKGS+=("dnf-utils")
        fi
    fi

    if (( rhel_ver < 10 )); then
        command -v dnf-automatic >/dev/null 2>&1 || MISSING_RHEL_PKGS+=("dnf-automatic")
    fi

    command -v etckeeper >/dev/null 2>&1 || MISSING_RHEL_PKGS+=("etckeeper")
    command -v git >/dev/null 2>&1 || MISSING_RHEL_PKGS+=("git")
    command -v openssl >/dev/null 2>&1 || MISSING_RHEL_PKGS+=("openssl")
    command -v curl >/dev/null 2>&1 || MISSING_RHEL_PKGS+=("curl")
    command -v faketime >/dev/null 2>&1 || MISSING_RHEL_PKGS+=("faketime")

    if [[ ${#MISSING_RHEL_PKGS[@]} -gt 0 ]]; then
        echo "   Missing package(s): ${MISSING_RHEL_PKGS[*]}"

        # Enable CodeReady Linux Builder (CRB) repository
        if command -v subscription-manager >/dev/null 2>&1; then
            echo "   Enabling CodeReady Linux Builder (CRB) via subscription-manager..."
            subscription-manager repos --enable "codeready-builder-for-rhel-${rhel_ver}-$(arch)-rpms" 2>/dev/null || true
        fi

        if command -v crb >/dev/null 2>&1; then
            FORCE_DNF=1 /usr/bin/crb enable 2>/dev/null || true
        elif command -v dnf >/dev/null 2>&1; then
            dnf config-manager --set-enabled powertools 2>/dev/null || dnf config-manager --set-enabled crb 2>/dev/null || true
        fi

        # Provision EPEL if needed for etckeeper
        if ! rpm -q epel-release >/dev/null 2>&1; then
            echo "   Configuring EPEL repository..."
            dnf install -y epel-release 2>/dev/null || \
            dnf install -y "https://dl.fedoraproject.org/pub/epel/epel-release-latest-${rhel_ver}.noarch.rpm" 2>/dev/null || true
        fi

        echo "   Installing required dependencies (${MISSING_RHEL_PKGS[*]})..."
        dnf install -y "${MISSING_RHEL_PKGS[@]}"
    else
        echo "   All required RHEL packages are already installed."
    fi

elif [[ -f /etc/debian_version ]]; then
    MISSING_DEB_PKGS=()
    command -v unattended-upgrade >/dev/null 2>&1 || MISSING_DEB_PKGS+=("unattended-upgrades")
    command -v etckeeper >/dev/null 2>&1 || MISSING_DEB_PKGS+=("etckeeper")
    command -v git >/dev/null 2>&1 || MISSING_DEB_PKGS+=("git")
    command -v openssl >/dev/null 2>&1 || MISSING_DEB_PKGS+=("openssl")
    command -v curl >/dev/null 2>&1 || MISSING_DEB_PKGS+=("curl")
    command -v faketime >/dev/null 2>&1 || MISSING_DEB_PKGS+=("faketime")

    if [[ ${#MISSING_DEB_PKGS[@]} -gt 0 ]]; then
        echo "   Missing package(s): ${MISSING_DEB_PKGS[*]}"
        echo "   Installing required dependencies via apt-get..."
        export DEBIAN_FRONTEND=noninteractive
        apt-get update -qq
        apt-get install -y "${MISSING_DEB_PKGS[@]}"
    else
        echo "   All required Debian/Ubuntu packages are already installed."
    fi
fi

# 3. Safe etckeeper Inspection and Initialization
if command -v etckeeper >/dev/null 2>&1; then
    # Verify if etckeeper repository is already initialized (do not wipe existing git repo)
    if [[ -d /etc/.git || -d /etc/.hg || -d /etc/.bzr ]]; then
        echo "-> Existing etckeeper repository detected. Preserving git history and staging current /etc..."
        etckeeper pre-install || true
    else
        echo "-> etckeeper installed but uninitialized. Initializing new repository..."
        etckeeper init
        if git -C /etc rev-parse --is-inside-work-tree >/dev/null 2>&1; then
            if ! git -C /etc config user.name >/dev/null 2>&1; then
                git -C /etc config user.name "root"
                git -C /etc config user.email "root@${HOSTNAME}"
            fi
        fi
        etckeeper commit "Initial etckeeper commit prior to updates-notify deployment" || true
    fi
else
    echo "⚠️  etckeeper is not available. Continuing deployment without /etc tracking..."
fi

# Interactive File Installation Helper
install_file_safely() {
    local src="$1"
    local dest="$2"
    local mode="${3:-0644}"
    local owner="${4:-root}"
    local group="${5:-root}"

    mkdir -p "$(dirname "${dest}")"

    if [[ -f "${dest}" ]]; then
        if cmp -s "${src}" "${dest}"; then
            echo "   [UNCHANGED] ${dest}"
            chmod "${mode}" "${dest}"
            chown "${owner}:${group}" "${dest}"
            return 0
        fi

        echo "   [DIFF DETECTED] ${dest} exists and differs from source."

        if [[ ${ASSUME_YES} -eq 1 ]]; then
            echo "   [AUTO-OVERWRITE] --yes given; overwriting ${dest} (backup kept by caller)."
            install -m "${mode}" -o "${owner}" -g "${group}" "${src}" "${dest}"
            return 0
        fi

        while true; do
            local choice
            read -r -p "   Action for ${dest} [y=Overwrite / d=Show diff / n=Skip / c=Cancel]: " choice
            case "${choice}" in
                [Dd]*)
                    echo "   --- Diff (${dest} -> ${src}) ---"
                    diff -u "${dest}" "${src}" || true
                    echo "   ---------------------------------"
                    ;;
                [Yy]*)
                    echo "   Overwriting ${dest}..."
                    break
                    ;;
                [Nn]*)
                    echo "   Skipping ${dest} content update (enforcing permissions)..."
                    chmod "${mode}" "${dest}"
                    chown "${owner}:${group}" "${dest}"
                    return 0
                    ;;
                [Cc]*)
                    echo "   Deployment cancelled by user." >&2
                    exit 1
                    ;;
                *)
                    echo "   Invalid option. Select y, d, n, or c."
                    ;;
            esac
        done
    else
        echo "   [NEW FILE] Installing ${dest}"
    fi

    install -m "${mode}" -o "${owner}" -g "${group}" "${src}" "${dest}"
}

# Create Timestamped Backup and Rotate to Retain Max N Backups
backup_and_rotate_config() {
    local target_file="$1"
    local max_backups="${2:-3}"
    local timestamp
    timestamp="$(date +%Y%m%d-%H%M%S)"
    local backup_file="${target_file}.${timestamp}.bak"

    cp -p "${target_file}" "${backup_file}"
    chmod 0600 "${backup_file}"
    if [[ ${EUID} -eq 0 ]]; then
        chown root:root "${backup_file}"
    fi
    echo "   [BACKUP] Saved backup copy: ${backup_file}"

    local target_dir
    target_dir="$(dirname "${target_file}")"
    local target_name
    target_name="$(basename "${target_file}")"

    local -a backups=()
    while IFS= read -r -d $'\0' file; do
        backups+=("${file}")
    done < <(find "${target_dir}" -maxdepth 1 -name "${target_name}.*.bak" -type f -print0 | sort -z)

    local total="${#backups[@]}"
    if (( total > max_backups )); then
        local num_to_remove=$(( total - max_backups ))
        for (( i=0; i<num_to_remove; i++ )); do
            echo "   [ROTATE] Removing old backup ($(( i + 1 ))/${num_to_remove}): ${backups[i]}"
            rm -f "${backups[i]}"
        done
    fi
}

# Check if a configuration value is a dummy/template placeholder
is_placeholder_value() {
    local val="$1"
    local clean_val
    clean_val="$(echo "${val}" | tr -d '"'\'' ')"

    case "${clean_val}" in
        ""|"your-token-here"|"your-uuid-here"|"https://hc-ping.com/your-uuid-here"|"your-topic-here"|"your-ntfy-username"|"your-32-byte-hex-secret-here"|"your-alerts-topic"|"your-reboot-topic"|"your-control-topic")
            return 0
            ;;
        *)
            return 1
            ;;
    esac
}

# Merge Configuration Keys & Reference Defaults into Destination File
merge_config_settings() {
    local source_conf="$1"
    local dest="$2"
    local max_backups="${3:-3}"

    if [[ ! -f "${source_conf}" || ! -f "${dest}" ]]; then
        return 0
    fi

    # Read source configuration variables
    local -a src_vars=()
    local -A src_assign=()
    local -A src_val=()
    local -A src_optional=()
    local -A src_comments=()

    local pending_comment=""
    while IFS= read -r raw_line || [[ -n "${raw_line}" ]]; do
        local line="${raw_line%$'\r'}"

        if [[ "${line}" =~ ^[[:space:]]*#[[:space:]]*([A-Za-z_][A-Za-z0-9_]*)=(.*)$ ]]; then
            local vname="${BASH_REMATCH[1]}"
            local val="${BASH_REMATCH[2]}"
            local raw_assign
            raw_assign="$(echo "${line}" | sed -E 's/^[[:space:]]*#[[:space:]]*//')"
            src_vars+=("${vname}")
            src_assign["${vname}"]="${raw_assign}"
            src_val["${vname}"]="${val}"
            src_optional["${vname}"]=1
            src_comments["${vname}"]="${pending_comment}"
            pending_comment=""
        elif [[ "${line}" =~ ^[[:space:]]*([A-Za-z_][A-Za-z0-9_]*)=(.*)$ ]]; then
            local vname="${BASH_REMATCH[1]}"
            local val="${BASH_REMATCH[2]}"
            local raw_assign
            raw_assign="$(echo "${line}" | sed -E 's/^[[:space:]]*//')"
            src_vars+=("${vname}")
            src_assign["${vname}"]="${raw_assign}"
            src_val["${vname}"]="${val}"
            src_optional["${vname}"]=0
            src_comments["${vname}"]="${pending_comment}"
            pending_comment=""
        elif [[ "${line}" =~ ^[[:space:]]*# ]]; then
            if [[ -z "${pending_comment}" ]]; then
                pending_comment="${line}"
            else
                pending_comment="${pending_comment}"$'\n'"${line}"
            fi
        elif [[ "${line}" =~ ^[[:space:]]*$ ]]; then
            pending_comment=""
        fi
    done < "${source_conf}"

    local -a new_dest_lines=()
    local -A seen_in_dest=()
    local prev_was_default_for=""

    while IFS= read -r raw_line || [[ -n "${raw_line}" ]]; do
        local line="${raw_line%$'\r'}"

        # Sanitize malformed lines (e.g. missing '#' before 'Default:' comment)
        if [[ "${line}" =~ ^[[:space:]]*Default:[[:space:]]* ]]; then
            line="# ${line}"
        fi
        # Sanitize space between '=' and '(' in array assignments (e.g. 'VAR= (...)')
        if [[ "${line}" =~ ^([[:space:]]*[A-Za-z_][A-Za-z0-9_]*=)[[:space:]]+\((.*)$ ]]; then
            line="${BASH_REMATCH[1]}(${BASH_REMATCH[2]}"
        fi

        # 1. Existing '# Default: VAR=...' line
        if [[ "${line}" =~ ^[[:space:]]*#[[:space:]]*Default:[[:space:]]*([A-Za-z_][A-Za-z0-9_]*)=(.*)$ ]]; then
            local vname="${BASH_REMATCH[1]}"
            local def_val="${BASH_REMATCH[2]}"

            # If this was a site-specific credential or schema version that got an accidental '# Default:' line, purge it
            case "${vname}" in
                NTFY_ALERTS_TOPIC|NTFY_REBOOT_TOPIC|NTFY_CONTROL_TOPIC|NTFY_TOPIC|NTFY_CMD_TOPIC|FLEET_SECRET|FLEET_SECRET_CREATED_DATE|FLEET_SECRET_PREVIOUS|NTFY_VALID_USER|NTFY_TOKEN|HC_PING_URL|SCHEMA_VERSION)
                    prev_was_default_for=""
                    continue
                    ;;
            esac

            if [[ -n "${src_assign[${vname}]:-}" ]]; then
                local expected_default="# Default: ${src_assign[${vname}]}"
                if [[ "${line}" != "${expected_default}" ]]; then
                    new_dest_lines+=("${expected_default}")
                    echo "   [UPDATE] Updated reference default for '${vname}'."
                else
                    new_dest_lines+=("${line}")
                    echo "   [UNCHANGED] Reference default for '${vname}' is unchanged."
                fi
                prev_was_default_for="${vname}"
                continue
            fi
        fi

        # 2. Active assignment: VAR=...
        if [[ "${line}" =~ ^[[:space:]]*([A-Za-z_][A-Za-z0-9_]*)=(.*)$ ]]; then
            local vname="${BASH_REMATCH[1]}"
            local cur_val="${BASH_REMATCH[2]}"
            seen_in_dest["${vname}"]=1

            # Special case: SCHEMA_VERSION
            if [[ "${vname}" == "SCHEMA_VERSION" ]]; then
                if [[ -n "${src_assign["SCHEMA_VERSION"]:-}" ]]; then
                    new_dest_lines+=("${src_assign["SCHEMA_VERSION"]}")
                    if [[ "${line}" != "${src_assign["SCHEMA_VERSION"]}" ]]; then
                        echo "   [UPDATE] Updated 'SCHEMA_VERSION' to ${src_val["SCHEMA_VERSION"]}."
                    else
                        echo "   [UNCHANGED] 'SCHEMA_VERSION' is up to date."
                    fi
                else
                    new_dest_lines+=("${line}")
                fi
                new_dest_lines+=("")
                prev_was_default_for=""
                continue
            fi

            # Check if source defines this variable
            if [[ -n "${src_assign[${vname}]:-}" ]]; then
                # Protection: If source provides a dummy placeholder, NEVER overwrite a working live value!
                if is_placeholder_value "${src_val[${vname}]:-}" && ! is_placeholder_value "${cur_val}"; then
                    new_dest_lines+=("${line}")
                    echo "   [PRESERVED] Preserved working '${vname}' (ignored placeholder from source)."
                    new_dest_lines+=("")
                    prev_was_default_for=""
                    continue
                fi

                # If destination has a placeholder but source has a real configured value, populate it
                if is_placeholder_value "${cur_val}" && ! is_placeholder_value "${src_val[${vname}]:-}"; then
                    new_dest_lines+=("${src_assign[${vname}]}")
                    echo "   [UPDATE] Populated '${vname}' from source (replaces placeholder)."
                    new_dest_lines+=("")
                    prev_was_default_for=""
                    continue
                fi

                # Insert '# Default:' only for generic settings when default differs from local value
                case "${vname}" in
                    NTFY_ALERTS_TOPIC|NTFY_REBOOT_TOPIC|NTFY_CONTROL_TOPIC|NTFY_TOPIC|NTFY_CMD_TOPIC|FLEET_SECRET|FLEET_SECRET_CREATED_DATE|FLEET_SECRET_PREVIOUS|NTFY_VALID_USER|NTFY_TOKEN|HC_PING_URL)
                        # Site/host credentials and topics are strictly preserved from the node's configuration
                        new_dest_lines+=("${line}")
                        echo "   [PRESERVED] Preserved local '${vname}'."
                        ;;
                    *)
                        if [[ "${cur_val}" != "${src_val[${vname}]}" && "${prev_was_default_for}" != "${vname}" ]]; then
                            new_dest_lines+=("# Default: ${src_assign[${vname}]}")
                            echo "   [MERGE] Placed reference default above '${vname}'."
                        fi
                        # Host's local setting is strictly preserved below the reference default
                        new_dest_lines+=("${line}")
                        echo "   [UNCHANGED] '${vname}' is unchanged."
                        ;;
                esac
            else
                new_dest_lines+=("${line}")
                echo "   [UNCHANGED] '${vname}' is unchanged."
            fi

            # Ensure blank line separation after variable block
            new_dest_lines+=("")
            prev_was_default_for=""
            continue
        fi

        # 3. Commented assignment: # VAR=...
        if [[ "${line}" =~ ^[[:space:]]*#[[:space:]]*([A-Za-z_][A-Za-z0-9_]*)= ]]; then
            local vname="${BASH_REMATCH[1]}"
            seen_in_dest["${vname}"]=1
            echo "   [UNCHANGED] '${vname}' (optional) is unchanged."
        fi

        # Avoid consecutive redundant blank lines
        if [[ "${line}" =~ ^[[:space:]]*$ ]]; then
            if (( ${#new_dest_lines[@]} > 0 )) && [[ "${new_dest_lines[-1]}" == "" ]]; then
                continue
            fi
            new_dest_lines+=("")
            continue
        fi

        new_dest_lines+=("${line}")
        prev_was_default_for=""
    done < "${dest}"

    # Prepend SCHEMA_VERSION at the top of dest if it was missing from dest
    if [[ -n "${src_assign["SCHEMA_VERSION"]:-}" && -z "${seen_in_dest["SCHEMA_VERSION"]:-}" ]]; then
        echo "   [ADDED] Placed 'SCHEMA_VERSION' at top of configuration..."
        local -a schema_header=()
        if [[ -n "${src_comments["SCHEMA_VERSION"]:-}" ]]; then
            while IFS= read -r c_line; do
                schema_header+=("${c_line}")
            done <<< "${src_comments["SCHEMA_VERSION"]}"
        else
            schema_header+=("# Configuration Schema Version: ${src_val["SCHEMA_VERSION"]}")
        fi
        schema_header+=("${src_assign["SCHEMA_VERSION"]}")
        schema_header+=("")
        new_dest_lines=("${schema_header[@]}" "${new_dest_lines[@]}")
        seen_in_dest["SCHEMA_VERSION"]=1
    fi

    # 4. Check for any source variables missing from dest
    for vname in "${src_vars[@]}"; do
        if [[ -z "${seen_in_dest[${vname}]:-}" ]]; then
            echo "   [ADDED] Adding new setting '${vname}'..."
            if (( ${#new_dest_lines[@]} > 0 )) && [[ "${new_dest_lines[-1]}" != "" ]]; then
                new_dest_lines+=("")
            fi
            if [[ -n "${src_comments[${vname}]:-}" ]]; then
                while IFS= read -r c_line; do
                    new_dest_lines+=("${c_line}")
                done <<< "${src_comments[${vname}]}"
            fi
            if (( src_optional[${vname}] == 1 )); then
                new_dest_lines+=("# ${src_assign[${vname}]}")
            else
                new_dest_lines+=("${src_assign[${vname}]}")
            fi
            new_dest_lines+=("")
        fi
    done

    # 5. Save changes safely if modified
    local tmp_file
    tmp_file=$(mktemp)
    printf "%s\n" "${new_dest_lines[@]}" > "${tmp_file}"

    if ! cmp -s "${tmp_file}" "${dest}"; then
        backup_and_rotate_config "${dest}" "${max_backups}"
        if [[ ${EUID} -eq 0 ]]; then
            install -m 0600 -o root -g root "${tmp_file}" "${dest}"
        else
            install -m 0600 "${tmp_file}" "${dest}"
        fi
        echo "   [MERGED] Configuration file updated (backup created)."
    else
        echo "   [UNCHANGED] All configuration values and defaults are up to date."
    fi
    rm -f "${tmp_file}"
}

# 4. Install Executable Scripts & Python Control Plane into /opt/updates-notify
echo "-> Building and installing standalone zipapp in /opt/updates-notify/libexec/"
"${REPO_DIR}/runners/build-zipapp.sh" "${REPO_DIR}/dist/updates-notify.pyz"
install -d -m 0755 /opt/updates-notify/libexec
install_file_safely "${REPO_DIR}/dist/updates-notify.pyz" "/opt/updates-notify/libexec/updates-notify.pyz" 0755

echo "-> Checking and installing runners in /opt/updates-notify/bin/"
install -d -m 0755 /opt/updates-notify/bin
install_file_safely "${REPO_DIR}/runners/common-telemetry.sh" "/opt/updates-notify/bin/common-telemetry.sh" 0755
install_file_safely "${REPO_DIR}/runners/apt-post-install-telemetry.sh" "/opt/updates-notify/bin/apt-post-install-telemetry.sh" 0755
install_file_safely "${REPO_DIR}/runners/conditional-reboot.sh" "/opt/updates-notify/bin/conditional-reboot.sh" 0755
install_file_safely "${REPO_DIR}/runners/check-updates.sh" "/opt/updates-notify/bin/check-updates.sh" 0755
install_file_safely "${REPO_DIR}/runners/post-boot-notify.sh" "/opt/updates-notify/bin/post-boot-notify.sh" 0755
install_file_safely "${REPO_DIR}/runners/systemd-failure-notify.sh" "/opt/updates-notify/bin/systemd-failure-notify.sh" 0755
install_file_safely "${REPO_DIR}/runners/pending-updates-digest.sh" "/opt/updates-notify/bin/pending-updates-digest.sh" 0755
install_file_safely "${REPO_DIR}/runners/apply-all-updates.sh" "/opt/updates-notify/bin/apply-all-updates.sh" 0755
install_file_safely "${REPO_DIR}/runners/remote-update-listener.sh" "/opt/updates-notify/bin/remote-update-listener.sh" 0755
install_file_safely "${REPO_DIR}/runners/generate-topic.sh" "/opt/updates-notify/bin/generate-topic.sh" 0755

echo "-> Creating symlinks in /usr/local/bin/"
install -d -m 0755 /usr/local/bin
bin_scripts=(
    "common-telemetry.sh"
    "apt-post-install-telemetry.sh"
    "conditional-reboot.sh"
    "check-updates.sh"
    "post-boot-notify.sh"
    "systemd-failure-notify.sh"
    "pending-updates-digest.sh"
    "apply-all-updates.sh"
    "remote-update-listener.sh"
    "generate-topic.sh"
)
for script_name in "${bin_scripts[@]}"; do
    ln -sf "/opt/updates-notify/bin/${script_name}" "/usr/local/bin/${script_name}"
done
ln -sf "/opt/updates-notify/libexec/updates-notify.pyz" "/usr/local/bin/updates-notify"

# Maintain backward compatibility link for libexec
install -d -m 0755 /usr/local/libexec
ln -sf "/opt/updates-notify/libexec/updates-notify.pyz" "/usr/local/libexec/updates-notify.pyz"

# SELinux security context restoration if enabled (RHEL/CentOS)
if command -v selinuxenabled >/dev/null 2>&1 && selinuxenabled; then
    if command -v restorecon >/dev/null 2>&1; then
        echo "-> Restoring SELinux contexts on /opt/updates-notify..."
        restorecon -Rv /opt/updates-notify >/dev/null 2>&1 || true
    fi
fi

# 5. Create Configuration Directory & Merge Configuration
echo "-> Checking configuration in /etc/conditional-reboot.conf.d/"
install -d -m 0700 -o root -g root /etc/conditional-reboot.conf.d

CONF_FILE="/etc/conditional-reboot.conf.d/99-local.conf"

RESOLVED_CONF="$(get_site_conf_path "${SYSTEM_GROUP}")"
if [[ -f "${RESOLVED_CONF}" ]]; then
    SOURCE_CONF="${RESOLVED_CONF}"
elif [[ -d "${RESOLVED_CONF}" ]]; then
    shopt -s nullglob
    conf_matches=("${RESOLVED_CONF}"/*.conf)
    shopt -u nullglob
    if (( ${#conf_matches[@]} > 0 )); then
        SOURCE_CONF="${conf_matches[0]}"
    else
        echo "Error: No configuration file (.conf) found in ${RESOLVED_CONF}." >&2
        echo "Generate it first using: ./runners/generate-topic.sh ${SYSTEM_GROUP} <user>" >&2
        exit 1
    fi
else
    echo "Error: Site configuration not found for group '${SYSTEM_GROUP}'." >&2
    echo "Looked for: ${RESOLVED_CONF}" >&2
    echo "Generate it first using: ./runners/generate-topic.sh ${SYSTEM_GROUP} <user>" >&2
    exit 1
fi
echo "-> Using site configuration: ${SOURCE_CONF}"

if [[ ! -f "${CONF_FILE}" ]]; then
    echo "   [NEW FILE] Installing ${SOURCE_CONF} as ${CONF_FILE}..."
    install -m 0600 -o root -g root "${SOURCE_CONF}" "${CONF_FILE}"
else
    echo "   [EXISTS] Merging configuration into operational ${CONF_FILE}..."
    merge_config_settings "${SOURCE_CONF}" "${CONF_FILE}"
    chmod 0600 "${CONF_FILE}"
    chown root:root "${CONF_FILE}"
fi

# 6. Install Package Manager Drop-Ins (Distro Specific)
if [[ -d /etc/apt/apt.conf.d ]]; then
    echo "-> Checking APT post-install telemetry hook (Debian/Ubuntu)"
    if [[ -f "${REPO_DIR}/apt/apt.conf.d/99unattended-upgrades-local" ]]; then
        install_file_safely "${REPO_DIR}/apt/apt.conf.d/99unattended-upgrades-local" "/etc/apt/apt.conf.d/99unattended-upgrades-local" 0644
    fi
fi

if [[ -d /etc/dnf ]]; then
    echo "-> Checking DNF Automatic override (RHEL/CentOS)"
    if [[ -f "${REPO_DIR}/dnf/99-dnf-automatic-local.conf" ]]; then
        install_file_safely "${REPO_DIR}/dnf/99-dnf-automatic-local.conf" "/etc/dnf/automatic.conf.d/99-local.conf" 0644
    fi
fi

# 7. Install Systemd Units
echo "-> Checking systemd units in /etc/systemd/system/"
install_file_safely "${REPO_DIR}/units/conditional-reboot.service" "/etc/systemd/system/conditional-reboot.service" 0644
RENDERED_TIMER="$(mktemp)"
if ! /opt/updates-notify/libexec/updates-notify.pyz reboot-timer --config "${CONF_FILE}" --template "${REPO_DIR}/units/conditional-reboot.timer" > "${RENDERED_TIMER}"; then
    rm -f "${RENDERED_TIMER}"
    echo "Error: Could not render conditional-reboot.timer from ${CONF_FILE}" >&2
    exit 1
fi
install_file_safely "${RENDERED_TIMER}" "/etc/systemd/system/conditional-reboot.timer" 0644
rm -f "${RENDERED_TIMER}"
install_file_safely "${REPO_DIR}/units/check-updates.service" "/etc/systemd/system/check-updates.service" 0644
install_file_safely "${REPO_DIR}/units/check-updates.timer" "/etc/systemd/system/check-updates.timer" 0644
install_file_safely "${REPO_DIR}/units/post-boot-notify.service" "/etc/systemd/system/post-boot-notify.service" 0644
install_file_safely "${REPO_DIR}/units/pending-updates-digest.service" "/etc/systemd/system/pending-updates-digest.service" 0644
install_file_safely "${REPO_DIR}/units/pending-updates-digest.timer" "/etc/systemd/system/pending-updates-digest.timer" 0644
install_file_safely "${REPO_DIR}/units/remote-update-listener.service" "/etc/systemd/system/remote-update-listener.service" 0644
install_file_safely "${REPO_DIR}/units/failure-notification@.service" "/etc/systemd/system/failure-notification@.service" 0644

# 8. Reload Systemd & Enable Timers and Services
echo "-> Reloading systemd daemon and enabling timers and services..."
systemctl daemon-reload
systemctl enable conditional-reboot.timer
systemctl restart conditional-reboot.timer
systemctl enable --now check-updates.timer
systemctl enable --now pending-updates-digest.timer
systemctl enable post-boot-notify.service
systemctl enable remote-update-listener.service
systemctl restart remote-update-listener.service

if command -v dnf-automatic >/dev/null 2>&1; then
    systemctl enable --now dnf-automatic.timer
fi

# 9. Post-Install etckeeper Commit Trigger
if command -v etckeeper >/dev/null 2>&1; then
    echo "-> Running etckeeper post-install commit..."
    etckeeper post-install || true
fi

echo "==> Deployment process complete!"
