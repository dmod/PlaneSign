var global_current_mode;
var recordButton, recorder, live_talker;
var MAX_MIC_AUDIO_BYTES = 32 * 1024 * 1024;
var volume_send_timer = null;
var outside_status_timer = null;
var outside_status_request = null;
var outside_latest_status = null;
var outside_time_pending = null;
var outside_time_sending = false;
var outside_time_timer = null;
var outside_time_version = 0;
var outside_time_clear_lab = false;
var valid_tickers = null;
var valid_resorts = null;
var free_sketch_is_drawing = false;
var free_sketch_is_eraser = false;
var free_sketch_is_stamp = false;
var free_sketch_is_color_picker = false;
var free_sketch_is_paint_bucket = false;
var free_sketch_is_rainbow = false;
var free_sketch_rainbow_angle = 0;
// Degrees of hue advanced for each pixel painted with the rainbow pen.
// Must stay in sync with FREE_SKETCH_RAINBOW_STEP in planesign/utilities.py.
var FREE_SKETCH_RAINBOW_STEP = 9;
// Keep one LED channel fully driven while spending more of the cycle in warm yellows.
// Must stay in sync with FREE_SKETCH_RAINBOW_STOPS in planesign/utilities.py.
var FREE_SKETCH_RAINBOW_STOPS = [
    [0, 255, 0, 0],
    [30, 255, 72, 0],
    [60, 255, 160, 0],
    [90, 255, 220, 0],
    [120, 255, 255, 0],
    [150, 180, 255, 0],
    [180, 0, 255, 0],
    [220, 0, 255, 255],
    [255, 0, 96, 255],
    [280, 0, 0, 255],
    [315, 160, 0, 255],
    [340, 255, 0, 255],
    [360, 255, 0, 0]
];
var free_sketch_stamp_category = "snowflake";
var free_sketch_is_fullscreen = false;
var free_sketch_last_pixel = null;
var free_sketch_brush_size = 1;
var free_sketch_brush_shape = "square"; // square, plus, x, circle
var free_sketch_hover_position = null;
var free_sketch_brush_sizes = [1, 2, 3, 4, 5];
var free_sketch_undo_stack = [];
var free_sketch_snapshot = null;
var free_sketch_max_undo = 20;
var free_sketch_recent_colors = [];
var free_sketch_max_recent_colors = 6;
var flagquiz_player_id = null;
var flagquiz_round_id = null;
var flagquiz_latest_state = null;
var flagquiz_poll_in_progress = false;
var flagquiz_answer_in_progress = false;
var flagquiz_suggestion_timer = null;
var flagquiz_study_suggestion_timer = null;
var flagquiz_selected_difficulty = null;
var flagquiz_seen_answer_pulses = new Set();
var flagquiz_drawing_round_id = null;
var flagquiz_drawing_is_painting = false;
var flagquiz_drawing_last_pixel = null;
var flagquiz_drawing_tool = "brush";
var flagquiz_drawing_drag_tool = null;
var flagquiz_drawing_shape_start = null;
var flagquiz_drawing_shape_filled = false;
var flagquiz_is_fullscreen = false;
var flagquiz_drawing_undo_stack = [];
var flagquiz_drawing_max_undo = 20;
var flagquiz_drawing_color = "#ff0000";
var flagquiz_drawing_recent_colors = [];
var flagquiz_drawing_max_recent_colors = 6;
var flagquiz_drawing_sync_timer = null;
var flagquiz_drawing_sync_in_progress = false;
var flagquiz_drawing_sync_pending = false;

document.addEventListener("fullscreenchange", sync_free_sketch_fullscreen_state);
document.addEventListener("fullscreenchange", sync_flagquiz_fullscreen_state);

function set_mode_button_active(mode, is_active) {
    var button = document.getElementById(mode);
    if (!button) {
        return;
    }

    button.style.backgroundColor = "";
    button.classList.toggle("mode_button_active", is_active);
}

function set_current_mode_button(mode) {
    if (global_current_mode && global_current_mode !== mode) {
        set_mode_button_active(global_current_mode, false);
    }

    set_mode_button_active(mode, true);
    global_current_mode = mode;
    sync_outside_controls(mode);
    sync_halloween_controls(mode);
}

function clear_current_mode_button() {
    if (global_current_mode) {
        set_mode_button_active(global_current_mode, false);
    }
    global_current_mode = null;
    sync_outside_controls(null);
    sync_halloween_controls(null);
}

function sync_outside_controls(mode) {
    clearTimeout(outside_status_timer);
    if (outside_status_request) {
        outside_status_request.abort();
    }
    document.getElementById('outside_div').hidden = mode !== 'OUTSIDE';
    if (mode === 'OUTSIDE') {
        update_outside_status();
    }
}

function sync_halloween_controls(mode) {
    var halloweenDiv = document.getElementById('halloween_div');
    if (!halloweenDiv) {
        return;
    }

    halloweenDiv.hidden = mode !== 'HALLOWEEN';
    if (mode === 'HALLOWEEN') {
        call_endpoint('/halloween_lightning', function (enabled) {
            if (global_current_mode === 'HALLOWEEN') {
                document.getElementById('halloween_lightning_toggle').checked = enabled === '1';
            }
        });
    }
}

function set_halloween_lightning(enabled) {
    call_endpoint('/halloween_lightning/' + (enabled ? 1 : 0));
}

function update_outside_time_label(minutes) {
    var offset = minutes === 0 ? 'Now' : '+' + Math.floor(minutes / 60) + 'h ' + (minutes % 60) + 'm';
    var label = offset;
    if (outside_latest_status) {
        var target = new Date(Date.parse(outside_latest_status.now) + minutes * 60000);
        label += ' / ' + new Intl.DateTimeFormat('en-US', {
            timeZone: outside_latest_status.timezone,
            weekday: 'short', month: 'short', day: 'numeric',
            hour: 'numeric', minute: '2-digit', timeZoneName: 'short',
            hour12: !outside_latest_status.military_time
        }).format(target);
    }
    document.getElementById('outside_time_label').textContent = label;
    document.getElementById('outside_time_slider').setAttribute('aria-valuetext', label);
}

function apply_outside_status(data) {
    if (!data || typeof data.season !== 'string' || typeof data.weather !== 'string' ||
        typeof data.astronomy !== 'string' || !Number.isInteger(data.offset_minutes) ||
        data.offset_minutes < 0 || data.offset_minutes > 1440 ||
        !Number.isFinite(Date.parse(data.now)) || typeof data.timezone !== 'string' ||
        typeof data.military_time !== 'boolean') {
        throw new Error('Invalid Outside status response');
    }
    outside_latest_status = data;
    document.getElementById('outside_time_slider').value = data.offset_minutes;
    update_outside_time_label(data.offset_minutes);
    var weather;
    var condition = typeof data.condition === 'string' ? data.condition : 'conditions unknown';
    if (data.weather === 'FORECAST') {
        weather = 'hourly forecast: ' + condition;
    } else if (data.weather === 'FORECAST_CACHED') {
        weather = 'cached hourly forecast: ' + condition + ' (~)';
    } else if (data.weather === 'LIVE') {
        weather = 'live weather';
    } else if (data.weather === 'CACHED') {
        weather = 'cached weather (WX~)';
    } else if (data.weather === 'PENDING') {
        weather = data.offset_minutes ? 'refreshing forecast (FCST...)' : 'refreshing weather (WX...)';
    } else if (data.weather === 'OFFLINE') {
        weather = 'weather offline (OFFLINE); atmosphere is illustrative';
    } else {
        weather = (data.offset_minutes ? 'forecast unavailable (FCST?)' : 'weather unavailable (WX?)') + '; atmosphere is illustrative';
    }
    var astronomy = data.astronomy === 'READY' ? 'local sun and moon' : data.astronomy === 'LOADING' ? 'loading astronomy' : data.astronomy === 'OFFLINE' ? 'astronomy offline (OFFLINE)' : 'astronomy unavailable (SKY?)';
    document.getElementById('outside_status').textContent = data.season + ' / ' + weather + ' / ' + astronomy;
}

function return_outside_to_now() {
    outside_time_clear_lab = true;
    set_outside_time(0);
}

function set_outside_time(value) {
    var minutes = Number(value);
    document.getElementById('outside_time_slider').value = minutes;
    update_outside_time_label(minutes);
    document.getElementById('outside_time_error').textContent = '';
    outside_time_pending = minutes;
    outside_time_version++;
    if (!outside_time_sending && outside_time_timer === null) {
        outside_time_timer = setTimeout(send_outside_time, 100);
    }
}

async function send_outside_time() {
    outside_time_timer = null;
    var minutes = outside_time_pending;
    var clear_lab = outside_time_clear_lab;
    outside_time_pending = null;
    outside_time_clear_lab = false;
    outside_time_sending = true;
    var version = outside_time_version;
    var controller = new AbortController();
    var timeout = setTimeout(function () { controller.abort(); }, 10000);
    try {
        var response = await fetch('api/outside/time', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ offset_minutes: minutes, clear_lab: clear_lab }),
            signal: controller.signal
        });
        var data = await response.json();
        if (!response.ok) {
            throw new Error(data.error || 'HTTP ' + response.status);
        }
        if (version === outside_time_version && global_current_mode === 'OUTSIDE') {
            apply_outside_status(data);
        }
    } catch (error) {
        if (version === outside_time_version) {
            document.getElementById('outside_time_error').textContent = 'Could not update Outside preview: ' + error.message;
            console.error('Outside time request failed', error);
        }
    } finally {
        clearTimeout(timeout);
        outside_time_sending = false;
        if (outside_time_pending !== null) {
            outside_time_timer = setTimeout(send_outside_time, 100);
        } else if (global_current_mode === 'OUTSIDE' && !outside_status_request) {
            clearTimeout(outside_status_timer);
            update_outside_status();
        }
    }
}

async function update_outside_status() {
    var controller = new AbortController();
    outside_status_request = controller;
    var timeout = setTimeout(function () { controller.abort(); }, 10000);
    var status = document.getElementById('outside_status');
    var version = outside_time_version;
    try {
        var response = await fetch('api/outside/status', { signal: controller.signal, cache: 'no-store' });
        if (!response.ok) {
            throw new Error('HTTP ' + response.status);
        }
        var data = await response.json();
        if (global_current_mode === 'OUTSIDE' && outside_status_request === controller &&
            version === outside_time_version && !outside_time_sending && outside_time_pending === null) {
            apply_outside_status(data);
        }
    } catch (error) {
        if (global_current_mode === 'OUTSIDE' && outside_status_request === controller) {
            status.textContent = 'Outside status unavailable: ' + error.message;
            console.error('Outside status request failed', error);
        }
    } finally {
        clearTimeout(timeout);
        if (outside_status_request === controller) {
            outside_status_request = null;
            if (global_current_mode === 'OUTSIDE') {
                outside_status_timer = setTimeout(update_outside_status, outside_latest_status && outside_latest_status.astronomy === 'LOADING' ? 1000 : 5000);
            }
        }
    }
}

window.onload = function () {
    update_sign_status();
    document.getElementById("game_player_name").value = get_saved_game_player_name();
    setInterval(poll_flagquiz_state, 1000);
    document.addEventListener("visibilitychange", poll_flagquiz_state);
    update_brightness_slider();
    update_volume_slider();
    set_version();
    update_device_info();
    setInterval(update_device_info, 10000);
    get_audio_support();
    get_radio_support();
    setup_matrix_preview();
    setup_radio_dial();
    setup_free_sketch();
    setup_flagquiz_drawing();

    recordButton = document.getElementById('record_button');

    document.getElementById("config").onsubmit = function (e) {
        e.preventDefault();
        var confdiv = document.getElementById("config");
        var settings = {};
        confdiv.querySelectorAll("input[name], select[name]").forEach(function (input) {
            settings[input.name] = input.type == "checkbox" ? String(input.checked) : input.value;
        });

        var btn = document.getElementById("submit_config_button");
        var originalHtml = btn.innerHTML;
        btn.disabled = true;
        btn.classList.remove("config-save-success");
        btn.classList.remove("config-save-error");

        fetch("api/write_config", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(settings)
        })
            .then(async (resp) => {
                let body = null;
                try {
                    body = await resp.json();
                } catch (_) {
                    body = null;
                }

                if (!resp.ok || !body || body.ok !== true) {
                    throw new Error((body && body.error) ? body.error : ("HTTP " + resp.status));
                }

                btn.classList.add("config-save-success");
                // RADIO_SERVER decides whether the Radio button shows.
                get_radio_support();
                btn.innerHTML = originalHtml +
                    " <span class=\"config-save-icon\" aria-hidden=\"true\">" +
                    "<svg viewBox=\"0 0 24 24\" width=\"26\" height=\"26\" focusable=\"false\" role=\"img\" aria-label=\"Saved\">" +
                    "<path d=\"M20 6L9 17l-5-5\" fill=\"none\" stroke=\"currentColor\" stroke-width=\"3\" stroke-linecap=\"round\" stroke-linejoin=\"round\"/>" +
                    "</svg></span>";

                window.setTimeout(function () {
                    btn.classList.remove("config-save-success");
                    btn.innerHTML = originalHtml;
                }, 2000);
            })
            .catch((err) => {
                console.error("write_config failed:", err);
                btn.classList.add("config-save-error");
                alert("Settings not saved: " + err.message);
                window.setTimeout(function () {
                    btn.classList.remove("config-save-error");
                }, 2000);
            })
            .finally(() => {
                btn.disabled = false;
            });
    }

    document.getElementById("brightness_slider").oninput = function () {
        set_slider_display(this, "brightness_value");
        call_endpoint("/set_brightness/" + this.value);
    }

    document.getElementById("volume_slider").oninput = function () {
        set_slider_display(this, "volume_value");
        // amixer spawns a process per call, so don't fire one per pixel of drag
        clearTimeout(volume_send_timer);
        var value = this.value;
        volume_send_timer = setTimeout(function () {
            call_endpoint("/set_volume/" + value);
        }, 100);
    }

    document.getElementById("custom_message").oninput = function () {
        // The leading "a" keeps the message segment non-empty; the server strips it.
        call_endpoint("/set_custom_message/" + encodeURIComponent("a" + this.value));
    }

    document.getElementById("mandelbrot_slider").oninput = function () {
        call_endpoint("/set_mandelbrot_colorscale/" + this.value);
    }

    document.getElementById("pong_player1_slider").oninput = function () {
        call_endpoint("/set_pong_player_1/" + encodeURIComponent(this.value));
    }

    document.getElementById("pong_player2_slider").oninput = function () {
        call_endpoint("/set_pong_player_2/" + encodeURIComponent(this.value));
    }

    document.getElementById("lightning_slider").oninput = function () {
        call_endpoint("/lightning/" + this.value);
    }
    sync_lightning_controls();

    toggle_switch.onchange = function () {
        if (document.getElementById("toggle_switch").checked) {
            call_endpoint('/turn_on')
            call_endpoint("/get_mode", function (current_mode) {
                if (current_mode && current_mode !== "0") {
                    show_mode_controls(current_mode);
                }
            });
        } else {
            call_endpoint('/turn_off')
            clear_current_mode_button();
        }
    }

}

function set_version() {
    call_endpoint("/version", function (version) {
        document.getElementById('version').textContent = version;
    });
}

function update_device_info() {
    call_endpoint("/device_info", function (response) {
        var info = JSON.parse(response);

        document.getElementById('di_hostname').textContent = info.hostname || '—';
        document.getElementById('di_ip').textContent = info.ip_address || '—';

        if (info.cpu_temp_c !== null) {
            document.getElementById('di_cpu_temp').textContent = info.cpu_temp_c + '°C';
        } else {
            document.getElementById('di_cpu_temp').textContent = 'N/A';
        }

        if (info.disk_usage_percent !== null) {
            document.getElementById('di_disk').textContent = info.disk_usage_percent + '% (' + info.disk_used_gb + ' / ' + info.disk_total_gb + ' GB)';
        } else {
            document.getElementById('di_disk').textContent = 'N/A';
        }

        if (info.mem_usage_percent !== null) {
            document.getElementById('di_mem').textContent = info.mem_usage_percent + '% (' + Math.round(info.mem_used_mb) + ' / ' + Math.round(info.mem_total_mb) + ' MB)';
        } else {
            document.getElementById('di_mem').textContent = 'N/A';
        }

        document.getElementById('di_uptime').textContent = info.uptime || '—';
    });
}

function report_audio_error(err) {
    console.error("Audio failed:", err);
    alert("Audio failed: " + err.message);
}

// One AudioContext and mic source feed both the record button and the Live button.
async function open_microphone(stream) {
    var context;
    try {
        context = new AudioContext();
        await context.audioWorklet.addModule("pcm-recorder.js");
        var source = context.createMediaStreamSource(stream);
        return {
            recorder: create_microphone_recorder(context, source, stream),
            live: create_live_talker(context, source, stream)
        };
    } catch (err) {
        stream.getTracks().forEach(function (track) { track.stop(); });
        if (context) {
            await context.close();
        }
        throw err;
    }
}

function create_microphone_recorder(context, source, stream) {
    var node = new AudioWorkletNode(context, "planesign-pcm-recorder");
    source.connect(node);
    // The processor leaves its output silent; connecting it keeps capture running.
    node.connect(context.destination);
    var chunks = [];
    var recording = {
        state: "inactive",
        start: function () {
            chunks = [];
            recording.state = "recording";
            node.port.postMessage({ type: "start", maxBytes: MAX_MIC_AUDIO_BYTES });
            context.resume().catch(fail);
        },
        stop: function () {
            recording.state = "stopping";
            node.port.postMessage({ type: "stop" });
        }
    };
    function fail(err) {
        node.port.postMessage({ type: "cancel" });
        chunks = [];
        recording.state = "inactive";
        document.getElementById("mic-icon").style.fill = "#1E2D70";
        report_audio_error(err);
    }
    node.onprocessorerror = function () {
        fail(new Error("Microphone processing failed. Reload the page to try again."));
        recording.state = "unavailable";
    };
    stream.getAudioTracks().forEach(function (track) {
        track.addEventListener("ended", function () {
            fail(new Error("The microphone was disconnected. Reload the page to reconnect."));
            recording.state = "unavailable";
        });
    });
    node.port.onmessage = function (event) {
        var data = event.data;
        if (data.type === "data") {
            chunks.push(data.buffer);
        } else if (data.type === "stop") {
            recording.state = "inactive";
            try {
                var wav = encode_recording_wav(chunks, data.sampleRate, data.channels);
                chunks = [];
                on_recording_ready(wav);
            } catch (err) {
                fail(err);
            }
        } else if (data.type === "error") {
            fail(new Error(data.message));
        }
    };
    return recording;
}

var LIVE_CHUNK_SECONDS = 0.02;
// Audio the socket may hold while Wi-Fi stalls; past this the page drops chunks instead of sending stale audio.
var LIVE_MAX_BUFFERED_SECONDS = 0.25;
var LIVE_READY = "Hold to talk live";
// Every Live button shares one talk, so Free Sketch's can talk while its camera streams. ready is the idle status.
// A toggle button talks from one tap to the next instead of while held, leaving the hand free to aim the camera.
var LIVE_CONTROLS = [
    { button: "live_button", status: "live_status", ready: LIVE_READY, toggle: false },
    { button: "free_sketch_live", status: "free_sketch_live_status", ready: "", toggle: true }
];

function secure_page_url() {
    return "https://" + window.location.host + window.location.pathname + window.location.search + window.location.hash;
}

