import glob
import io
import json
import logging
import math
import os
import random
import re
import signal
import subprocess
import tempfile
import threading
import wave
from datetime import datetime

import flagquiz
import games
import lightning
import mic_stream
import mlb
import network
import nfl
import outside
import outside_lab
import planes
import psclock
import radio
import shared_config
import space
import stream_server
import utilities
from finance import get_tickers
from flask import Flask, jsonify, request, send_from_directory
from modes import DisplayMode, startup_mode_names
from PIL import Image
from snow import SnowMode, delete_user_resort, load_user_list, populate_resort_lists, save_current_resort
from werkzeug.exceptions import RequestEntityTooLarge
from werkzeug.serving import make_server

SKETCHES_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "sketches")
FREE_SKETCH_BRUSH_SIZES = {1, 2, 3, 4, 5}
FREE_SKETCH_BRUSH_SHAPES = {"square", "plus", "x", "circle"}

app = Flask(__name__)
# Outside lab at /outside/lab; opened from the "Outside lab" button in the web UI's Outside controls.
app.register_blueprint(outside_lab.blueprint)

# Requests are served on separate threads; serialize the handlers that rewrite and re-read sign.conf
config_lock = threading.Lock()

# Choices for "#select" settings in sign.conf.sample, built here so the web UI never hardcodes them.
CONFIG_SELECT_OPTIONS = {"DEFAULT_MODE": lambda: [name for name in startup_mode_names() if name != "RADIO" or radio.radio_available()]}
# Checks for "#text" settings whose values the sign parses.
CONFIG_TEXT_CHECKS = {"RADIO_SERVER": radio.server_error}

# Color modes 0-5 are the presets in custom_message.py; from 6 up a value is 6 + 0xRRGGBB from the color picker.
CUSTOM_COLOR_OFFSET = 6
MAX_COLOR_MODE = CUSTOM_COLOR_OFFSET + 0xFFFFFF
# A pong paddle is 6 rows tall, so its top row can be at most 32 - 6.
PONG_PADDLE_MAX_Y = 26


def int_param(value, low, high):
    """value as an int when it is a whole number from low to high, otherwise None."""
    try:
        number = int(value)
    except ValueError:
        return None
    return number if low <= number <= high else None


def bad_request(message):
    return jsonify({"ok": False, "error": message}), 400


@app.route("/get_config")
def get_config():
    with config_lock:
        utilities.read_config()
        conf = shared_config.CONF.copy()
    sample, datatypes = shared_config.load_config_schema()
    for datatype in datatypes:
        if datatype["type"] == "select":
            datatype["options"] = CONFIG_SELECT_OPTIONS[datatype["id"]]()
    sample["DATATYPES"] = datatypes

    options_by_key = {datatype["id"]: datatype["options"] for datatype in sample["DATATYPES"] if "options" in datatype}
    for key in sample:
        if key not in conf:
            continue
        if key in options_by_key:
            # Match a hand-edited value case-insensitively; an unknown one keeps the sample default so the dropdown is never blank.
            value = conf[key].strip().upper()
            if value in options_by_key[key]:
                sample[key] = value
        else:
            sample[key] = conf[key]

    return json.dumps(sample)


def config_value_error(datatype, value):
    """Why value is not valid for a sign.conf.sample setting, or None. Saved values are parsed with float() or int()
    without a fallback, some only at startup, so a bad one must never reach sign.conf."""
    key, kind = datatype["id"], datatype["type"]
    if kind == "checkbox":
        return None if value in ("true", "false") else f"{key} must be true or false"
    if kind == "select":
        return None if value in CONFIG_SELECT_OPTIONS[key]() else f"{key} is not one of its choices"
    if kind == "text":
        return CONFIG_TEXT_CHECKS[key](value) if key in CONFIG_TEXT_CHECKS else None
    if kind not in ("number", "range"):
        return None
    try:
        number = float(value)
    except ValueError:
        return f"{key} must be a number"
    low = float(datatype.get("min", "-inf"))
    high = float(datatype.get("max", "inf"))
    if not math.isfinite(number) or not low <= number <= high:
        return f"{key} must be from {datatype.get('min', '-∞')} to {datatype.get('max', '∞')}"
    # A range slider moves in whole steps of 1 unless the sample sets a step, matching the browser.
    step = float(datatype.get("step", "1" if kind == "range" else "0"))
    if step:
        steps = (number - (low if math.isfinite(low) else 0)) / step
        if not math.isclose(steps, round(steps), abs_tol=1e-9):
            return f"{key} must be in steps of {datatype.get('step', '1')}"
    return None


@app.route("/write_config", methods=["POST"])
def write_config():
    values = request.get_json(silent=True)
    defaults, datatypes = shared_config.load_config_schema()
    if request.args or not isinstance(values, dict) or not values or any(key not in defaults or not isinstance(value, str) or "\n" in value or "\r" in value for key, value in values.items()):
        logging.warning("Rejected invalid configuration payload")
        return jsonify({"ok": False, "error": "Send configuration as a JSON object of known settings with single-line string values, without query parameters"}), 400
    errors = [error for datatype in datatypes if datatype["id"] in values for error in [config_value_error(datatype, values[datatype["id"]])] if error]
    if errors:
        logging.warning("Rejected configuration: %s", "; ".join(errors))
        return jsonify({"ok": False, "error": "; ".join(errors)}), 400
    try:
        with config_lock:
            with open(shared_config.config_path, "w", encoding="utf-8") as f:
                f.writelines(f"{key}={value}\n" for key, value in values.items())
                f.flush()
                os.fsync(f.fileno())

            utilities.read_config()
        shared_config.shared_forced_sign_update.set()
        return jsonify({"ok": True})
    except Exception as e:
        logging.exception(f"Failed to write {shared_config.config_path}")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/status")
def get_status():
    return str(shared_config.shared_mode.value)


@app.route("/preview")
def get_preview():
    """The emulator's frame server port, for the web UI's matrix preview; null on the physical panel."""
    return jsonify({"port": shared_config.ws_port if shared_config.emulated_display else None})


@app.route("/outside/status")
def get_outside_status():
    return jsonify(outside.outside_status())


