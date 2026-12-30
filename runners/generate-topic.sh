#!/usr/bin/env bash
# ==============================================================================
# generate-topic.sh
# Backward-compatible wrapper delegating to updates-notify.pyz topic
# ==============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

show_help() {
    cat <<'EOF'
Usage:
  Generate topics:   generate-topic.sh <group> <user> [output-file]
  Rotate secret:     generate-topic.sh (--rotate-secret | --rotate-emergency) <group> [config-file]

Generate unique 3-channel NTFY topics and cryptographic fleet secrets,
or rotate fleet secrets for an existing site configuration.

Arguments:
  <group>        System group name (alphanumeric and hyphens, e.g. 'homelab', 'in3x-test')
  <user>         NTFY username/email authorized to trigger remote actions (REQUIRED when generating)
  [output-file]  Target path (default: ~/.config/updates-notify/site-conf/<group>/99-local.conf)
  [config-file]  Existing config to rotate (default: ~/.config/updates-notify/site-conf/<group>/99-local.conf or /etc)

Options:
  -h, --help          Show this help message and exit
  --rotate-secret     Perform routine secret rotation (keeps prior secret valid for 24h grace window)
  --rotate-emergency  Perform emergency secret rotation (immediate revocation & nonce store wipe)

Examples:
  ./runners/generate-topic.sh in3x-test admin@example.com
  ./runners/generate-topic.sh in3x-test admin@example.com ~/.config/updates-notify/site-conf/in3x-test/99-local.conf
  ./runners/generate-topic.sh --rotate-secret in3x-test
  ./runners/generate-topic.sh --rotate-emergency in3x-test /etc/conditional-reboot.conf.d/99-local.conf
EOF
}

if [[ "${1:-}" == "-h" || "${1:-}" == "--help" ]]; then
    show_help
    exit 0
fi

if [[ $# -eq 0 ]]; then
    show_help >&2
    echo "" >&2
    echo "[-] Error: System group name is required." >&2
    exit 2
fi

if [[ "$1" != "--rotate-secret" && "$1" != "--rotate-emergency" && $# -lt 2 ]]; then
    echo "[-] Error: NTFY valid user is required when generating topics." >&2
    echo "    Usage:   generate-topic.sh <group> <user> [output-file]" >&2
    echo "    Example: generate-topic.sh $1 admin@example.com" >&2
    exit 1
fi

if [[ -d "${SCRIPT_DIR}/../src/updates_notify" ]]; then
    export PYTHONPATH="${SCRIPT_DIR}/../src"
    exec python3 -m updates_notify.cli topic "$@"
elif [[ -x "${SCRIPT_DIR}/../dist/updates-notify.pyz" ]]; then
    exec "${SCRIPT_DIR}/../dist/updates-notify.pyz" topic "$@"
elif [[ -f "${SCRIPT_DIR}/../dist/updates-notify.pyz" ]]; then
    exec python3 "${SCRIPT_DIR}/../dist/updates-notify.pyz" topic "$@"
elif [[ -x "/opt/updates-notify/libexec/updates-notify.pyz" ]]; then
    exec /opt/updates-notify/libexec/updates-notify.pyz topic "$@"
elif [[ -f "/opt/updates-notify/libexec/updates-notify.pyz" ]]; then
    exec python3 /opt/updates-notify/libexec/updates-notify.pyz topic "$@"
elif [[ -x "/usr/local/libexec/updates-notify.pyz" ]]; then
    exec /usr/local/libexec/updates-notify.pyz topic "$@"
elif [[ -f "/usr/local/libexec/updates-notify.pyz" ]]; then
    exec python3 /usr/local/libexec/updates-notify.pyz topic "$@"
else
    echo "Error: updates-notify.pyz not found." >&2
    exit 1
fi