// The Live buttons: audio streamed to the sign's speaker (planesign/mic_stream.py) while held or toggled on.
// Returns { stop_toggled }, which ends a talk started by a toggle button.
function create_live_talker(context, source, stream) {
    var node = new AudioWorkletNode(context, "planesign-pcm-streamer");
    source.connect(node);
    // The processor's output is silent; connecting it keeps capture running.
    node.connect(context.destination);
    var controls = LIVE_CONTROLS.map(function (control) {
        return {
            button: document.getElementById(control.button),
            status: document.getElementById(control.status),
            ready: control.ready,
            toggle: control.toggle
        };
    });
    var maxBuffered = Math.round(context.sampleRate * LIVE_MAX_BUFFERED_SECONDS) * 2;
    var socket = null;
    var opening = null;
    var talk_id = 0;
    var held = false;
    var active = null;  // the control that started the talk
    var streaming = false;
    var unavailable = false;

    // A null text shows each control's own idle status.
    function show(state, text) {
        controls.forEach(function (control) {
            control.button.dataset.state = state;
            control.status.textContent = text === null ? control.ready : text;
            if (control.toggle) {
                control.button.textContent = state === "idle" ? "🎤 Live" : "🎤 Stop Live";
                control.button.setAttribute("aria-pressed", state === "idle" ? "false" : "true");
            }
        });
    }

    function connect() {
        if (socket) {
            return Promise.resolve(socket);
        }
        if (!opening) {
            opening = new Promise(function (resolve, reject) {
                var url = new URL("api/mic/stream", window.location.href);
                url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
                var ws = new WebSocket(url.href);
                ws.binaryType = "arraybuffer";
                ws.onopen = function () {
                    opening = null;
                    socket = ws;
                    resolve(ws);
                };
                ws.onmessage = on_message;
                ws.onclose = function (event) {
                    opening = null;
                    reject(new Error("closed"));
                    if (socket !== ws) {
                        return;
                    }
                    socket = null;
                    if (held) {
                        end(event.code === 1001 ? "The sign is restarting." : "Lost the connection to the sign.");
                    }
                };
            });
        }
        return opening;
    }

    function on_message(event) {
        var message;
        try {
            message = JSON.parse(event.data);
        } catch (err) {
            return;
        }
        if (message.id !== talk_id) {
            return;
        }
        if (message.type === "live" && held) {
            show("live", message.playback === "sign" ? "On air" : "On air (the emulator plays nothing)");
        } else if (message.type === "ended") {
            end(message.message);
        }
    }

    function end(text) {
        held = false;
        streaming = false;
        node.port.postMessage({ type: "stop" });
        show("idle", text);
    }

    async function start(control) {
        held = true;
        active = control;
        var id = ++talk_id;
        // Resume inside the gesture: browsers keep an AudioContext created without one suspended.
        context.resume().catch(function () {});
        show("connecting", "Connecting…");
        var ws;
        try {
            ws = await connect();
        } catch (err) {
            if (held && id === talk_id) {
                end("Could not connect to the sign.");
            }
            return;
        }
        if (!held || id !== talk_id) {
            return;
        }
        ws.send(JSON.stringify({ type: "start", id: id, rate: context.sampleRate }));
        streaming = true;
        node.port.postMessage({ type: "start", frames: Math.round(context.sampleRate * LIVE_CHUNK_SECONDS) });
    }

    function release() {
        if (!held) {
            return;
        }
        held = false;
        node.port.postMessage({ type: "stop" });
        if (streaming && socket) {
            socket.send(JSON.stringify({ type: "stop", id: talk_id }));
        }
        streaming = false;
        show("idle", null);
    }

    function wire_hold(control) {
        var button = control.button;
        function let_go() {
            if (active === control) {
                release();
            }
        }
        button.style.touchAction = "none";
        button.addEventListener("pointerdown", function (event) {
            if (event.button !== 0 || held || unavailable) {
                return;
            }
            button.setPointerCapture(event.pointerId);
            start(control);
        });
        button.addEventListener("pointerup", let_go);
        button.addEventListener("pointercancel", let_go);
        button.addEventListener("lostpointercapture", let_go);
        button.addEventListener("contextmenu", function (event) { event.preventDefault(); });
    }

    function wire_toggle(control) {
        control.button.addEventListener("click", function () {
            if (held) {
                release();
            } else if (!unavailable) {
                start(control);
            }
        });
    }

    node.port.onmessage = function (event) {
        if (streaming && socket && socket.bufferedAmount <= maxBuffered) {
            socket.send(event.data);
        }
    };
    node.onprocessorerror = function () {
        unavailable = true;
        end("Microphone processing failed. Reload the page to try again.");
    };
    stream.getAudioTracks().forEach(function (track) {
        track.addEventListener("ended", function () {
            unavailable = true;
            end("The microphone was disconnected. Reload the page to reconnect.");
        });
    });

    controls.forEach(function (control) {
        (control.toggle ? wire_toggle : wire_hold)(control);
        control.button.hidden = false;
    });
    window.addEventListener("blur", release);
    show("idle", null);
    return {
        stop_toggled: function () {
            if (held && active.toggle) {
                release();
            }
        }
    };
}

function start_recording(event) {
    if (!recorder || recorder.state !== "inactive" || event.button !== 0) {
        return;
    }
    try {
        recordButton.setPointerCapture(event.pointerId);
        recorder.start();
        document.getElementById("mic-icon").style.fill = "red";
    } catch (err) {
        report_audio_error(err);
    }
}

function stop_recording() {
    if (recorder && recorder.state === "recording") {
        recorder.stop();
    }
    document.getElementById("mic-icon").style.fill = "#1E2D70";
}

function encode_recording_wav(chunks, sampleRate, channels) {
    var dataSize = chunks.reduce(function (size, chunk) { return size + chunk.byteLength; }, 0);
    if (dataSize + 44 > MAX_MIC_AUDIO_BYTES) {
        throw new Error("Microphone recordings must not exceed 32 MiB. Please record a shorter message.");
    }
    if (!dataSize || channels < 1 || channels > 2 || sampleRate < 8000 || sampleRate > 192000 || dataSize % (channels * 2) !== 0) {
        throw new Error("Recording must contain mono or stereo audio at 8-192 kHz.");
    }
    var header = new ArrayBuffer(44);
    var view = new DataView(header);
    function writeString(offset, text) {
        for (var i = 0; i < text.length; i++) {
            view.setUint8(offset + i, text.charCodeAt(i));
        }
    }
    writeString(0, "RIFF");
    view.setUint32(4, 36 + dataSize, true);
    writeString(8, "WAVE");
    writeString(12, "fmt ");
    view.setUint32(16, 16, true);
    view.setUint16(20, 1, true);
    view.setUint16(22, channels, true);
    view.setUint32(24, sampleRate, true);
    view.setUint32(28, sampleRate * channels * 2, true);
    view.setUint16(32, channels * 2, true);
    view.setUint16(34, 16, true);
    writeString(36, "data");
    view.setUint32(40, dataSize, true);
    return new Blob([header].concat(chunks), { type: "audio/wav" });
}

async function on_recording_ready(wav) {
    try {
        var resp = await fetch("api/play_mic_audio", { method: "POST", body: wav });
        var body = await resp.json().catch(function () { return null; });
        if (!resp.ok || !body || body.ok !== true) {
            throw new Error((body && body.error) || (resp.status === 413 ? "Microphone recordings must not exceed 32 MiB." : "Microphone upload failed (HTTP " + resp.status + ")."));
        }
        if (body.playback === "browser") {
            var url = URL.createObjectURL(wav);
            var audio = new Audio(url);
            audio.onended = function () { URL.revokeObjectURL(url); };
            audio.onerror = function () {
                URL.revokeObjectURL(url);
                report_audio_error(new Error("Browser microphone playback failed."));
            };
            try {
                await audio.play();
            } catch (err) {
                URL.revokeObjectURL(url);
                throw err;
            }
        }
    } catch (err) {
        report_audio_error(err);
    }
}

function call_endpoint(endpoint, callback, on_complete) {
    var request = new XMLHttpRequest();
    request.onreadystatechange = function () {
        if (this.readyState === 4) {
            if (request.status == 200 && callback) {
                callback(request.responseText);
            }
            // Runs for failures too, so callers tracking in-flight requests always settle.
            if (on_complete) {
                on_complete(request.status);
            }
        }
    }
    request.open('GET', "api" + endpoint, true);
    request.send();
}

function post_json_endpoint(endpoint, data, callback) {
    fetch("api" + endpoint, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(data || {})
    })
        .then(async function (resp) {
            var body = await resp.json().catch(function () { return null; });
            if (!resp.ok || !body || body.ok !== true) {
                throw new Error((body && body.error) ? body.error : ("HTTP " + resp.status));
            }
            if (callback) {
                callback(body);
            }
        })
        .catch(function (err) {
            console.error(endpoint + " failed:", err);
        });
}

function flagquiz_error(message) {
    var error = document.getElementById("flagquiz_error");
    if (error) {
        error.textContent = message || "";
    }
}

function get_game_player_id() {
    if (flagquiz_player_id) {
        return flagquiz_player_id;
    }

    try {
        flagquiz_player_id = localStorage.getItem("planesign_game_player_id");
    } catch (error) {
        console.error("Could not read the saved game player identity", error);
    }
    if (flagquiz_player_id) {
        return flagquiz_player_id;
    }

    var bytes = new Uint8Array(16);
    crypto.getRandomValues(bytes);
    bytes[6] = (bytes[6] & 0x0f) | 0x40;
    bytes[8] = (bytes[8] & 0x3f) | 0x80;
    var hex = Array.from(bytes, function (value) { return value.toString(16).padStart(2, "0"); }).join("");
    flagquiz_player_id = hex.slice(0, 8) + "-" + hex.slice(8, 12) + "-" + hex.slice(12, 16) + "-" + hex.slice(16, 20) + "-" + hex.slice(20);
    try {
        localStorage.setItem("planesign_game_player_id", flagquiz_player_id);
    } catch (error) {
        console.error("Could not save the game player identity", error);
    }
    return flagquiz_player_id;
}

function get_saved_game_player_name() {
    try {
        return localStorage.getItem("planesign_game_player_name") || "";
    } catch (error) {
        console.error("Could not read the saved game player name", error);
        return "";
    }
}

async function flagquiz_request(endpoint, data) {
    var options = data === undefined ? {} : {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(data)
    };
    var response = await fetch("api" + endpoint, options);
    var body = await response.json().catch(function () { return null; });
    if (!response.ok || !body || body.ok !== true) {
        throw new Error((body && body.error) || ("HTTP " + response.status));
    }
    return body;
}

function select_flagquiz_difficulty(difficulty) {
    flagquiz_selected_difficulty = difficulty;
    flagquiz_error("");
    render_flagquiz_difficulty_selection();
    flagquiz_request("/games/flagquiz/difficulty", {
        difficulty: difficulty
    }).then(function () {
        poll_flagquiz_state();
    }).catch(function (error) {
        flagquiz_error(error.message);
    });
}

function render_flagquiz_difficulty_selection() {
    document.querySelectorAll("[data-flagquiz-difficulty]").forEach(function (button) {
        var selected = button.dataset.flagquizDifficulty === flagquiz_selected_difficulty;
        button.setAttribute("aria-pressed", selected ? "true" : "false");
    });
}

function select_flagquiz_study(code, side) {
    flagquiz_error("");
    var data = code === undefined ? {} : side === "right" ? { compare_code: code } : { code: code };
    if (code === undefined) {
        document.getElementById("flagquiz_study_input").value = "";
        document.getElementById("flagquiz_study_compare_input").value = "";
    }
    flagquiz_request("/games/flagquiz/study", data)
        .then(function () {
            poll_flagquiz_state();
        })
        .catch(function (error) {
            flagquiz_error(error.message);
        });
}

function flagquiz_study_action(action) {
    flagquiz_error("");
    flagquiz_request("/games/flagquiz/study", { action: action })
        .then(function () {
            poll_flagquiz_state();
        })
        .catch(function (error) {
            flagquiz_error(error.message);
        });
}

function clear_flagquiz_study_comparison() {
    flagquiz_error("");
    document.getElementById("flagquiz_study_compare_input").value = "";
    document.getElementById("flagquiz_study_compare_suggestions").replaceChildren();
    flagquiz_request("/games/flagquiz/study", { compare_code: null })
        .then(function () {
            poll_flagquiz_state();
        })
        .catch(function (error) {
            flagquiz_error(error.message);
        });
}

function render_flagquiz_study_selection(study) {
    var button = document.querySelector("[data-flagquiz-study]");
    var selected = Boolean(study && study.active);
    button.setAttribute("aria-pressed", selected ? "true" : "false");
    document.getElementById("flagquiz_study_panel").hidden = !selected;
    document.getElementById("flagquiz_study_pause").disabled = !selected || !study.cycling;
    document.getElementById("flagquiz_study_pause").textContent = study && study.paused ? "Unpause" : "Pause";
    document.getElementById("flagquiz_study_compare_clear").hidden = !selected || !study.comparison;
    if (selected) {
        var leftInput = document.getElementById("flagquiz_study_input");
        var rightInput = document.getElementById("flagquiz_study_compare_input");
        if (document.activeElement !== leftInput && study.name) {
            leftInput.value = study.name;
        }
        if (document.activeElement !== rightInput) {
            rightInput.value = study.comparison ? study.comparison.name : "";
        }
    }
}

function start_flagquiz() {
    var button = document.getElementById("flagquiz_start_button");
    button.disabled = true;
    flagquiz_error("");
    flagquiz_request("/games/flagquiz/start", {
        difficulty: flagquiz_selected_difficulty || "easy",
        player_id: get_game_player_id()
    }).then(function () {
        set_current_mode_button("FLAGQUIZ");
        document.getElementById("flagquiz_div").hidden = false;
        document.getElementById("flagquiz_game").hidden = false;
        flagquiz_round_id = null;
        poll_flagquiz_state();
    }).catch(function (error) {
        flagquiz_error(error.message);
    }).finally(function () {
        button.disabled = false;
    });
}

function end_flagquiz() {
    var button = document.getElementById("flagquiz_end_button");
    button.disabled = true;
    flagquiz_error("");
    flagquiz_request("/games/flagquiz/end", {}).then(function () {
        if (flagquiz_latest_state) {
            flagquiz_latest_state.end_requested = true;
            render_flagquiz_state(flagquiz_latest_state);
        }
        poll_flagquiz_state();
    }).catch(function (error) {
        flagquiz_error(error.message);
    }).finally(function () {
        button.disabled = Boolean(flagquiz_latest_state && flagquiz_latest_state.end_requested);
    });
}

function rename_game_player() {
    var name = document.getElementById("game_player_name").value.trim();
    flagquiz_error("");
    flagquiz_request("/games/player", {
        player_id: get_game_player_id(),
        name: name
    }).then(function (response) {
        try {
            localStorage.setItem("planesign_game_player_name", response.player.name);
        } catch (error) {
            console.error("Could not save the game player name", error);
        }
        document.getElementById("game_player_name").value = response.player.name;
        poll_flagquiz_state();
    }).catch(function (error) {
        flagquiz_error(error.message);
    });
}

function poll_flagquiz_state() {
    var panel = document.getElementById("flagquiz_div");
    if (global_current_mode !== "FLAGQUIZ" || !panel || panel.hidden || document.visibilityState !== "visible" || flagquiz_poll_in_progress) {
        return;
    }

    flagquiz_poll_in_progress = true;
    var playerId = get_game_player_id();
    var name = get_saved_game_player_name();
    var endpoint = "/games/flagquiz/state?player_id=" + encodeURIComponent(playerId);
    if (name) {
        endpoint += "&name=" + encodeURIComponent(name);
    }
    flagquiz_request(endpoint)
        .then(function (state) {
            flagquiz_error("");
            flagquiz_latest_state = state;
            if (state.player && state.player.name) {
                try {
                    localStorage.setItem("planesign_game_player_name", state.player.name);
                } catch (error) {
                    console.error("Could not save the game player name", error);
                }
                var nameInput = document.getElementById("game_player_name");
                if (document.activeElement !== nameInput) {
                    nameInput.value = state.player.name;
                }
            }
            render_flagquiz_state(state);
        })
        .catch(function (error) {
            flagquiz_error(error.message);
        })
        .finally(function () {
            flagquiz_poll_in_progress = false;
        });
}

