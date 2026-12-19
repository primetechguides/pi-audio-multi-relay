"""BlueZ controller manager, interactive pairing agent and Bluetooth audio outputs.

All BlueZ/state mutations run on the GLib thread. The root-only Unix control
socket is reached through the dashboard's fixed sudo helper. No shell commands
or arbitrary D-Bus methods are accepted from HTTP requests.
"""
from __future__ import annotations

import grp
import json
import os
from pathlib import Path
import re
import signal
import socket
import socketserver
import subprocess
import threading
import time
import uuid

from . import bluetooth_codecs as codecs
from .bluetooth_audio import AUDIO_SOCKET, CONTROL_SOCKET, HEADER, Output
from .bluetooth_capabilities import RadioProbe, gatt_services, le_audio_status
from .bluetooth_le import LEAudio
from .bluetooth_recovery import ControllerRecovery, uart_device
from .delay import validate_delay
from .protocol import MAX_PACKET_FRAMES

SETTINGS = Path('/etc/pamr/bluetooth.json')
MAC = re.compile(r'^[0-9A-F]{2}(?::[0-9A-F]{2}){5}$')
A2DP_SINK = '0000110b-0000-1000-8000-00805f9b34fb'
A2DP_SOURCE = '0000110a-0000-1000-8000-00805f9b34fb'
ADAPTER = 'org.bluez.Adapter1'
DEVICE = 'org.bluez.Device1'
PROPS = 'org.freedesktop.DBus.Properties'


def control_request(payload):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(12)
        sock.connect(CONTROL_SOCKET)
        sock.sendall(json.dumps(payload).encode() + b'\n')
        with sock.makefile('rb') as stream:
            result = json.loads(stream.readline(262144))
    if 'error' in result and 'available' not in result:
        raise ValueError(result['error'])
    return result


def service_name(address):
    return 'org.bluealsa.pamr_' + address.replace(':', '')


def profile_retry_allowed(method, error, device):
    return (method == 'ConnectProfile' and any(code in str(error) for code in (
            'br-connection-unknown', 'br-connection-create-socket'))
            and device.get('Paired') and device.get('Trusted') and A2DP_SINK in device.get('UUIDs', []))


def prepare_profile_retry(key, resume):
    """Hold the paired speaker's SDP link while BlueZ starts A2DP again.

    Some speakers request a role change just as the adapter starts the audio
    connection. Let the link settle first. BlueZ still handles the complete
    authenticated audio connection. Run outside the GLib and playback threads.
    """
    adapter, address = key.split('/')
    if not MAC.fullmatch(adapter) or not MAC.fullmatch(address):
        resume()
        return
    # Let BlueZ finish its own immediate retry and close the failed socket.
    time.sleep(4)
    try:
        sdp = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_SEQPACKET, socket.BTPROTO_L2CAP)
    except (AttributeError, OSError):
        resume()
        return
    with sdp:
        try:
            sdp.settimeout(3)
            sdp.bind((adapter, 0))
            sdp.connect((address, 1))  # Bluetooth Service Discovery Protocol
        except OSError:
            resume()
            return
        time.sleep(1)
        resume()
        time.sleep(2)


def connect_device(manager, path, *, manual=False):
    """Only explicit dashboard connections opt a paired speaker into playback."""
    props = manager.objects[path][DEVICE]
    preference = manager.settings['devices'].get(manager.key(path), {}).get('codec')
    if preference == 'LC3' or A2DP_SINK not in [str(x).lower() for x in props.get('UUIDs', [])]:
        manager.operation(path, 'Connect')
        return

    def enable_output():
        saved = manager.settings['devices'].get(manager.key(path))
        if saved is not None and not saved.get('enabled'):
            saved['enabled'] = True
            manager.save()

    complete = enable_output if manual and props.get('Paired') else None
    manager.operation(path, 'ConnectProfile', A2DP_SINK, complete=complete)


def reported_delays(objects):
    """BlueZ optionally reports A2DP transport delay in tenths of a ms."""
    delays = {}
    for interfaces in objects.values():
        props = interfaces.get('org.bluez.MediaTransport1', {})
        if (props.get('State') == 'active' and 'Device' in props
                and str(props.get('UUID', '')).lower() in (A2DP_SOURCE, A2DP_SINK)
                and props.get('Delay', 0) > 0):
            delays[str(props['Device'])] = int(props['Delay']) / 10
    return delays


