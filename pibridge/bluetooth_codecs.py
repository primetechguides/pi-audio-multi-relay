"""Discover BlueALSA A2DP encoders and the negotiated capabilities of each link."""
from __future__ import annotations

import re
import subprocess

BLUEALSA = '/usr/bin/bluealsa'
PCM = 'org.bluealsa.PCM1'
MANAGER = 'org.bluealsa.Manager1'
ROOT = '/org/bluealsa'
# BlueALSA encoder options apply to every transport on one daemon (one adapter).
# Rates are nominal stereo presets from bluealsa(8), never a measured bitrate.
PRESETS = {
    'SBC': ('--sbc-quality', 'high',
            {'low': '213', 'medium': '237', 'high': '345'}),
    'LDAC': ('--ldac-quality', 'standard',
             {'mobile': '330', 'standard': '660', 'high': '990'}),
    'MP3': ('--mp3-vbr-quality', 'standard',
            {'low': '100–130', 'medium': '140–185', 'standard': '170–210',
             'high': '190–250', 'extreme': '220–260'}),
}


def discover_encoders():
    try:
        result = subprocess.run([BLUEALSA, '--help'], capture_output=True, text=True, timeout=3,
                                env={'LC_ALL': 'C'}, check=True)
    except (OSError, subprocess.SubprocessError):
        return (), set()
    return parse_encoders(result.stdout + result.stderr)


def parse_encoders(help_text):
    match = re.search(r'^\s*a2dp-source:[ \t]*(.+)$', help_text, re.M | re.I)
    codecs = tuple(name.strip() for name in match[1].split(',')
                   if re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_+.-]{0,31}', name.strip())) if match else ()
    adjustable = {name for name, (flag, _, _) in PRESETS.items() if flag + '=' in help_text}
    return codecs, adjustable


def encoder_args(encoders, adjustable, preferences):
    args = []
    for name in encoders:
        if name != 'SBC':
            args.extend(['-c', name])
        if name in adjustable and name in PRESETS:
            flag, default, modes = PRESETS[name]
            mode = preferences.get(name, default)
            if mode in modes and mode != default:
                args.append(f'{flag}={mode}')
    return args


def bitrate_controls(codecs, adjustable, preferences):
    controls = {}
    for name, (_, default, modes) in PRESETS.items():
        if name in codecs and name in adjustable:
            value = preferences.get(name)
            controls[name] = dict(value=value if value in modes else default, modes=modes)
    return controls


def validate_presets(controls, values):
    if not isinstance(values, dict) or not values:
        raise ValueError('Select a bitrate preset')
    for name, mode in values.items():
        if name not in controls or not isinstance(mode, str) or mode not in controls[name]['modes']:
            raise ValueError('Unsupported bitrate preset for this controller')
    return values


def validate_codec(requested, available):
    if requested != 'auto' and requested not in available:
        raise ValueError('Connect this speaker and choose a codec supported by both devices')
    return requested


def controller_codecs(manager, hci):
    if hci not in manager.get('Adapters', []) or 'A2DP-source' not in manager.get('Profiles', []):
        return []
    return [str(item).split(':', 1)[1] for item in manager.get('Codecs', [])
            if str(item).startswith('A2DP-source:')]


def read_controller(bus, service, hci):
    """Query the actual adapter service, then intersect with each remote sink."""
    root = bus.get_object(service, ROOT, introspect=False)
    manager = root.GetAll(MANAGER, dbus_interface='org.freedesktop.DBus.Properties', timeout=1)
    codecs = controller_codecs(manager, hci)
    streams = {}
    if not codecs:
        return codecs, streams
    objects = root.GetManagedObjects(dbus_interface='org.freedesktop.DBus.ObjectManager', timeout=1)
    for path, interfaces in objects.items():
        pcm = interfaces.get(PCM, {})
        device = str(pcm.get('Device', ''))
        if (pcm.get('Transport') != 'A2DP-source' or pcm.get('Mode') != 'sink'
                or not device.startswith(f'/org/bluez/{hci}/dev_')):
            continue
        remote = bus.get_object(service, path, introspect=False)
        supported = remote.GetCodecs(dbus_interface=PCM, timeout=1)
        streams[device] = dict(
            path=str(path), sequence=int(pcm.get('Sequence', 0)),
            codecs=[codec for codec in codecs if codec in supported],
            active_codec=str(pcm.get('Codec', '')), rate=int(pcm.get('Sampling', 0)),
            channels=int(pcm.get('Channels', 0)), running=bool(pcm.get('Running')),
        )
    return codecs, streams


def validate_buffer(value):
    if type(value) is not int or not 20 <= value <= 200 or value % 10:
        raise ValueError('Use a Bluetooth playback buffer of 20–200 ms in 10 ms steps')
    return value
