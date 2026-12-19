"""ALSA subprocess and UDP sender/receiver runtime."""

from __future__ import annotations

from array import array
from dataclasses import replace
import ipaddress
import json
import os
from pathlib import Path
import secrets
import selectors
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
from typing import BinaryIO, TextIO

from . import opus
from .bluetooth_audio import AudioFeed
from .config import BridgeConfig, ConfigError, load_config
from .delay import PcmDelay
from .discovery import browse_receivers, current_working_group
from .jitter import JitterBuffer
from .protocol import (
    MAX_IPV4_UDP_PAYLOAD_WITHOUT_FRAGMENTATION, MAX_PACKET_MS,
    Packet, PacketAssembler, PacketError, decode_packet, encode_packet, split_packet,
)


class BridgeRuntimeError(RuntimeError):
    """The bridge cannot start or its audio/network process failed."""


LEVEL_PATH = Path("/run/pamr/level.json")
SENDER_PATH = Path("/run/pamr/sender.json")


class _LevelMeter:
    """Publish short-window PCM peaks for the local dashboard."""

    def __init__(self, channels: int, path: Path | None) -> None:
        self.channels = channels
        self.path = path
        self.peaks = [0, 0]
        self.clipping_until = 0.0
        self.next_publish = 0.0

    def observe(self, peaks: list[int], clipped: bool) -> None:
        if self.path is None:
            return
        now = time.monotonic()
        for index in range(min(2, len(peaks))):
            self.peaks[index] = max(self.peaks[index], peaks[index])
        if clipped:
            self.clipping_until = now + 2.0
        if now < self.next_publish:
            return
        self.next_publish = now + 0.1
        data = {
            "peaks": [round(peak / 32768, 5) for peak in self.peaks],
            "clipping": now < self.clipping_until,
            "updated": time.time(),
        }
        self.peaks = [0, 0]
        temporary = self.path.with_suffix(".tmp")
        try:
            temporary.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
            temporary.chmod(0o644)
            os.replace(temporary, self.path)
        except OSError:
            pass


class _SoftwareVolume:
    """Apply local S16_LE gain and meter the resulting samples."""

    def __init__(self, percent: int, channels: int, level_path: Path | None) -> None:
        self.percent = percent
        self.channels = channels
        self.level = _LevelMeter(channels, level_path)

    def apply(self, pcm: bytes) -> bytes:
        if self.percent == 0:
            self.level.observe([0, 0], False)
            return bytes(len(pcm))
        samples = array("h")
        samples.frombytes(pcm)
        if sys.byteorder != "little":
            samples.byteswap()
        peaks = [0, 0]
        clipped = False
        for index, sample in enumerate(samples):
            scaled = sample if self.percent == 100 else round(sample * self.percent / 100)
            if scaled < -32768 or scaled > 32767:
                clipped = True
            output = max(-32768, min(32767, scaled))
            if abs(output) >= 32767:
                clipped = True
            channel = index % self.channels
            if channel < 2:
                peaks[channel] = max(peaks[channel], abs(output))
            if self.percent != 100:
                samples[index] = output
        self.level.observe(peaks, clipped)
        if self.percent == 100:
            return pcm
        if sys.byteorder != "little":
            samples.byteswap()
        return samples.tobytes()


class _LiveAudio:
    """Refresh gain and output delays together without restarting ALSA."""

    def __init__(self, config: BridgeConfig, config_path: Path | None, level_path: Path | None):
        self.config_path = config_path
        self.volume = _SoftwareVolume(config.audio.volume_percent, config.audio.channels, level_path)
        self.receiver = config.receiver
        self._next_check = 0.0
        self._last_mtime_ns: int | None = None

    def refresh(self) -> None:
        if self.config_path is None:
            return
        now = time.monotonic()
        if now < self._next_check:
            return
        self._next_check = now + 0.25
        try:
            mtime_ns = self.config_path.stat().st_mtime_ns
            if mtime_ns != self._last_mtime_ns:
                config = load_config(self.config_path)
                self.volume.percent = config.audio.volume_percent
                self.receiver = config.receiver
                self._last_mtime_ns = mtime_ns
        except (OSError, ConfigError):
            pass


