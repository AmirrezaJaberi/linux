# cloud-final failure on first normal boot

The kernel FAT log reported `NIAWELL_FAST_KERNEL_FIRST_BOOT_COMPLETE`, so this incident occurred after successful kernel staging. The rootfs contained a zero-byte `/var/lib/cloud/instances/nocloud/network-config.json`; cloud-init 25.2 failed in `_write_network_config_json` with `JSONDecodeError: Expecting value: line 1 column 1`. The broken cache was preserved under a diagnostic name so the next normal boot can regenerate it. Cloud-init was left enabled to finish provisioning; no blanket cloud-init clean, account deletion or card reimage was used.

A separate check found the requested account present and unlocked, but both its stored password and the Imager seed hash failed verification against the user-confirmed password. The requested password was re-established consistently in shadow and user-data, then verified after unmount/cache flush/remount. This was an explicit one-device repair, not an automatic password-reset feature in Provisioner. The exact origin of the previous mismatch is not established.

The installer now uses explicit character codes for fstab whitespace. New packages include a small service ordered before cloud-init-local that preserves only malformed/empty per-instance network-config.json caches. Valid caches and other provisioning state are untouched. Unit tests cover valid/empty/partial JSON and actual fstab formatter output. Runtime cloud-final success still requires the next physical boot.

The Niawell Qt application is not installed merely by Fast Kernel Boot; INSTALL / DEPLOY remains the next step after a successful login.