function render_flagquiz_state(state) {
    var game = document.getElementById("flagquiz_game");
    game.hidden = false;
    if (!flagquiz_selected_difficulty) {
        flagquiz_selected_difficulty = state.selected_difficulty || state.difficulty || "easy";
    }
    render_flagquiz_difficulty_selection();
    render_flagquiz_study_selection(state.study);
    var startButton = document.getElementById("flagquiz_start_button");
    var endButton = document.getElementById("flagquiz_end_button");
    startButton.textContent = state.in_progress ? "Restart Game" : "Start Game";
    endButton.hidden = !state.in_progress;
    endButton.disabled = Boolean(state.end_requested);
    endButton.textContent = state.end_requested ? "Ending After This Question" : "End Game";

    var current = state.current;
    var isVexillologist = state.difficulty === "vexillologist";
    var drawingActive = isVexillologist && current && state.vexillologist_phase === "question";
    var progress;
    if (state.study && state.study.active && !state.in_progress) {
        progress = state.study.cycling
            ? "Study mode · Flag " + state.study.position + " / " + state.study.total
            : "Study mode · " + state.study.name;
    } else if (!state.difficulty) {
        progress = "Select a difficulty and press Start Game when everyone is ready.";
    } else if (state.countdown !== null && state.countdown !== undefined) {
        progress = "Starting in " + state.countdown + "...";
    } else if (state.sudden_death_notice) {
        progress = "Sudden death begins in " + state.notice_seconds + "s · tied scores";
    } else if (state.difficulty === "vexillologist" && state.vexillologist_phase === "time_up") {
        progress = "Time's up! Drawings are being revealed.";
    } else if (state.difficulty === "vexillologist" && state.vexillologist_phase === "comparison") {
        progress = "Reviewing drawings · Question " + state.question_number + " / " + state.total;
    } else if (state.difficulty === "vexillologist" && state.vexillologist_phase === "question_pause") {
        progress = "Question " + state.question_number + " / " + state.total;
    } else if (state.complete) {
        progress = state.tie
            ? "It's a tie! · " + state.question_number + " questions"
            : "Complete · " + state.question_number + " questions";
    } else if (state.sudden_death) {
        progress = "Sudden death · Question " + state.question_number + " · " + state.seconds_left + "s";
    } else {
        progress = "Question " + state.question_number + " / " + state.total + " · " + state.seconds_left + "s";
    }
    document.getElementById("flagquiz_question_progress").textContent = progress;
    var flag = document.getElementById("flagquiz_flag");
    var studyVisible = Boolean(state.study && state.study.active && !state.in_progress);
    var displayCountry = isVexillologist ? (studyVisible ? state.study : null) : current || (studyVisible ? state.study : null);
    var comparison = studyVisible ? state.study.comparison : null;
    var flagDisplay = document.getElementById("flagquiz_flag_display");
    flagDisplay.hidden = (isVexillologist && !studyVisible) || !displayCountry;
    flagDisplay.classList.toggle("is-comparing", Boolean(comparison));
    flag.hidden = !displayCountry;
    if (!displayCountry) {
        flag.removeAttribute("src");
    }
    if (displayCountry) {
        var imagePath = "api/games/flagquiz/flag/" + encodeURIComponent(displayCountry.code);
        if (flag.getAttribute("src") !== imagePath) {
            flag.src = imagePath;
        }
        flag.alt = current ? "Current quiz flag" : displayCountry.name + " flag";
    }
    var compareFlag = document.getElementById("flagquiz_compare_flag");
    compareFlag.hidden = !comparison;
    if (!comparison) {
        compareFlag.removeAttribute("src");
        compareFlag.alt = "";
    } else {
        var compareImagePath = "api/games/flagquiz/flag/" + encodeURIComponent(comparison.code);
        if (compareFlag.getAttribute("src") !== compareImagePath) {
            compareFlag.src = compareImagePath;
        }
        compareFlag.alt = comparison.name + " flag";
    }

    var drawingPanel = document.getElementById("flagquiz_vexillologist");
    drawingPanel.hidden = !drawingActive;
    var drawingCanvas = document.getElementById("flagquiz_drawing_canvas");
    drawingCanvas.style.pointerEvents = drawingActive ? "auto" : "none";
    if (drawingActive) {
        document.getElementById("flagquiz_drawing_prompt").textContent = current.name;
        configure_flagquiz_drawing(current.width, current.height, state.round_id);
    }

    var feedback = document.getElementById("flagquiz_feedback");
    var gameResult = document.getElementById("flagquiz_game_result");
    gameResult.textContent = "";
    if (studyVisible) {
        feedback.textContent = comparison
            ? state.study.name + " vs " + comparison.name
            : state.study.name;
    } else if (isVexillologist && state.your_vexillologist_score !== null && state.last_result &&
        (!state.vexillologist_phase || state.vexillologist_phase === "question")) {
        feedback.textContent = "Previous: " + state.last_result.correct_name + " ";
        var previousScore = document.createElement("span");
        previousScore.textContent = "+" + state.your_vexillologist_score;
        previousScore.style.color = get_flagquiz_vexillologist_score_color(state.your_vexillologist_score);
        feedback.appendChild(previousScore);
        feedback.appendChild(document.createTextNode(" points"));
    } else if (isVexillologist && state.your_vexillologist_score !== null &&
        state.vexillologist_phase !== "question" && state.last_result &&
        state.last_result.round_id === state.round_id) {
        feedback.textContent = "Your drawing scored +" + state.your_vexillologist_score + "/20.";
    } else if (isVexillologist && state.vexillologist_phase && state.vexillologist_phase !== "question") {
        feedback.textContent = "Your drawing is being scored.";
    } else if (!state.difficulty) {
        feedback.textContent = "";
    } else if (state.your_answer) {
        feedback.textContent = state.your_answer.correct ? "Your answer is correct!" : "Your answer is incorrect.";
    } else if (state.last_result && !isVexillologist) {
        var personalResult = state.last_result.answers.find(function (answer) {
            return answer.id === get_game_player_id();
        });
        var wasCorrect = Boolean(personalResult && personalResult.correct);
        feedback.textContent = "Previous Answer: " + state.last_result.correct_name + " ";
        var resultMark = document.createElement("span");
        resultMark.className = wasCorrect ? "flagquiz_result_correct" : "flagquiz_result_incorrect";
        resultMark.textContent = wasCorrect ? "✓" : "✕";
        resultMark.setAttribute("role", "img");
        resultMark.setAttribute("aria-label", wasCorrect ? "You got it right" : "You got it wrong");
        feedback.appendChild(resultMark);
    } else {
        feedback.textContent = state.complete ? "Quiz complete!" : "";
    }
    if (!studyVisible && state.complete && state.tie) {
        gameResult.textContent = "It's a tie!";
    } else if (!studyVisible && state.complete && state.winner) {
        gameResult.textContent = state.winner.name + " WINS! Accuracy: " + state.winner.accuracy + "%";
    } else {
        gameResult.textContent = "";
    }

    var answers = document.getElementById("flagquiz_answers");
    var expert = document.getElementById("flagquiz_expert");
    var isExpert = state.difficulty === "expert";
    answers.hidden = isExpert || isVexillologist || !current;
    expert.hidden = !isExpert || !current;
    var sameRound = flagquiz_round_id === state.round_id;
    if (!sameRound) {
        flagquiz_round_id = state.round_id;
        document.getElementById("flagquiz_expert_input").value = "";
        document.getElementById("flagquiz_suggestions").replaceChildren();
    }

    if (!sameRound || !flagquiz_answer_in_progress) {
        answers.replaceChildren();
        if (current && !isExpert && !isVexillologist) {
            state.current.options.forEach(function (option) {
                var button = document.createElement("button");
                button.type = "button";
                button.className = "flagquiz_answer_button";
                button.textContent = option.key + ". " + option.name;
                button.disabled = Boolean(state.your_answer) || flagquiz_answer_in_progress;
                button.addEventListener("click", function () {
                    submit_flagquiz_answer(option.key, button);
                });
                answers.appendChild(button);
            });
        }
    } else {
        answers.querySelectorAll("button").forEach(function (button) {
            button.disabled = true;
        });
    }

    document.getElementById("flagquiz_expert_input").disabled = !current || Boolean(state.your_answer) || flagquiz_answer_in_progress;
    var pulses = {};
    function collectAnswerPulses(roundId, roundAnswers) {
        if (!roundId || !Array.isArray(roundAnswers)) {
            return;
        }
        roundAnswers.forEach(function (answer) {
            if (!answer.id) {
                return;
            }
            var pulseKey = roundId + ":" + answer.id;
            if (!flagquiz_seen_answer_pulses.has(pulseKey)) {
                flagquiz_seen_answer_pulses.add(pulseKey);
                pulses[answer.id] = answer.correct ? "flagquiz_score_pulse_correct" : "flagquiz_score_pulse_incorrect";
            }
        });
    }
    collectAnswerPulses(state.round_id, state.round_answers);
    if (state.last_result) {
        collectAnswerPulses(state.last_result.round_id, state.last_result.answers);
    }

    var scoreboard = document.getElementById("flagquiz_scoreboard");
    scoreboard.replaceChildren();
    state.players.forEach(function (player) {
        var item = document.createElement("li");
        if (pulses[player.id]) {
            item.classList.add(pulses[player.id]);
        }
        item.textContent = player.name + " — " + player.score + (player.active ? " (active)" : " (away)");
        scoreboard.appendChild(item);
    });
}

function get_flagquiz_vexillologist_score_color(score) {
    if (score < 6) {
        return "rgb(255, 70, 70)";
    }
    if (score < 11) {
        return "rgb(255, 160, 50)";
    }
    if (score < 16) {
        return "rgb(255, 225, 70)";
    }
    return "rgb(100, 255, 130)";
}

function submit_flagquiz_answer(answer, clickedButton) {
    var state = flagquiz_latest_state;
    if (!state || !state.round_id || state.your_answer || flagquiz_answer_in_progress) {
        return;
    }
    flagquiz_answer_in_progress = true;
    document.querySelectorAll("#flagquiz_answers button, #flagquiz_suggestions button").forEach(function (button) {
        button.disabled = true;
    });
    document.getElementById("flagquiz_expert_input").disabled = true;
    flagquiz_request("/games/flagquiz/answer", {
        player_id: get_game_player_id(),
        round_id: state.round_id,
        answer: answer
    }).then(function (result) {
        if (clickedButton) {
            clickedButton.classList.add(result.correct ? "flagquiz_answer_flash_correct" : "flagquiz_answer_flash_incorrect");
        }
        poll_flagquiz_state();
    }).catch(function (error) {
        flagquiz_error(error.message);
        poll_flagquiz_state();
    }).finally(function () {
        flagquiz_answer_in_progress = false;
    });
}

function get_flagquiz_suggestions(query) {
    clearTimeout(flagquiz_suggestion_timer);
    var list = document.getElementById("flagquiz_suggestions");
    list.replaceChildren();
    if (query.trim().length < 1 || !flagquiz_latest_state || flagquiz_latest_state.your_answer || flagquiz_answer_in_progress) {
        return;
    }

    flagquiz_suggestion_timer = setTimeout(function () {
        flagquiz_request("/games/flagquiz/suggestions?q=" + encodeURIComponent(query))
            .then(function (response) {
                if (document.getElementById("flagquiz_expert_input").value !== query) {
                    return;
                }
                response.results.forEach(function (country) {
                    var option = document.createElement("button");
                    option.type = "button";
                    option.className = "flagquiz_suggestion";
                    option.textContent = country.name;
                    option.addEventListener("click", function () {
                        document.getElementById("flagquiz_expert_input").value = country.name;
                        submit_flagquiz_answer(country.code, option);
                    });
                    list.appendChild(option);
                });
            })
            .catch(function (error) {
                flagquiz_error(error.message);
            });
    }, 180);
}

function get_flagquiz_study_suggestions(query, side) {
    clearTimeout(flagquiz_study_suggestion_timer);
    var rightSide = side === "right";
    var inputId = rightSide ? "flagquiz_study_compare_input" : "flagquiz_study_input";
    var list = document.getElementById(rightSide ? "flagquiz_study_compare_suggestions" : "flagquiz_study_suggestions");
    list.replaceChildren();
    if (query.trim().length < 1) {
        return;
    }

    flagquiz_study_suggestion_timer = setTimeout(function () {
        flagquiz_request("/games/flagquiz/suggestions?q=" + encodeURIComponent(query))
            .then(function (response) {
                if (document.getElementById(inputId).value !== query) {
                    return;
                }
                response.results.forEach(function (country) {
                    var option = document.createElement("button");
                    option.type = "button";
                    option.className = "flagquiz_suggestion";
                    option.textContent = country.name;
                    option.addEventListener("click", function () {
                        document.getElementById(inputId).value = country.name;
                        list.replaceChildren();
                        select_flagquiz_study(country.code, side);
                    });
                    list.appendChild(option);
                });
            })
            .catch(function (error) {
                flagquiz_error(error.message);
            });
    }, 180);
}

function setup_free_sketch() {
    var canvas = document.getElementById("free_sketch_canvas");
    if (!canvas) {
        return;
    }

    var context = canvas.getContext("2d");
    context.imageSmoothingEnabled = false;
    context.fillStyle = "#000000";
    context.fillRect(0, 0, canvas.width, canvas.height);

    var hover_canvas = document.getElementById("free_sketch_hover_canvas");
    if (hover_canvas) {
        var hover_context = hover_canvas.getContext("2d");
        hover_context.imageSmoothingEnabled = false;
        hover_context.clearRect(0, 0, hover_canvas.width, hover_canvas.height);
    }

    canvas.addEventListener("pointerdown", function (event) {
        free_sketch_is_drawing = true;
        free_sketch_last_pixel = null;
        canvas.setPointerCapture(event.pointerId);
        paint_free_sketch_pixel(event);
        update_free_sketch_hover(event);
    });

    canvas.addEventListener("pointermove", function (event) {
        if (free_sketch_is_drawing) {
            paint_free_sketch_pixel(event);
        }
        update_free_sketch_hover(event);
    });

    canvas.addEventListener("pointerup", function (event) {
        stop_free_sketch_drawing();
        update_free_sketch_hover(event);
    });
    canvas.addEventListener("pointercancel", function () {
        stop_free_sketch_drawing();
        clear_free_sketch_hover();
    });
    canvas.addEventListener("pointerleave", function () {
        free_sketch_last_pixel = null;
        clear_free_sketch_hover();
    });

    var color = document.getElementById("free_sketch_color");
    if (color) {
        color.addEventListener("input", function () {
            set_free_sketch_eraser(false);
            set_free_sketch_stamp(false);
            set_free_sketch_rainbow(false);
            add_color_to_recent(color.value);
        });
    }

    // Load recent colors from localStorage
    load_recent_colors();

    // Initialize with default state
    update_undo_button_state();
}

function setup_flagquiz_drawing() {
    var canvas = document.getElementById("flagquiz_drawing_canvas");
    if (!canvas) {
        return;
    }
    canvas.getContext("2d").imageSmoothingEnabled = false;
    load_flagquiz_drawing_recent_colors();
    update_flagquiz_drawing_undo_button();
    canvas.addEventListener("pointerdown", function (event) {
        if (!flagquiz_drawing_enabled()) {
            return;
        }
        var pixel = get_flagquiz_drawing_pixel(event);
        if (!pixel) {
            return;
        }
        event.preventDefault();
        if (flagquiz_drawing_tool === "fill") {
            fill_flagquiz_drawing(pixel);
            return;
        }
        flagquiz_drawing_is_painting = true;
        flagquiz_drawing_drag_tool = flagquiz_drawing_tool;
        flagquiz_drawing_shape_start = pixel;
        flagquiz_drawing_last_pixel = null;
        if (flagquiz_drawing_drag_tool === "brush") {
            save_flagquiz_drawing_undo_state();
        }
        canvas.setPointerCapture(event.pointerId);
        if (flagquiz_drawing_drag_tool === "rectangle" || flagquiz_drawing_drag_tool === "circle") {
            preview_flagquiz_drawing_shape(pixel);
        } else {
            paint_flagquiz_drawing(event);
        }
    });
    canvas.addEventListener("pointermove", function (event) {
        if (flagquiz_drawing_is_painting) {
            if (flagquiz_drawing_drag_tool === "rectangle" || flagquiz_drawing_drag_tool === "circle") {
                var pixel = get_flagquiz_drawing_pixel(event, true);
                if (pixel) {
                    preview_flagquiz_drawing_shape(pixel);
                }
            } else {
                paint_flagquiz_drawing(event);
            }
        }
    });
    canvas.addEventListener("pointerup", function (event) {
        var hadGesture = flagquiz_drawing_is_painting;
        if (hadGesture) {
            if (flagquiz_drawing_drag_tool === "rectangle" || flagquiz_drawing_drag_tool === "circle") {
                var pixel = get_flagquiz_drawing_pixel(event, true);
                if (pixel) {
                    save_flagquiz_drawing_undo_state();
                    draw_flagquiz_shape(flagquiz_drawing_drag_tool, flagquiz_drawing_shape_start, pixel, flagquiz_drawing_shape_filled);
                }
            } else {
                paint_flagquiz_drawing(event);
            }
        }
        flagquiz_drawing_is_painting = false;
        flagquiz_drawing_last_pixel = null;
        flagquiz_drawing_drag_tool = null;
        flagquiz_drawing_shape_start = null;
        clear_flagquiz_drawing_preview();
        if (hadGesture) {
            schedule_flagquiz_drawing_sync(true);
        }
    });
    canvas.addEventListener("pointercancel", function () {
        flagquiz_drawing_is_painting = false;
        flagquiz_drawing_last_pixel = null;
        flagquiz_drawing_drag_tool = null;
        flagquiz_drawing_shape_start = null;
        clear_flagquiz_drawing_preview();
    });
}

function is_flagquiz_in_browser_fullscreen() {
    var panel = document.getElementById("flagquiz_div");
    var fullscreenElement = document.fullscreenElement ||
        document.webkitFullscreenElement ||
        document.mozFullScreenElement ||
        document.msFullscreenElement;
    return !!(fullscreenElement && panel && fullscreenElement === panel);
}

function update_flagquiz_fullscreen_ui(is_fullscreen) {
    flagquiz_is_fullscreen = is_fullscreen;

    var panel = document.getElementById("flagquiz_div");
    if (panel) {
        panel.classList.toggle("flagquiz_fullscreen", is_fullscreen);
    }

    document.body.classList.toggle("flagquiz_fullscreen_active", is_fullscreen);
    var toggle = document.getElementById("flagquiz_fullscreen_toggle");
    if (toggle) {
        toggle.textContent = is_fullscreen ? "Exit Full Screen" : "Full Screen";
        toggle.setAttribute("aria-pressed", is_fullscreen ? "true" : "false");
    }
}

function sync_flagquiz_fullscreen_state() {
    update_flagquiz_fullscreen_ui(is_flagquiz_in_browser_fullscreen());
}

function enter_flagquiz_fullscreen() {
    var panel = document.getElementById("flagquiz_div");
    if (!panel || panel.hidden) {
        return;
    }

    update_flagquiz_fullscreen_ui(true);

    var requestFullscreen = panel.requestFullscreen ||
        panel.webkitRequestFullscreen ||
        panel.mozRequestFullScreen ||
        panel.msRequestFullscreen;
    if (!requestFullscreen) {
        return;
    }

    try {
        var request = requestFullscreen.call(panel);
        if (request && typeof request.catch === "function") {
            request.catch(function (error) {
                console.warn("Native fullscreen was unavailable; using the page fullscreen layout.", error);
            });
        }
    } catch (error) {
        console.warn("Native fullscreen was unavailable; using the page fullscreen layout.", error);
    }
}

function exit_flagquiz_fullscreen() {
    if (is_flagquiz_in_browser_fullscreen() && document.exitFullscreen) {
        try {
            var request = document.exitFullscreen();
            if (request && typeof request.then === "function") {
                request.then(function () {
                    update_flagquiz_fullscreen_ui(false);
                }).catch(function (error) {
                    console.warn("Could not exit native fullscreen.", error);
                    update_flagquiz_fullscreen_ui(true);
                });
                return;
            }
        } catch (error) {
            console.warn("Could not exit native fullscreen.", error);
            update_flagquiz_fullscreen_ui(true);
            return;
        }
    } else if (is_flagquiz_in_browser_fullscreen()) {
        var exitFullscreen = document.webkitExitFullscreen ||
            document.mozCancelFullScreen ||
            document.msExitFullscreen;
        if (exitFullscreen) {
            try {
                exitFullscreen.call(document);
                return;
            } catch (error) {
                console.warn("Could not exit native fullscreen.", error);
                update_flagquiz_fullscreen_ui(true);
                return;
            }
        }
    }

    update_flagquiz_fullscreen_ui(false);
}

function toggle_flagquiz_fullscreen() {
    if (is_flagquiz_in_browser_fullscreen() || flagquiz_is_fullscreen) {
        exit_flagquiz_fullscreen();
    } else {
        enter_flagquiz_fullscreen();
    }

    document.addEventListener("webkitfullscreenchange", sync_flagquiz_fullscreen_state);
    document.addEventListener("mozfullscreenchange", sync_flagquiz_fullscreen_state);
    document.addEventListener("MSFullscreenChange", sync_flagquiz_fullscreen_state);
}

function flagquiz_drawing_enabled() {
    return Boolean(
        flagquiz_latest_state &&
        flagquiz_latest_state.difficulty === "vexillologist" &&
        flagquiz_latest_state.current &&
        flagquiz_latest_state.vexillologist_phase === "question"
    );
}

function configure_flagquiz_drawing(width, height, roundId) {
    var canvas = document.getElementById("flagquiz_drawing_canvas");
    if (!canvas || !width || !height || !roundId) {
        return;
    }
    var newRound = flagquiz_drawing_round_id !== roundId;
    if (newRound || canvas.width !== width || canvas.height !== height) {
        canvas.width = width;
        canvas.height = height;
        var previewCanvas = document.getElementById("flagquiz_drawing_preview");
        previewCanvas.width = width;
        previewCanvas.height = height;
        var context = canvas.getContext("2d");
        context.imageSmoothingEnabled = false;
        context.fillStyle = "#000000";
        context.fillRect(0, 0, width, height);
        flagquiz_drawing_round_id = roundId;
        flagquiz_drawing_is_painting = false;
        flagquiz_drawing_last_pixel = null;
        flagquiz_drawing_drag_tool = null;
        flagquiz_drawing_shape_start = null;
        flagquiz_drawing_undo_stack = [];
        update_flagquiz_drawing_undo_button();
        clearTimeout(flagquiz_drawing_sync_timer);
        flagquiz_drawing_sync_timer = null;
        flagquiz_drawing_sync_pending = false;
    }
    var wrap = document.getElementById("flagquiz_drawing_wrap");
    var availableWidth = wrap.parentElement.clientWidth || 520;
    wrap.style.width = Math.min(520, availableWidth, 320 * width / height) + "px";
    wrap.style.setProperty("--flagquiz-drawing-width", width);
    wrap.style.setProperty("--flagquiz-drawing-height", height);
    wrap.style.setProperty("--flagquiz-drawing-ratio", width + " / " + height);
}

function set_flagquiz_drawing_color(color) {
    flagquiz_drawing_color = color;
    var input = document.getElementById("flagquiz_drawing_color");
    if (input && input.value !== color) {
        input.value = color;
    }
}

function add_flagquiz_drawing_recent_color(color) {
    color = color.toLowerCase();
    var index = flagquiz_drawing_recent_colors.indexOf(color);
    if (index !== -1) {
        flagquiz_drawing_recent_colors.splice(index, 1);
    }
    flagquiz_drawing_recent_colors.unshift(color);
    flagquiz_drawing_recent_colors = flagquiz_drawing_recent_colors.slice(0, flagquiz_drawing_max_recent_colors);
    localStorage.setItem("flagquiz_drawing_recent_colors", JSON.stringify(flagquiz_drawing_recent_colors));
    update_flagquiz_drawing_recent_colors();
}

