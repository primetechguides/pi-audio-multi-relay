"""Privileged control operations exposed through the local dashboard helper."""

from __future__ import annotations

from datetime import datetime, timezone
import fcntl
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import time
from typing import Any, Sequence

from . import opus
from .config import BridgeConfig, ConfigError, load_config, playback_buffer_min_ms, save_config
from .discovery import browse_receiver_services, browse_receivers, current_working_group, group_from_hostname, service_type_for_group
from .network_adapters import available_adapters, route_adapter, wifi_links
from .protocol import MAX_PACKET_MS


ROLE_UNITS = {
    "sender": "pi-audio-multi-relay-sender.service",
    "receiver": "pi-audio-multi-relay-receiver.service",
}
MAX_HELPER_BODY_BYTES = 32 * 1024
WRITE_ACTIONS = {"config-update", "service", "bluetooth-update", "wifi", "device-power"}
HELPER_ACTIONS = {"status", "config", "devices", "receivers", "logs", "bluetooth"} | WRITE_ACTIONS


def _is_ipv4_address(value: str) -> bool:
    try:
        return isinstance(ipaddress.ip_address(value), ipaddress.IPv4Address)
    except ValueError:
        return False


def _latest_usb_audio(devices: dict[str, Any]) -> dict[str, Any] | None:
    """Match available hardware endpoints to udev's per-boot initialization order."""
    try:
        cards = Path("/proc/asound/cards").read_text(errors="replace")
    except OSError:
        return None
    latest = {}
    timestamps = {}
    for number, card, model in re.findall(
        r"(?m)^[ \t]*(\d+) \[([^]]+)\]: USB-Audio - (.+)$", cards
    ):
        try:
            data = Path(f"/run/udev/data/+sound:card{number}").read_text(errors="replace")
        except OSError:
            return None
        stamp = re.search(r"(?m)^I:(\d+)$", data)
        if not stamp:
            return None
        initialized = int(stamp[1])
        for direction in ("capture", "playback"):
            endpoints = [item for item in devices[direction]
                         if item.startswith(f"hw:CARD={card.strip()},DEV=")]
            if endpoints and initialized > timestamps.get(direction, -1):
                timestamps[direction] = initialized
                latest[direction] = {"model": model.strip(), "endpoints": endpoints}
    return latest


class WebControlError(RuntimeError):
    """A requested dashboard operation could not be completed safely."""


