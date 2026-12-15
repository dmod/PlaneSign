"""Host-only NetworkManager backend (system python3-dbus).

Keep one Backend per service. Call cleanup() at startup and after joining the
worker at shutdown. Mutations are exclusive; reads need no event loop. Retry
LAN detection on netlink changes and periodically (NM activation can lag IP).
"""

import ipaddress
import logging
import re
import subprocess
import threading
import time
import uuid
from contextlib import contextmanager, suppress
from pathlib import Path

import dbus
from dbus.lowlevel import MethodCallMessage

NM = "org.freedesktop.NetworkManager"
ROOT = "/org/freedesktop/NetworkManager"
SETTINGS = NM + ".Settings"
PROFILES = ROOT + "/Settings"
PROFILE = SETTINGS + ".Connection"
DEVICE = NM + ".Device"
WIFI = DEVICE + ".Wireless"
ACTIVE = NM + ".Connection.Active"
WIRELESS = "802-11-wireless"
WLAN = "wlan0"
AP_IP = "10.42.0.1"
AP_UUID = "5a55a86d-dd8e-4e8c-89e2-7805d2179dbc"
AP_ID = "PlaneSign onboarding AP"
TRIAL_ID = "PlaneSign onboarding candidate"
MARKER = "org.planesign.onboarding"
ULA = ipaddress.IPv6Network("fc00::/7")
GLOBAL_UNICAST = ipaddress.IPv6Network("2000::/3")
AP_FLAGS_PRIVACY = 0x1
AP_SEC_KEY_MGMT_PSK = 0x100
AP_SEC_KEY_MGMT_SAE = 0x400


class _Gone(RuntimeError):
    """NM removed a profile, device or activation between calls."""


class _NoDevice(_Gone):
    """NM specifically reported that the requested device does not exist."""


def _is_physical(device):
    return (
        device["DeviceType"] in (1, 2)
        and not device["Capabilities"] & 4  # NM_DEVICE_CAP_IS_SOFTWARE
        and (Path("/sys/class/net") / str(device["Interface"]) / "device").exists()
    )


def _address(rows, family):
    for row in rows:
        try:
            if family == 6:
                addr6 = ipaddress.IPv6Address(row["address"])
                if addr6 in ULA or (addr6 in GLOBAL_UNICAST and addr6.is_global):
                    return str(addr6)
                continue
            ip = ipaddress.IPv4Interface(f"{row['address']}/{row['prefix']}")
        except (KeyError, ValueError):
            continue
        addr = ip.ip
        if int(addr) >> 24 == 0 or addr.is_loopback or addr.is_link_local or addr.is_multicast or addr.is_reserved:
            continue
        if ip.network.prefixlen < 31 and addr in (ip.network.network_address, ip.network.broadcast_address):
            continue
        return str(addr)
    return None


