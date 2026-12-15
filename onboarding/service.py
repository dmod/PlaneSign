"""Host-side Wi-Fi onboarding. Only the main thread touches NetworkManager or the firewall."""

import grp
import json
import logging
import os
import secrets
import select
import shutil
import signal
import socket
import socketserver
import struct
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import qrcode
from hotspot import Hotspot, remove_rules
from nm_backend import Backend, validate_wifi_credentials
from onboarding_client import CONTROL, MAX_MESSAGE

STATE = Path(CONTROL).parent / "display/state.json"
GRACE = 20
CONFIRMATION_SECONDS = 6
CONTAINER = "PlaneSignRuntime"


def publish(phase=None, **data):
    if not phase:
        STATE.unlink(missing_ok=True)
        return
    with tempfile.NamedTemporaryFile(mode="w", dir=STATE.parent, delete=False) as out:
        json.dump({"phase": phase, **data}, out)
    os.replace(out.name, STATE)


def setup_code():
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    ssid = "PlaneSign-" + "".join(secrets.choice(alphabet) for _ in range(4))
    password = "".join(secrets.choice(alphabet) for _ in range(8))
    # The branded Wi-Fi payload is 40 bytes. Version 3-M fits 42 bytes in 29 rows.
    qr = qrcode.QRCode(version=3, error_correction=qrcode.constants.ERROR_CORRECT_M, border=0)
    qr.add_data(f"WIFI:T:WPA;S:{ssid};P:{password};;", optimize=0)
    qr.make(fit=False)
    return {"ssid": ssid, "password": password, "qr": ["".join("1" if bit else "0" for bit in row) for row in qr.get_matrix()]}


def restart_after_setup():
    """Docker only copies the host's DNS settings into a host-network container at startup."""
    if not shutil.which("docker"):
        return  # Classic install.
    try:
        running = subprocess.run(["docker", "ps", "--filter", "status=running", "--format", "{{.Names}}"], check=True, capture_output=True, text=True, timeout=15)
        if CONTAINER not in running.stdout.splitlines():
            return  # docker restart would also start a deliberately stopped sign.
        logging.info("Restarting %s after network setup to refresh DNS", CONTAINER)
        subprocess.run(["docker", "restart", CONTAINER], check=True, capture_output=True, text=True, timeout=180)
    except subprocess.CalledProcessError as exc:
        logging.warning("docker %s failed after network setup: %s", exc.cmd[1], exc.stderr.strip())
    except (OSError, subprocess.SubprocessError) as exc:
        logging.warning("Could not restart %s after network setup: %s", CONTAINER, exc)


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
    validate_wifi_credentials(ssid, password, security)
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
                    publish("connected", address=address, connection="wifi")
                    success_until = time.monotonic() + CONFIRMATION_SECONDS
                    retry = False
                    job.error = ""
                    logging.info("Wi-Fi connected; profile saved")
            finally:
                job.password = ""
                with broker.lock:
                    broker.job = None
                job.done.set()
            continue

        lan = backend.lan_connection()
        if lan:
            if broker.offer is not None:
                with broker.lock:
                    broker.offer = None
                hotspot.stop()
                logging.info("A local network is available; closing the setup hotspot")
                address, connection = lan
                publish("connected", address=address, connection=connection)
                now = time.monotonic()
                success_until = now + CONFIRMATION_SECONDS
            retry = False
            due = None
        elif due is None:
            due = now + GRACE
        elif not broker.offer and not job and now >= due:
            if not backend.prepare_wifi():
                # Give NetworkManager a chance to scan and rejoin a saved network first.
                due = time.monotonic() + GRACE
                continue
            networks = backend.networks()
            # Ethernet might have come up while reading the cached scan table.
            if backend.lan_connection():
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
            threading.Thread(target=restart_after_setup, daemon=True).start()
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