class _Counters:
    def __init__(self, names: tuple[str, ...]) -> None:
        self._lock = threading.Lock()
        self._values = {name: 0 for name in names}

    def add(self, name: str, amount: int = 1) -> None:
        with self._lock:
            self._values[name] += amount

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return dict(self._values)


class Sender:
    def __init__(self, config: BridgeConfig, *, arecord_executable: str = "arecord",
                 quiet: bool = False, stats_stream: TextIO | None = None,
                 volume_config_path: Path | None = None,
                 level_path: Path | None = None) -> None:
        self.config = config
        self.arecord_executable = arecord_executable
        self.quiet = quiet
        self.stats_stream = stats_stream or sys.stderr
        self._counters = _Counters((
            "source_packets", "pcm_bytes", "target_datagrams", "wire_bytes", "send_errors",
        ))
        self._discovery_lock = threading.Lock()
        self._discovered_targets: tuple[tuple[str, int], ...] = ()
        self._bluetooth = AudioFeed(config.audio.rate, config.audio.channels)
        self._live = _LiveAudio(config, volume_config_path, level_path)

    def snapshot(self) -> dict[str, int]:
        return self._counters.snapshot()

    def run(self, stop_event: threading.Event) -> None:
        self.config.validate()
        # A clean exit keeps systemd's Restart=on-failure idle across reboots.
        if not self.config.audio.capture_device:
            self._bluetooth.close()
            print("Choose a capture device in Audio → Device routing to start audio.", file=self.stats_stream)
            return
        static_targets = _resolve_targets(self.config)
        discovery_stop = threading.Event()
        discovery_thread: threading.Thread | None = None
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        process: subprocess.Popen[bytes] | None = None
        selector: selectors.BaseSelector | None = None
        session = secrets.randbits(32) or 1
        sequence = 0
        frame_index = 0
        next_stats = time.monotonic() + self.config.runtime.stats_interval
        try:
            audio = self.config.audio
            encoder = opus.Encoder(audio.channels, audio.opus_kbps) if audio.codec == "opus" else None
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, self.config.network.socket_buffer_bytes)
            # Linux IP_PKTINFO selects the outgoing interface per UDP datagram
            # without requiring the service to retain network capabilities.
            send_control = []
            if self.config.network.audio_interface:
                try:
                    index = socket.if_nametoindex(self.config.network.audio_interface)
                except OSError as exc:
                    raise BridgeRuntimeError(
                        f"audio output interface {self.config.network.audio_interface} is unavailable: {exc}"
                    ) from exc
                send_control = [(socket.IPPROTO_IP, getattr(socket, "IP_PKTINFO", 8),
                                 struct.pack("=I4s4s", index, bytes(4), bytes(4)))]
            if self.config.discovery.enabled:
                discovery_thread = threading.Thread(
                    target=self._discovery_loop,
                    args=(discovery_stop,), name="receiver-discovery", daemon=True,
                )
                discovery_thread.start()
            command = build_arecord_command(self.config, self.arecord_executable)
            process = _spawn_audio(command, stdout=subprocess.PIPE)
            assert process.stdout is not None
            selector = selectors.DefaultSelector()
            selector.register(process.stdout, selectors.EVENT_READ)
            while not stop_event.is_set():
                pcm = _read_exact_interruptible(
                    process.stdout, self.config.payload_bytes, selector, stop_event, process
                )
                if pcm is None:
                    break
                self._live.refresh()
                pcm = self._live.volume.apply(pcm)
                self._bluetooth.send(pcm)
                packet = encode_packet(
                    session=session,
                    sequence=sequence,
                    frame_index=frame_index,
                    frames=self.config.packet_frames,
                    channels=self.config.audio.channels,
                    sample_width=self.config.sample_width,
                    pcm=b"" if encoder else pcm,
                    encoded=encoder.encode(pcm, self.config.packet_frames) if encoder else b"",
                )
                self._counters.add("source_packets")
                self._counters.add("pcm_bytes", len(pcm))
                targets = self._current_targets(static_targets)
                for datagram in split_packet(packet):
                    for target in targets:
                        try:
                            if send_control:
                                sock.sendmsg([datagram], send_control, 0, target)
                            else:
                                sock.sendto(datagram, target)
                        except OSError:
                            self._counters.add("send_errors")
                        else:
                            self._counters.add("target_datagrams")
                            self._counters.add("wire_bytes", len(datagram))
                sequence = (sequence + 1) & 0xFFFFFFFF
                frame_index = (frame_index + self.config.packet_frames) & 0xFFFFFFFFFFFFFFFF
                now = time.monotonic()
                if now >= next_stats:
                    self._print_stats(targets)
                    next_stats = now + self.config.runtime.stats_interval
        except ValueError as exc:
            raise BridgeRuntimeError(f"cannot encode network audio: {exc}") from exc
        finally:
            self._bluetooth.close()
            discovery_stop.set()
            if discovery_thread is not None:
                discovery_thread.join(6)
            if selector is not None:
                selector.close()
            sock.close()
            if process is not None:
                _stop_process(process)
            if not self.quiet:
                self._print_stats(self._current_targets(static_targets), final=True)

    def _current_targets(self, static_targets: tuple[tuple[str, int], ...]) -> tuple[tuple[str, int], ...]:
        with self._discovery_lock:
            dynamic_targets = self._discovered_targets
        return tuple(dict.fromkeys((*static_targets, *dynamic_targets)))

    def _discovery_loop(self, stop: threading.Event) -> None:
        options = self.config.discovery
        while not stop.is_set():
            try:
                found = browse_receivers(
                    options.interface, options.subnet, current_working_group()
                )
            except RuntimeError as exc:
                if not self.quiet:
                    print(f"receiver discovery: {exc}", file=self.stats_stream, flush=True)
            else:
                with self._discovery_lock:
                    changed = found != self._discovered_targets
                    self._discovered_targets = found
                if changed and not self.quiet:
                    label = ", ".join(f"{host}:{port}" for host, port in found) or "(none)"
                    print(f"receiver discovery: {label}", file=self.stats_stream, flush=True)
            stop.wait(options.refresh_seconds)

    def _print_stats(self, targets: tuple[tuple[str, int], ...], final: bool = False) -> None:
        if self.quiet:
            return
        values = self.snapshot()
        label = "sender final" if final else "sender health"
        print(
            f"{label}: source={values['source_packets']} packets/{values['pcm_bytes']} PCM bytes, "
            f"fanout={values['target_datagrams']} datagrams/{values['wire_bytes']} wire bytes, "
            f"errors={values['send_errors']}, targets={len(targets)}",
            file=self.stats_stream,
            flush=True,
        )


