"""Third-party requests, downloads and connection failure handling."""

import errno
import logging
import os
import socket
import tempfile
from urllib.error import URLError

import requests
import shared_config
import websocket

UNREACHABLE_ERRNOS = {errno.ECONNREFUSED, errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ENETDOWN, errno.EHOSTDOWN, errno.ETIMEDOUT}


class ServiceUnreachable(requests.ConnectionError):
    """A third-party service could not be reached."""


def is_offline_error(error):
    """True when `error` means a service could not be reached at all."""
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, (requests.ConnectionError, websocket.WebSocketAddressException, websocket.WebSocketTimeoutException, socket.gaierror, ConnectionRefusedError, TimeoutError)):
            return True
        # These libraries already classified the failure (a read timeout or dropped stream reached the server).
        if isinstance(error, (requests.RequestException, websocket.WebSocketException)):
            return False
        if isinstance(error, OSError) and error.errno in UNREACHABLE_ERRNOS:
            return True
        if isinstance(error, URLError) and isinstance(error.reason, BaseException):
            error = error.reason
            continue
        # Only OS-level wrappers (such as skyfield's download IOError) carry a connection failure as their cause;
        # any other exception raised while handling one is a separate bug.
        if not isinstance(error, OSError):
            return False
        error = error.__cause__ or error.__context__
    return False


def failure_reason(error):
    """The innermost cause of a connection failure; it names the host without the request URL, which can carry API keys."""
    while True:
        inner = getattr(error, "reason", None)
        if not isinstance(inner, BaseException) and error.args and isinstance(error.args[0], BaseException):
            inner = error.args[0]
        if not isinstance(inner, BaseException) or inner is error:
            return str(error).split(">: ", 1)[-1]
        error = inner


def log_unreachable(service, error):
    logging.warning("%s unreachable: %s", service, failure_reason(error))


DEFAULT_TIMEOUT = (5, 20)


def get(url, *, session=None, **kwargs):
    """GET with a (connect, read) timeout unless one is given."""
    kwargs.setdefault("timeout", DEFAULT_TIMEOUT)
    return (session or requests).get(url, **kwargs)


def download(service, url, path, **kwargs):
    """Stream `url` into the file at `path`, replacing it only once the whole download has arrived.

    Raises requests.HTTPError for an error status, and InterruptedError when shutdown begins mid-download.
    """
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    temporary = None
    try:
        with get(url, stream=True, **kwargs) as response:
            response.raise_for_status()
            logging.info("Downloading %s from %s", os.path.basename(path), service)
            with tempfile.NamedTemporaryFile(dir=directory, prefix=".download-", delete=False) as destination:
                temporary = destination.name
                for chunk in response.iter_content(65536):
                    if shared_config.shutdown_in_progress():
                        raise InterruptedError(f"{service} download interrupted by shutdown")
                    destination.write(chunk)
        os.chmod(temporary, 0o644)
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None and os.path.exists(temporary):
            os.unlink(temporary)


def retry_delay(failures, base, cap, max_doublings=5):
    """Capped exponential backoff for the nth consecutive failure: base, 2x base, 4x base, ... at most cap."""
    return min(cap, base * 2 ** min(failures - 1, max_doublings))