function load_flagquiz_drawing_recent_colors() {
    var stored = localStorage.getItem("flagquiz_drawing_recent_colors");
    if (stored) {
        try {
            flagquiz_drawing_recent_colors = JSON.parse(stored).filter(function (color) {
                return typeof color === "string" && /^#[0-9a-f]{6}$/i.test(color);
            }).slice(0, flagquiz_drawing_max_recent_colors);
        } catch (error) {
            flagquiz_drawing_recent_colors = [];
        }
    }
    update_flagquiz_drawing_recent_colors();
}

function update_flagquiz_drawing_recent_colors() {
    var container = document.getElementById("flagquiz_drawing_recent_colors");
    if (!container) {
        return;
    }
    container.innerHTML = "";
    flagquiz_drawing_recent_colors.forEach(function (color) {
        var button = document.createElement("button");
        button.type = "button";
        button.className = "flagquiz_drawing_swatch";
        button.style.backgroundColor = color;
        button.title = color;
        button.setAttribute("aria-label", "Select custom color " + color);
        button.onclick = function () {
            set_flagquiz_drawing_color(color);
        };
        container.appendChild(button);
    });
}

function save_flagquiz_drawing_undo_state() {
    var canvas = document.getElementById("flagquiz_drawing_canvas");
    var context = canvas.getContext("2d");
    flagquiz_drawing_undo_stack.push(context.getImageData(0, 0, canvas.width, canvas.height));
    if (flagquiz_drawing_undo_stack.length > flagquiz_drawing_max_undo) {
        flagquiz_drawing_undo_stack.shift();
    }
    update_flagquiz_drawing_undo_button();
}

function undo_flagquiz_drawing() {
    var canvas = document.getElementById("flagquiz_drawing_canvas");
    if (!canvas || !flagquiz_drawing_enabled() || flagquiz_drawing_undo_stack.length === 0) {
        return;
    }
    canvas.getContext("2d").putImageData(flagquiz_drawing_undo_stack.pop(), 0, 0);
    clear_flagquiz_drawing_preview();
    update_flagquiz_drawing_undo_button();
    schedule_flagquiz_drawing_sync(true);
}

function update_flagquiz_drawing_undo_button() {
    var button = document.getElementById("flagquiz_drawing_undo");
    if (button) {
        button.disabled = flagquiz_drawing_undo_stack.length === 0;
    }
}

function get_flagquiz_drawing_pixel(event, clampToCanvas) {
    var canvas = document.getElementById("flagquiz_drawing_canvas");
    var rect = canvas.getBoundingClientRect();
    var x = Math.floor((event.clientX - rect.left) * canvas.width / rect.width);
    var y = Math.floor((event.clientY - rect.top) * canvas.height / rect.height);
    if (clampToCanvas) {
        return {
            x: Math.max(0, Math.min(canvas.width - 1, x)),
            y: Math.max(0, Math.min(canvas.height - 1, y))
        };
    }
    if (x < 0 || x >= canvas.width || y < 0 || y >= canvas.height) {
        return null;
    }
    return { x: x, y: y };
}

function paint_flagquiz_drawing(event) {
    var canvas = document.getElementById("flagquiz_drawing_canvas");
    var pixel = get_flagquiz_drawing_pixel(event);
    if (!pixel) {
        return;
    }
    var context = canvas.getContext("2d");
    context.fillStyle = flagquiz_drawing_color;
    var points = flagquiz_drawing_last_pixel
        ? bresenham_line(flagquiz_drawing_last_pixel.x, flagquiz_drawing_last_pixel.y, pixel.x, pixel.y)
        : [pixel];
    var size = Number(document.getElementById("flagquiz_drawing_brush").value);
    var offset = Math.floor((size - 1) / 2);
    points.forEach(function (point) {
        context.fillRect(point.x - offset, point.y - offset, size, size);
    });
    flagquiz_drawing_last_pixel = pixel;
    schedule_flagquiz_drawing_sync(false);
}

function select_flagquiz_drawing_tool(tool) {
    if (["brush", "fill", "rectangle", "circle"].indexOf(tool) === -1) {
        return;
    }
    flagquiz_drawing_tool = tool;
    document.querySelectorAll("[data-flagquiz-tool]").forEach(function (button) {
        var selected = button.dataset.flagquizTool === tool;
        button.classList.toggle("active", selected);
        button.setAttribute("aria-pressed", selected ? "true" : "false");
    });
    var canvas = document.getElementById("flagquiz_drawing_canvas");
    if (canvas) {
        canvas.style.cursor = tool === "fill" ? "cell" : "crosshair";
    }
}

function set_flagquiz_drawing_shape_filled(filled) {
    flagquiz_drawing_shape_filled = Boolean(filled);
    [
        ["flagquiz_shape_outline", !flagquiz_drawing_shape_filled],
        ["flagquiz_shape_filled", flagquiz_drawing_shape_filled]
    ].forEach(function (item) {
        var button = document.getElementById(item[0]);
        button.classList.toggle("active", item[1]);
        button.setAttribute("aria-pressed", item[1] ? "true" : "false");
    });
}

function fill_flagquiz_drawing(start) {
    var canvas = document.getElementById("flagquiz_drawing_canvas");
    var context = canvas.getContext("2d");
    var imageData = context.getImageData(0, 0, canvas.width, canvas.height);
    var data = imageData.data;
    var startIndex = (start.y * canvas.width + start.x) * 4;
    var source = [data[startIndex], data[startIndex + 1], data[startIndex + 2]];
    var target = [
        parseInt(flagquiz_drawing_color.slice(1, 3), 16),
        parseInt(flagquiz_drawing_color.slice(3, 5), 16),
        parseInt(flagquiz_drawing_color.slice(5, 7), 16)
    ];
    if (source[0] === target[0] && source[1] === target[1] && source[2] === target[2]) {
        return;
    }

    save_flagquiz_drawing_undo_state();
    var stack = [start.y * canvas.width + start.x];
    while (stack.length) {
        var pixelIndex = stack.pop();
        var dataIndex = pixelIndex * 4;
        if (data[dataIndex] !== source[0] || data[dataIndex + 1] !== source[1] || data[dataIndex + 2] !== source[2]) {
            continue;
        }
        data[dataIndex] = target[0];
        data[dataIndex + 1] = target[1];
        data[dataIndex + 2] = target[2];
        data[dataIndex + 3] = 255;
        var x = pixelIndex % canvas.width;
        var y = Math.floor(pixelIndex / canvas.width);
        if (x > 0) stack.push(pixelIndex - 1);
        if (x < canvas.width - 1) stack.push(pixelIndex + 1);
        if (y > 0) stack.push(pixelIndex - canvas.width);
        if (y < canvas.height - 1) stack.push(pixelIndex + canvas.width);
    }
    context.putImageData(imageData, 0, 0);
    schedule_flagquiz_drawing_sync(true);
}

function get_flagquiz_shape_pixels(tool, start, end, filled) {
    var pixels = [];
    if (tool === "rectangle") {
        var left = Math.min(start.x, end.x);
        var right = Math.max(start.x, end.x);
        var top = Math.min(start.y, end.y);
        var bottom = Math.max(start.y, end.y);
        for (var y = top; y <= bottom; y++) {
            for (var x = left; x <= right; x++) {
                if (filled || x === left || x === right || y === top || y === bottom) {
                    pixels.push({ x: x, y: y });
                }
            }
        }
    } else {
        var canvas = document.getElementById("flagquiz_drawing_canvas");
        var radius = Math.round(Math.hypot(end.x - start.x, end.y - start.y));
        var radiusSquared = radius * radius;
        var innerRadius = Math.max(0, radius - 1);
        var innerRadiusSquared = innerRadius * innerRadius;
        for (var circleY = Math.max(0, start.y - radius); circleY <= Math.min(canvas.height - 1, start.y + radius); circleY++) {
            for (var circleX = Math.max(0, start.x - radius); circleX <= Math.min(canvas.width - 1, start.x + radius); circleX++) {
                var distanceSquared = (circleX - start.x) ** 2 + (circleY - start.y) ** 2;
                if (distanceSquared <= radiusSquared && (filled || distanceSquared > innerRadiusSquared)) {
                    pixels.push({ x: circleX, y: circleY });
                }
            }
        }
    }
    return pixels;
}

function preview_flagquiz_drawing_shape(end) {
    var previewCanvas = document.getElementById("flagquiz_drawing_preview");
    var context = previewCanvas.getContext("2d");
    context.clearRect(0, 0, previewCanvas.width, previewCanvas.height);
    context.fillStyle = flagquiz_drawing_color;
    context.globalAlpha = 0.65;
    get_flagquiz_shape_pixels(
        flagquiz_drawing_drag_tool,
        flagquiz_drawing_shape_start,
        end,
        flagquiz_drawing_shape_filled
    ).forEach(function (pixel) {
        context.fillRect(pixel.x, pixel.y, 1, 1);
    });
    context.globalAlpha = 1;
}

function draw_flagquiz_shape(tool, start, end, filled) {
    var canvas = document.getElementById("flagquiz_drawing_canvas");
    var context = canvas.getContext("2d");
    context.fillStyle = flagquiz_drawing_color;
    get_flagquiz_shape_pixels(tool, start, end, filled).forEach(function (pixel) {
        context.fillRect(pixel.x, pixel.y, 1, 1);
    });
}

function clear_flagquiz_drawing_preview() {
    var previewCanvas = document.getElementById("flagquiz_drawing_preview");
    if (previewCanvas) {
        previewCanvas.getContext("2d").clearRect(0, 0, previewCanvas.width, previewCanvas.height);
    }
}

function clear_flagquiz_drawing() {
    var canvas = document.getElementById("flagquiz_drawing_canvas");
    if (!canvas || !flagquiz_drawing_enabled()) {
        return;
    }
    save_flagquiz_drawing_undo_state();
    var context = canvas.getContext("2d");
    context.fillStyle = "#000000";
    context.fillRect(0, 0, canvas.width, canvas.height);
    schedule_flagquiz_drawing_sync(true);
}

function schedule_flagquiz_drawing_sync(immediate) {
    if (!immediate && flagquiz_drawing_sync_timer !== null) {
        return;
    }
    clearTimeout(flagquiz_drawing_sync_timer);
    flagquiz_drawing_sync_timer = setTimeout(function () {
        flagquiz_drawing_sync_timer = null;
        sync_flagquiz_drawing();
    }, immediate ? 0 : 180);
}

function sync_flagquiz_drawing() {
    if (!flagquiz_drawing_enabled()) {
        return;
    }
    if (flagquiz_drawing_sync_in_progress) {
        flagquiz_drawing_sync_pending = true;
        return;
    }
    var canvas = document.getElementById("flagquiz_drawing_canvas");
    var imageData = canvas.getContext("2d").getImageData(0, 0, canvas.width, canvas.height);
    var pixels = [];
    for (var index = 0; index < imageData.data.length; index += 4) {
        pixels.push(imageData.data[index], imageData.data[index + 1], imageData.data[index + 2]);
    }
    flagquiz_drawing_sync_in_progress = true;
    flagquiz_request("/games/flagquiz/drawing", {
        player_id: get_game_player_id(),
        round_id: flagquiz_drawing_round_id,
        width: canvas.width,
        height: canvas.height,
        pixels: pixels
    }).catch(function (error) {
        flagquiz_error(error.message);
    }).finally(function () {
        flagquiz_drawing_sync_in_progress = false;
        if (flagquiz_drawing_sync_pending) {
            flagquiz_drawing_sync_pending = false;
            schedule_flagquiz_drawing_sync(true);
        }
    });
}

function open_free_sketch_modal() {
    var modal = document.getElementById("free_sketch_modal");
    if (!modal || !modal.hidden) {
        return;
    }
    modal.hidden = false;
    modal.setAttribute("aria-hidden", "false");
    update_free_sketch_fullscreen_ui(is_free_sketch_in_browser_fullscreen() || free_sketch_is_fullscreen);
    prepare_camera_controls();
    load_current_free_sketch();
    load_free_sketch_gallery();
}

function load_current_free_sketch() {
    var status = document.getElementById("free_sketch_load_status");
    status.textContent = "Loading current sketch...";
    status.hidden = false;
    var img = new Image();
    free_sketch_snapshot = img;
    img.onload = function () {
        if (free_sketch_snapshot !== img) {
            return;
        }
        var canvas = document.getElementById("free_sketch_canvas");
        var ctx = canvas.getContext("2d");
        var previous = free_sketch_undo_stack.length && ctx.getImageData(0, 0, canvas.width, canvas.height).data;
        ctx.drawImage(img, 0, 0);
        // Keep Undo on a simple reopen, but never restore pixels from a different drawing.
        if (previous) {
            var current = ctx.getImageData(0, 0, canvas.width, canvas.height).data;
            if (previous.some(function (value, i) { return value !== current[i]; })) {
                free_sketch_undo_stack = [];
                update_undo_button_state();
            }
        }
        status.hidden = true;
    };
    img.onerror = function () {
        if (free_sketch_snapshot === img) {
            status.textContent = "Could not load the current sketch. Close and reopen Free Sketch to retry.";
        }
    };
    // A quick reopen must not reuse a request still in flight from the last open.
    img.src = "api/free_sketch/current?t=" + Date.now();
}

function close_free_sketch_modal() {
    var modal = document.getElementById("free_sketch_modal");
    if (!modal) {
        return;
    }
    free_sketch_snapshot = null;
    if (camera_feed.wanted) {
        stop_camera("");
    }
    // A talk toggled on here has no off switch once the modal is closed.
    if (live_talker) {
        live_talker.stop_toggled();
    }
    exit_free_sketch_fullscreen();
    modal.hidden = true;
    modal.setAttribute("aria-hidden", "true");
    free_sketch_is_drawing = false;
    free_sketch_last_pixel = null;
    clear_free_sketch_hover();
}

function is_free_sketch_in_browser_fullscreen() {
    var fs = document.fullscreenElement;
    var modal = document.getElementById("free_sketch_modal");
    return !!(fs && modal && fs === modal);
}

function update_free_sketch_fullscreen_ui(is_fullscreen) {
    free_sketch_is_fullscreen = is_fullscreen;

    var modal = document.getElementById("free_sketch_modal");
    if (modal) {
        modal.classList.toggle("free_sketch_fullscreen", is_fullscreen);
    }

    var toggle = document.getElementById("free_sketch_fullscreen_toggle");
    if (toggle) {
        toggle.textContent = is_fullscreen ? "Exit Full Screen" : "Full Screen";
        toggle.setAttribute("aria-pressed", is_fullscreen ? "true" : "false");
    }
}

function sync_free_sketch_fullscreen_state() {
    update_free_sketch_fullscreen_ui(is_free_sketch_in_browser_fullscreen());
}

function enter_free_sketch_fullscreen() {
    var modal = document.getElementById("free_sketch_modal");
    if (!modal) {
        return;
    }

    if (!modal.hidden && modal.requestFullscreen) {
        modal.requestFullscreen()
            .then(function () {
                update_free_sketch_fullscreen_ui(true);
            })
            .catch(function () {
                // Fallback to full-width modal if browser fullscreen is blocked.
                update_free_sketch_fullscreen_ui(true);
            });
        return;
    }

    update_free_sketch_fullscreen_ui(true);
}

function exit_free_sketch_fullscreen() {
    if (is_free_sketch_in_browser_fullscreen() && document.exitFullscreen) {
        document.exitFullscreen()
            .then(function () {
                update_free_sketch_fullscreen_ui(false);
            })
            .catch(function () {
                update_free_sketch_fullscreen_ui(false);
            });
        return;
    }

    update_free_sketch_fullscreen_ui(false);
}

function toggle_free_sketch_fullscreen() {
    if (is_free_sketch_in_browser_fullscreen() || free_sketch_is_fullscreen) {
        exit_free_sketch_fullscreen();
    } else {
        enter_free_sketch_fullscreen();
    }
}

function toggle_free_sketch_eraser() {
    set_free_sketch_eraser(!free_sketch_is_eraser);
}

function set_free_sketch_eraser(is_eraser) {
    free_sketch_is_eraser = is_eraser;
    var eraser = document.getElementById("free_sketch_eraser");
    if (eraser) {
        eraser.classList.toggle("active", free_sketch_is_eraser);
    }
    if (is_eraser) {
        set_free_sketch_stamp(false);
        set_free_sketch_color_picker(false);
        set_free_sketch_paint_bucket(false);
        set_free_sketch_rainbow(false);
    }
}

function toggle_free_sketch_stamp() {
    set_free_sketch_stamp(!free_sketch_is_stamp);
}

function set_free_sketch_stamp(is_stamp) {
    free_sketch_is_stamp = is_stamp;
    var btn = document.getElementById("free_sketch_stamp");
    if (btn) {
        btn.classList.toggle("active", is_stamp);
    }
    if (is_stamp) {
        set_free_sketch_eraser(false);
        set_free_sketch_color_picker(false);
        set_free_sketch_paint_bucket(false);
        set_free_sketch_rainbow(false);
    }
}

function toggle_free_sketch_color_picker() {
    set_free_sketch_color_picker(!free_sketch_is_color_picker);
}

function set_free_sketch_color_picker(is_picker) {
    free_sketch_is_color_picker = is_picker;
    var btn = document.getElementById("free_sketch_color_picker");
    if (btn) {
        btn.classList.toggle("active", is_picker);
    }
    if (is_picker) {
        set_free_sketch_eraser(false);
        set_free_sketch_stamp(false);
        set_free_sketch_paint_bucket(false);
        set_free_sketch_rainbow(false);
    }
}

function toggle_free_sketch_paint_bucket() {
    set_free_sketch_paint_bucket(!free_sketch_is_paint_bucket);
}

function set_free_sketch_paint_bucket(is_bucket) {
    free_sketch_is_paint_bucket = is_bucket;
    var btn = document.getElementById("free_sketch_paint_bucket");
    if (btn) {
        btn.classList.toggle("active", is_bucket);
    }
    if (is_bucket) {
        set_free_sketch_eraser(false);
        set_free_sketch_stamp(false);
        set_free_sketch_color_picker(false);
        set_free_sketch_rainbow(false);
    }
}

function toggle_free_sketch_rainbow() {
    set_free_sketch_rainbow(!free_sketch_is_rainbow);
}

function set_free_sketch_rainbow(is_rainbow) {
    free_sketch_is_rainbow = is_rainbow;
    var btn = document.getElementById("free_sketch_rainbow");
    if (btn) {
        btn.classList.toggle("active", is_rainbow);
        btn.setAttribute("aria-pressed", is_rainbow ? "true" : "false");
    }
    if (is_rainbow) {
        set_free_sketch_eraser(false);
        set_free_sketch_stamp(false);
        set_free_sketch_color_picker(false);
        set_free_sketch_paint_bucket(false);
    }
    if (free_sketch_hover_position) {
        draw_free_sketch_hover(free_sketch_hover_position.x, free_sketch_hover_position.y);
    }
}

function round_half_even(value) {
    // Matches Python's round() so the browser preview matches the sign exactly
    var floored = Math.floor(value);
    var remainder = value - floored;
    if (remainder > 0.5) {
        return floored + 1;
    }
    if (remainder < 0.5) {
        return floored;
    }
    return floored % 2 === 0 ? floored : floored + 1;
}