class Receiver:
    def __init__(self, config: BridgeConfig, *, aplay_executable: str = "aplay",
                 quiet: bool = False, stats_stream: TextIO | None = None,
                 volume_config_path: Path | None = None,
                 level_path: Path | None = None,
                 sender_path: Path | None = None) -> None:
        self.config = config
        self.aplay_executable = aplay_executable
        self.quiet = quiet
        self.stats_stream = stats_stream or sys.stderr
        self._counters = _Counters((
            "received_datagrams", "received_wire_bytes", "disallowed_packets", "malformed_packets",
            "format_mismatch_packets", "playback_packets", "playback_bytes",
        ))
        self._playback_config = config
        self._buffer = self._new_buffer(config)
        self._previous_counts: dict[str, int] = {}
        self._playback_stop = threading.Event()
        self._process: subprocess.Popen[bytes] | None = None
        self._thread: threading.Thread | None = None
        self._failure: list[BaseException] = []
        self._bluetooth = AudioFeed(config.audio.rate, config.audio.channels)
        self._live = _LiveAudio(config, volume_config_path, level_path)
        self._sender_path = sender_path
        self._next_sender_publish = 0.0
        self._last_sender_ip = ""

    @staticmethod
    def _new_buffer(config: BridgeConfig) -> JitterBuffer:
        return JitterBuffer(prefill_packets=config.jitter_packets,
                            max_packets=config.max_buffer_packets,
                            packet_ms=config.audio.packet_ms,
                            silence_bytes=config.payload_bytes)

    def _start_playback(self, packet: Packet) -> None:
        # Derive timing from the original preferences on every change. Never
        # persist the detected period or the temporary buffer adjustments.
        self._stop_playback()
        if self._thread is not None and self._thread.is_alive():
            raise BridgeRuntimeError("old playback thread did not stop")
        totals = self.snapshot()
        self._previous_counts = {key: totals[key] for key in self._buffer.snapshot()
                                 if key != "queued_packets"}
        audio = replace(self.config.audio, packet_ms=1000 * packet.frames / self.config.audio.rate,
                        codec=packet.codec, opus_kbps=packet.opus_kbps or self.config.audio.opus_kbps)
        self._playback_config = replace(self.config, audio=audio)
        self._buffer = self._new_buffer(self._playback_config)
        self._playback_stop = threading.Event()
        self._next_sender_publish = 0
        command = build_aplay_command(self._playback_config, self.aplay_executable)
        self._process = _spawn_audio(command, stdin=subprocess.PIPE)
        self._thread = threading.Thread(target=self._playback_loop,
                                        args=(self._process, self._playback_stop),
                                        name="pcm-playback", daemon=True)
        self._thread.start()

    def _stop_playback(self) -> None:
        self._playback_stop.set()
        self._buffer.close()
        if self._thread is not None:
            self._thread.join(0.1)
        if self._process is not None:
            _stop_process(self._process, close_stdin=True)
            self._process = None
        if self._thread is not None:
            self._thread.join(1.0)

    def _clear_sender(self) -> None:
        if self._sender_path is not None:
            try:
                self._sender_path.unlink(missing_ok=True)
            except OSError:
                pass

    def _publish_sender(self, source_ip: str) -> None:
        if self._sender_path is None:
            return
        now = time.monotonic()
        if source_ip == self._last_sender_ip and now < self._next_sender_publish:
            return
        self._last_sender_ip = source_ip
        self._next_sender_publish = now + 1.0
        temporary = self._sender_path.with_suffix(".tmp")
        try:
            temporary.write_text(
                json.dumps({"address": source_ip, "updated": time.time(),
                            "codec": self._playback_config.audio.codec,
                            "bitrate_bps": self._playback_config.network_bitrate_bps,
                            "packet_ms": self._playback_config.audio.packet_ms}, separators=(",", ":")),
                encoding="utf-8",
            )
            temporary.chmod(0o644)
            os.replace(temporary, self._sender_path)
        except OSError:
            pass

    def snapshot(self) -> dict[str, int]:
        counts = self._buffer.snapshot()
        for key, previous in self._previous_counts.items():
            counts[key] += previous
        return {**self._counters.snapshot(), **counts}

    def run(self, stop_event: threading.Event) -> None:
        self.config.validate()
        if not self.config.audio.playback_device:
            self._bluetooth.close()
            print("Choose a playback device in Audio → Device routing to start audio.", file=self.stats_stream)
            return
        self._clear_sender()
        allow_networks = tuple(ipaddress.ip_network(value, strict=False) for value in self.config.receiver.source_allowlist)
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        receive_index = 0
        assembler = PacketAssembler()
        pending: list[Packet] = []
        pending_address = None
        pending_since = 0.0
        next_switch = 0.0
        next_stats = time.monotonic() + self.config.runtime.stats_interval
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, self.config.network.socket_buffer_bytes)
            if self.config.network.audio_interface:
                try:
                    receive_index = socket.if_nametoindex(self.config.network.audio_interface)
                except OSError as exc:
                    raise BridgeRuntimeError(
                        f"audio input interface {self.config.network.audio_interface} is unavailable: {exc}"
                    ) from exc
                sock.setsockopt(socket.IPPROTO_IP, getattr(socket, "IP_PKTINFO", 8), 1)
            sock.bind((self.config.network.bind, self.config.network.port))
            sock.settimeout(0.1)
            while not stop_event.is_set():
                if self._failure:
                    break
                if self._process is not None and self._process.poll() is not None:
                    self._failure.append(BridgeRuntimeError(f"aplay exited unexpectedly with status {self._process.returncode}"))
                    break
                try:
                    if receive_index:
                        datagram, ancillary, _flags, address = sock.recvmsg(65535, socket.CMSG_SPACE(12))
                        arrived_on = next((struct.unpack_from("=I", data)[0]
                                           for level, kind, data in ancillary
                                           if level == socket.IPPROTO_IP
                                           and kind == getattr(socket, "IP_PKTINFO", 8)
                                           and len(data) >= 12), 0)
                        if arrived_on != receive_index:
                            continue
                    else:
                        datagram, address = sock.recvfrom(65535)
                except socket.timeout:
                    continue
                except OSError as exc:
                    if stop_event.is_set():
                        break
                    raise BridgeRuntimeError(f"UDP receive failed: {exc}") from exc
                self._counters.add("received_datagrams")
                self._counters.add("received_wire_bytes", len(datagram))
                source_ip = address[0]
                if not _source_allowed_compiled(source_ip, allow_networks):
                    self._counters.add("disallowed_packets")
                    continue
                if len(datagram) > MAX_IPV4_UDP_PAYLOAD_WITHOUT_FRAGMENTATION:
                    self._counters.add("format_mismatch_packets")
                    continue
                try:
                    complete = assembler.add(datagram, address)
                    if complete is None:
                        continue
                    packet = decode_packet(complete)
                except PacketError:
                    self._counters.add("malformed_packets")
                    continue
                if (packet.channels != self.config.audio.channels
                        or packet.sample_width != self.config.sample_width
                        or (packet.encoded and self.config.audio.rate != opus.RATE)
                        or not 0.5 <= packet.frames * 1000 / self.config.audio.rate <= MAX_PACKET_MS):
                    self._counters.add("format_mismatch_packets")
                    continue

                # A stray, duplicate or delayed datagram must not reopen ALSA.
                # Confirm three advancing packets from one stream, retaining
                # them for prefill. Bound reopens even with conflicting sources.
                if (self._process is None or packet.frames != self._playback_config.packet_frames
                        or packet.codec != self._playback_config.audio.codec
                        or (packet.encoded and packet.opus_kbps != self._playback_config.audio.opus_kbps)):
                    now = time.monotonic()
                    if now < next_switch:
                        continue
                    if (not pending or pending_address != address or now - pending_since > 0.5
                            or pending[-1].session != packet.session
                            or pending[-1].frames != packet.frames
                            or pending[-1].opus_kbps != packet.opus_kbps
                            or packet.sequence != (pending[-1].sequence + 1) & 0xFFFFFFFF):
                        pending.clear()
                        pending_address = address
                        pending_since = now
                    pending.append(packet)
                    if len(pending) < 3:
                        continue
                    self._start_playback(packet)
                    next_switch = time.monotonic() + 0.5
                    for buffered in pending:
                        self._buffer.put(buffered)
                else:
                    self._buffer.put(packet)
                pending.clear()
                self._publish_sender(source_ip)
                now = time.monotonic()
                if now >= next_stats:
                    self._print_stats()
                    next_stats = now + self.config.runtime.stats_interval
        except OSError as exc:
            raise BridgeRuntimeError(f"receiver cannot bind/start on {self.config.network.bind}:{self.config.network.port}: {exc}") from exc
        finally:
            stop_event.set()
            self._clear_sender()
            sock.close()
            self._stop_playback()
            self._bluetooth.close()
            if not self.quiet:
                self._print_stats(final=True)
        if self._failure:
            failure = self._failure[0]
            if isinstance(failure, BridgeRuntimeError):
                raise failure
            raise BridgeRuntimeError(f"playback failed: {failure}") from failure

    def _playback_loop(self, process: subprocess.Popen[bytes], stop_event: threading.Event) -> None:
        assert process.stdin is not None
        try:
            audio = self._playback_config.audio
            period = audio.packet_ms / 1000.0
            node_delay = PcmDelay(audio.rate, audio.channels)
            wired_delay = PcmDelay(audio.rate, audio.channels)
            decoder = None
            last_session = expected = None
            missing_ms = 0.0
            next_write: float | None = None
            # Keep the original cadence across brief scheduler stalls. Rebasing
            # after each late write slowly empties the ALSA queue. Limit the
            # backlog to two packet intervals or 10 ms, whichever is shorter.
            catch_up = min(2 * period, 0.010)
            while not stop_event.is_set():
                if next_write is not None:
                    delay = next_write - time.monotonic()
                    if delay > 0 and stop_event.wait(delay):
                        break
                chunk = self._buffer.take(timeout=period)
                if chunk is None:
                    next_write = None
                    continue
                self._live.refresh()
                # Decode only in playout order. Never pass compressed bytes to
                # the gain, Bluetooth or ALSA paths, even on a corrupt packet.
                pcm = chunk.pcm
                if audio.codec == "opus":
                    missing_ms = 0 if chunk.encoded else missing_ms + audio.packet_ms
                    if missing_ms > 20 or chunk.sequence != expected or (
                            chunk.encoded and chunk.session != last_session):
                        decoder = None
                    if chunk.encoded:
                        last_session = chunk.session
                        if decoder is None:
                            decoder = opus.Decoder(audio.channels)
                    if decoder is not None:
                        try:
                            pcm = decoder.decode(chunk.encoded or None, self._playback_config.packet_frames)
                        except ValueError:
                            self._counters.add("malformed_packets")
                            decoder = None
                            pcm = self._buffer.silence
                    expected = (chunk.sequence + 1) & 0xFFFFFFFF
                pcm = node_delay.apply(pcm, self._live.receiver.delay_ms)
                pcm = self._live.volume.apply(pcm)
                self._bluetooth.send(pcm)
                wired = wired_delay.apply(pcm, self._live.receiver.wired_delay_ms)
                _write_all(process.stdin, wired if self._live.volume.percent else bytes(len(wired)))
                self._counters.add("playback_packets")
                self._counters.add("playback_bytes", len(pcm))
                now = time.monotonic()
                if next_write is None:
                    next_write = now + period
                else:
                    # A missing packet already cost a wait. Do not accumulate
                    # additional catch-up work during an input outage.
                    earliest = now if chunk.kind == "silence" else now - catch_up
                    next_write = max(next_write + period, earliest)
        except (BrokenPipeError, OSError, ValueError) as exc:
            if not stop_event.is_set():
                self._failure.append(exc)
                stop_event.set()

    def _print_stats(self, final: bool = False) -> None:
        if self.quiet:
            return
        values = self.snapshot()
        label = "receiver final" if final else "receiver health"
        print(
            f"{label}: rx={values['received_datagrams']}, accepted={values['accepted_packets']}, "
            f"played={values['played_packets']}, silence={values['concealed_packets']}, "
            f"late={values['late_packets']}, duplicate={values['duplicate_packets']}, "
            f"overflow={values['overflow_drops']}, drift-drops={values['drift_drops']}, "
            f"resyncs={values['discontinuity_resets']}, denied={values['disallowed_packets']}, "
            f"malformed={values['malformed_packets']}, "
            f"format-mismatch={values['format_mismatch_packets']}, queued={values['queued_packets']}",
            file=self.stats_stream,
            flush=True,
        )


