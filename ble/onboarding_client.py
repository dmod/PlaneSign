"""Local protocol shared by the BLE worker and the unprivileged setup page."""

import json
import socket

CONTROL = "/run/planesign-onboarding/control.sock"
GATEWAY = "10.42.0.1"
PORT = 5080
MAX_MESSAGE = 8192
# A crowded scan can exceed the limit for individual setup requests.
MAX_NETWORK_LIST = 256 * 1024


def request_setup(action, *, timeout=4, **values):
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(timeout)
        sock.connect(CONTROL)
        sock.sendall(json.dumps({"action": action, **values}).encode() + b"\n")
        with sock.makefile("rb") as stream:
            response = json.loads(stream.readline(MAX_NETWORK_LIST if action == "networks" else MAX_MESSAGE))
    if "error" in response:
        raise ValueError(response["error"])
    return response
