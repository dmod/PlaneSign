import io
import json
import logging
import math
import os
import random
import re
import subprocess
import threading
import time
import traceback
import unicodedata
from collections import namedtuple
from datetime import UTC, datetime
from functools import cmp_to_key
from itertools import pairwise
from math import cos, pi, sin
from urllib.parse import urljoin, urlparse
from zoneinfo import ZoneInfo

import network
import numpy as np
import psclock
import requests
import shapely
import shared_config
from bs4 import BeautifulSoup
from PIL import Image, ImageDraw, ImageFont
from rgbmatrix import graphics
from shapely.geometry import Point, shape
from shapely.strtree import STRtree
from shapely.validation import explain_validity
from tzfpy import get_tz, get_tzs

NUM_STEPS = 40
DEG_2_RAD = pi / 180.0
KM_2_MI = 0.6214
CM_2_IN = 0.3937008

region_polys = None
geojsons_loaded = False
logged_offline_mode = None
geojsons_lock = threading.Lock()

from modes import DisplayMode, planesign_mode_handler


def timezone_at(lat: float, lng: float) -> str | None:
    """Resolve a timezone using exact tests against tzfpy's simplified polygons."""
    if not -90 <= lat <= 90 or not -180 <= lng <= 180:
        raise ValueError("Latitude must be finite and within [-90, 90]; longitude must be finite and within [-180, 180]")

    longitude = 180 if lng == -180 else lng
    matches = get_tzs(lng=longitude, lat=lat)
    if not matches:
        logging.warning("No timezone found for coordinates (%s, %s); using UTC", lat, lng)
        return None
    if len(matches) == 1:
        return matches[0]

    preferred = get_tz(lng=longitude, lat=lat)
    name = preferred if preferred in matches else matches[0]
    logging.warning("Overlapping timezones at (%s, %s); selected %s from %s", lat, lng, name, matches)
    return name


def read_config():
    logging.info("Reading  config...")

    # Build the new config locally and then apply it, so other processes and API threads never see a half-loaded CONF
    conf = shared_config.load_config_values()

    shared_config.CONF.update(conf)
    for key in set(shared_config.CONF.keys()) - conf.keys():
        shared_config.CONF.pop(key, None)

    logging.info("Configuration loaded")
    logging.debug("Config values: %s", shared_config.config_for_logging(conf))

    global logged_offline_mode
    offline = network.offline_mode(conf)
    if offline != logged_offline_mode:
        if offline:
            logging.warning("OFFLINE MODE ON: third-party services (FlightRadar24, OpenWeather, NOAA, ESPN, Blitzortung, N2YO, Finnhub, OnTheSnow, ephemeris downloads, ...) are disabled; the web API remains available")
        elif logged_offline_mode is not None:
            logging.warning("Offline mode off: third-party services are enabled again")
        logged_offline_mode = offline

    local_tz = timezone_at(lat=float(shared_config.CONF["SENSOR_LAT"]), lng=float(shared_config.CONF["SENSOR_LON"]))
    if local_tz is None:
        shared_config.local_timezone = UTC
    else:
        logging.info(f"Detected timezone to be {local_tz}")
        shared_config.local_timezone = ZoneInfo(local_tz)