function get_rainbow_pen_color(angle) {
    // Mirrors rainbow_pen_color in planesign/utilities.py
    angle = ((angle % 360) + 360) % 360;
    for (var i = 0; i < FREE_SKETCH_RAINBOW_STOPS.length - 1; i++) {
        var start = FREE_SKETCH_RAINBOW_STOPS[i];
        var end = FREE_SKETCH_RAINBOW_STOPS[i + 1];
        if (angle <= end[0]) {
            var mix = (angle - start[0]) / (end[0] - start[0]);
            var r = round_half_even(start[1] + (end[1] - start[1]) * mix);
            var g = round_half_even(start[2] + (end[2] - start[2]) * mix);
            var b = round_half_even(start[3] + (end[3] - start[3]) * mix);
            return { r: r, g: g, b: b, hex: rgb_to_hex(r, g, b) };
        }
    }
    return { r: 255, g: 0, b: 0, hex: "#ff0000" };
}

function rgb_to_hex(r, g, b) {
    return "#" +
        ("0" + r.toString(16)).slice(-2) +
        ("0" + g.toString(16)).slice(-2) +
        ("0" + b.toString(16)).slice(-2);
}

function set_free_sketch_brush_size(size) {
    if (free_sketch_brush_sizes.indexOf(size) === -1) {
        return;
    }

    free_sketch_brush_size = size;

    free_sketch_brush_sizes.forEach(function (brush_size) {
        var button = document.getElementById("free_sketch_brush_" + brush_size);
        if (button) {
            var is_active = brush_size === size;
            button.classList.toggle("active", is_active);
            button.setAttribute("aria-pressed", is_active ? "true" : "false");
        }
    });

    if (free_sketch_hover_position) {
        draw_free_sketch_hover(free_sketch_hover_position.x, free_sketch_hover_position.y);
    }
}

function set_free_sketch_brush_shape(shape) {
    free_sketch_brush_shape = shape;

    ["square", "plus", "x", "circle"].forEach(function (s) {
        var button = document.getElementById("free_sketch_brush_shape_" + s);
        if (button) {
            var is_active = s === shape;
            button.classList.toggle("active", is_active);
            button.setAttribute("aria-pressed", is_active ? "true" : "false");
        }
    });

    if (free_sketch_hover_position) {
        draw_free_sketch_hover(free_sketch_hover_position.x, free_sketch_hover_position.y);
    }
}

function set_free_sketch_color(colorHex) {
    var colorInput = document.getElementById("free_sketch_color");
    if (colorInput) {
        colorInput.value = colorHex;
    }
    set_free_sketch_eraser(false);
    set_free_sketch_stamp(false);
    set_free_sketch_rainbow(false);
    add_color_to_recent(colorHex);
}

function clear_free_sketch() {
    stop_camera_for_edit();
    save_free_sketch_undo_state();
    var canvas = document.getElementById("free_sketch_canvas");
    if (canvas) {
        var context = canvas.getContext("2d");
        context.fillStyle = "#000000";
        context.fillRect(0, 0, canvas.width, canvas.height);
    }
    post_json_endpoint("/free_sketch/clear", {});
}

function save_free_sketch() {
    post_json_endpoint("/free_sketch/save", {}, function () {
        load_free_sketch_gallery();
    });
}

function load_free_sketch_gallery() {
    var gallery = document.getElementById("free_sketch_gallery");
    if (!gallery) {
        return;
    }

    fetch("api/free_sketch/list")
        .then(function (resp) { return resp.json(); })
        .then(function (data) {
            if (!data || !data.ok) {
                return;
            }

            gallery.innerHTML = "";

            if (data.sketches.length === 0) {
                return;
            }

            data.sketches.forEach(function (sketch) {
                var item = document.createElement("div");
                item.className = "free_sketch_gallery_item";

                var img = document.createElement("img");
                img.src = "api/free_sketch/image/" + sketch.filename;
                img.alt = sketch.filename;
                img.draggable = false;
                img.addEventListener("click", function () {
                    recall_free_sketch(sketch.filename);
                });

                var dl_btn = document.createElement("a");
                dl_btn.className = "free_sketch_gallery_download";
                dl_btn.href = "api/free_sketch/image/" + sketch.filename;
                dl_btn.download = sketch.filename;
                dl_btn.title = "Download sketch";
                dl_btn.setAttribute("aria-label", "Download sketch");
                dl_btn.innerHTML = '<svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>';
                dl_btn.addEventListener("click", function (e) {
                    e.stopPropagation();
                });

                var del_btn = document.createElement("button");
                del_btn.className = "free_sketch_gallery_delete";
                del_btn.textContent = "\u00d7";
                del_btn.title = "Delete sketch";
                del_btn.addEventListener("click", function (e) {
                    e.stopPropagation();
                    delete_free_sketch(sketch.filename);
                });

                item.appendChild(img);
                item.appendChild(dl_btn);
                item.appendChild(del_btn);
                gallery.appendChild(item);
            });
        })
        .catch(function (err) {
            console.error("Failed to load sketch gallery:", err);
        });
}

function recall_free_sketch(filename) {
    stop_camera_for_edit();
    post_json_endpoint("/free_sketch/load/" + filename, {}, function () {
        var canvas = document.getElementById("free_sketch_canvas");
        if (!canvas) {
            return;
        }
        var img = new Image();
        img.onload = function () {
            var ctx = canvas.getContext("2d");
            ctx.imageSmoothingEnabled = false;
            ctx.drawImage(img, 0, 0);
        };
        img.src = "api/free_sketch/image/" + filename + "?t=" + Date.now();
    });
}

function delete_free_sketch(filename) {
    if (!window.confirm("Delete this sketch? This cannot be undone.")) {
        return;
    }
    post_json_endpoint("/free_sketch/delete/" + filename, {}, function () {
        load_free_sketch_gallery();
    });
}

function stop_free_sketch_drawing() {
    free_sketch_is_drawing = false;
    free_sketch_last_pixel = null;
}

function save_free_sketch_undo_state() {
    var canvas = document.getElementById("free_sketch_canvas");
    if (!canvas) {
        return;
    }
    var ctx = canvas.getContext("2d");
    var imageData = ctx.getImageData(0, 0, canvas.width, canvas.height);
    free_sketch_undo_stack.push(imageData);
    if (free_sketch_undo_stack.length > free_sketch_max_undo) {
        free_sketch_undo_stack.shift();
    }
    update_undo_button_state();
}

function undo_free_sketch() {
    if (free_sketch_undo_stack.length === 0) {
        return;
    }
    stop_camera_for_edit();
    var canvas = document.getElementById("free_sketch_canvas");
    if (!canvas) {
        return;
    }
    var ctx = canvas.getContext("2d");
    var imageData = free_sketch_undo_stack.pop();
    ctx.putImageData(imageData, 0, 0);

    // Sync the state back to the server
    sync_free_sketch_to_server(canvas);
    update_undo_button_state();
}

function sync_free_sketch_to_server(canvas) {
    var ctx = canvas.getContext("2d");
    var imageData = ctx.getImageData(0, 0, canvas.width, canvas.height);
    var pixels = [];
    for (var i = 0; i < imageData.data.length; i += 4) {
        pixels.push(imageData.data[i], imageData.data[i + 1], imageData.data[i + 2]);
    }
    post_json_endpoint("/free_sketch/sync", { pixels: pixels });
}

function update_undo_button_state() {
    var btn = document.getElementById("free_sketch_undo");
    if (btn) {
        btn.disabled = free_sketch_undo_stack.length === 0;
    }
}

function add_color_to_recent(colorHex) {
    // Remove if already exists
    var index = free_sketch_recent_colors.indexOf(colorHex);
    if (index !== -1) {
        free_sketch_recent_colors.splice(index, 1);
    }
    // Add to beginning
    free_sketch_recent_colors.unshift(colorHex);
    // Keep only max
    if (free_sketch_recent_colors.length > free_sketch_max_recent_colors) {
        free_sketch_recent_colors.pop();
    }
    // Save to localStorage
    localStorage.setItem("free_sketch_recent_colors", JSON.stringify(free_sketch_recent_colors));
    update_recent_colors_ui();
}

function load_recent_colors() {
    var stored = localStorage.getItem("free_sketch_recent_colors");
    if (stored) {
        try {
            free_sketch_recent_colors = JSON.parse(stored);
        } catch (e) {
            free_sketch_recent_colors = [];
        }
    }
    update_recent_colors_ui();
}

function update_recent_colors_ui() {
    var container = document.getElementById("free_sketch_recent_colors");
    if (!container) {
        return;
    }
    container.innerHTML = "";
    free_sketch_recent_colors.forEach(function (color) {
        var btn = document.createElement("button");
        btn.className = "free_sketch_color_swatch";
        btn.style.backgroundColor = color;
        btn.title = color;
        btn.setAttribute("aria-label", "Select color " + color);
        btn.onclick = function () {
            set_free_sketch_color(color);
        };
        container.appendChild(btn);
    });
}

function get_free_sketch_color() {
    if (free_sketch_is_eraser) {
        return { r: 0, g: 0, b: 0, hex: "#000000" };
    }

    if (free_sketch_is_rainbow) {
        return get_rainbow_pen_color(free_sketch_rainbow_angle);
    }

    var color = document.getElementById("free_sketch_color").value;
    return {
        r: parseInt(color.substring(1, 3), 16),
        g: parseInt(color.substring(3, 5), 16),
        b: parseInt(color.substring(5, 7), 16),
        hex: color
    };
}

function get_free_sketch_canvas_pixel(event) {
    var canvas = document.getElementById("free_sketch_canvas");
    if (!canvas) {
        return null;
    }

    var rect = canvas.getBoundingClientRect();
    var x = Math.floor((event.clientX - rect.left) * canvas.width / rect.width);
    var y = Math.floor((event.clientY - rect.top) * canvas.height / rect.height);

    if (x < 0 || x >= canvas.width || y < 0 || y >= canvas.height) {
        return null;
    }

    return { x: x, y: y };
}

function clear_free_sketch_hover() {
    var hover_canvas = document.getElementById("free_sketch_hover_canvas");
    if (!hover_canvas) {
        return;
    }

    var context = hover_canvas.getContext("2d");
    context.clearRect(0, 0, hover_canvas.width, hover_canvas.height);
    free_sketch_hover_position = null;
}

function draw_free_sketch_hover(x, y) {
    var hover_canvas = document.getElementById("free_sketch_hover_canvas");
    if (!hover_canvas) {
        return;
    }

    var context = hover_canvas.getContext("2d");
    context.clearRect(0, 0, hover_canvas.width, hover_canvas.height);

    if (free_sketch_is_color_picker) {
        // Show eyedropper icon
        context.font = "12px sans-serif";
        context.fillStyle = "rgba(255, 255, 255, 0.9)";
        context.textAlign = "center";
        context.textBaseline = "middle";
        context.fillText("💧", x, y);
    } else if (free_sketch_is_paint_bucket) {
        // Show paint bucket icon
        context.font = "12px sans-serif";
        context.fillStyle = "rgba(255, 255, 255, 0.9)";
        context.textAlign = "center";
        context.textBaseline = "middle";
        context.fillText("🪣", x, y);
    } else if (free_sketch_is_stamp) {
        context.font = "10px sans-serif";
        context.fillStyle = "rgba(255, 255, 255, 0.7)";
        context.textAlign = "center";
        context.textBaseline = "middle";
        context.fillText("\u2744", x, y);
    } else {
        // Show brush preview
        if (free_sketch_is_rainbow) {
            var preview = get_rainbow_pen_color(free_sketch_rainbow_angle);
            context.fillStyle = "rgba(" + preview.r + ", " + preview.g + ", " + preview.b + ", 0.75)";
        } else {
            context.fillStyle = "rgba(190, 190, 190, 0.55)";
        }
        var brushPixels = get_brush_shape_pixels(x, y, free_sketch_brush_size, free_sketch_brush_shape);
        brushPixels.forEach(function (p) {
            if (p.x >= 0 && p.x < hover_canvas.width && p.y >= 0 && p.y < hover_canvas.height) {
                context.fillRect(p.x, p.y, 1, 1);
            }
        });
    }
    free_sketch_hover_position = { x: x, y: y };
}

function update_free_sketch_hover(event) {
    var pixel = get_free_sketch_canvas_pixel(event);
    if (!pixel) {
        clear_free_sketch_hover();
        return;
    }

    draw_free_sketch_hover(pixel.x, pixel.y);
}

function place_free_sketch_stamp(canvas, x, y) {
    post_json_endpoint("/free_sketch/stamp", {
        x: x,
        y: y,
        category: free_sketch_stamp_category
    }, function (result) {
        if (!result || !result.ok) {
            return;
        }
        var img = new Image();
        img.onload = function () {
            var ctx = canvas.getContext("2d");
            ctx.imageSmoothingEnabled = false;
            var dx = x - Math.floor(img.width / 2);
            var dy = y - Math.floor(img.height / 2);

            if (result.tint) {
                // Draw sprite to an offscreen canvas and tint white pixels
                var off = document.createElement("canvas");
                off.width = img.width;
                off.height = img.height;
                var oc = off.getContext("2d");
                oc.drawImage(img, 0, 0);
                var id = oc.getImageData(0, 0, off.width, off.height);
                var d = id.data;
                for (var i = 0; i < d.length; i += 4) {
                    if (d[i] === 255 && d[i + 1] === 255 && d[i + 2] === 255 && d[i + 3] === 255) {
                        d[i] = result.tint[0];
                        d[i + 1] = result.tint[1];
                        d[i + 2] = result.tint[2];
                    }
                }
                oc.putImageData(id, 0, 0);
                ctx.drawImage(off, dx, dy);
            } else {
                ctx.drawImage(img, dx, dy);
            }
        };
        img.src = "api/free_sketch/stamp_image/" + result.stamp_id + "?t=" + Date.now();
    });
}

function paint_free_sketch_pixel(event) {
    event.preventDefault();

    var canvas = document.getElementById("free_sketch_canvas");
    var pixel = get_free_sketch_canvas_pixel(event);
    if (!canvas || !pixel) {
        return;
    }

    var x = pixel.x;
    var y = pixel.y;

    // Handle color picker tool
    if (free_sketch_is_color_picker) {
        if (!free_sketch_last_pixel) {
            pick_color_from_canvas(event);
        }
        free_sketch_last_pixel = { x: x, y: y };
        return;
    }

    // The next camera frame would cover anything drawn now.
    if (camera_feed.wanted) {
        set_camera_notice("Stop the camera to draw over its last frame.");
        return;
    }

    // Handle paint bucket tool
    if (free_sketch_is_paint_bucket) {
        if (!free_sketch_last_pixel) {
            paint_bucket_fill(event);
        }
        free_sketch_last_pixel = { x: x, y: y };
        return;
    }

    // Handle stamp tool
    if (free_sketch_is_stamp) {
        if (!free_sketch_last_pixel) {
            place_free_sketch_stamp(canvas, x, y);
            save_free_sketch_undo_state();
        }
        free_sketch_last_pixel = { x: x, y: y };
        return;
    }

    // Save undo state before first stroke
    if (!free_sketch_last_pixel) {
        save_free_sketch_undo_state();
    }

    var selected_color = get_free_sketch_color();
    var context = canvas.getContext("2d");
    context.fillStyle = selected_color.hex;

    if (free_sketch_last_pixel && (free_sketch_last_pixel.x !== x || free_sketch_last_pixel.y !== y)) {
        // Interpolate a line from the last position to the current one
        var stroke_angle = free_sketch_rainbow_angle;
        var points = bresenham_line(free_sketch_last_pixel.x, free_sketch_last_pixel.y, x, y);
        for (var i = 0; i < points.length; i++) {
            if (free_sketch_is_rainbow) {
                context.fillStyle = get_rainbow_pen_color(stroke_angle + i * FREE_SKETCH_RAINBOW_STEP).hex;
            }
            var brushPixels = get_brush_shape_pixels(points[i].x, points[i].y, free_sketch_brush_size, free_sketch_brush_shape);
            brushPixels.forEach(function (p) {
                if (p.x >= 0 && p.x < canvas.width && p.y >= 0 && p.y < canvas.height) {
                    context.fillRect(p.x, p.y, 1, 1);
                }
            });
        }

        if (free_sketch_is_rainbow) {
            free_sketch_rainbow_angle = (stroke_angle + points.length * FREE_SKETCH_RAINBOW_STEP) % 360;
        }

        post_json_endpoint("/free_sketch/line", {
            x0: free_sketch_last_pixel.x,
            y0: free_sketch_last_pixel.y,
            x1: x,
            y1: y,
            brush_size: free_sketch_brush_size,
            brush_shape: free_sketch_brush_shape,
            rainbow: free_sketch_is_rainbow,
            rainbow_angle: stroke_angle,
            r: selected_color.r,
            g: selected_color.g,
            b: selected_color.b
        });
    } else if (!free_sketch_last_pixel || (free_sketch_last_pixel.x !== x || free_sketch_last_pixel.y !== y)) {
        // First point or same check - just paint a single stamp
        var point_angle = free_sketch_rainbow_angle;
        var brushPixels = get_brush_shape_pixels(x, y, free_sketch_brush_size, free_sketch_brush_shape);
        brushPixels.forEach(function (p) {
            if (p.x >= 0 && p.x < canvas.width && p.y >= 0 && p.y < canvas.height) {
                context.fillRect(p.x, p.y, 1, 1);
            }
        });

        if (free_sketch_is_rainbow) {
            free_sketch_rainbow_angle = (point_angle + FREE_SKETCH_RAINBOW_STEP) % 360;
        }

        post_json_endpoint("/free_sketch/pixel", {
            x: x,
            y: y,
            brush_size: free_sketch_brush_size,
            brush_shape: free_sketch_brush_shape,
            rainbow: free_sketch_is_rainbow,
            rainbow_angle: point_angle,
            r: selected_color.r,
            g: selected_color.g,
            b: selected_color.b
        });
    }

    free_sketch_last_pixel = { x: x, y: y };
}

function bresenham_line(x0, y0, x1, y1) {
    var points = [];
    var dx = Math.abs(x1 - x0);
    var dy = -Math.abs(y1 - y0);
    var sx = x0 < x1 ? 1 : -1;
    var sy = y0 < y1 ? 1 : -1;
    var err = dx + dy;
    while (true) {
        points.push({ x: x0, y: y0 });
        if (x0 === x1 && y0 === y1) break;
        var e2 = 2 * err;
        if (e2 >= dy) { err += dy; x0 += sx; }
        if (e2 <= dx) { err += dx; y0 += sy; }
    }
    return points;
}

function get_brush_shape_pixels(cx, cy, size, shape) {
    var pixels = [];
    var half = Math.floor(size / 2);

    if (shape === "square") {
        for (var dy = -half; dy <= half && dy < size - half; dy++) {
            for (var dx = -half; dx <= half && dx < size - half; dx++) {
                pixels.push({ x: cx + dx, y: cy + dy });
            }
        }
    } else if (shape === "plus") {
        // Vertical and horizontal lines
        for (var d = -half; d <= half && d < size - half; d++) {
            pixels.push({ x: cx, y: cy + d }); // vertical
            pixels.push({ x: cx + d, y: cy }); // horizontal
        }
    } else if (shape === "x") {
        // Diagonal lines
        for (var d = -half; d <= half && d < size - half; d++) {
            pixels.push({ x: cx + d, y: cy + d }); // diagonal \
            pixels.push({ x: cx + d, y: cy - d }); // diagonal /
        }
    } else if (shape === "circle") {
        // Circle approximation using distance formula
        var radiusSquared = (size / 2) * (size / 2);
        for (var dy = -half; dy <= half && dy < size - half; dy++) {
            for (var dx = -half; dx <= half && dx < size - half; dx++) {
                var distSquared = dx * dx + dy * dy;
                if (distSquared <= radiusSquared) {
                    pixels.push({ x: cx + dx, y: cy + dy });
                }
            }
        }
    }

    // Remove duplicates
    var seen = {};
    return pixels.filter(function (p) {
        var key = p.x + "," + p.y;
        if (seen[key]) return false;
        seen[key] = true;
        return true;
    });
}

