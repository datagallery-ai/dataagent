#!/bin/sh
# Resolve a Python interpreter that has the plugin's dependencies, then exec.
#
# Usage: run_with_python.sh <import-check> <script-or-module> [args...]
#
# Resolution order:
#   1. DE_AGENT_PYTHON (explicit override)
#   2. VIRTUAL_ENV/bin/python (the user activated a venv)
#   3. <plugin>/python-runtime/runtime/bin/python3 (bundled offline runtime)
#   4. <plugin>/.venv/bin/python (plugin-local venv)
#   5. python3 / python on PATH
#
# Values that are still unexpanded ``${VAR}`` placeholders are ignored.
set -u

check="${1:-}"
[ -n "$check" ] || { echo "run_with_python: missing import check" >&2; exit 2; }
shift
[ "$#" -gt 0 ] || { echo "run_with_python: missing script" >&2; exit 2; }

root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)

for candidate in \
    "${DE_AGENT_PYTHON:-}" \
    "${VIRTUAL_ENV:+$VIRTUAL_ENV/bin/python}" \
    "$root/python-runtime/runtime/bin/python3" \
    "$root/.venv/bin/python" \
    python3 \
    python
do
    case "$candidate" in
        ""|\$\{*) continue ;;
    esac
    if command -v "$candidate" >/dev/null 2>&1 \
        && "$candidate" -c "import sys; assert sys.version_info >= (3, 11); import $check" >/dev/null 2>&1; then
        exec "$candidate" "$@"
    fi
done

echo "de-agent: 未找到可导入 '$check' 的 Python；请先激活 venv、设置 DE_AGENT_PYTHON，或安装 requirements.txt" >&2
exit 127
