#!/usr/bin/env python3
import hashlib,json,subprocess,tarfile,zipfile
from pathlib import Path
profile=Path(__file__).resolve().parent
base=profile.parent
build=base/'build/pi3a-fastboot'
release=subprocess.check_output(['make','-s','-C',str(base/'linux'),'O='+str(build),'ARCH=arm64','CROSS_COMPILE=aarch64-linux-gnu-','kernelrelease'],text=True).strip()
dest=base/'artifacts'/release
commit=subprocess.check_output(['git','-C',str(base/'linux'),'rev-parse','HEAD'],text=True).strip()
assert (dest/'boot/kernel8-fastboot.img').is_file()
modules=dest/'rootfs/lib/modules'/release
assert (modules/'modules.builtin').is_file()
with tarfile.open(dest/'payload.tar.gz','w:gz',compresslevel=3) as tf:
    for folder,prefix in ((modules,'lib/modules/'+release),(dest/'boot','boot')):
        for p in sorted(folder.rglob('*')):
            if p.is_file() and not p.is_symlink() and (prefix!='boot' or p.suffix in ('.dtb','.dtbo') or p.name=='README'):
                tf.add(p,arcname=prefix+'/'+p.relative_to(folder).as_posix(),recursive=False)
with tarfile.open(dest/'profile.tar.gz','w:gz',compresslevel=3) as tf:
    for p in sorted((profile/'rootfs').rglob('*')):
        if p.is_file() and not p.is_symlink():tf.add(p,arcname=p.relative_to(profile/'rootfs').as_posix(),recursive=False)
data={'format':'charger-kernel-v1','model':'pi3a','release':release,'source_commit':commit,
      'resolution':[800,480],'display_overlays':['vc4-kms-dsi-7inch','vc4-kms-dsi-waveshare-800x480'],'splash_mode':'external-ppm',
      'timing_verified':False,'target_os':'trixie','kernel_compression':'none'}
(dest/'kernel.json').write_text(json.dumps(data,indent=2)+'\n')
parts={name:profile/name for name in ('install.sh','install_payload.py','install_profile.py')}
parts.update({name:dest/name for name in ('kernel.json','payload.tar.gz','profile.tar.gz','kernel.config','source-commit.txt')})
parts['kernel8-fastboot.img']=dest/'boot/kernel8-fastboot.img'
parts['splash.ppm']=profile/'rootfs/usr/share/charger-fastboot/splash.ppm'
sums=''.join(hashlib.sha256(path.read_bytes()).hexdigest()+'  '+name+'\n' for name,path in sorted(parts.items()))
output=base/'artifacts/charger-fastboot-pi3a.zip'
with zipfile.ZipFile(output,'w',compression=zipfile.ZIP_DEFLATED,compresslevel=3) as archive:
    for name,path in parts.items():archive.write(path,name)
    archive.writestr('SHA256SUMS',sums)
print('PACKAGE_READY',output,output.stat().st_size)
