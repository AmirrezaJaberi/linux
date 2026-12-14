#!/usr/bin/env bash
set -Eeuo pipefail
profile=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
base=$(cd -- "$profile/.." && pwd)
build="$base/build/pi3a-fastboot"
mkdir -p "$build" "$base/reports"
make -C "$base/linux" O="$build" ARCH=arm64 CROSS_COMPILE=aarch64-linux-gnu- bcm2711_defconfig
KCONFIG_CONFIG="$build/.config" "$base/linux/scripts/kconfig/merge_config.sh" -m -O "$build" "$build/.config" "$profile/pi3a.fragment"
make -C "$base/linux" O="$build" ARCH=arm64 CROSS_COMPILE=aarch64-linux-gnu- olddefconfig
python3 - "$profile/pi3a.fragment" "$build/.config" <<'PY'
import sys
def read(path):
    result={}
    for line in open(path):
        if line.startswith('# CONFIG_') and line.strip().endswith(' is not set'):
            result[line.split()[1]]='n'
        if line.startswith('CONFIG_') and '=' in line:
            key,value=line.strip().split('=',1); result[key]=value
    return result
expected,actual=map(read,sys.argv[1:])
errors=[f'{key}: expected {value}, got {actual.get(key)}' for key,value in expected.items() if actual.get(key)!=value]
if errors: raise SystemExit('\n'.join(errors))
print('FASTBOOT_CONFIG_VERIFIED')
PY
make -C "$base/linux" O="$build" ARCH=arm64 CROSS_COMPILE=aarch64-linux-gnu- -j2 prepare
cp "$build/.config" "$base/reports/pi3a-fastboot.config"
echo 'Prepared ARM64 configuration; no Raspberry Pi or Ubuntu boot files changed.'
