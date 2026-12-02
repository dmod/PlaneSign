"""Radio mode: FM broadcast radio from a remote SDR on an rtl_tcp server (RADIO_SERVER), played on the sign's speaker.

A worker process streams I/Q from rtl_tcp only while the mode is showing, demodulates it (fm_demod.py) and
pipes the audio into aplay. It publishes what the display needs in data_dict["radio"]. The mode itself only
draws that snapshot, so frame timing never affects the audio."""

import fcntl
import logging
import os
import signal
import subprocess
import threading
import time

import fm_demod
import network
import numpy as np
import rds
import rtl_tcp
import shared_config
import utilities
from modes import DisplayMode, planesign_mode_handler
from rgbmatrix import graphics

# North American FM channels: odd tenths of a MHz, 200 kHz apart. 87.9 is used only by a few low-power stations.
MIN_HZ = 87_900_000
MAX_HZ = 107_900_000
CHANNEL_HZ = 200_000
MAX_STEP_CHANNELS = 50

BLOCK_SAMPLES = fm_demod.IQ_RATE // 20
PUBLISH_SECONDS = 0.1
# A retune reaches the stream 0.1-0.2 s after the command (measured), so audio stays off until it has.
RETUNE_SETTLE_SECONDS = 0.3
# Keep streaming this long after the mode is left, so the IDENTIFY flash or a quick switch back does not reconnect.
LINGER_SECONDS = 10
STALE_STATUS_SECONDS = 3
# The server is on the local network and is retried only while the mode is showing, so a short cap
# brings the radio back soon after the server returns.
RETRY_CAP_SECONDS = 10

# rtl_tcp's stream reaches the sign in bursts, with stalls of 0.3-0.5 s several times a minute over Wi-Fi
# (measured; the server sends in 125 ms USB-buffer lumps, and Wi-Fi power saving was not the cause). aplay
# starts once PLAYER_START_MICROSECONDS is queued and keeps about that much, so the start level is the
# stall the radio rides through, and also the silence after every retune.
PLAYER_START_MICROSECONDS = 600_000
PLAYER_BUFFER_MICROSECONDS = 1_000_000
PLAYER_PIPE_BYTES = 8192
PCM_SCALE = 32767


def radio_server():
    """(host, port) from RADIO_SERVER, or None when it is unset or invalid."""
    try:
        return rtl_tcp.parse_server(shared_config.CONF.get("RADIO_SERVER", ""))
    except ValueError:
        return None


def server_error(value):
    """Why a RADIO_SERVER value is invalid, or None. An empty value turns the radio off."""
    if not value.strip():
        return None
    try:
        rtl_tcp.parse_server(value)
    except ValueError as error:
        return f"RADIO_SERVER: {error}"
    return None


def audio_enabled():
    return shared_config.audio_device is not None and not shared_config.emulated_display


def radio_available():
    """The Radio mode needs an rtl_tcp server and a speaker. The --web emulator has no speaker but still shows the mode."""
    return radio_server() is not None and (shared_config.audio_device is not None or shared_config.emulated_display)


def request_radio():
    shared_config.shared_radio_wake.set()


