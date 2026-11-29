#!/usr/bin/env bash
set -euo pipefail

# 1. REGISTER BOOTSTRAP TRAP BEFORE ANY SOURCING OR PATH EXPANSION
trap 'echo "Fatal: Systemd failure notifier error on line $LINENO" >&2; exit 1' ERR

# 2. Source Common Functions
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "${SCRIPT_DIR}/common-telemetry.sh"
# Ensure we do NOT touch /run/package-update.failed when reporting non-package unit crashes
trap 'echo "Fatal: Systemd failure notifier error on line $LINENO" >&2; exit 1' ERR

# 3. Main Logic
FAILED_UNIT="${1:-unknown.service}"

# Sanitize unit name for cooldown filename
sanitized_unit="$(echo "${FAILED_UNIT}" | tr -c 'a-zA-Z0-9_.-' '_')"

mkdir -p /run/updates-notify
cooldown_file="/run/updates-notify/fail-cooldown-${sanitized_unit}"
now=$(date +%s)
if [[ -f "${cooldown_file}" ]]; then
    last_alert=$(stat -c %Y "${cooldown_file}" 2>/dev/null || echo 0)
    if (( now - last_alert < 600 )); then
        logger -t systemd-notify "Suppressing duplicate failure alert for ${FAILED_UNIT} (cooldown active)."
        exit 0
    fi
fi
touch "${cooldown_file}"

journal_logs=""
if command -v journalctl >/dev/null 2>&1; then
    journal_logs=$(journalctl -u "${FAILED_UNIT}" -n 10 --no-pager 2>/dev/null || true)
fi

body="Systemd unit '${FAILED_UNIT}' failed on ${HOSTNAME}."
if [[ -n "${journal_logs}" ]]; then
    body="${body}"$'\n\n'"Last 10 log entries:"$'\n'"${journal_logs}"
fi

logger -t systemd-notify "Systemd service ${FAILED_UNIT} failed on ${HOSTNAME}."
send_ntfy "alerts" "🚨 Systemd Execution Failure" "${body}" "urgent"
ping_hc "fail"

exit 0
