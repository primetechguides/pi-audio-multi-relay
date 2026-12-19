"""Per-adapter BlueZ LC3 sources for paired LE Audio receivers."""
from __future__ import annotations

from array import array
import os
import queue
import socket
import time

from . import lc3
from .bluetooth_audio import HEADER, Output
from .bluetooth_capabilities import SINK_PAC, _uuid
from .delay import PcmDelay

SOURCE_PAC = _uuid('2bcb')
BTPROTO_ISO = getattr(socket, 'BTPROTO_ISO', 8)
ENDPOINT = 'org.bluez.MediaEndpoint1'
TRANSPORT = 'org.bluez.MediaTransport1'
MEDIA = 'org.bluez.Media1'
LC3_ID = 6
FRAME_BYTES = lc3.SAMPLES * 4
SILENCE = bytes(FRAME_BYTES)


def stereo(packet):
    if len(packet) < HEADER.size:
        raise ValueError('Truncated Bluetooth audio packet')
    rate, channels = HEADER.unpack_from(packet)
    pcm = packet[HEADER.size:]
    if rate != lc3.PCM_RATE or channels not in (1, 2) or len(pcm) % (2 * channels):
        raise ValueError('LC3 requires the Pi audio format to be 48 kHz mono or stereo')
    if channels == 1:
        samples = array('h', pcm)
        both = array('h', [0]) * (2 * len(samples))
        both[::2] = both[1::2] = samples
        return both.tobytes()
    return pcm


class IsoOutput(Output):
    """Keep controller timing independent of packet size and network jitter."""
    def __init__(self, address, fmt, link, volume=100, delay_ms=0):
        self.fmt = fmt
        self.link = link
        self.playing = False
        super().__init__('LC3', address, volume, delay_ms)

    def run(self):
        from .runtime import _SoftwareVolume
        try:
            with self.link as sock:
                sock.setblocking(False)
                encoder = lc3.Encoder(self.fmt)
                gain = _SoftwareVolume(self.volume, 2, None)
                gain.level = self.meter
                delay = PcmDelay(lc3.PCM_RATE, 2)
                pending = bytearray()
                deadline = time.monotonic()
                consecutive_drops = 0
                while not self.stop.is_set():
                    while len(pending) < FRAME_BYTES:
                        try:
                            created, packet = self.queue.get_nowait()
                        except queue.Empty:
                            break
                        if time.monotonic() - created > 0.2:
                            self.dropped += 1
                            continue
                        pending.extend(stereo(packet))
                    if len(pending) >= FRAME_BYTES:
                        frame = bytes(pending[:FRAME_BYTES])
                        del pending[:FRAME_BYTES]
                        self.playing = True
                    else:
                        if self.playing:
                            self.underruns += 1
                        self.playing = False
                        frame = SILENCE
                    gain.percent = self.volume
                    data = encoder.encode(gain.apply(delay.apply(frame, self.delay_ms)))
                    try:
                        if sock.send(data) != len(data):
                            raise OSError('Incomplete ISO audio frame')
                        consecutive_drops = 0
                    except BlockingIOError:
                        self.dropped += 1
                        consecutive_drops += 1
                        if consecutive_drops >= 50:
                            raise OSError('LE Audio transport stalled')
                    deadline = max(deadline + 0.010, time.monotonic())
                    self.stop.wait(deadline - time.monotonic())
        except (OSError, ValueError) as exc:
            self.error = f'LE Audio: {exc}'[:300]
        finally:
            self.playing = False
            self.stop.set()


def configuration(props):
    """BlueZ SelectProperties and explicit SetConfiguration use the same types."""
    import dbus
    fmt = lc3.select(props)
    qos = props.get('QoS', {})
    minimum = int(qos.get('MinimumDelay', qos.get('MimimumDelay', 0)))
    maximum = int(qos.get('MaximumDelay') or 0xffffff)
    delay = min(max(40000, minimum), maximum)
    if minimum > maximum or delay > 0xffffff:
        raise ValueError('Incompatible LE Audio presentation delay')
    phy = 1 if int(qos.get('PHY', 0)) == 1 else 2
    return dbus.Dictionary({
        'Capabilities': dbus.ByteArray(fmt.config()),
        'Metadata': dbus.ByteArray(lc3.METADATA),
        'QoS': dbus.Dictionary({
            'Interval': dbus.UInt32(lc3.FRAME_US), 'SDU': dbus.UInt16(fmt.sdu),
            'PHY': dbus.Byte(phy), 'Framing': dbus.Byte(0),
            'TargetLatency': dbus.Byte(2), 'PresentationDelay': dbus.UInt32(delay),
            'Retransmissions': dbus.Byte(5 if fmt.rate == 48000 else 2),
            'Latency': dbus.UInt16(20 if fmt.rate == 48000 else 10),
        }, signature='sv'),
    }, signature='sv')


