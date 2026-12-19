"""LC3 10 ms media frames and Bluetooth Basic Audio Profile negotiation."""
from __future__ import annotations

from array import array
import ctypes as ct
from dataclasses import dataclass
from functools import lru_cache
import struct
import sys

FRAME_US = 10000
PCM_RATE = 48000
SAMPLES = 480
# Frequency IDs, preferred octets/frame in BAP presets, highest quality first.
PRESETS = ((8, 48000, 100), (8, 48000, 75), (6, 32000, 80),
           (5, 24000, 60), (3, 16000, 40))
RATES = {code: rate for code, rate, _ in PRESETS}
# Media streaming context.
METADATA = bytes.fromhex('03 02 04 00')
# 16/24/32/48 kHz, 10 ms, one or two channels, 40–100 octets per frame.
CAPABILITIES = bytes.fromhex('03 01 b4 00 02 02 02 02 03 03 05 04 28 00 64 00 02 05 01')


def fields(blob):
    """Parse length/type/value triples without accepting truncated fields."""
    data = bytes(blob)
    out = {}
    while data:
        size = data[0]
        if size < 2 or size >= len(data) or data[1] in out:
            raise ValueError('Malformed LC3 capabilities')
        out[data[1]] = data[2:size+1]
        data = data[size+1:]
    return out


@dataclass(frozen=True)
class Format:
    frequency: int
    octets: int
    allocation: int = 0

    @property
    def rate(self):
        return RATES[self.frequency]

    @property
    def channels(self):
        return max(1, self.allocation.bit_count())

    @property
    def sdu(self):
        return self.channels * self.octets

    def config(self):
        data = bytes((2, 1, self.frequency, 2, 2, 1))
        if self.allocation:
            data += struct.pack('<BBI', 5, 3, self.allocation)
        return data + struct.pack('<BBH', 3, 4, self.octets)

    @classmethod
    def parse(cls, blob):
        data = fields(blob)
        if (len(data.get(1, b'')) != 1 or data[1][0] not in RATES or data.get(2) != b'\x01'
                or len(data.get(4, b'')) != 2 or data.get(5, b'\x01') != b'\x01'
                or (3 in data and len(data[3]) != 4)):
            raise ValueError('Unsupported LC3 frame configuration')
        fmt = cls(data[1][0], int.from_bytes(data[4], 'little'), int.from_bytes(data.get(3, b''), 'little'))
        if fmt.channels > 2 or not 40 <= fmt.octets <= 100:
            raise ValueError('Unsupported LC3 size or channel count')
        return fmt


def select(props):
    caps = fields(props.get('Capabilities', b''))
    if (len(caps.get(1, b'')) != 2 or len(caps.get(2, b'')) != 1 or not caps[2][0] & 2
            or len(caps.get(4, b'')) != 4 or len(caps.get(3, b'\x01')) != 1):
        raise ValueError('Speaker does not report a compatible 10 ms LC3 mode')
    freqs = int.from_bytes(caps[1], 'little')
    minimum, maximum = struct.unpack('<HH', caps[4])
    channels = caps.get(3, b'\x01')[0]
    locations = int(props.get('ChannelAllocation') or props.get('Locations') or 0)
    if channels & 2 and (locations & 3 == 3 or (not locations and not channels & 1)):
        allocation = 3  # front left and right on a single transport
    elif channels & 1:
        # A single left/right bud needs its own channel. For a mono speaker
        # with no fixed side, mix both channels instead of discarding one.
        allocation = locations if locations.bit_count() == 1 else 0
    else:
        raise ValueError('No compatible LC3 channel layout')
    for code, _, size in PRESETS:
        if freqs & (1 << (code - 1)) and minimum <= size <= maximum:
            return Format(code, size, allocation)
    raise ValueError('No shared LC3 sampling rate and frame size')


@lru_cache(maxsize=1)
def library():
    if sys.byteorder != 'little':
        return None
    try:
        lib = ct.CDLL('liblc3.so.1')
        num, ptr = ct.c_int, ct.c_void_p
        lib.lc3_encoder_size.argtypes = [num, num]
        lib.lc3_encoder_size.restype = ct.c_uint
        lib.lc3_setup_encoder.argtypes = [num, num, num, ptr]
        lib.lc3_setup_encoder.restype = ptr
        lib.lc3_encode.argtypes = [ptr, num, ptr, num, num, ptr]
        lib.lc3_encode.restype = num
        return lib
    except (AttributeError, OSError):
        return None


class Encoder:
    def __init__(self, fmt):
        self.fmt = Format.parse(fmt.config())
        self.lib = library()
        if not self.lib:
            raise ValueError('Install liblc3-1 to send LE Audio')
        size = self.lib.lc3_encoder_size(FRAME_US, PCM_RATE)
        if not size:
            raise ValueError('LC3 encoder is unavailable')
        self.storage = [ct.create_string_buffer(size) for _ in range(fmt.channels)]
        self.encoders = [self.lib.lc3_setup_encoder(FRAME_US, fmt.rate, PCM_RATE, mem)
                         for mem in self.storage]
        if not all(self.encoders):
            raise ValueError('LC3 rate conversion unavailable')

    def encode(self, pcm):
        # Input is always interleaved S16_LE stereo at 48 kHz. liblc3 downsamples.
        if len(pcm) != SAMPLES * 4:
            raise ValueError('Expected exactly 10 ms of 48 kHz stereo PCM')
        if self.fmt.channels == 1 and self.fmt.allocation not in (1, 2):
            stereo = array('h', pcm)
            pcm = array('h', ((a+b)//2 for a, b in zip(stereo[::2], stereo[1::2]))).tobytes()
            stride = 1
        else:
            stride = 2
        src = ct.create_string_buffer(pcm)
        out = ct.create_string_buffer(self.fmt.sdu)
        for i, encoder in enumerate(self.encoders):
            offset = 2 if self.fmt.allocation == 2 else i * 2
            if self.lib.lc3_encode(encoder, 0, ct.byref(src, offset), stride, self.fmt.octets,
                                   ct.byref(out, i * self.fmt.octets)) != 0:
                raise ValueError('LC3 encoding failed')
        return out.raw