def nearest_channel(hz):
    """The FM channel closest to hz, within the band."""
    channel = round((hz - MIN_HZ) / CHANNEL_HZ)
    return MIN_HZ + CHANNEL_HZ * min((MAX_HZ - MIN_HZ) // CHANNEL_HZ, max(0, channel))


def is_channel(hz):
    return MIN_HZ <= hz <= MAX_HZ and (hz - MIN_HZ) % CHANNEL_HZ == 0


def parse_mhz(text):
    """The channel nearest a frequency in MHz such as '101.9' or '102', or None when it is outside the band."""
    try:
        hz = float(text) * 1e6
    except ValueError:
        return None
    if not MIN_HZ - CHANNEL_HZ / 2 <= hz <= MAX_HZ + CHANNEL_HZ / 2:  # also rejects NaN
        return None
    return nearest_channel(hz)


def format_mhz(hz):
    return f"{hz / 1e6:.1f}"


def tune(hz):
    shared_config.shared_radio_frequency.value = nearest_channel(hz)
    request_radio()
    shared_config.shared_forced_sign_update.set()


class Player:
    """aplay fed raw mono PCM through a small non-blocking pipe. The SDR's sample clock, not the speaker's,
    paces the stream: when the speaker runs slow and the pipe fills, a chunk is dropped instead of the
    worker falling behind the server; when it runs fast, aplay underruns now and then and recovers."""

    def __init__(self):
        command = ["/usr/bin/aplay", "--quiet", "-t", "raw", "-f", "S16_LE", "-c", "1", "-r", str(fm_demod.AUDIO_RATE), f"--buffer-time={PLAYER_BUFFER_MICROSECONDS}", f"--start-delay={PLAYER_START_MICROSECONDS}", "-D", utilities.get_audio_playback_device()]
        self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
        self.fd = self.process.stdin.fileno()
        try:
            fcntl.fcntl(self.fd, fcntl.F_SETPIPE_SZ, PLAYER_PIPE_BYTES)
        except OSError:
            logging.warning("Could not shrink the radio's audio pipe; retuning may lag", exc_info=True)
        os.set_blocking(self.fd, False)
        self.dropped = 0
        threading.Thread(target=self._log_errors, args=(self.process.stderr,), name="radio-aplay-stderr", daemon=True).start()

    @staticmethod
    def _log_errors(stream):
        for line in stream:
            text = line.decode(errors="replace").strip()
            # Underruns follow Wi-Fi stalls and recover by themselves.
            if text:
                (logging.debug if "underrun" in text else logging.warning)(f"Radio audio: {text}")

    def write(self, pcm):
        """False once the player has exited."""
        view = memoryview(pcm)
        try:
            while view:
                view = view[os.write(self.fd, view) :]
        except BlockingIOError:
            self.dropped += 1
        except OSError:  # EPIPE: aplay exited
            return False
        return True

    def close(self):
        # Killed rather than drained, so the speaker is free at once for whatever claimed it.
        self.process.kill()
        self.process.wait()
        self.process.stdin.close()
        if self.dropped:
            logging.debug(f"Radio dropped {self.dropped} audio chunks while the speaker ran behind")


class Speaker:
    """The radio's side of the speaker handover in utilities.claim_speaker."""

    RETRY_SECONDS = 5  # after aplay failed, e.g. because something played without claiming the speaker

    def __init__(self):
        self.player = None
        self.retry_at = 0.0

    def update(self, wanted):
        """Open or close the player. Returns 'playing', 'paused' (another sound has the speaker) or 'off'."""
        if wanted and self.player is None:
            if time.monotonic() < self.retry_at:
                return "off"
            with shared_config.speaker_claims.get_lock():
                if shared_config.speaker_claims.value:
                    return "paused"
                shared_config.radio_holds_speaker.value = 1
            try:
                self.player = Player()
            except OSError:
                logging.exception("Could not start the radio's audio player")
                self.fail()
                return "off"
        elif self.player is not None and (not wanted or shared_config.speaker_claims.value):
            self.release()
            return "paused" if wanted else "off"
        return "playing" if self.player else "off"

    def play(self, audio):
        if self.player is None:
            return
        pcm = (np.clip(audio, -1, 1) * PCM_SCALE).astype("<i2").tobytes()
        if not self.player.write(pcm):
            logging.error(f"Radio audio player exited with code {self.player.process.poll()}")
            self.fail()

    def fail(self):
        self.release()
        self.retry_at = time.monotonic() + self.RETRY_SECONDS

    def restart(self):
        """Drop queued audio, e.g. the old station's after a retune."""
        if self.player is not None:
            self.release()

    def release(self):
        if self.player is not None:
            self.player.close()
            self.player = None
        shared_config.radio_holds_speaker.value = 0


def radio_showing():
    return shared_config.shared_mode.value == DisplayMode.RADIO.value


def publish(data_dict, **status):
    status["updated"] = time.time()
    data_dict["radio"] = status


def current_status():
    """data_dict["radio"], reporting a stream that has stopped publishing (e.g. a frozen server, until the
    read times out) as connecting rather than as still playing."""
    status = dict(shared_config.data_dict.get("radio") or {})
    if status.get("state") == "streaming" and time.time() - status.get("updated", 0) > STALE_STATUS_SECONDS:
        status["state"] = "connecting"
    return status


def describe_failure(error):
    if isinstance(error, rtl_tcp.ServerBusy):
        return "busy"
    if isinstance(error, rtl_tcp.NotRtlTcp):
        return "not_rtl_tcp"
    return "unreachable"


def get_radio_worker(data_dict):
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    wake = shared_config.shared_radio_wake
    speaker = Speaker()
    gain_index = None
    failures = 0
    retrying = None
    last_state = None
    publish(data_dict, state="idle")

    def log_state(state, server, detail=""):
        nonlocal last_state
        if (state, server) != last_state:
            message = f"Radio {state} ({server[0]}:{server[1]}){': ' + detail if detail else ''}"
            (logging.warning if state in ("busy", "not_rtl_tcp", "unreachable") else logging.info)(message)
            last_state = (state, server)

    try:
        while not shared_config.shutdown_in_progress():
            wake.clear()
            if not radio_showing():
                last_state = None
                failures = 0
                wake.wait(1)
                continue
            server = radio_server()
            if server is None:
                publish(data_dict, state="no_server")
                wake.wait(1)
                continue
            if server != retrying:
                # A newly entered server is tried at once, not after the previous one's backoff.
                failures = 0
                retrying = server

            # While retrying an unreachable server, keep its message up instead of flashing CONNECTING.
            if failures == 0:
                publish(data_dict, state="connecting", server=f"{server[0]}:{server[1]}")
                log_state("connecting", server)
            try:
                client = rtl_tcp.RtlTcpClient(*server)
            except (OSError, ValueError) as error:
                failures += 1
                state = describe_failure(error)
                log_state(state, server, network.failure_reason(error))
                publish(data_dict, state=state, server=f"{server[0]}:{server[1]}")
                deadline = time.monotonic() + network.retry_delay(failures, 2, RETRY_CAP_SECONDS)
                while time.monotonic() < deadline and radio_showing() and radio_server() == server and not shared_config.shutdown_in_progress():
                    wake.wait(0.5)
                    wake.clear()
                continue

            failures = 0
            try:
                gain_index = stream(client, data_dict, speaker, server, gain_index, log_state)
            except (OSError, ValueError) as error:
                log_state("disconnected", server, network.failure_reason(error))
            finally:
                speaker.release()
                client.close()
            publish(data_dict, state="idle")
    finally:
        speaker.release()


def stream(client, data_dict, speaker, server, gain_index, log_state):
    """Play until the mode has been gone for LINGER_SECONDS, the server setting changes or the sign stops.
    Returns the gain index, so the next connection starts from it."""
    client.set_sample_rate(fm_demod.IQ_RATE)
    gain = fm_demod.GainControl(client.gain_steps)
    if gain_index is not None:
        gain.index = min(gain_index, gain.steps - 1)
    client.set_manual_gain(gain.index)
    demodulator = fm_demod.WfmDemodulator()
    decoder = None
    frequency = None
    settle_until = 0.0
    left_at = None
    next_publish = 0.0
    log_state("streaming", server, f"{client.tuner}, {client.gain_steps} gain steps")

    while not shared_config.shutdown_in_progress() and radio_server() == server:
        now = time.monotonic()
        if radio_showing():
            left_at = None
        elif left_at is None:
            left_at = now
        elif now - left_at > LINGER_SECONDS:
            break

        wanted = shared_config.shared_radio_frequency.value
        if wanted != frequency:
            client.set_frequency(wanted)
            frequency = wanted
            demodulator.reset()
            decoder = rds.RdsDecoder()
            speaker.restart()
            settle_until = now + RETUNE_SETTLE_SECONDS

        block = demodulator(client.read_samples(BLOCK_SAMPLES))
        now = time.monotonic()
        settled = now >= settle_until
        if settled:
            decoder(block.mpx)
        if (index := gain.update(block, now)) is not None:
            client.set_gain_index(index)

        audio = speaker.update(audio_enabled() and left_at is None and settled) if audio_enabled() else "off"
        if audio == "playing":
            speaker.play(block.audio)

        if now >= next_publish:
            next_publish = now + PUBLISH_SECONDS
            floor = float(np.percentile(block.spectrum_db, 20))
            spectrum = bytes(np.clip(np.round(block.spectrum_db - floor), 0, 255).astype(np.uint8))
            publish(
                data_dict,
                state="streaming",
                server=f"{server[0]}:{server[1]}",
                frequency=frequency,
                tuning=not settled,
                snr_db=round(block.snr_db, 1),
                level_db=round(block.level_db, 1),
                squelched=bool(block.squelched),
                spectrum=spectrum,
                audio=audio,
                tuner=client.tuner,
                gain_index=gain.index,
                gain_steps=client.gain_steps,
                rds=decoder.snapshot(),
            )
    return gain.index


# --- Display ---------------------------------------------------------------------------------------

FREQUENCY_RIGHT = 55  # last column of the big frequency
UNIT_X = 58
BARS_X = 113
SIGNAL_BAR_DB = (fm_demod.SQUELCH_CLOSE_DB, 12, 20, 28, 36)  # one bar whenever the squelch is open
METER_X = 72
METER_SEGMENTS = 12
METER_MIN_DB = -40.0
SPECTRUM_TOP = 23
SPECTRUM_ROWS = 9
SPECTRUM_FULL_DB = 40.0

FREQUENCY_COLOR = (255, 170, 40)
UNIT_COLOR = (140, 110, 70)
STATUS_COLOR = (200, 120, 40)
RDS_COLOR = (90, 200, 255)
# RadioText too long for the panel is held for RDS_HOLD_SECONDS, then scrolls left at RDS_SCROLL_SPEED px/s.
RDS_HOLD_SECONDS = 2.0
RDS_SCROLL_SPEED = 20
RDS_GAP_CHARACTERS = 4
PANEL_CHARACTERS = 25  # 5x7 characters across 128 columns
BAR_ON = (60, 220, 90)
BAR_OFF = (25, 35, 28)
CHANNEL_COLOR = (60, 200, 255)
SPECTRUM_COLOR = (40, 70, 160)
MARKER_COLOR = (255, 170, 40)
STATUS_MESSAGES = {"idle": "CONNECTING", "connecting": "CONNECTING", "unreachable": "UNREACHABLE", "busy": "SDR IN USE", "not_rtl_tcp": "NOT RTL_TCP", "no_server": "SET SERVER"}

# The dial covers the 88-108 MHz band at 6 px per MHz, between the label overhangs at both edges.
DIAL_START_MHZ = 88
DIAL_END_MHZ = 108
DIAL_X = 4
DIAL_PX_PER_MHZ = 6
DIAL_TICK_ROW = 15
DIAL_LABEL_BASELINE = 22
DIAL_COLOR = (70, 60, 45)
DIAL_LABEL_COLOR = (110, 95, 70)
NEEDLE_COLOR = (255, 40, 30)


def dial_x(hz):
    return DIAL_X + round((hz / 1e6 - DIAL_START_MHZ) * DIAL_PX_PER_MHZ)


def draw_dial(sign, frequency):
    canvas = sign.canvas
    for mhz in range(DIAL_START_MHZ, DIAL_END_MHZ + 1):
        x = dial_x(mhz * 1_000_000)
        major = mhz % 4 == 0
        for y in range(DIAL_TICK_ROW - (1 if major else 0), DIAL_TICK_ROW + 1):
            canvas.SetPixel(x, y, *DIAL_COLOR)
        if major:
            label = str(mhz)
            # Centred under the tick, but kept on the panel at the right edge.
            label_x = min(x - len(label) * 2 + 1, 128 - len(label) * 4)
            graphics.DrawText(canvas, sign.font46, max(0, label_x), DIAL_LABEL_BASELINE, graphics.Color(*DIAL_LABEL_COLOR), label)
    x = min(127, max(0, dial_x(frequency)))
    for y in range(DIAL_TICK_ROW - 2, DIAL_TICK_ROW + 1):
        canvas.SetPixel(x, y, *NEEDLE_COLOR)


def rds_line(status):
    """RadioText, or the station name (PS) when there is none. Empty while tuning or without RDS."""
    if status.get("tuning"):
        return ""
    data = status.get("rds") or {}
    return data.get("rt") or data.get("ps") or ""


def draw_rds_line(sign, text, shown_seconds):
    """Centred when it fits on the panel; otherwise held, then scrolled in a loop."""
    width = len(text) * 5
    if len(text) <= PANEL_CHARACTERS:
        x = int(utilities.get_centered_text_x_offset_value(5, text))
        graphics.DrawText(sign.canvas, sign.font57, x, 21, graphics.Color(*RDS_COLOR), text)
        return
    period = width + RDS_GAP_CHARACTERS * 5
    offset = round(max(0.0, shown_seconds - RDS_HOLD_SECONDS) * RDS_SCROLL_SPEED) % period
    for x in (1 - offset, 1 - offset + period):
        if x < 128 and x + width > 0:
            graphics.DrawText(sign.canvas, sign.font57, x, 21, graphics.Color(*RDS_COLOR), text)


def draw_radio_frame(sign, status, frequency, text_seconds=0.0):
    """One frame from a status snapshot (current_status()) and the requested frequency in Hz. text_seconds is
    how long the current RDS text has been showing, which sets its scroll position."""
    state = status.get("state", "idle")
    if state != "streaming":
        title = "FM RADIO" if state == "no_server" else f"FM RADIO {format_mhz(frequency)}"
        utilities.draw_status(sign, title, STATUS_MESSAGES.get(state, "CONNECTING"))
        return

    canvas = sign.canvas
    canvas.Clear()
    text = format_mhz(frequency)
    graphics.DrawText(canvas, sign.fontreallybig, FREQUENCY_RIGHT - len(text) * 9 + 1, 12, graphics.Color(*FREQUENCY_COLOR), text)
    graphics.DrawText(canvas, sign.font46, UNIT_X, 6, graphics.Color(*UNIT_COLOR), "FM")
    graphics.DrawText(canvas, sign.font46, UNIT_X, 12, graphics.Color(*UNIT_COLOR), "MHz")

    tuning = status.get("tuning") or status.get("frequency") != frequency

    squelched = status.get("squelched", True)
    snr = 0 if tuning else status.get("snr_db", 0)
    for index, threshold in enumerate(SIGNAL_BAR_DB):
        height = 2 + 2 * index
        color = BAR_ON if snr >= threshold else BAR_OFF
        for x in range(BARS_X + 3 * index, BARS_X + 3 * index + 2):
            for y in range(12 - height, 12):
                canvas.SetPixel(x, y, *color)

    level = 0 if tuning or squelched else (status.get("level_db", METER_MIN_DB) - METER_MIN_DB) / -METER_MIN_DB
    lit = round(max(0.0, min(1.0, level)) * METER_SEGMENTS)
    for segment in range(METER_SEGMENTS):
        if segment < lit:
            color = (220, 40, 30) if segment >= METER_SEGMENTS - 1 else (230, 190, 30) if segment >= METER_SEGMENTS - 4 else (50, 200, 70)
        else:
            color = (22, 22, 22)
        x = METER_X + 3 * segment
        for y in range(5, 9):
            canvas.SetPixel(x, y, *color)
            canvas.SetPixel(x + 1, y, *color)

    if tuning:
        line, color = "TUNING", STATUS_COLOR
    elif status.get("audio") == "paused":
        line, color = "PAUSED", STATUS_COLOR
    elif squelched:
        line, color = "NO SIGNAL", STATUS_COLOR
    else:
        line, color = "", None
    if line:
        graphics.DrawText(canvas, sign.font57, int(utilities.get_centered_text_x_offset_value(5, line)), 21, graphics.Color(*color), line)
    elif text := rds_line(status):
        draw_rds_line(sign, text, text_seconds)
    else:
        draw_dial(sign, frequency)

    spectrum = status.get("spectrum") or b""
    centre = fm_demod.SPECTRUM_COLUMNS // 2
    for x, value in enumerate(spectrum[: fm_demod.SPECTRUM_COLUMNS]):
        height = min(SPECTRUM_ROWS, round(value / SPECTRUM_FULL_DB * SPECTRUM_ROWS))
        color = CHANNEL_COLOR if abs(x - centre) <= fm_demod.CHANNEL_COLUMNS else SPECTRUM_COLOR
        for y in range(SPECTRUM_TOP + SPECTRUM_ROWS - height, SPECTRUM_TOP + SPECTRUM_ROWS):
            canvas.SetPixel(x, y, *color)
    canvas.SetPixel(centre, SPECTRUM_TOP - 1, *MARKER_COLOR)


@planesign_mode_handler(DisplayMode.RADIO)
def show_radio(sign):
    request_radio()
    text, text_since = None, 0.0
    while shared_config.shared_mode.value == DisplayMode.RADIO.value:
        if not radio_available():
            utilities.draw_status(sign, "FM RADIO", "NO SPEAKER" if radio_server() else "SET SERVER")
        else:
            status = current_status()
            if rds_line(status) != text:
                text, text_since = rds_line(status), time.monotonic()
            draw_radio_frame(sign, status, shared_config.shared_radio_frequency.value, time.monotonic() - text_since)
        sign.canvas = sign.matrix.SwapOnVSync(sign.canvas)
        # 20 fps, so scrolling RadioText moves a pixel per frame.
        sign.wait_loop(0.05)
