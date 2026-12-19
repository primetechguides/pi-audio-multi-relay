"""Read controller transport flags and remote Bluetooth audio services."""
from __future__ import annotations

import re
import subprocess
import threading


def read_radio(hci, address):
    """Use kernel support flags, independent of power state and local codecs."""
    if not re.fullmatch(r'hci[0-9]+', hci):
        return None
    try:
        # btmgmt needs pollable stdin, including when run under systemd.
        info = subprocess.run(['btmgmt', '-i', hci[3:], 'info'], input='', capture_output=True,
                              text=True, timeout=3, check=True).stdout
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None
    # The kernel can reuse an hci index when a USB adapter is unplugged.
    if not re.search(r'^\s*addr ' + re.escape(address) + r'\b', info, re.M | re.I):
        return None
    match = re.search(r'^\s*supported settings:([^\n]*)', info, re.M)
    if not match or 'powered' not in match[1].split():
        return None
    flags = set(match[1].split())
    return dict(classic='br/edr' in flags, ble='le' in flags,
                cis_central='cis-central' in flags)


class RadioProbe:
    """Cache a read per adapter. Keep btmgmt off the Bluetooth event loop."""

    def __init__(self, hci, address):
        self.hci = hci
        self.address = address
        self.features = None
        self.worker = None
        self.retry = 0

    def poll(self, now):
        if self.features is not None or now < self.retry or (self.worker and self.worker.is_alive()):
            return
        self.retry = now + 60
        self.worker = threading.Thread(target=self._read, daemon=True)
        self.worker.start()

    def _read(self):
        self.features = read_radio(self.hci, self.address)


def _uuid(short):
    return f'0000{short}-0000-1000-8000-00805f9b34fb'


ASCS = _uuid('184e')  # Audio Stream Control Service
PACS = _uuid('1850')  # Published Audio Capabilities Service
SINK_ASE = _uuid('2bc4')
SINK_PAC = _uuid('2bc9')
GATT_SERVICE = 'org.bluez.GattService1'
GATT_CHARACTERISTIC = 'org.bluez.GattCharacteristic1'


def gatt_services(objects):
    """Index by BlueZ device path, including the owning controller."""
    result = {}
    for interfaces in objects.values():
        service = interfaces.get(GATT_SERVICE)
        if service and service.get('Device'):
            result.setdefault(service['Device'], set()).add(str(service.get('UUID', '')).lower())
        char = interfaces.get(GATT_CHARACTERISTIC)
        if not char:
            continue
        uuid = str(char.get('UUID', '')).lower()
        if uuid not in (SINK_ASE, SINK_PAC):
            continue
        parent = objects.get(char.get('Service'), {}).get(GATT_SERVICE, {})
        expected = ASCS if uuid == SINK_ASE else PACS
        if parent.get('Device') and str(parent.get('UUID', '')).lower() == expected:
            result.setdefault(parent['Device'], set()).add(uuid)
    return result


def le_audio_status(props, gatt):
    """Discovery evidence only. A service alone does not establish sink direction."""
    if SINK_ASE in gatt:
        return 'sink'
    if SINK_PAC in gatt:
        return 'sink-capabilities'
    advertised = {str(uuid).lower() for uuid in props.get('UUIDs', ())}
    if {PACS, ASCS} & (advertised | gatt):
        return 'services'
    if not props.get('ServicesResolved'):
        return 'unknown'
    if gatt or props.get('AddressType') == 'random':
        return 'gatt-only'
    return 'not-reported'