class _NM:
    """One bounded transaction, pinned to a daemon owner (paths can be reused after a restart)."""

    def __init__(self, bus, until):
        self.bus = bus
        self.until = until
        self.owner = bus.call_blocking("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", "GetNameOwner", "s", (NM,), timeout=self.timeout())

    def timeout(self):
        remaining = self.until - time.monotonic()
        if remaining <= 0.001:
            raise RuntimeError("NetworkManager operation timed out.")
        return min(remaining, 4)

    def call(self, path, iface, method, signature="", *args):
        # dbus-python's call_blocking logs repr(args) on marshalling errors;
        # build the message directly so a malformed setting cannot log a PSK.
        try:
            msg = MethodCallMessage(self.owner, path, iface, method)
            msg.append(*args, signature=signature)
        except (TypeError, ValueError, OverflowError, dbus.DBusException):
            raise RuntimeError("Invalid NetworkManager request.") from None
        try:
            reply = self.bus.send_message_with_reply_and_block(msg, self.timeout())
        except dbus.DBusException as error:
            if error.get_dbus_name() == NM + ".UnknownDevice":
                raise _NoDevice("NetworkManager device unavailable.") from None
            if error.get_dbus_name() in ("org.freedesktop.DBus.Error.UnknownObject", "org.freedesktop.DBus.Error.UnknownMethod", SETTINGS + ".InvalidConnection"):
                raise _Gone("NetworkManager object unavailable.") from None
            raise RuntimeError("NetworkManager request failed.") from None
        values = reply.get_args_list(byte_arrays=True)
        return values[0] if len(values) == 1 else values

    def get(self, path, iface, prop):
        return self.call(path, dbus.PROPERTIES_IFACE, "Get", "ss", iface, prop)

    def props(self, path, iface):
        return self.call(path, dbus.PROPERTIES_IFACE, "GetAll", "s", iface)

    def wlan(self):
        path = self.call(ROOT, NM, "GetDeviceByIpIface", "s", WLAN)
        device = self.props(path, DEVICE)
        if not (device["Interface"] == WLAN and device["DeviceType"] == 2 and device["Managed"] and _is_physical(device)):
            raise RuntimeError("Managed wlan0 unavailable.")
        return path

    def protect_other_ap(self, device):
        if self.get(device, WIFI, "Mode") == 3:
            active = self.get(device, DEVICE, "ActiveConnection")
            if active != "/" and self.get(active, ACTIVE, "Uuid") != AP_UUID:
                raise RuntimeError("wlan0 is serving another access point.")

    def ip(self, active, *, ipv4_only=False):
        if active["State"] == 2:
            families = (4,) if ipv4_only else (4, 6)
            for family in families:
                config = active[f"Ip{family}Config"]
                if config != "/":
                    ip = _address(self.get(config, NM + f".IP{family}Config", "AddressData"), family)
                    if ip:
                        return ip
        return None

    def lan(self):
        ipv6 = None
        for path in self.call(ROOT, NM, "GetDevices"):
            try:
                dev = self.props(path, DEVICE)
                if dev["State"] != 100 or not _is_physical(dev) or dev["ActiveConnection"] == "/":
                    continue
                if dev["DeviceType"] == 2:
                    if self.get(path, WIFI, "Mode") != 2:  # infrastructure client, never AP
                        continue
                elif not self.get(path, DEVICE + ".Wired", "Carrier"):
                    continue
                ip = self.ip(self.props(dev["ActiveConnection"], ACTIVE))
                if not ip:
                    continue
                connection = (ip, "wifi" if dev["DeviceType"] == 2 else "ethernet")
                if ":" not in ip:
                    return connection
                if not ipv6:
                    ipv6 = connection
            except _Gone:
                continue
        return ipv6

    def ready_address(self, device, active_path, active, ap):
        if active["State"] != 2 or device not in active["Devices"] or (ap and active["Uuid"] != AP_UUID):
            return None
        ip = self.ip(active, ipv4_only=ap)
        if ip and (not ap or ip == AP_IP) and self.get(device, DEVICE, "ActiveConnection") == active_path and self.get(device, WIFI, "Mode") == (3 if ap else 2):
            return ip
        return None

    def wait(self, device, active_path, ap=False):
        while True:
            active = self.props(active_path, ACTIVE)
            if active["State"] >= 3:
                raise RuntimeError("Wi-Fi activation failed.")
            ip = self.ready_address(device, active_path, active, ap)
            if ip:
                return ip
            time.sleep(min(self.timeout(), 0.25))

    def discard(self, path, ids):
        # Delete by object identity, never nmcli name/SSID. NM deactivates just
        # that profile. A timed-out Update may already have committed: recheck.
        with suppress(_Gone):
            if not self.get(path, PROFILE, "Unsaved"):
                return
            settings = self.call(path, PROFILE, "GetSettings")
            conn = settings.get("connection", {})
            name = conn.get("id")
            if name not in ids or conn.get("type") != WIRELESS or conn.get("interface-name") != WLAN:
                return
            owner = settings.get("user", {}).get("data", {}).get(MARKER)
            if not owner or owner != conn.get("uuid") or conn.get("autoconnect", True):
                return
            if name != AP_ID or owner == AP_UUID:
                self.call(path, PROFILE, "Delete")

    def discard_uuid(self, identifier, name):
        with suppress(_Gone):
            path = self.call(PROFILES, SETTINGS, "GetConnectionByUuid", "s", identifier)
            self.discard(path, (name,))

    def wait_ap_down(self):
        # Delete returns before deactivation completes. NM switches the radio
        # back to infrastructure in its Wi-Fi deactivation hook. Don't authorize
        # lifting the firewall while our activation or AP radio mode remains.
        while True:
            for path in self.get(ROOT, NM, "ActiveConnections"):
                with suppress(_Gone):
                    active = self.props(path, ACTIVE)
                    if active["Uuid"] == AP_UUID and active["State"] < 4:
                        break
            else:
                try:
                    device = self.call(ROOT, NM, "GetDeviceByIpIface", "s", WLAN)
                except _NoDevice:
                    if (Path("/sys/class/net") / WLAN).exists():
                        raise RuntimeError("Cannot confirm access point shutdown.") from None
                    return
                if self.get(device, DEVICE, "DeviceType") != 2:
                    return
                mode = self.get(device, WIFI, "Mode")
                if mode in (1, 2, 4):  # ad hoc, infrastructure, mesh
                    return
                if mode == 0:
                    # An unmanaged/down radio can have no reported mode. An
                    # *up* radio in an unknown mode isn't proof of isolation.
                    try:
                        if not int((Path("/sys/class/net") / WLAN / "flags").read_text(), 16) & 1:
                            return
                    except (OSError, ValueError):
                        pass
                other = self.get(device, DEVICE, "ActiveConnection")
                if other != "/":
                    with suppress(_Gone):
                        active = self.props(other, ACTIVE)
                        if active["Uuid"] != AP_UUID and active["State"] == 2:
                            return
            time.sleep(min(self.timeout(), 0.1))


