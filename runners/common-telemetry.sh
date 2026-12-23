#!/usr/bin/env bash
# ==============================================================================
# common-telemetry.sh
# Common Telemetry & Notification Functions delegating to updates-notify.pyz
# ==============================================================================

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HOSTNAME="$(hostname -s 2>/dev/null || echo "${HOSTNAME:-host}")"

_dispatch_pyz() {
    if [[ -x "/opt/updates-notify/libexec/updates-notify.pyz" ]]; then
        /opt/updates-notify/libexec/updates-notify.pyz "$@"
    elif [[ -f "/opt/updates-notify/libexec/updates-notify.pyz" ]]; then
        python3 /opt/updates-notify/libexec/updates-notify.pyz "$@"
    elif [[ -x "/usr/local/libexec/updates-notify.pyz" ]]; then
        /usr/local/libexec/updates-notify.pyz "$@"
    elif [[ -f "/usr/local/libexec/updates-notify.pyz" ]]; then
        python3 /usr/local/libexec/updates-notify.pyz "$@"
    elif [[ -x "${SCRIPT_DIR}/../dist/updates-notify.pyz" ]]; then
        "${SCRIPT_DIR}/../dist/updates-notify.pyz" "$@"
    elif [[ -f "${SCRIPT_DIR}/../dist/updates-notify.pyz" ]]; then
        python3 "${SCRIPT_DIR}/../dist/updates-notify.pyz" "$@"
    elif [[ -d "${SCRIPT_DIR}/../src/updates_notify" ]]; then
        PYTHONPATH="${SCRIPT_DIR}/../src" python3 -m updates_notify.cli "$@"
    else
        echo "Error: updates-notify.pyz not found." >&2
        return 1
    fi
}

ping_hc() {
    local status="${1:-}"
    _dispatch_pyz hc ${status:+"${status}"} || true
}

send_ntfy() {
    local channel="alerts"
    local title=""
    local message=""
    local priority="default"
    local actions=""

    case "${1:-}" in
        alerts|reboot|control)
            channel="$1"
            title="${2:-System Alert}"
            message="${3:-No message body provided.}"
            priority="${4:-default}"
            actions="${5:-}"
            ;;
        *)
            channel="alerts"
            title="${1:-System Alert}"
            message="${2:-No message body provided.}"
            priority="${3:-default}"
            actions="${4:-}"
            ;;
    esac

    local -a extra_args=()
    if [[ -n "${actions}" ]]; then
        extra_args=(--actions "${actions}")
    fi
    _dispatch_pyz notify --channel "${channel}" --title "${title}" --message "${message}" --priority "${priority}" "${extra_args[@]+"${extra_args[@]}"}" || true
}

is_in_maintenance_window() {
    local current="$1"
    local start="$2"
    local end="$3"
    local current_minutes=$((10#${current%%:*} * 60 + 10#${current##*:}))
    local start_minutes=$((10#${start%%:*} * 60 + 10#${start##*:}))
    local end_minutes=$((10#${end%%:*} * 60 + 10#${end##*:}))

    if (( start_minutes < end_minutes )); then
        (( current_minutes >= start_minutes && current_minutes < end_minutes ))
    else
        (( current_minutes >= start_minutes || current_minutes < end_minutes ))
    fi
}

send_ntfy_apply_action() {
    local channel="${1:-control}"
    local title="${2:-System Alert}"
    local message="${3:-No message body provided.}"
    local priority="${4:-default}"

    _dispatch_pyz notify --apply-action --channel "${channel}" --title "${title}" --message "${message}" --priority "${priority}"
}

failure_handler() {
    local line_no="${1:-unknown}"
    local script_name
    script_name="$(basename "$0")"

    touch /run/package-update.failed 2>/dev/null || true
    logger -t "${script_name}" "Script error occurred on line ${line_no}."
    send_ntfy "alerts" "🚨 Pipeline Failure: ${script_name}" "${script_name} crashed on ${HOSTNAME} at line ${line_no}." "urgent"
    ping_hc "fail"
    exit 1
}

get_pending_updates() {
    local raw=""
    if [[ -f /etc/debian_version ]] && command -v apt-get >/dev/null 2>&1; then
        raw=$(apt-get -s -o Debug::NoLocking=true dist-upgrade 2>/dev/null | awk '/^Inst / {print $2}')
    elif [[ -f /etc/redhat-release ]] && command -v dnf >/dev/null 2>&1; then
        raw=$(dnf check-update -q 2>/dev/null | awk '/^[a-zA-Z0-9]/ {print $1}')
    elif command -v apt-get >/dev/null 2>&1; then
        raw=$(apt-get -s -o Debug::NoLocking=true dist-upgrade 2>/dev/null | awk '/^Inst / {print $2}')
    elif command -v dnf >/dev/null 2>&1; then
        raw=$(dnf check-update -q 2>/dev/null | awk '/^[a-zA-Z0-9]/ {print $1}')
    fi

    if [[ -z "${raw}" ]]; then
        logger -t telemetry "get_pending_updates: No pending packages found."
        return 0
    fi

    local -a pkgs=()
    while IFS= read -r pkg; do
        [[ -n "${pkg}" ]] && pkgs+=("${pkg}")
    done <<< "${raw}"

    local total="${#pkgs[@]}"
    if (( total == 0 )); then
        return 0
    fi

    local result=""
    if (( total > 15 )); then
        local first_slice=("${pkgs[@]:0:15}")
        local formatted
        formatted=$(IFS=, ; echo "${first_slice[*]}")
        formatted="${formatted//,/, }"
        result="${total} packages (${formatted}, +$(( total - 15 )) more)"
    else
        local formatted
        formatted=$(IFS=, ; echo "${pkgs[*]}")
        formatted="${formatted//,/, }"
        result="${total} package(s): ${formatted}"
    fi

    logger -t telemetry "get_pending_updates: Found ${result}"
    echo "${result}"
}
