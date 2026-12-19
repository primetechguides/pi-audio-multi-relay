"""JSON configuration model and validation."""

from __future__ import annotations

from dataclasses import dataclass
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import tempfile
from typing import Any

from . import opus
from .delay import validate_delay
from .protocol import HEADER_SIZE, MAX_IPV4_UDP_PAYLOAD_WITHOUT_FRAGMENTATION, MAX_PACKET_MS, PART_BYTES

CONFIG_VERSION = 1
_HOST_RE = re.compile(r"^(?=.{1,253}$)(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)(?:\.(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?))*\.?$")


class ConfigError(ValueError):
    """Configuration is missing, malformed, or unsafe."""


def playback_buffer_min_ms(device: str) -> int:
    # The bcm2835 headphone driver rounds short periods up to 10 ms.
    # Keep a third period in reserve for late writes on this output.
    if re.match(r"^(?:plug)?hw:(?:CARD=)?Headphones(?:,|$)", device):
        return 30
    return 0


@dataclass(frozen=True, slots=True)
class AudioConfig:
    capture_device: str
    playback_device: str
    rate: int
    channels: int
    format: str
    packet_ms: float
    jitter_ms: float
    alsa_buffer_ms: float
    volume_percent: int
    codec: str = "pcm"
    opus_kbps: int = 160

    def device_for_role(self, role: str) -> str:
        """An empty device means the first-boot wizard deferred audio setup."""
        return {"sender": self.capture_device, "receiver": self.playback_device}[role]


@dataclass(frozen=True, slots=True)
class NetworkConfig:
    bind: str
    port: int
    socket_buffer_bytes: int
    audio_interface: str = ""


@dataclass(frozen=True, slots=True)
class ReceiverConfig:
    source_allowlist: tuple[str, ...]
    max_buffer_ms: float
    delay_ms: int = 0
    wired_delay_ms: int = 0


@dataclass(frozen=True, slots=True)
class RuntimeConfig:
    stats_interval: float


@dataclass(frozen=True, slots=True)
class Target:
    host: str
    port: int | None = None


@dataclass(frozen=True, slots=True)
class DiscoveryConfig:
    enabled: bool
    interface: str
    subnet: str
    refresh_seconds: float