def register_endpoint(bus, adapter, owner):
    import dbus
    import dbus.service

    class Source(dbus.service.Object):
        released = False

        def check(self, sender):
            if sender != owner:
                raise dbus.exceptions.DBusException('Only BlueZ can configure audio',
                                                    name='org.bluez.Error.NotAuthorized')

        @dbus.service.method(ENDPOINT, in_signature='a{sv}', out_signature='a{sv}', sender_keyword='sender')
        def SelectProperties(self, props, sender=None):
            self.check(sender)
            try:
                return configuration(props)
            except ValueError as exc:
                raise dbus.exceptions.DBusException(str(exc), name='org.bluez.Error.NotSupported')

        @dbus.service.method(ENDPOINT, in_signature='oa{sv}', out_signature='', sender_keyword='sender')
        def SetConfiguration(self, transport, props, sender=None):
            self.check(sender)
            device = str(props.get('Device', ''))
            if not device.startswith(adapter + '/dev_') or props.get('Codec') != LC3_ID:
                raise dbus.exceptions.DBusException('Wrong adapter or codec', name='org.bluez.Error.Rejected')
            try:
                fmt = lc3.Format.parse(props['Configuration'])
            except (KeyError, ValueError) as exc:
                raise dbus.exceptions.DBusException(str(exc), name='org.bluez.Error.NotSupported')
            self.transports[device] = (str(transport), fmt)

        @dbus.service.method(ENDPOINT, in_signature='o', out_signature='', sender_keyword='sender')
        def ClearConfiguration(self, transport, sender=None):
            self.check(sender)
            for device, (path, _) in list(self.transports.items()):
                if path == transport:
                    del self.transports[device]

        @dbus.service.method(ENDPOINT, in_signature='', out_signature='', sender_keyword='sender')
        def Release(self, sender=None):
            self.check(sender)
            self.released = True
            self.transports.clear()

    path = '/pamr/lc3/' + adapter.rsplit('/', 1)[1]
    source = Source(bus, path)
    source.transports = {}
    try:
        media = dbus.Interface(bus.get_object('org.bluez', adapter, introspect=False), MEDIA)
        media.RegisterEndpoint(dbus.ObjectPath(path), dbus.Dictionary({
            'UUID': SOURCE_PAC, 'Codec': dbus.Byte(LC3_ID),
            'Capabilities': dbus.ByteArray(lc3.CAPABILITIES),
        }, signature='sv'), timeout=3)
    except Exception:
        source.remove_from_connection()
        raise
    return source


def sink_endpoints(objects):
    """Only expose usable LC3 receiver PACs on their original controller."""
    sinks = {}
    for path, interfaces in objects.items():
        props = interfaces.get(ENDPOINT, {})
        if str(props.get('UUID', '')).lower() != SINK_PAC or props.get('Codec') != LC3_ID:
            continue
        device = str(props.get('Device', ''))
        if not device or not str(path).startswith(device + '/'):
            continue
        try:
            lc3.select(props)
        except ValueError:
            continue
        sinks.setdefault(device, (str(path), props))
    return sinks


def release_transport(proxy):
    # Closing our fd alone leaves BlueZ's MediaTransport owner in place.
    # The transport can already be gone after disconnection or a daemon restart.
    try:
        proxy.Release(dbus_interface=TRANSPORT, reply_handler=lambda: None,
                      error_handler=lambda exc: None, timeout=3)
    except Exception:
        pass