class SubprocessRunner:
    def run(self, argv: Sequence[str], *, check: bool = True, timeout: int = 15) -> subprocess.CompletedProcess[str]:
        try:
            result = subprocess.run(
                list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True, check=False, timeout=timeout,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise WebControlError(f"cannot run {argv[0]}: {exc}") from exc
        if check and result.returncode:
            detail = result.stderr.strip() or result.stdout.strip() or "no diagnostic output"
            raise WebControlError(f"command failed ({result.returncode}): {' '.join(argv)}: {detail}")
        return result


def render_avahi_service(port: int, group: str | None = None) -> str:
    if not 1 <= port <= 65535:
        raise WebControlError("receiver port must be between 1 and 65535")
    service_type = service_type_for_group(group)
    group_record = f"    <txt-record>group={group}</txt-record>\n" if group is not None else ""
    return (
        "<?xml version=\"1.0\" standalone='no'?>\n"
        "<!DOCTYPE service-group SYSTEM \"avahi-service.dtd\">\n"
        "<service-group>\n"
        "  <name replace-wildcards=\"yes\">%h</name>\n"
        "  <service>\n"
        f"    <type>{service_type}</type>\n"
        f"    <port>{port}</port>\n"
        "    <txt-record>role=receiver</txt-record>\n"
        f"{group_record}"
        "  </service>\n"
        "</service-group>\n"
    )


class WebControl:
    """Validate local settings and execute a narrow set of system operations."""

    def __init__(
        self,
        *,
        config_path: Path = Path("/etc/pamr/config.json"),
        role_path: Path = Path("/etc/pamr/webui-role"),
        avahi_path: Path = Path("/etc/avahi/services/pamr-audio.service"),
        backup_root: Path = Path("/var/backups/pi-audio-multi-relay"),
        sender_path: Path = Path("/run/pamr/sender.json"),
        runner: Any | None = None,
    ) -> None:
        self.config_path = Path(config_path)
        self.role_path = Path(role_path)
        self.avahi_path = Path(avahi_path)
        self.backup_root = Path(backup_root)
        self.sender_path = Path(sender_path)
        self.runner = runner or SubprocessRunner()

    def dispatch(self, action: str, payload: Any = None) -> dict[str, Any]:
        if action in WRITE_ACTIONS:
            lock_path = self.config_path.with_name(f".{self.config_path.name}.webcontrol.lock")
            lock_fd: int | None = None
            try:
                lock_path.parent.mkdir(parents=True, exist_ok=True)
                lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
                os.fchmod(lock_fd, 0o600)
                fcntl.flock(lock_fd, fcntl.LOCK_EX)
                return self._dispatch(action, payload)
            except OSError as exc:
                raise WebControlError(f"cannot lock dashboard control operations: {exc}") from exc
            finally:
                if lock_fd is not None:
                    os.close(lock_fd)
        return self._dispatch(action, payload)

    def _dispatch(self, action: str, payload: Any = None) -> dict[str, Any]:
        if action == "device-power":
            return self._device_power(payload)
        if action == "wifi":
            from .wifi import setup, WifiError
            try:
                from .wifi import administrator
                if not isinstance(payload, dict) or not administrator(
                        payload.pop("username", None), payload.pop("loginPassword", None)):
                    raise WebControlError("Enter a valid local Pi administrator username and password.")
                return setup(payload)
            except WifiError as exc:
                raise WebControlError(str(exc)) from None
            except WebControlError:
                raise
            except Exception:
                raise WebControlError("Wi-Fi setup unavailable. Check NetworkManager and the adapter.") from None
        if action in {"bluetooth", "bluetooth-update"}:
            from .bluetooth import control_request
            try:
                return control_request({"action": "status"} if action == "bluetooth" else payload)
            except (OSError, ValueError) as exc:
                if action == "bluetooth":
                    return {"available": False, "controllers": [], "devices": [], "prompts": [], "error": str(exc)}
                raise WebControlError(f"Bluetooth: {exc}") from exc
        if action == "config":
            try:
                return {"config": load_config(self.config_path).to_dict(), "opus_available": opus.available()}
            except ConfigError as exc:
                raise WebControlError(str(exc)) from exc
        if action == "config-update":
            return self._update_config(payload)
        if action == "status":
            return self._status()
        if action == "devices":
            return self._devices()
        if action == "receivers":
            return self._receivers()
        if action == "logs":
            return self._logs()
        if action == "service":
            return self._service(payload)
        raise WebControlError("unsupported control operation")

    def _status(self) -> dict[str, Any]:
        role = self._role()
        unit = ROLE_UNITS[role]
        active = self.runner.run(("systemctl", "is-active", unit), check=False).stdout.strip()
        enabled = self.runner.run(("systemctl", "is-enabled", unit), check=False).stdout.strip()
        details = self.runner.run(
            ("systemctl", "show", unit, "--property=SubState,MainPID,NRestarts", "--no-pager"),
            check=False,
        ).stdout
        properties = dict(
            line.split("=", 1) for line in details.splitlines() if "=" in line
        )
        hostname = self.runner.run(("hostnamectl", "--static"), check=False).stdout.strip()
        health = self.runner.run(
            ("journalctl", "-u", unit, "-n", "1", "--no-pager", "--output=cat"),
            check=False, timeout=10,
        ).stdout.strip()
        try:
            config = load_config(self.config_path)
        except ConfigError as exc:
            raise WebControlError(str(exc)) from exc
        adapters = available_adapters(self.runner)
        try:
            wifi = wifi_links(self.runner)
        except WebControlError:
            wifi = None
        adapter_names = {item["name"] for item in adapters}
        audio_interfaces: list[str] = []
        route_target = ""
        if role == "sender" and active == "active":
            if config.network.audio_interface:
                if config.network.audio_interface in adapter_names:
                    audio_interfaces = [config.network.audio_interface]
            else:
                destinations = [target.host for target in config.targets
                                if _is_ipv4_address(target.host)]
                if config.discovery.enabled:
                    try:
                        destinations.extend(host for host, _port in browse_receivers(
                            config.discovery.interface, config.discovery.subnet, current_working_group()
                        ))
                    except RuntimeError:
                        pass
                route_target = destinations[0] if destinations else ""
                audio_interfaces = sorted({name for host in destinations
                                           if (name := route_adapter(self.runner, host))})
        elif role == "receiver" and active == "active":
            if config.network.audio_interface:
                if config.network.audio_interface in adapter_names:
                    audio_interfaces = [config.network.audio_interface]
            elif config.network.bind != "0.0.0.0":
                audio_interfaces = [item["name"] for item in adapters if item["address"] == config.network.bind]
        sender = {"online": False, "address": ""}
        if role == "receiver" and active == "active":
            try:
                last_sender = json.loads(self.sender_path.read_text(encoding="utf-8"))
                address = last_sender["address"]
                updated = last_sender["updated"]
                if (isinstance(address, str) and _is_ipv4_address(address)
                        and isinstance(updated, (int, float)) and not isinstance(updated, bool)
                        and math.isfinite(updated) and 0 <= time.time() - updated <= 10):
                    sender = {"online": True, "address": address}
                    period = last_sender.get("packet_ms")
                    if type(period) in (int, float) and 0.5 <= period <= MAX_PACKET_MS:
                        sender["packet_ms"] = period
                    codec, bps = last_sender.get("codec"), last_sender.get("bitrate_bps")
                    if codec in ("pcm", "opus") and type(bps) is int and 0 < bps <= 24576000:
                        sender.update(codec=codec, bitrate_bps=bps)
            except (OSError, UnicodeDecodeError, ValueError, KeyError, TypeError):
                pass
        return {
            "role": role,
            "hostname": hostname,
            "service": {
                "unit": unit,
                "needs_device": not config.audio.device_for_role(role),
                "active": active == "active",
                "enabled": enabled == "enabled",
                "substate": properties.get("SubState", active),
                "main_pid": _int_or_none(properties.get("MainPID", "")),
                "restarts": _int_or_none(properties.get("NRestarts", "")) or 0,
            },
            "network": {
                "interface": config.discovery.interface,
                "subnet": config.discovery.subnet,
                "port": config.network.port,
                "audio_interface": config.network.audio_interface,
                "available_adapters": adapters,
                "wifi": wifi,
                "audio_interfaces": audio_interfaces,
                "route_target": route_target,
                "sender": sender,
                "listening_all": role == "receiver" and config.network.bind == "0.0.0.0"
                                 and not config.network.audio_interface,
            },
            "health": health[-1000:],
        }

    def _devices(self) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, command in (("capture", ("arecord", "-L")), ("playback", ("aplay", "-L"))):
            listing = self.runner.run(command, check=False, timeout=10)
            result[key] = [
                line.strip() for line in listing.stdout.splitlines()
                if line and not line[0].isspace()
            ]
        result["latest_usb"] = _latest_usb_audio(result)
        result["playback_buffer_min_ms"] = {
            name: minimum for name in result["playback"] if (minimum := playback_buffer_min_ms(name))
        }
        return result

    def _receivers(self) -> dict[str, Any]:
        role = self._role()
        try:
            config = load_config(self.config_path)
        except ConfigError as exc:
            raise WebControlError(str(exc)) from exc
        if role != "sender" or not config.discovery.enabled:
            return {"enabled": config.discovery.enabled, "receivers": []}
        try:
            targets = browse_receiver_services(
                config.discovery.interface, config.discovery.subnet, current_working_group()
            )
        except RuntimeError as exc:
            return {"enabled": True, "receivers": [], "error": str(exc)}
        return {
            "enabled": True,
            "receivers": [
                {"host": host, "port": port, "name": name, "url": f"http://{host}:8080"}
                for host, port, name in targets
            ],
        }

    def _logs(self) -> dict[str, Any]:
        role = self._role()
        result = self.runner.run(
            ("journalctl", "-u", ROLE_UNITS[role], "-n", "40", "--no-pager", "--output=short-iso"),
            check=False, timeout=10,
        )
        return {"lines": result.stdout.splitlines()[-40:]}

    def _service(self, payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict) or payload.get("action") not in {"start", "stop", "restart"}:
            raise WebControlError("unsupported service action")
        role = self._role()
        if payload["action"] != "stop":
            try:
                if not load_config(self.config_path).audio.device_for_role(role):
                    raise WebControlError("Choose a device in Audio → Device routing and save audio settings first.")
            except ConfigError as exc:
                raise WebControlError(str(exc)) from exc
        self.runner.run(("systemctl", payload["action"], ROLE_UNITS[role]), timeout=45)
        return self._status()

    def _device_power(self, payload: Any) -> dict[str, Any]:
        from .wifi import administrator

        commands = {"restart": "reboot", "shutdown": "poweroff"}
        if not isinstance(payload, dict) or set(payload) != {
            "action", "confirmHostname", "username", "loginPassword"
        }:
            raise WebControlError("Invalid device power request.")
        action = payload["action"]
        if not isinstance(action, str) or action not in commands:
            raise WebControlError("Unsupported device power action.")
        if not payload["confirmHostname"] or payload["confirmHostname"] != socket.gethostname():
            raise WebControlError("Device name changed. Refresh and confirm the correct Pi.")
        try:
            authorized = administrator(payload["username"], payload["loginPassword"])
        except Exception:
            raise WebControlError("Could not verify the Pi administrator login.") from None
        if not authorized:
            raise WebControlError("Enter a valid local Pi administrator username and password.")

        # A fixed timer prevents duplicate requests and lets the HTTP response finish.
        self.runner.run((
            "/usr/bin/systemd-run", "--quiet", "--collect", "--unit=pamr-device-power",
            "--on-active=3s", "--timer-property=AccuracySec=250ms",
            "/usr/bin/systemctl", "--no-block", commands[action],
        ))
        return {"scheduled": action}

    def _role(self) -> str:
        try:
            role = self.role_path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise WebControlError(f"cannot read installed role: {exc}") from exc
        if role not in ROLE_UNITS:
            raise WebControlError("installed role marker is invalid")
        return role

    def _backup(self, source: Path, backup_dir: Path) -> None:
        target = backup_dir / source.relative_to("/")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)

    def _write_bytes(self, path: Path, content: bytes, mode: int = 0o644) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = path.with_name(f".{path.name}.webtmp")
        try:
            with temp_path.open("wb") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temp_path, mode)
            os.replace(temp_path, path)
        finally:
            try:
                temp_path.unlink()
            except FileNotFoundError:
                pass

    def _update_config(self, raw: Any) -> dict[str, Any]:
        try:
            if not isinstance(raw, dict):
                raise ConfigError("configuration body must be a JSON object")
            previous = load_config(self.config_path)
            updated = BridgeConfig.from_dict(raw)
        except ConfigError as exc:
            raise WebControlError(str(exc)) from exc
        role = self._role()
        if role == "receiver" and updated.audio.packet_ms != previous.audio.packet_ms:
            raise WebControlError("The receiver detects the packet period from incoming audio. Change it on the sender.")
        if role == "receiver" and (updated.audio.codec, updated.audio.opus_kbps) != (
                previous.audio.codec, previous.audio.opus_kbps):
            raise WebControlError("The receiver detects codec and bitrate automatically. Change them on the sender.")
        if role == "sender" and updated.audio.codec == "opus" and not opus.available():
            raise WebControlError("Opus requires libopus0. Install it or choose PCM.")
        old_dict, new_dict = previous.to_dict(), updated.to_dict()
        if old_dict == new_dict:
            return {"config": new_dict, "changed": False, "restarted": False}
        # Only the first-boot wizard can leave the local device unconfigured.
        for key in ("capture_device", "playback_device"):
            if old_dict["audio"][key] and not new_dict["audio"][key]:
                raise WebControlError("Choose an audio device before saving.")
        device = updated.audio.device_for_role(role)
        first_device = bool(device) and not previous.audio.device_for_role(role)
        if first_device:
            direction = "capture" if role == "sender" else "playback"
            if device not in self._devices()[direction]:
                raise WebControlError("The selected audio device is unavailable. Refresh and choose another device.")
        if updated.network.audio_interface and updated.network != previous.network:
            adapters = available_adapters(self.runner)
            selected = next((item for item in adapters
                             if item["name"] == updated.network.audio_interface), None)
            if selected is None:
                raise WebControlError(
                    f"audio interface {updated.network.audio_interface} has no active IPv4 connection"
                )
            if role == "receiver" and updated.network.bind not in {"0.0.0.0", selected["address"]}:
                raise WebControlError(
                    "receiver listen address must be 0.0.0.0 or the selected adapter's IPv4 address"
                )
        live_only = {
            **old_dict,
            "audio": {**old_dict["audio"], "volume_percent": new_dict["audio"]["volume_percent"]},
            "receiver": {**old_dict["receiver"], "delay_ms": updated.receiver.delay_ms,
                         "wired_delay_ms": updated.receiver.wired_delay_ms},
        } == new_dict

        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
        backup_dir = self.backup_root / stamp
        config_bytes = self.config_path.read_bytes()
        avahi_changed = role == "receiver" and previous.network.port != updated.network.port
        avahi_bytes = self.avahi_path.read_bytes() if avahi_changed and self.avahi_path.exists() else None
        self._backup(self.config_path, backup_dir)
        if avahi_changed and avahi_bytes is not None:
            self._backup(self.avahi_path, backup_dir)

        active = self.runner.run(
            ("systemctl", "is-active", ROLE_UNITS[role]), check=False
        ).stdout.strip() == "active"
        start_audio = first_device and not active
        try:
            save_config(updated, self.config_path)
            if avahi_changed:
                hostname = self.runner.run(("hostnamectl", "--static"), check=False).stdout.strip()
                group = group_from_hostname(hostname)
                self._write_bytes(
                    self.avahi_path,
                    render_avahi_service(updated.network.port, group).encode(),
                )
            if start_audio:
                self.runner.run(("systemctl", "start", ROLE_UNITS[role]))
            elif active and not live_only:
                self.runner.run(("systemctl", "restart", ROLE_UNITS[role]))
            if avahi_changed and self.runner.run(
                ("systemctl", "is-active", "avahi-daemon.service"), check=False
            ).stdout.strip() == "active":
                self.runner.run(("systemctl", "restart", "avahi-daemon.service"))
        except (OSError, WebControlError) as exc:
            self._write_bytes(self.config_path, config_bytes)
            if avahi_changed:
                if avahi_bytes is not None:
                    self._write_bytes(self.avahi_path, avahi_bytes)
                else:
                    try:
                        self.avahi_path.unlink()
                    except FileNotFoundError:
                        pass
            try:
                if start_audio:
                    self.runner.run(("systemctl", "stop", ROLE_UNITS[role]), check=False)
                elif active:
                    self.runner.run(("systemctl", "restart", ROLE_UNITS[role]), check=False)
                if avahi_changed:
                    self.runner.run(("systemctl", "restart", "avahi-daemon.service"), check=False)
            except Exception:
                pass
            raise WebControlError(f"settings were rolled back after apply failed: {exc}") from exc
        return {"config": new_dict, "changed": True, "restarted": active and not live_only, "started": start_audio}


def _int_or_none(value: str) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def main(argv: list[str] | None = None) -> int:
    if os.geteuid() != 0:
        print("web controller helper must run as root", file=sys.stderr)
        return 1
    if argv is None:
        argv = sys.argv[1:]
    if len(argv) != 1 or argv[0] not in HELPER_ACTIONS:
        print("unsupported control operation", file=sys.stderr)
        return 2
    action = argv[0]
    payload: Any = None
    if action in WRITE_ACTIONS:
        try:
            raw = sys.stdin.read(MAX_HELPER_BODY_BYTES + 1)
            if len(raw.encode("utf-8")) > MAX_HELPER_BODY_BYTES:
                print("JSON request is too large", file=sys.stderr)
                return 2
            payload = json.loads(raw)
        except (json.JSONDecodeError, OSError, UnicodeError) as exc:
            print(f"invalid JSON request: {exc}", file=sys.stderr)
            return 2
    try:
        result = WebControl().dispatch(action, payload)
    except WebControlError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps(result, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
