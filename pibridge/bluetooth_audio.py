"""Non-blocking local PCM fanout; Bluetooth stalls never hold up UDP audio."""
from __future__ import annotations

import os
from pathlib import Path
import queue
import re
import select
import socket
import struct
import subprocess
import threading
import time

from .delay import PcmDelay, validate_delay
from .bluetooth_codecs import validate_buffer

AUDIO_SOCKET = '/run/pamr-bluetooth/audio.sock'
CONTROL_SOCKET = '/run/pamr-bluetooth/control.sock'
HEADER = struct.Struct('!IH')


class AudioFeed:
    def __init__(self, rate: int, channels: int):
        self.header = HEADER.pack(rate, channels)
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.sock.setblocking(False)

    def send(self, pcm: bytes) -> None:
        try:
            self.sock.sendto(self.header + pcm, AUDIO_SOCKET)
        except OSError:
            pass  # Optional output: unavailable Bluetooth cannot interrupt the bridge.

    def close(self) -> None:
        self.sock.close()


class PeakMeter:
    def __init__(self):
        self.peaks = [0.0, 0.0]
        self.updated = 0.0
        self.clip_until = 0.0

    def observe(self, peaks, clipped):
        now = time.monotonic()
        # Decaying peak hold keeps short transients visible between HTTP polls.
        decay = max(0, 1 - (now - self.updated) / 0.7)
        self.peaks = [max(old * decay, value / 32768) for old, value in zip(self.peaks, peaks)]
        self.updated = now
        if clipped:
            self.clip_until = now + 2

    def snapshot(self):
        available = time.monotonic() - self.updated < 1
        return {'available': available, 'peaks': self.peaks if available else [0, 0],
                'clipping': available and time.monotonic() < self.clip_until}


class Output:
    """One bounded queue/process per receiver, with independent gain and recovery."""
    def __init__(self, service: str, address: str, volume: int, delay_ms: int = 0, buffer_ms: int = 200):
        self.delay_ms = validate_delay(delay_ms)
        self.buffer_ms = validate_buffer(buffer_ms)
        self.service, self.address, self.volume = service, address, volume
        self.queue = queue.Queue(maxsize=40)
        self.stop = threading.Event()
        self.meter = PeakMeter()
        self.error = ''
        self.dropped = 0
        self.underruns = 0
        self.diagnostic = ''
        self._stderr_pending = b''
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def offer(self, packet):
        try:
            self.queue.put_nowait((time.monotonic(), packet))
        except queue.Full:
            self.dropped += 1
            try:
                self.queue.get_nowait()
                self.queue.put_nowait((time.monotonic(), packet))
            except (queue.Empty, queue.Full):
                pass

    def close(self):
        self.stop.set()

    def run(self):
        from .runtime import _SoftwareVolume
        process = None
        audio_format = None
        retry = 0.0
        gain = None
        delay = None
        last_audio = 0.0
        try:
            while not self.stop.is_set():
                try:
                    created, packet = self.queue.get(timeout=0.2)
                except queue.Empty:
                    if process is not None and time.monotonic() - last_audio > 1:
                        self._terminate(process)
                        process = None
                    continue
                rate, channels = HEADER.unpack_from(packet)
                if process is not None:
                    self._read_diagnostics(process)
                if time.monotonic() - created > 0.2 or time.monotonic() < retry:
                    self.dropped += 1
                    delay = None
                    continue
                stage = 'Bluetooth audio playback'
                try:
                    if process is not None and process.poll() is not None:
                        self._read_diagnostics(process)
                        raise OSError(self.diagnostic or 'Bluetooth playback exited; retrying')
                    buffer_ms = self.buffer_ms
                    if process is None or audio_format != (rate, channels, buffer_ms):
                        if process is not None:
                            self._terminate(process)
                        # Quote the nested PCM so its commas belong to BlueALSA, not plug.
                        device = f'plug:{{SLAVE="bluealsa:SRV={self.service},DEV={self.address},PROFILE=a2dp"}}'
                        stage = 'Starting Bluetooth audio player as pamr'
                        self._stderr_pending = b''
                        self.diagnostic = ''
                        process = subprocess.Popen(
                            ['aplay', '-q', '-D', device, '-t', 'raw', '-f', 'S16_LE',
                             '-r', str(rate), '-c', str(channels), f'--buffer-time={buffer_ms * 1000}'],
                            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE, bufsize=0, user='pamr', group='audio', extra_groups=[])
                        os.set_blocking(process.stdin.fileno(), False)
                        os.set_blocking(process.stderr.fileno(), False)
                        audio_format = rate, channels, buffer_ms
                        gain = _SoftwareVolume(self.volume, channels, None)
                        delay = None
                        gain.level = self.meter
                    stage = 'Writing Bluetooth audio'
                    if delay is None or time.monotonic() - last_audio > 0.2:
                        delay = PcmDelay(rate, channels)
                    gain.percent = self.volume
                    # Meter represents PCM supplied to this output, before codec/hardware gain.
                    pcm = delay.apply(packet[HEADER.size:], self.delay_ms)
                    pcm = gain.apply(pcm)
                    view = memoryview(pcm)
                    deadline = time.monotonic() + 0.4
                    while view and not self.stop.is_set():
                        self._read_diagnostics(process)
                        if time.monotonic() > deadline or process.poll() is not None:
                            self._read_diagnostics(process)
                            raise OSError(self.diagnostic or 'Bluetooth audio stalled; retrying')
                        if select.select([], [process.stdin], [], 0.05)[1]:
                            try:
                                view = view[os.write(process.stdin.fileno(), view):]
                            except BlockingIOError:
                                continue
                    last_audio = time.monotonic()
                    self.error = ''
                except (OSError, ValueError) as exc:
                    self.error = f'{stage}: {exc}'[:300]
                    self.meter.updated = 0
                    if process is not None:
                        self._terminate(process)
                        process = None
                    retry = time.monotonic() + 3
        finally:
            if process is not None:
                self._terminate(process)

    def _read_diagnostics(self, process):
        # aplay reports underruns on stderr even while it continues playing.
        # Drain the pipe so repeated warnings cannot block the audio process.
        try:
            for _ in range(4):
                data = os.read(process.stderr.fileno(), 4096)
                if not data:
                    break
                lines = (self._stderr_pending + data).split(b'\n')
                self._stderr_pending = lines.pop()[-2048:]
                for line in lines:
                    message = line.decode(errors='replace').strip()
                    if not message or re.search(r'\[\d+\] D:', message):
                        continue
                    self.diagnostic = message[-300:]
                    if 'underrun' in message.lower():
                        self.underruns += 1
                    if self.underruns <= 1 or 'underrun' not in message.lower():
                        print(f'Bluetooth audio {self.address}: {message[:300]}', flush=True)
        except (BlockingIOError, OSError, ValueError):
            pass

    @staticmethod
    def _terminate(process):
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=0.3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        process.stdin.close()
        process.stderr.close()