@app.route("/outside/time", methods=["POST"])
def set_outside_time():
    data = request.get_json(silent=True)
    offset = data.get("offset_minutes") if isinstance(data, dict) else None
    if not isinstance(offset, int) or isinstance(offset, bool) or not 0 <= offset <= 1440:
        return jsonify({"error": "offset_minutes must be an integer from 0 to 1440"}), 400
    if data.get("clear_lab") is True and outside.lab_active(shared_config.data_dict):
        outside.clear_lab(shared_config.data_dict, "Return to now in the web UI")
    shared_config.shared_outside_offset_minutes.value = offset
    shared_config.shared_outside_time_update.set()
    return jsonify(outside.outside_status())


def clock_status():
    return {"now": psclock.now(shared_config.local_timezone).isoformat(), "fake": psclock.is_fake(), "speed": psclock.speed(), "description": psclock.describe()}


@app.route("/debug/clock")
def debug_clock():
    """Read the clock; ?at=ISO_TIME[&speed=FACTOR] sets it (speed defaults to 1), ?speed=FACTOR alone changes the pace, ?reset=1 restores real time."""
    if not shared_config.emulated_display:
        return jsonify({"error": "The debug clock is only available with --web"}), 404
    try:
        if request.args.get("reset"):
            psclock.reset_clock()
        elif "at" in request.args or "speed" in request.args:
            at = psclock.parse_time(request.args["at"]) if "at" in request.args else psclock.time()
            psclock.set_clock(at, float(request.args.get("speed", 1)))
        else:
            return jsonify(clock_status())
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    logging.info(f"Clock set to {psclock.describe()}")
    shared_config.shared_forced_sign_update.set()
    # Outside's astronomy worker recomputes the sky for the new time right away instead of within a second.
    shared_config.shared_outside_time_update.set()
    return jsonify(clock_status())


@app.route("/turn_on")
def turn_on():
    shared_config.shared_mode.value = shared_config.shared_prev_mode.value
    shared_config.shared_forced_sign_update.set()
    return ""


@app.route("/turn_off")
def turn_off():
    shared_config.shared_prev_mode.value = shared_config.shared_mode.value
    shared_config.shared_mode.value = DisplayMode.SIGN_OFF.value
    shared_config.shared_forced_sign_update.set()
    return ""


@app.route("/set_color_mode/<color>")
def set_color_mode(color):
    color_mode = int_param(color, 0, MAX_COLOR_MODE)
    if color_mode is None:
        return bad_request(f"Color mode must be a whole number from 0 to {MAX_COLOR_MODE}")
    shared_config.shared_color_mode.value = color_mode
    shared_config.shared_forced_sign_update.set()
    return ""


# The browser prefixes the message with one character so the segment is never empty; path: lets it contain "/".
@app.route("/set_countdown/<datetimestr>/<path:countdownmsg>")
def set_countdown(datetimestr, countdownmsg):
    try:
        countdown_datetime = datetime.fromisoformat(datetimestr)
    except ValueError:
        return jsonify({"ok": False, "error": "Invalid countdown date"}), 400
    shared_config.data_dict["countdown_datetime"] = countdown_datetime
    shared_config.data_dict["countdown_message"] = countdownmsg[1:].strip()
    shared_config.shared_forced_sign_update.set()
    return ""


@app.route("/get_possible_flights/<query_string>")
def get_possible_flights(query_string):
    try:
        flights = planes.search_live_flights(query_string)
    except Exception as error:
        if network.is_offline_error(error):
            network.log_unreachable("Live flight search", error)
            return jsonify({"results": [], "error": "The sign is offline"}), 503
        logging.exception("Live flight search failed")
        return jsonify({"results": [], "error": "Flight search is unavailable right now"}), 502

    results = []
    for flight in flights:
        number = flight.number if flight.number != "N/A" else flight.callsign
        label = number if number == flight.callsign else f"{number} ({flight.callsign})"
        results.append({"id": flight.callsign, "type": "live", "label": label, "detail": {"callsign": flight.callsign, "route": f"{flight.origin_airport_iata} - {flight.destination_airport_iata}", "reg": flight.registration}})

    return jsonify({"results": results})


@app.route("/set_track_a_flight/<flight_num>")
def set_track_a_flight(flight_num):
    shared_config.data_dict["track_a_flight_num"] = planes.normalize_callsign(flight_num)
    shared_config.shared_mode.value = DisplayMode.TRACK_A_FLIGHT.value
    shared_config.shared_forced_sign_update.set()
    return ""