@dataclass(frozen=True, slots=True)
class BridgeConfig:
    audio: AudioConfig
    network: NetworkConfig
    receiver: ReceiverConfig
    runtime: RuntimeConfig
    targets: tuple[Target, ...]
    discovery: DiscoveryConfig

    @property
    def sample_width(self) -> int:
        return 2  # S16_LE

    @property
    def frame_bytes(self) -> int:
        return self.audio.channels * self.sample_width

    @property
    def packet_frames(self) -> int:
        return round(self.audio.rate * self.audio.packet_ms / 1000.0)

    @property
    def payload_bytes(self) -> int:
        return self.packet_frames * self.frame_bytes

    @property
    def network_payload_bytes(self) -> int:
        if self.audio.codec == "opus":
            return round(self.audio.opus_kbps * self.audio.packet_ms / 8)
        return self.payload_bytes

    @property
    def datagrams_per_packet(self) -> int:
        return math.ceil(self.network_payload_bytes / PART_BYTES)

    @property
    def datagram_bytes(self) -> int:
        """Size of the largest UDP payload for one audio period."""
        return min(HEADER_SIZE + self.network_payload_bytes, MAX_IPV4_UDP_PAYLOAD_WITHOUT_FRAGMENTATION)

    @property
    def wire_bytes_per_packet(self) -> int:
        return self.network_payload_bytes + HEADER_SIZE * self.datagrams_per_packet

    @property
    def network_bitrate_bps(self) -> int:
        return self.audio.opus_kbps * 1000 if self.audio.codec == "opus" else self.pcm_bitrate_bps

    @property
    def pcm_bitrate_bps(self) -> int:
        return self.audio.rate * self.audio.channels * self.sample_width * 8

    @property
    def jitter_packets(self) -> int:
        return max(1, math.ceil(self.audio.jitter_ms / self.audio.packet_ms))

    @property
    def max_buffer_packets(self) -> int:
        return max(self.jitter_packets + 2, math.ceil(self.receiver.max_buffer_ms / self.audio.packet_ms))

    @property
    def alsa_buffer_frames(self) -> int:
        return self._buffer_frames(self.audio.alsa_buffer_ms)

    @property
    def playback_buffer_frames(self) -> int:
        minimum = playback_buffer_min_ms(self.audio.playback_device)
        return self._buffer_frames(max(minimum, self.audio.alsa_buffer_ms))

    def _buffer_frames(self, milliseconds: float) -> int:
        periods = max(2, math.ceil(milliseconds / self.audio.packet_ms))
        return periods * self.packet_frames

    def effective_targets(self) -> tuple[tuple[str, int], ...]:
        return tuple((target.host, target.port or self.network.port) for target in self.targets)

    def to_dict(self) -> dict[str, Any]:
        return {
            "config_version": CONFIG_VERSION,
            "audio": {
                "capture_device": self.audio.capture_device,
                "playback_device": self.audio.playback_device,
                "rate": self.audio.rate,
                "channels": self.audio.channels,
                "format": self.audio.format,
                "codec": self.audio.codec,
                "opus_kbps": self.audio.opus_kbps,
                "packet_ms": self.audio.packet_ms,
                "jitter_ms": self.audio.jitter_ms,
                "alsa_buffer_ms": self.audio.alsa_buffer_ms,
                "volume_percent": self.audio.volume_percent,
            },
            "network": {
                "bind": self.network.bind,
                "port": self.network.port,
                "socket_buffer_bytes": self.network.socket_buffer_bytes,
                "audio_interface": self.network.audio_interface,
            },
            "receiver": {
                "source_allowlist": list(self.receiver.source_allowlist),
                "max_buffer_ms": self.receiver.max_buffer_ms,
                "delay_ms": self.receiver.delay_ms,
                "wired_delay_ms": self.receiver.wired_delay_ms,
            },
            "runtime": {"stats_interval": self.runtime.stats_interval},
            "discovery": {
                "enabled": self.discovery.enabled,
                "interface": self.discovery.interface,
                "subnet": self.discovery.subnet,
                "refresh_seconds": self.discovery.refresh_seconds,
            },
            "targets": [
                {"host": target.host, **({"port": target.port} if target.port is not None else {})}
                for target in self.targets
            ],
        }

    @classmethod
    def from_dict(cls, raw: Any) -> BridgeConfig:
        try:
            if not isinstance(raw, dict):
                raise ConfigError("configuration root must be an object")
            _keys(raw, {"config_version", "audio", "network", "receiver", "runtime", "targets", "discovery"}, "root",
                  required={"config_version", "audio", "network", "receiver", "runtime", "targets"})
            if raw.get("config_version") != CONFIG_VERSION:
                raise ConfigError(f"config_version must be {CONFIG_VERSION}")

            audio_raw = _object(raw, "audio")
            _keys(audio_raw, {"capture_device", "playback_device", "rate", "channels", "format", "packet_ms", "jitter_ms", "alsa_buffer_ms", "volume_percent", "codec", "opus_kbps"}, "audio",
                  required={"capture_device", "playback_device", "rate", "channels", "format", "packet_ms", "jitter_ms", "alsa_buffer_ms"})
            audio = AudioConfig(
                _string(audio_raw, "capture_device"),
                _string(audio_raw, "playback_device"),
                _integer(audio_raw, "rate"),
                _integer(audio_raw, "channels"),
                _string(audio_raw, "format"),
                _number(audio_raw, "packet_ms"),
                _number(audio_raw, "jitter_ms"),
                _number(audio_raw, "alsa_buffer_ms"),
                _integer(audio_raw, "volume_percent") if "volume_percent" in audio_raw else 100,
                _string(audio_raw, "codec") if "codec" in audio_raw else "pcm",
                _integer(audio_raw, "opus_kbps") if "opus_kbps" in audio_raw else 160,
            )

            network_raw = _object(raw, "network")
            _keys(network_raw, {"bind", "port", "socket_buffer_bytes", "audio_interface"}, "network",
                  required={"bind", "port", "socket_buffer_bytes"})
            network = NetworkConfig(
                _string(network_raw, "bind"),
                _integer(network_raw, "port"),
                _integer(network_raw, "socket_buffer_bytes"),
                _string(network_raw, "audio_interface") if "audio_interface" in network_raw else "",
            )

            receiver_raw = _object(raw, "receiver")
            _keys(receiver_raw, {"source_allowlist", "max_buffer_ms", "delay_ms", "wired_delay_ms"},
                  "receiver", required={"source_allowlist", "max_buffer_ms"})
            allow_raw = receiver_raw.get("source_allowlist")
            if not isinstance(allow_raw, list) or not all(isinstance(item, str) for item in allow_raw):
                raise ConfigError("receiver.source_allowlist must be a list of IPv4 CIDRs")
            receiver = ReceiverConfig(
                tuple(allow_raw), _number(receiver_raw, "max_buffer_ms"),
                receiver_raw.get("delay_ms", 0), receiver_raw.get("wired_delay_ms", 0),
            )

            runtime_raw = _object(raw, "runtime")
            _keys(runtime_raw, {"stats_interval"}, "runtime")
            runtime = RuntimeConfig(_number(runtime_raw, "stats_interval"))

            discovery_raw = raw.get("discovery", {
                "enabled": False, "interface": "eth0",
                "subnet": "192.168.1.0/24", "refresh_seconds": 5.0,
            })
            if not isinstance(discovery_raw, dict):
                raise ConfigError("discovery must be an object")
            _keys(discovery_raw, {"enabled", "interface", "subnet", "refresh_seconds"}, "discovery")
            enabled = discovery_raw.get("enabled")
            if not isinstance(enabled, bool):
                raise ConfigError("discovery.enabled must be a boolean")
            discovery = DiscoveryConfig(
                enabled, _string(discovery_raw, "interface"),
                _string(discovery_raw, "subnet"), _number(discovery_raw, "refresh_seconds"),
            )

            target_raw = raw.get("targets")
            if not isinstance(target_raw, list):
                raise ConfigError("targets must be a list")
            targets: list[Target] = []
            for index, item in enumerate(target_raw):
                if not isinstance(item, dict):
                    raise ConfigError(f"targets[{index}] must be an object")
                _keys(item, {"host", "port"}, f"targets[{index}]", required={"host"})
                host = _string(item, "host")
                port = None if "port" not in item else _integer(item, "port")
                targets.append(Target(host, port))

            config = cls(audio, network, receiver, runtime, tuple(targets), discovery)
            config.validate()
            return config
        except ConfigError:
            raise
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise ConfigError(str(exc)) from exc

    def validate(self) -> None:
        audio = self.audio
        if audio.format != "S16_LE":
            raise ConfigError("audio.format must be S16_LE (the local PCM format)")
        if audio.codec not in ("pcm", "opus"):
            raise ConfigError("audio.codec must be pcm or opus")
        if audio.opus_kbps not in opus.BITRATES or (audio.channels == 1 and audio.opus_kbps > opus.MONO_LIMIT):
            raise ConfigError("Use 32–320 kbps for Opus in 16 kbps steps (mono maximum 256 kbps)")
        if audio.codec == "opus":
            if audio.rate != opus.RATE or audio.channels not in (1, 2):
                raise ConfigError("Opus requires 48 kHz mono or stereo PCM")
            if audio.packet_ms not in opus.PERIODS:
                raise ConfigError("Opus packets must be 2.5, 5, 10 or 20 ms")
        if not 0 <= audio.volume_percent <= 400:
            raise ConfigError("audio.volume_percent must be between 0 and 400")
        if not 8000 <= audio.rate <= 192000:
            raise ConfigError("audio.rate must be between 8000 and 192000 Hz")
        if not 1 <= audio.channels <= 8:
            raise ConfigError("audio.channels must be between 1 and 8")
        if not 0.5 <= audio.packet_ms <= MAX_PACKET_MS:
            raise ConfigError(f"audio.packet_ms must be between 0.5 and {MAX_PACKET_MS} ms")
        exact_frames = audio.rate * audio.packet_ms / 1000.0
        if not math.isclose(exact_frames, round(exact_frames), abs_tol=1e-9):
            raise ConfigError("audio.packet_ms must produce a whole number of frames")
        if self.packet_frames > 0xFFFF:
            raise ConfigError("audio packet has too many frames")
        # packet_ms is the sender's setting. Receiver preferences must remain
        # valid for any stream. The properties above enforce the actual packet
        # counts (one for prefill, two for ALSA, prefill plus two for the cap).
        if not 0.5 <= audio.jitter_ms <= 500:
            raise ConfigError("audio.jitter_ms must be between 0.5 and 500")
        if not 1 <= audio.alsa_buffer_ms <= 500:
            raise ConfigError("audio.alsa_buffer_ms must be between 1 and 500")
        if not audio.jitter_ms + 1 <= self.receiver.max_buffer_ms <= 2000:
            raise ConfigError("receiver.max_buffer_ms must be at least jitter_ms plus 1 ms and no more than 2000")
        for field_name, value in (("capture_device", audio.capture_device), ("playback_device", audio.playback_device)):
            if value and (not value.strip() or "\x00" in value):
                raise ConfigError(f"audio.{field_name} must be a device name or empty for deferred setup")

        try:
            bind_ip = ipaddress.ip_address(self.network.bind)
        except ValueError as exc:
            raise ConfigError("network.bind must be an IPv4 address") from exc
        if bind_ip.version != 4:
            raise ConfigError("network.bind must be an IPv4 address")
        _validate_port(self.network.port, "network.port")
        if not 65536 <= self.network.socket_buffer_bytes <= 16 * 1024 * 1024:
            raise ConfigError("network.socket_buffer_bytes must be between 65536 and 16777216")
        if self.network.audio_interface and not re.fullmatch(r"[A-Za-z0-9_.-]{1,15}", self.network.audio_interface):
            raise ConfigError("network.audio_interface must be a valid interface name or empty for automatic selection")

        try:
            validate_delay(self.receiver.delay_ms)
            validate_delay(self.receiver.wired_delay_ms)
        except ValueError as exc:
            raise ConfigError(str(exc)) from exc
        if not self.receiver.source_allowlist:
            raise ConfigError("receiver.source_allowlist must not be empty; use 0.0.0.0/0 explicitly to allow any IPv4 source")
        for value in self.receiver.source_allowlist:
            try:
                network = ipaddress.ip_network(value, strict=False)
            except ValueError as exc:
                raise ConfigError(f"invalid receiver.source_allowlist entry: {value}") from exc
            if network.version != 4:
                raise ConfigError("receiver.source_allowlist supports IPv4 only")

        if not 0.2 <= self.runtime.stats_interval <= 3600:
            raise ConfigError("runtime.stats_interval must be between 0.2 and 3600 seconds")
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,15}", self.discovery.interface):
            raise ConfigError("discovery.interface must be a valid interface name")
        try:
            discovery_net = ipaddress.ip_network(self.discovery.subnet, strict=False)
        except ValueError as exc:
            raise ConfigError("discovery.subnet must be an IPv4 CIDR") from exc
        if discovery_net.version != 4 or discovery_net.prefixlen < 8:
            raise ConfigError("discovery.subnet must be an IPv4 CIDR narrower than /8")
        if not 1 <= self.discovery.refresh_seconds <= 60:
            raise ConfigError("discovery.refresh_seconds must be between 1 and 60")

        seen: set[tuple[str, int]] = set()
        for index, target in enumerate(self.targets):
            if not _valid_host(target.host):
                raise ConfigError(f"targets[{index}].host is not a valid IPv4 address or DNS hostname")
            port = target.port or self.network.port
            _validate_port(port, f"targets[{index}].port")
            key = (target.host.rstrip(".").lower(), port)
            if key in seen:
                raise ConfigError(f"duplicate target {target.host}:{port}")
            seen.add(key)


