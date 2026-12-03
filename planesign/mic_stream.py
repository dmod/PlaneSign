"""Live mic: push-to-talk audio from a phone, played on the sign's speaker as it arrives.

While the web UI's Live button is held, the page streams 16-bit mono PCM over a WebSocket
(/api/mic/stream, served by stream_server.py in the API process). Each press is one talk: a JSON start
message with the sample rate, binary chunks of audio, then a JSON stop message. The socket stays open
between presses. Each press has an id from the page, echoed in every reply about it, so a late reply
about an earlier press cannot end the next one.

The newest sound wins the speaker. A talk cuts off the previous talk and any soundboard clip or recording
playing in this process, and a clip or recording cuts off the talk. Clips therefore start through
start_clip(), which serializes them with talks. Sounds in other processes (the radio, horse-race music)
go through utilities.claim_speaker() as usual.
"""

import json
import logging
import os
import subprocess
import threading
import time

import shared_config
import utilities
from websockets.exceptions import ConnectionClosed

MIN_RATE = 8000
MAX_RATE = 96000
# Larger than any chunk the page sends (20 ms) at MAX_RATE.
MAX_MESSAGE_BYTES = 64 * 1024

# aplay starts, and restarts after every underrun, once this much is queued: the jitter a talk rides through.
START_SECONDS = 0.08
# Audio that would queue past this is dropped, so the burst that follows a Wi-Fi stall cannot leave the
# rest of the talk lagging.
MAX_QUEUE_SECONDS = 0.25
# aplay's ring holds more than MAX_QUEUE_SECONDS, so writes never wait on it. Short periods make aplay
# move audio from the pipe to the speaker as it arrives instead of in large blocks.
PLAYER_BUFFER_MICROSECONDS = 500_000
PLAYER_PERIOD_MICROSECONDS = 10_000

# A stuck button or a phone that vanished without closing its socket gives the speaker back after these.
MAX_TALK_SECONDS = 300
SILENT_TALK_SECONDS = 3

TAKEN_OVER = "Another device went live and took over the speaker."
SOUND_TOOK_OVER = "A sound took over the speaker."

_lock = threading.Lock()  # serializes everything in this process that opens the speaker
_talk = None
_clips = set()  # soundboard and recording players in this process, which a new talk cuts off


class Backlog:
    """Estimates how much audio aplay has queued, which aplay does not report. Playback runs at the stream's
    nominal rate once START_SECONDS is queued, and pauses on an underrun until that much is queued again.
    The phone's and speaker's clocks differ by tens of ppm, a few ms over a talk of several minutes."""

    def __init__(self):
        self.queued = 0.0
        self.playing = False
        self.updated = time.monotonic()

    def add(self, seconds):
        """Whether the chunk fits; counts it as queued if it does."""
        now = time.monotonic()
        if self.playing:
            self.queued -= now - self.updated
            if self.queued <= 0:
                self.queued = 0.0
                self.playing = False
        self.updated = now
        if self.queued + seconds > MAX_QUEUE_SECONDS:
            return False
        self.queued += seconds
        if self.queued >= START_SECONDS:
            self.playing = True
        return True


class Talk:
    """One press of the Live button: aplay fed through a non-blocking pipe, or nothing on the emulator."""

    def __init__(self, talk_id, rate, peer, play):
        self.id = talk_id
        self.rate = rate
        self.peer = peer
        self.started = self.heard = time.monotonic()
        self.backlog = Backlog()
        self.dropped = 0
        self.underruns = 0
        self.error = None  # aplay's last complaint
        self.ended = None  # why another sound or a limit cut the talk off, for the connection's thread
        self.closed = False
        self.lock = threading.Lock()
        self.process = None
        if play:
            command = ["/usr/bin/aplay", "--quiet", "-t", "raw", "-f", "S16_LE", "-c", "1", "-r", str(rate), f"--buffer-time={PLAYER_BUFFER_MICROSECONDS}", f"--period-time={PLAYER_PERIOD_MICROSECONDS}", f"--start-delay={int(START_SECONDS * 1e6)}", "-D", utilities.get_audio_playback_device()]
            self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
            os.set_blocking(self.process.stdin.fileno(), False)
            threading.Thread(target=self._read_errors, name="live-mic-aplay-stderr", daemon=True).start()

    @property
    def claimed(self):
        return self.process is not None

    def _read_errors(self):
        for line in self.process.stderr:
            text = line.decode(errors="replace").strip()
            if "underrun" in text:
                self.underruns += 1
            elif text:
                self.error = text

    def play(self, pcm):
        """False once aplay has exited by itself."""
        self.heard = time.monotonic()
        with self.lock:
            if self.closed:
                return True
            if not self.backlog.add(len(pcm) / 2 / self.rate):
                self.dropped += 1
                return True
            if self.process is None:
                return True
            view = memoryview(pcm)
            try:
                while view:
                    view = view[os.write(self.process.stdin.fileno(), view) :]
            except BlockingIOError:
                self.dropped += 1
            except OSError:  # EPIPE: aplay exited
                return False
        return True

    def failure(self):
        if self.error and "busy" in self.error.lower():
            return "The speaker is busy."
        return "The sign could not play live audio."

    def close(self, drain):
        """Stop aplay, letting it play what is queued first if drain."""
        with self.lock:
            if self.closed:
                return
            self.closed = True
            if self.process is not None:
                if drain:
                    self.process.stdin.close()
                    try:
                        self.process.wait(timeout=MAX_QUEUE_SECONDS + 1)
                    except subprocess.TimeoutExpired:
                        self.process.kill()
                        self.process.wait()
                else:
                    # Killed rather than drained, so whatever cut the talk off gets the speaker at once.
                    self.process.kill()
                    self.process.wait()
                    self.process.stdin.close()
        logging.info(f"Live mic talk from {self.peer} ended after {time.monotonic() - self.started:.1f} s: {self.dropped} chunks dropped, {self.underruns} underruns")


