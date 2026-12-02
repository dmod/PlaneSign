"""RDS (RBDS in North America) decoding from the FM discriminator output, in plain numpy.

RDS is a 1187.5 bit/s stream on a suppressed 57 kHz subcarrier (three times the 19 kHz stereo pilot). Each
bit is differentially encoded, then sent as a biphase symbol (a half-bit pulse and its inverse). Bits form
26-bit blocks: 16 data bits and a 10-bit CRC to which an offset word is added, so the CRC remainder of a good
block names its position (A, B, C, C' or D) in a 4-block group.

Chain, per block of 256 kS/s MPX: mix 57 kHz to baseband -> two low-pass stages to 16 kS/s -> carrier phase
from the squared signal (BPSK) -> biphase matched filter -> bit timing from the bit-rate component of its
magnitude -> differential decoding -> block sync on the offset words -> groups. Station names (PS),
RadioText (RT) and the programme type (PTY). The PI code only tells stations apart: its RBDS call-letter
encoding is unreliable, because stations keep codes after changing call signs (102.7 WQSR sends KDIR's)."""

import math

import numpy as np
from fm_demod import MID_RATE, Decimator, lowpass

SUBCARRIER_HZ = 57_000
BIT_RATE = 1187.5
RATE = MID_RATE // 16  # after both low-pass stages
SAMPLES_PER_BIT = RATE / BIT_RATE

# 57/256 of the sample rate, so one period of the mixer is exactly 256 samples.
_MIXER_PERIOD = MID_RATE // math.gcd(MID_RATE, SUBCARRIER_HZ)
_MIXER = np.exp(-2j * np.pi * SUBCARRIER_HZ / MID_RATE * np.arange(_MIXER_PERIOD)).astype(np.complex64)

# Generator x^10 + x^8 + x^7 + x^5 + x^4 + x^3 + 1. A good block's remainder is its offset word.
_POLY = 0x5B9
OFFSETS = {0x0FC: "A", 0x198: "B", 0x168: "C", 0x350: "C'", 0x1B4: "D"}
NEXT = {"A": "B", "B": "C", "C": "D", "C'": "D", "D": "A"}
# Block sync is dropped after this many bad blocks in the last SYNC_WINDOW, or after SLIP_RUN bad blocks in
# a row: a bit slip makes every following block bad, while noise on a usable signal rarely does.
SYNC_WINDOW = 50
SYNC_LOSS = 25
SLIP_RUN = 6

# RBDS programme types (North America), which differ from European RDS.
PTY_NAMES = (
    "",
    "News",
    "Information",
    "Sports",
    "Talk",
    "Rock",
    "Classic Rock",
    "Adult Hits",
    "Soft Rock",
    "Top 40",
    "Country",
    "Oldies",
    "Soft",
    "Nostalgia",
    "Jazz",
    "Classical",
    "R&B",
    "Soft R&B",
    "Language",
    "Religious Music",
    "Religious Talk",
    "Personality",
    "Public",
    "College",
    "Spanish Talk",
    "Spanish Music",
    "Hip Hop",
    "",
    "",
    "Weather",
    "Emergency Test",
    "Emergency",
)


def _remainder(block):
    for bit in range(25, 9, -1):
        if block & (1 << bit):
            block ^= _POLY << (bit - 10)
    return block


def _char(code):
    # The RDS character set matches ASCII from 0x20 to 0x7D; the rest are accented letters and symbols.
    return chr(code) if 0x20 <= code <= 0x7D else " "


