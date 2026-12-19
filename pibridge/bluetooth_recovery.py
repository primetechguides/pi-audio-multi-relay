"""Bounded recovery for Raspberry Pi Broadcom UART controllers only."""

from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
import threading
import time

DRIVER = Path('/sys/bus/serial/drivers/hci_uart_bcm')
BLUETOOTH = Path('/sys/class/bluetooth')
AUTO_INTERVAL = 300
MANUAL_INTERVAL = 30
VERIFY_SECONDS = 20


def uart_device(hci):
    """Resolve the kernel's binding, never a path or driver from the web request."""
    if not re.fullmatch(r'hci[0-9]+', hci):
        return None
    try:
        device = (BLUETOOTH / hci / 'device').resolve(strict=True)
        if (re.fullmatch(r'serial[0-9]+-[0-9]+', device.name)
                and (DRIVER / device.name).samefile(device)
                and (device / 'driver').samefile(DRIVER)
                and (device / 'of_node/name').read_bytes().rstrip(b'\0') == b'bluetooth'):
            return device.name
    except OSError:
        pass
    return None


def reset_timed_out(hci, since):
    """Only the current boot's HCI Reset timeout, never a pairing error."""
    if not re.fullmatch(r'hci[0-9]+', hci):
        return False
    message = f'Bluetooth: {hci}: Opcode 0x0c03 failed: -110'
    try:
        result = subprocess.run(
            ['journalctl', '-k', '-b', '--since=-20s', '--no-pager', '-n', '1',
             '--output=json', '--output-fields=MESSAGE', '--grep=^' + message + '$'],
            capture_output=True, text=True, timeout=1, check=False)
        if result.returncode or not result.stdout.strip():
            return False
        record = json.loads(result.stdout)
        return (record['MESSAGE'] == message and
                int(record['__MONOTONIC_TIMESTAMP']) / 1_000_000 >= since)
    except (OSError, subprocess.TimeoutExpired, KeyError, ValueError, TypeError):
        return False


def reset_uart(hci, address, serial):
    """Recheck the live address, power and rfkill state immediately before unbinding."""
    if not serial or uart_device(hci) != serial:
        raise ValueError('The built-in controller binding changed. Refresh and try again.')
    # btmgmt needs a pollable stdin, even for "info". systemd provides /dev/null.
    try:
        info = subprocess.run(['btmgmt', '-i', hci[3:], 'info'], input='', capture_output=True,
                              timeout=3, text=True, check=True).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError('Cannot verify the live controller. No reset performed.') from exc
    settings = re.search(r'^\s*current settings:([^\n]*)', info, re.M)
    if not re.search(r'^\s*addr ' + re.escape(address) + r'\b', info, re.M) or not settings:
        raise ValueError('Could not verify the controller address and power state.')
    if 'powered' in settings.group(1).split():
        raise ValueError('Controller is already powered on.')
    switches = list((BLUETOOTH / hci).glob('rfkill*'))
    if not switches or any((s / flag).read_text().strip() != '0'
                           for s in switches for flag in ('hard', 'soft')):
        raise ValueError('Check the Bluetooth radio block before recovering the controller.')
    if not serial or uart_device(hci) != serial:
        raise ValueError('The built-in controller binding changed. Refresh and try again.')
    # Open both endpoints before detaching, so a missing write permission is harmless.
    with (DRIVER / 'bind').open('wb', buffering=0) as bind:
        (DRIVER / 'unbind').write_bytes(serial.encode())
        try:
            time.sleep(2)
        finally:
            try:
                bind.write(serial.encode())
            except OSError:
                if not (DRIVER / serial).exists():
                    time.sleep(0.5)
                    (DRIVER / 'bind').write_bytes(serial.encode())


class ControllerRecovery:
    """One incident per power loss. GLib polls while the driver reload runs off-thread."""

    def __init__(self, address, serial):
        self.address = address
        self.serial = serial
        self.last_on = None
        self.check_since = None
        self.last_attempt = float('-inf')
        self.worker = None
        self.error = ''
        self.requested = False
        self.power_tried = False

    @property
    def running(self):
        return self.worker is not None

    def power_failed(self, started, explicit):
        if not self.running:
            self.check_since = started
            self.requested = explicit
            self.last_on = None

    def observe(self, hci, powered, desired, now):
        if self.running:
            return
        if powered:
            self.last_on = now
            self.check_since = None
            self.error = ''
            self.requested = False
            return
        if desired is False and not self.requested:
            self.last_on = self.check_since = None
            return
        if self.last_on is not None:
            self.check_since, self.last_on = self.last_on, None
        if self.check_since is None:
            return
        # The kernel can log the failed reset a few seconds after Powered drops.
        if now - self.check_since > 12:
            self.check_since = None
        elif reset_timed_out(hci, self.check_since):
            self.check_since = None
            try:
                self.start(hci, now, manual=False)
            except ValueError as exc:
                self.error = str(exc)

    def start(self, hci, now, *, manual):
        if self.running:
            raise ValueError('Controller recovery is already in progress.')
        interval = MANUAL_INTERVAL if manual else AUTO_INTERVAL
        if now - self.last_attempt < interval:
            if manual:
                raise ValueError('Please wait 30 seconds between controller recovery attempts.')
            raise ValueError('Controller unresponsive. Automatic resets are limited to one every five minutes.')
        if uart_device(hci) != self.serial:
            raise ValueError('Built-in controller unavailable. Refresh and try again.')
        self.last_attempt = now
        self.requested = manual or self.requested
        self.check_since = self.last_on = None
        self.power_tried = False
        self.error = ''
        # Finish the rebind even if GLib receives a service stop while detached.
        self.worker = threading.Thread(target=self._reload, args=(hci,), daemon=False)
        print(f'Bluetooth {self.address}: {"manual recovery" if manual else "HCI reset timeout, recovering"}', flush=True)
        self.worker.start()

    def _reload(self, hci):
        try:
            reset_uart(hci, self.address, self.serial)
        except Exception as exc:
            self.error = f'Controller recovery failed. {exc}'[:300]

    def poll(self, now, hci, powered, power_on):
        """Return True only after the same physical controller is back and powered."""
        if not self.running or self.worker.is_alive():
            return False
        if not self.error and now - self.last_attempt >= VERIFY_SECONDS:
            self.error = 'Controller did not return powered on. Check the Bluetooth driver logs.'
        if not self.error:
            if not hci or uart_device(hci) != self.serial:
                return False
            if powered:
                self.worker = None
                self.last_on = now
                print(f'Bluetooth {self.address}: controller recovered on {hci}', flush=True)
                return True
            if not self.power_tried:
                self.power_tried = True
                try:
                    power_on()
                except Exception as exc:
                    self.error = f'Controller returned but could not power on. {exc}'[:300]
            if not self.error:
                return False
        self.worker = None
        print(f'Bluetooth {self.address}: {self.error}', flush=True)
        return False
