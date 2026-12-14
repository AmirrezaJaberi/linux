#!/usr/bin/env python3
"""Validate complete package paths before writing matching modules and DTBs."""
import json
import os
import shutil
import sys
import tarfile
from pathlib import Path, PurePosixPath

stage, root, firmware = map(Path, sys.argv[1:4])
data = json.loads((stage/'kernel.json').read_text())
release = data['release']
if data['format'] != 'charger-kernel-v1' or '/' in release or not release.startswith('6.18.') or '-v8-charger-fast' not in release:
    raise SystemExit('Invalid package identity')
root, firmware = root.resolve(), firmware.resolve()
with tarfile.open(stage/'payload.tar.gz', 'r:gz') as archive:
    selected=[]
    total=0
    for member in archive.getmembers():
        parts=PurePosixPath(member.name).parts
        if not parts or any(p in ('.','..') for p in parts) or member.name.startswith('/') or '\\' in member.name:
            raise SystemExit('Unsafe payload path')
        if member.isdir():
            continue
        if not member.isfile():
            raise SystemExit('Only regular payload files are accepted')
        if parts[:3] == ('lib','modules',release):
            dest=root/'usr/lib/modules'/release/Path(*parts[3:])
            boundary=root/'usr/lib/modules'/release
            if boundary.is_symlink(): raise SystemExit('Module release directory is a link')
        elif parts[0]=='boot' and (member.name.endswith('.dtb') or member.name.endswith('.dtbo') or parts[-1]=='README'):
            dest=firmware/'charger-fastboot'/Path(*parts[1:])
            boundary=firmware/'charger-fastboot'
            if boundary.is_symlink(): raise SystemExit('DTB staging directory is a link')
        else:
            raise SystemExit('Unexpected payload entry: '+member.name)
        if not dest.resolve().is_relative_to(boundary.resolve()):
            raise SystemExit('Payload escapes through a link')
        total+=member.size
        if total>2_000_000_000: raise SystemExit('Payload too large')
        selected.append((member,dest))
    names={m.name for m,_ in selected}
    if f'lib/modules/{release}/modules.builtin' not in names:
        raise SystemExit('Module manifest missing')
    for member,dest in selected:
        dest.parent.mkdir(parents=True,exist_ok=True)
        temporary=dest.with_name(dest.name+'.new')
        if temporary.exists(): raise SystemExit('Stale staging path: '+str(temporary))
        with archive.extractfile(member) as source, temporary.open('xb') as target:
            shutil.copyfileobj(source,target)
        temporary.chmod(0o644)
        os.replace(temporary,dest)