def main():
    import dbus
    import dbus.service
    from dbus.mainloop.glib import DBusGMainLoop
    from gi.repository import GLib
    DBusGMainLoop(set_as_default=True)
    bus = dbus.SystemBus()

    class Rejected(dbus.DBusException):
        _dbus_error_name = 'org.bluez.Error.Rejected'

    class Manager:
        def __init__(self):
            try:
                self.settings = json.loads(SETTINGS.read_text())
                if not isinstance(self.settings.get('devices'), dict) or not isinstance(self.settings.get('controllers'), dict):
                    raise ValueError('invalid Bluetooth settings')
            except FileNotFoundError:
                self.settings = {'devices': {}, 'controllers': {}}
            self.objects = {}
            self.outputs = {}
            self.backends = {}
            self.encoders, self.adjustable = codecs.discover_encoders()
            self.controller_codecs = {}
            self.radios = {}
            self.le = LEAudio(bus)
            self.streams = {}
            self.codec_attempts = {}
            self.codec_errors = {}
            self.basic_backends = set()
            self.resume_outputs = {}
            self.busy = {}
            self.errors = {}
            self.retry = {}
            self.attempts = {}
            self.scans = {}
            self.prompts = {}
            self.pairing = set()
            self.registered = False
            self.stack_error = ''
            self.usb_unready = {}
            self.recoveries = {}
            self.agent = Agent(self)
            self.sync()

        def interface(self, path, name):
            return dbus.Interface(bus.get_object('org.bluez', path), name)

        def save(self):
            temporary = SETTINGS.with_suffix('.tmp')
            temporary.write_text(json.dumps(self.settings, indent=2) + '\n')
            temporary.chmod(0o600)
            os.replace(temporary, SETTINGS)

        def key(self, path):
            device = self.objects[path][DEVICE]
            adapter = self.objects[str(device['Adapter'])][ADAPTER]
            return f"{adapter['Address']}/{device['Address']}"

        def properties(self, path, interface, name, value):
            self.interface(path, PROPS).Set(interface, name, value)

        def set_power(self, path, enabled, *, explicit=False):
            address = str(self.objects[path][ADAPTER]['Address'])
            recovery = self.recoveries.get(address)
            started = time.monotonic()
            try:
                self.properties(path, ADAPTER, 'Powered', dbus.Boolean(enabled))
            except Exception as exc:
                if enabled and recovery and not recovery.running:
                    recovery.power_failed(started, explicit)
                    print(f'Bluetooth {address} power-on failed: {exc}', flush=True)
                    if 'authentication failed' in str(exc).lower():
                        self.errors[path] = ('Controller unresponsive during power-on. '
                                             'If it stays off, use Recover controller.')
                        raise ValueError(self.errors[path]) from exc
                raise
            self.errors.pop(path, None)
            self.retry.pop(path, None)

        def operation(self, path, method, *args, complete=None, allow_retry=True):
            if path in self.busy:
                raise ValueError('An operation is already in progress for this device')
            token = uuid.uuid4().hex
            self.busy[path] = (method, token)
            self.errors.pop(path, None)
            def done(*unused):
                if self.busy.get(path, (None, None))[1] != token:
                    return
                self.busy.pop(path, None)
                self.attempts.pop(path, None)
                self.retry[path] = time.monotonic() + 10
                if complete:
                    try:
                        complete()
                    except Exception as exc:
                        self.errors[path] = str(exc)
                self.sync()
            def failed(exc):
                if self.busy.get(path, (None, None))[1] != token:
                    return
                device = self.objects.get(path, {}).get(DEVICE, {})
                if (allow_retry and profile_retry_allowed(method, exc, device)
                        and str(device.get('Adapter')) in self.objects):
                    key = self.key(path)
                    def resume():
                        if self.busy.get(path, (None, None))[1] != token:
                            return False
                        self.busy.pop(path, None)
                        latest = self.objects.get(path, {}).get(DEVICE, {})
                        if (latest.get('Paired') and latest.get('Trusted')
                                and str(latest.get('Adapter')) in self.objects and self.key(path) == key):
                            self.operation(path, method, *args, complete=complete, allow_retry=False)
                        return False
                    threading.Thread(target=prepare_profile_retry, args=(key, lambda: GLib.idle_add(resume)),
                                     daemon=True).start()
                    return
                self.busy.pop(path, None)
                self.errors[path] = str(exc)[:300]
                print(f'Bluetooth {method} failed for {path}: {exc}', flush=True)
                self.pairing.discard(path)
                self.clear_prompts(path)
                attempt = self.attempts.get(path, 0) + 1
                self.attempts[path] = attempt
                self.retry[path] = time.monotonic() + min(60, 3 * 2 ** min(attempt, 5))
            try:
                getattr(self.interface(path, DEVICE), method)(*args, reply_handler=done,
                    error_handler=failed, timeout=120 if method == 'Pair' else 25)
            except Exception as exc:
                failed(exc)

        def clear_prompts(self, path=None):
            for ident, item in list(self.prompts.items()):
                if path is None or item['device'] == path:
                    self.prompts.pop(ident, None)
                    if item.get('reject'):
                        item['reject'](Rejected('Pairing cancelled or timed out'))

        def prompt(self, path, kind, value='', reply=None, reject=None):
            path = str(path)
            if path not in self.pairing:
                if reject:
                    reject(Rejected('Start pairing from this dashboard first'))
                return
            for item in self.prompts.values():
                if item['device'] == path and item['kind'] == kind and not item.get('reply'):
                    item['value'] = str(value)
                    return
            ident = uuid.uuid4().hex
            self.prompts[ident] = dict(id=ident, device=path, kind=kind, value=str(value),
                expires=time.monotonic() + 90, reply=reply, reject=reject)

        def bitrate_controls(self, address):
            saved = self.settings['controllers'].get(address, {})
            return codecs.bitrate_controls(self.controller_codecs.get(address, []),
                set() if address in self.basic_backends else self.adjustable, saved.get('bitrates', {}))

        def apply_codec(self, path, key, settings):
            # Select before opening the player. Try once per transport to avoid
            # a reconnect loop if a speaker rejects its advertised codec.
            stream = self.streams.get(path)
            preferred = settings.get('codec', 'auto')
            if not stream or preferred == 'auto' or stream['active_codec'] == preferred:
                self.codec_errors.pop(key, None)
                return False
            if preferred not in stream['codecs']:
                self.codec_errors[key] = f'{preferred} unavailable. Using the negotiated codec.'
                return False
            token = (stream['sequence'], preferred)
            if self.codec_attempts.get(key) == token:
                self.codec_errors[key] = f'{preferred} was not selected. Using the negotiated codec.'
                return False
            self.codec_attempts[key] = token
            if key in self.outputs:
                self.outputs.pop(key).close()
            service = service_name(key.split('/')[0])
            try:
                pcm = bus.get_object(service, stream['path'], introspect=False)
                pcm.SelectCodec(preferred, dbus.Dictionary(signature='sv'), dbus_interface=codecs.PCM,
                                timeout=3)
                self.codec_errors[key] = f'Waiting for {preferred}. Check the negotiated codec.'
                return True
            except dbus.DBusException as exc:
                self.codec_errors[key] = f'Could not select {preferred}. Using negotiated codec. {exc}'[:300]
                return False

        def sync(self):
            try:
                self.objects = self.interface('/', 'org.freedesktop.DBus.ObjectManager').GetManagedObjects()
                if not self.registered:
                    try:
                        self.interface('/org/bluez', 'org.bluez.AgentManager1').RegisterAgent('/pamr/agent', 'KeyboardDisplay')
                    except dbus.DBusException as exc:
                        if exc.get_dbus_name() != 'org.bluez.Error.AlreadyExists':
                            raise
                    self.registered = True
                self.stack_error = ''
            except Exception as exc:
                self.objects = {}
                self.stack_error = str(exc)[:300]
                self.registered = False
            now = time.monotonic()
            for ident, prompt in list(self.prompts.items()):
                if now > prompt['expires']:
                    self.prompts.pop(ident, None)
                    if prompt.get('reject'):
                        prompt['reject'](Rejected('Pairing prompt expired'))
            adapters = {str(path): props[ADAPTER] for path, props in self.objects.items() if ADAPTER in props}
            addresses = {str(p['Address']) for p in adapters.values()}
            for address in self.radios.keys() - addresses:
                del self.radios[address]
            self.controller_codecs.clear()
            self.streams.clear()
            for address, recovery in self.recoveries.items():
                if address not in addresses:
                    recovery.poll(now, None, False, None)
            for path, props in adapters.items():
                address = str(props['Address'])
                preference = self.settings['controllers'].get(address, {})
                desired = preference.get('powered')
                hci = path.rsplit('/', 1)[-1]
                powered = bool(props.get('Powered'))
                if address not in self.radios or self.radios[address].hci != hci:
                    self.radios[address] = RadioProbe(hci, address)
                self.radios[address].poll(now)
                recovery = self.recoveries.get(address)
                if not recovery:
                    serial = uart_device(hci)
                    if serial:
                        recovery = self.recoveries[address] = ControllerRecovery(address, serial)
                if recovery:
                    if recovery.poll(now, hci, powered, lambda: self.set_power(path, True)):
                        self.errors.pop(path, None)
                        self.retry.pop(path, None)
                        if recovery.requested:
                            self.settings['controllers'].setdefault(address, {})['powered'] = True
                            self.save()
                            desired = True
                    recovery.observe(hci, powered, desired, now)
                    if recovery.running:
                        self.scans.pop(path, None)
                        if address in self.backends:
                            self.stop_backend(address)
                        continue
                if (desired is not None and powered != desired and now > self.retry.get(path, 0)
                        and not (recovery and recovery.error)):
                    try:
                        self.set_power(path, desired)
                    except Exception as exc:
                        self.errors[path] = str(exc)[:300]
                        self.retry[path] = now + 30
                process = self.backends.get(address)
                if process is None or process.poll() is not None:
                    if process is not None and process.returncode:
                        # An incompatible BlueALSA build must not prevent SBC playback.
                        self.basic_backends.add(address)
                    if now > self.retry.get('backend:' + address, 0):
                        try:
                            options = [] if address in self.basic_backends else codecs.encoder_args(
                                self.encoders, self.adjustable, preference.get('bitrates', {}))
                            self.backends[address] = subprocess.Popen([
                                codecs.BLUEALSA, '--loglevel=info', '-p', 'a2dp-source', '-i', address,
                                '-B', service_name(address).removeprefix('org.bluealsa.'), *options])
                        except OSError as exc:
                            self.errors[path] = str(exc)
                        self.retry['backend:' + address] = now + 10
                else:
                    try:
                        available, streams = codecs.read_controller(bus, service_name(address), hci)
                        self.controller_codecs[address] = available
                        self.streams.update(streams)
                    except dbus.DBusException:
                        pass  # During a restart the service or a PCM can temporarily disappear.
                if path in self.scans and (now > self.scans[path][0] or not props.get('Powered')):
                    try:
                        self.interface(path, ADAPTER).StopDiscovery()
                    except dbus.DBusException:
                        pass
                    self.scans.pop(path, None)
            for address in list(self.backends):
                if address not in addresses:
                    self.stop_backend(address)
            self.le.sync(adapters, self.radios, self.objects)
            wanted = set()
            le_wanted = set()
            metadata_changed = False
            for path, interfaces in list(self.objects.items()):
                if DEVICE not in interfaces:
                    continue
                props = interfaces[DEVICE]
                adapter_path = str(props['Adapter'])
                if adapter_path not in adapters:
                    continue
                recovery = self.recoveries.get(str(adapters[adapter_path]['Address']))
                if recovery and recovery.running:
                    continue
                key = self.key(path)
                settings = self.settings['devices'].get(key, {})
                classic = A2DP_SINK in props.get('UUIDs', [])
                use_lc3 = settings.get('codec') == 'LC3' or (not classic and self.le.available(path))
                if key in self.settings['devices']:
                    metadata = dict(paired=bool(props.get('Paired')),
                                    name=str(props.get('Alias', props.get('Address', 'Bluetooth device'))))
                    if props.get('ServicesResolved') or classic or self.le.available(path):
                        metadata['audio'] = classic or self.le.available(path)
                    if any(settings.get(k) != v for k, v in metadata.items()):
                        settings.update(metadata)
                        metadata_changed = True
                if not props.get('Connected'):
                    self.codec_attempts.pop(key, None)
                    self.codec_errors.pop(key, None)
                if path in self.streams:
                    # A peer-initiated connection can succeed just after our
                    # ConnectProfile call has failed during role negotiation.
                    self.attempts.pop(path, None)
                    self.errors.pop(path, None)
                have_service = str(adapters[adapter_path]['Address']) in self.controller_codecs
                resuming = now < self.resume_outputs.get(key, 0)
                if resuming and path in self.streams:
                    self.resume_outputs.pop(key, None)
                    resuming = False
                if (settings.get('reconnect') or resuming) and props.get('Paired') and adapters[adapter_path].get('Powered'):
                    output = self.outputs.get(key)
                    needs_connection = (resuming or not props.get('Connected')
                                        or (not use_lc3 and classic and have_service and settings.get('enabled') and path not in self.streams)
                                        or (output is not None and bool(output.error)))
                    if needs_connection and path not in self.busy and now > self.retry.get(path, 0):
                        self.retry[path] = now + 30
                        connect_device(self, path)
                if use_lc3 and settings.get('enabled') and props.get('Connected') and props.get('Paired'):
                    if adapter_path in self.le.sources:
                        le_wanted.add(path)
                        self.le.play(path, settings)
                elif settings.get('enabled') and props.get('Connected') and classic:
                    # BlueZ Connected can precede the A2DP endpoint by several
                    # seconds. Avoid launching aplay against a missing PCM.
                    if (key not in self.outputs and path not in self.streams
                            and (have_service or now < self.retry.get('backend:' + key.split('/')[0], 0))):
                        continue
                    if self.apply_codec(path, key, settings):
                        continue
                    wanted.add(key)
                    if key not in self.outputs:
                        self.outputs[key] = Output(service_name(str(adapters[adapter_path]['Address'])),
                            str(props['Address']), settings.get('volume', 100), settings.get('delay_ms', 0),
                            settings.get('buffer_ms', 200))
                    self.outputs[key].volume = settings.get('volume', 100)
                    self.outputs[key].delay_ms = settings.get('delay_ms', 0)
                    self.outputs[key].buffer_ms = settings.get('buffer_ms', 200)
            if metadata_changed:
                self.save()
            self.le.retain(le_wanted)
            for key in list(self.outputs):
                if key not in wanted:
                    self.outputs.pop(key).close()
            return True

        def stop_backend(self, address):
            process = self.backends.pop(address)
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()

        def snapshot(self):
            controllers, devices = [], []
            delays = reported_delays(self.objects)
            services = gatt_services(self.objects)
            known = set()
            for path, interfaces in self.objects.items():
                if ADAPTER in interfaces:
                    props = interfaces[ADAPTER]
                    address = str(props['Address'])
                    sys_path = Path('/sys/class/bluetooth') / str(path).split('/')[-1] / 'device'
                    hardware = 'Bluetooth controller'
                    try:
                        for parent in [sys_path.resolve(), *sys_path.resolve().parents]:
                            if (parent / 'idVendor').exists():
                                vendor = (parent / 'idVendor').read_text().strip()
                                product = (parent / 'idProduct').read_text().strip()
                                hardware = 'ASUS BT600 · USB' if (vendor, product) == ('0b05', '1d70') else f'USB {vendor}:{product}'
                                break
                        else:
                            hardware = 'Built-in controller'
                    except OSError:
                        pass
                    recovery = self.recoveries.get(address)
                    controllers.append(dict(address=address, name=self.settings['controllers'].get(address, {}).get('name', hardware),
                        radio=self.radios[address].features,
                        le=self.le.controller(str(path), address),
                        codecs=self.controller_codecs.get(address, []), bitrates=self.bitrate_controls(address),
                        codec_fallback=address in self.basic_backends,
                        hardware=hardware, hci=str(path).split('/')[-1], powered=bool(props.get('Powered')),
                        can_recover=bool(recovery), recovering=bool(recovery and recovery.running),
                        scanning=path in self.scans, scan_transport=self.scans[path][1] if path in self.scans else 'auto',
                        error=(recovery and recovery.error) or self.errors.get(path, '')))
                if DEVICE in interfaces:
                    props = interfaces[DEVICE]
                    if str(props['Adapter']) not in self.objects:
                        continue
                    key = self.key(path)
                    known.add(key)
                    saved = self.settings['devices'].get(key, {})
                    output = self.le.outputs.get(path) or self.outputs.get(key)
                    stream = self.streams.get(path, {})
                    classic = A2DP_SINK in props.get('UUIDs', [])
                    le_available = self.le.available(path)
                    shared = list(stream.get('codecs', []))
                    if le_available:
                        shared.append('LC3')
                    if path in self.le.outputs:
                        stream = dict(active_codec='LC3', rate=output.fmt.rate,
                                      channels=output.fmt.channels, running=output.playing)
                    elif saved.get('codec') == 'LC3':
                        stream = {}
                    devices.append(dict(key=key, controller=key.split('/')[0], address=str(props['Address']),
                        codec=saved.get('codec', 'auto'), buffer_ms=saved.get('buffer_ms', 200),
                        codecs=shared, active_codec=stream.get('active_codec', ''),
                        rate=stream.get('rate'), channels=stream.get('channels'), running=stream.get('running', False),
                        codec_error=self.le.errors.get(path) or self.codec_errors.get(key, ''),
                        name=str(props.get('Alias', props.get('Name', props['Address']))),
                        paired=bool(props.get('Paired')), connected=bool(props.get('Connected')),
                        present=True, saved=key in self.settings['devices'], services_resolved=bool(props.get('ServicesResolved')),
                        le_audio=le_audio_status(props, services.get(path, set())),
                        classic=classic, audio=classic or le_available, enabled=saved.get('enabled', False),
                        reconnect=saved.get('reconnect', False), volume=saved.get('volume', 100),
                        delay_ms=saved.get('delay_ms', 0), reported_delay_ms=delays.get(str(path)),
                        busy=self.busy.get(path, ('',))[0], error=self.errors.get(path, '') or (output.error if output else ''),
                        meter=output.meter.snapshot() if output else {'available': False},
                        dropped=output.dropped if output else 0,
                        underruns=output.underruns if output else 0,
                        audio_diagnostic=output.diagnostic if output else '',
                        battery=int(interfaces['org.bluez.Battery1']['Percentage']) if 'org.bluez.Battery1' in interfaces else None))
            for address, recovery in self.recoveries.items():
                if (recovery.running or recovery.error) and not any(c['address'] == address for c in controllers):
                    controllers.append(dict(address=address, hardware='Built-in controller',
                        name=self.settings['controllers'].get(address, {}).get('name', 'Built-in controller'),
                        missing=True, powered=False, recovering=recovery.running, error=recovery.error))
            # USB enumeration can succeed before the kernel creates a BlueZ adapter.
            # Show that distinction instead of silently hiding an unusable BT600.
            if not any(c['hardware'] == 'ASUS BT600 · USB' for c in controllers):
                for usb in Path('/sys/bus/usb/devices').glob('*'):
                    try:
                        if (usb / 'idVendor').read_text().strip() == '0b05' and (usb / 'idProduct').read_text().strip() == '1d70':
                            self.usb_unready[usb.name] = time.monotonic()
                    except OSError:
                        continue
                for port, seen in list(self.usb_unready.items()):
                    if time.monotonic() - seen > 30:
                        self.usb_unready.pop(port, None)
                        continue
                    controllers.append(dict(address='USB ' + port, name='ASUS BT600',
                        hardware='USB detected · Bluetooth driver not ready', powered=False,
                        scanning=False, missing=True, error='The operating system has not initialized this controller. Check the USB connection and Bluetooth driver logs.'))
            else:
                self.usb_unready.clear()
            for key, saved in self.settings['devices'].items():
                if key not in known:
                    devices.append(dict(key=key, controller=key.split('/')[0], address=key.split('/')[1],
                        name=saved.get('name', key.split('/')[1]), paired=saved.get('paired', False), connected=False,
                        audio=saved.get('audio', False), enabled=saved.get('enabled', False), reconnect=saved.get('reconnect', False),
                        volume=saved.get('volume', 100), delay_ms=saved.get('delay_ms', 0),
                        codec=saved.get('codec', 'auto'), buffer_ms=saved.get('buffer_ms', 200),
                        present=False, saved=True, services_resolved=False, busy='',
                        error='Saved device unavailable. Removing it from PAMR keeps any Linux pairing. To unpair, reconnect the original controller first.', meter={'available': False}))
            prompts = []
            for item in self.prompts.values():
                prompt = {k: item[k] for k in ('id', 'kind', 'value')}
                props = self.objects.get(item['device'], {}).get(DEVICE, {})
                prompt['name'] = str(props.get('Alias', props.get('Address', 'Bluetooth device')))
                prompt['controller'] = self.key(item['device']).split('/')[0] if DEVICE in self.objects.get(item['device'], {}) else ''
                prompts.append(prompt)
            return dict(available=True, controllers=controllers, devices=devices, prompts=prompts,
                        error=self.stack_error, audio_profile='Classic A2DP + LE Audio' if self.le.sources
                        else 'Classic A2DP')

        def action(self, data):
            if not isinstance(data, dict):
                raise ValueError('Bluetooth request must be an object')
            action = data.get('action', 'status')
            if action == 'status':
                return self.snapshot()
            if action == 'answer':
                prompt = self.prompts.get(data.get('id'))
                if prompt is None or time.monotonic() > prompt['expires']:
                    raise ValueError('Pairing prompt expired')
                accept = data.get('accept') is True
                value = str(data.get('value', ''))
                if accept and prompt['kind'] == 'pin' and not 1 <= len(value) <= 16:
                    raise ValueError('PIN must contain 1–16 characters')
                if accept and prompt['kind'] == 'passkey' and not re.fullmatch(r'[0-9]{1,6}', value):
                    raise ValueError('Passkey must contain 1–6 digits')
                self.prompts.pop(prompt['id'])
                if not accept and prompt.get('reject'):
                    prompt['reject'](Rejected('Rejected from dashboard'))
                elif prompt.get('reply'):
                    if prompt['kind'] == 'pin':
                        prompt['reply'](value)
                    elif prompt['kind'] == 'passkey':
                        prompt['reply'](dbus.UInt32(int(value)))
                    else:
                        prompt['reply']()
                elif not accept:
                    self.interface(prompt['device'], DEVICE).CancelPairing()
                return {'ok': True}
            address = str(data.get('controller', '')).upper()
            if not MAC.fullmatch(address):
                raise ValueError('Select a valid Bluetooth controller')
            recovery = self.recoveries.get(address)
            if recovery and recovery.running:
                raise ValueError('Wait for controller recovery to finish.')
            adapters = [p for p, i in self.objects.items() if ADAPTER in i and str(i[ADAPTER]['Address']) == address]
            if action == 'remove-saved':
                remote = str(data.get('address', '')).upper()
                if not MAC.fullmatch(remote):
                    raise ValueError('Select a valid Bluetooth device')
                key = address + '/' + remote
                if any(DEVICE in interfaces and self.key(path) == key
                       for path, interfaces in self.objects.items()):
                    raise ValueError('Device is available again. Refresh to manage its pairing.')
                if key in self.settings['devices']:
                    del self.settings['devices'][key]
                    self.save()
                return {'ok': True}
            if not adapters:
                raise ValueError('Controller is unavailable; reconnect it and refresh')
            adapter = adapters[0]
            if action == 'bitrates':
                values = codecs.validate_presets(self.bitrate_controls(address), data.get('bitrates'))
                if any(str(p).startswith(str(adapter) + '/') for p in self.busy):
                    raise ValueError('Wait for the current Bluetooth operation to finish.')
                saved = self.settings['controllers'].setdefault(address, {})
                if all(self.bitrate_controls(address)[name]['value'] == mode for name, mode in values.items()):
                    return {'ok': True}
                saved.setdefault('bitrates', {}).update(values)
                self.save()
                for path, interfaces in self.objects.items():
                    if DEVICE not in interfaces or str(interfaces[DEVICE]['Adapter']) != adapter:
                        continue
                    key = self.key(path)
                    self.codec_attempts.pop(key, None)
                    if key in self.outputs:
                        self.outputs.pop(key).close()
                        self.resume_outputs[key] = time.monotonic() + 30
                        self.retry[path] = time.monotonic() + 1
                if address in self.backends:
                    self.stop_backend(address)
                self.retry.pop('backend:' + address, None)
                self.sync()
                return {'ok': True}
            if action == 'recover':
                if not recovery:
                    raise ValueError('Recovery is available only for supported built-in Bluetooth controllers.')
                if self.objects[adapter][ADAPTER].get('Powered'):
                    raise ValueError('Controller is already powered on.')
                if any(str(p).startswith(str(adapter) + '/') for p in self.busy):
                    raise ValueError('Wait for the current Bluetooth operation to finish.')
                recovery.start(str(adapter).rsplit('/', 1)[-1], time.monotonic(), manual=True)
                return {'ok': True}
            if action in {'power', 'scan', 'rename'}:
                saved = self.settings['controllers'].setdefault(address, {})
                if action == 'power':
                    if type(data.get('enabled')) is not bool:
                        raise ValueError('Power requires enabled true or false')
                    if data['enabled']:
                        hci = str(adapter).split('/')[-1]
                        for entry in (Path('/sys/class/bluetooth') / hci).glob('rfkill*/index'):
                            index = entry.read_text().strip()
                            if index.isdecimal():
                                subprocess.run(['rfkill', 'unblock', index], check=True, timeout=5)
                    self.set_power(adapter, data['enabled'], explicit=True)
                    saved['powered'] = data['enabled']
                elif action == 'rename':
                    name = str(data.get('name', '')).strip()
                    if not 1 <= len(name) <= 64:
                        raise ValueError('Controller name must contain 1–64 characters')
                    saved['name'] = name
                elif data.get('enabled') is True:
                    transport = data.get('transport', 'auto')
                    if transport not in {'auto', 'bredr', 'le'}:
                        raise ValueError('Invalid discovery transport')
                    if adapter not in self.scans:
                        self.interface(adapter, ADAPTER).SetDiscoveryFilter({'Transport': dbus.String(transport)})
                        self.interface(adapter, ADAPTER).StartDiscovery()
                    else:
                        transport = self.scans[adapter][1]
                    self.scans[adapter] = (time.monotonic() + 60, transport)
                elif adapter in self.scans:
                    self.interface(adapter, ADAPTER).StopDiscovery()
                    self.scans.pop(adapter, None)
                self.save()
                self.sync()
                return {'ok': True}
            device_address = str(data.get('address', '')).upper()
            if not MAC.fullmatch(device_address):
                raise ValueError('Select a valid Bluetooth device')
            key = address + '/' + device_address
            matches = [p for p, i in self.objects.items() if DEVICE in i and str(i[DEVICE].get('Adapter')) == adapter
                       and str(i[DEVICE].get('Address')) == device_address]
            if not matches:
                if action == 'forget':
                    self.settings['devices'].pop(key, None)
                    self.save()
                    return {'ok': True}
                raise ValueError('Device unavailable; scan with this controller first')
            path = matches[0]
            props = self.objects[path][DEVICE]
            saved = self.settings['devices'].setdefault(key, {'enabled': False, 'reconnect': False, 'volume': 100})
            classic = A2DP_SINK in props.get('UUIDs', [])
            le_available = self.le.available(path)
            saved.update(name=str(props.get('Alias', device_address)), audio=classic or le_available, paired=bool(props.get('Paired')))
            if action == 'pair':
                if self.pairing:
                    raise ValueError('Finish or cancel the current pairing before pairing another device')
                if path in self.busy:
                    raise ValueError('Device operation already in progress')
                self.pairing.add(path)
                def paired():
                    # BlueZ can resolve a BLE random address to its identity at pairing.
                    latest = self.interface(path, PROPS).GetAll(DEVICE)
                    stable_key = address + '/' + str(latest['Address'])
                    if stable_key != key:
                        self.settings['devices'].pop(key, None)
                        self.settings['devices'][stable_key] = saved
                    saved.update(paired=True, name=str(latest.get('Alias', latest['Address'])),
                                 audio=A2DP_SINK in latest.get('UUIDs', []))
                    self.objects[path][DEVICE] = latest
                    self.save()
                    self.pairing.discard(path)
                    self.clear_prompts(path)
                    self.properties(path, DEVICE, 'Trusted', dbus.Boolean(True))
                    connect_device(self, path, manual=True)
                self.operation(path, 'Pair', complete=paired)
            elif action == 'cancel':
                self.interface(path, DEVICE).CancelPairing()
                self.pairing.discard(path)
                self.clear_prompts(path)
            elif action == 'connect':
                connect_device(self, path, manual=True)
            elif action == 'disconnect':
                if path in self.busy:
                    raise ValueError('Wait for the current operation or cancel pairing first')
                saved.update(enabled=False, reconnect=False)
                self.resume_outputs.pop(key, None)
                self.operation(path, 'Disconnect')
            elif action == 'forget':
                if path in self.busy:
                    raise ValueError('Wait for the current operation or cancel pairing first')
                self.interface(adapter, ADAPTER).RemoveDevice(dbus.ObjectPath(path))
                self.settings['devices'].pop(key, None)
            elif action == 'output':
                if type(data.get('enabled')) is not bool:
                    raise ValueError('Output requires enabled true or false')
                if data['enabled'] and (not props.get('Paired') or not saved['audio']):
                    raise ValueError('Pair a Classic A2DP or compatible LE Audio speaker first')
                if data['enabled'] and le_available and not classic:
                    saved['codec'] = 'LC3'
                saved['enabled'] = data['enabled']
                saved['reconnect'] = data['enabled']
                self.resume_outputs.pop(key, None)
                if data['enabled']:
                    self.retry.pop(path, None)
                    if path not in self.busy and not (saved.get('codec') == 'LC3' and props.get('Connected')):
                        connect_device(self, path)
            elif action == 'reconnect':
                if type(data.get('enabled')) is not bool:
                    raise ValueError('Reconnect requires enabled true or false')
                saved['reconnect'] = data['enabled']
            elif action == 'volume':
                value = data.get('volume')
                if type(value) is not int or not 0 <= value <= 200:
                    raise ValueError('Volume must be an integer from 0 to 200')
                saved['volume'] = value
            elif action in ('codec', 'buffer', 'delay'):
                if not props.get('Paired') or not saved['audio']:
                    raise ValueError('Select a paired Bluetooth audio device')
                if action == 'codec':
                    available = list(self.streams.get(path, {}).get('codecs', [])) if props.get('Connected') else []
                    if le_available and props.get('Connected'):
                        available.append('LC3')
                    saved['codec'] = codecs.validate_codec(data.get('codec'), available)
                    self.codec_attempts.pop(key, None)
                    self.codec_errors.pop(key, None)
                elif action == 'buffer':
                    saved['buffer_ms'] = codecs.validate_buffer(data.get('buffer_ms'))
                else:
                    saved['delay_ms'] = validate_delay(data.get('delay_ms'))
            else:
                raise ValueError('Unsupported Bluetooth operation')
            self.save()
            self.sync()
            return {'ok': True}

    class Agent(dbus.service.Object):
        def __init__(self, manager):
            self.manager = manager
            super().__init__(bus, '/pamr/agent')

        @dbus.service.method('org.bluez.Agent1', in_signature='', out_signature='')
        def Release(self):
            self.manager.registered = False
            self.manager.clear_prompts()

        @dbus.service.method('org.bluez.Agent1', in_signature='o', out_signature='s', async_callbacks=('reply', 'reject'))
        def RequestPinCode(self, device, reply, reject):
            self.manager.prompt(device, 'pin', reply=reply, reject=reject)

        @dbus.service.method('org.bluez.Agent1', in_signature='o', out_signature='u', async_callbacks=('reply', 'reject'))
        def RequestPasskey(self, device, reply, reject):
            self.manager.prompt(device, 'passkey', reply=reply, reject=reject)

        @dbus.service.method('org.bluez.Agent1', in_signature='ou', out_signature='', async_callbacks=('reply', 'reject'))
        def RequestConfirmation(self, device, passkey, reply, reject):
            self.manager.prompt(device, 'confirm', f'{int(passkey):06}', reply, reject)

        @dbus.service.method('org.bluez.Agent1', in_signature='o', out_signature='', async_callbacks=('reply', 'reject'))
        def RequestAuthorization(self, device, reply, reject):
            self.manager.prompt(device, 'authorize', reply=reply, reject=reject)

        @dbus.service.method('org.bluez.Agent1', in_signature='os', out_signature='')
        def DisplayPinCode(self, device, pincode):
            self.manager.prompt(device, 'display', pincode)

        @dbus.service.method('org.bluez.Agent1', in_signature='ouq', out_signature='')
        def DisplayPasskey(self, device, passkey, entered):
            self.manager.prompt(device, 'display', f'{int(passkey):06} · {int(entered)} digits entered')

        @dbus.service.method('org.bluez.Agent1', in_signature='os', out_signature='')
        def AuthorizeService(self, device, service):
            props = self.manager.objects.get(device, {}).get(DEVICE, {})
            if str(device) not in self.manager.pairing and not (props.get('Paired') and props.get('Trusted')):
                raise Rejected('Device is not trusted')

        @dbus.service.method('org.bluez.Agent1', in_signature='', out_signature='')
        def Cancel(self):
            self.manager.clear_prompts()

    manager = Manager()
    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            self.connection.settimeout(15)
            try:
                raw = self.rfile.readline(32769)
                if len(raw) > 32768:
                    raise ValueError('Request too large')
                request = json.loads(raw)
                done = threading.Event()
                result = {}
                def dispatch():
                    try:
                        result.update(manager.action(request))
                    except Exception as exc:
                        result['error'] = str(exc)[:400]
                    finally:
                        done.set()
                    return False
                GLib.idle_add(dispatch)
                if not done.wait(10):
                    result = {'error': 'Bluetooth is busy; refresh to see operation status'}
                self.wfile.write(json.dumps(result).encode() + b'\n')
            except (OSError, ValueError):
                pass

    class Server(socketserver.ThreadingUnixStreamServer):
        daemon_threads = True
    for path in (CONTROL_SOCKET, AUDIO_SOCKET):
        Path(path).unlink(missing_ok=True)
    server = Server(CONTROL_SOCKET, Handler)
    os.chmod(CONTROL_SOCKET, 0o600)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    feed = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    feed.bind(AUDIO_SOCKET)
    os.chown(AUDIO_SOCKET, 0, grp.getgrnam('audio').gr_gid)
    os.chmod(AUDIO_SOCKET, 0o660)
    def receive():
        while True:
            packet = feed.recv(HEADER.size + MAX_PACKET_FRAMES * 8 * 2)
            if len(packet) <= HEADER.size:
                continue
            rate, channels = HEADER.unpack_from(packet)
            if not 8000 <= rate <= 192000 or not 1 <= channels <= 8 or (len(packet) - HEADER.size) % (channels * 2):
                continue
            for output in list(manager.outputs.values()):
                output.offer(packet)
            manager.le.offer(packet)
    threading.Thread(target=receive, daemon=True).start()
    loop = GLib.MainLoop()
    GLib.timeout_add_seconds(2, manager.sync)
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, lambda: loop.quit())
    try:
        loop.run()
    finally:
        manager.le.close()
        for output in manager.outputs.values():
            output.close()
        for address in list(manager.backends):
            manager.stop_backend(address)
        server.server_close()
        feed.close()


if __name__ == '__main__':
    main()
