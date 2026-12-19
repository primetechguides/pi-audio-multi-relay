"""Run the hardware-dependent installer once, after Imager has configured the Pi."""

from __future__ import annotations

import json
from pathlib import Path
import socket
import subprocess
import sys
import threading

from deploy.installer import (
    Installer, InstallError, InstallOptions, ROLE_UNITS, WEBUI_UNIT, WEBUI_USER,
    detect_active_network, validate_options,
)
from pibridge.network_adapters import available_adapters
from pibridge.webcontrol import SubprocessRunner, WebControl, WebControlError
from pibridge.webui import MAX_BODY_BYTES, make_server
from pibridge.wifi import administrator

ROOT = Path(__file__).resolve().parents[2]
DONE = Path("/etc/pamr/image-configured")


def setup_info(role):
    control = WebControl()
    key = "capture" if role == "sender" else "playback"
    devices = control.dispatch("devices")
    choices = [name for name in devices[key] if name.startswith(("hw:", "plughw:"))]
    preferred = (devices.get("latest_usb") or {}).get(key)
    default = getattr(InstallOptions(role), key + "_device")
    return {
        "role": role, "hostname": socket.gethostname(),
        "devices": choices, "preferred": (preferred["endpoints"][0] if preferred else default),
        "adapters": available_adapters(SubprocessRunner()),
    }


def configure(role, request):
    # The role comes from the image. Never accept an arbitrary installer
    # command, ALSA plugin string, network range or file path from a client.
    keys = {"group", "receiverId", "device", "interface", "username", "loginPassword"}
    if (not isinstance(request, dict) or set(request) != keys
            or not all(isinstance(value, str) for value in request.values())):
        raise InstallError("Invalid setup request.")
    if not administrator(request.pop("username"), request.pop("loginPassword")):
        raise InstallError("Enter the administrator username and password set on this Pi.")
    info = setup_info(role)
    if request["device"] and request["device"] not in info["devices"]:
        raise InstallError("The selected sound card is unavailable. Refresh devices or choose Please Select to skip audio.")
    interface = request["interface"]
    if interface and interface not in {item["name"] for item in info["adapters"]}:
        raise InstallError("The selected adapter is offline. Refresh and choose another.")
    name, subnet = detect_active_network(interface or None)
    key = "capture_device" if role == "sender" else "playback_device"
    options = InstallOptions(
        role=role, group=request["group"].lower(),
        receiver_id=request["receiverId"].lower() if role == "receiver" else "0001",
        interface=name, discovery_subnet=subnet, audio_interface=interface, **{key: request["device"]},
    )
    validate_options(options, image_setup=True)
    Installer(options, image_setup=True).run()
    DONE.write_text(options.hostname + "\n")
    return {"hostname": options.hostname}


class Wizard:
    """Unprivileged HTTP worker. Only installation requests cross the private pipes."""

    def __init__(self, role):
        self.role = role
        self.lock = threading.Lock()

    def dispatch(self, action, payload=None):
        if action == "setup-info":
            return setup_info(self.role)
        if action != "setup" or not self.lock.acquire(blocking=False):
            raise WebControlError("Setup already in progress.")
        try:
            print(json.dumps(payload, ensure_ascii=False), flush=True)
            reply = json.loads(sys.stdin.readline())
            if "error" in reply:
                raise WebControlError(reply["error"])
            return reply
        finally:
            self.lock.release()


def serve(role):
    done = threading.Event()
    handler = Wizard(role)
    with make_server("0.0.0.0", 8080, handler, static_root=ROOT / "deploy/image/wizard",
                     setup_complete=done) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            done.wait()
        finally:
            server.shutdown()


def provision_image(role):
    archives = ROOT / "packages"
    packages = sorted(archives.glob("*.deb"))
    if packages:
        # With populated indexes APT can prefer a repository over an explicit
        # .deb of the same version. Let it find that archive on the card too.
        subprocess.run(["apt-get", "-y", "--no-download", "--no-install-recommends",
                        "--no-remove", "-o", "DPkg::Lock::Timeout=120",
                        "-o", f"Dir::Cache::archives={archives}/", "install",
                        *map(str, packages)], check=True)
    installer = Installer(InstallOptions(role))
    installer._ensure_webui_user()


def run():
    role = (ROOT / "role").read_text().strip()
    if role not in ROLE_UNITS:
        raise InstallError("Invalid image role.")
    if sys.argv[1:] == ["--web"]:
        serve(role)
        return
    if DONE.exists():
        return
    provision_image(role)
    # Run the network-facing worker without root privileges. The parent
    # serialises requests and checks PAM locally before accepting any change.
    with subprocess.Popen(
        [sys.executable, "-B", "-m", "deploy.image.firstboot", "--web"],
        user=WEBUI_USER, group=WEBUI_USER, extra_groups=["audio"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8",
    ) as worker:
        try:
            while not DONE.exists():
                line = worker.stdout.readline(2 * MAX_BODY_BYTES + 1)
                if not line.endswith("\n"):
                    raise InstallError("Setup worker stopped or sent an invalid request.")
                try:
                    reply = configure(role, json.loads(line))
                except (InstallError, WebControlError) as exc:
                    reply = {"error": str(exc)[:500]}
                except Exception:
                    reply = {"error": "Setup failed. Check the Pi and try again."}
                try:
                    print(json.dumps(reply), file=worker.stdin, flush=True)
                except BrokenPipeError:
                    if not DONE.exists():
                        raise
            worker.wait(timeout=5)
        except subprocess.TimeoutExpired:
            worker.terminate()
        finally:
            if worker.poll() is None:
                worker.terminate()
    subprocess.run(["systemctl", "start", WEBUI_UNIT], check=True)


if __name__ == "__main__":
    run()
