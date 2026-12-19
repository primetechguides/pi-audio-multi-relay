"""Bounded, thread-safe packet reorder and concealment buffer."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import threading
import time

from .protocol import Packet

_MASK32 = 0xFFFFFFFF
_HALF32 = 0x80000000
_STALL_SECONDS = 0.250
_RESUME_PACKETS = 3


@dataclass(frozen=True, slots=True)
class PlaybackChunk:
    pcm: bytes
    kind: str  # "audio" or "silence"
    sequence: int
    encoded: bytes = b""
    session: int | None = None


class JitterBuffer:
    """Reorder UDP packets without allowing latency to grow without bound.

    Playback starts after ``prefill_packets``. A missing sequence is replaced by
    one packet of silence after ``timeout``. If producer and consumer clocks
    differ enough to exceed the high-water mark, one old packet is explicitly
    discarded, which bounds latency and exposes the correction in statistics.
    """

    def __init__(self, *, prefill_packets: int, max_packets: int, silence_bytes: int,
                 packet_ms: float = 5.0) -> None:
        if prefill_packets < 1:
            raise ValueError("prefill_packets must be positive")
        if max_packets < prefill_packets + 2:
            raise ValueError("max_packets must be at least prefill_packets + 2")
        if silence_bytes < 1:
            raise ValueError("silence_bytes must be positive")
        self.prefill_packets = prefill_packets
        self.max_packets = max_packets
        self.high_water_packets = min(max_packets, prefill_packets + 2)
        self.silence = bytes(silence_bytes)
        self._condition = threading.Condition()
        self._packets: dict[int, Packet] = {}
        self._session: int | None = None
        self._expected: int | None = None
        self._last_played: int | None = None
        self._last_accepted_at: float | None = None
        self._period = packet_ms / 1000
        self._resume: deque[tuple[float, Packet]] = deque(maxlen=_RESUME_PACKETS)
        self._started = False
        self._closed = False
        self._stats = {
            "accepted_packets": 0,
            "duplicate_packets": 0,
            "late_packets": 0,
            "overflow_drops": 0,
            "drift_drops": 0,
            "concealed_packets": 0,
            "session_resets": 0,
            "discontinuity_resets": 0,
            "played_packets": 0,
        }

    def put(self, packet: Packet) -> str:
        with self._condition:
            if self._closed:
                return "closed"
            now = time.monotonic()
            status = "accepted"
            if self._session is None:
                self._session = packet.session
                self._expected = packet.sequence
            elif packet.session != self._session:
                self._packets.clear()
                self._session = packet.session
                self._expected = packet.sequence
                self._last_played = None
                self._resume.clear()
                self._started = False
                self._stats["session_resets"] += 1
                status = "session_reset"
            elif self._last_accepted_at is not None and now - self._last_accepted_at >= _STALL_SECONDS:
                # Concealment advances _expected even when capture stops. Check
                # for progress before classifying the resumed stream as late.
                return self._resume_after_stall(packet, now)

            assert self._expected is not None
            distance = _forward_distance(self._expected, packet.sequence)
            if distance >= _HALF32:
                self._stats["late_packets"] += 1
                return "late"
            if distance > self.max_packets:
                self._packets.clear()
                self._expected = packet.sequence
                self._started = False
                self._stats["discontinuity_resets"] += 1
                status = "discontinuity_reset"
            if packet.sequence in self._packets:
                self._stats["duplicate_packets"] += 1
                return "duplicate"

            self._packets[packet.sequence] = packet
            self._stats["accepted_packets"] += 1
            if len(self._packets) > self.max_packets:
                farthest = max(self._packets, key=lambda seq: _forward_distance(self._expected or 0, seq))
                del self._packets[farthest]
                self._stats["overflow_drops"] += 1
                if farthest == packet.sequence:
                    status = "overflow"
            if status != "overflow":
                self._last_accepted_at = now
            self._condition.notify_all()
            return status

    def _resume_after_stall(self, packet: Packet, now: float) -> str:
        """Confirm a fresh run in the same session, under the buffer lock."""
        # Never rewind to audio already played, even after a long outage.
        if self._last_played is not None:
            distance = _forward_distance(self._last_played, packet.sequence)
            if not 0 < distance < _HALF32:
                self._stats["late_packets"] += 1
                return "late"

        if self._resume and now - self._resume[0][0] >= _STALL_SECONDS:
            self._resume.clear()
        if self._resume:
            if any(p.sequence == packet.sequence for _, p in self._resume):
                self._stats["duplicate_packets"] += 1
                return "duplicate"
            if packet.sequence != _next_sequence(self._resume[-1][1].sequence):
                self._resume.clear()
        self._resume.append((now, packet))
        # Three live packets normally span two periods. If they arrive within
        # one period, slide past the burst of backlogged datagrams first.
        if len(self._resume) < _RESUME_PACKETS or now - self._resume[0][0] < self._period:
            return "recovering"

        # Rebuild the normal prefill atomically. A short prefill should not
        # inherit extra latency from the packets used for confirmation.
        fresh = [p for _, p in self._resume][-self.prefill_packets:]
        self._packets = {p.sequence: p for p in fresh}
        self._expected = fresh[0].sequence
        self._started = False
        self._resume.clear()
        self._last_accepted_at = now
        self._stats["accepted_packets"] += len(fresh)
        self._stats["discontinuity_resets"] += 1
        self._condition.notify_all()
        return "discontinuity_reset"

    def take(self, *, timeout: float) -> PlaybackChunk | None:
        """Return the next audio/silence chunk, or None before prefill/after close."""
        if timeout < 0:
            raise ValueError("timeout must not be negative")
        deadline = time.monotonic() + timeout
        with self._condition:
            while not self._closed and not self._started:
                if len(self._packets) >= self.prefill_packets:
                    self._started = True
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._condition.wait(remaining)
            if self._closed:
                return None
            assert self._expected is not None

            if len(self._packets) > self.high_water_packets:
                self._packets.pop(self._expected, None)
                self._expected = _next_sequence(self._expected)
                self._stats["drift_drops"] += 1

            sequence = self._expected
            session = self._session
            while not self._closed:
                # A producer reset can occur while this consumer waits for a
                # missing packet. Never advance the new session's cursor using
                # the sequence captured before that reset (even at wraparound).
                if not self._started or self._expected != sequence or self._session != session:
                    return None
                packet = self._packets.pop(sequence, None)
                if packet is not None:
                    self._last_played = sequence
                    self._expected = _next_sequence(sequence)
                    self._stats["played_packets"] += 1
                    return PlaybackChunk(packet.pcm, "audio", sequence, packet.encoded, packet.session)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._expected = _next_sequence(sequence)
                    self._stats["concealed_packets"] += 1
                    return PlaybackChunk(self.silence, "silence", sequence)
                self._condition.wait(remaining)
            return None

    def close(self) -> None:
        with self._condition:
            self._closed = True
            self._condition.notify_all()

    def snapshot(self) -> dict[str, int]:
        with self._condition:
            return {**self._stats, "queued_packets": len(self._packets)}


def _forward_distance(start: int, value: int) -> int:
    return (value - start) & _MASK32


def _next_sequence(value: int) -> int:
    return (value + 1) & _MASK32