def build_arecord_command(config: BridgeConfig, executable: str = "arecord") -> list[str]:
    return [
        executable,
        "--quiet",
        f"--device={config.audio.capture_device}",
        "--file-type=raw",
        f"--format={config.audio.format}",
        f"--rate={config.audio.rate}",
        f"--channels={config.audio.channels}",
        f"--period-size={config.packet_frames}",
        f"--buffer-size={config.alsa_buffer_frames}",
    ]


def build_aplay_command(config: BridgeConfig, executable: str = "aplay") -> list[str]:
    return [
        executable,
        "--quiet",
        f"--device={config.audio.playback_device}",
        "--file-type=raw",
        f"--format={config.audio.format}",
        f"--rate={config.audio.rate}",
        f"--channels={config.audio.channels}",
        f"--period-size={config.packet_frames}",
        f"--buffer-size={config.playback_buffer_frames}",
    ]


def source_allowed(source_ip: str, allowlist: tuple[str, ...]) -> bool:
    networks = tuple(ipaddress.ip_network(value, strict=False) for value in allowlist)
    return _source_allowed_compiled(source_ip, networks)


def _source_allowed_compiled(source_ip: str, networks: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]) -> bool:
    try:
        address = ipaddress.ip_address(source_ip)
    except ValueError:
        return False
    return any(address in network for network in networks)


