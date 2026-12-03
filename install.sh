#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET_BIN="/usr/local/bin/tdf"
ENTRY_SCRIPT="${SCRIPT_DIR}/touch_deadzone_filter.py"

if [[ "${1:-}" == "--uninstall" ]]; then
    if [[ "$EUID" -ne 0 ]]; then
        exec sudo bash "$0" --uninstall
    fi
    if [[ -L "$TARGET_BIN" || -f "$TARGET_BIN" ]]; then
        rm -f "$TARGET_BIN"
        echo "[✓] Removed $TARGET_BIN"
    else
        echo "[*] $TARGET_BIN is not installed."
    fi
    exit 0
fi

if [[ "$EUID" -ne 0 ]]; then
    exec sudo bash "$0" "$@"
fi

chmod +x "$ENTRY_SCRIPT"
ln -sf "$ENTRY_SCRIPT" "$TARGET_BIN"
echo "[✓] Installed global command: $TARGET_BIN -> $ENTRY_SCRIPT"
echo ""
echo "You can now launch the full-screen TUI from anywhere with:"
echo "  sudo tdf"
echo "Or open in read-only mode (status, zones & web grid test):"
echo "  tdf"