function pick_color_from_canvas(event) {
    var canvas = document.getElementById("free_sketch_canvas");
    var pixel = get_free_sketch_canvas_pixel(event);
    if (!canvas || !pixel) {
        return;
    }

    var ctx = canvas.getContext("2d");
    var imageData = ctx.getImageData(pixel.x, pixel.y, 1, 1);
    var data = imageData.data;
    var r = data[0];
    var g = data[1];
    var b = data[2];
    var hex = "#" +
        ("0" + r.toString(16)).slice(-2) +
        ("0" + g.toString(16)).slice(-2) +
        ("0" + b.toString(16)).slice(-2);

    set_free_sketch_color(hex);
    set_free_sketch_color_picker(false);
}

function paint_bucket_fill(event) {
    var canvas = document.getElementById("free_sketch_canvas");
    var pixel = get_free_sketch_canvas_pixel(event);
    if (!canvas || !pixel) {
        return;
    }

    save_free_sketch_undo_state();

    var ctx = canvas.getContext("2d");
    var imageData = ctx.getImageData(0, 0, canvas.width, canvas.height);
    var targetPixel = (pixel.y * canvas.width + pixel.x) * 4;
    var targetR = imageData.data[targetPixel];
    var targetG = imageData.data[targetPixel + 1];
    var targetB = imageData.data[targetPixel + 2];

    var selected_color = get_free_sketch_color();
    var fillR = selected_color.r;
    var fillG = selected_color.g;
    var fillB = selected_color.b;

    // Don't fill if target color is the same as fill color
    if (targetR === fillR && targetG === fillG && targetB === fillB) {
        return;
    }

    // Flood fill algorithm
    var stack = [{ x: pixel.x, y: pixel.y }];
    var filled = {};

    while (stack.length > 0) {
        var p = stack.pop();
        var key = p.x + "," + p.y;

        if (p.x < 0 || p.x >= canvas.width || p.y < 0 || p.y >= canvas.height) {
            continue;
        }

        if (filled[key]) {
            continue;
        }

        var index = (p.y * canvas.width + p.x) * 4;
        if (imageData.data[index] !== targetR ||
            imageData.data[index + 1] !== targetG ||
            imageData.data[index + 2] !== targetB) {
            continue;
        }

        imageData.data[index] = fillR;
        imageData.data[index + 1] = fillG;
        imageData.data[index + 2] = fillB;
        filled[key] = true;

        stack.push({ x: p.x + 1, y: p.y });
        stack.push({ x: p.x - 1, y: p.y });
        stack.push({ x: p.x, y: p.y + 1 });
        stack.push({ x: p.x, y: p.y - 1 });
    }

    ctx.putImageData(imageData, 0, 0);
    sync_free_sketch_to_server(canvas);
    set_free_sketch_paint_bucket(false);
}

function close_all_flight_lists() {
    var allitems = document.getElementsByClassName("autocomplete-flight-items");

    for (let x of allitems) {
        document.getElementById("track-a-flight_div").removeChild(x)
    }
}

var flight_autofill_timer = null;

function get_possible_autofill_flights(query_string) {
    // The live flight feed rate limits, so wait until typing pauses before querying it
    clearTimeout(flight_autofill_timer);

    if (query_string.length < 3) {
        close_all_flight_lists();
        return;
    }

    flight_autofill_timer = setTimeout(function () {
        request_possible_autofill_flights(query_string);
    }, 400);
}

function request_possible_autofill_flights(query_string) {
    call_endpoint("/get_possible_flights/" + encodeURIComponent(query_string), function (value) {
        var response = JSON.parse(value);
        live_flights = (response['results'] || []).filter((flight) => { return flight['type'] == 'live' })

        close_all_flight_lists();

        a = document.createElement("div");
        a.setAttribute("class", "autocomplete-flight-items");
        document.getElementById("track-a-flight_div").appendChild(a);

        live_flights.forEach(flight => {
            b = document.createElement("div");

            let label = flight['label'];
            let start = label.toLowerCase().indexOf(query_string.toLowerCase())

            if (start < 0) {
                b.appendChild(document.createTextNode(label));
            } else {
                b.appendChild(document.createTextNode(label.substring(0, start)));
                let match = document.createElement("strong");
                match.textContent = label.substr(start, query_string.length);
                b.appendChild(match);
                b.appendChild(document.createTextNode(label.substr(start + query_string.length)));
            }
            b.appendChild(document.createElement("br"));
            b.appendChild(document.createTextNode(flight['detail']['route']));

            b.addEventListener("click", function (e) {
                close_all_flight_lists();
                document.getElementById("track-a-flight_flight-num-input").value = flight['detail']['callsign']
                call_endpoint('/set_track_a_flight/' + encodeURIComponent(flight['id']))
            });
            a.appendChild(b);
        });
    });
}

function clear_user_resorts_list() {
    document.getElementById('user_resort_list').replaceChildren();
}

// Resort names come from the downloaded resort list, so they are added as text, never as HTML.
function fill_resort_label(element, resort) {
    element.append(resort['title'], document.createElement("br"), resort['region_en'] + " (" + resort['country_code'] + ")");
}

function get_saved_resorts() {
    if (valid_resorts === null) {
        // Saved resorts are looked up in the resort list, so wait for it to load first.
        get_resorts(get_saved_resorts);
        return;
    }

    call_endpoint("/get_saved_resorts", function (value) {
        var saved_resorts = value.toString().split("\n").filter((uuid) => uuid !== "");
        var tracked_resorts_div = document.getElementById('tracked_resorts');
        var user_resort_list = document.getElementById('user_resort_list');
        clear_user_resorts_list();

        saved_resorts.forEach(uuid => {
            var resort = Object.values(valid_resorts['resorts']).find((entry) => entry.uuid == uuid);
            if (!resort) {
                console.log("UUID: " + uuid + " not found in valid resorts data")
                return;
            }

            var elem = document.createElement("div");
            var inner = document.createElement("div");
            fill_resort_label(inner, resort);
            inner.setAttribute("class", "user-resort-name")

            var closebutton = document.createElement("div");
            closebutton.setAttribute("class", "close");
            closebutton.addEventListener("click", function () {
                call_endpoint('/delete_saved_resort/' + encodeURIComponent(uuid), function () {
                    setTimeout(get_saved_resorts, 500);
                })
            });

            elem.setAttribute("class", "user-resort-item");
            elem.appendChild(inner);
            elem.appendChild(closebutton);

            user_resort_list.appendChild(elem);
        });
        tracked_resorts_div.hidden = saved_resorts.length === 0;
    });
}

function save_current_resort() {
    // The sign only saves the resort it is showing on its own, so switch to rotating detail afterwards.
    call_endpoint("/save_current_resort", function () {
        set_snow_mode(document.getElementById("Detail").value);
        get_saved_resorts();
    });
}

function close_resort_opts_list() {
    var allitems = document.getElementsByClassName("autocomplete-resort-items");

    for (let x of allitems) {
        document.getElementById("resort_search").removeChild(x);
    }
}

function get_resorts(on_loaded) {
    // Need to call this endpoint even if we already have
    // the valid_resorts already because the sign may have
    // been reset and this call is the ONLY trigger for the
    // sign to load its own copy of the data.
    call_endpoint("/get_resort_opts", function (value) {
        valid_resorts = JSON.parse(value)
        document.getElementById('resort_search').hidden = false
        if (on_loaded) {
            on_loaded();
        }
    });
}

function get_possible_autofill_resorts(query_string) {

    if (valid_resorts === null) {
        // Might be nice to call get_resorts() here
        // but need to do some kind of async nonsense
        // to make it work
        return;
    }

    if (query_string == "") {
        close_resort_opts_list();
        return;
    }

    query_string = query_string.toLowerCase();
    lq = query_string.length

    function score(word) {

        if (word == undefined || word == "") {
            return 0.0;
        }

        word = word.toLowerCase()

        if (!word.includes(query_string)) {
            return 0.0;
        }

        lm = word.length;

        s = lq / lm;

        if (lm > 2 * lq + 1) {
            s *= 0.75
        }

        if (word.startsWith(query_string)) {
            s *= 1.5;
        }

        return s;
    }

    resorts = Object.values(valid_resorts['resorts']);
    alts = Object.values(valid_resorts["alt_names"]);
    misses = Object.values(valid_resorts["misspellings"]);

    function getScore(entry) {
        alt_score = 0.0;
        if (alts != undefined) {
            found_alt = alts.find((alt) => { return alt.uuid == entry.uuid; })
            if (found_alt != undefined) {
                alt_score = Math.max(...found_alt?.data.map((d) => { return score(d); }));
            }
        }
        miss_score = 0.0;
        if (misses != undefined) {
            found_miss = misses.find((miss) => { return miss.uuid == entry.uuid; })
            if (found_miss != undefined) {
                miss_score = Math.max(...found_miss?.data.map((d) => { return score(d); }));
            }
        }
        return Math.max(score(entry.title), score(entry.title_short), score(entry.title_original), 0.75 * alt_score, 0.75 * miss_score);
    }

    found_resorts = resorts.filter((entry) =>
        entry.title.toLowerCase().includes(query_string) ||
        entry.title_short.toLowerCase().includes(query_string) ||
        entry.title_original.toLowerCase().includes(query_string) ||
        alts?.find((alt) => { return alt.uuid == entry.uuid })?.data.filter((d) => { return d.toLowerCase().includes(query_string) }).length > 0 ||
        misses?.find((alt) => { return alt.uuid == entry.uuid })?.data.filter((d) => { return d.toLowerCase().includes(query_string) }).length > 0
    );

    final_entries = found_resorts.map((entry) => entry = {
        uuid: entry.uuid,
        title: entry.title,
        title_short: entry.title_short,
        title_original: entry.title_original,
        region_en: entry.region_en,
        country_code: entry.country_code,
        score: getScore(entry)
    });

    function order_results(a, b) {
        a_title = a.title.toLowerCase();
        a_short = a.title_short.toLowerCase();
        a_orig = a.title_original.toLowerCase();
        b_title = b.title.toLowerCase();
        b_short = b.title_short.toLowerCase();
        b_orig = b.title_original.toLowerCase();

        a_startswith = a_title.startsWith(query_string) || a_short.startsWith(query_string) || a_orig.startsWith(query_string);
        b_startswith = b_title.startsWith(query_string) || b_short.startsWith(query_string) || b_orig.startsWith(query_string);
        if (a_startswith && !b_startswith) {
            return -1.0;
        }
        else if (!a_startswith && b_startswith) {
            return 1.0;
        }
        else {
            // Sort by higher score
            return b.score - a.score
        }
    }

    final_entries.sort(order_results);

    // Only display best 25 results
    final_entries.length = 25;

    close_resort_opts_list();

    a = document.createElement("div");
    a.setAttribute("class", "autocomplete-resort-items");
    document.getElementById("resort_search").appendChild(a);

    final_entries.forEach(resort => {
        b = document.createElement("div");
        fill_resort_label(b, resort);

        b.addEventListener("click", function (e) {
            close_resort_opts_list();
            document.getElementById("resort_searchbar").value = ""
            call_endpoint('/display_resort/' + resort['uuid'])

            // "Display resort" sets to static display mode "0"
            // so unselect both of the radio button modes now.
            document.getElementById("Detail").checked = false;
            document.getElementById("Overview").checked = false;
        });

        a.appendChild(b);
    });
}

function close_all_ticker_lists() {
    var allitems = document.getElementsByClassName("autocomplete-ticker-items");

    for (let x of allitems) {
        document.getElementById("finance_div").removeChild(x)
    }
}

function get_tickers() {
    if (valid_tickers === null) {
        call_endpoint("/get_ticker_opts", function (value) {
            valid_tickers = JSON.parse(value)
            document.getElementById('finance_div').hidden = false
        });
    }
    else {
        document.getElementById('finance_div').hidden = false
    }
}

function get_possible_autofill_tickers(query_string) {

    if (valid_tickers === null) {
        // Might be nice to call get_tickers() here
        // but need to do some kind of async nonsense
        // to make it work
        return;
    }

    if (query_string == "") {
        close_all_ticker_lists();
        return;
    }

    query_string = query_string.toUpperCase();
    ls = query_string.length

    bn_regex = new RegExp(`^\\w*${RegExp.escape(query_string)}\\w*\/USDT$`, "i");
    cb_regex = new RegExp(`^COINBASE:\\w*${RegExp.escape(query_string)}\\w*-USD$`, "i");
    us_regex = new RegExp(`${RegExp.escape(query_string)}`, "i");

    found_bn = Object.values(valid_tickers['bn']).filter((entry) => bn_regex.test(entry.displaySymbol));
    found_cb = Object.values(valid_tickers['cb']).filter((entry) => cb_regex.test(entry.symbol));
    found_us = Object.values(valid_tickers['us']).filter((entry) => entry.symbol.startsWith(query_string) || us_regex.test(entry.description));

    // Binance ticker similarity score
    function bn_similarity(entry) {

        // Remove "/USDT"
        lds = entry["displaySymbol"].slice(0, -5).length
        score = ls / lds
        if (lds > 2 * ls + 1) {
            score *= 0.75
        }
        if (entry["displaySymbol"].startsWith(query_string)) {
            score *= 1.5
        }

        return score
    }

    // Coinbase ticker similarity score
    function cb_similarity(entry) {

        // Remove "-USD"
        lds = entry["displaySymbol"].slice(0, -4).length
        score = ls / lds
        if (lds > 2 * ls + 1) {
            score *= 0.75
        }
        if (entry["displaySymbol"].startsWith(query_string)) {
            score *= 1.5
        }

        return score
    }

    repl = new RegExp("(?:\\s+(?:CO|CORP|LTD|LLC|PLC|INC|GRO|OPTION|ETF|EQ|INVT|TRUST))+(?:\\s+\\w{1,2})*$|[^a-zA-Z0-9]", "ig");

    // US Exchange ticker similarity score
    function us_similarity(entry) {

        if (entry["symbol"].startsWith(query_string)) {
            le = entry["symbol"].length
            symscore = ls / le
            if (le > 2 * ls + 1) {
                symscore *= 0.75
            }
            symscore *= 1.5
        }
        else {
            symscore = 0.0
        }

        if (us_regex.test(entry["description"])) {
            strippeddesc = entry["description"].replaceAll(repl, "")
            lds = strippeddesc.length
            ld = entry["description"].length
            descscore = ls / lds
            if (descscore > 1.0) {
                descscore = 1.0 - 0.02 * (ld - lds)
            }
            if (ls <= 3) {
                descscore *= ls / 4;
            }
            else if (lds > 3 * ls + 2) {
                descscore *= 0.75
            }
            if (entry["description"].startsWith(query_string)) {
                descscore *= 1.5
            }
        }
        else {
            descscore = 0.0
        }

        return Math.max(symscore, descscore)
    }

    function order_results(a, b) {
        diff = b["score"] - a["score"];
        if (diff != 0.0) {
            return diff;
        }
        else {
            // Tiebreak with matching start of ticker
            sa = a["displaySymbol"];
            sb = b["displaySymbol"];

            sa_start = sa.startsWith(query_string);
            sb_start = sb.startsWith(query_string);

            if (sa_start && !sb_start) {
                return -1.0;
            }
            else if (!sa_start && sb_start) {
                return 1.0;
            }
            else {
                // Tiebreak with shorter ticker length
                if (sa.length != sb.length) {
                    return sa.length - sb.length
                }
                else {
                    return 0.0;
                }
            }
        }
    }

    // Score search results
    found_bn.map((entry) => entry.score = bn_similarity(entry));
    found_cb.map((entry) => entry.score = cb_similarity(entry));
    found_us.map((entry) => entry.score = us_similarity(entry));

    found_tickers = found_us.concat(found_bn, found_cb);

    found_tickers.sort(order_results);

    // Only display best 25 results
    found_tickers.length = 25;

    close_all_ticker_lists();

    a = document.createElement("div");
    a.setAttribute("class", "autocomplete-ticker-items");
    document.getElementById("finance_div").appendChild(a);

    found_tickers.forEach(ticker => {
        b = document.createElement("div");

        append_ticker_match(b, ticker['description'].toUpperCase(), query_string, ["COINBASE ", "BINANCE "]);
        b.appendChild(document.createElement("br"));
        append_ticker_match(b, ticker['symbol'], query_string, ["COINBASE:", "BINANCE:"]);

        b.addEventListener("click", function (e) {
            close_all_ticker_lists();
            document.getElementById("ticker").value = ""
            call_endpoint('/submit_ticker/' + ticker['symbol'])
        });

        classname = "";
        if (ticker['symbol'].startsWith("COINBASE:")) {
            classname = " coinbase-ticker-item";
        } else if (ticker['symbol'].startsWith("BINANCE:")) {
            classname = " binance-ticker-item";
        }
        b.setAttribute("class", classname);
        a.appendChild(b);
    });
}

// Appends text with the first match of query (after any exchange prefix) in bold. Ticker data comes
// from Finnhub, so it is added as text; indexOf treats the query literally, unlike String.search.
function append_ticker_match(element, text, query, prefixes) {
    var upper = text.toUpperCase();
    var prefix = prefixes.find((p) => upper.startsWith(p));
    var start = upper.indexOf(query, prefix ? prefix.length : 0);
    if (start < 0) {
        element.append(text);
        return;
    }
    var match = document.createElement("strong");
    match.textContent = text.substring(start, start + query.length);
    element.append(text.substring(0, start), match, text.substring(start + query.length));
}

function update_brightness_slider() {
    call_endpoint("/get_brightness", function (value) {
        var slider = document.getElementById("brightness_slider");
        slider.value = value;
        set_slider_display(slider, "brightness_value");
    });
}

function set_slider_display(slider, value_element_id) {
    var min = Number(slider.min);
    var max = Number(slider.max);
    var percent = max > min ? ((Number(slider.value) - min) / (max - min)) * 100 : 0;
    slider.style.setProperty("--fill", percent + "%");

    if (value_element_id) {
        document.getElementById(value_element_id).textContent = slider.value + "%";
    }
}

function update_volume_slider() {
    var slider = document.getElementById("volume_slider");
    var row = document.getElementById("volume_slider_row");

    call_endpoint("/get_volume", function (value) {
        var resp;
        try {
            resp = JSON.parse(value);
        } catch (err) {
            resp = null;
        }

        if (!resp || !resp.supported) {
            slider.disabled = true;
            row.classList.add("is-disabled");
            slider.value = 0;
            set_slider_display(slider, null);
            document.getElementById("volume_value").textContent = "--";
            return;
        }

        slider.disabled = false;
        row.classList.remove("is-disabled");
        slider.value = resp.volume;
        set_slider_display(slider, "volume_value");
    });
}

async function play_a_sound(sound_id) {
    try {
        var response = await fetch("api/play_a_sound/" + encodeURIComponent(sound_id));
        var resp = await response.json().catch(function () { return null; });
        if (!response.ok || !resp || resp.ok !== true) {
            throw new Error((resp && resp.error) || ("Sound playback failed (HTTP " + response.status + ")."));
        }
        // When the sign is emulated (--web) there is no speaker attached to it,
        // so the server asks this browser to play the sound locally instead.
        if (resp && resp.playback === "browser" && resp.sound_id) {
            var audio = new Audio("api/sound_file/" + encodeURIComponent(resp.sound_id));
            await audio.play();
        }
    } catch (err) {
        report_audio_error(err);
    }
}

// With --web, show the emulator's frames from its frame server; each image waits for the next frame, then asks for
// another. The physical panel has no frame server, so the preview stays hidden there.
function setup_matrix_preview() {
    call_endpoint("/preview", function (value) {
        var port = JSON.parse(value).port;
        if (!port) {
            return;
        }
        var img = document.getElementById("matrix_preview_img");
        document.getElementById("matrix_preview_link").href = location.protocol + "//" + location.hostname + "/display.html?ws_port=" + port;
        document.getElementById("matrix_preview").hidden = false;
        var next = function () {
            if (document.hidden) {
                setTimeout(next, 500);
                return;
            }
            img.src = "http://" + location.hostname + ":" + port + "/frame.png?fresh=1&n=" + Date.now();
        };
        img.onload = function () {
            setTimeout(next, 80);
        };
        img.onerror = function () {
            setTimeout(next, 2000);
        };
        next();
    });
}

