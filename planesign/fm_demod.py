"""Wideband FM (broadcast) demodulation of rtl_tcp's 8-bit I/Q in plain numpy.

1.024 MS/s I/Q -> channel filter, decimate 4 -> 256 kS/s -> FM discriminator -> 75 us de-emphasis, 15 kHz
low-pass, decimate 5 -> 51.2 kHz mono. ALSA's plug layer resamples that to the speaker. Every filter keeps
its history between blocks, so block boundaries are inaudible. FIR filters are evaluated only at the
outputs that are kept, as BLAS matrix products, which is what makes this fast enough on a Pi 4 (about 13%
of one core) without scipy."""

import numpy as np

IQ_RATE = 1_024_000
MID_RATE = 256_000
AUDIO_DECIMATION = 5
AUDIO_RATE = MID_RATE // AUDIO_DECIMATION
DEEMPHASIS_SECONDS = 75e-6  # the Americas and South Korea; elsewhere 50 us
MAX_DEVIATION = 75e3

SPECTRUM_COLUMNS = 128
SPECTRUM_FFT = 1024
SPECTRUM_SEGMENTS = 4
COLUMN_HZ = IQ_RATE / SPECTRUM_COLUMNS
# A broadcast FM channel is about 200 kHz wide.
CHANNEL_COLUMNS = round(96e3 / COLUMN_HZ)

# Squelch on the channel's power above the spectrum's noise floor, with hysteresis so it does not chatter.
SQUELCH_OPEN_DB = 8.0
SQUELCH_CLOSE_DB = 5.0

_TO_FLOAT = (np.arange(256, dtype=np.float32) - 127.5) / 127.5


def lowpass(taps, cutoff, rate):
    n = np.arange(taps) - (taps - 1) / 2
    h = np.sinc(2 * cutoff / rate * n) * np.hamming(taps)
    return (h / h.sum()).astype(np.float32)


class Decimator:
    """FIR filter that keeps one output in `factor`, carrying its history and phase across blocks.

    Polyphase form: the input is split into `factor` interleaved branches, and each branch is one short
    np.correlate with every factor-th tap. That is about twice as fast as a matrix product over a
    sliding-window view, which copies every overlapping window."""

    def __init__(self, taps, factor):
        # Leading zero taps make the length a multiple of factor; they only delay the output.
        padded = np.concatenate([np.zeros(-len(taps) % factor, np.float32), taps]).astype(np.float32)
        by_branch = padded[::-1].reshape(-1, factor)
        self.branch_taps = [np.ascontiguousarray(by_branch[:, m]) for m in range(factor)]
        self.groups = len(by_branch)
        self.factor = factor
        self.history = np.zeros(len(padded) - 1, np.float32)
        self.phase = 0

    def __call__(self, x):
        x = np.concatenate([self.history, x])
        factor = self.factor
        count = (len(x) - self.phase - self.groups * factor) // factor + 1
        if count <= 0:
            # Too short for one output; np.correlate would swap its arguments instead of returning nothing.
            self.phase -= len(x) - len(self.history)
            self.history = x[len(x) - len(self.history) :]
            return np.zeros(0, np.float32)
        branches = x[self.phase : self.phase + (count + self.groups - 1) * factor].reshape(-1, factor).T.copy()
        out = np.correlate(branches[0], self.branch_taps[0], "valid")
        for m in range(1, factor):
            out += np.correlate(branches[m], self.branch_taps[m], "valid")
        self.phase = self.phase + count * factor - (len(x) - len(self.history))
        self.history = x[len(x) - len(self.history) :]
        return out


class Block:
    """What one block of I/Q produced."""

    __slots__ = ("audio", "mpx", "spectrum_db", "snr_db", "level_db", "power_db", "clipped", "squelched")


