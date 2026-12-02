---
description: "Use when changing Radio mode: radio.py, fm_demod.py, rtl_tcp.py, or anything that plays audio on the sign's speaker. Covers the rtl_tcp protocol's pitfalls, pacing audio by the SDR's clock, the speaker handover, demodulator speed, availability gating and how to test without and with a speaker."
applyTo: "planesign/radio.py, planesign/fm_demod.py, planesign/rtl_tcp.py, planesign/rds.py"
---
# Radio Mode

## rtl_tcp
- Commands are never acknowledged, and a retune or gain change reaches the stream only after the samples already in flight. The worker mutes for a settle time after every retune, and the software AGC holds between steps. Judge a change only after that delay.
- Keep the socket's receive buffer small. A larger one queues seconds of old I/Q, and every retune then plays the old station for that long.
- rtl_tcp serves one client. A second client's connection succeeds (it waits in the listen backlog) but never receives the 12-byte header, so a header timeout means "SDR in use", not "unreachable".
- The tuner AGC and the RTL2832's AGC let strong stations clip the 8-bit samples. Keep manual gain by index with the software AGC in `fm_demod.GainControl`.
- The Docker image has no mDNS resolver (nss-mdns), so `getaddrinfo` cannot resolve `.local` names in the container. `rtl_tcp.resolve` falls back to its own mDNS query; keep that fallback.
- The SDR is on the local network, not a third-party service, so `OFFLINE_MODE` does not apply. Retry with `network.retry_delay` like other workers.

## Band
- The radio is North American only: channels on odd tenths from 87.9 to 107.9 MHz, 200 kHz apart, and 75 us de-emphasis. Every frequency that reaches the worker, including typed and resumed ones, is snapped to or checked against that grid (`radio.nearest_channel`, `radio.is_channel`).

## Audio
- The SDR's sample clock paces the stream, not the speaker's. Never block on writes to `aplay`. When its pipe is full, drop the chunk. Blocking would make the worker fall behind the server, and the delay would grow for as long as the radio plays.
- The USB speaker is one ALSA `hw` device that only one player can open. Anything that plays sound calls `utilities.claim_speaker()` before opening the device and `release_speaker()` after the player exits. The radio checks for claims, and sets `radio_holds_speaker`, only under `speaker_claims`' lock. Otherwise a sound could start between the radio's check and its open, and one of the two would fail with "device busy".
- The radio's player is killed rather than drained when it stops, so a claimant gets the device at once.
- The --web emulator plays nothing: there the radio only streams for the display.

## Demodulator Speed
- `fm_demod.py` runs at 20 blocks per second next to the matrix renderer, and costs about a fifth of one Pi 4 core. Time any change to it on the Pi in a loop over real-sized blocks.
- Do not add scipy (it adds ~90 MB to the image), and do not filter with a matrix product over `sliding_window_view`: the copied windows made it twice as slow as the per-branch `np.correlate` in `Decimator`.
- `np.correlate(a, v, "valid")` silently swaps its arguments when `v` is longer than `a`, which is why `Decimator` returns early when a block is too short for one output. Keep all filter state, including the polyphase phase, across blocks; a reset belongs only to a retune.

## RDS
- `rds.py` decodes the 57 kHz subcarrier from `Block.mpx`, the 256 kS/s discriminator output, before the audio filter removes it. Recorded audio cannot test it: record MPX from rtl_tcp instead, and pause nothing between stations, because rtl_tcp queues every sample the client does not read and the next recording then starts with the previous station.
- Judge decoder changes by the good-block rate (up to 45.7 blocks/s) on several stations, not by whether text appears: text still arrives at a 50% block error rate. A sampling-phase error can work on one station and land half a bit off on another, which is how a sign error in the bit-timing estimate went unnoticed on two of four stations.
- Every bit instant must be sampled exactly once across block boundaries; the matched filter carries its last output over so a bit between two blocks is interpolated. A skipped or doubled bit shifts every following block, which is why `SLIP_RUN` bad blocks in a row drop sync at once.
- US stations change their PS every few seconds as a word-by-word ticker, mid-cycle. Publish a PS only when every segment has arrived twice unchanged (`Text` confirmations), and reset the texts when the PI code changes, or the display shows mixes of two words or two stations.
- Do not show call letters decoded from the PI code. Stations keep their PI after a call-sign change, so the RBDS formula gives wrong letters (102.7 WQSR broadcasts the PI of KDIR), and nothing in the RDS data reveals it. The PI is used only to notice a change of station.

## Web Tuner
- The dial's needle follows a drag locally, and the page calls `/radio/tune` once on release (arrow keys once they settle). Retuning on every channel passed would restart the worker's demodulator, RDS decoder and audio player dozens of times per drag. Polled status must not move the needle while a tune the page sent is unconfirmed.

## Availability
- The mode needs `RADIO_SERVER` and a speaker; the emulator counts as having one. `radio.radio_available()` is the one check, and the web button (`/is_radio_supported`), `/set_mode`, the `DEFAULT_MODE` choices and the startup mode all use it. Keep them together, so the mode can never be chosen in a state it cannot play in.

## Testing
- Run `--web` with `--set RADIO_SERVER=host:port` and inspect `frame.txt`. Tune through `/radio/tune/<MHz>` and `/radio/step/<channels>`, and capture the TUNING state right after a tune.
- An empty channel shows NO SIGNAL. To see SDR IN USE, hold rtl_tcp's only slot with another connection while the sign connects. A closed port shows UNREACHABLE.
- Audio can be heard only with a speaker: on the sign itself or in the Docker image with `--privileged`. Check that soundboard clips pause and then resume the radio.
