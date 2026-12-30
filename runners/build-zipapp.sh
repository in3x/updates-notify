#!/usr/bin/env bash
# ==============================================================================
# build-zipapp.sh
# Builds the standalone updates-notify.pyz zipapp using python3 -m zipapp
# ==============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

OUTPUT_FILE="${1:-${REPO_DIR}/dist/updates-notify.pyz}"
SRC_DIR="${REPO_DIR}/src"

# Enforce Python stdlib-only imports (fail if third-party site-packages imported)
forbidden=$(grep -rEho '^\s*(import|from)\s+[a-zA-Z_][a-zA-Z_0-9.]*' "${SRC_DIR}" --include='*.py' \
    | sed -E 's/^\s*(import|from)\s+//' | cut -d. -f1 | sort -u \
    | grep -v -E '^(updates_notify|__future__)$' \
    | while read -r mod; do
        python3 - "${mod}" <<'PYEOF' || echo "${mod}"
import importlib.util, sys, sysconfig
stdlib = sysconfig.get_path("stdlib")
spec = importlib.util.find_spec(sys.argv[1])
if spec is None or spec.origin is None:
    sys.exit(1)
origin = spec.origin
if origin in ("frozen", "builtin", "built-in"):
    sys.exit(0)
if "site-packages" in origin or "dist-packages" in origin or not origin.startswith(stdlib):
    sys.exit(1)
sys.exit(0)
PYEOF
    done)

if [[ -n "${forbidden}" ]]; then
    echo "[-] Error: non-stdlib imports detected: ${forbidden}" >&2
    exit 1
fi

mkdir -p "$(dirname "${OUTPUT_FILE}")"

STAGE_DIR="$(mktemp -d)"
trap 'rm -rf "${STAGE_DIR}"' EXIT

cp -r "${REPO_DIR}/src/updates_notify" "${STAGE_DIR}/"

echo "==> Building standalone zipapp: ${OUTPUT_FILE}"
python3 -m zipapp \
    "${STAGE_DIR}" \
    -o "${OUTPUT_FILE}" \
    --python "/usr/bin/env python3" \
    --main "updates_notify.cli:main"

chmod 0755 "${OUTPUT_FILE}"
echo "[OK] Built executable zipapp: ${OUTPUT_FILE}"
"${OUTPUT_FILE}" --version