@app.route("/free_sketch/pixel", methods=["POST"])
def set_free_sketch_pixel():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"ok": False, "error": "Expected JSON object"}), 400

    rainbow = bool(data.get("rainbow", False))

    try:
        x = int(data["x"])
        y = int(data["y"])
        if rainbow:
            r, g, b = utilities.rainbow_pen_color(int(data.get("rainbow_angle", 0)))
        else:
            r = int(data["r"])
            g = int(data["g"])
            b = int(data["b"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return jsonify({"ok": False, "error": "Expected integer x, y, r, g, b"}), 400

    try:
        brush_size = int(data.get("brush_size", 1))
    except (TypeError, ValueError, OverflowError):
        return jsonify({"ok": False, "error": "Brush size must be 1, 2, 3, 4, or 5"}), 400

    brush_shape = data.get("brush_shape", "square")
    if not isinstance(brush_shape, str) or brush_shape not in FREE_SKETCH_BRUSH_SHAPES:
        brush_shape = "square"

    if not 0 <= x < 128 or not 0 <= y < 32:
        return jsonify({"ok": False, "error": "Coordinates must be in range x=0-127, y=0-31"}), 400
    if not 0 <= r <= 255 or not 0 <= g <= 255 or not 0 <= b <= 255:
        return jsonify({"ok": False, "error": "RGB values must be in range 0-255"}), 400
    if brush_size not in FREE_SKETCH_BRUSH_SIZES:
        return jsonify({"ok": False, "error": "Brush size must be 1, 2, 3, 4, or 5"}), 400

    color = bytes((r, g, b))
    pixel_buffer = shared_config.free_sketch_pixels.get_obj()
    with shared_config.free_sketch_pixels.get_lock():
        utilities.paint_brush(pixel_buffer, x, y, brush_size, color, brush_shape)

    return jsonify({"ok": True})


@app.route("/free_sketch/line", methods=["POST"])
def set_free_sketch_line():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"ok": False, "error": "Expected JSON object"}), 400

    rainbow = bool(data.get("rainbow", False))

    try:
        x0 = int(data["x0"])
        y0 = int(data["y0"])
        x1 = int(data["x1"])
        y1 = int(data["y1"])
        if rainbow:
            rainbow_angle = int(data.get("rainbow_angle", 0))
            r, g, b = utilities.rainbow_pen_color(rainbow_angle)
        else:
            r = int(data["r"])
            g = int(data["g"])
            b = int(data["b"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return jsonify({"ok": False, "error": "Expected integer x0, y0, x1, y1, r, g, b"}), 400

    try:
        brush_size = int(data.get("brush_size", 1))
    except (TypeError, ValueError, OverflowError):
        return jsonify({"ok": False, "error": "Brush size must be 1, 2, 3, 4, or 5"}), 400

    brush_shape = data.get("brush_shape", "square")
    if not isinstance(brush_shape, str) or brush_shape not in FREE_SKETCH_BRUSH_SHAPES:
        brush_shape = "square"

    if not 0 <= x0 < 128 or not 0 <= y0 < 32 or not 0 <= x1 < 128 or not 0 <= y1 < 32:
        return jsonify({"ok": False, "error": "Coordinates must be in range x=0-127, y=0-31"}), 400
    if not 0 <= r <= 255 or not 0 <= g <= 255 or not 0 <= b <= 255:
        return jsonify({"ok": False, "error": "RGB values must be in range 0-255"}), 400
    if brush_size not in FREE_SKETCH_BRUSH_SIZES:
        return jsonify({"ok": False, "error": "Brush size must be 1, 2, 3, 4, or 5"}), 400

    color = bytes((r, g, b))
    pixel_buffer = shared_config.free_sketch_pixels.get_obj()
    with shared_config.free_sketch_pixels.get_lock():
        for offset, (px, py) in enumerate(utilities.bresenham_line(x0, y0, x1, y1)):
            if rainbow:
                color = bytes(utilities.rainbow_pen_color(rainbow_angle + offset * utilities.FREE_SKETCH_RAINBOW_STEP))
            utilities.paint_brush(pixel_buffer, px, py, brush_size, color, brush_shape)

    return jsonify({"ok": True})


@app.route("/free_sketch/sync", methods=["POST"])
def sync_free_sketch():
    """Sync the entire canvas state from the client (used for undo)."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"ok": False, "error": "Expected JSON object"}), 400

    pixels = data.get("pixels")
    if not isinstance(pixels, list):
        return jsonify({"ok": False, "error": "Expected pixels array"}), 400

    # Expected: 128 * 32 * 3 = 12288 values
    if len(pixels) != 128 * 32 * 3:
        return jsonify({"ok": False, "error": "Invalid pixel data length"}), 400

    # Validate all values are 0-255
    try:
        pixel_bytes = bytes([int(v) for v in pixels])
    except (TypeError, ValueError, OverflowError):
        return jsonify({"ok": False, "error": "Invalid pixel values"}), 400

    pixel_buffer = shared_config.free_sketch_pixels.get_obj()
    with shared_config.free_sketch_pixels.get_lock():
        pixel_buffer[:] = pixel_bytes

    return jsonify({"ok": True})


@app.route("/free_sketch/clear", methods=["POST"])
def clear_free_sketch():
    pixel_buffer = shared_config.free_sketch_pixels.get_obj()
    with shared_config.free_sketch_pixels.get_lock():
        pixel_buffer[:] = b"\x00" * len(pixel_buffer)
    return jsonify({"ok": True})


def _free_sketch_image():
    pixel_buffer = shared_config.free_sketch_pixels.get_obj()
    with shared_config.free_sketch_pixels.get_lock():
        pixels = bytes(pixel_buffer)
    return Image.frombytes("RGB", (128, 32), pixels)


@app.route("/free_sketch/current")
def current_free_sketch():
    image = io.BytesIO()
    _free_sketch_image().save(image, format="PNG")
    return image.getvalue(), 200, {"Content-Type": "image/png", "Cache-Control": "no-store"}


@app.route("/free_sketch/save", methods=["POST"])
def save_free_sketch():
    os.makedirs(SKETCHES_DIR, exist_ok=True)
    img = _free_sketch_image()
    stem = "sketch_" + datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = stem + ".png"
    # Camera snapshots can come several a second; never overwrite an earlier save.
    number = 2
    while os.path.exists(os.path.join(SKETCHES_DIR, filename)):
        filename = f"{stem}_{number}.png"
        number += 1
    img.save(os.path.join(SKETCHES_DIR, filename))
    return jsonify({"ok": True, "filename": filename})


@app.route("/free_sketch/list")
def list_free_sketches():
    os.makedirs(SKETCHES_DIR, exist_ok=True)
    files = sorted(glob.glob(os.path.join(SKETCHES_DIR, "*.png")), reverse=True)
    sketches = []
    for f in files:
        name = os.path.basename(f)
        sketches.append({"filename": name, "url": "/api/free_sketch/image/" + name})
    return jsonify({"ok": True, "sketches": sketches})


@app.route("/free_sketch/load/<filename>", methods=["POST"])
def load_free_sketch(filename):
    if not utilities.validate_sketch_filename(filename):
        return jsonify({"ok": False, "error": "Invalid filename"}), 400
    filepath = os.path.join(SKETCHES_DIR, filename)
    if not os.path.isfile(filepath):
        return jsonify({"ok": False, "error": "Sketch not found"}), 404
    img = Image.open(filepath).convert("RGB")
    if img.size != (128, 32):
        return jsonify({"ok": False, "error": "Invalid sketch dimensions"}), 400
    pixels = img.tobytes()
    pixel_buffer = shared_config.free_sketch_pixels.get_obj()
    with shared_config.free_sketch_pixels.get_lock():
        pixel_buffer[:] = pixels
    return jsonify({"ok": True})


@app.route("/free_sketch/delete/<filename>", methods=["POST"])
def delete_free_sketch(filename):
    if not utilities.validate_sketch_filename(filename):
        return jsonify({"ok": False, "error": "Invalid filename"}), 400
    filepath = os.path.join(SKETCHES_DIR, filename)
    if not os.path.isfile(filepath):
        return jsonify({"ok": False, "error": "Sketch not found"}), 404
    os.remove(filepath)
    return jsonify({"ok": True})


@app.route("/free_sketch/image/<filename>")
def serve_free_sketch_image(filename):
    if not utilities.validate_sketch_filename(filename):
        return jsonify({"ok": False, "error": "Invalid filename"}), 400
    return send_from_directory(SKETCHES_DIR, filename, mimetype="image/png")


STAMP_CATEGORIES = {"snowflake": {"dir": os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "icons", "santa"), "prefix": "snowflake", "max_num": 22}}


def _pick_random_stamp_num(category):
    """Pick a random stamp number using weighted distribution (matches snowfall.py)."""
    info = STAMP_CATEGORIES[category]
    if category == "snowflake":
        r = random.random()
        if r < 0.5:
            return 3
        elif r < 0.75:
            return random.choice([1, 4, 6, 16, 17, 18])
        elif r < 0.9:
            return random.choice([2, 7, 8, 9, 10, 11, 12, 13, 14, 15, 19, 20, 21, 22])
        else:
            return random.randint(1, info["max_num"])
    return random.randint(1, info["max_num"])


@app.route("/free_sketch/stamp", methods=["POST"])
def place_free_sketch_stamp():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"ok": False, "error": "Expected JSON object"}), 400

    try:
        x = int(data["x"])
        y = int(data["y"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return jsonify({"ok": False, "error": "Expected integer x, y"}), 400

    category = data.get("category", "")
    if not isinstance(category, str) or category not in STAMP_CATEGORIES:
        return jsonify({"ok": False, "error": "Invalid stamp category"}), 400

    if not 0 <= x < 128 or not 0 <= y < 32:
        return jsonify({"ok": False, "error": "Coordinates must be in range x=0-127, y=0-31"}), 400

    info = STAMP_CATEGORIES[category]
    num = _pick_random_stamp_num(category)
    stamp_id = f"{info['prefix']}{num}"
    filepath = os.path.join(info["dir"], f"{stamp_id}.png")

    if not os.path.isfile(filepath):
        return jsonify({"ok": False, "error": "Stamp image not found"}), 500

    sprite = Image.open(filepath).convert("RGBA")
    w, h = sprite.size

    if category == "snowflake":
        import numpy as np

        sat = random.random() * 0.8
        r_tint, g_tint, b_tint = utilities.hsv_2_rgb(0.56, sat, 1.0)
        rgba = np.array(sprite)
        mask = (rgba[:, :, 0] == 255) & (rgba[:, :, 1] == 255) & (rgba[:, :, 2] == 255) & (rgba[:, :, 3] == 255)
        rgba[mask] = [r_tint, g_tint, b_tint, 255]
        sprite = Image.fromarray(rgba)
        tint = [int(r_tint), int(g_tint), int(b_tint)]
    else:
        tint = None

    pixel_buffer = shared_config.free_sketch_pixels.get_obj()
    with shared_config.free_sketch_pixels.get_lock():
        utilities.stamp_sprite_on_buffer(pixel_buffer, sprite, x, y)

    return jsonify({"ok": True, "stamp_id": stamp_id, "width": w, "height": h, "tint": tint})


STAMP_ID_RE = re.compile(r"^([a-z]+)(\d+)$")


@app.route("/free_sketch/stamp_image/<stamp_id>")
def serve_stamp_image(stamp_id):
    m = STAMP_ID_RE.match(stamp_id)
    if not m:
        return jsonify({"ok": False, "error": "Invalid stamp ID"}), 400

    prefix = m.group(1)
    num = int(m.group(2))

    cat_info = None
    for info in STAMP_CATEGORIES.values():
        if info["prefix"] == prefix:
            cat_info = info
            break

    if not cat_info or not 1 <= num <= cat_info["max_num"]:
        return jsonify({"ok": False, "error": "Invalid stamp ID"}), 400

    return send_from_directory(cat_info["dir"], f"{prefix}{num}.png", mimetype="image/png")


@app.route("/set_mode/<mode>")
def set_mode(mode):
    if mode not in DisplayMode.__members__:
        return bad_request("Unknown mode")
    if mode == "RADIO" and not radio.radio_available():
        return bad_request("The radio needs an rtl_tcp server (RADIO_SERVER) and a speaker")
    shared_config.shared_mode.value = DisplayMode[mode].value
    if mode == "SPACE":
        # The Space button starts the tour; the tellurion has its own button (/space/tour/sun-earth-moon)
        shared_config.shared_space_view.value = 0
    if request.args:
        shared_config.arg_dict.update(request.args)
    shared_config.shared_forced_sign_update.set()
    return ""


@app.route("/games/player", methods=["POST"])
def update_game_player():
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or "player_id" not in data:
        return jsonify({"ok": False, "error": "player_id is required"}), 400
    try:
        player = games.register_player(data["player_id"], data.get("name"))
    except ValueError as error:
        return jsonify({"ok": False, "error": str(error)}), 400
    return jsonify({"ok": True, "player": player})


@app.route("/games/flagquiz/start", methods=["POST"])
def start_flagquiz():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"ok": False, "error": "JSON request data is required"}), 400
    difficulty = data.get("difficulty")
    if not isinstance(difficulty, str) or difficulty.casefold() not in flagquiz.DIFFICULTIES:
        return jsonify({"ok": False, "error": "difficulty must be easy, hard, expert, or vexillologist"}), 400
    if "player_id" not in data:
        return jsonify({"ok": False, "error": "player_id is required"}), 400
    try:
        player_id = games.normalize_player_id(data["player_id"])
    except ValueError as error:
        return jsonify({"ok": False, "error": str(error)}), 400
    result = flagquiz.start_game(difficulty, player_id)
    return jsonify(result)


@app.route("/games/flagquiz/difficulty", methods=["POST"])
def select_flagquiz_difficulty():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"ok": False, "error": "JSON request data is required"}), 400
    try:
        result = flagquiz.select_difficulty(data.get("difficulty"))
    except ValueError as error:
        return jsonify({"ok": False, "error": str(error)}), 400
    return jsonify(result)


@app.route("/games/flagquiz/study", methods=["POST"])
def select_flagquiz_study():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"ok": False, "error": "JSON request data is required"}), 400
    try:
        if "action" in data:
            result = flagquiz.study_action(data["action"])
        elif "compare_code" in data:
            result = flagquiz.select_study_comparison(data["compare_code"])
        else:
            result = flagquiz.select_study(data.get("code"))
    except ValueError as error:
        return jsonify({"ok": False, "error": str(error)}), 400
    return jsonify(result)


@app.route("/games/flagquiz/end", methods=["POST"])
def end_flagquiz():
    try:
        result = flagquiz.end_game()
    except flagquiz.FlagQuizConflict as error:
        return jsonify({"ok": False, "error": str(error)}), 409
    return jsonify(result)


@app.route("/games/flagquiz/state")
def flagquiz_state():
    try:
        player_id = games.normalize_player_id(request.args.get("player_id"))
    except ValueError as error:
        return jsonify({"ok": False, "error": str(error)}), 400
    try:
        status = flagquiz.get_game_status(player_id, request.args.get("name"))
    except ValueError as error:
        return jsonify({"ok": False, "error": str(error)}), 400
    return jsonify(status)


@app.route("/games/flagquiz/answer", methods=["POST"])
def submit_flagquiz_answer():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"ok": False, "error": "JSON request data is required"}), 400
    try:
        player_id = games.normalize_player_id(data.get("player_id"))
    except ValueError as error:
        return jsonify({"ok": False, "error": str(error)}), 400
    try:
        result = flagquiz.submit_answer(player_id, data.get("round_id"), data.get("answer"))
    except flagquiz.FlagQuizConflict as error:
        return jsonify({"ok": False, "error": str(error)}), 409
    except ValueError as error:
        return jsonify({"ok": False, "error": str(error)}), 400
    return jsonify(result)


@app.route("/games/flagquiz/drawing", methods=["POST"])
def submit_flagquiz_drawing():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"ok": False, "error": "JSON request data is required"}), 400
    try:
        player_id = games.normalize_player_id(data.get("player_id"))
        result = flagquiz.submit_drawing(player_id, data.get("round_id"), data.get("width"), data.get("height"), data.get("pixels"))
    except flagquiz.FlagQuizConflict as error:
        return jsonify({"ok": False, "error": str(error)}), 409
    except TypeError as error:
        return bad_request(str(error))
    except ValueError as error:
        return jsonify({"ok": False, "error": str(error)}), 400
    return jsonify(result)


@app.route("/games/flagquiz/suggestions")
def flagquiz_suggestions():
    return jsonify({"ok": True, "results": flagquiz.get_country_suggestions(request.args.get("q", ""))})


@app.route("/games/flagquiz/flag/<path:code>")
def flagquiz_flag(code):
    code = flagquiz.normalize_country_code(code)
    if code not in {country["code"] for country in flagquiz.load_flag_entries()}:
        return jsonify({"ok": False, "error": "Unknown flag"}), 404
    return send_from_directory(flagquiz.FLAG_IMAGE_DIR, f"{code}.png", mimetype="image/png")


@app.route("/get_mode")
def get_mode():
    return DisplayMode(shared_config.shared_mode.value).name


@app.route("/get_mode_options")
def get_mode_options():
    """Current per-mode settings, so a freshly loaded page shows what the sign is using."""
    return jsonify(
        {
            "cgol_style": str(shared_config.arg_dict.get("style", "1")),
            "satellite_mode": shared_config.shared_satellite_mode.value,
            "lightning_mode": shared_config.shared_lightning_mode.value,
            "lightning_zoom": shared_config.shared_lightning_zoomind.value,
            "snow_mode": shared_config.shared_snow_mode.value,
            "mandelbrot_color": shared_config.shared_mandelbrot_color.value,
            "mandelbrot_colorscale": shared_config.shared_mandelbrot_colorscale.value,
            "space_view": space.LUNAR if shared_config.shared_space_view.value == 1 else space.ORRERY,
        }
    )


@app.route("/identify")
def identify():
    current_mode = shared_config.shared_mode.value
    # Re-triggering mid-flash must not make IDENTIFY its own return mode.
    if current_mode != DisplayMode.IDENTIFY.value:
        shared_config.shared_identify_return_mode.value = current_mode
    shared_config.shared_mode.value = DisplayMode.IDENTIFY.value
    shared_config.shared_forced_sign_update.set()
    return jsonify({"ok": True})


@app.route("/set_brightness/<brightness>")
def set_brightness(brightness):
    value = int_param(brightness, 0, 100)
    if value is None:
        return bad_request("Brightness must be a whole number from 0 to 100")
    shared_config.shared_current_brightness.value = value
    # shared_config.shared_forced_sign_update.set()
    return ""


@app.route("/set_pong_player_1/<spot>")
def set_pong_player1(spot):
    value = int_param(spot, 0, PONG_PADDLE_MAX_Y)
    if value is None:
        return bad_request(f"Paddle position must be a whole number from 0 to {PONG_PADDLE_MAX_Y}")
    shared_config.shared_pong_player1.value = value
    return ""


@app.route("/set_pong_player_2/<spot>")
def set_pong_player2(spot):
    value = int_param(spot, 0, PONG_PADDLE_MAX_Y)
    if value is None:
        return bad_request(f"Paddle position must be a whole number from 0 to {PONG_PADDLE_MAX_Y}")
    shared_config.shared_pong_player2.value = value
    return ""


@app.route("/get_brightness")
def get_brightness():
    return str(shared_config.shared_current_brightness.value)


@app.route("/get_volume")
def get_volume():
    volume = utilities.get_usb_audio_volume()
    return jsonify({"supported": volume is not None, "volume": volume})


@app.route("/set_volume/<volume>")
def set_volume(volume):
    try:
        requested = int(volume)
    except ValueError:
        return jsonify({"ok": False, "error": "Invalid volume"}), 400

    requested = max(0, min(100, requested))
    if not utilities.set_usb_audio_volume(requested):
        return jsonify({"ok": False, "error": "No audio output device detected"}), 503

    return jsonify({"ok": True, "volume": requested})


@app.route("/set_custom_message/", defaults={"message": ""})
# The browser prefixes the message with one character so the segment is never empty; path: lets it contain "/".
@app.route("/set_custom_message/<path:message>")
def set_custom_message(message):
    shared_config.data_dict["custom_message"] = message[1:]
    shared_config.shared_forced_sign_update.set()
    return ""


@app.route("/get_resort_opts")
def get_resort_opts():
    try:
        populate_resort_lists()
    except Exception as error:
        if not network.is_offline_error(error):
            raise
        network.log_unreachable("Ski resort list", error)
        return jsonify({"error": "The sign is offline"}), 503
    return jsonify(shared_config.data_dict["resort_info"])


@app.route("/snow_mode/<mode>")
def set_snow_mode(mode):
    try:
        shared_config.shared_snow_mode.value = SnowMode(int(mode)).value
    except ValueError:
        return bad_request("Unknown snow mode")
    return ""


@app.route("/display_resort/", defaults={"uuid": ""})
@app.route("/display_resort/<uuid>")
def display_resort(uuid):
    if uuid != "":
        shared_config.data_dict["displayed_resort"] = uuid
        shared_config.shared_snow_mode.value = SnowMode.STATIC.value
    return ""


@app.route("/save_current_resort")
def save_resort():
    save_current_resort()
    return ""


@app.route("/delete_saved_resort/", defaults={"uuid": ""})
@app.route("/delete_saved_resort/<uuid>")
def delete_resort(uuid):
    if uuid != "":
        delete_user_resort(uuid)
    return ""


@app.route("/get_saved_resorts")
def get_resorts():
    load_user_list()
    if "user_resorts" in shared_config.data_dict:
        data = shared_config.data_dict["user_resorts"]
    else:
        data = ""
    return "\n".join(data)


@app.route("/get_ticker_opts")
def get_ticker_opts():
    try:
        options = get_tickers()
    except Exception as error:
        if not network.is_offline_error(error):
            raise
        network.log_unreachable("Ticker list", error)
        return jsonify({"error": "The sign is offline"}), 503
    return jsonify(options)


@app.route("/submit_ticker/", defaults={"ticker": ""})
@app.route("/submit_ticker/<ticker>")
def submit_ticker(ticker):
    shared_config.data_dict["ticker"] = ticker
    return ""


def pinned_game_id(league, module, snapshot):
    """Report the pinned game, unpinning it once it drops out of a scoreboard we can trust."""
    key = f"{league}_game_id"
    game_id = shared_config.data_dict.get(key) or ""
    if not game_id:
        return ""
    # "unavailable" and "offline" mean the fetch itself failed, so an empty game list is no evidence that
    # the pinned game is gone and the selection survives until real data comes back.
    if snapshot.get("status") not in ("unavailable", "offline") and module.find_game(snapshot, game_id) is None:
        shared_config.data_dict[key] = ""
        shared_config.shared_forced_sign_update.set()
        return ""
    return game_id


@app.route("/get_nfl_games")
def get_nfl_games():
    snapshot = shared_config.data_dict.get("nfl")
    if not snapshot:
        return jsonify({"games": [], "selected": shared_config.data_dict.get("nfl_game_id") or "", "status": "loading"})
    military = str(shared_config.CONF.get("MILITARY_TIME", "false")).lower() == "true"
    return jsonify({"games": nfl.game_options(snapshot, psclock.time(), military), "selected": pinned_game_id("nfl", nfl, snapshot), "status": snapshot.get("status", "ready")})


@app.route("/set_nfl_game/", defaults={"game_id": ""})
@app.route("/set_nfl_game/<game_id>")
def set_nfl_game(game_id):
    # An empty id unpins the selection so the sign follows the next or live game on its own.
    if game_id and nfl.find_game(shared_config.data_dict.get("nfl"), game_id) is None:
        return jsonify({"ok": False, "error": "Unknown game"}), 404
    shared_config.data_dict["nfl_game_id"] = game_id
    shared_config.shared_forced_sign_update.set()
    return ""


@app.route("/get_mlb_games")
def get_mlb_games():
    snapshot = shared_config.data_dict.get("mlb")
    if not snapshot:
        return jsonify({"games": [], "selected": shared_config.data_dict.get("mlb_game_id") or "", "status": "loading"})
    military = str(shared_config.CONF.get("MILITARY_TIME", "false")).lower() == "true"
    return jsonify({"games": mlb.game_options(snapshot, psclock.time(), military), "selected": pinned_game_id("mlb", mlb, snapshot), "status": snapshot.get("status", "ready")})


@app.route("/set_mlb_game/", defaults={"game_id": ""})
@app.route("/set_mlb_game/<game_id>")
def set_mlb_game(game_id):
    # An empty id unpins the selection so the sign follows the next or live game on its own.
    if game_id and mlb.find_game(shared_config.data_dict.get("mlb"), game_id) is None:
        return jsonify({"ok": False, "error": "Unknown game"}), 404
    shared_config.data_dict["mlb_game_id"] = game_id
    shared_config.shared_forced_sign_update.set()
    return ""


@app.route("/lightning/<zi>")
def set_zoom(zi):
    value = int_param(zi, 0, lightning.ZOOM_LEVELS - 1)
    if value is None:
        return bad_request(f"Zoom must be a whole number from 0 to {lightning.ZOOM_LEVELS - 1}")
    shared_config.shared_lightning_zoomind.value = value
    return ""


@app.route("/lightning_mode/<mode>")
def set_lightning_mode(mode):
    value = int_param(mode, min(lightning.MAP_MODES), max(lightning.MAP_MODES))
    if value is None:
        return bad_request("Unknown lightning map mode")
    shared_config.shared_lightning_mode.value = value
    return ""


@app.route("/space/tour/<stop>")
def space_tour(stop):
    """Fly Space mode's camera to a stop on its tour (orrery, sun or a planet), or to the Sun-Earth-Moon tellurion,
    which stays until another stop is chosen. Switches to Space first if needed."""
    stop = stop.lower()
    if stop not in space.STOP_KEYS:
        return bad_request(f"Unknown stop; choose from {', '.join(space.STOP_KEYS)}")
    shared_config.shared_space_stop.value = space.STOP_KEYS.index(stop)
    # Space mode picks the request up on its next frame; only another mode needs to be interrupted
    if shared_config.shared_mode.value != DisplayMode.SPACE.value:
        shared_config.shared_mode.value = DisplayMode.SPACE.value
        shared_config.shared_forced_sign_update.set()
    return ""


@app.route("/halloween_lightning", defaults={"enabled": None})
@app.route("/halloween_lightning/<int(signed=True):enabled>")
def halloween_lightning(enabled):
    if enabled is None:
        return str(shared_config.shared_halloween_lightning.value)
    if enabled not in (0, 1):
        return jsonify({"ok": False, "error": "Expected 0 or 1"}), 400
    shared_config.shared_halloween_lightning.value = enabled
    return ""


@app.route("/mandelbrot_color/<mode>")
def set_mandelbrot_color(mode):
    # mandelbrot.py shows an unknown palette number in greyscale, so only the type needs checking.
    value = int_param(mode, 0, 2**31 - 1)
    if value is None:
        return bad_request("Colormap must be a whole number")
    shared_config.shared_mandelbrot_color.value = value
    return ""


@app.route("/set_mandelbrot_colorscale/<mode>")
def set_mandelbrot_colorscale(mode):
    try:
        value = float(mode)
    except ValueError:
        return bad_request("Color scale must be a number")
    if not math.isfinite(value) or value <= 0:
        return bad_request("Color scale must be a positive number")
    shared_config.shared_mandelbrot_colorscale.value = value
    return ""


@app.route("/satellite_mode/<mode>")
def set_satellite_mode(mode):
    value = int_param(mode, 1, 2)
    if value is None:
        return bad_request("Satellite mode must be 1 (overhead) or 2 (ISS)")
    shared_config.shared_satellite_mode.value = value
    return ""


SOUND_FILENAME_RE = re.compile(r"^[A-Za-z0-9 _.()\-]+\.mp3$")
# Keep in sync with the browser recorder and the nginx microphone route.
MAX_MIC_AUDIO_BYTES = 32 * 1024 * 1024


def _validate_sound_filename(filename):
    if not filename or ".." in filename or "/" in filename or "\\" in filename:
        return False
    return bool(SOUND_FILENAME_RE.match(filename))


def _wait_for_sound(process, sound_id):
    try:
        returncode = process.wait()
    finally:
        mic_stream.finish_clip(process)
    if returncode == -signal.SIGKILL:
        logging.info("Sound %s was cut off by a live mic talk", sound_id)
    elif returncode != 0:
        logging.error("Sound playback failed for %s (exit code %s)", sound_id, returncode)


@app.route("/is_audio_supported")
def is_audio_supported():
    if shared_config.emulated_display:
        return jsonify(True)
    return jsonify(shared_config.audio_device is not None)


@app.route("/is_radio_supported")
def is_radio_supported():
    return jsonify(radio.radio_available())


def radio_state():
    frequency = shared_config.shared_radio_frequency.value
    status = radio.current_status()
    return jsonify({"ok": True, "frequency": frequency, "frequency_mhz": radio.format_mhz(frequency), "state": status.get("state", "idle"), "audio": status.get("audio")})


@app.route("/radio/status")
def get_radio_status():
    return radio_state()


@app.route("/radio/tune/<mhz>")
def tune_radio(mhz):
    hz = radio.parse_mhz(mhz)
    if hz is None:
        return bad_request(f"Frequency must be from {radio.format_mhz(radio.MIN_HZ)} to {radio.format_mhz(radio.MAX_HZ)} MHz")
    radio.tune(hz)
    return radio_state()


@app.route("/radio/step/<int(signed=True):channels>")
def step_radio(channels):
    """Move up or down by whole 200 kHz channels."""
    if not 0 < abs(channels) <= radio.MAX_STEP_CHANNELS:
        return bad_request(f"Step by 1 to {radio.MAX_STEP_CHANNELS} channels")
    radio.tune(shared_config.shared_radio_frequency.value + channels * radio.CHANNEL_HZ)
    return radio_state()


@app.route("/play_mic_audio", methods=["POST"])
def play_mic_audio():
    logging.info(f"Mic audio content length: {request.content_length}")
    request.max_content_length = MAX_MIC_AUDIO_BYTES
    try:
        request_data = request.get_data()
        with wave.open(io.BytesIO(request_data), "rb") as recording:
            channels = recording.getnchannels()
            rate = recording.getframerate()
            frames = recording.getnframes()
            if recording.getsampwidth() != 2 or channels not in (1, 2) or not 8000 <= rate <= 192000 or frames == 0:
                raise ValueError("Unsupported WAV format")
            if len(recording.readframes(frames)) != frames * channels * 2:
                raise ValueError("Truncated WAV recording")
            duration = frames / rate
    except RequestEntityTooLarge:
        return jsonify({"ok": False, "error": "Microphone recordings must not exceed 32 MiB"}), 413
    except (wave.Error, EOFError, ValueError) as exc:
        logging.warning("Invalid microphone recording: %s", exc)
        return jsonify({"ok": False, "error": "Send a complete 16-bit PCM WAV recording (mono or stereo, 8-192 kHz)"}), 400

    if shared_config.emulated_display:
        # Emulated sign (--web): no speaker attached, so the browser plays back its own recording.
        return jsonify({"ok": True, "playback": "browser"})

    if shared_config.audio_device is None:
        return jsonify({"ok": False, "error": "No audio output device detected"}), 503

    try:
        with tempfile.NamedTemporaryFile(prefix="planesign-mic-", suffix=".wav") as f:
            f.write(request_data)
            f.flush()
            process = mic_stream.start_clip(["/usr/bin/aplay", "--quiet", "-D", utilities.get_audio_playback_device(), f.name], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
            try:
                _, stderr = process.communicate(timeout=duration + 10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
                raise
            finally:
                mic_stream.finish_clip(process)
    except (OSError, subprocess.TimeoutExpired):
        logging.exception("Could not run microphone playback")
        return jsonify({"ok": False, "error": "Microphone playback is unavailable or timed out"}), 503
    if process.returncode == -signal.SIGKILL:
        return jsonify({"ok": False, "error": "A live mic talk cut off the recording"}), 409
    if process.returncode != 0:
        logging.error("Microphone playback failed: %s", stderr)
        return jsonify({"ok": False, "error": "Could not play microphone audio on the sign"}), 500

    return jsonify({"ok": True, "playback": "sign"})


@app.route("/play_a_sound/<sound_id>")
def play_a_sound(sound_id):
    if not _validate_sound_filename(sound_id):
        return jsonify({"ok": False, "error": "Invalid sound"}), 400

    path = os.path.join(shared_config.sounds_dir, sound_id)
    if not os.path.isfile(path):
        return jsonify({"ok": False, "error": "Sound not found"}), 404

    if shared_config.emulated_display:
        # Emulated sign (--web): no audio hardware here, so the browser plays the file instead.
        logging.info(f"Delegating sound to browser: {sound_id}")
        return jsonify({"ok": True, "playback": "browser", "sound_id": sound_id})

    if shared_config.audio_device is None:
        return jsonify({"ok": False, "error": "No audio output device detected"}), 503

    logging.info(f"Playing sound: {sound_id}")

    try:
        process = mic_stream.start_clip(utilities.mp3_playback_command(path))
    except OSError:
        logging.exception("Could not start sound playback")
        return jsonify({"ok": False, "error": "Sound playback is unavailable"}), 503
    threading.Thread(target=_wait_for_sound, args=(process, sound_id), daemon=True).start()
    return jsonify({"ok": True, "playback": "sign"})


@app.route("/sound_file/<sound_id>")
def serve_sound_file(sound_id):
    if not _validate_sound_filename(sound_id):
        return jsonify({"ok": False, "error": "Invalid sound"}), 400
    return send_from_directory(os.path.abspath(shared_config.sounds_dir), sound_id, mimetype="audio/mpeg")


@app.route("/get_sounds")
def get_sounds():
    return jsonify(sorted(glob.glob(f"{shared_config.sounds_dir}/*.mp3"), key=str.casefold))


@app.route("/version")
def get_version():
    return utilities.get_version()


@app.route("/update_log")
def get_update_log():
    """Output of the latest install or update, written on the host by docker_install_and_update.sh."""
    return send_from_directory(os.path.abspath("logs"), "update.log", mimetype="text/plain", max_age=0)


@app.route("/device_info")
def get_device_info():
    import shutil
    import socket

    info = {}

    # Hostname
    info["hostname"] = socket.gethostname()

    # IP address
    try:
        result = subprocess.run(["hostname", "-I"], capture_output=True, text=True, timeout=5, check=False)
        addrs = result.stdout.strip().split()
        info["ip_address"] = addrs[0] if addrs else "N/A"
    except Exception:
        info["ip_address"] = "N/A"

    # CPU temperature
    try:
        with open("/sys/class/thermal/thermal_zone0/temp", "r") as f:
            temp_millideg = int(f.read().strip())
            temp_c = temp_millideg / 1000.0
            info["cpu_temp_c"] = round(temp_c, 1)
    except Exception:
        info["cpu_temp_c"] = None

    # Disk usage
    try:
        total, used, free = shutil.disk_usage("/")
        info["disk_total_gb"] = round(total / (1024**3), 1)
        info["disk_used_gb"] = round(used / (1024**3), 1)
        info["disk_free_gb"] = round(free / (1024**3), 1)
        info["disk_usage_percent"] = round(used / total * 100, 1)
    except Exception:
        info["disk_total_gb"] = None
        info["disk_used_gb"] = None
        info["disk_free_gb"] = None
        info["disk_usage_percent"] = None

    # Uptime
    try:
        with open("/proc/uptime", "r") as f:
            uptime_seconds = float(f.read().split()[0])
            days = int(uptime_seconds // 86400)
            hours = int((uptime_seconds % 86400) // 3600)
            minutes = int((uptime_seconds % 3600) // 60)
            info["uptime"] = f"{days}d {hours}h {minutes}m"
    except Exception:
        info["uptime"] = "N/A"

    # Memory usage
    try:
        with open("/proc/meminfo", "r") as f:
            meminfo = {}
            for line in f:
                parts = line.split(":")
                meminfo[parts[0].strip()] = int(parts[1].strip().split()[0])
            total_mb = meminfo["MemTotal"] / 1024
            available_mb = meminfo["MemAvailable"] / 1024
            used_mb = total_mb - available_mb
            info["mem_total_mb"] = round(total_mb, 0)
            info["mem_used_mb"] = round(used_mb, 0)
            info["mem_usage_percent"] = round(used_mb / total_mb * 100, 1)
    except Exception:
        info["mem_total_mb"] = None
        info["mem_used_mb"] = None
        info["mem_usage_percent"] = None

    return jsonify(info)


def api_server():
    signal.signal(signal.SIGINT, signal.SIG_IGN)

    app_server = make_server("0.0.0.0", shared_config.api_port, app, threaded=True)
    server_thread = threading.Thread(target=app_server.serve_forever, name="APIServerHTTP", daemon=True)
    server_thread.start()

    try:
        streams = stream_server.serve_streams()
    except OSError as error:
        streams = None
        logging.error(f"The camera and live mic streams could not listen on port {shared_config.camera_port}: {error}")

    shared_config.shared_shutdown_event.wait()

    logging.info("API server shutting down...")
    if streams is not None:
        streams.shutdown()
    app_server.shutdown()
    app_server.server_close()
