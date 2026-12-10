#!/bin/sh
# Usage: sudo ./uninstall.sh
# Removes only what install.sh created. Safe to run again.
set -eu

[ "$(id -u)" -eq 0 ] || { echo "ERROR: run with sudo" >&2; exit 1; }

if [ -f /etc/systemd/system/jammy-bond-probe.timer ]; then
    echo "systemctl disable --now jammy-bond-probe.timer"
    systemctl disable --now jammy-bond-probe.timer
fi
for file in \
    /etc/systemd/system/jammy-bond-probe.timer \
    /etc/systemd/system/jammy-bond-probe.service \
    /etc/default/jammy-bond-probe \
    /usr/local/libexec/jammy-bond-probe \
    /var/lib/prometheus/node-exporter/jammy-bond-probe.prom
do
    echo "remove $file"
    rm -f "$file"
done
echo "systemctl daemon-reload"
systemctl daemon-reload
