#!/usr/bin/env bash
# One-click installer for the de-agent CodeAgent plugin on Linux.
#
# Usage:
#   ./install-linux.sh [--marketplace-dir DIR] [--skip-uninstall]
#                      [--download-history-sql] [--persist]
#
# The script installs from the marketplace directory that contains it, using
# the bundled Python runtime (no system Python or PyPI access required).
set -euo pipefail

PLUGIN_NAME="de-agent"
MARKETPLACE_NAME="de-agent-market"
MARKETPLACE_DIR=""
SKIP_UNINSTALL=0
DOWNLOAD_HISTORY_SQL=0
PERSIST=0

usage() {
    sed -n '2,8p' "$0" | sed 's/^# \{0,1\}//'
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --marketplace-dir)
            MARKETPLACE_DIR="${2:-}"
            shift 2
            ;;
        --skip-uninstall)
            SKIP_UNINSTALL=1
            shift
            ;;
        --download-history-sql)
            DOWNLOAD_HISTORY_SQL=1
            shift
            ;;
        --persist)
            PERSIST=1
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "install-linux: unknown argument: $1" >&2
            usage >&2
            exit 2
            ;;
    esac
done

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
if [ -z "$MARKETPLACE_DIR" ]; then
    MARKETPLACE_DIR="$SCRIPT_DIR"
fi
if [ ! -d "$MARKETPLACE_DIR" ]; then
    echo "ERROR: marketplace directory not found: $MARKETPLACE_DIR" >&2
    exit 1
fi
MARKETPLACE_DIR=$(CDPATH= cd -- "$MARKETPLACE_DIR" && pwd)

PYTHON_EXE="$MARKETPLACE_DIR/plugins/$PLUGIN_NAME/python-runtime/runtime/bin/python3"
if [ ! -x "$PYTHON_EXE" ]; then
    echo "ERROR: bundled Python not found: $PYTHON_EXE" >&2
    echo "Rebuild the package with --bundle-python." >&2
    exit 1
fi

if ! command -v codeagent >/dev/null 2>&1; then
    echo "ERROR: codeagent was not found on PATH. Install the CodeAgent CLI first." >&2
    exit 1
fi

echo "==> Checking bundled Python: $PYTHON_EXE"
"$PYTHON_EXE" -c "import sys; assert sys.version_info >= (3, 11), sys.version; import mcp, sqlglot, httpx, pydantic, yaml, sqlparse, loguru, dotenv"

if [ "$SKIP_UNINSTALL" -eq 0 ]; then
    echo "==> Checking for a previous $PLUGIN_NAME install"
    if codeagent plugin list 2>&1 | grep -q "$PLUGIN_NAME@"; then
        echo "==> Removing the previous $PLUGIN_NAME install"
        codeagent plugin uninstall "$PLUGIN_NAME" --scope user --keep-data || {
            echo "ERROR: failed to uninstall the existing $PLUGIN_NAME." >&2
            echo "Close CodeAgent and retry, or run: codeagent plugin uninstall $PLUGIN_NAME --scope user" >&2
            exit 1
        }
    else
        echo "No existing $PLUGIN_NAME install found."
    fi
fi

echo "==> Adding local marketplace: $MARKETPLACE_DIR"
codeagent plugin marketplace add "$MARKETPLACE_DIR" || {
    echo "ERROR: failed to add marketplace '$MARKETPLACE_NAME'." >&2
    exit 1
}

echo "==> Installing $PLUGIN_NAME@$MARKETPLACE_NAME"
codeagent plugin install "$PLUGIN_NAME@$MARKETPLACE_NAME" --scope user || {
    echo "ERROR: failed to install $PLUGIN_NAME@$MARKETPLACE_NAME." >&2
    echo "Close CodeAgent, then run: codeagent plugin uninstall $PLUGIN_NAME --scope user; codeagent plugin install $PLUGIN_NAME@$MARKETPLACE_NAME --scope user" >&2
    exit 1
}

if [ "$DOWNLOAD_HISTORY_SQL" -eq 1 ]; then
    DOWNLOAD_SCRIPT="$MARKETPLACE_DIR/plugins/$PLUGIN_NAME/scripts/download_history_sql.py"
    if [ -f "$DOWNLOAD_SCRIPT" ]; then
        echo "==> Downloading history SQL corpus (this may take 5-10 minutes)"
        "$PYTHON_EXE" "$DOWNLOAD_SCRIPT" --if-enabled || \
            echo "WARNING: history SQL corpus download failed; the plugin still works without it." >&2
    else
        echo "WARNING: history SQL download script not found: $DOWNLOAD_SCRIPT" >&2
    fi
fi

if [ "$PERSIST" -eq 1 ]; then
    EXPORT_LINE="export DE_AGENT_PYTHON=\"$PYTHON_EXE\""
    RC_FILE="${HOME}/.bashrc"
    if ! grep -Fq "$EXPORT_LINE" "$RC_FILE" 2>/dev/null; then
        {
            echo ""
            echo "# de-agent bundled Python"
            echo "$EXPORT_LINE"
        } >> "$RC_FILE"
        echo "DE_AGENT_PYTHON written to $RC_FILE"
    fi
fi

echo ""
echo "==> Verifying"
codeagent plugin list
codeagent mcp list

echo ""
echo "Done."
echo "Restart CodeAgent to load the plugin."
echo "Optional: export DE_AGENT_PYTHON=\"$PYTHON_EXE\" (or rerun with --persist)"
