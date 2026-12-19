"""PAMR v1 audio packets and MTU-sized UDP datagrams."""

from collections import OrderedDict
from dataclasses import dataclass
import struct
import time

from . import opus

MAGIC = b"PAB1"
VERSION = 1
OPUS_48K = 1
_HEADER = struct.Struct("!4sBBHIIQHBB")
HEADER_SIZE = _HEADER.size
MAX_IPV4_UDP_PAYLOAD_WITHOUT_FRAGMENTATION = 1472
PART_BYTES = MAX_IPV4_UDP_PAYLOAD_WITHOUT_FRAGMENTATION - HEADER_SIZE
# Larger PCM blocks repeat the original header. The high flag bit marks a
# part and the other seven bits give its zero-based index in the block.
_FLAGS_OFFSET = 5
_PCM_PART = 0x80
MAX_PACKET_MS = 30
MAX_PACKET_FRAMES = 192000 * MAX_PACKET_MS // 1000


class PacketError(ValueError):
    """A datagram is not a valid bridge packet."""


@dataclass(frozen=True, slots=True)
class Packet:
    session: int
    sequence: int
    frame_index: int
    frames: int
    channels: int
    sample_width: int
    pcm: bytes
    encoded: bytes = b""
    opus_kbps: int = 0

    @property
    def codec(self) -> str:
        return "opus" if self.encoded else "pcm"


def encode_packet(*, session: int, sequence: int, frame_index: int,
                  frames: int, channels: int, sample_width: int,
                  pcm: bytes = b"", encoded: bytes = b"") -> bytes:
    expected = frames * channels * sample_width
    if encoded:
        if pcm or channels not in (1, 2) or sample_width != 2 or not opus.packet_kbps(encoded, frames):
            raise PacketError("Invalid Opus packet")
    elif len(pcm) != expected:
        raise PacketError(f"PCM length {len(pcm)} != declared length {expected}")
    header = _HEADER.pack(
        MAGIC, VERSION, OPUS_48K if encoded else 0, HEADER_SIZE,
        session & 0xFFFFFFFF, sequence & 0xFFFFFFFF,
        frame_index, frames, channels, sample_width,
    )
    return header + (encoded or pcm)


def split_packet(packet: bytes) -> tuple[bytes, ...]:
    """Keep one audio sequence number and frame index across all parts."""
    if len(packet) <= MAX_IPV4_UDP_PAYLOAD_WITHOUT_FRAGMENTATION:
        return (packet,)
    if packet[_FLAGS_OFFSET] or len(packet) > HEADER_SIZE + 128 * PART_BYTES:
        raise PacketError("Unsupported multi-datagram packet")
    header = bytearray(packet[:HEADER_SIZE])
    parts = []
    for index, start in enumerate(range(HEADER_SIZE, len(packet), PART_BYTES)):
        header[_FLAGS_OFFSET] = _PCM_PART | index
        parts.append(bytes(header) + packet[start:start + PART_BYTES])
    return tuple(parts)


class PacketAssembler:
    """Reassemble reordered PCM parts without blocking later audio."""

    def __init__(self):
        self._pending = OrderedDict()

    def add(self, datagram: bytes, address: tuple[str, int]) -> bytes | None:
        if len(datagram) < HEADER_SIZE or not (datagram[_FLAGS_OFFSET] & _PCM_PART):
            return datagram
        magic, version, flags, size, _, _, _, frames, channels, width = _HEADER.unpack_from(datagram)
        index = flags & 0x7f
        total = frames * channels * width
        remaining = total - index * PART_BYTES
        if (magic != MAGIC or version != VERSION or size != HEADER_SIZE
                or width != 2 or not 1 <= channels <= 8 or frames > MAX_PACKET_FRAMES
                or total <= PART_BYTES or remaining <= 0
                or len(datagram) != HEADER_SIZE + min(PART_BYTES, remaining)):
            raise PacketError("Invalid PCM part")

        # Bound retained audio even if parts are lost or many senders appear.
        now = time.monotonic()
        while self._pending and now - next(iter(self._pending.values()))[0] >= 0.25:
            self._pending.popitem(last=False)
        header = bytearray(datagram[:HEADER_SIZE])
        header[_FLAGS_OFFSET] = 0
        key = (address, bytes(header))
        if key not in self._pending:
            if len(self._pending) >= 32:
                self._pending.popitem(last=False)
            self._pending[key] = (now, {})
        _, parts = self._pending[key]
        parts.setdefault(index, datagram[HEADER_SIZE:])
        if len(parts) * PART_BYTES < total:
            return None
        del self._pending[key]
        return bytes(header) + b"".join(parts[i] for i in range(len(parts)))


def decode_packet(datagram: bytes) -> Packet:
    if len(datagram) < HEADER_SIZE:
        raise PacketError("datagram is shorter than the packet header")
    magic, version, flags, header_size, session, sequence, frame_index, frames, channels, sample_width = _HEADER.unpack_from(datagram)
    if magic != MAGIC:
        raise PacketError("bad packet magic")
    if version != VERSION:
        raise PacketError(f"unsupported packet version {version}")
    if flags not in (0, OPUS_48K):
        raise PacketError("unsupported packet flags")
    if header_size != HEADER_SIZE:
        raise PacketError("unexpected packet header size")
    pcm = datagram[HEADER_SIZE:]
    if flags == OPUS_48K:
        kbps = opus.packet_kbps(pcm, frames)
        if not kbps or channels not in (1, 2) or sample_width != 2 or (channels == 1 and kbps > opus.MONO_LIMIT):
            raise PacketError("Invalid or unsupported Opus packet")
        return Packet(session, sequence, frame_index, frames, channels, sample_width, b"", pcm, kbps)
    expected = frames * channels * sample_width
    if not frames or not channels or not sample_width or len(pcm) != expected:
        raise PacketError("packet payload length does not match its format")
    return Packet(session, sequence, frame_index, frames, channels, sample_width, pcm)