def acquire_lock(filepath):
    while True:
        try:
            fd = os.open(filepath + ".lock", os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.close(fd)
            break  # Lock acquired
        except FileExistsError:
            time.sleep(0.01)  # Wait and retry


def release_lock(filepath):
    try:
        os.remove(filepath + ".lock")
    except FileNotFoundError:
        pass  # Already removed


def safe_write(filepath, newdata):
    # Appends newdata to the end of a file safely
    acquire_lock(filepath)
    try:
        with open(filepath, "r+") as f:
            data = f.read()
            f.seek(0)
            f.write(data + f"{newdata}")
    finally:
        release_lock(filepath)


def random_angle():
    return random.randrange(0, 360)


def random_rgb_255_sum():
    _, r, g, b = next_color_rainbow_linear(random_angle())
    return r, g, b


def detect_usb_audio_device():
    result = subprocess.run(["aplay", "-l"], capture_output=True, text=True, check=False)
    lines = result.stdout.splitlines()
    for line in lines:
        if "USB Audio" in line and "card" in line and "device" in line:
            # Example line: card 0: UACDemoV10 [UACDemoV1.0], device 0: USB Audio [USB Audio]
            parts = line.split()
            card_index = parts.index("card") + 1
            device_index = parts.index("device") + 1
            card_num = parts[card_index].replace(":", "")
            device_num = parts[device_index].replace(":", "")
            shared_config.audio_device = f"hw:{card_num},{device_num}"
            shared_config.audio_card = card_num
            shared_config.audio_mixer_control = find_usb_volume_control(card_num)
            logging.info(f"Detected USB Audio device: {shared_config.audio_device} (mixer control: {shared_config.audio_mixer_control})")
            return


def get_audio_playback_device() -> str:
    device = shared_config.audio_device
    if device is None:
        raise RuntimeError("No audio output device detected")
    # ALSA's plug layer adapts sample rates and channels to the USB speaker.
    return f"plug{device}" if device.startswith("hw:") else device


def mp3_playback_command(path: str, loop: bool = False) -> list[str]:
    command = ["/usr/bin/mpg123", "--quiet", "--no-control", "-o", "alsa", "-a", get_audio_playback_device()]
    if loop:
        command += ["--loop", "-1"]
    return command + [path]


SPEAKER_HANDOVER_SECONDS = 2


def claim_speaker():
    """Take the speaker from the radio before opening it, and pair with release_speaker() once playback ends.
    Returns as soon as the radio has closed its player (at once when it is not playing), or after
    SPEAKER_HANDOVER_SECONDS if it has not, in which case the caller's player may fail to open the device."""
    with shared_config.speaker_claims.get_lock():
        shared_config.speaker_claims.value += 1
    shared_config.shared_radio_wake.set()
    deadline = time.monotonic() + SPEAKER_HANDOVER_SECONDS
    while shared_config.radio_holds_speaker.value:
        if time.monotonic() > deadline:
            logging.warning("The radio did not release the speaker in time")
            break
        time.sleep(0.01)


def release_speaker():
    with shared_config.speaker_claims.get_lock():
        shared_config.speaker_claims.value = max(0, shared_config.speaker_claims.value - 1)
    shared_config.shared_radio_wake.set()


def find_usb_volume_control(card_num):
    """Return the name of the best available playback volume control on a card, or None."""
    try:
        result = subprocess.run(["amixer", "-c", card_num, "controls"], capture_output=True, text=True, check=False)
        if result.returncode != 0:
            logging.error(f"Failed to get controls for card {card_num}: {result.stderr}")
            return None

        for control in ["Master", "PCM", "Speaker", "Headphone", "Playback"]:
            for line in result.stdout.splitlines():
                if control in line:
                    return control

        logging.error(f"No suitable volume control found for card {card_num}")
        return None
    except Exception as e:
        logging.error(f"Error looking up USB audio volume control: {e}")
        return None


def get_usb_audio_volume():
    """Return the current USB audio volume as a 0-100 percentage, or None if unavailable."""
    if shared_config.audio_card is None or shared_config.audio_mixer_control is None:
        return None

    try:
        # -M uses the mapped (perceptual) scale so it round-trips with set_usb_audio_volume
        result = subprocess.run(["amixer", "-M", "-c", shared_config.audio_card, "sget", shared_config.audio_mixer_control], capture_output=True, text=True, check=False)
        if result.returncode != 0:
            logging.error(f"Failed to read volume: {result.stderr}")
            return None

        if re.search(r"\[off\]", result.stdout):
            return 0

        match = re.search(r"\[(\d{1,3})%\]", result.stdout)
        if not match:
            logging.error("Could not parse volume from amixer output")
            return None

        return min(100, int(match.group(1)))
    except Exception as e:
        logging.error(f"Error reading USB audio volume: {e}")
        return None


def set_usb_audio_volume(percent):
    """Set the USB audio volume to a 0-100 percentage. Returns True on success."""
    if shared_config.audio_card is None or shared_config.audio_mixer_control is None:
        logging.error("Cannot set volume, no USB audio device detected")
        return False

    percent = max(0, min(100, int(percent)))

    try:
        result = subprocess.run(["amixer", "-M", "-c", shared_config.audio_card, "set", shared_config.audio_mixer_control, f"{percent}%", "unmute"], capture_output=True, text=True, check=False)
        if result.returncode != 0:
            logging.error(f"Failed to set volume: {result.stderr}")
            return False

        logging.info(f"Set USB audio volume to {percent}% using {shared_config.audio_mixer_control} control")
        return True
    except Exception as e:
        logging.error(f"Error setting USB audio volume: {e}")
        return False


def read_static_airport_data():
    with open("datafiles/airports.csv") as f:
        lines = f.readlines()
        for line in lines:
            parts = line.strip().split(",")
            code = parts[0]
            name = parts[1]
            lat = float(parts[2])
            lon = float(parts[3])
            shared_config.code_to_airport[code] = (name, lat, lon)

    logging.info(f"{len(shared_config.code_to_airport)} static airport configs added")


def normalize_country_name(name):
    name = "".join(c for c in unicodedata.normalize("NFKD", name) if not unicodedata.combining(c)).upper()
    name = re.sub(r"['’]", "", name)
    name = re.sub(r"[^A-Z0-9]+", " ", name).strip()
    return name.removeprefix("THE ")


def read_static_country_data():
    with open(f"{shared_config.datafiles_dir}/country_names.csv", encoding="utf-8") as f:
        for line in f:
            code, name = line.rstrip("\n").split(",", 1)
            shared_config.country_name_to_code[normalize_country_name(name)] = code

    # Codes are accepted too, since previously resolved codes are cached in satsup.txt and looked up again
    for code in set(shared_config.country_name_to_code.values()):
        shared_config.country_name_to_code.setdefault(code, code)

    logging.info(f"{len(shared_config.country_name_to_code)} static country names added")


def lookup_country_code(name):
    """Return the ISO 3166-1 alpha-3 code for a country name or code, e.g. "United States (US)" -> "USA", or None."""
    for candidate in (name, re.sub(r"\([^)]*\)", " ", name)):
        code = shared_config.country_name_to_code.get(normalize_country_name(candidate))
        if code:
            return code
    return None


def _area(geometry):
    """Area on a sphere, in steradians, from the Lambert cylindrical equal-area projection. Containing regions are nested
    and differ in size by orders of magnitude, so this ranks them as well as a geodesic area on the ellipsoid would."""
    return shapely.transform(geometry, lambda coords: np.column_stack((np.radians(coords[:, 0]), np.sin(np.radians(coords[:, 1]))))).area


class GeoJsonRegions:
    """Country, state, and water polygons in one spatial index."""

    def __init__(self, datafiles_dir):
        self.geometries = []
        self.areas = []
        self.properties = []
        self.kinds = []

        for kind, filename in (("country", "countries.geojson"), ("state", "states.geojson"), ("water", "water.geojson")):
            path = f"{datafiles_dir}/{filename}"
            with open(path, encoding="utf-8") as f:
                features = json.load(f)["features"]

            for feature in features:
                geometry = shape(feature["geometry"])
                if not geometry.is_valid:
                    properties = feature["properties"]
                    reason = explain_validity(geometry)
                    geometry = shapely.make_valid(geometry)
                    logging.warning("Repaired invalid geometry %s (%s) in %s: %s", properties["NAME"], properties["CODE"], path, reason)

                properties = feature["properties"]
                self.geometries.append(geometry)
                self.areas.append(None)
                self.properties.append((properties["CODE"], properties["NAME"]))
                self.kinds.append(kind)

        shapely.prepare(self.geometries)
        self.tree = STRtree(self.geometries)

    def _area(self, index):
        area = self.areas[index]
        if area is None:
            area = _area(self.geometries[index])
            self.areas[index] = area
        return area

    def lookup(self, point):
        """Return the smallest containing region, or None."""
        matches = sorted(self.tree.query(point, predicate="within"))
        if not matches:
            return None

        in_usa = any(self.kinds[index] == "country" and self.properties[index][0] == "USA" for index in matches)
        eligible = [index for index in matches if self.kinds[index] != "state" or in_usa]
        if not eligible:
            return None

        index = min(eligible, key=lambda i: (self._area(i), i))
        return self.kinds[index], *self.properties[index]


def read_geojsons():
    global region_polys
    global geojsons_loaded

    if geojsons_loaded:
        return

    with geojsons_lock:
        if not geojsons_loaded:
            region_polys = GeoJsonRegions(shared_config.datafiles_dir)
            geojsons_loaded = True


def preload_geojsons():
    """Build the reverse-geocoding index while the sign displays its startup screen."""
    threading.Thread(target=read_geojsons, name="GeoJSONLoader", daemon=True).start()


def reverse_geocode(lat, lon):
    """
    For a given lat/lon pair in degrees, returns a string representing the name
    of the state/country/body of water/point of interest, as well as the 'code'
    to display the region's flag or symbol via the icon saved in:
    f'{shared_config.icons_dir}/flags/{code}.png'
    """

    read_geojsons()

    point = Point(lon, lat)
    region = region_polys.lookup(point)

    if region is None:
        formatted_address = "Unknown"
        code = "UNKNOWN"
        logging.debug(f"Couldn't find reverse geocoding for lat/lon: ({lat},{lon})")
    else:
        kind, region_code, formatted_address = region
        if kind == "state":
            code = "states/" + region_code
        elif kind == "water":
            code = "OCEAN"
            if region_code in ["NORTH", "IMAG", "NEMO", "TRASH", "TRIANG", "TRENCH", "REEF", "NEMO", "SHIP"]:
                code = region_code
        else:
            code = region_code

        logging.info(f"Found location {formatted_address} for lat/lon ({lat},{lon}).")

    return formatted_address, code


class TextScroller:
    """
    Scrolling Textfield Object

    Arguments:
        (Required)
        sign: Planesign obj
        x: inteter - horiz. location on matrix (0 left)
        y: inteter - vert. location on matrix (0 top)
        color: rgb integer tuple (0-255, 0-255, 0-255)
        boxdim: (width, height) integer tuple - defines size of scrolling window display area in number of pixels

        (Default)
        text:   string - text to scroll. Setting to None or "" will display nothing.            Default: None
        space:  integer or float - number of equiv. space characters to add before wrapping.    Default: 1
        font:   string - font style. Available: "4x6","5x7","6x13"/"fontbig"/"big",             Default: "5x7"
                "9x18B"/"fontreallybig"/"reallybig","helvR12"/"fontplanesign"/"planesign"
        scrolldir:   string - scroll travel direction. Available: "Left", "Right", "Up", "Down" Default: "Left"
        scrollspeed: integer - scroll speed in pixels/second.                                   Default: 5
        holdtime:    integer - seconds to show (re)starting text before scrolling.              Default: 0
        forcescroll: boolean - if text will fit within display area without scrolling,          Default: False
                     should we force scrolling anyway?

    Functions:
        .draw() - draws text at the current scroll position to sign.canvas

    Use:
        object.text can be updated dynamically by user and scrolling will restart with new text

        DO NOT directly modify:
            object.holdtimer, object.stopflag, object.lasttext, object.lastdrawtime, object.offset
    """

    def __init__(self, sign, x, y, color, boxdim, text=None, space=1, font="5x7", scrolldir="left", scrollspeed=5, holdtime=0, forcescroll=False):

        self.sign = sign
        self.x = x
        self.y = y

        self.colortimer = time.perf_counter()
        self.coloroffset = 0
        self.color_mode_offset = 6
        self.tempcolor = random_rgb(rmin=10, gmin=10, bmin=10)

        self.text = text
        self.lasttext = None
        self.space = space
        self.fontname = font
        self.color = color
        self.scrolldir = scrolldir
        self.scrollspeed = scrollspeed
        self.forcescroll = forcescroll
        self.holdtime = holdtime
        self.holdtimer = 0
        if holdtime == 0:
            self.stopflag = False
        else:
            self.stopflag = True

        if self.fontname == "6x13" or self.fontname == "fontbig" or self.fontname == "big":
            self.fontname = "6x13"
            bdffont = self.sign.fontbig
            self.fontw = 6
        elif self.fontname == "9x18B" or self.fontname == "fontreallybig" or self.fontname == "reallybig":
            self.fontname = "9x18B"
            bdffont = self.sign.fontreallybig
            self.fontw = 9
        elif self.fontname == "helvR12" or self.fontname == "fontplanesign" or self.fontname == "planesign":
            self.fontname = "helvR12"
            bdffont = self.sign.fontplanesign
            self.fontw = 9
        elif self.fontname == "4x6":
            bdffont = self.sign.font46
            self.fontw = 4
        else:
            self.fontname = "5x7"
            bdffont = self.sign.font57
            self.fontw = 5

        self.font = ImageFont.load("./fonts/" + self.fontname + ".pil")

        self.cw = bdffont.CharacterWidth(0)
        self.ch = bdffont.height

        self.w, self.h = boxdim

        self.lastdrawtime = None
        self.offset = 0

        if text is not None:
            self.length = len(self.text)
        else:
            self.length = None

        self.image = Image.new("RGB", boxdim, (0, 0, 0))
        self.dr = ImageDraw.Draw(self.image)

    def set_text(self, dx, dy):
        # The .pil bitmap fonts only cover Latin-1 and PIL raises on anything else, so draw those characters as "?".
        text = self.text.encode("latin-1", "replace").decode("latin-1")

        if type(self.color) is tuple:
            self.dr.text((dx, dy), text, font=self.font, fill=self.color)
        else:
            if self.color == 0 or self.color == 5:
                self.dr.text((dx, dy), text, font=self.font, fill=(3, 194, 255))

            if self.color == 1:
                if self.colortimer + 0.1 < time.perf_counter():
                    self.colortimer = time.perf_counter()
                    self.tempcolor = random_rgb(rmin=10, gmin=10, bmin=10)
                self.dr.text((dx, dy), text, font=self.font, fill=self.tempcolor)

            if (self.color >= 2 and self.color <= 4) or self.color > 5:
                if self.color == 2:
                    colors = [(12, 169, 12), (206, 13, 13)]  # CHRISTMAS
                elif self.color == 3:
                    colors = [(173, 0, 30), (178, 178, 178), (37, 120, 178)]  # 4TH OF JULY
                elif self.color == 4:
                    colors = [(20, 20, 20), (247, 95, 28)]  # HALLOWEEN
                else:
                    colors = [(((self.color - self.color_mode_offset) >> 16) & 255, ((self.color - self.color_mode_offset) >> 8) & 255, (self.color - self.color_mode_offset) & 255)]

                if self.colortimer + 1.1 < time.perf_counter():
                    self.colortimer = time.perf_counter()
                    self.coloroffset = (self.coloroffset + 1) % len(colors)

                self.dr.text((dx, dy), text, font=self.font, fill=colors[(0 + self.coloroffset) % len(colors)])
                if len(colors) > 1:
                    for index, letter in enumerate(text):
                        if index % len(colors) == 1:
                            self.dr.text((dx + self.fontw * index, dy), letter, font=self.font, fill=colors[(1 + self.coloroffset) % len(colors)])
                        if len(colors) > 2 and index % len(colors) == 2:
                            self.dr.text((dx + self.fontw * index, dy), letter, font=self.font, fill=colors[(2 + self.coloroffset) % len(colors)])

    def draw(self):

        if self.text is None:
            return

        if self.text != self.lasttext:
            self.lasttext = self.text
            self.length = len(self.text)
            self.lastdrawtime = None
            self.offset = 0

        if self.text == "":
            return

        self.dr.rectangle([(0, 0), self.image.size], fill=(0, 0, 0))

        curtime = time.perf_counter()

        # Scroll Text
        if ((self.scrolldir == "left" or self.scrolldir == "right") and self.length * self.cw > self.w) or ((self.scrolldir == "up" or self.scrolldir == "down") and self.ch > self.h) or self.forcescroll:
            if self.lastdrawtime is not None:
                if self.holdtime == 0:
                    self.offset = self.offset + self.scrollspeed * (curtime - self.lastdrawtime)
                elif round(self.offset) == 0 and self.stopflag:
                    self.holdtimer = self.holdtimer + (curtime - self.lastdrawtime)
                elif self.holdtimer < self.holdtime or not self.stopflag:
                    tempoffset = self.offset + self.scrollspeed * (curtime - self.lastdrawtime)
                    if round(tempoffset) * round(self.offset) < 0:  # make sure we don't skip over 0 by going too fast
                        self.offset = 0
                        self.stopflag = True
                        self.holdtimer = 0
                    else:
                        self.offset = tempoffset

                    if not self.stopflag and round(self.offset) != 0:
                        self.stopflag = True

                if self.holdtimer >= self.holdtime:
                    self.stopflag = False
                    self.holdtimer = 0

            if self.scrolldir == "left" or self.scrolldir == "right":
                self.offset = self.offset % ((self.length + self.space) * self.cw)
                for o in range(-round((self.length + self.space) * self.cw), self.w + round((self.length + self.space) * self.cw) + 1, round((self.length + self.space) * self.cw)):
                    if self.scrolldir == "left":
                        r = -1
                    elif self.scrolldir == "right":
                        r = 1

                    self.set_text(round(r * self.offset + o), 0)
            else:
                self.offset = self.offset % ((1 + self.space) * self.ch)
                for o in range(-round((1 + self.space) * self.ch), self.h + round((1 + self.space) * self.ch) + 1, round((1 + self.space) * self.ch)):
                    if self.scrolldir == "up":
                        r = -1
                    elif self.scrolldir == "down":
                        r = 1

                    self.set_text(0, round(r * self.offset + o))

        else:  # Text will fit in box, don't need to scroll if we don't have to
            self.set_text(0, 0)

        self.sign.canvas.SetImage(self.image.convert("RGB"), self.x, self.y - self.h + 1)

        self.lastdrawtime = curtime


def fix_black(image):
    # brighten black
    rgb = np.array(image.convert("RGB"))
    mask = (rgb[:, :, 0] < 30) & (rgb[:, :, 1] < 30) & (rgb[:, :, 2] < 30)
    rgb[mask] = np.true_divide(rgb[mask], 2.0) + [15, 15, 15]
    image = Image.fromarray(rgb)

    return image


def colordista(c1, c2, bg):

    # Background must be RGB
    bgr = bg[0] / 255
    bgg = bg[1] / 255
    bgb = bg[2] / 255

    # C1 and C2 must be RGBA
    r1 = c1[0] / 255
    r2 = c2[0] / 255
    g1 = c1[1] / 255
    g2 = c2[1] / 255
    b1 = c1[2] / 255
    b2 = c2[2] / 255
    a1 = c1[3] / 255
    a2 = c2[3] / 255

    r1 = r1 * a1 + bgr * (1 - a1)
    r2 = r2 * a2 + bgr * (1 - a2)

    g1 = g1 * a1 + bgg * (1 - a1)
    g2 = g2 * a2 + bgg * (1 - a2)

    b1 = b1 * a1 + bgb * (1 - a1)
    b2 = b2 * a2 + bgb * (1 - a2)

    dr = r1 - r2
    dg = g1 - g2
    db = b1 - b2

    return np.sqrt(dr**2 + dg**2 + db**2) * 255


def flood(image, x, y, floodcolor, threshold):

    sizex, sizey = image.size

    if x >= sizex or y >= sizey or x < 0 or y < 0:
        return

    oldcolor = image.getpixel((x, y))

    done = []
    q = []
    q.append((x, y))
    while len(q) > 0:
        (x, y) = q.pop()

        image.putpixel((x, y), floodcolor)
        done.append((x, y))

        if x + 1 < sizex:
            rightcolor = image.getpixel((x + 1, y))
        else:
            rightcolor = None

        if y + 1 < sizey:
            downcolor = image.getpixel((x, y + 1))
        else:
            downcolor = None

        if x - 1 >= 0:
            leftcolor = image.getpixel((x - 1, y))
        else:
            leftcolor = None

        if y - 1 >= 0:
            upcolor = image.getpixel((x, y - 1))
        else:
            upcolor = None

        if rightcolor is not None and rightcolor != floodcolor and colordista(oldcolor, rightcolor, floodcolor) < threshold:
            q.append((x + 1, y))
        if downcolor is not None and downcolor != floodcolor and colordista(oldcolor, downcolor, floodcolor) < threshold:
            q.append((x, y + 1))
        if leftcolor is not None and leftcolor != floodcolor and colordista(oldcolor, leftcolor, floodcolor) < threshold:
            q.append((x - 1, y))
        if upcolor is not None and upcolor != floodcolor and colordista(oldcolor, upcolor, floodcolor) < threshold:
            q.append((x, y - 1))


def autocrop(image, bg):

    sizex, sizey = image.size

    flag = False
    for row in range(sizey):
        for col in range(sizex):
            if image.getpixel((col, row)) != bg:
                flag = True
            if flag:
                break
        if flag:
            break
    top = row

    flag = False
    for row in range(sizey - 1, top + 1, -1):
        for col in range(sizex):
            if image.getpixel((col, row)) != bg:
                flag = True
            if flag:
                break
        if flag:
            break
    bot = row

    flag = False
    for col in range(sizex):
        for row in range(top, bot + 1, 1):
            if image.getpixel((col, row)) != bg:
                flag = True
            if flag:
                break
        if flag:
            break

    left = col

    flag = False
    for col in range(sizex - 1, left + 1, -1):
        for row in range(top, bot + 1, 1):
            if image.getpixel((col, row)) != bg:
                flag = True
            if flag:
                break
        if flag:
            break

    right = col

    return image.crop((left, top, right + 1, bot + 1))


def getPixels(image, offset=0):
    width, height = image.size
    tl = image.getpixel((0 + offset, 0 + offset))
    tr = image.getpixel((width - 1 - offset, 0 + offset))
    bl = image.getpixel((0 + offset, height - 1 - offset))
    br = image.getpixel((width - 1 - offset, height - 1 - offset))
    return tl, tr, bl, br


def improcess(image, desired_size=20):

    white = (255, 255, 255, 255)
    black = (0, 0, 0, 255)

    width, height = image.size
    image = image.convert("RGBA")

    testimage = Image.new("RGBA", image.size, (255, 255, 255, 255))
    testimage.paste(image, (0, 0), image)
    testimage = testimage.convert("RGB")

    # Replace black parts of logo with dark grey if enough of the logo is black
    if np.count_nonzero(np.all(np.array(testimage) == (0, 0, 0), axis=-1)) / (width * height) > 0.05:
        rgba = np.array(image)
        mask = (rgba[:, :, 0] < 35) & (rgba[:, :, 1] < 35) & (rgba[:, :, 2] < 35) & (rgba[:, :, 3] > 200)
        rgba[mask] = [35, 35, 35, 255]
        image = Image.fromarray(rgba)

    floodcorners = False

    # Try and fix the background if it is transparent or white
    tl, tr, bl, br = getPixels(image)

    threshold = 50
    if max(tl[3], tr[3], bl[3], br[3]) <= threshold:
        # Corners are transparent

        # Try flooding with black to test
        transim = Image.new("RGBA", (image.width + 2, image.height + 2), (0, 0, 0, 0))
        transim.paste(image, (1, 1))
        blackflood = transim
        if tl[3] < threshold:
            flood(blackflood, 1, 1, black, 100)
            tl, tr, bl, br = getPixels(blackflood, 1)

        if tr[3] < threshold:
            flood(blackflood, width - 2, 1, black, 100)
            tl, tr, bl, br = getPixels(blackflood, 1)

        if bl[3] < threshold:
            flood(blackflood, 1, height - 2, black, 100)
            tl, tr, bl, br = getPixels(blackflood, 1)

        if br[3] < threshold:
            flood(blackflood, width - 2, height - 2, black, 100)

            blackflood = blackflood.crop((1, 1, width + 1, height + 1))

        if np.count_nonzero(np.array(blackflood)[:, :, 3] <= threshold) / (width * height) > 0.025:
            # After flooding the corners, we still have transparent regions which
            # likely should have a white background. Paste white behind the original image.
            whiteim = Image.new("RGBA", image.size, white)
            whiteim.paste(image, (0, 0), image)
            image = whiteim

            floodcorners = True

        else:
            # No large transparent holes, just paste black behind original image
            blackim = Image.new("RGBA", image.size, black)
            blackim.paste(image, (0, 0), image)
            image = blackim

    elif max(colordista(tl, white, white), colordista(tr, white, white), colordista(bl, white, white), colordista(br, white, white)) < threshold:
        # Corners are white
        floodcorners = True

    if floodcorners:
        tl, tr, bl, br = getPixels(image)

        if colordista(tl, white, white) < threshold:
            flood(image, 0, 0, black, 100)
            tl, tr, bl, br = getPixels(image)

        if colordista(tr, white, white) < threshold:
            flood(image, width - 1, 0, black, 100)
            tl, tr, bl, br = getPixels(image)

        if colordista(bl, white, white) < threshold:
            flood(image, 0, height - 1, black, 100)
            tl, tr, bl, br = getPixels(image)

        if colordista(br, white, white) < threshold:
            flood(image, width - 1, height - 1, black, 100)

    # Paste black behind as final "normalization"
    new_image = Image.new("RGBA", image.size, black)
    new_image.paste(image, (0, 0), image)

    image = new_image.convert("RGBA")

    # Crop out black background regions
    image = autocrop(image, black)

    width, height = image.size

    # Rescale final cropped image to desired_size max, preserving logo aspect ratio
    if width > height:
        image = image.resize((desired_size, int(desired_size * height / width)), Image.BICUBIC)
    elif height > width:
        image = image.resize((int(desired_size * width / height), desired_size), Image.BICUBIC)
    else:
        image = image.resize((desired_size, desired_size), Image.BICUBIC)

    # Tone-down brightness
    bg = (0, 0, 0, 30)
    new_image = Image.new("RGBA", image.size, bg)
    image.paste(new_image, (0, 0), new_image)

    return image.convert("RGB")


def download_image(service, url, **kwargs):
    """Fetch and decode an image, or None when the server returns an error status or something that is not an image.

    Connection failures propagate, as they do from network.get.
    """
    kwargs.setdefault("timeout", 5)
    response = network.get(service, url, **kwargs)
    if response.status_code != requests.codes.ok:
        logging.debug(f"{service}: {url} returned status {response.status_code}")
        return None
    if not response.content:
        logging.debug(f"{service}: {url} returned empty content")
        return None
    try:
        image = Image.open(io.BytesIO(response.content))
        image.load()
        return image
    except (OSError, ValueError, Image.DecompressionBombError) as e:
        logging.debug(f"{service}: {url} is not a usable image: {e}")
        return None


FAVICON_LINK_RELS = {"icon", "shortcut icon", "apple-touch-icon", "apple-touch-icon-precomposed"}
FAVICON_META_NAMES = {"msapplication-tileimage", "og:image"}
FAVICON_SIZE = re.compile(r"(\d{2,4})\s*[x\u00d7]\s*(\d{2,4})", re.IGNORECASE)
Favicon = namedtuple("Favicon", ["url", "width", "height", "format"])


def find_favicons(website, headers):
    """Icons a site's homepage declares in its link and meta tags, plus its /favicon.ico, largest first.

    Sizes come from a tag's sizes attribute (its largest entry) or a size in the file name, and are 0 when unknown.
    """
    response = network.get("website favicons", website, headers=headers, timeout=10)
    response.raise_for_status()
    # Not checked first: a missing one fails to download and the next icon is tried.
    icons = {Favicon(urljoin(response.url, "/favicon.ico"), 0, 0, "ico")}
    for tag in BeautifulSoup(response.text, "html.parser").find_all(["link", "meta"]):
        if tag.name == "link":
            rels = [rel.lower() for rel in tag.get_attribute_list("rel") if rel]
            if " ".join(rels) not in FAVICON_LINK_RELS and not FAVICON_LINK_RELS.intersection(rels):
                continue
            href = tag.get("href")
        else:
            if (tag.get("name") or tag.get("property") or "").lower() not in FAVICON_META_NAMES:
                continue
            href = tag.get("content")
        href = (href or "").strip()
        if not href or href.startswith("data:"):
            continue
        url = urljoin(response.url, href)
        sizes = [(int(w), int(h)) for w, h in FAVICON_SIZE.findall(tag.get("sizes") or "")] or [(int(w), int(h)) for w, h in FAVICON_SIZE.findall(href)][:1]
        width, height = max(sizes, default=(0, 0))
        icons.add(Favicon(url, width, height, os.path.splitext(urlparse(url).path)[1][1:].lower()))
    return sorted(icons, key=lambda icon: (-(icon.width + icon.height), icon.url))


def getFavicon(website, headers=None):
    network.require_online("website favicons")

    if headers is None:
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:131.0) Gecko/20100101 Firefox/131.0", "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,image/png,*/*;q=0.8", "Accept-Language": "en-US,en;q=0.5", "Connection": "keep-alive"}
    else:
        headers = {key: value for key, value in headers.items() if key.lower() != "host"}
    try:
        logging.debug(f"getFavicon: fetching icons for {website}")
        icons = find_favicons(website, headers)
        logging.debug(f"getFavicon: found {len(icons)} icons for {website}")
    except Exception as e:
        logging.warning(f"getFavicon: failed for {website}: {e}")
        logging.debug(traceback.format_exc())
        icons = []

    def compare(item1, item2):

        f = "favico"
        i = "icon"
        name1 = item1.url.split("/")[-1].split(".")[0]
        name2 = item2.url.split("/")[-1].split(".")[0]
        # Prioritize files starting with "favico"
        if name1.startswith((f, i)) and not name2.startswith((f, i)):
            return -1
        elif not name1.startswith((f, i)) and name2.startswith((f, i)):
            return 1
        else:
            # Deprioritize the guessed /favicon.ico (sometimes a janky placeholder image)
            domain = urlparse(website).netloc
            default = domain + "/favicon.ico"
            url1 = item1.url
            url2 = item2.url
            if url1.endswith(default) and not url2.endswith(default):
                return 1
            elif not url1.endswith(default) and url2.endswith(default):
                return -1
            else:
                # Prioritize files containing "favico" or "icon"
                if (f in name1 or i in name1) and not (f in name2 or i in name2):
                    return -1
                elif not (f in name1 or i in name1) and (f in name2 or i in name2):
                    return 1
                else:
                    # Prioritize ".ico" files
                    format1 = item1.url.split("/")[-1].split(".")
                    format2 = item2.url.split("/")[-1].split(".")
                    isIco1 = item1.format == "ico" or (len(format1) > 1 and format1[1].startswith("ico"))
                    isIco2 = item2.format == "ico" or (len(format2) > 1 and format2[1].startswith("ico"))
                    if isIco1 and not isIco2:
                        return -1
                    elif not isIco1 and isIco2:
                        return 1
                    else:
                        # All else being equal, use size to sort
                        size1 = item1.width * item1.height
                        size2 = item2.width * item2.height
                        large = 150 * 150 + 1

                        # Suppress images that are too large (usually random non-icon pics)
                        if size1 >= large and size2 < large:
                            # Prefer small over too large
                            return 1
                        elif size1 < large and size2 >= large:
                            # Prefer small over too large
                            return -1

                        # Prefer square images:
                        if item1.width > 0 and item1.height > 0 and item2.width > 0 and item2.height > 0:
                            if item1.width > item1.height:
                                ar1 = item1.height / item1.width
                            else:
                                ar1 = item1.width / item1.height

                            if item2.width > item2.height:
                                ar2 = item2.height / item2.width
                            else:
                                ar2 = item2.width / item2.height

                            if ar1 > ar2:
                                # Item 1 is more square
                                return -1
                            elif ar2 > ar1:
                                # Item 2 is more square
                                return 1

                        if size1 >= large and size2 >= large:
                            # Both are too large, prefer smaller
                            return size1 - size2
                        else:
                            # Both are small, prefer larger
                            return size2 - size1

    icons_sorted = sorted(icons, key=cmp_to_key(compare))
    image = None

    for icon in icons_sorted:
        try:
            logging.debug(f"getFavicon: downloading icon {icon.url} ({icon.width}x{icon.height}, {icon.format})")
            image = download_image("website favicons", icon.url, headers=headers)
        except Exception as e:
            logging.warning(f"getFavicon: failed to download icon {icon.url}: {e}")
            logging.debug(traceback.format_exc())
            continue
        if image is None:
            continue
        if image.width > 500 or image.height > 500 or image.width <= 10 or image.height <= 10:
            # Actual image size is too big or too small
            logging.debug(f"getFavicon: icon {icon.url} size {image.width}x{image.height} out of range, skipping")
            image = None
            continue
        logging.debug(f"getFavicon: successfully loaded icon {icon.url} ({image.width}x{image.height})")
        break

    if image is None:
        # Fallback to getting favicon from google
        google_url = f"https://www.google.com/s2/favicons?domain={urlparse(website).netloc}"
        logging.debug(f"getFavicon: trying Google fallback for {website}: {google_url}")
        try:
            image = download_image("website favicons", google_url)
            if image is not None:
                logging.debug(f"getFavicon: Google fallback succeeded for {website} ({image.width}x{image.height})")
        except Exception as e:
            logging.warning(f"getFavicon: Google fallback failed for {website}: {e}")
            logging.debug(traceback.format_exc())

    if image:
        image = improcess(image)
        return image
    else:
        logging.debug(f"getFavicon: no usable favicon found for {website}")
        return None


def fix_chars(name):
    name = name.replace("–", "-")
    for ch in ["\u0100", "\u0102", "\u0104"]:
        name = name.replace(ch, "A")
    for ch in ["\u0101", "\u0103", "\u0105"]:
        name = name.replace(ch, "a")
    for ch in ["\u0106", "\u0108", "\u010a", "\u010c"]:
        name = name.replace(ch, "C")
    for ch in ["\u0107", "\u0109", "\u010b", "\u010d"]:
        name = name.replace(ch, "c")
    for ch in ["\u010e", "\u0110"]:
        name = name.replace(ch, "D")
    for ch in ["\u010f", "\u0111"]:
        name = name.replace(ch, "d")
    for ch in ["\u0112", "\u0114", "\u0116", "\u0118", "\u011a"]:
        name = name.replace(ch, "E")
    for ch in ["\u0113", "\u0115", "\u0117", "\u0119", "\u011b"]:
        name = name.replace(ch, "e")
    for ch in ["\u011c", "\u011e", "\u0120", "\u0122"]:
        name = name.replace(ch, "G")
    for ch in ["\u011d", "\u011f", "\u0121", "\u0123"]:
        name = name.replace(ch, "g")
    for ch in ["\u0124", "\u0126"]:
        name = name.replace(ch, "H")
    for ch in ["\u0125", "\u0127"]:
        name = name.replace(ch, "h")
    for ch in ["\u0128", "\u012a", "\u012c", "\u012e", "\u0130", "\u0132"]:
        name = name.replace(ch, "I")
    for ch in ["\u0129", "\u012b", "\u012d", "\u012f", "\u0131", "\u0133"]:
        name = name.replace(ch, "i")
    for ch in ["\u0134"]:
        name = name.replace(ch, "J")
    for ch in ["\u0135"]:
        name = name.replace(ch, "j")
    for ch in ["\u0136"]:
        name = name.replace(ch, "K")
    for ch in ["\u0137", "\u0138"]:
        name = name.replace(ch, "k")
    for ch in ["\u0139", "\u013b", "\u013d", "\u013f", "\u0141"]:
        name = name.replace(ch, "L")
    for ch in ["\u0140", "\u013c", "\u013e", "\u0140", "\u0142"]:
        name = name.replace(ch, "l")
    for ch in ["\u0143", "\u0145", "\u0147", "\u014a"]:
        name = name.replace(ch, "N")
    for ch in ["\u0144", "\u0146", "\u0148", "\u0149", "\u014b"]:
        name = name.replace(ch, "n")
    for ch in ["\u014c", "\u014e", "\u0150", "\u0152"]:
        name = name.replace(ch, "O")
    for ch in ["\u014d", "\u014f", "\u0151", "\u0153"]:
        name = name.replace(ch, "o")
    for ch in ["\u0154", "\u0156", "\u0158"]:
        name = name.replace(ch, "R")
    for ch in ["\u0155", "\u0157", "\u0159"]:
        name = name.replace(ch, "r")
    for ch in ["\u015a", "\u015c", "\u015e", "\u0160"]:
        name = name.replace(ch, "S")
    for ch in ["\u015b", "\u015d", "\u015f", "\u0161", "\u017f"]:
        name = name.replace(ch, "s")
    for ch in ["\u0162", "\u0164", "\u0166"]:
        name = name.replace(ch, "T")
    for ch in ["\u0163", "\u0165", "\u0167"]:
        name = name.replace(ch, "t")
    for ch in ["\u0168", "\u016a", "\u016c", "\u016e", "\u0170", "\u0172"]:
        name = name.replace(ch, "U")
    for ch in ["\u0169", "\u016b", "\u016d", "\u016f", "\u0171", "\u0173"]:
        name = name.replace(ch, "U")
    for ch in ["\u0174"]:
        name = name.replace(ch, "W")
    for ch in ["\u0175"]:
        name = name.replace(ch, "w")
    for ch in ["\u0176", "\u0178"]:
        name = name.replace(ch, "Y")
    for ch in ["\u0177"]:
        name = name.replace(ch, "y")
    for ch in ["\u0179", "\u017b", "\u017d"]:
        name = name.replace(ch, "Z")
    for ch in ["\u017a", "\u017c", "\u017e"]:
        name = name.replace(ch, "z")

    return name


def random_rgb(rmin=0, rmax=255, gmin=0, gmax=255, bmin=0, bmax=255):
    rmin %= 256
    rmax %= 256
    gmin %= 256
    gmax %= 256
    bmin %= 256
    bmax %= 256
    rmin = min(rmin, rmax)
    gmin = min(gmin, gmax)
    bmin = min(bmin, bmax)
    r = random.randrange(rmin, rmax + 1)
    g = random.randrange(gmin, gmax + 1)
    b = random.randrange(bmin, bmax + 1)
    return r, g, b


def hsv_2_rgb(h, s, v):
    if s == 0.0:
        v *= 255
        v = int(v)
        return (v, v, v)
    i = int(h * 6.0)
    f = (h * 6.0) - i
    p, q, t = int(255 * (v * (1.0 - s))), int(255 * (v * (1.0 - s * f))), int(255 * (v * (1.0 - s * (1.0 - f))))
    v *= 255
    v = int(v)
    i %= 6
    if i == 0:
        return (v, t, p)
    if i == 1:
        return (q, v, p)
    if i == 2:
        return (p, v, t)
    if i == 3:
        return (p, q, v)
    if i == 4:
        return (t, p, v)
    if i == 5:
        return (v, p, q)


def rgb_2_hsv(r, g, b):
    r, g, b = r / 255.0, g / 255.0, b / 255.0
    mx = max(r, g, b)
    mn = min(r, g, b)
    df = mx - mn
    if mx == mn:
        h = 0
    elif mx == r:
        h = (60 * ((g - b) / df) + 360) % 360
    elif mx == g:
        h = (60 * ((b - r) / df) + 120) % 360
    elif mx == b:
        h = (60 * ((r - g) / df) + 240) % 360
    if mx == 0:
        s = 0
    else:
        s = (df / mx) * 100
    v = mx * 100
    return h, s, v


def next_color_rainbow_linear(angle, dangle=1, bright=255):
    bright %= 256
    angle += dangle
    angle %= 360

    if angle <= 120:
        r = round(bright * (120 - angle) / 120)
        g = round(bright * angle / 120)
        b = 0
    elif angle <= 240:
        r = 0
        g = round(bright * (240 - angle) / 120)
        b = round(bright * (angle - 120) / 120)
    else:
        r = round(bright * (angle - 240) / 120)
        g = 0
        b = round(bright * (360 - angle) / 120)

    return angle, r, g, b


def next_color_rainbow_sine(angle, dangle=1, bright=255):
    bright %= 256
    angle += dangle
    angle %= 360

    if angle <= 120:
        r = round(bright * (cos(angle * DEG_2_RAD * 3 / 2) + 1) / 2)
        g = round(bright * (1 - cos(angle * DEG_2_RAD * 3 / 2)) / 2)
        b = 0
    elif angle <= 240:
        r = 0
        g = round(bright * (1 - cos(angle * DEG_2_RAD * 3 / 2)) / 2)
        b = round(bright * (cos(angle * DEG_2_RAD * 3 / 2) + 1) / 2)
    else:
        r = round(bright * (1 - cos(angle * DEG_2_RAD * 3 / 2)) / 2)
        g = 0
        b = round(bright * (cos(angle * DEG_2_RAD * 3 / 2) + 1) / 2)

    return angle, r, g, b


def next_color_random_walk_const_sum(r, g, b, step=1, rmin=0, rmax=255, gmin=0, gmax=255, bmin=0, bmax=255):

    rmin %= 256
    rmax %= 256
    gmin %= 256
    gmax %= 256
    bmin %= 256
    bmax %= 256

    step %= 100

    rmin = min(rmin, rmax)
    gmin = min(gmin, gmax)
    bmin = min(bmin, bmax)

    dr = 256
    dg = 256
    db = 256

    while (r + dr) > rmax or (r + dr) < rmin or (g + dg) > gmax or (g + dg) < gmin or (b + db) > bmax or (b + db) < bmin:
        i = random.randrange(0, 3)
        j = (random.randrange(0, 2) * 2 - 1) * step

        if i == 0:
            dr = j
            dg = -j
            db = 0
        elif i == 1:
            dr = j
            dg = 0
            db = -j
        else:
            dr = 0
            dg = j
            db = -j

    r += dr
    g += dg
    b += db

    return r, g, b


def next_color_random_walk_uniform_step(r, g, b, step=1, rmin=0, rmax=255, gmin=0, gmax=255, bmin=0, bmax=255):

    rmin %= 256
    rmax %= 256
    gmin %= 256
    gmax %= 256
    bmin %= 256
    bmax %= 256

    step %= 100

    rmin = min(rmin, rmax)
    gmin = min(gmin, gmax)
    bmin = min(bmin, bmax)

    dr = 256
    dg = 256
    db = 256

    while (r + dr) > rmax or (r + dr) < rmin or (g + dg) > gmax or (g + dg) < gmin or (b + db) > bmax or (b + db) < bmin:
        theta = math.acos(2 * random.random() - 1)
        phi = 2 * pi * random.random()

        dr = round(step * cos(phi) * sin(theta))
        dg = round(step * sin(phi) * sin(theta))
        db = round(step * cos(theta))

    r += dr
    g += dg
    b += db

    return r, g, b


def next_color_random_walk_nonuniform_step(r, g, b, step=1, rmin=0, rmax=255, gmin=0, gmax=255, bmin=0, bmax=255):

    rmin %= 256
    rmax %= 256
    gmin %= 256
    gmax %= 256
    bmin %= 256
    bmax %= 256

    step %= 100

    rmin = min(rmin, rmax)
    gmin = min(gmin, gmax)
    bmin = min(bmin, bmax)

    dr = 256
    dg = 256
    db = 256

    while r + dr > rmax or r + dr < rmin:
        dr = random.randrange(-step, step + 1)
    while g + dg > gmax or g + dg < gmin:
        dg = random.randrange(-step, step + 1)
    while b + db > bmax or b + db < bmin:
        db = random.randrange(-step, step + 1)

    r += dr
    g += dg
    b += db

    return r, g, b


def get_distance(coord1, coord2):
    R = 3958.8  # Earth radius in miles
    lat1, lon1 = coord1
    lat2, lon2 = coord2

    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)

    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2

    return 2 * R * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def direction_lookup(destination, origin=None):

    if origin is None and (type(destination) is float or type(destination) is np.float64 or type(destination) is int):
        degrees = destination

    else:
        destination_y, destination_x = destination
        origin_y, origin_x = origin

        deltaX = destination_x - origin_x

        deltaY = destination_y - origin_y

        degrees = math.atan2(deltaX, deltaY) / math.pi * 180

    degrees = degrees % 360

    compass_brackets = ["N", "NE", "E", "SE", "S", "SW", "W", "NW", "N"]

    compass_lookup = round(degrees / 45)

    return compass_brackets[compass_lookup]


def convert_unix_to_local_time(unix_timestamp):
    utc_time = datetime.fromtimestamp(unix_timestamp, tz=UTC)
    local_time = utc_time.astimezone(shared_config.local_timezone)
    return local_time


def convert_c_to_f(celcius):
    return (celcius * 1.8) + 32


def interpolate(num1, num2):
    if num1 == 0:
        num1 = num2

    if num2 > num1:
        thing = float(num2 - num1) / NUM_STEPS
        interpolated = [num1]
        for _ in range(NUM_STEPS):
            interpolated.append(interpolated[-1] + thing)
    else:
        thing = float(num1 - num2) / NUM_STEPS
        interpolated = [num1]
        for _ in range(NUM_STEPS):
            interpolated.append(interpolated[-1] - thing)

    return interpolated[1:]


def first(iter, pred):
    for element in iter:
        if pred(element):
            return element


def get_centered_text_x_offset_value(font_width, text):
    text_pixel_length = len(text) * font_width
    return 64 - (text_pixel_length / 2)


def check_matrix(x, y, matrix):
    if x == -1:
        x = 127

    if x == 128:
        x = 0

    if y == -1:
        y = 31

    if y == 32:
        y = 0

    return matrix[x][y]


def set_matrix(x, y, matrix, val):
    if x == -1:
        x = 127

    if x == 128:
        x = 0

    if y == -1:
        y = 31

    if y == 32:
        y = 0

    matrix[x][y] = val


@planesign_mode_handler(DisplayMode.TIME_ONLY)
def only_show_time(sign):
    while shared_config.shared_mode.value == DisplayMode.TIME_ONLY.value:
        show_time(sign)
        breakout = sign.wait_loop(1)
        if breakout:
            return


def weather_is_fresh():
    """True while the shared OpenWeather payload is younger than one poll interval (weather.WEATHER_STALE_SECONDS)."""
    return time.time() < shared_config.data_dict.get("weather_fresh_until", 0)


def fresh_weather():
    """The shared OpenWeather payload, or None when it is missing, stale or the service is unreachable."""
    if shared_config.data_dict.get("weather_status") == "offline" or not weather_is_fresh():
        return None
    return shared_config.data_dict.get("weather")


def weather_refresh_pending():
    """True when the payload went stale while no weather mode was showing, and the worker has not tried to refresh it yet."""
    return shared_config.data_dict.get("weather_status") == "ready" and shared_config.data_dict.get("weather") is not None and not weather_is_fresh()


def show_time(sign):
    if shared_config.CONF["MILITARY_TIME"].lower() == "true":
        print_time = convert_unix_to_local_time(psclock.time()).strftime("%H:%M")
    else:
        print_time = convert_unix_to_local_time(psclock.time()).strftime("%-I:%M%p")

    xloc = 86
    weather = fresh_weather()
    # Unreachable, missing or stale weather all show "--": the clock has no way to mark an old reading.
    current = weather.get("current") if weather else None
    if current and "temp" in current:
        tempval = round(current["temp"])
        if tempval < 0 or tempval > 99:
            xloc = 77
        temp = str(tempval)
    else:
        temp = "--"

    sign.canvas.Clear()

    tempstr = temp + "°F"

    graphics.DrawText(sign.canvas, sign.fontreallybig, 7, 21, graphics.Color(0, 150, 0), print_time)
    graphics.DrawText(sign.canvas, sign.fontreallybig, xloc, 21, graphics.Color(20, 20, 240), tempstr)

    sign.canvas = sign.matrix.SwapOnVSync(sign.canvas)


OFFLINE_RETRY_SECONDS = 30


def draw_status(sign, title, message, color=(230, 140, 30)):
    """Draw a mode title above a short status word (at most 14 characters), e.g. OFFLINE or LOADING."""
    sign.canvas.Clear()
    title = title.upper()[:25]
    message = message.upper()[:14]
    graphics.DrawText(sign.canvas, sign.font57, int(get_centered_text_x_offset_value(5, title)), 11, graphics.Color(110, 110, 150), title)
    graphics.DrawText(sign.canvas, sign.fontreallybig, int(get_centered_text_x_offset_value(9, message)), 27, graphics.Color(*color), message)


def show_status(sign, title, message, seconds, color=(230, 140, 30)):
    draw_status(sign, title, message, color)
    sign.canvas = sign.matrix.SwapOnVSync(sign.canvas)
    return sign.wait_loop(seconds)


def draw_offline(sign, title):
    """Draw the screen for a mode whose internet service is unreachable, either disabled by offline mode or down."""
    draw_status(sign, title, "OFFLINE")


def show_offline(sign, title, seconds=OFFLINE_RETRY_SECONDS):
    return show_status(sign, title, "OFFLINE", seconds)


def weather_icon_decode(code, status, isNight=False):
    if code == 200:
        # thunderstorm with light rain
        icon = "thunderrain"
    elif code == 201:
        # thunderstorm with rain
        icon = "thunderrain"
    elif code == 202:
        # thunderstorm with heavy rain
        icon = "thunderrainheavy"
    elif code == 210:
        # light thunderstorm
        icon = "thunder"
    elif code == 211:
        # thunderstorm
        icon = "thunder"
    elif code == 212:
        # heavy thunderstorm
        icon = "thunderheavy"
    elif code == 221:
        # ragged thunderstorm
        icon = "thunder"
    elif code == 230:
        # thunderstorm with light drizzle
        icon = "thunderrain"
    elif code == 231:
        # thunderstorm with drizzle
        icon = "thunderrain"
    elif code == 232:
        # thunderstorm with heavy drizzle
        icon = "thunderrainheavy"
    elif code < 300:
        # generic fallback for "thunderstorm"
        icon = "thunder"
    elif code == 300:
        # light intensity drizzle
        icon = "rainlight"
    elif code == 301:
        # drizzle
        icon = "rainlight"
    elif code == 302:
        # heavy intensity drizzle
        icon = "rain"
    elif code == 310:
        # light intensity drizzle rain
        icon = "rainlight"
    elif code == 311:
        # drizzle rain
        icon = "rainlight"
    elif code == 312:
        # heavy intensity drizzle rain
        icon = "rain"
    elif code == 313:
        # shower rain and drizzle
        icon = "rain"
    elif code == 314:
        # heavy shower rain and drizzle
        icon = "rainheavy"
    elif code == 321:
        # shower drizzle
        icon = "rainlight"
    elif code < 500:
        # generic fallback for "drizzle"
        icon = "rainlight"
    elif code == 500:
        # light rain
        icon = "rainlight"
    elif code == 501:
        # moderate rain
        icon = "rain"
    elif code == 502:
        # heavy intensity rain
        icon = "rainheavy"
    elif code == 503:
        # very heavy rain
        icon = "rainheavy"
    elif code == 504:
        # extreme rain
        icon = "rainheavy"
    elif code == 511:
        # freezing rain
        icon = "snow"
        status = "FrzRain"
    elif code == 520:
        # light intensity shower rain
        icon = "rainlight"
    elif code == 521:
        # shower rain
        icon = "rain"
    elif code == 522:
        # heavy intensity shower rain
        icon = "rainheavy"
    elif code == 531:
        # ragged shower rain
        icon = "rainlight"
    elif code < 600:
        # generic fallback for "rain"
        icon = "rain"
    elif code == 600:
        # light snow
        icon = "snow"
    elif code == 601:
        # snow
        icon = "snow"
    elif code == 602:
        # heavy snow
        icon = "snow"
    elif code == 611:
        # sleet
        icon = "snow"
        status = "Sleet"
    elif code == 612:
        # light shower sleet
        icon = "snow"
        status = "Sleet"
    elif code == 613:
        # shower sleet
        icon = "snow"
        status = "Sleet"
    elif code == 615:
        # light rain and snow
        icon = "snow"
        status = "RainSno"
    elif code == 616:
        # rain and snow
        icon = "snow"
        status = "RainSno"
    elif code == 620:
        # light shower snow
        icon = "snow"
        status = "RainSno"
    elif code == 621:
        # shower snow
        icon = "snow"
        status = "RainSno"
    elif code == 622:
        # heavy shower snow
        icon = "snow"
        status = "RainSno"
    elif code < 700:
        # generic fallback for "snow"
        icon = "snow"
    elif code == 701:
        # mist
        icon = "haze"
    elif code == 711:
        # smoke
        icon = "haze"
    elif code == 721:
        # haze
        icon = "haze"
    elif code == 731:
        # sand/dust whirls
        icon = "haze"
    elif code == 741:
        # fog
        icon = "haze"
    elif code == 751:
        # sand
        icon = "haze"
    elif code == 761:
        # dust
        icon = "haze"
    elif code == 762:
        # volcanic ash
        icon = "haze"
    elif code == 771:
        # squalls
        icon = "tornado"
    elif code == 781:
        # tornado
        icon = "tornado"
    elif code < 800:
        # generic fallback for "haze"
        icon = "haze"
    elif code == 800:
        # clear sky
        icon = "clear"
    elif code == 801:
        # few clouds: 11-25%
        icon = "cloudpart"
    elif code == 802:
        # scattered clouds: 25-50%
        icon = "cloud"
    elif code == 803:
        # broken clouds: 51-84%
        icon = "cloudheavy"
    elif code == 804:
        # overcast clouds: 85-100%
        icon = "cloudheavy"
        status = "Overcst"
    else:
        # generic fallback for "clouds"
        icon = "cloud"

    if isNight and icon in ["clear", "cloudpart", "rainlight"]:
        icon += "_night"

    return icon, status


def get_mac_id(interface="wlan0"):
    try:
        mac_path = f"/sys/class/net/{interface}/address"
        if not os.path.exists(mac_path):
            return "UNKNOWN"

        with open(mac_path, "r", encoding="utf-8") as f:
            mac_address = f.read().strip()
        return mac_address.replace(":", "").upper()[-4:]
    except Exception:
        return "UNKNOWN"


# Degrees of hue advanced for each pixel painted with the free sketch rainbow pen.
# Must stay in sync with FREE_SKETCH_RAINBOW_STEP in web/index.js.
FREE_SKETCH_RAINBOW_STEP = 9
# Each adjacent pair shares a full-intensity channel so colors stay vivid on LEDs.
# Must stay in sync with FREE_SKETCH_RAINBOW_STOPS in web/index.js.
FREE_SKETCH_RAINBOW_STOPS = ((0, 255, 0, 0), (30, 255, 72, 0), (60, 255, 160, 0), (90, 255, 220, 0), (120, 255, 255, 0), (150, 180, 255, 0), (180, 0, 255, 0), (220, 0, 255, 255), (255, 0, 96, 255), (280, 0, 0, 255), (315, 160, 0, 255), (340, 255, 0, 255), (360, 255, 0, 0))


def rainbow_pen_color(angle):
    """Return an LED-optimized (r, g, b) rainbow color for an angle in degrees."""
    angle %= 360
    for start, end in pairwise(FREE_SKETCH_RAINBOW_STOPS):
        if angle <= end[0]:
            mix = (angle - start[0]) / (end[0] - start[0])
            return tuple(round(start[channel] + (end[channel] - start[channel]) * mix) for channel in range(1, 4))
    return 255, 0, 0


def get_version():
    try:
        with open("version.txt", "r") as f:
            return f.read().strip()
    except Exception:
        return "unknown"


def bresenham_line(x0, y0, x1, y1):
    """Yield (x, y) for each point on the line from (x0,y0) to (x1,y1)."""
    dx = abs(x1 - x0)
    dy = -abs(y1 - y0)
    sx = 1 if x0 < x1 else -1
    sy = 1 if y0 < y1 else -1
    err = dx + dy
    while True:
        yield (x0, y0)
        if x0 == x1 and y0 == y1:
            break
        e2 = 2 * err
        if e2 >= dy:
            err += dy
            x0 += sx
        if e2 <= dx:
            err += dx
            y0 += sy


def paint_brush(pixel_buffer, cx, cy, brush_size, color, brush_shape="square"):
    """Paint a brush stamp centered at (cx, cy) into pixel_buffer (no lock)."""
    pixels = get_brush_shape_pixels(cx, cy, brush_size, brush_shape)
    for px, py in pixels:
        if 0 <= px < 128 and 0 <= py < 32:
            index = (py * 128 + px) * 3
            pixel_buffer[index : index + 3] = color


def get_brush_shape_pixels(cx, cy, size, shape):
    """Get the list of (x, y) pixels for a brush stamp centered at (cx, cy)."""
    pixels = []
    half = size // 2

    if shape == "square":
        for dy in range(-half, size - half):
            for dx in range(-half, size - half):
                pixels.append((cx + dx, cy + dy))
    elif shape == "plus":
        # Vertical and horizontal lines
        for d in range(-half, size - half):
            pixels.append((cx, cy + d))  # vertical
            pixels.append((cx + d, cy))  # horizontal
    elif shape == "x":
        # Diagonal lines
        for d in range(-half, size - half):
            pixels.append((cx + d, cy + d))  # diagonal \
            pixels.append((cx + d, cy - d))  # diagonal /
    elif shape == "circle":
        # Circle approximation using distance formula
        radius_squared = (size / 2.0) * (size / 2.0)
        for dy in range(-half, size - half):
            for dx in range(-half, size - half):
                dist_squared = dx * dx + dy * dy
                if dist_squared <= radius_squared:
                    pixels.append((cx + dx, cy + dy))

    # Remove duplicates
    return list(set(pixels))


def stamp_sprite_on_buffer(pixel_buffer, sprite, cx, cy):
    """Composite an RGBA PIL sprite centered at (cx, cy) onto pixel_buffer (no lock).

    Only writes pixels where the sprite alpha is > 0.
    """
    w, h = sprite.size
    ox = cx - w // 2
    oy = cy - h // 2
    rgba = np.array(sprite)
    for sy in range(h):
        py = oy + sy
        if not 0 <= py < 32:
            continue
        for sx in range(w):
            px = ox + sx
            if not 0 <= px < 128:
                continue
            if rgba[sy, sx, 3] == 0:
                continue
            index = (py * 128 + px) * 3
            pixel_buffer[index] = rgba[sy, sx, 0]
            pixel_buffer[index + 1] = rgba[sy, sx, 1]
            pixel_buffer[index + 2] = rgba[sy, sx, 2]


def validate_sketch_filename(filename):
    if not filename or not re.match(r"^[a-zA-Z0-9_\-]+\.png$", filename):
        return False
    return not (".." in filename or "/" in filename or "\\" in filename)


@planesign_mode_handler(DisplayMode.SIGN_OFF)
def clear_matrix(sign):
    sign.canvas.Clear()
    sign.canvas = sign.matrix.SwapOnVSync(sign.canvas)
    sign.wait_loop(-1)