class LEAudio:
    """Bluetooth control runs on GLib. Only bounded PCM workers touch ISO sockets."""
    def __init__(self, bus):
        self.bus = bus
        self.owner = None
        self.sources = {}
        self.sinks = {}
        self.errors = {}
        self.retry = {}
        self.pending = {}
        self.outputs = {}
        self.reasons = {}

    def sync(self, adapters, radios, objects):
        supported = {}
        self.reasons.clear()
        for path, props in adapters.items():
            address = str(props['Address'])
            flags = radios[address].features or {}
            if not flags.get('cis_central'):
                continue
            uuids = objects[path].get(MEDIA, {}).get('SupportedUUIDs', [])
            if not lc3.library():
                self.reasons[address] = 'Install liblc3-1 to enable LE Audio.'
            elif SOURCE_PAC not in uuids:
                self.reasons[address] = 'Enable BlueZ experimental profiles and ISO sockets.'
            else:
                supported[path] = address
                if not props.get('Powered'):
                    self.reasons[address] = 'Power on this controller to use LE Audio.'
        try:
            owner = self.bus.get_name_owner('org.bluez') if supported or self.sources else None
        except Exception:
            # bluetoothd disappeared between GetManagedObjects and registration.
            owner = None
            supported.clear()
        for path, source in list(self.sources.items()):
            if (source.released or self.owner != owner or path not in supported
                    or source.address != supported[path]):
                if not source.released and owner == self.owner:
                    try:
                        self.bus.get_object('org.bluez', path, introspect=False).UnregisterEndpoint(
                            source.__dbus_object_path__, dbus_interface=MEDIA, signature='o', timeout=2)
                    except Exception:
                        pass
                self.sources.pop(path).remove_from_connection()
                self.retry.pop(path, None)
        self.owner = owner
        for path, address in supported.items():
            if path not in self.sources and time.monotonic() >= self.retry.get(path, 0):
                try:
                    source = register_endpoint(self.bus, path, owner)
                    source.address = address
                    self.sources[path] = source
                    self.errors.pop(path, None)
                except Exception as exc:
                    self.errors[path] = f'LC3 registration failed: {exc}'[:250]
                    self.retry[path] = time.monotonic() + 30
            if path not in self.sources:
                self.reasons[address] = self.errors.get(path, 'Waiting for BlueZ')
        self.sinks = sink_endpoints(objects)

    def controller(self, path, address):
        return dict(unicast=path in self.sources, reason=self.reasons.get(address, ''))

    def transport(self, path):
        source = self.sources.get(path.rsplit('/', 1)[0])
        return source.transports.get(path) if source else None

    def available(self, path):
        return bool(self.transport(path) or (path in self.sinks and path.rsplit('/', 1)[0] in self.sources))

    def stop_unicast(self, path):
        output = self.outputs.pop(path)
        output.close()
        release_transport(output.proxy)

    def play(self, path, settings):
        import dbus
        current = self.transport(path)
        output = self.outputs.get(path)
        if output and (output.stop.is_set() or current != (output.service, output.fmt)):
            self.stop_unicast(path)
            if output.error:
                self.errors[path] = output.error
                self.retry[path] = time.monotonic() + 5
        if path in self.outputs:
            self.outputs[path].volume = settings.get('volume', 100)
            self.outputs[path].delay_ms = settings.get('delay_ms', 0)
            return
        if path in self.pending or time.monotonic() < self.retry.get(path, 0):
            return
        if not current and path not in self.sinks:
            self.errors[path] = 'Waiting for a compatible LC3 endpoint on this device.'
            return
        token = self.pending[path] = object()

        def failed(exc):
            if self.pending.get(path) is token:
                self.pending.pop(path)
                self.errors[path] = f'LC3 connection failed: {exc}'[:260]
                self.retry[path] = time.monotonic() + 10

        def configured():
            if self.pending.get(path) is token:
                self.pending.pop(path)
                self.retry[path] = time.monotonic() + 1

        def acquired(handle, read_mtu, write_mtu):
            fd = handle.take()
            if self.pending.get(path) is not token or self.transport(path) != current:
                os.close(fd)
                release_transport(proxy)
                configured()
                return
            transport, fmt = current
            if write_mtu and write_mtu < fmt.sdu:
                os.close(fd)
                release_transport(proxy)
                failed('Transport MTU too small')
                return
            sock = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_SEQPACKET, BTPROTO_ISO, fileno=fd)
            self.pending.pop(path)
            self.errors.pop(path, None)
            output = IsoOutput(path, fmt, sock, settings.get('volume', 100), settings.get('delay_ms', 0))
            output.service = transport
            output.proxy = proxy
            self.outputs[path] = output

        try:
            if current:
                proxy = self.bus.get_object('org.bluez', current[0], introspect=False)
                proxy.Acquire(dbus_interface=TRANSPORT, reply_handler=acquired, error_handler=failed, timeout=10)
            else:
                endpoint, props = self.sinks[path]
                source = self.sources[path.rsplit('/', 1)[0]]
                proxy = self.bus.get_object('org.bluez', endpoint, introspect=False)
                proxy.SetConfiguration(dbus.ObjectPath(source.__dbus_object_path__), configuration(props),
                                       dbus_interface=ENDPOINT, reply_handler=configured, error_handler=failed, timeout=10)
        except Exception as exc:
            failed(exc)

    def retain(self, wanted):
        tracked = self.outputs.keys() | self.pending.keys() | self.errors.keys() | self.retry.keys()
        for path in {p for p in tracked if '/dev_' in p} - wanted:
            self.pending.pop(path, None)
            self.errors.pop(path, None)
            self.retry.pop(path, None)
            if path in self.outputs:
                self.stop_unicast(path)

    def offer(self, packet):
        for output in list(self.outputs.values()):
            if not output.stop.is_set():
                output.offer(packet)

    def close(self):
        workers = list(self.outputs.values())
        self.retain(set())
        for worker in workers:
            worker.thread.join(1)
