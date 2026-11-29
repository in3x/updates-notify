#!/usr/bin/env bash
# ==============================================================================
# remote-update-listener.sh
# Backward-compatible wrapper delegating to updates-notify.pyz listen
# ==============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [[ -x "/opt/updates-notify/libexec/updates-notify.pyz" ]]; then
    exec /opt/updates-notify/libexec/updates-notify.pyz listen "$@"
elif [[ -f "/opt/updates-notify/libexec/updates-notify.pyz" ]]; then
    exec python3 /opt/updates-notify/libexec/updates-notify.pyz listen "$@"
elif [[ -x "/usr/local/libexec/updates-notify.pyz" ]]; then
    exec /usr/local/libexec/updates-notify.pyz listen "$@"
elif [[ -f "/usr/local/libexec/updates-notify.pyz" ]]; then
    exec python3 /usr/local/libexec/updates-notify.pyz listen "$@"
elif [[ -x "${SCRIPT_DIR}/../dist/updates-notify.pyz" ]]; then
    exec "${SCRIPT_DIR}/../dist/updates-notify.pyz" listen "$@"
elif [[ -f "${SCRIPT_DIR}/../dist/updates-notify.pyz" ]]; then
    exec python3 "${SCRIPT_DIR}/../dist/updates-notify.pyz" listen "$@"
elif [[ -d "${SCRIPT_DIR}/../src/updates_notify" ]]; then
    export PYTHONPATH="${SCRIPT_DIR}/../src"
    exec python3 -m updates_notify.cli listen "$@"
else
    echo "Error: updates-notify.pyz not found." >&2
    exit 1
fi