class Text:
    """A PS name or RadioText, sent a few characters (a segment) at a time. Stations change their PS every
    few seconds, often mid-cycle, so a new text is published only once every segment has arrived
    `confirmations` times unchanged; a segment that changes after arriving starts the text over. Until
    then the previous text stays, instead of a mix of the old and new ones."""

    def __init__(self, length, size, confirmations, text=""):
        self.codes = [None] * length
        self.size = size
        self.confirmations = confirmations
        self.seen = {}  # segment -> times received unchanged in the current text
        self.text = text

    def receive(self, segment, codes, length=None, size=None):
        size = size or self.size
        length = length or len(self.codes)
        start = segment * size
        if start + size > length:
            return
        if self.codes[start : start + size] == codes and segment in self.seen:
            self.seen[segment] += 1
        else:
            if segment in self.seen:
                self.seen = {}
            self.codes[start : start + size] = codes
            self.seen[segment] = 1
        end = self._end(length)
        # RadioText ends at a carriage return, so only the segments before it have to arrive.
        if all(self.seen.get(number, 0) >= self.confirmations for number in range(-(-end // size))):
            self.text = " ".join("".join(_char(code) for code in self.codes[:end]).split())

    def _end(self, length):
        codes = self.codes[:length]
        return codes.index(0x0D) if 0x0D in codes else length


class RdsDecoder:
    def __init__(self):
        self.mix_index = 0
        self.stage1 = [Decimator(lowpass(48, 4e3, MID_RATE), 8) for _ in range(2)]
        self.stage2 = [Decimator(lowpass(80, 2.4e3, MID_RATE // 8), 2) for _ in range(2)]
        self.carrier = 0j
        self.carrier_phase = 0.0
        half = SAMPLES_PER_BIT / 2
        self.template = np.where(np.arange(round(SAMPLES_PER_BIT)) + 0.5 < half, 1.0, -1.0).astype(np.float32)
        self.tail = np.zeros(len(self.template) - 1, np.float32)
        self.count = 0  # samples at RATE received so far
        self.clock = 0j
        self.next_bit = None
        self.last_y = 0.0
        self.previous_bit = 0
        # Block sync
        self.register = 0
        self.bits_seen = 0
        self.synced = False
        self.expect = None
        self.bits_to_block = 0
        self.last_found = None  # (bit count, block name) of the last good block while searching
        self.recent = []
        self.group = {}
        # Decoded data
        self.pi = None
        self.pty = None
        self.ps = Text(8, 2, confirmations=2)
        self.rt = Text(64, 4, confirmations=1)
        self.rt_flag = None
        self.good_blocks = 0
        self.bad_blocks = 0

    def __call__(self, mpx):
        """Feed one block of 256 kS/s discriminator output."""
        index = (self.mix_index + np.arange(len(mpx))) % _MIXER_PERIOD
        self.mix_index = (self.mix_index + len(mpx)) % _MIXER_PERIOD
        mixed = mpx * _MIXER[index]
        i = self.stage2[0](self.stage1[0](mixed.real.astype(np.float32)))
        q = self.stage2[1](self.stage1[1](mixed.imag.astype(np.float32)))
        if not len(i):
            return
        baseband = i + 1j * q

        # BPSK: squaring removes the data and leaves twice the carrier phase. Keep the halved phase
        # continuous, so the pi ambiguity never flips the bit polarity mid-stream.
        self.carrier = 0.7 * self.carrier + np.sum(baseband * baseband)
        phase = np.angle(self.carrier) / 2
        phase += np.pi * round((self.carrier_phase - phase) / np.pi)
        self.carrier_phase = phase
        signal = (baseband * np.exp(-1j * phase)).real.astype(np.float32)

        # Biphase matched filter; y[n] belongs to global sample start + n.
        start = self.count - len(self.tail)
        series = np.concatenate([self.tail, signal])
        self.tail = series[len(series) - len(self.tail) :]
        self.count += len(signal)
        y = np.correlate(series, self.template, "valid")
        # Keep the previous block's last output, so a bit that falls between two blocks is interpolated, not skipped.
        y = np.concatenate([[self.last_y], y]) if self.next_bit is not None else y
        start -= 1 if self.next_bit is not None else 0
        self.last_y = y[-1]

        # Bit timing: the phase of the bit-rate component of |y| marks where its peaks fall. The sum's angle
        # is -2 pi peak / T; the other sign samples the mirror image, which is half a bit off for some stations.
        positions = start + np.arange(len(y))
        self.clock = 0.8 * self.clock + np.sum(np.abs(y) * np.exp(-2j * np.pi * positions / SAMPLES_PER_BIT))
        peak = (-np.angle(self.clock) / (2 * np.pi) * SAMPLES_PER_BIT) % SAMPLES_PER_BIT
        if self.next_bit is None:
            self.next_bit = start + (peak - start) % SAMPLES_PER_BIT
        else:
            drift = (peak - self.next_bit) % SAMPLES_PER_BIT
            self.next_bit += drift - SAMPLES_PER_BIT if drift > SAMPLES_PER_BIT / 2 else drift
        while self.next_bit < start + len(y) - 1:
            if self.next_bit >= start:
                at = self.next_bit - start
                whole = int(at)
                value = y[whole] + (y[whole + 1] - y[whole]) * (at - whole)
                bit = 1 if value > 0 else 0
                self._bit(bit ^ self.previous_bit)
                self.previous_bit = bit
            self.next_bit += SAMPLES_PER_BIT

    def _bit(self, bit):
        self.register = ((self.register << 1) | bit) & 0x3FFFFFF
        self.bits_seen += 1
        if not self.synced:
            name = OFFSETS.get(_remainder(self.register))
            if name is None or self.bits_seen < 26:
                return
            # Two good blocks 26 bits apart, in group order, are a reliable sync.
            if self.last_found and self.bits_seen - self.last_found[0] == 26 and NEXT[self.last_found[1]] == name.replace("'", ""):
                self.synced = True
                self.recent = []
                self.group = {}
                self.expect = name
                self.bits_to_block = 0
            else:
                self.last_found = (self.bits_seen, name)
                return
        else:
            self.bits_to_block -= 1
            if self.bits_to_block > 0:
                return
        self.bits_to_block = 26
        self._block(self.register >> 10, _remainder(self.register))

    def _block(self, data, remainder):
        expected = self.expect
        name = OFFSETS.get(remainder)
        good = name == expected or (expected == "C" and name == "C'")
        self.recent = (self.recent + [good])[-SYNC_WINDOW:]
        if good:
            self.good_blocks += 1
            self.group[name.replace("'", "")] = (name, data)
        else:
            self.bad_blocks += 1
        if expected == "D":
            self._group(self.group)
            self.group = {}
        self.expect = NEXT["C" if expected == "C'" else expected]
        if self.recent.count(False) >= SYNC_LOSS or (len(self.recent) >= SLIP_RUN and not any(self.recent[-SLIP_RUN:])):
            self.synced = False
            self.last_found = None

    def _group(self, group):
        if "A" in group:
            if self.pi is not None and group["A"][1] != self.pi:
                # Another station: drop the texts rather than mix them with this one's.
                self.ps, self.rt, self.rt_flag, self.pty = Text(8, 2, 2), Text(64, 4, 1), None, None
            self.pi = group["A"][1]
        if "B" not in group:
            return
        b = group["B"][1]
        group_type, version_b = b >> 12, (b >> 11) & 1
        self.pty = (b >> 5) & 31
        d = group.get("D", (None, None))[1]
        c = group.get("C", (None, None))
        if group_type == 0 and d is not None:
            self.ps.receive(b & 3, [d >> 8, d & 0xFF])
        elif group_type == 2:
            flag = (b >> 4) & 1
            if flag != self.rt_flag:
                # The A/B flag toggles when a station starts a new text; the old one may linger meanwhile.
                self.rt = Text(64, 4, 1, self.rt.text)
                self.rt_flag = flag
            if version_b:
                if d is not None:
                    self.rt.receive(b & 15, [d >> 8, d & 0xFF], length=32, size=2)
            elif d is not None and c[0] == "C":
                self.rt.receive(b & 15, [c[1] >> 8, c[1] & 0xFF, d >> 8, d & 0xFF])

    def snapshot(self):
        """What the display needs: empty strings until the station's data has arrived."""
        return {"synced": self.synced, "pi": self.pi, "ps": self.ps.text, "rt": self.rt.text, "pty": PTY_NAMES[self.pty] if self.pty is not None else ""}
