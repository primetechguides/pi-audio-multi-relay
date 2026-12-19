"""Command-line entry point and interactive configuration menu."""

from __future__ import annotations

import argparse
import contextlib
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import threading
from typing import Any, Callable, Sequence

from . import __version__, opus
from .config import BridgeConfig, ConfigError, default_config, load_config, save_config
from .discovery import browse_receivers, current_working_group
from .runtime import BridgeRuntimeError, LEVEL_PATH, SENDER_PATH, Receiver, Sender

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent.parent / "config.json"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pi-audio-multi-relay",
        description="Low-latency PCM or Opus over UDP using ALSA tools.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "--config",
        default=os.environ.get("PAMR_CONFIG", str(DEFAULT_CONFIG_PATH)),
        help="JSON configuration path (default: %(default)s)",
    )
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("menu", help="open the interactive configuration menu")
    init = commands.add_parser("init", help="write a hardware-native example configuration")
    init.add_argument("--force", action="store_true", help="replace an existing file")
    commands.add_parser("show", help="validate and display the effective configuration")
    commands.add_parser("discover", help="list live pamr-receiver-* endpoints on the wired LAN")
    check = commands.add_parser("check", help="validate configuration and prerequisites without opening audio devices")
    check.add_argument("--mode", choices=("config", "send", "receive", "all"), default="all")
    check.add_argument("--arecord", default="arecord")
    check.add_argument("--aplay", default="aplay")
    devices = commands.add_parser("devices", help="list ALSA capture and playback hardware")
    devices.add_argument("--arecord", default="arecord")
    devices.add_argument("--aplay", default="aplay")
    send = commands.add_parser("send", help="capture PCM and fan it out to all targets")
    send.add_argument("--duration", type=_positive_float, help="stop after this many seconds")
    send.add_argument("--quiet", action="store_true", help="suppress periodic health lines")
    send.add_argument("--arecord", default="arecord", help=argparse.SUPPRESS)
    receive = commands.add_parser("receive", help="receive, reorder, conceal losses, and play PCM")
    receive.add_argument("--duration", type=_positive_float, help="stop after this many seconds")
    receive.add_argument("--quiet", action="store_true", help="suppress periodic health lines")
    receive.add_argument("--aplay", default="aplay", help=argparse.SUPPRESS)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    command = args.command or "menu"
    path = Path(args.config).expanduser()
    try:
        if command == "init":
            if path.exists() and not args.force:
                raise ConfigError(f"configuration already exists: {path} (use --force to replace it)")
            save_config(default_config(), path)
            print(f"Created {path}")
            return 0
        if command == "menu":
            return interactive_menu(path)
        if command == "devices":
            return list_devices(args.arecord, args.aplay)
        config = load_config(path)
        if command == "show":
            print(config_summary(config))
            return 0
        if command == "discover":
            try:
                found = browse_receivers(
                    config.discovery.interface, config.discovery.subnet, current_working_group()
                )
            except RuntimeError as exc:
                raise BridgeRuntimeError(str(exc)) from exc
            for host, port in found:
                print(f"{host}:{port}")
            if not found:
                print("No pamr-receiver-* services found on the configured interface/subnet.")
            return 0
        if command == "check":
            return check_config(config, args.mode, args.arecord, args.aplay)
        if command == "send":
            return _run_component(
                Sender(config, arecord_executable=args.arecord, quiet=args.quiet,
                       volume_config_path=path, level_path=LEVEL_PATH), args.duration
            )
        if command == "receive":
            return _run_component(
                Receiver(config, aplay_executable=args.aplay, quiet=args.quiet,
                         volume_config_path=path, level_path=LEVEL_PATH,
                         sender_path=SENDER_PATH), args.duration
            )
        parser.error(f"unknown command {command}")
    except (ConfigError, BridgeRuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 2


def config_summary(config: BridgeConfig) -> str:
    targets = config.effective_targets()
    target_lines = "\n".join(f"    {index}. {host}:{port}" for index, (host, port) in enumerate(targets, 1))
    if not target_lines:
        target_lines = "    (none; auto-discovery will supply targets)" if config.discovery.enabled else "    (none; sender will not start)"
    allow_lines = ", ".join(config.receiver.source_allowlist)
    discovery_line = (
        f"  Auto-discovery: {'on' if config.discovery.enabled else 'off'}; "
        f"pamr-receiver-* on {config.discovery.interface}, {config.discovery.subnet}, "
        f"refresh {config.discovery.refresh_seconds:g} s\n"
    )
    total_kbps = config.network_bitrate_bps * len(targets) // 1000
    mode = "Opus CBR" if config.audio.codec == "opus" else "fixed raw PCM; not a codec setting"
    return (
        "Audio\n"
        f"  Capture:  {config.audio.capture_device or '(not selected)'}\n"
        f"  Playback: {config.audio.playback_device or '(not selected)'}\n"
        f"  Format:   {config.audio.rate} Hz, {config.audio.channels} channel(s), {config.audio.format}\n"
        f"  Volume:   {config.audio.volume_percent}% local software gain\n"
        f"  Sender bitrate: {config.network_bitrate_bps // 1000} kbps per receiver ({mode})\n"
        f"  Sender packet (automatic on receiver): {config.audio.packet_ms:g} ms, {config.packet_frames} frames, "
        f"{config.payload_bytes} PCM bytes, {config.wire_bytes_per_packet} bytes across "
        f"{config.datagrams_per_packet} UDP datagram(s)\n"
        f"  Buffers:  {config.audio.jitter_ms:g} ms jitter prefill, "
        f"{config.receiver.max_buffer_ms:g} ms hard bound, {config.audio.alsa_buffer_ms:g} ms ALSA request\n"
        "Network\n"
        f"  Listen:   {config.network.bind}:{config.network.port}\n"
        f"  Allowed sources: {allow_lines}\n"
        + discovery_line
        + f"  Static targets ({len(targets)}; {total_kbps} kbps aggregate audio payload):\n{target_lines}\n"
        f"  Health interval: {config.runtime.stats_interval:g} s\n"
        "Security: UDP audio is unencrypted and unauthenticated; use only on a trusted LAN/VLAN."
    )


def check_config(config: BridgeConfig, mode: str, arecord: str = "arecord", aplay: str = "aplay") -> int:
    config.validate()
    print("Configuration: OK")
    timing = ("packet period detected from incoming audio" if mode == "receive" else
              f"sender packet: {config.datagrams_per_packet} UDP datagram(s), "
              f"{config.wire_bytes_per_packet} bytes every {config.audio.packet_ms:g} ms")
    print("Receiver detects codec and bitrate automatically" if mode == "receive" else
          f"{config.audio.codec.upper()}: {config.network_bitrate_bps // 1000} kbps per receiver")
    print(timing)
    errors: list[str] = []
    if mode in ("send", "all") and config.audio.codec == "opus" and not opus.available():
        errors.append("Opus requires libopus0")
    if mode in ("send", "all"):
        if not config.audio.capture_device:
            errors.append("choose a capture device in Audio → Device routing")
        if not config.targets and not config.discovery.enabled:
            errors.append("sender has no static targets and discovery is disabled")
        if _which(arecord) is None:
            errors.append(f"arecord executable not found: {arecord}")
        if config.discovery.enabled and _which("avahi-browse") is None:
            errors.append("avahi-browse executable not found (install avahi-utils on the sender)")
        for host, port in config.effective_targets():
            try:
                socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_DGRAM)
            except socket.gaierror as exc:
                errors.append(f"target does not resolve: {host}:{port}: {exc}")
    if mode in ("receive", "all"):
        if not config.audio.playback_device:
            errors.append("choose a playback device in Audio → Device routing")
        if _which(aplay) is None:
            errors.append(f"aplay executable not found: {aplay}")
    if errors:
        for error in errors:
            print(f"FAIL: {error}")
        return 1
    if mode != "config":
        print(f"Prerequisites ({mode}): OK (audio devices were not opened)")
    return 0


