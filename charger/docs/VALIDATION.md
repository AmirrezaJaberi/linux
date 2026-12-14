# Verification — 2026.12.15

Release checks cover SD staging/ordering/idempotence, refusing corrupt bundles and wrong LCD selections, preserving LCD configuration, Imager first-run preservation, kernel checksum/payload identity, both panel driver dependencies, boot acceptance, exact Debian recovery and cache preservation, USB gadget normalization and PIC simulator behavior. The GUI is rendered and its new button is checked next to Config SD Card; the old Fast Boot (Optimize) action is absent.

- Windows: the selected release suite has 35 tests, with the POSIX shell-only test skipped there.
- Ubuntu: all 7 SD staging tests, including `bash -n` on the generated first-boot installer, pass.
- Qt HMI: 13 V24 tests pass on Ubuntu (the UART service requires POSIX termios).
- PIC: 2 calibrated AC alarm math tests pass using the host compiler. CCS firmware/HEX compilation and physical flashing are not claimed.
- Kernel/package install: 376 files were verified after cache flush/unmount/remount on the commissioned new SD; QWidget startup/import succeeded. The user subsequently reported ~8 seconds to Splash and ~3 more seconds to HOME.
- Windows EXE is built with PyInstaller; matching ZIP is distributed alongside it and the manifest includes its SHA256.

The repository also retains older version-specific tests. An exploratory full-discovery run was not green: it contains contracts for removed UI/actions, missing old worker methods, obsolete batch-file counts and environment-specific assertions. Those historical failures are not presented as passing release checks; migrating that legacy suite remains separate work. There is no claim of an all-tests-green badge.

The newly added Windows first-boot staging path has software tests and shell syntax verification, but no new physical commissioning run while the user is away. Neither the 8+3-second observation nor the earlier manual SD readback certifies that new path on every panel/card. The classic Waveshare overlay is packaged with its generic panel-dsi driver dependencies; its independent power-to-visible timing has not been measured.
