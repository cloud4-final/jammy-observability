#!/bin/sh
# Usage: sudo ./install.sh <bond> <primary>
# Installs only the probe, its units and its env file. Safe to run again.
set -eu

if [ "$#" -ne 2 ]; then
    echo "usage: sudo $0 <bond> <primary>" >&2
    exit 2
fi
bond=$1
primary=$2
here=$(cd "$(dirname "$0")" && pwd)
textfile_dir=/var/lib/prometheus/node-exporter

[ "$(id -u)" -eq 0 ] || { echo "ERROR: run with sudo" >&2; exit 1; }
[ -d "$textfile_dir" ] || { echo "ERROR: $textfile_dir is missing" >&2; exit 1; }
grep -qx "Slave Interface: $primary" "/proc/net/bonding/$bond" || {
    echo "ERROR: $primary is not a slave of $bond" >&2
    exit 1
}

echo "install /usr/local/libexec/jammy-bond-probe"
install -D -m 0755 "$here/jammy-bond-probe" /usr/local/libexec/jammy-bond-probe
echo "write /etc/default/jammy-bond-probe (BOND=$bond PRIMARY=$primary)"
printf 'BOND=%s\nPRIMARY=%s\n' "$bond" "$primary" > /etc/default/jammy-bond-probe
chmod 0644 /etc/default/jammy-bond-probe
echo "install /etc/systemd/system/jammy-bond-probe.service and .timer"
install -m 0644 "$here/jammy-bond-probe.service" "$here/jammy-bond-probe.timer" /etc/systemd/system/
echo "systemctl daemon-reload; enable --now jammy-bond-probe.timer; run the probe once"
systemctl daemon-reload
systemctl enable --now jammy-bond-probe.timer
systemctl start jammy-bond-probe.service
cat "$textfile_dir/jammy-bond-probe.prom"