def list_devices(arecord: str = "arecord", aplay: str = "aplay") -> int:
    failed = False
    for label, executable in (("Capture devices", arecord), ("Playback devices", aplay)):
        print(f"\n== {label} ==")
        resolved = _which(executable)
        if resolved is None:
            print(f"Not found: {executable}")
            failed = True
            continue
        try:
            result = subprocess.run(
                [resolved, "--list-devices"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            print(f"Cannot list devices: {exc}")
            failed = True
            continue
        print(result.stdout.rstrip() or "(no devices reported)")
        if result.returncode != 0:
            failed = True
    return 1 if failed else 0


def interactive_menu(path: Path) -> int:
    if path.exists():
        config = load_config(path)
        print(f"Loaded {path}")
    else:
        config = default_config()
        save_config(config, path)
        print(f"Created hardware-native defaults at {path}")
    dirty = False
    while True:
        print(
            "\nPi Audio Multi Relay\n"
            "  1) Show effective configuration and network bitrate\n"
            "  2) Edit audio devices/timing\n"
            "  3) Edit network/buffer settings\n"
            "  4) Add/remove fixed targets\n"
            "  5) Edit receiver source allowlist\n"
            "  6) List ALSA devices\n"
            "  7) Validate/check prerequisites\n"
            "  8) Save configuration\n"
            "  9) Run sender\n"
            " 10) Run receiver\n"
            " 11) Edit automatic receiver discovery\n"
            " 12) Scan for receivers now\n"
            "  q) Quit"
        )
        try:
            choice = input("Choice: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        try:
            if choice == "1":
                print("\n" + config_summary(config))
            elif choice == "2":
                config = _edit_audio(config)
                dirty = True
            elif choice == "3":
                config = _edit_network(config)
                dirty = True
            elif choice == "4":
                changed = _edit_targets(config)
                if changed != config:
                    config, dirty = changed, True
            elif choice == "5":
                changed = _edit_allowlist(config)
                if changed != config:
                    config, dirty = changed, True
            elif choice == "6":
                list_devices()
            elif choice == "7":
                check_config(config, "all")
            elif choice == "8":
                save_config(config, path)
                dirty = False
                print(f"Saved {path}")
            elif choice in ("9", "10"):
                if dirty:
                    save_config(config, path)
                    dirty = False
                    print(f"Saved {path}")
                component = Sender(config) if choice == "9" else Receiver(config)
                print("Press Ctrl-C to stop.")
                _run_component(component, None)
            elif choice == "11":
                config = _edit_discovery(config)
                dirty = True
            elif choice == "12":
                try:
                    found = browse_receivers(
                        config.discovery.interface, config.discovery.subnet, current_working_group()
                    )
                except RuntimeError as exc:
                    print(f"Discovery failed: {exc}")
                else:
                    for host, port in found:
                        print(f"  {host}:{port}")
                    if not found:
                        print("No matching pamr-receiver-* services found.")
            elif choice == "q":
                if dirty and _yes_no("Save changes before quitting?", True):
                    save_config(config, path)
                    print(f"Saved {path}")
                return 0
            else:
                print("Enter a menu number or q.")
        except (ConfigError, BridgeRuntimeError, ValueError) as exc:
            print(f"Not changed: {exc}")


def _edit_audio(config: BridgeConfig) -> BridgeConfig:
    raw = config.to_dict()
    audio = raw["audio"]
    print("Blank keeps the current value. Receivers detect the network codec automatically.")
    audio["capture_device"] = _prompt("Capture device", audio["capture_device"], str)
    audio["playback_device"] = _prompt("Playback device", audio["playback_device"], str)
    audio["rate"] = _prompt("Sample rate (Hz)", audio["rate"], int)
    audio["channels"] = _prompt("Channels", audio["channels"], int)
    audio["codec"] = _prompt("Sender codec (pcm or opus)", audio["codec"], str).lower()
    if audio["codec"] == "opus":
        audio["opus_kbps"] = _prompt("Opus kbps (32–320 in steps of 16, mono up to 256)", audio["opus_kbps"], int)
        print("Use 48 kHz, one or two channels and 2.5, 5, 10 or 20 ms packets.")
    else:
        print("PCM supports 0.5–30 ms. Update receivers before using multi-datagram periods.")
    audio["packet_ms"] = _prompt("Sender packet period (ms, detected automatically on receive)", audio["packet_ms"], float)
    audio["jitter_ms"] = _prompt("Receiver jitter prefill (ms)", audio["jitter_ms"], float)
    audio["alsa_buffer_ms"] = _prompt("Requested ALSA buffer (ms)", audio["alsa_buffer_ms"], float)
    updated = BridgeConfig.from_dict(raw)
    print(f"Network bitrate: {updated.network_bitrate_bps // 1000} kbps per receiver")
    return updated


def _edit_network(config: BridgeConfig) -> BridgeConfig:
    raw = config.to_dict()
    network = raw["network"]
    receiver = raw["receiver"]
    runtime = raw["runtime"]
    network["bind"] = _prompt("Receiver bind IPv4", network["bind"], str)
    network["port"] = _prompt("Default UDP port", network["port"], int)
    network["socket_buffer_bytes"] = _prompt("Kernel socket buffer bytes", network["socket_buffer_bytes"], int)
    receiver["max_buffer_ms"] = _prompt("Hard jitter-buffer bound (ms)", receiver["max_buffer_ms"], float)
    runtime["stats_interval"] = _prompt("Health stats interval (s)", runtime["stats_interval"], float)
    return BridgeConfig.from_dict(raw)


def _edit_discovery(config: BridgeConfig) -> BridgeConfig:
    raw = config.to_dict()
    settings = raw["discovery"]
    print("Auto-discover pamr-receiver-* services advertised on the trusted wired LAN.")
    settings["enabled"] = _yes_no("Enable automatic receiver discovery?", settings["enabled"])
    settings["interface"] = _prompt("Wired interface", settings["interface"], str)
    settings["subnet"] = _prompt("Allowed receiver IPv4 CIDR", settings["subnet"], str)
    settings["refresh_seconds"] = _prompt("Discovery interval (s)", settings["refresh_seconds"], float)
    return BridgeConfig.from_dict(raw)


def _edit_targets(config: BridgeConfig) -> BridgeConfig:
    raw = config.to_dict()
    while True:
        print("\nTargets (blank port uses the default):")
        for index, target in enumerate(raw["targets"], 1):
            print(f"  {index}) {target['host']}:{target.get('port', raw['network']['port'])}")
        command = input("[a]dd, [r]emove, [b]ack: ").strip().lower()
        if command == "a":
            host = input("Host/IP: ").strip()
            port_text = input(f"Port [{raw['network']['port']}]: ").strip()
            item: dict[str, Any] = {"host": host}
            if port_text:
                item["port"] = int(port_text)
            candidate = {**raw, "targets": [*raw["targets"], item]}
            config = BridgeConfig.from_dict(candidate)
            raw = config.to_dict()
        elif command == "r":
            index = int(input("Target number: ")) - 1
            if not 0 <= index < len(raw["targets"]):
                raise ValueError("target number is out of range")
            candidate_targets = list(raw["targets"])
            del candidate_targets[index]
            config = BridgeConfig.from_dict({**raw, "targets": candidate_targets})
            raw = config.to_dict()
        elif command == "b":
            return BridgeConfig.from_dict(raw)
        else:
            print("Enter a, r, or b.")


def _edit_allowlist(config: BridgeConfig) -> BridgeConfig:
    raw = config.to_dict()
    while True:
        entries = raw["receiver"]["source_allowlist"]
        print("\nAllowed IPv4 sources/CIDRs (0.0.0.0/0 explicitly allows anyone):")
        for index, value in enumerate(entries, 1):
            print(f"  {index}) {value}")
        command = input("[a]dd, [r]emove, [b]ack: ").strip().lower()
        if command == "a":
            value = input("IPv4 address or CIDR: ").strip()
            candidate = config.to_dict()
            candidate["receiver"]["source_allowlist"] = [*entries, value]
            config = BridgeConfig.from_dict(candidate)
            raw = config.to_dict()
        elif command == "r":
            index = int(input("Entry number: ")) - 1
            if not 0 <= index < len(entries):
                raise ValueError("allowlist number is out of range")
            candidate = config.to_dict()
            new_entries = list(entries)
            del new_entries[index]
            candidate["receiver"]["source_allowlist"] = new_entries
            config = BridgeConfig.from_dict(candidate)
            raw = config.to_dict()
        elif command == "b":
            return BridgeConfig.from_dict(raw)
        else:
            print("Enter a, r, or b.")


def _run_component(component: Sender | Receiver, duration: float | None) -> int:
    stop_event = threading.Event()
    timer: threading.Timer | None = None
    if duration is not None:
        timer = threading.Timer(duration, stop_event.set)
        timer.daemon = True
        timer.start()
    try:
        with _SignalStop(stop_event):
            component.run(stop_event)
    finally:
        if timer is not None:
            timer.cancel()
    return 0


class _SignalStop(contextlib.AbstractContextManager["_SignalStop"]):
    def __init__(self, event: threading.Event) -> None:
        self.event = event
        self.previous: dict[int, Any] = {}

    def __enter__(self) -> _SignalStop:
        if threading.current_thread() is threading.main_thread():
            for signum in (signal.SIGINT, signal.SIGTERM):
                self.previous[signum] = signal.getsignal(signum)
                signal.signal(signum, self._handle)
        return self

    def _handle(self, _signum: int, _frame: Any) -> None:
        self.event.set()

    def __exit__(self, *exc: Any) -> None:
        for signum, handler in self.previous.items():
            signal.signal(signum, handler)


def _prompt(label: str, current: Any, convert: Callable[[str], Any]) -> Any:
    value = input(f"{label} [{current}]: ").strip()
    return current if not value else convert(value)


def _yes_no(label: str, default: bool) -> bool:
    suffix = "Y/n" if default else "y/N"
    value = input(f"{label} [{suffix}] ").strip().lower()
    if not value:
        return default
    return value in ("y", "yes")


def _which(executable: str) -> str | None:
    return shutil.which(executable)


def _positive_float(value: str) -> float:
    parsed = float(value)
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be positive")
    return parsed
