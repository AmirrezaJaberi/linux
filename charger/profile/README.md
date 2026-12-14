# Kernel build and package

The shipped Image is `6.18.68-v8-charger-fast1+`, built from Linux source commit `04e2f7d34355570454fa70d8d35d8da85e7307f4`. The commissioned full config is `commissioned-kernel.config`; `pi3a.fragment` records the intended changes. The Pi 3A+ remains the only supported kernel model.

On Ubuntu x86_64 install `git build-essential bc bison flex libssl-dev libelf-dev dwarves gcc-aarch64-linux-gnu python3 device-tree-compiler`. Use a workspace with `linux/`, `profile/`, `build/`, `artifacts/` as siblings:

```sh
mkdir -p ~/charger-build
cd ~/charger-build
git clone --depth 1 --branch rpi-6.18.y https://github.com/AmirrezaJaberi/linux.git linux
cp -a linux/charger/profile profile
./profile/prepare-kernel.sh
JOBS=6 ./profile/build-kernel.sh
python3 profile/package-kernel.py
```

Build scripts produce a static ARM64 splash renderer from `splash.c`, then matching Image, DTBs, overlays and modules. No Pi is modified by building. To reproduce the commissioned configuration rather than regenerate the fragment, copy `commissioned-kernel.config` to `build/pi3a-fastboot/.config` before building. Artifacts include the source commit actually used, config and every file checksum. Compiler, timestamps and later source changes can change binary hashes.

`artifacts/charger-fastboot-pi3a.zip` is a flat `charger-kernel-v1` bundle. Validate SHA256SUMS before installing. Splash is an external P6 PPM at 800×480; PNG/JPEG/TGA selection and fitting happens in Provisioner. The image is not compiled into Linux.

For a verified offline rootfs, run `bash install.sh PACKAGE ROOT BOOT SELECTED.ppm`. On a live Pi, `ROOT=/` validates model, USB gadget, display and prior provisioning. `CHARGER_FIRST_BOOT_STAGE=1` is reserved for the SD bootstrap: it retains initial cloud/network provisioning; full Deploy applies the final deferred-service profile afterward. Keep original boot configuration for rollback.

LCD overlay selection belongs to Config SD Card. Both `vc4-kms-dsi-7inch` and classic `vc4-kms-dsi-waveshare-800x480` have matching package overlays; the latter uses the built-in generic panel-dsi support in panel-simple. Other Waveshare models need their own validated profile. The reported 8-second splash plus 3-second HOME applies only to the user's commissioned hardware, not every supported driver.

Do not treat QEMU as an optical timing or DSI/touch acceptance test. The raspi3ap model lacks parts of the downstream power/display hardware; a downstream power-domain probe produced a QEMU-only external-abort panic during diagnosis. Hardware boots are the acceptance authority.
