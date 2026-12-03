"""The API process's WebSocket server, for the web UI's live streams: Free Sketch's camera (camera.py) and the
live mic (mic_stream.py). Flask serves no WebSockets, so nginx proxies each stream's path here, to
127.0.0.1:camera_port, and the server routes on that path."""

import http
import logging
import threading
from urllib.parse import urlsplit

import camera
import mic_stream
import shared_config
from websockets.sync.server import serve

ROUTES = {"/api/camera/stream": camera.handle_stream, "/api/mic/stream": mic_stream.handle_stream}


def _hostname(value):
    try:
        return urlsplit(value if "//" in value else "//" + value).hostname
    except ValueError:
        return None


def _path(request):
    return urlsplit(request.path).path


def _check_request(connection, request):
    # Browsers send Origin on every WebSocket, so this stops other websites from streaming to the sign.
    # nginx forwards $host, which has no port, so compare hostnames only.
    origin = request.headers.get("Origin")
    if origin is not None and _hostname(origin) != _hostname(request.headers.get("Host", "")):
        return connection.respond(http.HTTPStatus.FORBIDDEN, "Cross-origin streams are not allowed\n")
    if _path(request) not in ROUTES:
        return connection.respond(http.HTTPStatus.NOT_FOUND, "No such stream\n")
    return None


def _route(websocket):
    ROUTES[_path(websocket.request)](websocket)


def serve_streams():
    """Start the server on a daemon thread and return it; call shutdown() to stop it."""
    # Only nginx connects: a page loaded over HTTPS may only open wss:// on its own origin.
    # max_queue is small so a stalled reader pushes back on the phone, which then drops audio or frames
    # instead of queueing stale ones.
    server = serve(_route, "127.0.0.1", shared_config.camera_port, process_request=_check_request, compression=None, max_size=max(camera.FRAME_BYTES, mic_stream.MAX_MESSAGE_BYTES), max_queue=2)
    threading.Thread(target=server.serve_forever, name="StreamServer", daemon=True).start()
    logging.info(f"Camera and live mic streams listening on 127.0.0.1:{shared_config.camera_port}")
    return server
