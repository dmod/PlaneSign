"""Host-side Wi-Fi onboarding. Only the main thread touches NetworkManager or the firewall."""

import grp
import json
import logging
import os
import secrets
import select
import signal
import socket
import socketserver
import string
import struct
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import qrcode
from hotspot import Hotspot, remove_rules
from nm_backend import Backend
from onboarding_client import CONTROL, MAX_MESSAGE

STATE = Path(CONTROL).parent / "display/state.json"
GRACE = 60


def publish(phase=None, **data):
    if not phase:
        STATE.unlink(missing_ok=True)
        return
    with tempfile.NamedTemporaryFile(mode="w", dir=STATE.parent, delete=False) as out:
        json.dump({"phase": phase, **data}, out)
    os.replace(out.name, STATE)


def setup_code():
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    ssid = "PS" + "".join(secrets.choice(alphabet) for _ in range(4))
    password = "".join(secrets.choice(alphabet) for _ in range(8))
    qr = qrcode.QRCode(version=2, error_correction=qrcode.constants.ERROR_CORRECT_L, border=0)
    qr.add_data(f"WIFI:T:WPA;S:{ssid};P:{password};;", optimize=0)
    qr.make(fit=False)
    return {"ssid": ssid, "password": password, "qr": ["".join("1" if bit else "0" for bit in row) for row in qr.get_matrix()]}


@dataclass
class Join:
    ssid: str
    password: str = field(repr=False)
    security: str
    ticket: str = field(default_factory=lambda: secrets.token_urlsafe(16))
    expires: float = field(default_factory=lambda: time.monotonic() + 10)
    ready: float | None = None
    done: threading.Event = field(default_factory=threading.Event)
    error: str = "Wi-Fi setup was interrupted."


def credentials(data):
    ssid, password, security = (data.get(key) for key in ("ssid", "password", "security"))
    if not isinstance(ssid, str) or not 1 <= len(ssid.encode()) <= 32 or "\0" in ssid:
        raise ValueError("Enter a network name of 1 to 32 bytes.")
    if not isinstance(password, str) or "\0" in password or security not in ("open", "wpa-psk", "sae"):
        raise ValueError("Invalid Wi-Fi security settings.")
    if security == "open" and password:
        raise ValueError("Leave the password empty for an open network.")
    if security == "wpa-psk" and not (8 <= len(password.encode()) <= 63 or (len(password) == 64 and all(c in string.hexdigits for c in password))):
        raise ValueError("A WPA password needs 8 to 63 bytes or a 64-digit hex key.")
    if security == "sae" and not 1 <= len(password.encode()) <= 63:
        raise ValueError("Enter a WPA3 password of 1 to 63 bytes.")
    return Join(ssid, password, security)


