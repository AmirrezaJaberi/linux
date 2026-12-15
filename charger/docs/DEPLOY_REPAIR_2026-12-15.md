# 2026.12.15.4 — stage large archives on SD instead of RAM

The live installation passed package installation, Python imports, connected 800x480 display and runtime preflights. Extracting the checked kernel archive then failed with `OSError: [Errno 28] No space left on device`. Device inspection proved `/tmp` was a 209MB tmpfs at 100%, while the root SD partition had 3.5GB free. Leftover Debian and Python archives plus expanded kernel files filled RAM-backed storage.

Debian, Python wheelhouse and kernel archives now transfer to `/var/tmp` on the SD. Kernel extraction stages are created there too. Successful Debian/wheel extraction deletes the uploaded archive. Kernel staging installs an EXIT trap that removes its private mktemp directory and archive on either success or failure. Checksum verification remains mandatory before extraction. No LCD, credential or selected source changes are involved.

On the affected Pi, only the failed private kernel stage and the three known Provisioner archive files were removed from `/tmp`; its usage dropped from 209MB to 3.3MB. Deployment resumed using the installed package/Python cache. Three mutable-kernel tests pass, including the production staging method's separate logo upload, verified archive, SD-backed stage and cleanup trap. The 20 APT regression tests also pass.

The next resume exposed a stale call to the removed `_save_project_digest` method after the source swap. That call is removed: source identity already comes from `_remote_app_digest`, which hashes real deployed contents rather than trusting a stored stamp. A regression executes the changed-source smart resume through the source swap, kernel staging and reboot scheduling without that nonexistent helper.

Kernel staging then exposed a false driver rejection: this commissioned kernel binds `/sys/bus/mipi-dsi/drivers/panel-simple-dsi/3f700000.dsi.0`, but does not publish `/sys/module/panel_simple`. The installer now also accepts a genuinely bound DSI device for that driver. An unloaded/unbound driver is still refused. The bundle installer and SHA256SUMS are updated; the kernel Image itself is unchanged.

Reinstalling the profile while its native PIC bridge ran also exposed `ETXTBSY`: the installer opened a running executable for truncation. Profile entries now write to private sibling temporary files, flush/fsync and set their modes before atomic replacement, with cleanup on failure. Existing running processes retain their original executable until restart. Path and archive-entry checks remain in place.
