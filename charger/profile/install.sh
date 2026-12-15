#!/usr/bin/env bash
set -Eeuo pipefail
[[ $EUID == 0 ]] || { echo 'Run installer as root.'; exit 1; }
stage=$(realpath -- "${1:?package folder}")
root=$(realpath -- "${2:-/}")
firmware=$(realpath -- "${3:-/boot/firmware}")
splash=$(realpath -- "${4:-$stage/splash.ppm}")
[[ -s "$splash" && -f "$firmware/config.txt" && -f "$firmware/cmdline.txt" ]] || exit 2
if [[ "$root" == / ]]; then
 findmnt -n -o OPTIONS / | grep -Eq '(^|,)rw(,|$)' || { echo 'Root filesystem is read-only; repair it offline before installing a kernel.'; exit 10; }
 if dmesg | grep -E 'EXT4-fs (error|warning).*' >/dev/null; then
  echo 'EXT4 errors/warnings were reported during this boot; repair/check the SD offline, then reboot before kernel installation.'; exit 10
 fi
 tr '\0' '\n' < /proc/device-tree/model | grep -q '^Raspberry Pi 3 Model A Plus' || exit 3
 [[ $(getconf LONG_BIT) == 64 && -c /dev/ttyGS0 ]] || exit 4
 [[ $(cat /sys/class/graphics/fb0/virtual_size) == 800,480 ]] || exit 5
 if grep -Eq '^[[:space:]]*dtoverlay=vc4-kms-dsi-waveshare-800x480(,|[[:space:]]*$)' "$firmware/config.txt"; then
  # Built-in panel-simple may have no /sys/module entry; its bound DSI
  # device proves that the driver is actually active on this board.
  if [[ ! -d /sys/module/panel_simple ]] && ! find /sys/bus/mipi-dsi/drivers/panel-simple-dsi -mindepth 1 -maxdepth 1 -type l ! -name module -print -quit 2>/dev/null | grep -q .; then
   echo 'Waveshare generic DSI panel driver is not active.'; exit 6
  fi
 else
  grep -q 'tc358762' /proc/modules || [[ -d /sys/module/tc358762 ]] || { echo 'Display bridge does not match package.'; exit 6; }
 fi
fi
[[ $(readlink -f "$root/lib") == "$root/usr/lib" || ( "$root" == / && $(readlink -f /lib) == /usr/lib ) ]] || exit 7
(cd "$stage" && sha256sum -c SHA256SUMS)
if [[ "${CHARGER_FIRST_BOOT_STAGE:-0}" != 1 && -x "$root/usr/bin/cloud-init" ]]; then
 completed=$(find "$root/var/lib/cloud/instances" -maxdepth 2 -type f -name boot-finished -print -quit 2>/dev/null || true)
 if [[ -z "$completed" ]]; then
  [[ "$root" != / && -f "$root/etc/charger-offline-provisioned" ]] || { echo 'Initial provisioning is not complete.'; exit 8; }
  grep -q '^pi:' "$root/etc/passwd" || exit 8
  [[ -s "$root/etc/ssh/ssh_host_ed25519_key" ]] || exit 8
 fi
fi
release=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["release"])' "$stage/kernel.json")
[[ $(df -Pk "$root" | awk 'NR==2 {print $4}') -gt 700000 ]] || { echo 'Root space too low.'; exit 8; }
[[ $(df -Pk "$firmware" | awk 'NR==2 {print $4}') -gt 80000 ]] || { echo 'Boot space too low.'; exit 8; }
python3 "$stage/install_payload.py" "$stage" "$root" "$firmware"
depmod -b "$root" -a "$release"
for driver in vc4 g_serial ext4 tc358762 panel-simple rpi-panel-attiny-regulator; do
 grep -Eq "/${driver//-/.}.ko$|/${driver//-/_}.ko$" "$root/usr/lib/modules/$release/modules.builtin" || { echo "Missing built-in $driver"; exit 9; }
done
# The userspace layer is shipped independently inside a small regular-file tar.
python3 "$stage/install_profile.py" "$stage/profile.tar.gz" "$root"
install -m 644 "$splash" "$root/usr/share/charger-fastboot/splash.ppm"
if [[ -f "$root/usr/local/libexec/charger-hardware-install.py" ]]; then
 python3 "$root/usr/local/libexec/charger-hardware-install.py" "$root" "$firmware"
fi
account=pi
if grep -q '^niawell:' "$root/etc/passwd"; then account=niawell; fi
printf 'd /run/charger-fastboot 0755 %s %s -\n' "$account" "$account" > "$root/etc/tmpfiles.d/charger-fastboot.conf"
if [[ "${CHARGER_FIRST_BOOT_STAGE:-0}" != 1 ]]; then
for unit in NetworkManager.service NetworkManager-dispatcher.service wpa_supplicant.service bluetooth.service hciuart.service systemd-timesyncd.service avahi-daemon.service avahi-daemon.socket; do
 systemctl --root="$root" disable "$unit" 2>/dev/null || true
