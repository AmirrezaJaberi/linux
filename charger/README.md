# Niawell Pi 3A+ fast boot

This directory records the current build/profile/installer sources, commissioned full configuration, and boot incident report. Kernel code at build: 04e2f7d34355570454fa70d8d35d8da85e7307f4; release: 6.18.68-v8-charger-fast1+.

User report on 2026-12-15: Splash approximately **8 seconds after power**, application HOME approximately **3 seconds later**, about **11 seconds total**. This is a user observation, not an instrumented guarantee; a 2–3 second Splash has not yet been demonstrated.

- [Complete Persian report and resolved incidents](docs/BOOT_REPORT_FA.md)
- [Config SD Card → Fast Kernel Boot → INSTALL / DEPLOY](docs/INSTALL_FA.md)
- [Build from source](profile/README.md)
- [Verification limits](docs/VALIDATION.md)
- [Current versions/checksums](releases/current.json)

LCD selection belongs to Config SD Card. The kernel package keeps the selected panel overlay/timing, supplies matching DTBs/modules, and supports the official 7-inch DSI pipeline and classic Waveshare 4.3-inch 800x480 generic DSI pipeline. The user-reported timing is not an independent Waveshare commissioning result. USB/touch remain available; Wi-Fi and Bluetooth are deferred rather than removed.

The compiled ZIP is published with [Provisioner](https://github.com/AmirrezaJaberi/rassbery_pi_provisioner). Application source, kernel and Splash can be replaced independently. The new Windows SD staging hook was added after the successful manual hardware run; its software checks do not replace a physical commissioning run.
