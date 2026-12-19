"""Local NetworkManager Wi-Fi setup. Never pass credentials in command arguments."""
import time
import uuid

NM = "org.freedesktop.NetworkManager"
ROOT = "/org/freedesktop/NetworkManager"
WIFI = "802-11-wireless"


class WifiError(ValueError):
    pass


def administrator(username, password):
    import grp
    import os
    import pam
    import pwd

    if not all(isinstance(value, str) and value and "\0" not in value
               for value in (username, password)):
        return False
    try:
        account = pwd.getpwnam(username)
        if account.pw_uid and grp.getgrnam("sudo").gr_gid not in os.getgrouplist(username, account.pw_gid):
            return False
    except KeyError:
        return False
    return pam.pam().authenticate(username, password, service="pamr-wifi", resetcreds=False)


def setup(data):
    import dbus

    bus = dbus.SystemBus()

    def interface(path, suffix=""):
        return dbus.Interface(bus.get_object(NM, path), NM + suffix)

    def props(path, suffix):
        return dbus.Interface(bus.get_object(NM, path), dbus.PROPERTIES_IFACE).GetAll(NM + suffix)

    manager = interface(ROOT)
    operation = data.get("action")
    if operation not in ("scan", "join", "enable"):
        raise WifiError("Unknown Wi-Fi action.")
    if operation == "enable":
        dbus.Interface(bus.get_object(NM, ROOT), dbus.PROPERTIES_IFACE).Set(
            NM, "WirelessEnabled", dbus.Boolean(True))
        return {"enabled": True}
    if not props(ROOT, "")["WirelessEnabled"]:
        raise WifiError("Wi-Fi is off. Choose Enable Wi-Fi and check the Wi-Fi country in raspi-config.")
    devices = {}
    for path in manager.GetDevices():
        device = props(path, ".Device")
        if device["DeviceType"] == 2 and device["Managed"]:
            devices[str(device["Interface"])] = path
    if not devices:
        raise WifiError("No managed Wi-Fi adapter found. Check the adapter and NetworkManager.")
    name = data.get("adapter") or next(iter(devices))
    if name not in devices:
        raise WifiError("Wi-Fi adapter unavailable. Refresh and scan again.")
    path = devices[name]
    radio = interface(path, ".Device.Wireless")
    if operation == "scan":
        before = props(path, ".Device.Wireless")["LastScan"]
        try:
            radio.RequestScan(dbus.Dictionary({}, signature="sv"))
        except dbus.DBusException:
            if before < 0 or time.clock_gettime(time.CLOCK_BOOTTIME) - before / 1000 > 15:
                raise WifiError("Scan unavailable. Wait a few seconds and retry.") from None
        else:
            for _ in range(40):
                time.sleep(.25)
                if props(path, ".Device.Wireless")["LastScan"] > before:
                    break
            else:
                raise WifiError("Scan timed out. Try again.")
        found = {}
        for ap in radio.GetAllAccessPoints():
            try:
                info = props(ap, ".AccessPoint")
                ssid = bytes(info["Ssid"]).decode()
            except (UnicodeError, dbus.DBusException):
                continue
            if not ssid or info["Mode"] != 2:
                continue
            flags = int(info["RsnFlags"])
            security = ("WPA2" if flags & 0x100 else "WPA3" if flags & 0x400 else
                        "Unsupported" if flags or info["WpaFlags"] or info["Flags"] & 1 else "Open")
            key = (ssid, security)
            if key not in found or found[key]["strength"] < info["Strength"]:
                found[key] = dict(ssid=ssid, security=security, strength=int(info["Strength"]))
        return dict(adapter=name, networks=sorted(found.values(), key=lambda n: -n["strength"]))

    ssid, password, security = (data.get(k) for k in ("ssid", "password", "security"))
    if not isinstance(ssid, str) or not 1 <= len(ssid.encode()) <= 32 or "\0" in ssid:
        raise WifiError("Enter a network name of 1–32 bytes.")
    if security not in ("Open", "WPA2", "WPA3") or not isinstance(password, str):
        raise WifiError("Choose an open or personal Wi-Fi network.")
    if security != "Open" and not 8 <= len(password.encode()) <= 63:
        raise WifiError("Enter a Wi-Fi passphrase of 8–63 bytes.")
    previous = props(path, ".Device")["ActiveConnection"]
    old = props(previous, ".Connection.Active")["Connection"] if previous != "/" else None
    profile = {
        "connection": {"type": WIFI, "id": "PAMR " + ssid, "uuid": str(uuid.uuid4()),
                       "interface-name": name, "autoconnect": False},
        WIFI: {"ssid": dbus.ByteArray(ssid.encode()), "mode": "infrastructure",
               "hidden": bool(data.get("hidden")), "powersave": dbus.UInt32(2)},
        "ipv4": {"method": "auto", "may-fail": False},
    }
    if security != "Open":
        profile[WIFI + "-security"] = {
            "key-mgmt": "sae" if security == "WPA3" else "wpa-psk", "psk": password
        }
    settings = dbus.Dictionary(profile, signature="sa{sv}")
    candidate = None
    try:
        candidate, active, _ = manager.AddAndActivateConnection2(
            settings, path, "/", dbus.Dictionary({"persist": "memory"}, signature="sv"))
        for _ in range(100):
            time.sleep(.25)
            status = props(active, ".Connection.Active")
            if status["State"] >= 3:
                break
            if status["State"] == 2 and status["Ip4Config"] != "/":
                addresses = props(status["Ip4Config"], ".IP4Config")["AddressData"]
                if addresses:
                    address = str(addresses[0]["address"])
                    profile["connection"].update({"autoconnect": True, "autoconnect-priority": dbus.Int32(10)})
                    interface(candidate, ".Settings.Connection").Update(
                        dbus.Dictionary(profile, signature="sa{sv}"))
                    return {"address": address, "adapter": name}
        raise WifiError("Wi-Fi did not connect. Check the password, signal and DHCP.")
    except Exception:
        if candidate:
            try:
                interface(candidate, ".Settings.Connection").Delete()
            except dbus.DBusException:
                pass
        if old:
            try:
                manager.ActivateConnection(old, path, "/")
            except dbus.DBusException:
                pass
        raise WifiError("Could not join. Check the password, security type and DHCP. Previous settings retained.") from None
