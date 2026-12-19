"""Read usable local IPv4 adapters and the kernel's route to an audio target."""

from __future__ import annotations

import ipaddress
import json
import re
from pathlib import Path
from typing import Any


def wifi_links(runner: Any) -> list[dict[str, Any]] | None:
    """Read associated stations without initiating a scan."""
    devices = runner.run(("iw", "dev"), check=False, timeout=2)
    if devices.returncode:
        return None
    links = []
    for block in re.split(r"(?m)^\s*Interface ", devices.stdout)[1:]:
        name = block.splitlines()[0].strip()
        if not re.search(r"(?m)^\s*type managed$", block):
            continue
        result = runner.run(("iw", "dev", name, "link"), check=False, timeout=2)
        if result.returncode:
            links.append({"name": name, "state": "Unavailable"})
            continue
        if not result.stdout.startswith("Connected to "):
            links.append({"name": name, "state": "Disconnected"})
            continue
        fields = dict(line.strip().split(": ", 1) for line in result.stdout.splitlines()
                      if ": " in line.strip())
        channel = re.search(r"(?m)^\s*channel (\d+) \((\d+) MHz\)", block)
        signal = re.fullmatch(r"(-?\d+) dBm", fields.get("signal", ""))
        links.append({"name": name, "state": "Connected", "ssid": fields.get("SSID", ""),
                      "channel": int(channel[1]) if channel else None,
                      "mhz": int(channel[2]) if channel else None,
                      "dbm": int(signal[1]) if signal else None})
    return links


def available_adapters(runner: Any, sysfs_net: Path = Path("/sys/class/net")) -> list[dict[str, str]]:
    result = runner.run(("ip", "-j", "-4", "addr", "show", "up"), check=False)
    if result.returncode:
        return []
    try:
        entries = json.loads(result.stdout)
    except (TypeError, ValueError):
        return []
    if not isinstance(entries, list):
        return []
    adapters = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        name = entry.get("ifname")
        if not isinstance(name, str) or name == "lo" or not (sysfs_net / name / "device").exists():
            continue
        flags = entry.get("flags", [])
        if (not isinstance(flags, list) or "UP" not in flags or
                not ("LOWER_UP" in flags or entry.get("operstate") == "UP")):
            continue
        for address in entry.get("addr_info", []):
            if not isinstance(address, dict) or address.get("family") != "inet":
                continue
            try:
                iface = ipaddress.ip_interface(f"{address['local']}/{address['prefixlen']}")
            except (KeyError, TypeError, ValueError):
                continue
            if (not isinstance(iface, ipaddress.IPv4Interface) or iface.ip.is_loopback
                    or iface.ip.is_link_local or iface.ip.is_unspecified):
                continue
            wireless = (sysfs_net / name / "wireless").exists() or name.startswith("wl")
            adapters.append({"name": name, "address": str(iface.ip), "subnet": str(iface.network),
                             "kind": "Wi-Fi" if wireless else "Ethernet"})
            break
    return adapters


def route_adapter(runner: Any, destination: str) -> str:
    """Return the egress adapter for one IPv4 target under automatic routing."""
    try:
        target = ipaddress.IPv4Address(destination)
    except ipaddress.AddressValueError:
        return ""
    result = runner.run(("ip", "-j", "-4", "route", "get", str(target)), check=False)
    if result.returncode:
        return ""
    try:
        routes = json.loads(result.stdout)
    except (TypeError, ValueError):
        return ""
    return routes[0].get("dev", "") if isinstance(routes, list) and routes and isinstance(routes[0], dict) else ""