var radio_status_timer = null;

var RADIO_STATE_TEXT = {
    idle: "Starting…",
    connecting: "Connecting to the SDR…",
    unreachable: "The SDR server is unreachable",
    busy: "The SDR is in use by another client",
    not_rtl_tcp: "The server is not an rtl_tcp server",
    no_server: "Set the radio server in Settings"
};

// The Radio button shows only when RADIO_SERVER is set and the sign has a speaker (or is the --web emulator).
function get_radio_support() {
    call_endpoint("/is_radio_supported", function (value) {
        var supported = JSON.parse(value);
        document.getElementById("RADIO").hidden = !supported;
        if (!supported) {
            document.getElementById("radio_div").hidden = true;
            clearTimeout(radio_status_timer);
        }
    });
}

function update_radio_controls() {
    clearTimeout(radio_status_timer);
    if (document.getElementById("radio_div").hidden) {
        return;
    }
    call_endpoint("/radio/status", function (response) {
        show_radio_status(JSON.parse(response));
    });
    radio_status_timer = setTimeout(update_radio_controls, 2000);
}

// The tuning dial covers the North American FM channels, 87.9-107.9 MHz in 0.2 MHz steps, in tenths of a MHz.
var RADIO_MIN = 879;
var RADIO_MAX = 1079;
var RADIO_STEP = 2;
var RADIO_DIAL_INSET = 20;  // px kept free at each end of the dial; 108 lies just past the last channel, 107.9
var radio_tenths = null;
var radio_dragging = false;
// While the dial shows a frequency the sign has not confirmed yet, polled status must not move it back.
var radio_local_until = 0;
var radio_key_timer = null;

function radio_snap(tenths) {
    var channel = Math.round((tenths - RADIO_MIN) / RADIO_STEP);
    return RADIO_MIN + RADIO_STEP * Math.max(0, Math.min((RADIO_MAX - RADIO_MIN) / RADIO_STEP, channel));
}

function radio_dial_x(tenths) {
    var fraction = (tenths - RADIO_MIN) / (RADIO_MAX - RADIO_MIN);
    return "calc(" + RADIO_DIAL_INSET + "px + (100% - " + 2 * RADIO_DIAL_INSET + "px) * " + fraction + ")";
}

function show_radio_frequency(tenths) {
    radio_tenths = tenths;
    var mhz = (tenths / 10).toFixed(1);
    document.getElementById("radio_frequency").textContent = mhz;
    document.getElementById("radio_needle").style.left = radio_dial_x(tenths);
    document.getElementById("radio_dial").setAttribute("aria-valuenow", mhz);
}

function setup_radio_dial() {
    // About 540 px: room for the brass buttons and a dial wider than the mode buttons' column.
    var strut = document.getElementById("radio_strut");
    for (var i = 0; i < 11; i++) {
        strut.append(document.createElement("span"));
    }

    var dial = document.getElementById("radio_dial");
    for (var mhz = 88; mhz <= 108; mhz++) {
        var tick = document.createElement("div");
        tick.className = "radio_tick";
        tick.style.left = radio_dial_x(mhz * 10);
        tick.style.height = (mhz % 4 === 0 ? 16 : mhz % 2 === 0 ? 10 : 6) + "px";
        dial.append(tick);
        if (mhz % 4 === 0) {
            var label = document.createElement("div");
            label.className = mhz % 8 === 4 ? "radio_label radio_label_minor" : "radio_label";
            label.style.left = radio_dial_x(mhz * 10);
            label.textContent = mhz;
            dial.append(label);
        }
    }

    function from_x(client_x) {
        var box = dial.getBoundingClientRect();
        var left = box.left + RADIO_DIAL_INSET;
        var width = box.width - 2 * RADIO_DIAL_INSET;
        return radio_snap(RADIO_MIN + (RADIO_MAX - RADIO_MIN) * Math.max(0, Math.min(1, (client_x - left) / width)));
    }

    // The needle follows the finger, but the sign is retuned only on release, not for every channel passed.
    dial.addEventListener("pointerdown", function (e) {
        e.preventDefault();  // no text selection or scrolling while dragging
        dial.setPointerCapture(e.pointerId);
        dial.focus();
        radio_dragging = true;
        show_radio_frequency(from_x(e.clientX));
    });
    dial.addEventListener("pointermove", function (e) {
        if (radio_dragging) {
            show_radio_frequency(from_x(e.clientX));
        }
    });
    function release() {
        if (radio_dragging) {
            radio_dragging = false;
            radio_local_until = Date.now() + 3000;
            tune_radio((radio_tenths / 10).toFixed(1));
        }
    }
    dial.addEventListener("pointerup", release);
    dial.addEventListener("pointercancel", release);

    dial.addEventListener("keydown", function (e) {
        var moves = { ArrowLeft: -RADIO_STEP, ArrowDown: -RADIO_STEP, ArrowRight: RADIO_STEP, ArrowUp: RADIO_STEP, PageDown: -10, PageUp: 10 };
        var target = e.key in moves ? radio_tenths + moves[e.key] : e.key === "Home" ? RADIO_MIN : e.key === "End" ? RADIO_MAX : null;
        if (target === null || radio_tenths === null) {
            return;
        }
        e.preventDefault();
        show_radio_frequency(radio_snap(target));
        radio_local_until = Date.now() + 3000;
        // Held arrow keys repeat; send once they settle.
        clearTimeout(radio_key_timer);
        radio_key_timer = setTimeout(function () {
            tune_radio((radio_tenths / 10).toFixed(1));
        }, 300);
    });
}

// confirmed: the reply to this page's own tune or step, which always updates the dial.
function show_radio_status(status, confirmed) {
    if (confirmed) {
        radio_local_until = 0;
    }
    if (!radio_dragging && Date.now() > radio_local_until) {
        show_radio_frequency(Math.round(status.frequency / 100000));
    }
    document.getElementById("radio_error").textContent = "";

    // Only why the radio is not playing; signal and station details are on the sign.
    var text = RADIO_STATE_TEXT[status.state] || "";
    if (status.state === "streaming") {
        text = status.audio === "paused" ? "Paused while another sound plays" : "";
    }
    document.getElementById("radio_state").textContent = text;
}

function radio_request(endpoint) {
    fetch("api" + endpoint)
        .then(async function (resp) {
            var body = await resp.json().catch(function () { return null; });
            if (!resp.ok || !body || body.ok !== true) {
                throw new Error((body && body.error) ? body.error : ("HTTP " + resp.status));
            }
            show_radio_status(body, true);
        })
        .catch(function (err) {
            radio_local_until = 0;
            document.getElementById("radio_error").textContent = err.message;
        });
}

// Steps whole 200 kHz channels.
function step_radio(channels) {
    radio_request("/radio/step/" + channels);
}

function tune_radio(mhz) {
    if (String(mhz).trim() !== "") {
        radio_request("/radio/tune/" + encodeURIComponent(String(mhz).trim()));
    }
}

// Free Sketch's camera: the phone's camera is cropped to the panel's 4:1 shape and shrunk onto the 128x32
// sketch canvas, and each frame is sent to the sign as raw RGB bytes over a WebSocket (planesign/camera.py),
// which writes it into the sketch. Only frames that are sent get drawn here, so the canvas always matches the
// sign and stopping leaves the last frame on both, ready to draw over.
var CAMERA_FPS = 20;
var CAMERA_MAX_RETRIES = 5;
// Close codes from camera.py.
var CAMERA_CLOSE_TAKEN_OVER = 4000;
var CAMERA_CLOSE_NOT_SKETCH = 4001;

var camera_feed = {
    stream: null,
    socket: null,
    wanted: false,
    facing: "user",
    single_camera: false,
    capture_timer: null,
    retry_timer: null,
    retries: 0,
    frames_sent: 0,
    fps_since: 0,
    notice_until: 0,
    stages: null
};

function camera_supported() {
    return !!(navigator.mediaDevices && navigator.mediaDevices.getUserMedia);
}

function set_camera_status(text, is_error) {
    var status = document.getElementById("free_sketch_camera_status");
    status.textContent = text || "";
    status.classList.toggle("error", !!is_error);
}

// A message the fps counter leaves alone for a few seconds.
function set_camera_notice(text, is_error) {
    set_camera_status(text, is_error);
    camera_feed.notice_until = performance.now() + 4000;
}

function update_camera_buttons() {
    var button = document.getElementById("free_sketch_camera");
    button.innerHTML = camera_feed.wanted ? "&#128247; Stop" : "&#128247; Camera";
    button.classList.toggle("active", camera_feed.wanted);
    button.setAttribute("aria-pressed", camera_feed.wanted ? "true" : "false");
    document.getElementById("free_sketch_camera_snapshot").hidden = !camera_feed.stream;
    document.getElementById("free_sketch_camera_flip").hidden = !camera_feed.stream || camera_feed.single_camera;
}

function prepare_camera_controls() {
    var button = document.getElementById("free_sketch_camera");
    // Plain HTTP cannot open the camera, so there the button goes to the HTTPS page, as the mic does.
    button.hidden = window.isSecureContext && !camera_supported();
    button.title = window.isSecureContext ? "Stream your camera onto the sketch" : "Opens the sign's HTTPS page, where the camera works";
    update_camera_buttons();
}

function toggle_camera() {
    if (!window.isSecureContext) {
        window.location.href = secure_page_url();
    } else if (camera_feed.wanted) {
        stop_camera("Camera stopped. Draw over the frame, or Undo to get your sketch back.");
    } else {
        start_camera();
    }
}

function camera_error_message(err) {
    if (err && err.name === "NotAllowedError") {
        return "Camera permission was denied. Allow the camera for this site in the browser's settings.";
    }
    if (err && (err.name === "NotFoundError" || err.name === "OverconstrainedError")) {
        return "No camera was found.";
    }
    if (err && err.name === "NotReadableError") {
        return "The camera is in use by another app.";
    }
    return "Camera failed: " + (err && err.message ? err.message : err);
}

async function open_camera_stream() {
    var stream = await navigator.mediaDevices.getUserMedia({
        audio: false,
        video: { facingMode: { ideal: camera_feed.facing }, width: { ideal: 640 }, height: { ideal: 480 } }
    });
    if (!camera_feed.wanted) {
        // Stopped while the permission prompt was open.
        stream.getTracks().forEach(function (track) { track.stop(); });
        return;
    }
    if (camera_feed.stream) {
        camera_feed.stream.getTracks().forEach(function (track) { track.stop(); });
    }
    camera_feed.stream = stream;
    var video = document.getElementById("camera_video");
    video.srcObject = stream;
    await video.play();
    update_camera_flip_button();
}

async function start_camera() {
    if (!camera_supported() || camera_feed.wanted) {
        return;
    }
    camera_feed.wanted = true;
    camera_feed.retries = 0;
    stop_free_sketch_drawing();
    clear_free_sketch_hover();
    update_camera_buttons();
    set_camera_status("Opening the camera…");
    try {
        await open_camera_stream();
    } catch (err) {
        stop_camera(camera_error_message(err), true);
        return;
    }
    if (!camera_feed.wanted) {
        return;
    }
    // Undo after the camera brings back the sketch from before it.
    save_free_sketch_undo_state();
    update_camera_buttons();
    connect_camera_socket();
    camera_feed.fps_since = performance.now();
    camera_feed.frames_sent = 0;
    capture_camera_frame();
}

function stop_camera(status, is_error) {
    camera_feed.wanted = false;
    clearTimeout(camera_feed.capture_timer);
    clearTimeout(camera_feed.retry_timer);
    camera_feed.capture_timer = null;
    camera_feed.retry_timer = null;
    if (camera_feed.socket) {
        var socket = camera_feed.socket;
        camera_feed.socket = null;
        socket.close(1000);
    }
    if (camera_feed.stream) {
        camera_feed.stream.getTracks().forEach(function (track) { track.stop(); });
        camera_feed.stream = null;
    }
    document.getElementById("camera_video").srcObject = null;
    update_camera_buttons();
    set_camera_status(status, is_error);
}

// Undo, Clear and loading a saved sketch replace the whole sketch, so the camera must not cover it again.
function stop_camera_for_edit() {
    if (camera_feed.wanted) {
        stop_camera("");
    }
}

function connect_camera_socket() {
    var url = new URL("api/camera/stream", window.location.href);
    url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
    var socket = new WebSocket(url.href);
    socket.binaryType = "arraybuffer";
    camera_feed.socket = socket;
    set_camera_status("Connecting to the sign…");

    socket.onopen = function () {
        camera_feed.retries = 0;
        set_camera_status("Streaming to the sign");
    };
    socket.onclose = function (event) {
        if (camera_feed.socket !== socket) {
            return;
        }
        camera_feed.socket = null;
        if (event.code === CAMERA_CLOSE_TAKEN_OVER) {
            stop_camera("Another device took over the camera.", true);
        } else if (event.code === CAMERA_CLOSE_NOT_SKETCH) {
            stop_camera("The sign left Free Sketch.");
        } else if (camera_feed.wanted && camera_feed.retries < CAMERA_MAX_RETRIES) {
            camera_feed.retries += 1;
            set_camera_status("Lost the sign, reconnecting…");
            camera_feed.retry_timer = setTimeout(connect_camera_socket, 1000 * camera_feed.retries);
        } else if (camera_feed.wanted) {
            stop_camera("Could not reach the sign's camera stream.", true);
        }
    };
}

function camera_stages() {
    if (!camera_feed.stages) {
        // Halving in steps keeps detail from shimmering, which one big bilinear downscale does.
        var sizes = [[512, 128], [256, 64]];
        camera_feed.stages = sizes.map(function (size) {
            var canvas = document.createElement("canvas");
            canvas.width = size[0];
            canvas.height = size[1];
            var ctx = canvas.getContext("2d");
            ctx.imageSmoothingEnabled = true;
            ctx.imageSmoothingQuality = "high";
            return { canvas: canvas, ctx: ctx };
        });
    }
    return camera_feed.stages;
}

function capture_camera_frame() {
    if (!camera_feed.wanted) {
        return;
    }
    camera_feed.capture_timer = setTimeout(capture_camera_frame, 1000 / CAMERA_FPS);

    var video = document.getElementById("camera_video");
    var socket = camera_feed.socket;
    var vw = video.videoWidth;
    var vh = video.videoHeight;
    // Skip a frame rather than queue it, so the sign always gets the newest one.
    if (video.readyState < 2 || !vw || !vh || !socket || socket.readyState !== WebSocket.OPEN || socket.bufferedAmount !== 0) {
        return;
    }

    var canvas = document.getElementById("free_sketch_canvas");
    var width = canvas.width;
    var height = canvas.height;

    // Crop the centered strip with the panel's 4:1 shape.
    var target = width / height;
    var sx = 0, sy = 0, sw = vw, sh = vh;
    if (vw / vh > target) {
        sw = vh * target;
        sx = (vw - sw) / 2;
    } else {
        sh = vw / target;
        sy = (vh - sh) / 2;
    }

    var stages = camera_stages();
    var first = stages[0];
    first.ctx.save();
    if (camera_feed.facing === "user") {
        // Mirror the front camera, like every selfie view.
        first.ctx.setTransform(-1, 0, 0, 1, first.canvas.width, 0);
    }
    first.ctx.drawImage(video, sx, sy, sw, sh, 0, 0, first.canvas.width, first.canvas.height);
    first.ctx.restore();
    for (var i = 1; i < stages.length; i++) {
        stages[i].ctx.drawImage(stages[i - 1].canvas, 0, 0, stages[i].canvas.width, stages[i].canvas.height);
    }

    var ctx = canvas.getContext("2d");
    ctx.imageSmoothingEnabled = true;
    ctx.imageSmoothingQuality = "high";
    ctx.drawImage(stages[stages.length - 1].canvas, 0, 0, width, height);
    // The drawing tools rely on unsmoothed pixels.
    ctx.imageSmoothingEnabled = false;

    var rgba = ctx.getImageData(0, 0, width, height).data;
    var rgb = new Uint8Array(width * height * 3);
    for (var p = 0, q = 0; p < rgba.length; p += 4, q += 3) {
        rgb[q] = rgba[p];
        rgb[q + 1] = rgba[p + 1];
        rgb[q + 2] = rgba[p + 2];
    }
    socket.send(rgb.buffer);
    camera_feed.frames_sent += 1;

    var now = performance.now();
    if (now - camera_feed.fps_since >= 1000) {
        if (now >= camera_feed.notice_until) {
            var fps = Math.round(camera_feed.frames_sent * 1000 / (now - camera_feed.fps_since));
            set_camera_status("Streaming to the sign · " + fps + " fps");
        }
        camera_feed.frames_sent = 0;
        camera_feed.fps_since = now;
    }
}

async function flip_camera() {
    camera_feed.facing = camera_feed.facing === "user" ? "environment" : "user";
    if (!camera_feed.stream) {
        return;
    }
    try {
        await open_camera_stream();
    } catch (err) {
        stop_camera(camera_error_message(err), true);
    }
}

// Hides Flip on a device with one camera. The device list is only complete after permission.
function update_camera_flip_button() {
    navigator.mediaDevices.enumerateDevices()
        .then(function (devices) {
            camera_feed.single_camera = devices.filter(function (device) { return device.kind === "videoinput"; }).length < 2;
            update_camera_buttons();
        })
        .catch(function () { });
}

function camera_snapshot() {
    post_json_endpoint("/free_sketch/save", {}, function (body) {
        set_camera_notice("Saved " + body.filename);
        load_free_sketch_gallery();
    });
}

// Phones stop the camera in the background anyway; stopping here also releases the sign for another device.
document.addEventListener("visibilitychange", function () {
    if (document.hidden && camera_feed.wanted) {
        stop_camera("Camera paused while this page was in the background.");
    }
});

function get_audio_support() {
    call_endpoint("/is_audio_supported", function (value) {
        value = JSON.parse(value);
        console.log("Is audio supported? " + value);
        document.getElementById("mic_button").hidden = !value;
        document.getElementById("sounds_div").hidden = !value;
        if (value) {
            populate_soundboard();

            if (window.location.protocol === 'http:') {
                // Like Camera, Free Sketch's Live button goes to the HTTPS page, where the mic works.
                var sketchLive = document.getElementById("free_sketch_live");
                sketchLive.hidden = false;
                sketchLive.title = "Opens the sign's HTTPS page, where the mic works";
                sketchLive.addEventListener("click", function () { window.location.href = secure_page_url(); });

                // Mic recording requires HTTPS — replace mic button with link
                var micBtn = document.getElementById("mic_button");

                var wrapper = document.createElement("div");
                wrapper.className = "box4";
                wrapper.style.display = "flex";
                wrapper.style.justifyContent = "center";
                wrapper.style.alignItems = "center";

                var enableBtn = document.createElement("a");
                enableBtn.href = secure_page_url();
                enableBtn.textContent = "Enable Mic";
                enableBtn.style.display = "flex";
                enableBtn.style.justifyContent = "center";
                enableBtn.style.alignItems = "center";
                enableBtn.style.width = "120px";
                enableBtn.style.height = "120px";
                enableBtn.style.borderRadius = "50%";
                enableBtn.style.backgroundColor = "#444";
                enableBtn.style.color = "#ccc";
                enableBtn.style.textDecoration = "none";
                enableBtn.style.fontSize = "14px";
                enableBtn.style.textAlign = "center";

                wrapper.appendChild(enableBtn);
                micBtn.parentNode.replaceChild(wrapper, micBtn);
                return;
            }

            try {
                // get audio stream from user's mic
                navigator.mediaDevices.getUserMedia({
                    audio: true
                })
                    .then(async function (stream) {
                        var microphone = await open_microphone(stream);
                        recorder = microphone.recorder;
                        live_talker = microphone.live;
                        recordButton.style.touchAction = "none";
                        recordButton.addEventListener("pointerdown", start_recording);
                        recordButton.addEventListener("pointerup", stop_recording);
                        recordButton.addEventListener("pointercancel", stop_recording);
                        recordButton.addEventListener("lostpointercapture", stop_recording);
                        window.addEventListener("blur", stop_recording);
                    })
                    .catch(report_audio_error);
            } catch (e) {
                report_audio_error(e);
            }
        }
    });
}

