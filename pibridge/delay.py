"""Independent sample delays for S16_LE playback paths."""

MAX_DELAY_MS = 500


def validate_delay(value: int) -> int:
    if type(value) is not int or not 0 <= value <= MAX_DELAY_MS:
        raise ValueError(f"Delay must be a whole number from 0 to {MAX_DELAY_MS} ms")
    return value


class PcmDelay:
    """Delay whole frames without changing block size or sleeping in the audio loop."""

    def __init__(self, rate: int, channels: int):
        self.rate = rate
        self.frame_bytes = channels * 2
        self.pending = bytearray()
        self.delay_ms = 0

    def apply(self, pcm: bytes, delay_ms: int) -> bytes:
        if delay_ms != self.delay_ms:
            validate_delay(delay_ms)
            target = round(self.rate * delay_ms / 1000) * self.frame_bytes
            # Insert silence when increasing the delay. When decreasing it,
            # discard the oldest samples so playback catches up immediately.
            if target > len(self.pending):
                self.pending[:0] = bytes(target - len(self.pending))
            else:
                del self.pending[:len(self.pending) - target]
            self.delay_ms = delay_ms
        if not delay_ms:
            return pcm
        self.pending.extend(pcm)
        block = bytes(self.pending[:len(pcm)])
        del self.pending[:len(pcm)]
        return block
