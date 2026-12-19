#!/usr/bin/env python3
"""Idempotent same-host installer for Pi Audio Multi Relay."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tempfile
from typing import Any, Sequence, TextIO

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from pibridge.config import BridgeConfig, ConfigError, default_config  # noqa: E402
from pibridge.discovery import GROUP_RE, group_from_hostname, service_type_for_group  # noqa: E402
from pibridge.runtime import build_aplay_command, build_arecord_command  # noqa: E402


APP_NAME = "pi-audio-multi-relay"
APP_DIR = Path("/opt/pi-audio-multi-relay")
CONFIG_PATH = Path("/etc/pamr/config.json")
WIFI_POLICY = Path("/etc/NetworkManager/conf.d/90-pamr-wifi.conf")
BACKUP_BASE = Path("/var/backups/pi-audio-multi-relay")
AVAHI_PATH = Path("/etc/avahi/services/pamr-audio.service")
CLOUD_INIT_PATH = Path("/etc/cloud/cloud.cfg.d/99-pamr-hostname.cfg")
WEBUI_USER = "pamr-web"
BLUETOOTH_UNIT = "pi-audio-multi-relay-bluetooth.service"
WEBUI_UNIT = "pi-audio-multi-relay-webui.service"
WEBUI_ROLE_PATH = Path("/etc/pamr/webui-role")
WEBUI_SUDOERS_PATH = Path("/etc/sudoers.d/pamr-webui")
WEBUI_HELPER_PATH = Path("/usr/local/libexec/pamr-web-control")
PACKAGES = (
    "alsa-utils", "libopus0", "liblc3-1", "avahi-daemon", "avahi-utils", "sudo", "iproute2", "bluez",
    "bluez-alsa-utils", "libasound2-plugin-bluez", "python3-dbus", "python3-gi",
    "rfkill", "iw", "python3-pampy",
)
ROLE_UNITS = {
    "sender": "pi-audio-multi-relay-sender.service",
    "receiver": "pi-audio-multi-relay-receiver.service",
}
LEGACY_UNITS = {
    "sender": "pi-audio-bridge-send.service",
    "receiver": "pi-audio-bridge-receive.service",
}
RECEIVER_ID_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,47}[a-z0-9])?\Z")
INTERFACE_RE = re.compile(r"[A-Za-z0-9_.-]{1,15}\Z")


class InstallError(RuntimeError):
    """Installation cannot safely continue."""


@dataclass(frozen=True, slots=True)
class InstallOptions:
    role: str
    group: str = "a"
    receiver_id: str = "0001"
    capture_device: str = "hw:CARD=ReceiverSolid,DEV=0"
    playback_device: str = "hw:CARD=Audio,DEV=0"
    bind_address: str = "0.0.0.0"
    source_allowlist: tuple[str, ...] = ("0.0.0.0/0",)
    discovery_subnet: str = "192.168.1.0/24"
    interface: str = "eth0"
    port: int = 5004
    dry_run: bool = False
    audio_interface: str = ""

    @property
    def hostname(self) -> str:
        return (
            f"pamr-sender-{self.group}"
            if self.role == "sender"
            else f"pamr-receiver-{self.group}-{self.receiver_id}"
        )


class SubprocessRunner:
    def run(self, argv: Sequence[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
        try:
            result = subprocess.run(
                list(argv),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=False,
                env={**os.environ, "DEBIAN_FRONTEND": "noninteractive"},
            )
        except OSError as exc:
            raise InstallError(f"cannot run {argv[0]}: {exc}") from exc
        if check and result.returncode != 0:
            detail = result.stderr.strip() or result.stdout.strip() or "no diagnostic output"
            raise InstallError(
                f"command failed ({result.returncode}): {' '.join(argv)}: {detail}"
            )
        return result


_VIRTUAL_INTERFACE_PREFIXES = (
    "docker", "br-", "veth", "virbr", "tun", "tap", "wg", "tailscale", "zt", "podman", "cni", "flannel",
)


def detect_active_network(
    interface: str | None = None,
    *,
    runner: Any | None = None,
    sysfs_net: Path = Path("/sys/class/net"),
) -> tuple[str, str]:
    """Select an active IPv4 interface, preferring Ethernet over Wi-Fi."""
    if interface is not None and not INTERFACE_RE.fullmatch(interface):
        raise InstallError("interface must be a valid Linux interface name")
    command_runner = runner or SubprocessRunner()
    try:
        result = command_runner.run(("ip", "-j", "-4", "addr", "show", "up"))
        entries = json.loads(result.stdout)
    except InstallError as exc:
        raise InstallError(f"cannot detect active IPv4 interfaces: {exc}") from exc
    except (TypeError, json.JSONDecodeError) as exc:
        raise InstallError(f"cannot parse active IPv4 interface list: {exc}") from exc
    if not isinstance(entries, list):
        raise InstallError("cannot parse active IPv4 interface list: expected a JSON array")

    candidates: list[tuple[bool, int, str, str]] = []
    for order, item in enumerate(entries):
        if not isinstance(item, dict):
            continue
        name = item.get("ifname")
        if not isinstance(name, str) or not INTERFACE_RE.fullmatch(name):
            continue
        if name == "lo" or (interface is None and name.startswith(_VIRTUAL_INTERFACE_PREFIXES)):
            continue
        if interface is not None and name != interface:
            continue
        flags = item.get("flags", [])
        flags = set(flags) if isinstance(flags, list) else set()
        operstate = str(item.get("operstate", "")).upper()
        if "UP" not in flags or not ("LOWER_UP" in flags or operstate == "UP"):
            continue
        addr_info = item.get("addr_info", [])
        if not isinstance(addr_info, list):
            continue
        for address in addr_info:
            if not isinstance(address, dict) or address.get("family") != "inet":
                continue
            local = address.get("local")
            prefix = address.get("prefixlen")
            if not isinstance(local, str) or isinstance(prefix, bool) or not isinstance(prefix, int):
                continue
            try:
                host = ipaddress.ip_interface(f"{local}/{prefix}")
            except ValueError:
                continue
            if not isinstance(host, ipaddress.IPv4Interface):
                continue
            if (host.ip.is_loopback or host.ip.is_link_local or host.ip.is_unspecified
                    or host.ip.is_multicast or host.network.prefixlen < 8):
                continue
            wireless = (sysfs_net / name / "wireless").exists() or name.startswith(("wl", "wlan"))
            candidates.append((wireless, order, name, str(host.network)))
            break

    if not candidates:
        if interface is None:
            raise InstallError(
                "no active IPv4 Ethernet or Wi-Fi interface found; connect one or specify --interface and --subnet"
            )
        raise InstallError(
            f"interface {interface!r} has no active usable IPv4 address; connect it or specify --subnet"
        )
    wireless, _order, name, subnet = min(candidates, key=lambda candidate: (candidate[0], candidate[1]))
    return name, subnet


def validate_options(options: InstallOptions, *, image_setup: bool = False) -> None:
    if options.role not in ROLE_UNITS:
        raise InstallError("role must be sender or receiver")
    if not isinstance(options.group, str) or not GROUP_RE.fullmatch(options.group):
        raise InstallError("working group must be one lowercase letter")
    if not RECEIVER_ID_RE.fullmatch(options.receiver_id):
        raise InstallError("receiver id must be a lowercase DNS label fragment (letters, digits, hyphens)")
    if len(options.hostname) > 63:
        raise InstallError("generated hostname is longer than 63 characters")
    for role, label, value in (
        ("sender", "capture device", options.capture_device),
        ("receiver", "playback device", options.playback_device),
    ):
        if image_setup and role == options.role and value == "":
            continue
        if not value.strip() or value != value.strip() or "\x00" in value or "\n" in value:
            raise InstallError(f"{label} must be a non-empty single-line ALSA PCM name")
    try:
        bind = ipaddress.ip_address(options.bind_address)
    except ValueError as exc:
        raise InstallError("bind address must be an IPv4 address") from exc
    if bind.version != 4:
        raise InstallError("bind address must be an IPv4 address")
    try:
        subnet = ipaddress.ip_network(options.discovery_subnet, strict=False)
    except ValueError as exc:
        raise InstallError("discovery subnet must be an IPv4 CIDR") from exc
    if subnet.version != 4 or subnet.prefixlen < 8:
        raise InstallError("discovery subnet must be IPv4 and narrower than /8")
    if not options.source_allowlist:
        raise InstallError("at least one source address/CIDR is required")
    for value in options.source_allowlist:
        try:
            source = ipaddress.ip_network(value, strict=False)
        except ValueError as exc:
            raise InstallError(f"invalid source address/CIDR: {value}") from exc
        if source.version != 4:
            raise InstallError("source allowlist supports IPv4 only")
    if not INTERFACE_RE.fullmatch(options.interface):
        raise InstallError("interface must be a valid Linux interface name")
    if not 1 <= options.port <= 65535:
        raise InstallError("port must be between 1 and 65535")
    try:
        BridgeConfig.from_dict(build_config(options))
    except ConfigError as exc:
        raise InstallError(f"generated configuration is invalid: {exc}") from exc


def build_config(options: InstallOptions) -> dict[str, Any]:
    config = default_config().to_dict()
    config["audio"].update(capture_device=options.capture_device, playback_device=options.playback_device)
    config["network"].update(bind=options.bind_address, port=options.port, audio_interface=options.audio_interface)
    config["receiver"]["source_allowlist"] = list(options.source_allowlist)
    config["discovery"].update(interface=options.interface, subnet=options.discovery_subnet)
    return config


def render_systemd_unit(role: str) -> str:
    if role not in ROLE_UNITS:
        raise InstallError("role must be sender or receiver")
    opposite = "receiver" if role == "sender" else "sender"
    command = "send" if role == "sender" else "receive"
    return f"""[Unit]