def default_config() -> BridgeConfig:
    return BridgeConfig.from_dict({
        "config_version": CONFIG_VERSION,
        "audio": {
            "capture_device": "hw:CARD=ReceiverSolid,DEV=0",
            "playback_device": "hw:CARD=Audio,DEV=0",
            "rate": 48000,
            "channels": 2,
            "format": "S16_LE",
            "packet_ms": 5.0,
            "jitter_ms": 50.0,
            "alsa_buffer_ms": 15.0,
            "volume_percent": 100,
        },
        "network": {"bind": "0.0.0.0", "port": 5004, "socket_buffer_bytes": 262144},
        "receiver": {"source_allowlist": ["0.0.0.0/0"], "max_buffer_ms": 100.0},
        "runtime": {"stats_interval": 5.0},
        "discovery": {
            "enabled": True,
            "interface": "eth0",
            "subnet": "192.168.1.0/24",
            "refresh_seconds": 5.0,
        },
        "targets": [],
    })


def load_config(path: str | os.PathLike[str]) -> BridgeConfig:
    config_path = Path(path)
    try:
        with config_path.open("r", encoding="utf-8") as handle:
            raw = json.load(handle)
    except FileNotFoundError as exc:
        raise ConfigError(f"configuration file not found: {config_path}") from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"cannot read configuration {config_path}: {exc}") from exc
    return BridgeConfig.from_dict(raw)