class WfmDemodulator:
    def __init__(self):
        channel = lowpass(64, 100e3, IQ_RATE)
        self.i_filter = Decimator(channel, IQ_RATE // MID_RATE)
        self.q_filter = Decimator(channel, IQ_RATE // MID_RATE)
        # The de-emphasis is a one-pole low-pass, truncated to an FIR of 6 time constants and folded into the audio filter.
        decay = np.exp(-np.arange(int(6 * DEEMPHASIS_SECONDS * MID_RATE)) / (DEEMPHASIS_SECONDS * MID_RATE))
        audio = np.convolve(decay / decay.sum(), lowpass(48, 15e3, MID_RATE))
        self.audio_filter = Decimator(audio.astype(np.float32), AUDIO_DECIMATION)
        self.window = np.hanning(SPECTRUM_FFT).astype(np.float32)
        self.reset()

    def reset(self):
        """Forget the previous station: after a retune its samples would click and skew the averages."""
        self.i_filter.history[:] = 0
        self.q_filter.history[:] = 0
        self.audio_filter.history[:] = 0
        self.previous = np.complex64(1)
        self.dc = 0.0
        self.spectrum = None
        self.squelch_open = False

    def __call__(self, raw):
        """Demodulate a uint8 array of interleaved I/Q (its length a multiple of 8)."""
        result = Block()
        i = _TO_FLOAT[raw[0::2]]
        q = _TO_FLOAT[raw[1::2]]
        result.clipped = np.count_nonzero((raw == 0) | (raw == 255)) / len(raw)
        result.power_db = 10 * np.log10((np.dot(i, i) + np.dot(q, q)) / len(i) + 1e-12)

        self._update_spectrum(i, q)
        result.spectrum_db = self.spectrum
        floor = np.percentile(self.spectrum, 20)
        centre = SPECTRUM_COLUMNS // 2
        channel = self.spectrum[centre - CHANNEL_COLUMNS : centre + CHANNEL_COLUMNS + 1]
        result.snr_db = float(10 * np.log10(np.mean(10 ** (channel / 10))) - floor)
        if self.squelch_open:
            self.squelch_open = result.snr_db > SQUELCH_CLOSE_DB
        else:
            self.squelch_open = result.snr_db > SQUELCH_OPEN_DB
        result.squelched = not self.squelch_open

        filtered_i = self.i_filter(i)
        baseband = np.empty(len(filtered_i), np.complex64)
        baseband.real = filtered_i
        baseband.imag = self.q_filter(q)
        delayed = np.concatenate([[self.previous], baseband[:-1]])
        self.previous = baseband[-1]
        phase_step = np.angle(baseband * np.conj(delayed)).astype(np.float32)
        result.mpx = phase_step  # the whole multiplex at MID_RATE, for RDS on its 57 kHz subcarrier
        audio = self.audio_filter(phase_step)
        # The tuner's frequency error shows up as a constant phase step; remove it as a slowly tracked DC offset.
        self.dc += 0.05 * (float(np.mean(audio)) - self.dc)
        audio = (audio - self.dc) * (0.8 * MID_RATE / (2 * np.pi * MAX_DEVIATION))
        result.level_db = float(10 * np.log10(np.mean(audio * audio) + 1e-12))
        result.audio = np.zeros(len(audio), np.float32) if result.squelched else audio
        return result

    def _update_spectrum(self, i, q):
        segments = min(SPECTRUM_SEGMENTS, len(i) // SPECTRUM_FFT)
        iq = np.empty((segments, SPECTRUM_FFT), np.complex64)
        iq.real = i[: segments * SPECTRUM_FFT].reshape(segments, SPECTRUM_FFT)
        iq.imag = q[: segments * SPECTRUM_FFT].reshape(segments, SPECTRUM_FFT)
        power = np.mean(np.abs(np.fft.fft(iq * self.window, axis=1)) ** 2, axis=0)
        columns = np.fft.fftshift(power).reshape(SPECTRUM_COLUMNS, -1).mean(axis=1)
        spectrum = 10 * np.log10(columns + 1e-12)
        self.spectrum = spectrum if self.spectrum is None else self.spectrum + 0.35 * (spectrum - self.spectrum)


class GainControl:
    """Software AGC over the tuner's gain steps: rtl_tcp offers no usable automatic mode, and the tuner's
    own AGC lets strong stations clip the 8-bit samples. Steps down on clipping, up when the signal is weak."""

    HOLD_SECONDS = 0.5  # a gain change takes 0.1-0.2 s to reach the stream; judge it only after that
    CLIP_LIMIT = 0.002
    WEAK_DB = -16.0
    STRONG_DB = -4.0

    def __init__(self, steps):
        self.steps = max(1, steps)
        self.index = self.steps // 2
        self.hold_until = 0.0

    def update(self, block, now):
        """The new gain index if it should change, otherwise None."""
        if now < self.hold_until:
            return None
        if (block.clipped > self.CLIP_LIMIT or block.power_db > self.STRONG_DB) and self.index > 0:
            self.index -= 1
        elif block.clipped == 0 and block.power_db < self.WEAK_DB and self.index < self.steps - 1:
            self.index += 1
        else:
            return None
        self.hold_until = now + self.HOLD_SECONDS
        return self.index