Description=Pi Audio Multi Relay {role}
Wants=network-online.target avahi-daemon.service
After=network-online.target sound.target avahi-daemon.service
Conflicts={ROLE_UNITS[opposite]}

[Service]
Type=simple
User=pamr
Group=audio
ExecStart=/opt/pi-audio-multi-relay/pi-audio-multi-relay --config /etc/pamr/config.json {command}
RuntimeDirectory=pamr
RuntimeDirectoryMode=0755
Restart=on-failure
RestartSec=2
TimeoutStopSec=4
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
ProtectKernelTunables=true
ProtectKernelModules=true
ProtectControlGroups=true
RestrictAddressFamilies=AF_UNIX AF_INET
LockPersonality=true
MemoryDenyWriteExecute=true
CapabilityBoundingSet=
UMask=0027

[Install]
WantedBy=multi-user.target
"""


def render_webui_unit() -> str:
    return f"""[Unit]
Description=Pi Audio Multi Relay local dashboard
Wants=network-online.target
After=network-online.target

[Service]
Type=simple
User={WEBUI_USER}
Group={WEBUI_USER}
WorkingDirectory={APP_DIR}
Environment=PYTHONDONTWRITEBYTECODE=1
ExecStart=/usr/bin/python3 -B -m pibridge.webui --host 0.0.0.0 --port 8080 --helper {WEBUI_HELPER_PATH}
Restart=on-failure
RestartSec=3
NoNewPrivileges=false
PrivateTmp=true
ProtectSystem=strict
ReadWritePaths=/etc/pamr /etc/avahi/services {BACKUP_BASE}
ProtectHome=true
ProtectKernelTunables=true
ProtectKernelModules=true
ProtectControlGroups=true
RestrictAddressFamilies=AF_UNIX AF_INET AF_NETLINK
LockPersonality=true
MemoryDenyWriteExecute=true
UMask=0077