def save_config(config: BridgeConfig, path: str | os.PathLike[str]) -> None:
    config.validate()
    config_path = Path(path)
    config_path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(config.to_dict(), indent=2) + "\n"
    temp_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=config_path.parent, prefix=f".{config_path.name}.", delete=False) as handle:
            temp_name = handle.name
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_name, 0o644)
        os.replace(temp_name, config_path)
    except OSError as exc:
        if temp_name:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
        raise ConfigError(f"cannot save configuration {config_path}: {exc}") from exc


def _object(raw: dict[str, Any], name: str) -> dict[str, Any]:
    value = raw.get(name)
    if not isinstance(value, dict):
        raise ConfigError(f"{name} must be an object")
    return value


def _keys(raw: dict[str, Any], allowed: set[str], context: str, *, required: set[str] | None = None) -> None:
    unknown = set(raw) - allowed
    missing = (allowed if required is None else required) - set(raw)
    if unknown:
        raise ConfigError(f"unknown {context} setting(s): {', '.join(sorted(unknown))}")
    if missing:
        raise ConfigError(f"missing {context} setting(s): {', '.join(sorted(missing))}")


def _string(raw: dict[str, Any], name: str) -> str:
    value = raw.get(name)
    if not isinstance(value, str):
        raise ConfigError(f"{name} must be a string")
    return value


def _integer(raw: dict[str, Any], name: str) -> int:
    value = raw.get(name)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{name} must be an integer")
    return value


def _number(raw: dict[str, Any], name: str) -> float:
    value = raw.get(name)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ConfigError(f"{name} must be a finite number")
    return float(value)


def _validate_port(port: int, name: str) -> None:
    if not 1 <= port <= 65535:
        raise ConfigError(f"{name} must be between 1 and 65535")


def _valid_host(host: str) -> bool:
    if not host or host != host.strip() or "\x00" in host:
        return False
    try:
        return ipaddress.ip_address(host).version == 4
    except ValueError:
        return bool(_HOST_RE.fullmatch(host))
