#!/usr/bin/env bash
# Enables the touchscreen by temporarily disabling the udev block rule
set -e

if [ "$EUID" -ne 0 ]; then
    echo "Please run as root: sudo ./scripts/enable_touchscreen.sh"
    exit 1
fi

if [ -f /etc/udev/rules.d/99-disable-touchscreen.rules ]; then
    mv /etc/udev/rules.d/99-disable-touchscreen.rules /etc/udev/rules.d/99-disable-touchscreen.rules.bak
    udevadm control --reload-rules
    udevadm trigger
    echo "[✓] Touchscreen re-enabled in udev & libinput!"
elif [ -f /etc/udev/rules.d/99-disable-touchscreen.rules.bak ]; then
    echo "[*] Touchscreen is already enabled (udev rule is disabled as .bak)."
else
    echo "[*] No 99-disable-touchscreen.rules found."
fi

# Also check modprobe blacklist
if [ -f /etc/modprobe.d/blacklist-touchscreen.conf ]; then
    mv /etc/modprobe.d/blacklist-touchscreen.conf /etc/modprobe.d/blacklist-touchscreen.conf.bak
    modprobe hid_multitouch 2>/dev/null || true
    echo "[✓] hid_multitouch driver unblacklisted."
fi

echo "[✓] Done! Your display server / libinput can now receive touchscreen inputs."