// Ordered keyword rules: the first match wins, so put specific names before generic ones.
var sound_icon_rules = [
    [/weather|storm|thunder|lightning/, "⛈️"],
    [/police|siren|whoop|red ?alert|alarm|alert/, "🚨"],
    [/clock|time ?up|timer/, "⏰"],
    [/birthday|party/, "🎉"],
    [/fog/, "🚢"],
    [/fail|wah|wrong|sad/, "👎"],
    [/airhorn|air ?horn|awooga|horn/, "📣"],
    [/plane|airplane|flight|ding/, "✈️"],
    [/cat/, "🐱"],
    [/dog|bark/, "🐶"],
    [/cricket|bug/, "🦗"],
    [/dialup|dial ?up|modem|phone/, "☎️"],
    [/excellent|nice|good|yay|cheer|clap|applause/, "🎉"],
    [/fart|toot/, "💨"],
    [/jeopardy|quiz|think/, "🧠"],
    [/correct|right|win|success/, "✅"],
    [/cena|muscle|strong/, "💪"],
    [/joke|laugh|haha|funny/, "🤣"],
    [/money|change|cash|coin|cha ?ching/, "💵"],
    [/record|scratch|vinyl|dj/, "💿"],
    [/whistle|slide/, "🎶"],
    [/easy/, "👍"],
    [/windows|startup|boot/, "🪟"],
    [/zelda|secret|game/, "🎮"],
    [/drum|rimshot/, "🥁"],
    [/bell|ding ?dong|chime/, "🔔"],
    [/music|theme|song|tune/, "🎵"],
    [/ehoh/, "🗣️"]
];

function get_sound_icon(name) {
    var lower = name.toLowerCase();
    for (var i = 0; i < sound_icon_rules.length; i++) {
        if (sound_icon_rules[i][0].test(lower)) {
            return sound_icon_rules[i][1];
        }
    }
    return "🔊";
}

function get_sound_label(name) {
    return name
        .replace(/[-_]+/g, " ")
        .replace(/\s+/g, " ")
        .trim()
        .replace(/\b\w/g, function (c) { return c.toUpperCase(); });
}

function build_soundboard(board, filenames) {
    board.textContent = "";

    for (var i = 0; i < filenames.length; i++) {
        var parts = filenames[i].split("/");
        var filename = parts[parts.length - 1];
        var name = filename.replace(/\.[^.]+$/, "");
        var label = get_sound_label(name);

        var button = document.createElement("button");
        button.type = "button";
        button.className = "soundboard_button";
        button.title = label;
        button.setAttribute("aria-label", "Play " + label);
        button.addEventListener("click", play_a_sound.bind(null, filename));

        var icon = document.createElement("span");
        icon.className = "soundboard_icon";
        icon.setAttribute("aria-hidden", "true");
        icon.textContent = get_sound_icon(name);

        var text = document.createElement("span");
        text.className = "soundboard_label";
        text.textContent = label;

        button.appendChild(icon);
        button.appendChild(text);
        board.appendChild(button);
    }
}

function populate_soundboard() {
    call_endpoint("/get_sounds", function (value) {
        build_soundboard(document.getElementById("soundboard"), JSON.parse(value));
    });
}

// The pinned game belongs to the sign, not to this page, so the dropdown is restored from the
// server on every load rather than from whatever this browser session happened to select.
var game_pickers = {
    nfl: {
        league: "nfl",
        refresh_timer: null,
        selection: "",
        selection_epoch: 0,
        selections_pending: 0,
        retry_soon: function (data) { return (data["games"] || []).length === 0; }
    },
    mlb: {
        league: "mlb",
        refresh_timer: null,
        selection: "",
        selection_epoch: 0,
        selections_pending: 0,
        retry_soon: function (data) { return data["status"] === "loading"; }
    }
};

function get_league_games(picker) {
    var epoch_at_request = picker.selection_epoch;
    var settled_at_request = picker.selections_pending === 0;

    call_endpoint("/get_" + picker.league + "_games", function (response) {
        var data = JSON.parse(response);
        var games = data["games"] || [];
        var select = document.getElementById(picker.league + "_game_select");

        if (select) {
            while (select.options.length > 1) {
                select.remove(1);
            }
            games.forEach(function (game) {
                var option = document.createElement("option");
                option.value = game["id"];
                option.text = game["label"];
                select.add(option);
            });

            // This response only reflects the pinned game when no pick was in flight as it was
            // sent and none was made while waiting; otherwise the local choice is the newer one.
            var settled = settled_at_request && picker.selections_pending === 0 && picker.selection_epoch === epoch_at_request;
            var wanted = settled ? (data["selected"] || "") : picker.selection;
            select.value = wanted;
            if (select.value !== wanted) {
                // The pinned game is gone from the schedule, so fall back to the auto option.
                select.selectedIndex = 0;
            }
            picker.selection = select.value;
        }

        schedule_league_refresh(picker, picker.retry_soon(data));
    });
}

function schedule_league_refresh(picker, retry_soon) {
    clearTimeout(picker.refresh_timer);
    var container = document.getElementById(picker.league + "_div");
    if (!container || container.hidden) {
        return;
    }
    picker.refresh_timer = setTimeout(function () {
        get_league_games(picker);
    }, retry_soon ? 2000 : 30000);
}

function set_league_game(picker, game_id) {
    picker.selection = game_id;
    picker.selection_epoch += 1;
    picker.selections_pending += 1;
    call_endpoint("/set_" + picker.league + "_game/" + encodeURIComponent(game_id), null, function () {
        picker.selections_pending -= 1;
    });
}

function get_nfl_games() {
    get_league_games(game_pickers.nfl);
}

function set_nfl_game(game_id) {
    set_league_game(game_pickers.nfl, game_id);
}

function get_mlb_games() {
    get_league_games(game_pickers.mlb);
}

function set_mlb_game(game_id) {
    set_league_game(game_pickers.mlb, game_id);
}

function set_mode(mode) {
    set_current_mode_button(mode);

    if (mode !== 'FLAGQUIZ' && flagquiz_is_fullscreen) {
        exit_flagquiz_fullscreen();
    }

    if (mode !== 'CUSTOM_MESSAGE') {
        document.getElementById('custom_message_div').hidden = true;
    }
    if (mode !== 'CGOL') {
        document.getElementById('cgol_div').hidden = true;
    }
    if (mode !== 'PONG') {
        document.getElementById('pong_div').hidden = true;
    }
    if (mode !== 'FLAGQUIZ') {
        document.getElementById('flagquiz_div').hidden = true;
    }
    if (mode !== 'SNOW') {
        document.getElementById('snow_div').hidden = true;
    }
    if (mode !== 'FINANCE') {
        document.getElementById('finance_div').hidden = true;
    }
    if (mode !== 'LIGHTNING') {
        document.getElementById('lightning_div').hidden = true;
    }
    if (mode == 'LIGHTNING') {
        show_lightning_controls();
    }
    if (mode !== 'SPACE') {
        document.getElementById('space_div').hidden = true;
    } else {
        show_space_view('orrery');  // the Space button starts the tour
    }
    if (mode !== 'SATELLITE') {
        document.getElementById('satellite_div').hidden = true;
    }
    if (mode !== 'COUNTDOWN') {
        document.getElementById('countdown_div').hidden = true;
    }
    if (mode !== 'MANDELBROT') {
        document.getElementById('mandelbrot_div').hidden = true;
    }
    if (mode !== 'TRACK_A_FLIGHT') {
        document.getElementById('track-a-flight_div').hidden = true;
    }
    if (mode !== 'NFL') {
        document.getElementById('nfl_div').hidden = true;
        clearTimeout(game_pickers.nfl.refresh_timer);
    }
    if (mode !== 'MLB') {
        document.getElementById('mlb_div').hidden = true;
        clearTimeout(game_pickers.mlb.refresh_timer);
    }
    if (mode !== 'FREE_SKETCH') {
        close_free_sketch_modal();
    }
    if (mode !== 'RADIO') {
        document.getElementById('radio_div').hidden = true;
        clearTimeout(radio_status_timer);
    } else {
        document.getElementById('radio_div').hidden = false;
        update_radio_controls();
    }
    if (mode == 'CGOL') {
        var ele = document.getElementsByName('cgolstyle');
        for (i = 0; i < ele.length; i++) {
            if (ele[i].checked)
                break;
        }
        call_endpoint("/set_mode/" + mode + "?style=" + ele[i].value);
    } else {
        call_endpoint("/set_mode/" + mode);
    }

    if (mode == 'FREE_SKETCH') {
        open_free_sketch_modal();
    }

}

function set_lightning_mode(mode) {
    call_endpoint("/lightning_mode/" + mode);
    sync_lightning_controls(mode);
}

// Sends Space mode's camera to one stop of its solar system tour, or to the Sun-Earth-Moon view, which stays
// until another stop is picked. The sign switches to Space if needed.
function space_tour(stop) {
    set_current_mode_button('SPACE');
    show_space_view(stop);
    call_endpoint("/space/tour/" + stop);
}

function show_space_view(view) {
    document.getElementById('space_tellurion').setAttribute('aria-pressed', view === 'sun-earth-moon' ? 'true' : 'false');
}

function show_lightning_controls() {
    var lightningDiv = document.getElementById('lightning_div');
    if (lightningDiv) {
        lightningDiv.hidden = false;
    }
    sync_lightning_controls();
}

function sync_lightning_controls(mode) {
    var sliderDiv = document.getElementById('lightning_slider_div');
    var selectedMode = mode;

    if (!selectedMode) {
        var selectedButton = document.querySelector('input[name="lightningmode"]:checked');
        selectedMode = selectedButton ? selectedButton.value : '1';
    }

    if (sliderDiv) {
        sliderDiv.hidden = String(selectedMode) !== '2' && String(selectedMode) !== '3';
    }
}

function set_snow_mode(mode) {
    call_endpoint("/snow_mode/" + mode);

    detail = document.getElementById("Detail");
    overview = document.getElementById("Overview");
    if (mode == detail.value) {
        detail.checked = true;
        overview.checked = false;
    }
    else if (mode == overview.value) {
        detail.checked = false;
        overview.checked = true;
    }
    else {
        detail.checked = false;
        overview.checked = false;
    }
}

function set_mandelbrot_color(mode) {
    call_endpoint("/mandelbrot_color/" + mode);
}

function set_satellite_mode(mode) {
    call_endpoint("/satellite_mode/" + mode);
}

function set_color_mode(color) {
    call_endpoint("/set_color_mode/" + color);
}

function set_countdown() {
    var date_input = document.getElementById('setdatetime');
    if (!date_input.value) {
        date_input.reportValidity();
        return;
    }
    // The leading "a" keeps the message segment non-empty; the server strips it.
    var message = 'a' + document.getElementById('countdown_message').value;
    call_endpoint("/set_countdown/" + encodeURIComponent(date_input.value) + "/" + encodeURIComponent(message));
}

function show_options() {
    read_conf();
    document.getElementById("optionsSidebar").showModal();
    document.documentElement.classList.add("settings_open");
    show_update_log();
}

// The installer's last line says whether the run succeeded; without it, it is still running or was cut off.
function show_update_log() {
    call_endpoint("/update_log", function (log) {
        var lines = log.trim().split("\n");
        var last = lines[lines.length - 1];
        var outcome = /^PlaneSign update (succeeded|FAILED)/.exec(last);
        var result = document.getElementById("update_result");
        result.textContent = outcome ? last : "Update in progress (or interrupted)";
        result.className = outcome && outcome[1] === "FAILED" ? "update_failed" : "";
        var pre = document.getElementById("update_log");
        pre.textContent = log;
        pre.scrollTop = pre.scrollHeight;
    });
}

function hide_options() {
    document.getElementById("optionsSidebar").close();
}

function fill_location_from_browser() {
    var btn = document.getElementById("geolocate_button");
    if (!navigator.geolocation) {
        console.warn("[Geolocation] Browser does not support geolocation");
        alert("Geolocation is not supported by your browser.");
        return;
    }
    console.log("[Geolocation] Requesting position from browser…");
    btn.disabled = true;
    var originalHtml = btn.innerHTML;
    btn.textContent = "Locating…";
    navigator.geolocation.getCurrentPosition(
        function (position) {
            console.log("[Geolocation] Position acquired — lat: " + position.coords.latitude + ", lon: " + position.coords.longitude + ", accuracy: " + position.coords.accuracy + "m");
            var latField = document.getElementById("SENSOR_LAT");
            var lonField = document.getElementById("SENSOR_LON");
            if (latField) {
                latField.value = position.coords.latitude.toFixed(6);
                console.log("[Geolocation] Set SENSOR_LAT to " + latField.value);
            } else {
                console.warn("[Geolocation] SENSOR_LAT field not found in config form");
            }
            if (lonField) {
                lonField.value = position.coords.longitude.toFixed(6);
                console.log("[Geolocation] Set SENSOR_LON to " + lonField.value);
            } else {
                console.warn("[Geolocation] SENSOR_LON field not found in config form");
            }
            btn.innerHTML = originalHtml;
            btn.disabled = false;
        },
        function (error) {
            console.error("[Geolocation] Error (" + error.code + "): " + error.message);
            alert("Unable to retrieve your location: " + error.message);
            btn.innerHTML = originalHtml;
            btn.disabled = false;
        },
        { enableHighAccuracy: true, timeout: 10000 }
    );
}

function read_conf() {
    if (document.getElementById("config").childElementCount == 1 && !document.getElementById("optionsSidebar").open) {
        var xhr = new XMLHttpRequest()
        xhr.open("GET", "api/get_config", true);
        xhr.onreadystatechange = function () {
            if (xhr.readyState === XMLHttpRequest.DONE) {
                var status = xhr.status;
                if (status === 0 || (status >= 200 && status < 400)) {
                    var value = xhr.responseText;

                    var data = JSON.parse(value);
                    var itm = document.getElementById("linetemplate");
                    for (let i = 0; i < Object.keys(data).length; i++) {
                        // DATATYPES describes the form fields; it is not a setting itself.
                        if (String(Object.keys(data)[i]) == "DATATYPES") {
                            continue
                        }

                        var metadata = data.DATATYPES.find(function (item) {
                            return item.id == String(Object.keys(data)[i]);
                        });
                        var form_type = metadata ? metadata.type : "text";
                        var form_min = metadata ? metadata.min : null;
                        var form_max = metadata ? metadata.max : null;
                        var form_step = metadata ? metadata.step : null;
                        var form_options = metadata ? metadata.options || [] : [];
                        var form_secret = metadata && metadata.secret === true;

                        var cln = itm.cloneNode(true);
                        cln.removeAttribute("id");
                        cln.removeAttribute("style")
                        cln.title = metadata ? metadata.description : "";
                        cln.childNodes[1].textContent = String(Object.keys(data)[i]).replaceAll('_', ' ') + ": ";
                        cln.childNodes[1].htmlFor = String(Object.keys(data)[i]);
                        if (form_type == "select") {
                            // Options come from the API (e.g. DEFAULT_MODE lists DisplayMode), so none are hardcoded here.
                            var select = document.createElement("select");
                            select.className = "configline";
                            form_options.forEach(function (option_value) {
                                var option = document.createElement("option");
                                option.value = option_value;
                                option.textContent = option_value.replaceAll('_', ' ');
                                select.add(option);
                            });
                            cln.replaceChild(select, cln.childNodes[2]);
                        } else {
                            cln.childNodes[2].type = form_type;
                            if (form_secret) {
                                cln.childNodes[2].autocomplete = "off";
                                cln.childNodes[2].spellcheck = false;
                            }
                        }
                        cln.childNodes[2].name = String(Object.keys(data)[i]);
                        cln.childNodes[2].id = String(Object.keys(data)[i]);
                        if (form_type == "checkbox") {
                            cln.childNodes[2].removeAttribute("value")
                            cln.childNodes[2].checked = (String(data[Object.keys(data)[i]]).toLowerCase() === 'true');
                        } else if (form_type == "number" || form_type == "range") {
                            cln.childNodes[2].required = true;
                            if (form_step != null) {
                                cln.childNodes[2].step = form_step;
                            } else {
                                if (form_type == "number") { cln.childNodes[2].step = "any"; }
                            }
                            if (form_min != null) {
                                cln.childNodes[2].min = form_min;
                            }
                            if (form_max != null) {
                                cln.childNodes[2].max = form_max;
                            }
                            cln.childNodes[2].value = String(data[Object.keys(data)[i]]);
                        } else {
                            cln.childNodes[2].value = String(data[Object.keys(data)[i]]);
                        }

                        document.getElementById("config").insertBefore(cln, document.getElementById("config").lastElementChild)
                    }


                    // Show the geolocation button if SENSOR_LAT/LON fields exist
                    if (document.getElementById("SENSOR_LAT") && document.getElementById("SENSOR_LON")) {
                        document.getElementById("geolocate_button").style.display = "";
                        console.log("[Geolocation] SENSOR_LAT and SENSOR_LON fields detected — showing geolocation button");
                    }
                } else {
                    console.error("Failed to load configuration: HTTP " + status);
                    // Oh no! There has been an error with the request!
                }
            }
        };
        xhr.send();
    }
}

function update_sign_status() {
    call_endpoint("/status", function (current_status) {
        if (current_status === "0") {
            document.getElementById("toggle_switch").checked = false;
        } else {
            document.getElementById("toggle_switch").checked = true;
        }
    });

    call_endpoint("/get_mode", function (current_mode) {
        if (current_mode && current_mode !== "0") {
            show_mode_controls(current_mode);
        }
    });

    restore_mode_options();
}

// Marks the sign's current mode and opens its options, loading whatever data they need. Used when
// the page loads and when the sign is switched back on, rather than when a mode button is clicked.
function show_mode_controls(mode) {
    set_current_mode_button(mode);
    var button = document.getElementById(mode);
    if (!button) {
        return;
    }

    // Each mode's options sit in the element right after its button.
    var options = button.nextElementSibling;
    if (options && options.hidden && mode !== "FINANCE") {
        options.hidden = false;
    }

    if (mode == "FINANCE") {
        // Shows the search box once the ticker list has loaded.
        get_tickers();
    } else if (mode == "SNOW") {
        get_resorts(get_saved_resorts);
    } else if (mode == "LIGHTNING") {
        sync_lightning_controls();
    } else if (mode == "NFL") {
        get_nfl_games();
    } else if (mode == "MLB") {
        get_mlb_games();
    } else if (mode == "FLAGQUIZ") {
        poll_flagquiz_state();
    } else if (mode == "FREE_SKETCH") {
        open_free_sketch_modal();
    } else if (mode == "RADIO") {
        update_radio_controls();
    }
}

// Sets the option controls to what the sign is using, instead of the defaults in the HTML.
function restore_mode_options() {
    call_endpoint("/get_mode_options", function (response) {
        var options = JSON.parse(response);
        check_radio("cgolstyle", options.cgol_style);
        check_radio("satellitestyle", options.satellite_mode);
        check_radio("lightningmode", options.lightning_mode);
        document.getElementById("lightning_slider").value = options.lightning_zoom;
        sync_lightning_controls();
        // A resort picked from the search shows statically, which has no radio, so none stays checked.
        check_radio("snowmode", options.snow_mode);
        document.getElementById("colormap").value = options.mandelbrot_color;
        document.getElementById("mandelbrot_slider").value = options.mandelbrot_colorscale;
        show_space_view(options.space_view);
    });
}

function check_radio(name, value) {
    document.getElementsByName(name).forEach(function (radio) {
        radio.checked = radio.value === String(value);
    });
}
