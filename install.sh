#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET_BIN="/usr/local/bin/tdf"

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

export PATH="$HOME/.cargo/bin:$PATH"
if ! command -v cargo >/dev/null 2>&1; then
    echo "[!] cargo not found. Install Rust via rustup or your package manager."
    exit 1
fi

echo "[*] Building optimized release binary (tdf)..."
cargo build --release --manifest-path "${SCRIPT_DIR}/Cargo.toml"

BIN_SRC="${SCRIPT_DIR}/target/release/tdf"
if [[ "$EUID" -ne 0 ]]; then
    sudo install -Dm755 "$BIN_SRC" "$TARGET_BIN"
else
    install -Dm755 "$BIN_SRC" "$TARGET_BIN"
fi

echo "[✓] Installed native binary: $TARGET_BIN ($(du -h "$TARGET_BIN" | cut -f1))"
echo ""
echo "Launch the 4-tab TUI from anywhere with:"
echo "  sudo tdf"
echo "Or open the native fullscreen touch grid tester (no sudo needed to view/test):"
echo "  tdf --grid-test"
