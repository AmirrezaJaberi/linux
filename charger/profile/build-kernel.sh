#!/usr/bin/env bash
set -Eeuo pipefail
profile=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
base=$(cd -- "$profile/.." && pwd)
export ARCH=arm64 CROSS_COMPILE=aarch64-linux-gnu-
mkdir -p "$profile/rootfs/usr/local/libexec"
aarch64-linux-gnu-gcc -O2 -Wall -Wextra -static "$profile/splash.c" -o "$profile/rootfs/usr/local/libexec/charger-splash"
build="$base/build/pi3a-fastboot"
[[ -f "$build/.config" ]] || "$profile/prepare-kernel.sh"
make -C "$base/linux" O="$build" -j"${JOBS:-2}" Image Image.gz modules dtbs
release=$(make -s -C "$base/linux" O="$build" kernelrelease)
dest="$base/artifacts/$release"
mkdir -p "$dest/boot/overlays" "$dest/rootfs"
make -C "$base/linux" O="$build" INSTALL_MOD_PATH="$dest/rootfs" INSTALL_MOD_STRIP=1 modules_install
cp "$build/arch/arm64/boot/Image" "$dest/boot/kernel8-fastboot.img"
cp "$build/arch/arm64/boot/Image.gz" "$dest/boot/kernel8-fastboot.img.gz"
cp "$build/arch/arm64/boot/dts/broadcom/"*.dtb "$dest/boot/"
cp "$build/arch/arm64/boot/dts/overlays/"*.dtbo "$dest/boot/overlays/"
cp "$base/linux/arch/arm64/boot/dts/overlays/README" "$dest/boot/overlays/"
cp "$build/.config" "$dest/kernel.config"
git -C "$base/linux" rev-parse HEAD > "$dest/source-commit.txt"
(cd "$dest" && find boot rootfs -type f -print0 | sort -z | xargs -0 sha256sum > SHA256SUMS)
echo "Matching kernel/DTBs/modules staged at $dest; nothing installed on a Pi."
