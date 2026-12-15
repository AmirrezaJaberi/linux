#!/usr/bin/env python3
import os,shutil,sys,tarfile,tempfile
from pathlib import Path,PurePosixPath
archive,root=Path(sys.argv[1]),Path(sys.argv[2]).resolve()
allowed=('etc/systemd/system/','etc/modprobe.d/','etc/tmpfiles.d/','usr/local/libexec/','usr/local/sbin/','usr/share/charger-fastboot/')
with tarfile.open(archive,'r:gz') as tf:
    members=tf.getmembers()
    for m in members:
        parts=PurePosixPath(m.name).parts
        if m.isdir(): continue
        if not m.isfile() or not parts or '..' in parts or not m.name.startswith(allowed): raise SystemExit('Unsafe profile entry')
        p=root/m.name
        if not p.resolve().is_relative_to(root): raise SystemExit('Profile symlink escape')
    for m in members:
        if m.isdir(): continue
        p=root/m.name;p.parent.mkdir(parents=True,exist_ok=True)
        fd,name=tempfile.mkstemp(prefix='.'+p.name+'.',dir=p.parent)
        temporary=Path(name)
        try:
            with os.fdopen(fd,'wb') as dest,tf.extractfile(m) as source:
                shutil.copyfileobj(source,dest)
                dest.flush()
                os.fsync(dest.fileno())
            temporary.chmod(0o755 if m.name.startswith(('usr/local/libexec/','usr/local/sbin/')) else 0o644)
            os.replace(temporary,p)
        finally:
            temporary.unlink(missing_ok=True)