done
fi
systemctl --root="$root" mask NetworkManager-wait-online.service getty@tty1.service
for pair in 'dbus-org.bluez.service:bluetooth.service' 'dbus-fi.w1.wpa_supplicant1.service:wpa_supplicant.service' 'dbus-org.freedesktop.nm-dispatcher.service:NetworkManager-dispatcher.service'; do
 alias=${pair%%:*}; unit=${pair#*:}
 if [[ -f "$root/usr/lib/systemd/system/$unit" ]]; then ln -sfn "/usr/lib/systemd/system/$unit" "$root/etc/systemd/system/$alias"; fi
done
mkdir -p "$root/etc/cloud"
if [[ "${CHARGER_FIRST_BOOT_STAGE:-0}" != 1 ]]; then touch "$root/etc/cloud/cloud-init.disabled"; fi
systemctl --root="$root" enable charger-background.timer charger-app-ready.path charger-splash.service charger-cloud-cache-repair.service
[[ -e "$root/etc/fstab.before-charger-fast1" ]] || cp -p "$root/etc/fstab" "$root/etc/fstab.before-charger-fast1"
python3 - "$root/etc/fstab" <<'PY'
from pathlib import Path
import sys,os,tempfile
p=Path(sys.argv[1]);out=[]
text=p.read_text()
if not any(len(line.split()) >= 3 and line.split()[1:3] == ['/', 'ext4'] for line in text.splitlines() if not line.lstrip().startswith('#')):
    raise SystemExit('Invalid root fstab; refusing to rewrite it')
for line in text.splitlines():
    fields=line.split()
    if fields and not line.lstrip().startswith('#') and len(fields)>=6 and fields[1]=='/boot/firmware':
        options=fields[3].split(',')
        for option in ('noauto','x-systemd.automount'):
            if option not in options: options.append(option)
        fields[3]=','.join(options);line=chr(9).join(fields)
    out.append(line)
data=(chr(10).join(out)+chr(10)).encode()
fd,name=tempfile.mkstemp(prefix='.fstab-fastboot-',dir=p.parent)
try:
    with os.fdopen(fd,'wb') as f:f.write(data);f.flush();os.fsync(f.fileno())
    os.chmod(name,p.stat().st_mode & 0o777)
    os.replace(name,p)
    directory=os.open(p.parent,os.O_RDONLY)
    try:os.fsync(directory)
    finally:os.close(directory)
    if p.read_bytes()!=data:raise SystemExit('fstab readback failed')
finally:
    Path(name).unlink(missing_ok=True)
PY
for unit in plymouth-start.service plymouth-quit.service plymouth-quit-wait.service plymouth-read-write.service; do
 systemctl --root="$root" mask "$unit"
done
# Keep only the tiny config files for an immediate rollback, not a card image.
[[ -e "$firmware/config.txt.before-charger-fast1" ]] || cp -p "$firmware/config.txt" "$firmware/config.txt.before-charger-fast1"
[[ -e "$firmware/cmdline.txt.before-charger-fast1" ]] || cp -p "$firmware/cmdline.txt" "$firmware/cmdline.txt.before-charger-fast1"
install -m 644 "$stage/kernel8-fastboot.img" "$firmware/kernel8-fastboot.img.new"
cmp "$stage/kernel8-fastboot.img" "$firmware/kernel8-fastboot.img.new"
mv "$firmware/kernel8-fastboot.img.new" "$firmware/kernel8-fastboot.img"
python3 - "$firmware" <<'PY'
from pathlib import Path
import sys,os
fw=Path(sys.argv[1])
def write(path,text):
    data=text.encode();temporary=path.with_name(path.name+'.new')
    with temporary.open('wb') as f:f.write(data);f.flush();os.fsync(f.fileno())
    temporary.replace(path)
    if path.read_bytes()!=data:raise SystemExit('Boot file readback failed: '+str(path))
lines=[];managed=False
keys={'disable_splash','kernel','auto_initramfs','device_tree','overlay_prefix','camera_auto_detect','cmdline'}
for line in (fw/'config.txt').read_text().splitlines():
    value=line.strip()
    if value=='# CHARGER_FASTBOOT_BEGIN':managed=True;continue
    if value=='# CHARGER_FASTBOOT_END':managed=False;continue
    if managed and (value.split('=',1)[0] in keys or value.startswith('dtparam=audio=')):
        continue
    lines.append(line)
text='\n'.join(lines).rstrip()
text+='\n# CHARGER_FASTBOOT_BEGIN\n[all]\ndisable_splash=1\nkernel=kernel8-fastboot.img\nauto_initramfs=0\ndevice_tree=charger-fastboot/bcm2710-rpi-3-b-plus.dtb\noverlay_prefix=charger-fastboot/overlays/\ncamera_auto_detect=0\ndtparam=audio=off\n'
tokens=(fw/'cmdline.txt').read_text().split()
tokens=[t for t in tokens if not t.startswith(('console=','fullscreen_logo','fbcon=','systemd.mask=plymouth')) and t!='logo.nologo']
for token in ('console=serial0,115200','console=tty1','quiet','loglevel=3','logo.nologo','vt.global_cursor_default=0','modules-load=dwc2,g_serial','systemd.wants=serial-getty@ttyGS0.service'):
    if token not in tokens: tokens.append(token)
write(fw/'cmdline-charger-fastboot.txt',' '.join(tokens)+'\n')
text+='cmdline=cmdline-charger-fastboot.txt\n# CHARGER_FASTBOOT_END\n'
write(fw/'config.txt',text)
PY
if [[ "$root" == / ]]; then
 systemctl daemon-reload
fi
sync
echo CHARGER_KERNEL_STAGED=1
echo 'Reboot and measure; a successful install does not certify timing.'
