#!/usr/bin/env bash
# Disables the touchscreen completely using udev rule (emergency killswitch)
set -e

if [ "$EUID" -ne 0 ]; then
    echo "Please run as root: sudo ./scripts/disable_touchscreen.sh"
    exit 1
fi

if [ -f /etc/udev/rules.d/99-disable-touchscreen.rules.bak ]; then
    mv /etc/udev/rules.d/99-disable-touchscreen.rules.bak /etc/udev/rules.d/99-disable-touchscreen.rules
    udevadm control --reload-rules
    udevadm trigger
    echo "[✓] Touchscreen disabled via udev."
elif [ -f /etc/udev/rules.d/99-disable-touchscreen.rules ]; then
    echo "[*] Touchscreen is already disabled."
else
    echo 'ACTION=="add|change",KERNEL=="event[0-9]*",ENV{ID_INPUT_TOUCHSCREEN}=="1",ENV{LIBINPUT_IGNORE_DEVICE}="1"' > /etc/udev/rules.d/99-disable-touchscreen.rules
    udevadm control --reload-rules
    udevadm trigger
    echo "[✓] Created udev rule and disabled touchscreen."
fi
