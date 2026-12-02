"""Client for an rtl_tcp server (osmocom rtl-sdr's network IQ server, or anything that speaks its RTL0 protocol).

The server sends a 12-byte header (b"RTL0", tuner type, number of tuner gain steps) and then unsigned 8-bit
interleaved I/Q at the sample rate the client asks for. Commands are 5 bytes: a command byte and a big-endian
uint32. The server never acknowledges them, so a client cannot tell when a retune reaches the stream.

rtl_tcp serves one client at a time. A second client's connection still succeeds, because it sits in the
listen backlog, but the header never arrives; a header timeout therefore means another client holds the SDR."""

import socket
import struct
import time
import urllib.parse

import numpy as np

DEFAULT_PORT = 1234

SET_FREQUENCY = 0x01
SET_SAMPLE_RATE = 0x02
SET_GAIN_MODE = 0x03  # 0 tuner AGC, 1 manual
SET_FREQUENCY_CORRECTION = 0x05
SET_AGC_MODE = 0x08  # the RTL2832's own digital AGC
SET_GAIN_BY_INDEX = 0x0D

TUNERS = {1: "E4000", 2: "FC0012", 3: "FC0013", 4: "FC2580", 5: "R820T", 6: "R828D"}

MDNS_GROUP = ("224.0.0.251", 5353)


class RtlTcpError(ConnectionError):
    pass


class ServerBusy(RtlTcpError):
    """Connected, but no header arrived: rtl_tcp is serving another client."""


class NotRtlTcp(RtlTcpError):
    """Something answered, but not with rtl_tcp's RTL0 header."""


def parse_server(value):
    """(host, port) from 'host', 'host:port' or '[ipv6]:port'. Raises ValueError for anything else."""
    value = value.strip()
    if not value:
        raise ValueError("no server set")
    if "/" in value or "@" in value or any(c.isspace() for c in value):
        raise ValueError("use host or host:port")
    parts = urllib.parse.urlsplit("//" + value)
    try:
        port = parts.port
    except ValueError:
        port = 0
    if not parts.hostname:
        raise ValueError("use host or host:port")
    if port == 0 or (port is None and parts.netloc.endswith(":")):
        raise ValueError("the port must be a number from 1 to 65535")
    return parts.hostname, port or DEFAULT_PORT


def resolve(host, timeout=2.0):
    """IPv4/IPv6 address for host. Falls back to one multicast DNS query for .local names, because the
    Docker image has no mDNS resolver (nss-mdns) even though the container shares the host's network."""
    try:
        return socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)[0][4][0]
    except socket.gaierror:
        if not host.lower().rstrip(".").endswith(".local"):
            raise
    address = _mdns_lookup(host, timeout)
    if address is None:
        raise socket.gaierror(socket.EAI_NONAME, f"{host} did not answer an mDNS query")
    return address


def _mdns_lookup(host, timeout):
    labels = b"".join(bytes([len(label)]) + label.encode("idna") for label in host.rstrip(".").split(".")) + b"\0"
    # One A question with the unicast-response bit set, so the answer comes straight back to this socket.
    query = struct.pack(">6H", 0, 0, 1, 0, 0, 0) + labels + struct.pack(">HH", 1, 0x8001)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.sendto(query, MDNS_GROUP)
        deadline = time.monotonic() + timeout
        while (remaining := deadline - time.monotonic()) > 0:
            sock.settimeout(remaining)
            try:
                packet = sock.recv(1500)
            except TimeoutError:
                return None
            try:
                address = _mdns_answer(packet, labels)
            except (IndexError, struct.error):
                continue
            if address:
                return address
    return None


def _mdns_answer(packet, labels):
    """The A record for `labels` in an mDNS response, or None."""

    def read_name(offset):
        name = b""
        jumped = None
        for _ in range(64):
            length = packet[offset]
            if length & 0xC0 == 0xC0:
                jumped = jumped or offset + 2
                offset = ((length & 0x3F) << 8) | packet[offset + 1]
                continue
            if length == 0:
                return name + b"\0", jumped or offset + 1
            name += packet[offset : offset + length + 1]
            offset += length + 1
        raise IndexError("name loop")

    flags, questions, answers, authority, additional = struct.unpack(">5H", packet[2:12])
    if not flags & 0x8000:
        return None
    offset = 12
    for _ in range(questions):
        offset = read_name(offset)[1] + 4
    for _ in range(answers + authority + additional):
        name, offset = read_name(offset)
        rtype, _, _, length = struct.unpack(">HHIH", packet[offset : offset + 10])
        offset += 10
        if rtype == 1 and length == 4 and name.lower() == labels.lower():
            return socket.inet_ntoa(packet[offset : offset + 4])
        offset += length
    return None


class RtlTcpClient:
    def __init__(self, host, port, timeout=5.0):
        self.sock = socket.create_connection((resolve(host), port), timeout=timeout)
        try:
            # A small receive buffer keeps the IQ backlog, and so the delay before a retune is heard, short.
            # It still covers ~125 ms of Wi-Fi stalls at 1.024 MS/s.
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 256 * 1024)
            try:
                header = self._read_exact(12)
            except TimeoutError as error:
                raise ServerBusy("connected, but no rtl_tcp header arrived; another client may be using the SDR") from error
            if header[:4] != b"RTL0":
                raise NotRtlTcp("the server did not send an rtl_tcp header")
            tuner, self.gain_steps = struct.unpack(">II", header[4:])
            self.tuner = TUNERS.get(tuner, "unknown tuner")
        except BaseException:
            self.sock.close()
            raise

    def command(self, command, value):
        self.sock.sendall(struct.pack(">BI", command, value & 0xFFFFFFFF))

    def set_frequency(self, hz):
        self.command(SET_FREQUENCY, int(hz))

    def set_sample_rate(self, rate):
        self.command(SET_SAMPLE_RATE, int(rate))

    def set_manual_gain(self, index):
        """Fix the tuner gain at one of its gain steps (0 is the lowest) and turn off both AGCs."""
        self.command(SET_GAIN_MODE, 1)
        self.command(SET_AGC_MODE, 0)
        self.command(SET_GAIN_BY_INDEX, index)

    def set_gain_index(self, index):
        self.command(SET_GAIN_BY_INDEX, index)

    def read_samples(self, count):
        """The next `count` raw I/Q pairs as a uint8 array of 2 * count bytes."""
        return np.frombuffer(self._read_exact(2 * count), dtype=np.uint8)

    def _read_exact(self, size):
        buffer = bytearray(size)
        view = memoryview(buffer)
        received = 0
        while received < size:
            count = self.sock.recv_into(view[received:])
            if not count:
                raise RtlTcpError("the rtl_tcp server closed the connection")
            received += count
        return buffer

    def close(self):
        self.sock.close()