def _network_security(ap):
    flags = ap["WpaFlags"] | ap["RsnFlags"]
    if flags & AP_SEC_KEY_MGMT_PSK:
        return "wpa-psk"  # Also covers WPA2/WPA3 transition mode.
    if flags & AP_SEC_KEY_MGMT_SAE:
        return "sae"
    if flags or ap["Flags"] & AP_FLAGS_PRIVACY:
        return None  # Enterprise, WEP and other unsupported modes are not open networks.
    return "open"


def validate_wifi_credentials(ssid, password, security):
    try:
        raw = ssid.encode("utf-8")
    except (AttributeError, UnicodeError):
        raise ValueError("Enter a network name of 1 to 32 bytes.")
    try:
        key = password.encode("utf-8")
    except (AttributeError, UnicodeError):
        raise ValueError("Invalid Wi-Fi security settings.")
    if not 1 <= len(raw) <= 32 or b"\0" in raw:
        raise ValueError("Enter a network name of 1 to 32 bytes.")
    if b"\0" in key:
        raise ValueError("Invalid Wi-Fi security settings.")
    if security not in ("open", "wpa-psk", "sae"):
        raise ValueError("Invalid Wi-Fi security settings.")
    if security == "open":
        if key:
            raise ValueError("Leave the password empty for an open network.")
    elif security == "sae":
        if not 1 <= len(key) <= 63:
            raise ValueError("Enter a WPA3 password of 1 to 63 bytes.")
    elif security == "wpa-psk" and not (8 <= len(key) <= 63 or re.fullmatch(rb"[0-9a-fA-F]{64}", key)):
        raise ValueError("A WPA password needs 8 to 63 bytes or a 64-digit hex key.")
    return raw


def _profile(ssid, password, security, *, ap=False):
    try:
        raw = validate_wifi_credentials(ssid, password, security)
    except ValueError:
        raise RuntimeError("Invalid Wi-Fi settings.") from None
    identifier = AP_UUID if ap else str(uuid.uuid4())
    settings = {
        "connection": {"id": AP_ID if ap else TRIAL_ID, "uuid": identifier, "type": WIRELESS, "interface-name": WLAN, "autoconnect": False},
        "user": {"data": dbus.Dictionary({MARKER: identifier}, signature="ss")},
        WIRELESS: {"ssid": dbus.ByteArray(raw), "mode": "ap" if ap else "infrastructure"},
        "ipv4": {"method": "auto", "required-timeout": dbus.Int32(2000)},
        "ipv6": {"method": "auto"},
    }
    if security != "open":
        settings[WIRELESS + "-security"] = {"key-mgmt": security, "psk": password}
    if ap:
        settings[WIRELESS]["band"] = "bg"
        settings[WIRELESS + "-security"]["proto"] = dbus.Array(["rsn"], signature="s")
        settings["ipv6"] = {"method": "disabled"}
        settings["ipv4"] = {"method": "manual", "never-default": True, "address-data": dbus.Array([{"address": AP_IP, "prefix": dbus.UInt32(24)}], signature="a{sv}")}
    return settings