class Broker:
    def __init__(self):
        self.lock = threading.Lock()
        self.wake_read, self.wake_write = socket.socketpair()
        self.wake_write.setblocking(False)
        self.offer = None
        self.job = None

    def wake(self):
        try:
            self.wake_write.send(b"!")
        except BlockingIOError:
            pass  # Already readable.

    def handle(self, data, root):
        action = data.get("action")
        with self.lock:
            if action == "networks" and self.offer is not None:
                return self.offer
            if action == "confirm" and self.offer is not None and self.job and self.job.ready is None and data.get("ticket") == self.job.ticket and time.monotonic() < self.job.expires:
                self.job.ready = time.monotonic() + 2
                self.wake()
                return {}
            if not ((action == "reserve" and self.offer is not None) or (action == "ble-join" and root)):
                raise ValueError("Wi-Fi setup is not available.")
            if self.job:
                raise ValueError("Another connection attempt is in progress.")
            job = credentials(data)
            self.job = job
            if action == "reserve":
                self.wake()
                return {"ticket": job.ticket}
            job.ready = time.monotonic()
            self.wake()
        if not job.done.wait(95):
            raise ValueError("Wi-Fi setup timed out.")
        if job.error:
            raise ValueError(job.error)
        return {}


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        self.request.settimeout(4)
        try:
            line = self.rfile.readline(MAX_MESSAGE)
            if not line.endswith(b"\n"):
                raise ValueError("Invalid setup request.")
            data = json.loads(line)
            if not isinstance(data, dict):
                raise TypeError("Invalid setup request.")
            _, uid, _ = struct.unpack("3i", self.request.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            result = self.server.broker.handle(data, root=uid == 0)
        except (json.JSONDecodeError, UnicodeError, TimeoutError, TypeError):
            result = {"error": "Invalid setup request."}
        except ValueError as exc:
            result = {"error": str(exc)}
        try:
            self.wfile.write(json.dumps(result).encode() + b"\n")
        except (BrokenPipeError, ConnectionResetError):
            logging.info("Setup client disconnected")


def supervise(backend, hotspot, broker, links, stopping):
    code = setup_code()
    retry = False
    due = time.monotonic() + GRACE
    success_until = 0
    while not stopping.is_set():
        now = time.monotonic()
        with broker.lock:
            job = broker.job
            if job and job.ready is None and now >= job.expires:
                broker.job = job = None
        if job and job.ready is not None and now >= job.ready:
            was_offering = broker.offer is not None
            with broker.lock:
                broker.offer = None
            publish("connecting")
            logging.info("Trying the requested Wi-Fi connection")
            try:
                if was_offering:
                    hotspot.stop()
                try:
                    address = backend.join(job.ssid, job.password, job.security)
                except RuntimeError as exc:
                    logging.warning("Join failed: %s", exc)
                    job.error = "Could not join the network. Check the credentials and try again."
                    retry = True
                    due = time.monotonic() if was_offering else time.monotonic() + GRACE
                    publish()
                else:
                    publish("connected", address=address)
                    success_until = time.monotonic() + 15
                    retry = False
                    job.error = ""
                    logging.info("Wi-Fi connected; profile saved")
            finally:
                job.password = ""
                with broker.lock:
                    broker.job = None
                job.done.set()
            continue

        address = backend.lan_address()
        if address:
            if broker.offer is not None:
                with broker.lock:
                    broker.offer = None
                hotspot.stop()
                logging.info("A local network is available; closing the setup hotspot")
                publish("connected", address=address)
                success_until = now + 15
            retry = False
            due = None
        elif due is None:
            due = now + GRACE
        elif not broker.offer and not job and now >= due:
            networks = backend.networks()
            # Ethernet might have come up while reading the cached scan table.
            if backend.lan_address():
                continue
            logging.info("No usable local network; starting the setup hotspot")
            hotspot.start(code["ssid"], code["password"])
            with broker.lock:
                broker.offer = {"networks": networks, "retry": retry}
            success_until = 0
            publish("setup", retry=retry, **code)
        if broker.offer is not None:
            hotspot.check()
            if not backend.ap_active():
                raise RuntimeError("The setup access point is no longer active")
        if success_until and now >= success_until:
            publish()
            success_until = 0
        # Address notifications wake an idle sign. The periodic check also catches a
        # missed event, a dead portal, or the end of a startup/recovery grace period.
        delay = 5 if broker.offer else 30
        if due is not None and not broker.offer:
            delay = min(delay, max(0.1, due - now))
        if success_until:
            delay = min(delay, max(0.1, success_until - now))
        if job:
            delay = min(delay, max(0.1, (job.ready or job.expires) - now))
        readable, _, _ = select.select([broker.wake_read, links], [], [], delay)
        for sock in readable:
            sock.recv(65536)


class Server(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    STATE.parent.mkdir(parents=True, exist_ok=True)
    publish()
    backend = Backend()
    backend.cleanup()
    remove_rules()
    broker = Broker()
    hotspot = Hotspot(backend)
    stopping = threading.Event()

    def stop(*_):
        stopping.set()
        broker.wake()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    Path(CONTROL).unlink(missing_ok=True)
    with Server(CONTROL, Handler) as server, socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, socket.NETLINK_ROUTE) as links:
        links.bind((0, 0x10 | 0x100))  # RTMGRP_IPV4_IFADDR | RTMGRP_IPV6_IFADDR
        os.chown(CONTROL, 0, grp.getgrnam("www-data").gr_gid)
        os.chmod(CONTROL, 0o660)
        server.broker = broker
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            supervise(backend, hotspot, broker, links, stopping)
        finally:
            server.shutdown()
            publish()
            hotspot.stop()
            Path(CONTROL).unlink(missing_ok=True)


if __name__ == "__main__":
    main()