[Install]
WantedBy=multi-user.target
"""


def render_bluetooth_unit() -> str:
    return """[Unit]
Description=PAMR Bluetooth controllers and audio outputs
Wants=bluetooth.service
After=bluetooth.service dbus.service

[Service]
Type=simple
User=root
Group=audio
WorkingDirectory=/opt/pi-audio-multi-relay
ExecStart=/usr/bin/python3 -B -m pibridge.bluetooth
# Required to launch playback workers as the unprivileged pamr:audio account.
AmbientCapabilities=CAP_SETUID CAP_SETGID
RuntimeDirectory=pamr-bluetooth
RuntimeDirectoryMode=0755
StateDirectory=bluealsa
Restart=on-failure
RestartSec=3
TimeoutStopSec=5
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ReadWritePaths=/etc/pamr /var/lib/bluealsa
# Only the Broadcom UART binding may be reset, never USB or Wi-Fi.
ReadOnlyPaths=/sys/bus /sys/devices
ReadWritePaths=-/sys/bus/serial/drivers/hci_uart_bcm/bind -/sys/bus/serial/drivers/hci_uart_bcm/unbind
ProtectHome=true
ProtectKernelTunables=true
ProtectKernelModules=true
ProtectControlGroups=true
RestrictAddressFamilies=AF_UNIX AF_BLUETOOTH AF_NETLINK
LockPersonality=true
UMask=0077

[Install]
WantedBy=multi-user.target
"""


def render_bluetooth_dbus_policy() -> str:
    return """<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-BUS Bus Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">
<busconfig>
  <policy user="root">
    <allow own_prefix="org.bluealsa.pamr"/>
    <allow send_destination_prefix="org.bluealsa"/>
  </policy>
  <policy group="audio">
    <allow send_destination_prefix="org.bluealsa"/>
  </policy>
</busconfig>
"""


def render_webui_sudoers() -> str:
    actions = ("status", "config", "devices", "receivers", "logs", "config-update", "service", "bluetooth", "bluetooth-update", "wifi", "device-power")
    commands = [f"{WEBUI_HELPER_PATH} {action}" for action in actions]
    return f"{WEBUI_USER} ALL=(root) NOPASSWD: " + ", ".join(commands) + "\n"


def render_avahi_service(port: int, group: str = "a") -> str:
    if not 1 <= port <= 65535:
        raise InstallError("port must be between 1 and 65535")
    if not isinstance(group, str) or not GROUP_RE.fullmatch(group):
        raise InstallError("working group must be one lowercase letter")
    service_type = service_type_for_group(group)
    return f"""<?xml version="1.0" standalone='no'?>
<!DOCTYPE service-group SYSTEM "avahi-service.dtd">
<service-group>
  <name replace-wildcards="yes">%h</name>
  <service>
    <type>{service_type}</type>
    <port>{port}</port>
    <txt-record>role=receiver</txt-record>
    <txt-record>group={group}</txt-record>
  </service>
