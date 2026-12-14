#!/usr/bin/env bash
set -Eeuo pipefail
profile=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
for script in "$profile/"*.sh; do bash -n "$script"; done
sh -n "$profile/rootfs/usr/local/libexec/charger-background"
sh -n "$profile/rootfs/usr/local/sbin/charger-mark-ready"
temp=$(mktemp -d)
trap 'rm -rf -- "$temp"' EXIT
# Check unit ordering without installing services or running the helpers on the
# build host. Stub only ExecStart in isolated copies; retain dependencies/timer.
for unit in charger-app-ready.target charger-app-ready.path charger-background.service charger-background.timer charger-splash.service; do
 sed 's|^ExecStart=.*|ExecStart=/usr/bin/true|' "$profile/rootfs/etc/systemd/system/$unit" > "$temp/$unit"
done
SYSTEMD_UNIT_PATH="$temp:/usr/lib/systemd/system" systemd-analyze verify --man=no "$temp/charger-app-ready.target" "$temp/charger-app-ready.path" "$temp/charger-background.service" "$temp/charger-background.timer" "$temp/charger-splash.service"
echo PROFILE_SHELL_AND_UNIT_GRAPH_OK
