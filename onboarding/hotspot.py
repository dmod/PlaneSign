"""Network services for the setup interface. Never share or forward the host's LAN."""

import os
import pwd
import socket
import subprocess
import sys
import time
from pathlib import Path

from onboarding_client import GATEWAY, PORT

TABLE = "planesign_setup"
RULES = f"""
table inet {TABLE} {{
    chain captive {{
        type nat hook prerouting priority -110; policy accept;
        iifname "wlan0" meta nfproto ipv4 tcp dport 80 redirect to :{PORT}
    }}
    chain guests {{
        type filter hook input priority -100; policy accept;
        iifname != {{ "lo", "wlan0" }} ip daddr {GATEWAY} drop
        iifname "wlan0" udp sport 68 udp dport 67 accept
        iifname "wlan0" ip daddr {GATEWAY} udp dport 53 accept
        iifname "wlan0" ip daddr {GATEWAY} tcp dport {{ 53, {PORT} }} accept
        iifname "wlan0" drop
    }}
    chain no_forward {{
        type filter hook forward priority -100; policy accept;
        iifname "wlan0" drop
        oifname "wlan0" drop
    }}
}}
"""


def remove_rules():
    tables = subprocess.check_output(["nft", "list", "tables"], text=True, timeout=5)
    if f"table inet {TABLE}" in tables.splitlines():
        subprocess.run(["nft", "delete", "table", "inet", TABLE], check=True, timeout=5)


class Hotspot:
    def __init__(self, backend):
        self.backend = backend
        self.children = []

    def start(self, ssid, password):
        # Fail closed: guests must never see nginx, SSH, the API, or Docker-published ports.
        subprocess.run(["nft", "-f", "-"], input=RULES, text=True, check=True, timeout=5)
        try:
            self.backend.start_ap(ssid, password)
            self.children.append(
                subprocess.Popen(
                    [
                        "dnsmasq",
                        "--keep-in-foreground",
                        "--conf-file=/dev/null",
                        "--pid-file=",
                        "--user=nobody",
                        "--bind-interfaces",
                        "--except-interface=lo",
                        "--interface=wlan0",
                        f"--listen-address={GATEWAY}",
                        "--no-hosts",
                        "--no-resolv",
                        "--local=/#/",
                        f"--address=/#/{GATEWAY}",
                        "--no-ping",
                        "--leasefile-ro",
                        "--dhcp-range=10.42.0.10,10.42.0.100,255.255.255.0,10m",
                        f"--dhcp-option=3,{GATEWAY}",
                        f"--dhcp-option=6,{GATEWAY}",
                    ]
                )
            )
            user = pwd.getpwnam("www-data")
            self.children.append(subprocess.Popen([sys.executable, "-B", str(Path(__file__).with_name("portal.py"))], user=user.pw_uid, group=user.pw_gid, extra_groups=[], cwd="/", env={"PATH": os.defpath}))
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                self.check()
                try:
                    with socket.create_connection((GATEWAY, PORT), timeout=0.25):
                        return
                except ConnectionRefusedError:
                    time.sleep(0.1)
            raise RuntimeError("The setup page did not start")
        except BaseException:
            self.stop()
            raise

    def check(self):
        if any(child.poll() is not None for child in self.children):
            raise RuntimeError("A setup network service exited unexpectedly")

    def stop(self):
        for child in self.children:
            child.terminate()
        for child in self.children:
            try:
                child.wait(timeout=3)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
        self.children.clear()
        self.backend.stop_ap()
        remove_rules()
