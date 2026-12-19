"""Bounded 48 kHz low-delay Opus packets using the system libopus ABI."""

from __future__ import annotations

import ctypes as ct
from functools import lru_cache
import sys

RATE = 48000
PERIODS = (2.5, 5, 10, 20)
FRAMES = tuple(int(ms * RATE / 1000) for ms in PERIODS)
# 16 kbps steps give whole bytes even at 2.5 ms.
BITRATES = range(32, 321, 16)
MONO_LIMIT = 256
APPLICATION_RESTRICTED_LOWDELAY = 2051
SET_BITRATE, SET_VBR, SET_COMPLEXITY = 4002, 4006, 4010


@lru_cache(maxsize=1)
def _library():
    if sys.byteorder != "little":
        return None
    ptr, num = ct.c_void_p, ct.c_int
    try:
        lib = ct.CDLL("libopus.so.0")
        for name, args in {
            "opus_encoder_get_size": [num],
            "opus_decoder_get_size": [num],
            "opus_encoder_init": [ptr, num, num, num],
            "opus_decoder_init": [ptr, num, num],
            "opus_encoder_ctl": [ptr, num],  # followed by one integer
            "opus_encode": [ptr, ptr, num, ptr, num],
            "opus_decode": [ptr, ptr, num, ptr, num, num],
            "opus_packet_get_nb_samples": [ptr, num, num],
        }.items():
            function = getattr(lib, name)
            function.argtypes = args
            function.restype = num
        return lib
    except (OSError, AttributeError):
        return None


def available() -> bool:
    return _library() is not None


def packet_kbps(data: bytes, frames: int) -> int:
    """Validate the CBR length and the Opus duration before stream detection."""
    if frames not in FRAMES or not data:
        return 0
    kbps, remainder = divmod(len(data) * 8 * 48, frames)
    if remainder or kbps not in BITRATES:
        return 0
    lib = _library()
    if not lib or lib.opus_packet_get_nb_samples(data, len(data), RATE) != frames:
        return 0
    return kbps


def _check(result):
    if result < 0:
        raise ValueError(f"libopus error {result}")
    return result


class Encoder:
    def __init__(self, channels: int, kbps: int):
        self.lib = _library()
        if (not self.lib or channels not in (1, 2) or kbps not in BITRATES
                or (channels == 1 and kbps > MONO_LIMIT)):
            raise ValueError("Unsupported Opus encoder settings or missing libopus0")
        self.channels = channels
        self.kbps = kbps
        self.state = ct.create_string_buffer(_check(self.lib.opus_encoder_get_size(channels)))
        _check(self.lib.opus_encoder_init(self.state, RATE, channels, APPLICATION_RESTRICTED_LOWDELAY))
        for request, value in ((SET_VBR, 0), (SET_BITRATE, kbps * 1000), (SET_COMPLEXITY, 5)):
            _check(self.lib.opus_encoder_ctl(self.state, request, ct.c_int(value)))

    def encode(self, pcm: bytes, frames: int) -> bytes:
        if frames not in FRAMES or len(pcm) != frames * self.channels * 2:
            raise ValueError("Invalid PCM block for Opus")
        size = frames * self.kbps // (48 * 8)
        out = ct.create_string_buffer(size)
        if _check(self.lib.opus_encode(self.state, pcm, frames, out, size)) != size:
            raise ValueError("Unexpected Opus packet length")
        return out.raw


class Decoder:
    def __init__(self, channels: int):
        self.lib = _library()
        if not self.lib or channels not in (1, 2):
            raise ValueError("Unsupported Opus decoder settings or missing libopus0")
        self.channels = channels
        self.state = ct.create_string_buffer(_check(self.lib.opus_decoder_get_size(channels)))
        _check(self.lib.opus_decoder_init(self.state, RATE, channels))

    def decode(self, data: bytes | None, frames: int) -> bytes:
        # A null packet requests Opus packet-loss concealment.
        if frames not in FRAMES:
            raise ValueError("Invalid Opus frame count")
        pcm = ct.create_string_buffer(frames * self.channels * 2)
        count = _check(self.lib.opus_decode(self.state, data, len(data or b""), pcm, frames, 0))
        if count != frames:
            raise ValueError("Unexpected Opus packet duration")
        return pcm.raw
