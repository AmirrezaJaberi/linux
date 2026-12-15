#!/usr/bin/env python3
"""Apply the SD user's hardware choices to an explicit Linux root filesystem."""
import json,os,sys
from pathlib import Path
r=Path(sys.argv[1]).resolve();b=Path(sys.argv[2]).resolve();p=b/'niawell-hardware.json'
if not p.exists():
    print('CHARGER_HARDWARE_PROFILE=not_selected');sys.exit(0)
cfg=json.loads(p.read_text())
def write(name,data,mode=0o644):
    p=r/name;p.parent.mkdir(parents=True,exist_ok=True)
    temporary=p.with_name(p.name+'.new')
    with temporary.open('w') as f:f.write(data);f.flush();os.fsync(f.fileno())
    temporary.chmod(mode)
    os.replace(temporary,p)
if cfg.get('pic_softuart'):
    assert cfg.get('pic_tx_gpio')==5 and cfg.get('pic_rx_gpio')==6
    unit='''[Unit]
Description=Niawell PIC GPIO5 GPIO6 native software UART
After=local-fs.target
ConditionPathExists=/etc/niawell/pic_gpio_electrically_verified
[Service]
Type=simple
ExecStart=/usr/local/sbin/niawell-pic-gpio-native --bridge
Restart=on-failure
RestartSec=8
User=root
NoNewPrivileges=true
ProtectSystem=strict
ReadWritePaths=/run
[Install]
WantedBy=multi-user.target
'''
    write('etc/systemd/system/niawell-pic-softuart.service',unit)
    wants=r/'etc/systemd/system/multi-user.target.wants';wants.mkdir(parents=True,exist_ok=True)
    link=wants/'niawell-pic-softuart.service'
    if link.is_symlink():link.unlink()
    if not link.exists():link.symlink_to('/etc/systemd/system/niawell-pic-softuart.service')
    if cfg.get('pic_3v3_confirmed'):
        write('etc/niawell/pic_gpio_electrically_verified','User confirmed PIC TX <=3.3V, common GND, Pi GPIO5 TX and GPIO6 RX.\n',0o600)
        print('PIC_SOFTUART_ENABLED_FOR_NEXT_BOOT=1')
    else:print('PIC_SOFTUART_INSTALLED_PENDING_3V3_CONFIRMATION=1')
if cfg.get('sim800_softuart'):
    assert cfg.get('sim800_tx_gpio')==27 and cfg.get('sim800_rx_gpio')==17
    write('usr/local/sbin/niawell-gpio-soft-uart','#!/bin/sh\nexec /usr/bin/python3 /usr/local/libexec/niawell-gpio-soft-uart.py "$@"\n',0o755)
    write('etc/sudoers.d/niawell-gpio-soft-uart','niawell ALL=(root) NOPASSWD: /usr/local/sbin/niawell-gpio-soft-uart *\n',0o440)
    print('SIM800_NATIVE_SOFTUART_INSTALLED=1')
if cfg.get('w5500_spi'):
    assert cfg.get('w5500_interrupt_gpio')==25
    write('etc/modules-load.d/niawell-w5500.conf','spi_bcm2835\nw5100-spi\n')
    print('W5500_SPI_DRIVER_ENABLED=1')
print('CHARGER_HARDWARE_PROFILE_READY=1')