class Backend:
    def __init__(self):
        self._bus = None
        self._bus_lock = threading.Lock()
        self._mutation = threading.Lock()
        self._cached = ()
        self._ap_handle = None

    def _nm(self, until):
        try:
            with self._bus_lock:
                if self._bus is None or not self._bus.get_is_connected():
                    self._bus = dbus.SystemBus(private=True)
                bus = self._bus
            return _NM(bus, until)
        except dbus.DBusException:
            raise RuntimeError("NetworkManager unavailable.") from None

    @contextmanager
    def _changing(self):
        if not self._mutation.acquire(blocking=False):
            raise RuntimeError("Wi-Fi setup is busy.")
        try:
            yield
        finally:
            self._mutation.release()

    def lan_connection(self):
        """Return (address, connection type) for a physical LAN, preferring IPv4."""
        try:
            return self._nm(time.monotonic() + 4).lan()
        except RuntimeError:
            return None

    def prepare_wifi(self):
        """Return False to defer the hotspot while the radio is blocked or coming up."""
        with self._changing():
            nm = self._nm(time.monotonic() + 10)
            if not nm.get(ROOT, NM, "WirelessHardwareEnabled"):
                logging.warning("Wi-Fi is hardware blocked; cannot start setup")
                return False
            if nm.get(ROOT, NM, "WirelessEnabled"):
                return True
            nm.wlan()
            try:
                country = subprocess.run(["raspi-config", "nonint", "get_wifi_country"], check=False, capture_output=True, text=True, timeout=5)
            except (OSError, subprocess.TimeoutExpired) as exc:
                logging.warning("Cannot check the wireless country; leaving Wi-Fi disabled: %s", exc)
                return False
            if country.returncode or not re.fullmatch("[A-Z]{2}", country.stdout.strip()):
                logging.warning("Set the wireless country in raspi-config before enabling Wi-Fi setup")
                return False
            if not nm.lan():
                logging.info("No local network; enabling Wi-Fi for setup")
                nm.call(ROOT, dbus.PROPERTIES_IFACE, "Set", "ssv", NM, "WirelessEnabled", dbus.Boolean(True))
            return False

    def _snapshot(self, nm, device):
        if nm.get(device, WIFI, "Mode") == 3:
            return
        strongest = {}
        for path in nm.get(device, WIFI, "AccessPoints"):
            with suppress(_Gone, UnicodeDecodeError):
                ap = nm.props(path, NM + ".AccessPoint")
                raw = bytes(ap["Ssid"])
                if raw and b"\0" not in raw:
                    ssid = raw.decode("utf-8")
                    # Keep the security and signal from the same mesh node or band.
                    strength = int(ap["Strength"])
                    if ssid not in strongest or strength > strongest[ssid][1]:
                        strongest[ssid] = (ssid, strength, _network_security(ap))
        self._cached = tuple(sorted(strongest.values(), key=lambda item: (-item[1], item[0])))

    def networks(self):
        """Return (SSID, signal percent, security or None) rows, strongest first. Keep the last scan in AP mode."""
        with suppress(RuntimeError):
            nm = self._nm(time.monotonic() + 3)
            self._snapshot(nm, nm.wlan())
        return list(self._cached)

    def start_ap(self, ssid, password):
        """Activate the service-bound setup AP. Does not provide DHCP/DNS."""
        settings = _profile(ssid, password, "wpa-psk", ap=True)
        with self._changing():
            end = time.monotonic() + 25
            nm = self._nm(end - 3)
            device = nm.wlan()
            if not nm.get(device, WIFI, "WirelessCapabilities") & 0x40:
                raise RuntimeError("wlan0 does not support access point mode.")
            nm.protect_other_ap(device)
            with suppress(RuntimeError):
                nm.until = min(nm.until, time.monotonic() + 2)
                self._snapshot(nm, device)
            nm.until = end - 3
            if nm.lan():
                raise RuntimeError("A LAN connection is already active.")
            nm.discard_uuid(AP_UUID, AP_ID)
            try:
                _, active, _ = nm.call(ROOT, NM, "AddAndActivateConnection2", "a{sa{sv}}ooa{sv}", settings, device, "/", {"persist": "volatile", "bind-activation": "dbus-client"})
                nm.wait(device, active, ap=True)
                self._ap_handle = (nm.owner, active)
            except RuntimeError:
                # A timed-out creation request may still be pending in NM.
                # Revoke its activation binding before inspecting for orphans.
                nm.bus.close()
                with suppress(RuntimeError):
                    nm = self._nm(end)
                    nm.discard_uuid(AP_UUID, AP_ID)
                    nm.wait_ap_down()
                raise RuntimeError("Could not activate the setup access point.") from None

    def ap_active(self):
        """Is this service's AP ready now? False is NOT permission to remove the firewall."""
        handle = self._ap_handle
        if handle is None:
            return False
        try:
            nm = self._nm(time.monotonic() + 4)
            owner, path = handle
            if nm.owner != owner or not nm.get(ROOT, NM, "WirelessEnabled") or not nm.get(ROOT, NM, "WirelessHardwareEnabled"):
                return False
            device = nm.wlan()
            if nm.get(device, DEVICE, "State") != 100:
                return False
            return nm.ready_address(device, path, nm.props(path, ACTIVE), ap=True) is not None
        except _Gone:
            return False

    def stop_ap(self):
        """Remove only our temporary AP; raise if shutdown isn't confirmed."""
        with self._changing():
            nm = self._nm(time.monotonic() + 8)
            nm.discard_uuid(AP_UUID, AP_ID)
            nm.wait_ap_down()
            self._ap_handle = None

    def join(self, ssid, password, security):
        """Test a fresh client profile on wlan0, then atomically persist that profile."""
        settings = _profile(ssid, password, security)
        identifier = settings["connection"]["uuid"]
        with self._changing():
            end = time.monotonic() + 50
            nm = self._nm(end - 3)
            device = nm.wlan()
            nm.protect_other_ap(device)
            old = nm.get(device, DEVICE, "ActiveConnection")
            previous = None
            if old != "/" and nm.get(device, WIFI, "Mode") == 2:
                with suppress(_Gone):
                    profile = nm.get(old, ACTIVE, "Connection")
                    if not nm.get(profile, PROFILE, "Unsaved"):
                        previous = profile
            active = None
            try:
                path = nm.call(PROFILES, SETTINGS, "AddConnectionUnsaved", "a{sa{sv}}", settings)
                active = nm.call(ROOT, NM, "ActivateConnection", "ooo", path, device, "/")
                ip = nm.wait(device, active)
                del settings["user"]
                settings["connection"].update(id=ssid, autoconnect=True)
                try:
                    nm.call(path, PROFILE, "Update", "a{sa{sv}}", settings)
                except RuntimeError:
                    # The reply could have timed out after NM committed.
                    nm.until = end - 1.5
                    if nm.get(path, PROFILE, "Unsaved") or nm.get(device, DEVICE, "ActiveConnection") != active:
                        raise
                return ip
            except RuntimeError:
                nm.until = end
                with suppress(RuntimeError):
                    nm.discard_uuid(identifier, TRIAL_ID)
                    # Do not displace a different connection NM/the operator
                    # has already activated, including a committed candidate.
                    current = nm.get(device, DEVICE, "ActiveConnection")
                    if previous and (current == "/" or (active and current == active and nm.get(active, ACTIVE, "State") >= 3)):
                        nm.call(ROOT, NM, "ActivateConnection", "ooo", previous, device, "/")
                raise RuntimeError("Wi-Fi join failed; check the network and credentials.") from None

    def cleanup(self):
        """Discard unfinished trials/APs, without changing any saved profile."""
        with self._changing():
            nm = self._nm(time.monotonic() + 8)
            for path in nm.call(PROFILES, SETTINGS, "ListConnections"):
                nm.discard(path, (TRIAL_ID, AP_ID))
            nm.wait_ap_down()
            self._ap_handle = None
