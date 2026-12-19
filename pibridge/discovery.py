"""Discover PAMR receiver endpoints via Avahi DNS-SD on a trusted LAN."""
from __future__ import annotations

import ipaddress
import re
import socket
import subprocess

SERVICE_TYPE = "_pamr-audio._udp"
GROUP_RE = re.compile(r"[a-z]\Z")
RECEIVER_NAME = re.compile(r"pamr-receiver-[a-z0-9](?:[a-z0-9-]{0,47}[a-z0-9])?\Z")
GROUPED_SENDER_HOSTNAME = re.compile(r"pamr-sender-([a-z])\Z")
GROUPED_RECEIVER_HOSTNAME = re.compile(
    r"pamr-receiver-([a-z])-[a-z0-9](?:[a-z0-9-]{0,47}[a-z0-9])?\Z"
)


def service_type_for_group(group: str | None) -> str:
    """Return a group-specific DNS-SD type, or the legacy type when ungrouped."""
    if group is None:
        return SERVICE_TYPE
    if not isinstance(group, str) or not GROUP_RE.fullmatch(group):
        raise ValueError("working group must be a single lowercase letter")
    return f"_pamr-audio-{group}._udp"


def group_from_hostname(hostname: str) -> str | None:
    """Read the working group from an installed sender or receiver hostname."""
    normalized = hostname.strip().lower().split(".", 1)[0]
    match = GROUPED_SENDER_HOSTNAME.fullmatch(normalized)
    if match is None:
        match = GROUPED_RECEIVER_HOSTNAME.fullmatch(normalized)
    return match.group(1) if match else None


def current_working_group() -> str | None:
    """Read this host's group from its installed PAMR hostname."""
    return group_from_hostname(socket.gethostname())


def parse_avahi_output(
    text: str,
    interface: str,
    subnet: str | None = None,
    group: str | None = None,
) -> tuple[tuple[str, int], ...]:
    """Keep only matching resolved IPv4 services on the wired interface."""
    return tuple((host, port) for host, port, _ in parse_avahi_services(text, interface, subnet, group))


def parse_avahi_services(
    text: str,
    interface: str,
    subnet: str | None = None,
    group: str | None = None,
) -> tuple[tuple[str, int, str], ...]:
    """Keep matching receiver IPs, ports, and advertised device names."""
    allowed = ipaddress.ip_network(subnet) if subnet else None
    service_type = service_type_for_group(group)
    found: dict[tuple[str, int], str] = {}
    for line in text.splitlines():
        fields = line.split(";")
        if len(fields) < 9 or fields[0] != "=":
            continue
        event, seen_interface, protocol, name, service, domain, host, address, raw_port = fields[:9]
        if seen_interface != interface or protocol != "IPv4":
            continue
        if service != service_type or domain != "local":
            continue
        if not RECEIVER_NAME.fullmatch(name) or host.lower() != f"{name.lower()}.local":
            continue
        if group is not None and not name.lower().startswith(f"pamr-receiver-{group}-"):
            continue
        try:
            ip = ipaddress.ip_address(address)
            port = int(raw_port)
        except ValueError:
            continue
        if ip.version != 4 or ip.is_unspecified or ip.is_multicast or not 1 <= port <= 65535:
            continue
        if allowed is not None and ip not in allowed:
            continue
        found[(str(ip), port)] = name
    return tuple(
        (host, port, found[(host, port)])
        for host, port in sorted(found, key=lambda target: (ipaddress.ip_address(target[0]), target[1]))
    )


def browse_receivers(
    interface: str,
    subnet: str | None = None,
    group: str | None = None,
) -> tuple[tuple[str, int], ...]:
    """Take one bounded Avahi snapshot; keep this off the realtime audio loop."""
    return tuple((host, port) for host, port, _ in browse_receiver_services(interface, subnet, group))


def browse_receiver_services(
    interface: str,
    subnet: str | None = None,
    group: str | None = None,
) -> tuple[tuple[str, int, str], ...]:
    """Take one Avahi snapshot with receiver names for the dashboard."""
    service_type = service_type_for_group(group)
    try:
        result = subprocess.run(
            ["avahi-browse", "-prtk", service_type],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, timeout=5, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"receiver discovery failed: {exc}") from exc
    if result.returncode != 0:
        raise RuntimeError(f"receiver discovery failed ({result.returncode}): {result.stderr.strip()}")
    return parse_avahi_services(result.stdout, interface, subnet, group)
