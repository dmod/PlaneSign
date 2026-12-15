"""Transient display overlay; the Pi publishes QR state, never home network credentials."""

import ipaddress
import json
import logging
import os
import re
import time
from pathlib import Path

from rgbmatrix import graphics

# Older host services publish only the address.
CONNECTED_TITLES = {None: "Network connected", "wifi": "Wi-Fi connected", "ethernet": "Ethernet connected"}


class SetupDisplay:
    def __init__(self):
        self.path = Path(os.environ.get("PLANESIGN_ONBOARDING_STATE", "/run/planesign-onboarding/display/state.json"))
        self.next_check = 0
        self.stamp = None
        self.state = None

    def read(self):
        now = time.monotonic()
        if now >= self.next_check:
            self.next_check = now + 0.5
            try:
                stamp = self.path.stat().st_mtime_ns
                if stamp != self.stamp:
                    self.stamp = stamp
                    state = json.loads(self.path.read_bytes())
                    if not isinstance(state, dict) or state.get("phase") not in ("setup", "connecting", "connected"):
                        raise ValueError("invalid phase")
                    if state["phase"] == "setup":
                        # The display image and the host service update independently.
                        ssid = state.get("ssid")
                        if not isinstance(ssid, str) or not re.fullmatch(r"(PlaneSign-|PS)[A-Z2-9]{4}", ssid):
                            raise ValueError("invalid setup network")
                        size = 29 if ssid.startswith("PlaneSign-") else 25
                        rows = state.get("qr")
                        if not isinstance(rows, list) or len(rows) != size or not all(isinstance(row, str) and len(row) == size and set(row) <= {"0", "1"} for row in rows):
                            raise ValueError("invalid QR geometry")
                        password = state.get("password")
                        if not isinstance(password, str) or not re.fullmatch(r"[A-Z2-9]{8}", password):
                            raise ValueError("invalid setup code")
                    if state["phase"] == "connected":
                        if state.get("connection") not in CONNECTED_TITLES:
                            raise ValueError("invalid connection type")
                        if not isinstance(state.get("address"), str):
                            raise ValueError("invalid LAN address")
                        ipaddress.ip_address(state["address"])
                    self.state = state
            except FileNotFoundError:
                self.state = self.stamp = None
            except OSError as exc:
                if self.stamp != "unreadable":
                    logging.warning("Cannot read Wi-Fi setup display state: %s", exc)
                self.stamp = "unreadable"
                self.state = None
            except (ValueError, TypeError, KeyError) as exc:
                logging.warning("Ignoring invalid Wi-Fi setup display state (%s)", type(exc).__name__)
                self.state = None
        return self.state


def draw(sign, state):
    sign.canvas.Clear()
    white = graphics.Color(255, 255, 255)
    accent = graphics.Color(110, 220, 220)
    if state["phase"] == "setup":
        # Keep four white columns on either side. Give the two top finder
        # patterns the extra row when only three white rows fit on the panel.
        rows = state["qr"]
        legacy = len(rows) == 25
        for y in range(32):
            graphics.DrawLine(sign.canvas, 0, y, len(rows) + 7, y, white)
        for y, row in enumerate(rows, 3 if legacy else 2):
            for x, bit in enumerate(row, 4):
                if bit == "1":
                    sign.canvas.SetPixel(x, y, 0, 0, 0)
        name = f"Wi-Fi: {state['ssid']}" if legacy else state["ssid"]
        lines = ("Retry: scan again" if state.get("retry") else "Scan for Wi-Fi", name, f"Key: {state['password']}", "http://10.42.0.1")
        for i, line in enumerate(lines):
            graphics.DrawText(sign.canvas, sign.font57, 40, 7 + 8 * i, accent if i == 0 else white, line)
    else:
        connected = state["phase"] == "connected"
        title = CONNECTED_TITLES[state.get("connection")] if connected else "Connecting..."
        graphics.DrawText(sign.canvas, sign.fontbig, 3, 13, accent, title)
        address = state.get("address", "")
        if connected and len(address) > 24:
            graphics.DrawText(sign.canvas, sign.font46, 3, 22, white, address[:30])
            graphics.DrawText(sign.canvas, sign.font46, 3, 30, white, address[30:])
        else:
            graphics.DrawText(sign.canvas, sign.font57, 3, 27, white, address if connected else "Joining your network")
    sign.canvas = sign.matrix.SwapOnVSync(sign.canvas)
