#!/bin/bash
# Install what silvia-pi needs on Raspberry Pi OS, then install and start its
# systemd service (see the Makefile). Safe to run again.
#
#   sudo ./setup.sh
#
# It does not set up the PiTFT display or Wi-Fi: do those first.
set -euo pipefail

BASEDIR=$(dirname "$(readlink -f "$0")")

if [ "$(id -u)" -ne 0 ]; then
  echo "Run with sudo" >&2
  exit 1
fi

have_module() {
  python3 -c "import $1" >/dev/null 2>&1
}

echo "Installing system packages..."
apt-get update
# git: the update entry of the timer menu.  make, logrotate: the service install.
# No recommended packages: pygame's would bring in a desktop's worth (GTK, icon
# themes, Mesa), several hundred MB that a headless controller never loads.
apt-get install -y --no-install-recommends git make logrotate \
  python3 python3-pygame python3-gpiozero

# Wifi setup from the menu (wifi.py) turns the machine into a hotspot for a moment.
# NetworkManager needs dnsmasq's program for that; the machine works without it.
apt-get install -y --no-install-recommends dnsmasq-base \
  || echo "dnsmasq-base not installed: wifi setup from the menu will not work"

# RPi.GPIO comes from python3-rpi-lgpio or python3-rpi.gpio depending on the OS
# release, and the two conflict: keep whichever is there, else try them in turn.
if ! have_module RPi.GPIO; then
  apt-get install -y python3-rpi-lgpio || apt-get install -y python3-rpi.gpio
fi

# gpiozero's preferred pin library on current kernels; older releases do not have it.
if ! have_module lgpio; then
  apt-get install -y python3-lgpio || echo "python3-lgpio not available, continuing without it"
fi

echo "Checking the Python modules..."
missing=0
for module in pygame gpiozero RPi.GPIO; do
  if have_module "$module"; then
    echo "  $module ok"
  else
    echo "  $module MISSING" >&2
    missing=1
  fi
done
if [ "$missing" -ne 0 ]; then
  echo "Some modules could not be installed, not installing the service." >&2
  exit 1
fi

# The backlight is dimmed with wiringPi's gpio command (buttons.py), which
# current Raspberry Pi OS no longer packages. Everything else works without it.
if ! command -v gpio >/dev/null 2>&1; then
  echo "Note: the 'gpio' command is not installed, so the backlight will not dim."
fi

echo "Installing systemd service and logrotate config..."
make -C "$BASEDIR" install

echo "Installation complete."