</service-group>
"""


class Installer:
    def __init__(
        self,
        options: InstallOptions,
        source_root: Path = PROJECT_ROOT,
        root: Path = Path("/"),
        runner: Any | None = None,
        *,
        euid: int | None = None,
        output: TextIO | None = None,
        image_setup: bool = False,
    ) -> None:
        self.options = options
        self.source_root = Path(source_root).resolve()
        self.root = Path(root).resolve()
        self.runner = runner or SubprocessRunner()
        self.euid = os.geteuid() if euid is None else euid
        self.output = output or sys.stdout
        # Image setup already has the packages and owns the dashboard ports
        # until the wizard delivers its final response.
        self.image_setup = image_setup
        self.backup_dir: Path | None = None
        self.changed_services = False
        self.effective_config: BridgeConfig | None = None
        self.quiesced_services: list[tuple[str, bool, bool, bool]] = []
        self.modified_paths: dict[Path, bool] = {}

    def install_web_setup(self) -> None:
        """Start the same role-locked wizard used on a freshly flashed card."""
        from deploy.image import TARGET, UNIT, setup_files

        if self.euid != 0:
            raise InstallError("installer must be run as root")
        if self._target(CONFIG_PATH).exists() or self._target(CONFIG_PATH.parent / "image-configured").exists():
            raise InstallError("Setup has already completed on this Pi.")
        self._validate_source()
        files = setup_files(self.source_root)
        unit = self.source_root / "deploy/image" / UNIT
        for source in [unit, *(self.source_root / name for name in files)]:
            if not source.is_file() or source.resolve() != source:
                raise InstallError(f"Missing or linked setup file: {source}")
        if self.options.dry_run:
            self._say(f"DRY RUN: would install dependencies and start {self.options.role} setup on port 8080")
            return

        self._install_dependencies()
        # The unprivileged web worker cannot run from a private home directory.
        # Install the same files and service as the image, without offline packages.
        target = Path(TARGET)
        for name in files:
            self._write_bytes(target / name, (self.source_root / name).read_bytes(), 0o644)
        self._write_text(target / "role", self.options.role + "\n", 0o644)
        self._write_bytes(Path("/etc/systemd/system") / UNIT, unit.read_bytes(), 0o644)
        self.runner.run(("systemctl", "daemon-reload"))
        self.runner.run(("systemctl", "enable", UNIT))
        self.runner.run(("systemctl", "restart", UNIT))
        self._say("Open http://<Pi-IP>:8080/ on your trusted network to finish setup.")

    def run(self) -> None:
        if self.euid != 0:
            raise InstallError("installer must be run as root")
        validate_options(self.options, image_setup=self.image_setup)
        self._validate_source()
        existing_config = self._target(CONFIG_PATH)
        if existing_config.exists():
            self.effective_config = self._load_and_validate_config(existing_config)
        else:
            self.effective_config = BridgeConfig.from_dict(build_config(self.options))
        if self.options.dry_run:
            self._dry_run()
            return

        if not self.image_setup:
            self._install_dependencies()
        if self._audio_device:
            self._validate_audio_listing()
        try:
            self._quiesce_audio_services()
            if self._audio_device:
                self._validate_audio_device()
            self._ensure_service_user()
            self._ensure_webui_user()
            self._install_application()
            self._set_hostname()
            self._install_config()
            self._install_unit()
            self._install_webui_control()
            self._install_webui_unit()
            self._install_bluetooth()
            self._install_or_remove_avahi_service()
            self._activate_services()
            self._verify()
            self._write_text(WIFI_POLICY, "[connection]\nwifi.powersave=2\n", 0o644)
        except BaseException:
            self._rollback_installation()
            raise
        self.quiesced_services.clear()
        self._apply_wifi_policy()
        self._say(f"Verification passed: {ROLE_UNITS[self.options.role]} and {WEBUI_UNIT} are enabled")
        self._say("Dashboard: http://<Pi-IP>:8080")
        self._say("Wi-Fi setup: Network > Join a Wi-Fi network (HTTP only, use a trusted LAN)")
        if self.backup_dir is not None:
            self._say(f"Backups: {self._display_path(self.backup_dir)}")

    def _dry_run(self) -> None:
        config_path = self._target(CONFIG_PATH)
        if config_path.exists():
            config_action = f"preserve existing {CONFIG_PATH}"
        else:
            config_action = f"create {CONFIG_PATH}"
        if self._audio_device:
            self._validate_audio_listing()
        self._say("DRY RUN: no files, packages, users, hostnames, or services will be changed")
        self._say("Would install packages: " + " ".join(PACKAGES))
        self._say(f"Would disable Wi-Fi power saving via {WIFI_POLICY} and iw")
        self._say(f"Would set hostname: {self.options.hostname}")
        self._say(f"Would install application in {APP_DIR}")
        self._say(f"Would enable the PAMR dashboard at http://<Pi-IP>:8080 ({WEBUI_UNIT})")
        self._say(f"Would {config_action}")
        self._say(f"Would enable{' --now' if self._audio_device else ''} {ROLE_UNITS[self.options.role]}")

    def _validate_source(self) -> None:
        required = [
            self.source_root / "pi-audio-multi-relay",
            self.source_root / "pibridge" / "__init__.py",
            self.source_root / "pibridge" / "cli.py",
            self.source_root / "pibridge" / "config.py",
            self.source_root / "pibridge" / "delay.py",
            self.source_root / "pibridge" / "discovery.py",
            self.source_root / "pibridge" / "jitter.py",
            self.source_root / "pibridge" / "protocol.py",
            self.source_root / "pibridge" / "opus.py",
            self.source_root / "pibridge" / "bluetooth_codecs.py",
            self.source_root / "pibridge" / "bluetooth_capabilities.py",
            self.source_root / "pibridge" / "bluetooth_le.py",
            self.source_root / "pibridge" / "lc3.py",
            self.source_root / "pibridge" / "runtime.py",
            self.source_root / "pibridge" / "bluetooth.py",
            self.source_root / "pibridge" / "bluetooth_audio.py",
            self.source_root / "pibridge" / "bluetooth_recovery.py",
            self.source_root / "pibridge" / "network_adapters.py",
            self.source_root / "pibridge" / "wifi.py",
            self.source_root / "pibridge" / "webcontrol.py",
            self.source_root / "pibridge" / "webui.py",
            self.source_root / "deploy" / "pamr-web-control",
            self.source_root / "webui" / "index.html",
            self.source_root / "webui" / "app.js",
            self.source_root / "webui" / "style.css",
        ]
        missing = [str(path) for path in required if not path.is_file()]
        if missing:
            raise InstallError(f"installer source is incomplete: {', '.join(missing)}")

    def _install_dependencies(self) -> None:
        self.runner.run(("apt-get", "update"))
        self.runner.run(("apt-get", "install", "-y", *PACKAGES))

    def _apply_wifi_policy(self) -> None:
        """Apply the saved default without bouncing the installer's SSH connection."""
        if self.runner.run(("systemctl", "is-active", "NetworkManager.service"), check=False).returncode:
            self._say("NetworkManager inactive. Other network managers need their own persistent Wi-Fi settings.")
        elif self.runner.run(("nmcli", "general", "reload", "conf"), check=False).returncode:
            self._say("NetworkManager reload failed. The Wi-Fi default will apply after reboot.")
        radios = self.runner.run(("iw", "dev"), check=False)
        for name in re.findall(r"^\s*Interface (\S+)", radios.stdout, re.MULTILINE):
            if self.runner.run(("iw", "dev", name, "set", "power_save", "off"), check=False).returncode:
                self._say(f"Could not disable power saving immediately on {name}.")
            else:
                self._say(f"Disabled Wi-Fi power saving on {name}.")

    @property
    def _audio_device(self) -> str:
        if self.effective_config is None:
            raise InstallError("internal error: effective configuration is unavailable")
        return self.effective_config.audio.device_for_role(self.options.role)

    def _validate_audio_listing(self) -> None:
        executable = "arecord" if self.options.role == "sender" else "aplay"
        device = self._audio_device
        label = "capture device" if self.options.role == "sender" else "playback device"
        result = self.runner.run((executable, "-L"))
        available = {line.strip() for line in result.stdout.splitlines() if line and not line[0].isspace()}
        if device not in available:
            raise InstallError(f"selected ALSA {label} is not listed by {executable} -L: {device}")

    def _validate_audio_device(self) -> None:
        self._validate_audio_listing()
        if self.effective_config is None:
            raise InstallError("internal error: effective configuration is unavailable")
        # Exercise the same ALSA timing as the service, even without a live sender.
        if self.options.role == "sender":
            command = (*build_arecord_command(self.effective_config), "--duration=1", "/dev/null")
        else:
            command = (*build_aplay_command(self.effective_config), "--duration=1", "/dev/zero")
        try:
            self.runner.run(command)
        except InstallError as exc:
            label = "capture" if self.options.role == "sender" else "playback"
            hint = ' Choose another device or use "Please Select" to finish without audio.' if self.image_setup else ""
            raise InstallError(f"ALSA {label} device failed the audio test.{hint} {exc}") from exc

    def _ensure_service_user(self) -> None:
        self.runner.run(("getent", "group", "audio"))
        result = self.runner.run(("id", "-u", "pamr"), check=False)
        if result.returncode != 0:
            self.runner.run((
                "useradd", "--system", "--no-create-home", "--shell", "/usr/sbin/nologin",
                "--gid", "audio", "pamr",
            ))

    def _ensure_webui_user(self) -> None:
        result = self.runner.run(("id", "-u", WEBUI_USER), check=False)
        if result.returncode != 0:
            self.runner.run((
                "useradd", "--system", "--no-create-home", "--shell", "/usr/sbin/nologin",
                "--user-group", WEBUI_USER,
            ))

    def _install_application(self) -> None:
        launcher = self.source_root / "pi-audio-multi-relay"
        self._write_bytes(APP_DIR / "pi-audio-multi-relay", launcher.read_bytes(), 0o755)
        for source in sorted((self.source_root / "pibridge").glob("*.py")):
            self._write_bytes(APP_DIR / "pibridge" / source.name, source.read_bytes(), 0o644)
        for name in ("index.html", "app.js", "style.css"):
            source = self.source_root / "webui" / name
            self._write_bytes(APP_DIR / "webui" / name, source.read_bytes(), 0o644)
        helper_source = self.source_root / "deploy" / "pamr-web-control"
        self._write_bytes(WEBUI_HELPER_PATH, helper_source.read_bytes(), 0o755)

    def _install_webui_control(self) -> None:
        self._write_text(WEBUI_ROLE_PATH, self.options.role + "\n", 0o644)
        self._target(BACKUP_BASE).mkdir(parents=True, exist_ok=True)
        self._write_text(WEBUI_SUDOERS_PATH, render_webui_sudoers(), 0o440)
        self.runner.run(("chown", "root:root", str(self._target(WEBUI_SUDOERS_PATH))))
        self.runner.run(("visudo", "-cf", str(self._target(WEBUI_SUDOERS_PATH))))

    def _install_webui_unit(self) -> None:
        unit_path = Path("/etc/systemd/system") / WEBUI_UNIT
        self._write_text(unit_path, render_webui_unit(), 0o644)

    def _install_bluetooth(self) -> None:
        self._write_text(Path("/etc/systemd/system") / BLUETOOTH_UNIT, render_bluetooth_unit(), 0o644)
        self._write_text(Path("/etc/dbus-1/system.d/pamr-bluetooth.conf"), render_bluetooth_dbus_policy(), 0o644)
        # Per-controller backends replace the package's all-controller daemon.
        for unit in ("bluealsa.service", "bluealsa-aplay.service"):
            path = self._find_unit(unit)
            if path is not None:
                self._disable_service_if_needed(unit, path)
        self.runner.run(("systemctl", "reload", "dbus.service"))

    def _set_hostname(self) -> None:
        hostname = self.options.hostname
        self._write_text(Path("/etc/hostname"), hostname + "\n", 0o644)
        hosts_path = self._target(Path("/etc/hosts"))
        current = hosts_path.read_text(encoding="utf-8") if hosts_path.exists() else "127.0.0.1 localhost\n"
        updated = _updated_hosts(current, hostname)
        self._write_text(Path("/etc/hosts"), updated, 0o644)
        self._write_text(CLOUD_INIT_PATH, "# Managed by pi-audio-multi-relay\npreserve_hostname: true\nmanage_etc_hosts: false\n", 0o644)
        self.runner.run(("hostnamectl", "set-hostname", hostname))

    def _install_config(self) -> None:
        destination = self._target(CONFIG_PATH)
        if destination.exists():
            self._load_and_validate_config(destination)
            self._say(f"Preserved existing {CONFIG_PATH}")
            return
        data = json.dumps(build_config(self.options), indent=2) + "\n"
        self._write_text(CONFIG_PATH, data, 0o644)

    def _install_unit(self) -> None:
        unit_path = Path("/etc/systemd/system") / ROLE_UNITS[self.options.role]
        self._write_text(unit_path, render_systemd_unit(self.options.role), 0o644)

    def _install_or_remove_avahi_service(self) -> None:
        destination = self._target(AVAHI_PATH)
        if self.options.role == "receiver":
            before = destination.read_text(encoding="utf-8") if destination.exists() else None
            installed = self._load_and_validate_config(self._target(CONFIG_PATH))
            content = render_avahi_service(installed.network.port, self.options.group)
            self._write_text(AVAHI_PATH, content, 0o644)
            self.changed_services = before != content
        elif destination.exists():
            self._remove_file(AVAHI_PATH)
        # The former receiver announcement must not linger under the new
        # hostname or advertise a service that no longer runs.
        self._remove_file(Path("/etc/avahi/services/ptg-audio.service"))

    def _remove_file(self, absolute: Path) -> None:
        destination = self._target(absolute)
        if destination.exists() or destination.is_symlink():
            self._backup(destination)
            self.modified_paths.setdefault(destination, True)
            destination.unlink()
            self.changed_services = True

    def _activate_services(self) -> None:
        current = ROLE_UNITS[self.options.role]
        opposite = ROLE_UNITS["receiver" if self.options.role == "sender" else "sender"]
        legacy = LEGACY_UNITS[self.options.role]
        self.runner.run(("systemctl", "daemon-reload"))

        opposite_path = self._find_unit(opposite)
        if opposite_path is not None:
            self._disable_service_if_needed(opposite, opposite_path)

        legacy_path = self._find_unit(legacy)
        if legacy_path is not None:
            self._disable_service_if_needed(legacy, legacy_path)
            status = self.runner.run(("systemctl", "is-active", legacy), check=False)
            if status.stdout.strip() == "active" or status.returncode == 0:
                raise InstallError(f"legacy same-role service is still active: {legacy}")

        self.runner.run(("systemctl", "enable", "--now", "avahi-daemon.service"))
        if self.changed_services:
            self.runner.run(("systemctl", "restart", "avahi-daemon.service"))
        self.runner.run(("systemctl", "enable", "--now", "bluetooth.service"))
        self.runner.run(("systemctl", "enable", "--now", BLUETOOTH_UNIT))
        if self._audio_device:
            self.runner.run(("systemctl", "enable", "--now", current))
        else:
            self.runner.run(("systemctl", "enable", current))
            self._say("Audio is stopped. Choose a device in Audio → Device routing to start it.")
        if self.image_setup:
            self.runner.run(("systemctl", "enable", WEBUI_UNIT))
        else:
            self.runner.run(("systemctl", "enable", "--now", WEBUI_UNIT))

    def _quiesce_audio_services(self) -> None:
        bt_path = self._find_unit(BLUETOOTH_UNIT)
        if bt_path is not None:
            self._disable_service_if_needed(BLUETOOTH_UNIT, bt_path)
        dashboard_path = self._find_unit(WEBUI_UNIT)
        if dashboard_path is not None:
            active = self.runner.run(("systemctl", "is-active", WEBUI_UNIT), check=False)
            enabled = self.runner.run(("systemctl", "is-enabled", WEBUI_UNIT), check=False)
            was_active = active.returncode == 0 or active.stdout.strip() == "active"
            was_enabled = enabled.returncode == 0
            if was_active:
                self.runner.run(("systemctl", "stop", WEBUI_UNIT))
            self.quiesced_services.append((WEBUI_UNIT, was_enabled, was_active, True))

        current = ROLE_UNITS[self.options.role]
        current_path = self._find_unit(current)
        if current_path is not None:
            active = self.runner.run(("systemctl", "is-active", current), check=False)
            enabled = self.runner.run(("systemctl", "is-enabled", current), check=False)
            was_active = active.returncode == 0 or active.stdout.strip() == "active"
            was_enabled = enabled.returncode == 0
            if was_active:
                self.runner.run(("systemctl", "stop", current))
            self.quiesced_services.append((current, was_enabled, was_active, True))

        opposite = ROLE_UNITS["receiver" if self.options.role == "sender" else "sender"]
        opposite_path = self._find_unit(opposite)
        if opposite_path is not None:
            self._disable_service_if_needed(opposite, opposite_path)

        legacy = LEGACY_UNITS[self.options.role]
        legacy_path = self._find_unit(legacy)
        if legacy_path is not None:
            self._disable_service_if_needed(legacy, legacy_path)

    def _rollback_installation(self) -> None:
        # Restore the old identity *before* re-enabling a legacy receiver:
        # its Avahi announcement uses %h, and the old sender filters by name.
        if self.modified_paths:
            current = ROLE_UNITS[self.options.role]
            self.runner.run(("systemctl", "disable", "--now", current), check=False)
            self.runner.run(("systemctl", "disable", "--now", WEBUI_UNIT), check=False)
            self.runner.run(("systemctl", "disable", "--now", BLUETOOTH_UNIT), check=False)
            for path, existed in reversed(list(self.modified_paths.items())):
                if path.is_symlink() or path.is_file():
                    path.unlink()
                if existed:
                    assert self.backup_dir is not None
                    saved = self.backup_dir / path.relative_to(self.root)
                    if saved.is_symlink():
                        path.symlink_to(os.readlink(saved))
                    else:
                        shutil.copy2(saved, path)
            if self._target(Path("/etc/hostname")) in self.modified_paths:
                previous = self._target(Path("/etc/hostname")).read_text(encoding="utf-8").strip()
                self.runner.run(("hostnamectl", "set-hostname", previous), check=False)
            self.runner.run(("systemctl", "daemon-reload"), check=False)
            self.runner.run(("systemctl", "reload", "dbus.service"), check=False)
            if self.changed_services:
                self.runner.run(("systemctl", "restart", "avahi-daemon.service"), check=False)
        self._restore_quiesced_services()
        if self.backup_dir is not None:
            self._say(f"Installation failed; restored changed files. Backups: {self._display_path(self.backup_dir)}")

    def _restore_quiesced_services(self) -> None:
        if not self.quiesced_services:
            return
        current = ROLE_UNITS[self.options.role]
        if not any(unit == current for unit, _enabled, _active, _disabled in self.quiesced_services):
            if self._find_unit(current) is not None:
                self.runner.run(("systemctl", "disable", "--now", current), check=False)
        for unit, was_enabled, was_active, was_disabled in reversed(self.quiesced_services):
            if was_disabled and was_enabled and was_active:
                self.runner.run(("systemctl", "enable", "--now", unit), check=False)
            elif was_disabled and was_enabled:
                self.runner.run(("systemctl", "enable", unit), check=False)
            elif was_active:
                self.runner.run(("systemctl", "start", unit), check=False)
        self.quiesced_services.clear()

    def _disable_service_if_needed(self, unit: str, unit_path: Path) -> None:
        active = self.runner.run(("systemctl", "is-active", unit), check=False)
        enabled = self.runner.run(("systemctl", "is-enabled", unit), check=False)
        was_active = active.returncode == 0 or active.stdout.strip() == "active"
        was_enabled = enabled.returncode == 0
        if was_active or was_enabled:
            # The managed Bluetooth unit is regenerated below; on re-runs, do not
            # archive it again when its contents already match the generated unit.
            managed_bluetooth_unit_is_current = (
                unit == BLUETOOTH_UNIT
                and unit_path.is_file()
                and unit_path.read_text(encoding="utf-8") == render_bluetooth_unit()
            )
            if not managed_bluetooth_unit_is_current:
                self._backup(unit_path)
            self.runner.run(("systemctl", "disable", "--now", unit))
            self.quiesced_services.append((unit, was_enabled, was_active, True))

    def _verify(self) -> None:
        hostname_path = self._target(Path("/etc/hostname"))
        if hostname_path.read_text(encoding="utf-8").strip() != self.options.hostname:
            raise InstallError("hostname file read-back failed")
        result = self.runner.run(("hostnamectl", "--static"))
        if result.stdout.strip() != self.options.hostname:
            raise InstallError("active hostname read-back failed")
        if f"127.0.1.1 {self.options.hostname}" not in self._target(Path("/etc/hosts")).read_text(encoding="utf-8").splitlines():
            raise InstallError("hosts file read-back failed")

        launcher_source = (self.source_root / "pi-audio-multi-relay").read_bytes()
        if self._target(APP_DIR / "pi-audio-multi-relay").read_bytes() != launcher_source:
            raise InstallError("application launcher read-back failed")
        unit_path = self._target(Path("/etc/systemd/system") / ROLE_UNITS[self.options.role])
        if unit_path.read_text(encoding="utf-8") != render_systemd_unit(self.options.role):
            raise InstallError("systemd unit read-back failed")
        self._load_and_validate_config(self._target(CONFIG_PATH))

        if self._target(WEBUI_ROLE_PATH).read_text(encoding="utf-8") != self.options.role + "\n":
            raise InstallError("dashboard role marker read-back failed")
        if self._target(WEBUI_SUDOERS_PATH).read_text(encoding="utf-8") != render_webui_sudoers():
            raise InstallError("dashboard sudoers read-back failed")
        webui_unit_path = self._target(Path("/etc/systemd/system") / WEBUI_UNIT)
        if webui_unit_path.read_text(encoding="utf-8") != render_webui_unit():
            raise InstallError("dashboard systemd unit read-back failed")
        for asset in ("index.html", "app.js", "style.css"):
            source = self.source_root / "webui" / asset
            if self._target(APP_DIR / "webui" / asset).read_bytes() != source.read_bytes():
                raise InstallError(f"dashboard asset read-back failed: {asset}")
        helper_source = self.source_root / "deploy" / "pamr-web-control"
        if self._target(WEBUI_HELPER_PATH).read_bytes() != helper_source.read_bytes():
            raise InstallError("dashboard helper read-back failed")

        if self.options.role == "receiver":
            installed = self._load_and_validate_config(self._target(CONFIG_PATH))
            if self._target(AVAHI_PATH).read_text(encoding="utf-8") != render_avahi_service(
                installed.network.port, self.options.group
            ):
                raise InstallError("Avahi service read-back failed")
        elif self._target(AVAHI_PATH).exists():
            raise InstallError("sender must not advertise a receiver Avahi service")

        avahi = self.runner.run(("systemctl", "is-active", "avahi-daemon.service"), check=False)
        if avahi.returncode != 0 or avahi.stdout.strip() != "active":
            raise InstallError("avahi-daemon.service is not active after installation")
        bt_active = self.runner.run(("systemctl", "is-active", BLUETOOTH_UNIT), check=False)
        if bt_active.returncode != 0 or bt_active.stdout.strip() != "active":
            raise InstallError("Bluetooth manager is not active after installation")
        unit = ROLE_UNITS[self.options.role]
        enabled = self.runner.run(("systemctl", "is-enabled", unit), check=False)
        if enabled.returncode != 0 or enabled.stdout.strip() != "enabled":
            raise InstallError(f"{unit} is not enabled after installation")
        if self._audio_device:
            active = self.runner.run(("systemctl", "is-active", unit), check=False)
            if active.returncode != 0 or active.stdout.strip() != "active":
                raise InstallError(f"{unit} is not active after installation")
        webui_enabled = self.runner.run(("systemctl", "is-enabled", WEBUI_UNIT), check=False)
        if webui_enabled.returncode != 0 or webui_enabled.stdout.strip() != "enabled":
            raise InstallError(f"{WEBUI_UNIT} is not enabled after installation")
        if self.image_setup:
            return
        webui_active = self.runner.run(("systemctl", "is-active", WEBUI_UNIT), check=False)
        if webui_active.returncode != 0 or webui_active.stdout.strip() != "active":
            raise InstallError(f"{WEBUI_UNIT} is not active after installation")

    def _load_and_validate_config(self, path: Path) -> BridgeConfig:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            return BridgeConfig.from_dict(raw)
        except (OSError, json.JSONDecodeError, ConfigError) as exc:
            raise InstallError(f"existing configuration is invalid: {self._display_path(path)}: {exc}") from exc

    def _find_unit(self, unit: str) -> Path | None:
        for parent in (Path("/etc/systemd/system"), Path("/lib/systemd/system"), Path("/usr/lib/systemd/system")):
            candidate = self._target(parent / unit)
            if candidate.exists():
                return candidate
        return None

    def _write_text(self, absolute: Path, content: str, mode: int) -> None:
        self._write_bytes(absolute, content.encode("utf-8"), mode)

    def _write_bytes(self, absolute: Path, content: bytes, mode: int) -> None:
        destination = self._target(absolute)
        if destination.exists() and destination.read_bytes() == content:
            if destination.stat().st_mode & 0o777 != mode:
                self._backup(destination)
                self.modified_paths.setdefault(destination, True)
                os.chmod(destination, mode)
            return
        existed = destination.exists() or destination.is_symlink()
        if existed:
            self._backup(destination)
        self.modified_paths.setdefault(destination, existed)
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary: str | None = None
        try:
            with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=f".{destination.name}.", delete=False) as handle:
                temporary = handle.name
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temporary, mode)
            os.replace(temporary, destination)
        except OSError as exc:
            if temporary:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass
            raise InstallError(f"cannot install {self._display_path(destination)}: {exc}") from exc

    def _backup(self, source: Path) -> None:
        if not source.exists() and not source.is_symlink():
            return
        if self.backup_dir is None:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
            self.backup_dir = self._target(BACKUP_BASE / stamp)
        relative = source.relative_to(self.root)
        destination = self.backup_dir / relative
        if destination.exists() or destination.is_symlink():
            return
        destination.parent.mkdir(parents=True, exist_ok=True)
        if source.is_symlink():
            destination.symlink_to(os.readlink(source))
        elif source.is_dir():
            shutil.copytree(source, destination, symlinks=True)
        else:
            shutil.copy2(source, destination)

    def _target(self, absolute: Path) -> Path:
        if not absolute.is_absolute():
            raise InstallError(f"internal path is not absolute: {absolute}")
        return self.root / absolute.relative_to("/")

    def _display_path(self, path: Path) -> str:
        try:
            return "/" + str(path.relative_to(self.root))
        except ValueError:
            return str(path)

    def _say(self, message: str) -> None:
        print(message, file=self.output)


