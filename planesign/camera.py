"""Free Sketch's camera: live video from a phone, shrunk to 128x32 in the browser and streamed to the sign.

The web UI sends each frame as one binary WebSocket message of raw RGB bytes. nginx proxies
/api/camera/stream to serve_camera_stream(), which runs in the API process and writes each frame into
Free Sketch's pixel buffer, so the FREE_SKETCH handler shows it and the last frame stays on the sketch
when the camera stops.
"""

import http
import logging
import threading
import time
from urllib.parse import urlsplit

import shared_config
from modes import DisplayMode
from websockets.exceptions import ConnectionClosed
from websockets.sync.server import serve

FRAME_BYTES = 128 * 32 * 3

# A phone connects right after the page asks the API to switch to FREE_SKETCH; give that switch time to land.
MODE_GRACE_SECONDS = 3.0

# Close codes the web UI tells apart (4000-4999 are free for applications).
CLOSE_TAKEN_OVER = 4000
CLOSE_NOT_SKETCH = 4001

_lock = threading.Lock()
_active = None


def in_sketch_mode():
    return shared_config.shared_mode.value == DisplayMode.FREE_SKETCH.value


def _hostname(value):
    try:
        return urlsplit(value if "//" in value else "//" + value).hostname
    except ValueError:
        return None


def _check_origin(connection, request):
    # Browsers send Origin on every WebSocket, so this stops other websites from streaming to the sign.
    # nginx forwards $host, which has no port, so compare hostnames only.
    origin = request.headers.get("Origin")
    if origin is not None and _hostname(origin) != _hostname(request.headers.get("Host", "")):
        return connection.respond(http.HTTPStatus.FORBIDDEN, "Cross-origin camera streams are not allowed\n")
    return None


def _wait_for_sketch_mode(websocket):
    """Whether the sign is in FREE_SKETCH, waiting up to MODE_GRACE_SECONDS for it."""
    deadline = time.monotonic() + MODE_GRACE_SECONDS
    while not in_sketch_mode() and time.monotonic() < deadline and not shared_config.shared_shutdown_event.is_set():
        # Keep reading: unread frames fill max_queue and TCP, and a blocked phone never answers close().
        try:
            websocket.recv(timeout=0.05)
        except TimeoutError:
            pass
    return in_sketch_mode()


def _handle_stream(websocket):
    global _active

    # remote_address raises once the socket is closed, so keep it for the log lines.
    peer = websocket.remote_address
    try:
        if not _wait_for_sketch_mode(websocket):
            websocket.close(CLOSE_NOT_SKETCH, "The sign is not in Free Sketch")
            return
    except ConnectionClosed:
        return

    with _lock:
        previous, _active = _active, websocket
    # The previous phone's handler notices within one recv timeout and closes it with CLOSE_TAKEN_OVER.
    logging.info("Camera stream %s %s", "taken over by" if previous is not None else "started from", peer)

    try:
        while True:
            if shared_config.shared_shutdown_event.is_set():
                websocket.close(1001, "The sign is shutting down")
                return
            if _active is not websocket:
                websocket.close(CLOSE_TAKEN_OVER, "Another device took over the camera")
                return
            if not in_sketch_mode():
                websocket.close(CLOSE_NOT_SKETCH, "The sign left Free Sketch")
                return
            try:
                message = websocket.recv(timeout=0.5)
            except TimeoutError:
                continue
            if isinstance(message, bytes) and len(message) == FRAME_BYTES:
                with _lock:
                    if _active is websocket:
                        with shared_config.free_sketch_pixels.get_lock():
                            shared_config.free_sketch_pixels.get_obj()[:] = message
    except ConnectionClosed:
        pass
    finally:
        with _lock:
            if _active is websocket:
                _active = None
                logging.info("Camera stream from %s ended", peer)


def serve_camera_stream():
    """Start the camera's WebSocket server on a daemon thread and return it; call shutdown() to stop it."""
    # Only nginx connects: a page loaded over HTTPS may only open wss:// on its own origin.
    server = serve(_handle_stream, "127.0.0.1", shared_config.camera_port, process_request=_check_origin, compression=None, max_size=FRAME_BYTES, max_queue=2)
    threading.Thread(target=server.serve_forever, name="CameraStream", daemon=True).start()
    logging.info(f"Camera stream listening on 127.0.0.1:{shared_config.camera_port}")
    return server
