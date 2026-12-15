#!/usr/bin/env python3
"""Retain invalid network cache for diagnosis before cloud-init reads it."""
import json,os,sys,time
from pathlib import Path

def repair(root=Path('/')):
    count=0
    for p in (Path(root)/'var/lib/cloud/instances').glob('*/network-config.json'):
        try:
            json.loads(p.read_text())
        except (ValueError,UnicodeDecodeError):
            backup=p.with_name(p.name+'.invalid-'+str(time.time_ns()))
            os.replace(p,backup)
            print('Preserved invalid cloud network cache; cloud-init will regenerate:',p.name,flush=True)
            count+=1
    return count

if __name__=='__main__':repair()