def _cut_off_locked(reason):
    global _talk
    talk, _talk = _talk, None
    if talk is not None:
        talk.ended = reason
        talk.close(drain=False)
        if talk.claimed:
            utilities.release_speaker()


def start_clip(command, **popen_kwargs):
    """Start a soundboard clip or recording player: cut off any talk, claim the speaker and start the
    command. Pair with finish_clip() once the process has exited."""
    with _lock:
        _cut_off_locked(SOUND_TOOK_OVER)
        utilities.claim_speaker()
        try:
            process = subprocess.Popen(command, **popen_kwargs)
        except OSError:
            utilities.release_speaker()
            raise
        _clips.add(process)
    return process


def finish_clip(process):
    with _lock:
        _clips.discard(process)
    utilities.release_speaker()


def _start_talk(talk_id, rate, peer):
    global _talk
    play = not shared_config.emulated_display
    with _lock:
        _cut_off_locked(TAKEN_OVER)
        clips = list(_clips)
        for process in clips:
            process.kill()
        for process in clips:
            process.wait()
        if play:
            utilities.claim_speaker()
        try:
            talk = Talk(talk_id, rate, peer, play)
        except OSError:
            if play:
                utilities.release_speaker()
            raise
        _talk = talk
    logging.info(f"Live mic talk from {peer} at {rate} Hz" + ("" if play else " (emulator: not played)"))
    return talk


def _end_talk(talk, drain):
    """End a talk from its own connection; nothing to do when something else already cut it off."""
    global _talk
    with _lock:
        if _talk is not talk:
            return
        _talk = None
        talk.close(drain)
        if talk.claimed:
            utilities.release_speaker()


def _send(websocket, kind, **fields):
    websocket.send(json.dumps({"type": kind, **fields}))


def handle_stream(websocket):
    # remote_address raises once the socket is closed, so keep it for the log lines.
    peer = websocket.remote_address
    talk = None
    try:
        while True:
            if shared_config.shared_shutdown_event.is_set():
                websocket.close(1001, "The sign is shutting down")
                return
            if talk is not None:
                reason = talk.ended
                if reason is None:
                    age = time.monotonic()
                    if age - talk.started > MAX_TALK_SECONDS:
                        reason = f"Live talk stops after {MAX_TALK_SECONDS // 60} minutes. Press again to keep talking."
                    elif age - talk.heard > SILENT_TALK_SECONDS:
                        reason = "The sign stopped receiving audio from this device."
                    if reason is not None:
                        _end_talk(talk, drain=False)
                if reason is not None:
                    _send(websocket, "ended", id=talk.id, message=reason)
                    talk = None
            try:
                message = websocket.recv(timeout=0.1)
            except TimeoutError:
                continue

            if isinstance(message, bytes):
                if talk is not None and len(message) % 2 == 0 and not talk.play(message):
                    logging.error(f"Live mic player exited: {talk.error}")
                    _end_talk(talk, drain=False)
                    _send(websocket, "ended", id=talk.id, message=talk.failure())
                    talk = None
                continue

            try:
                request = json.loads(message)
                kind = request["type"]
            except (ValueError, TypeError, KeyError):
                continue
            if kind == "start":
                if talk is not None:
                    _end_talk(talk, drain=False)
                    talk = None
                talk_id = request.get("id")
                rate = request.get("rate")
                if not isinstance(rate, int) or not MIN_RATE <= rate <= MAX_RATE:
                    _send(websocket, "ended", id=talk_id, message=f"Live audio must be {MIN_RATE}-{MAX_RATE} Hz.")
                    continue
                if not shared_config.emulated_display and shared_config.audio_device is None:
                    _send(websocket, "ended", id=talk_id, message="No speaker is connected to the sign.")
                    continue
                try:
                    talk = _start_talk(talk_id, rate, peer)
                except OSError:
                    logging.exception("Could not start the live mic player")
                    _send(websocket, "ended", id=talk_id, message="The sign could not play live audio.")
                    continue
                _send(websocket, "live", id=talk_id, playback="sign" if talk.claimed else "none")
            elif kind == "stop" and talk is not None:
                _end_talk(talk, drain=True)
                _send(websocket, "idle", id=talk.id)
                talk = None
    except ConnectionClosed:
        pass
    finally:
        if talk is not None:
            _end_talk(talk, drain=False)