def _updated_hosts(current: str, hostname: str) -> str:
    lines = current.splitlines()
    updated: list[str] = []
    replaced = False
    for line in lines:
        fields = line.split()
        if fields and fields[0] == "127.0.1.1":
            if not replaced:
                updated.append(f"127.0.1.1 {hostname}")
                replaced = True
            continue
        updated.append(line)
    if not replaced:
        updated.append(f"127.0.1.1 {hostname}")
    return "\n".join(updated) + "\n"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="install-pamr",
        description="Install one Pi Audio Multi Relay role. On a fresh Pi, omit options for web setup.",
    )
    parser.add_argument("role", choices=("sender", "receiver"))
    parser.add_argument(
        "--group", default=None,
        help="single-letter working group; prompts interactively or defaults to a",
    )
    parser.add_argument(
        "--id", dest="receiver_id", default=None,
        help="receiver hostname suffix; suppress the interactive prompt",
    )
    parser.add_argument("--capture-device", default="hw:CARD=ReceiverSolid,DEV=0")
    parser.add_argument("--playback-device", default="hw:CARD=Audio,DEV=0")
    parser.add_argument("--bind-address", default="0.0.0.0")
    parser.add_argument(
        "--allow-source", action="append", dest="source_allowlist", metavar="IP_OR_CIDR",
        help="allowed sender IPv4/CIDR; repeat for more than one (default: any IPv4 source)",
    )
    parser.add_argument(
        "--subnet", dest="discovery_subnet", default=None,
        help="receiver IPv4 subnet for discovery (auto-detected if omitted)",
    )
    parser.add_argument(
        "--interface", default=None,
        help="network interface for discovery (active Ethernet preferred, then Wi-Fi)",
    )
    parser.add_argument("--port", type=int, default=5004)
    parser.add_argument("--dry-run", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    args = build_parser().parse_args(argv)
    try:
        # With no configuration flags, let the browser collect even the group
        # and receiver ID. Reruns keep the existing identity and audio settings.
        bare = all(arg in (args.role, "--dry-run") for arg in argv)
        if bare and not CONFIG_PATH.exists():
            Installer(InstallOptions(args.role, dry_run=args.dry_run)).install_web_setup()
            return 0
        if bare:
            hostname = socket.gethostname().lower().split(".", 1)[0]
            args.group = group_from_hostname(hostname) or "a"
            prefix = f"pamr-receiver-{args.group}-"
            args.receiver_id = hostname.removeprefix(prefix) if hostname.startswith(prefix) else "0001"
        group = args.group.strip().lower() if args.group is not None else None
        if group is None:
            group = _prompt_group() if sys.stdin.isatty() else "a"
        receiver_id = args.receiver_id
        if receiver_id is None:
            receiver_id = _prompt_receiver_id() if args.role == "receiver" and sys.stdin.isatty() else "0001"
        if Path(CONFIG_PATH).exists():
            defaults = InstallOptions(role=args.role)
            interface = args.interface or defaults.interface
            subnet = args.discovery_subnet or defaults.discovery_subnet
            network_message = (
                f"Existing {CONFIG_PATH} will be preserved; automatic network detection was skipped."
            )
        elif args.interface is None or args.discovery_subnet is None:
            detected_interface, detected_subnet = detect_active_network(args.interface)
            interface = args.interface or detected_interface
            subnet = args.discovery_subnet or detected_subnet
            network_message = f"Using receiver discovery network: {interface} ({subnet})"
        else:
            interface, subnet = args.interface, args.discovery_subnet
            network_message = f"Using receiver discovery network: {interface} ({subnet})"
        options = InstallOptions(
            role=args.role,
            group=group,
            receiver_id=receiver_id,
            capture_device=args.capture_device,
            playback_device=args.playback_device,
            bind_address=args.bind_address,
            source_allowlist=tuple(args.source_allowlist or ("0.0.0.0/0",)),
            discovery_subnet=subnet,
            interface=interface,
            port=args.port,
            dry_run=args.dry_run,
        )
        print(network_message)
        Installer(options).run()
    except InstallError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


def _prompt_group() -> str:
    while True:
        try:
            value = input("Working group letter [a]: ").strip().lower()
        except (EOFError, KeyboardInterrupt) as exc:
            raise InstallError("working group prompt cancelled") from exc
        if not value:
            return "a"
        if GROUP_RE.fullmatch(value):
            return value
        print("Invalid working group; enter one letter from a to z.")


def _prompt_receiver_id() -> str:
    while True:
        try:
            value = input("Receiver number/ID [0001]: ").strip()
        except (EOFError, KeyboardInterrupt) as exc:
            raise InstallError("receiver number prompt cancelled") from exc
        if not value:
            return "0001"
        if RECEIVER_ID_RE.fullmatch(value) and len(f"pamr-receiver-a-{value}") <= 63:
            return value
        print("Invalid receiver ID; use lowercase letters, digits, and hyphens.")


if __name__ == "__main__":
    raise SystemExit(main())