def _resolve_targets(config: BridgeConfig) -> tuple[tuple[str, int], ...]:
    resolved: list[tuple[str, int]] = []
    for host, port in config.effective_targets():
        try:
            answers = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_DGRAM)
        except socket.gaierror as exc:
            raise BridgeRuntimeError(f"cannot resolve target {host}:{port}: {exc}") from exc
        if not answers:
            raise BridgeRuntimeError(f"target {host}:{port} did not resolve to IPv4")
        resolved.append((answers[0][4][0], port))
    return tuple(resolved)


def _spawn_audio(command: list[str], **pipes: int) -> subprocess.Popen[bytes]:
    try:
        return subprocess.Popen(
            command,
            stdin=pipes.get("stdin"),
            stdout=pipes.get("stdout"),
            stderr=None,
            bufsize=0,
            start_new_session=True,
        )
    except OSError as exc:
        raise BridgeRuntimeError(f"cannot start {command[0]}: {exc}") from exc


def _read_exact_interruptible(stream: BinaryIO, size: int, selector: selectors.BaseSelector,
                              stop_event: threading.Event, process: subprocess.Popen[bytes]) -> bytes | None:
    data = bytearray()
    while len(data) < size and not stop_event.is_set():
        if not selector.select(0.1):
            if process.poll() is not None:
                raise BridgeRuntimeError(f"arecord exited unexpectedly with status {process.returncode}")
            continue
        chunk = os.read(stream.fileno(), size - len(data))
        if not chunk:
            status = process.wait(timeout=1)
            raise BridgeRuntimeError(f"arecord ended unexpectedly with status {status}")
        data.extend(chunk)
    if stop_event.is_set():
        return None
    return bytes(data)


def _write_all(stream: BinaryIO, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = stream.write(view)
        if not written:
            raise BrokenPipeError("aplay input pipe closed")
        view = view[written:]


def _stop_process(process: subprocess.Popen[bytes], *, close_stdin: bool = False) -> None:
    if close_stdin and process.stdin is not None:
        try:
            process.stdin.close()
        except OSError:
            pass
    if process.poll() is None:
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except (OSError, ProcessLookupError):
            try:
                process.terminate()
            except OSError:
                pass
        try:
            process.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (OSError, ProcessLookupError):
                try:
                    process.kill()
                except OSError:
                    pass
            try:
                process.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                pass
    for stream in (process.stdin, process.stdout):
        if stream is not None and not stream.closed:
            try:
                stream.close()
            except OSError:
                pass
