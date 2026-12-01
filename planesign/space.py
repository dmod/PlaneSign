"""Space mode: a camera tour of the solar system, built as a brass orrery floating in deep space.

Each cycle opens on the whole orrery with the planets where they really are today, cranks the mechanism a
year ahead and back, then flies from the Sun out to Neptune. At each stop the camera holds a close-up while
cards show live facts (distance, speed, where to find it in tonight's sky, how old its light is) and one
evergreen fact about the world itself.

The tour is a pure function of its own clock (Tour.at), so any moment can be rendered offline; the web UI
can send the camera to any stop through shared_config.shared_space_stop.
"""

import logging
import math
import os
import time
from dataclasses import dataclass, replace
from datetime import UTC, timedelta
from functools import cache

import datasources
import network
import numpy as np
import psclock
import shared_config
import space_bodies as sb
import utilities
from modes import DisplayMode, planesign_mode_handler
from PIL import Image, ImageDraw, ImageFont
from requests import RequestException
from rgbmatrix import graphics
from skyfield import almanac
from skyfield.api import load_constellation_map, load_constellation_names, wgs84
from skyfield.errors import EphemerisRangeError
from skyfield.framelib import ecliptic_J2000_frame, itrs
from space_scene import CENTER_X, HEIGHT, WIDTH, Camera, SceneState, normalize, render, smoothstep

STOPS = ("sun", "mercury", "venus", "earth", "mars", "jupiter", "saturn", "uranus", "neptune")
ORRERY = "orrery"
ITINERARY = (ORRERY, *STOPS)

FRAME_SECONDS = 0.05
CARD_SECONDS = 3.8
CARDS_START = 0.7  # into a close-up, after the title has settled
OVERVIEW_SECONDS = 24.0
# The overview cranks the orrery a year ahead between these times, then back to today
CRANK_FORWARD, CRANK_BACK, CRANK_DONE = (4.0, 14.5), 14.5, 19.5
CRANK_DAYS = 365.25

PORTRAIT_FOCAL = 210.0  # a long lens: close-ups keep their shape and the camera stays clear of the Sun
PLANET_COLUMN = {"left": 19.5, "right": 107.5}
SUN_COLUMN = 12.5  # further out than the planets, so the corona has room before the text
TEXT_LEFT = {"left": 46, "right": 3}  # where a card's text starts, beside a planet on that side
TEXT_WIDTH = 80  # 16 characters of 5x7
SIDES = {"sun": "left", "mercury": "right", "venus": "left", "earth": "right", "mars": "left", "jupiter": "right", "saturn": "left", "uranus": "right", "neptune": "left"}

AU_SECONDS = 499.004784  # light time across one AU
KM_S_TO_MPH = 2236.936

PALE = (236, 228, 212)
BRASS = (214, 166, 88)
DIM_BRASS = (150, 112, 58)


def ease(t):
    t = min(1.0, max(0.0, t))
    return t * t * t * (t * (6 * t - 15) + 10)


# --- Sky ------------------------------------------------------------------------------------------------


class Sky:
    """DE421 positions of the Sun, Moon and planets mapped onto the orrery, and the live facts for each stop."""

    def __init__(self, latitude, longitude, zone):
        self.eph = datasources.load_ephemeris()
        self.ts = datasources.timescale()
        self.zone = zone
        self.sun, self.earth, self.moon = (self.eph[name] for name in ("sun", "earth", "moon"))
        self.place = wgs84.latlon(latitude, longitude)
        self.observer = self.earth + self.place
        self.targets = {body.key: self.eph[body.target] for body in sb.PLANETS}
        self.targets["sun"] = self.sun
        self.constellation_at = load_constellation_map()
        self.constellation_names = dict(load_constellation_names())

    def close(self):
        self.eph.close()

    def scene(self, when):
        """SceneState for a moment, with each planet on its orrery track in its true heliocentric direction."""
        t = self.ts.from_datetime(when)
        positions, normals = {"sun": np.zeros(3)}, {}
        for body in sb.PLANETS:
            p, v = (self.targets[body.key] - self.sun).at(t).frame_xyz_and_velocity(ecliptic_J2000_frame)
            positions[body.key] = p.au / np.linalg.norm(p.au) * body.track
            normals[body.key] = normalize(np.cross(p.au, v.au_per_d))
        to_ecliptic = ecliptic_J2000_frame.rotation_at(t)
        to_earth = itrs.rotation_at(t)
        moon = (self.moon - self.earth).at(t).frame_xyz(ecliptic_J2000_frame).km
        observer = self.place.at(t).frame_xyz(ecliptic_J2000_frame).km
        return SceneState(positions, normals, (to_ecliptic @ to_earth[0], to_ecliptic @ to_earth[2]), normalize(moon), normalize(observer))

    def track_days(self, when, days):
        """Model positions of every planet at each of the given day offsets: {key: (len(days), 3)}."""
        t = self.ts.tt_jd(self.ts.from_datetime(when).tt + np.asarray(days))
        out = {}
        for body in sb.PLANETS:
            p = (self.targets[body.key] - self.sun).at(t).frame_xyz(ecliptic_J2000_frame).au.T
            out[body.key] = p / np.linalg.norm(p, axis=1, keepdims=True) * body.track
        return out

    def clock(self, t, military):
        local = t.astimezone(self.zone)
        return local.strftime("%H:%M") if military else local.strftime("%-I:%M %p")

    def next_event(self, find, target, t):
        times, actual = find(self.observer, target, t, t + 1)
        return times[actual][0] if actual.any() else None

    def cards(self, key, when, military, visit):
        """The (line, line) cards for one stop, computed when the camera sets off toward it."""
        t = self.ts.from_datetime(when)
        body = sb.BODIES[key]
        fact = body.facts[visit % len(body.facts)] if body.facts else None
        if key == "sun":
            rise = self.next_event(almanac.find_risings, self.sun, t)
            sets = self.next_event(almanac.find_settings, self.sun, t)
            distance = (self.sun - self.earth).at(t).distance().au
            return [(f"SUNRISE {self.clock(rise, military)}" if rise is not None else "NO SUNRISE TODAY", f"SUNSET {self.clock(sets, military)}" if sets is not None else "NO SUNSET TODAY"), ("SUNLIGHT IS", f"{light_time(distance * AU_SECONDS)} OLD"), fact]
        target = self.targets[key]
        p, v = (target - self.sun).at(t).frame_xyz_and_velocity(ecliptic_J2000_frame)
        heliocentric = (f"{fit_au(np.linalg.norm(p.au))} AU FROM SUN", f"{round(np.linalg.norm(v.km_per_s) * KM_S_TO_MPH, -2):,.0f} MPH")
        if key == "earth":
            city = shared_config.CONF.get("WEATHER_CITY_NAME", "").strip().upper()
            now = self.clock(t, military)
            here = f"{city} {now}" if city and len(city) + len(now) < 16 else f"{now} HERE"
            moon_miles = (self.moon - self.earth).at(t).distance().km / 1.609344
            return [("YOU ARE HERE", here), heliocentric, ("THE MOON IS", f"{round(moon_miles, -2):,.0f} MI AWAY"), fact]
        seen = self.earth.at(t).observe(target).apparent()
        constellation = self.constellation_names[self.constellation_at(seen)].upper()
        distance = seen.distance().au
        return [heliocentric, (f"IN {constellation}" if len(constellation) < 14 else constellation, self.visibility(target, t, seen, military)), (f"{fit_au(distance)} AU FROM US", light_span(distance * AU_SECONDS)), fact]

    def visibility(self, target, t, seen, military):
        sun_seen = self.earth.at(t).observe(self.sun).apparent()
        if seen.separation_from(sun_seen).degrees < 12:
            return "TOO NEAR THE SUN"
        local = self.observer.at(t)
        altitude, azimuth, _ = local.observe(target).apparent().altaz()
        if altitude.degrees > 0:
            if local.observe(self.sun).apparent().altaz()[0].degrees < -6:
                return f"UP NOW {utilities.direction_lookup(azimuth.degrees)} {altitude.degrees:.0f}\N{DEGREE SIGN}"
            sets = self.next_event(almanac.find_settings, target, t)
            return f"SETS {self.clock(sets, military)}" if sets is not None else "UP ALL DAY"
        rise = self.next_event(almanac.find_risings, target, t)
        return f"RISES {self.clock(rise, military)}" if rise is not None else "BELOW HORIZON"


def fit_au(au):
    return f"{au:.2f}" if au < 10 else f"{au:.1f}"


def light_time(seconds):
    minutes, seconds = divmod(round(seconds), 60)
    return f"{minutes} MIN {seconds} SEC"


def light_span(seconds):
    """A distance as the time light takes to cross it, in the units astronomers use."""
    minutes = seconds / 60
    if minutes < 59.5:
        count = max(1, round(minutes))
        return f"{count} LIGHT-MINUTE{'S' if count != 1 else ''}"
    return f"{minutes / 60:.1f} LIGHT-HOURS"


# --- Camera ---------------------------------------------------------------------------------------------


def turn(vector, angle):
    """Rotate a vector about ecliptic north."""
    c, s = math.cos(angle), math.sin(angle)
    return np.array((c * vector[0] - s * vector[1], s * vector[0] + c * vector[1], vector[2]))


def overview_camera(state, seconds):
    """The whole orrery from above Earth's side of the Sun, turning slowly; the outermost tracks run off the
    panel's edges so the inner ones separate."""
    earth = state.positions["earth"]
    azimuth = math.atan2(earth[1], earth[0]) - 0.5 + 0.012 * seconds
    elevation = math.radians(20)
    eye = 8.4 * np.array((math.cos(azimuth) * math.cos(elevation), math.sin(azimuth) * math.cos(elevation), math.sin(elevation)))
    return Camera(eye, np.array((0.0, 0.0, -0.3)), 118.0)


def portrait_distance(body):
    return body.radius / math.sin(math.atan(body.portrait / PORTRAIT_FOCAL))


def column(key):
    return SUN_COLUMN if key == "sun" else PLANET_COLUMN[SIDES[key]]


def portrait_camera(key, state, view, drift=0.0):
    center = state.positions[key]
    return Camera(center + turn(view, drift) * portrait_distance(sb.BODIES[key]), center, PORTRAIT_FOCAL, column(key))


def best_view(key, state):
    """Direction from a body to the camera for its close-up, scored over a grid of headings and heights.

    Planets are seen gibbous with the lit limb toward the panel's edge, so the dark limb sits beside the text;
    Saturn shows its rings open, Earth shows the sign's own location, and no other body may crowd the frame.
    """
    body = sb.BODIES[key]
    side = SIDES[key]
    center = state.positions[key]
    distance = portrait_distance(body)
    if key == "sun":
        sunward = normalize(state.positions["earth"])  # the face of the Sun that Earth sees
    else:
        sunward = normalize(-center)
    azimuth, elevation = np.meshgrid(np.radians(np.arange(-115, 116, 5)), np.radians(np.arange(-6, 40, 3)))
    azimuth, elevation = azimuth.ravel(), elevation.ravel()
    heading = math.atan2(sunward[1], sunward[0]) + azimuth
    v = np.stack((np.cos(heading) * np.cos(elevation), np.sin(heading) * np.cos(elevation), np.sin(elevation)), axis=-1)
    forward = -v
    right = normalize(np.cross(forward, np.array((0.0, 0.0, 1.0))))
    up = np.cross(right, forward)
    eye = center + v * distance
    phase = np.degrees(np.arccos(np.clip(v @ sunward, -1, 1)))
    score = ((phase - (20 if key == "sun" else 48)) / 14) ** 2 + ((np.degrees(elevation) - 12) / 10) ** 2
    if key == "earth" and state.observer is not None:
        # Home comes first: look down on the sign's location, leaning sunward so some daylight shows at night
        aim = normalize(state.observer + 0.5 * sunward)
        score = 60 * (1 - v @ aim) + ((np.degrees(elevation) - 12) / 25) ** 2
    elif key != "sun":
        score += 1e3 * (((right @ sunward) < 0) != (side == "left"))
    score += 1e4 * (np.linalg.norm(eye, axis=1) < sb.SUN.radius * 1.8)
    if key == "saturn":
        score += ((np.degrees(np.arcsin(np.abs(v @ body.pole_vector))) - 22) / 4) ** 2
    x_center = column(key)
    for other in sb.BODIES.values():
        if other.key == key:
            continue
        rel = state.positions[other.key] - eye
        z = (rel * forward).sum(1)
        safe = np.maximum(z, 1e-3)
        x = x_center + PORTRAIT_FOCAL * (rel * right).sum(1) / safe
        y = (HEIGHT - 1) / 2 - PORTRAIT_FOCAL * (rel * up).sum(1) / safe
        size = PORTRAIT_FOCAL * other.radius / safe
        reach = size * (2.5 if other.key == "saturn" else 1) + (40 if other.key == "sun" else 3)
        seen = (z > 0) & (x > -reach) & (x < WIDTH + reach) & (y > -reach) & (y < HEIGHT + reach)
        score += seen * np.clip(size - 0.6, 0, 40) * (60 if other.key == "sun" else 8)
    return v[np.argmin(score)]


def fly(a, b, u):
    """The camera between two framings. It arcs out and up to a lookout where both bodies share the frame,
    widening the lens on the way, then pushes in on the next one."""
    s = ease(u)
    path = b.target - a.target
    span = float(np.linalg.norm(path))
    reach = (np.linalg.norm(a.eye - a.target) + np.linalg.norm(b.eye - b.target)) / 2
    outward = normalize((a.eye - a.target) + (b.eye - b.target) + 1e-9)
    side = np.cross(path, np.array((0.0, 0.0, 1.0)))
    side = normalize(np.array((side[0], side[1], 0.0)) + 1e-9)
    if side @ outward < 0:
        side = -side
    # Out to the side of the path when the bodies are far apart, between the two framings when they are close
    lookout_direction = normalize(outward + side * min(2.0, span / max(reach, 1e-6)))
    lookout = (a.target + b.target) / 2 + lookout_direction * max(1.2 * span, reach) + np.array((0.0, 0.0, 0.45 * span))
    control = 2 * lookout - (a.eye + b.eye) / 2
    eye = (1 - s) ** 2 * a.eye + 2 * (1 - s) * s * control + s * s * b.eye
    target = a.target + path * s
    swing = math.sin(math.pi * s) ** 2
    focal = math.exp(math.log(a.focal) + (math.log(b.focal) - math.log(a.focal)) * s) * (1 - 0.42 * swing * min(1.0, span))
    center_x = a.center_x + (b.center_x - a.center_x) * s
    return Camera(eye, target, focal, center_x + (CENTER_X - center_x) * swing)


# --- Tour -----------------------------------------------------------------------------------------------


@dataclass
class Leg:
    stop: str
    start: float  # tour seconds when its flight begins
    flight: float
    hold: float

    @property
    def end(self):
        return self.start + self.flight + self.hold


@dataclass
class Moment:
    camera: Camera
    stop: str
    leg: Leg
    flying: bool
    progress: float  # flight progress 0-1, or seconds into the hold
    origin: str | None = None  # stop a flight is leaving
    days: float = 0.0  # crank offset of the orrery from today
    positions: dict | None = None  # orrery positions while the crank turns


def hold_seconds(stop, cards):
    return OVERVIEW_SECONDS if stop == ORRERY else CARDS_START + cards * CARD_SECONDS + 0.4


def crank_days(seconds):
    if seconds < CRANK_FORWARD[0] or seconds >= CRANK_DONE:
        return 0.0
    if seconds < CRANK_BACK:
        return CRANK_DAYS * ease((seconds - CRANK_FORWARD[0]) / (CRANK_FORWARD[1] - CRANK_FORWARD[0]))
    return CRANK_DAYS * (1 - ease((seconds - CRANK_BACK) / (CRANK_DONE - CRANK_BACK)))


class Tour:
    """One trip around the itinerary, from a snapshot of the sky taken when it starts."""

    def __init__(self, sky, when, military, visit=0, first=ORRERY, origin=None, origin_stop=None):
        self.sky = sky
        self.when = when
        self.military = military
        self.visit = visit
        self.state = sky.scene(when)
        self.origin = origin  # camera the first flight leaves from; None starts in place
        self.origin_stop = origin_stop
        self.unwind = None  # (tour, days) whose crank was turned when the camera was sent away
        self.card_cache = {}
        self.views = {}
        order = ITINERARY[ITINERARY.index(first) :]
        self.legs = []
        start = 0.0
        previous = None
        for stop in order:
            cards = 0 if stop == ORRERY else (3 if stop == "sun" else 4)
            flight = 0.0 if previous is None and origin is None else self.flight_seconds(previous, stop)
            leg = Leg(stop, start, flight, hold_seconds(stop, cards))
            self.legs.append(leg)
            start = leg.end
            previous = stop
        # The trip ends by flying back out to the overview, where the next trip begins
        self.legs.append(Leg(ORRERY, start, self.flight_seconds(previous, ORRERY), 0.0))
        self.crank = sky.track_days(when, np.linspace(0, CRANK_DAYS, 367)) if ORRERY in order else None

    @property
    def duration(self):
        return self.legs[-1].end

    def flight_seconds(self, a, b):
        if a is None or ORRERY in (a, b):
            return 6.0
        gap = np.linalg.norm(self.state.positions[a] - self.state.positions[b])
        return float(np.clip(3.6 + 0.45 * gap, 3.6, 6.5))

    def framing(self, stop, seconds):
        if stop == ORRERY:
            return overview_camera(self.state, seconds)
        if stop not in self.views:
            self.views[stop] = best_view(stop, self.state)
        hold = next(leg.hold for leg in self.legs if leg.stop == stop)
        # A slow drift around the body keeps the stars and tracks moving behind it
        return portrait_camera(stop, self.state, self.views[stop], math.radians(3) * (seconds / hold - 0.5))

    def prefetch(self, moment):
        """Work out a stop's cards before the camera gets there: while the previous stop's text fades and the
        camera is all but still, or as a requested flight sets off. Their almanac searches stall the Pi."""
        index = self.legs.index(moment.leg)
        if moment.flying:
            upcoming = moment.leg if index == 0 else None
        else:
            upcoming = self.legs[index + 1] if moment.progress > moment.leg.hold - 0.6 and index + 1 < len(self.legs) else None
        if upcoming is not None and upcoming.stop != ORRERY:
            self.cards(upcoming.stop)

    def cards(self, stop):
        if stop not in self.card_cache:
            self.card_cache[stop] = [card for card in self.sky.cards(stop, psclock.now(UTC), self.military, self.visit) if card]
        return self.card_cache[stop]

    def at(self, seconds):
        leg = next((leg for leg in self.legs if seconds < leg.end), self.legs[-1])
        index = self.legs.index(leg)
        local = seconds - leg.start
        if local < leg.flight:
            if index == 0:
                origin, origin_stop = self.origin, self.origin_stop
            else:
                before = self.legs[index - 1]
                origin, origin_stop = self.framing(before.stop, before.hold), before.stop
            u = local / leg.flight
            moment = Moment(fly(origin, self.framing(leg.stop, 0.0), u), leg.stop, leg, True, u, origin_stop)
            if index == 0 and self.unwind is not None:
                # Turn the crank back to today early in the flight, instead of snapping the planets home
                crank_tour, days = self.unwind
                moment.days = days * (1 - ease(1.6 * u))
                moment.positions = crank_tour.crank_positions(moment.days)
            return moment
        hold = min(local - leg.flight, leg.hold)
        moment = Moment(self.framing(leg.stop, hold), leg.stop, leg, False, hold)
        if leg.stop == ORRERY and self.crank is not None:
            moment.days = crank_days(hold)
            moment.positions = self.crank_positions(moment.days)
        return moment

    @property
    def crank_source(self):
        """The tour whose crank samples place the planets right now, if any."""
        if self.crank is not None:
            return self
        return self.unwind[0] if self.unwind is not None else None

    def crank_positions(self, days):
        if days <= 0:
            return None
        f = days / CRANK_DAYS * (len(next(iter(self.crank.values()))) - 1)
        i = min(int(f), len(next(iter(self.crank.values()))) - 2)
        w = f - i
        out = {}
        for key, track in self.crank.items():
            p = track[i] * (1 - w) + track[i + 1] * w
            out[key] = p / np.linalg.norm(p) * np.linalg.norm(track[i])
        return out


# --- Text -----------------------------------------------------------------------------------------------


@cache
def glyphs(font_file, advance):
    """Glyph masks from a bundled .pil font (pixel-identical to the BDF) and the row of their baseline."""
    font = ImageFont.load(os.path.join(shared_config.font_dir, font_file))
    masks = {}
    for code in range(32, 256):
        image = Image.new("1", (advance + 2, 24))
        ImageDraw.Draw(image).text((0, 0), chr(code), font=font, fill=1)
        masks[chr(code)] = np.array(image, dtype=bool)
    rows = np.nonzero(masks["H"].any(axis=1))[0]
    return masks, rows[-1] + 1, advance


FONT_TITLE = ("6x13.pil", 6)
FONT_LINE = ("5x7.pil", 5)
FONT_SMALL = ("4x6.pil", 4)
SCRAMBLE = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"

# 7x7 brass emblems for the title row: the old astronomical symbols
EMBLEMS = {
    "sun": ("..###..", ".#...#.", "#.....#", "#..#..#", "#.....#", ".#...#.", "..###.."),
    "mercury": (".#...#.", "..###..", ".#...#.", ".#...#.", "..###..", "...#...", "..###.."),
    "venus": ("..###..", ".#...#.", ".#...#.", "..###..", "...#...", ".#####.", "...#..."),
    "earth": ("..###..", ".#.#.#.", "#..#..#", "#######", "#..#..#", ".#.#.#.", "..###.."),
    "mars": ("...####", ".....##", "..###.#", ".#...#.", ".#...#.", ".#...#.", "..###.."),
    "jupiter": (".##..#.", "#..#.#.", "...#.#.", "..#..#.", ".######", ".....#.", ".....#."),
    "saturn": (".#.....", "###....", ".#.##..", ".##..#.", ".#...#.", ".#..#..", "....#.."),
    "uranus": ("...#...", "..###..", "...#...", "..###..", ".#...#.", ".#.#.#.", "..###.."),
    "neptune": ("#..#..#", "#..#..#", ".#####.", "...#...", "..###..", "...#...", "...#..."),
}


class TextLayer:
    """Text composited over the scene with a dark halo, so it reads over stars, tracks and moons."""

    def __init__(self):
        self.alpha = np.zeros((HEIGHT, WIDTH), np.float32)
        self.rgb = np.zeros((HEIGHT, WIDTH, 3), np.float32)

    def stamp(self, mask, x, y, color, alpha):
        h, w = mask.shape
        x0, y0, x1, y1 = max(0, x), max(0, y), min(WIDTH, x + w), min(HEIGHT, y + h)
        if x0 >= x1 or y0 >= y1 or alpha <= 0:
            return
        m = mask[y0 - y : y1 - y, x0 - x : x1 - x] * alpha
        region = self.alpha[y0:y1, x0:x1]
        np.maximum(region, m, out=region)
        self.rgb[y0:y1, x0:x1] = np.where(m[..., None] > 0, np.asarray(color, np.float32) * m[..., None], self.rgb[y0:y1, x0:x1])

    def text(self, font, x, baseline, text, color, alpha=1.0, reveal=None, seed=0):
        """reveal: seconds since this text began to appear; characters flip through letters, then settle."""
        masks, base, advance = glyphs(*font)
        for i, char in enumerate(text):
            if char == " ":
                continue
            shown, tone, a = char, color, alpha
            if reveal is not None:
                settle = 0.16 + 0.035 * i
                if reveal < 0.02 * i:
                    continue
                if reveal < settle:
                    tick = int((reveal + 7.3 * seed) * 22)
                    shown = SCRAMBLE[(i * 7 + tick * 13 + seed * 5) % len(SCRAMBLE)]
                    tone, a = DIM_BRASS, alpha * 0.8
                elif reveal < settle + 0.1:
                    tone = tuple(min(255, c * 1.25) for c in color)
            self.stamp(masks[shown], x + i * advance, baseline - base, tone, a)

    def emblem(self, key, x, y, color, alpha):
        rows = EMBLEMS[key]
        self.stamp(np.array([[c == "#" for c in row] for row in rows]), x, y, color, alpha)

    def composite(self, frame):
        if not self.alpha.any():
            return frame
        halo = self.alpha.copy()
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                np.maximum(halo, np.roll(np.roll(self.alpha, dy, 0), dx, 1), out=halo)
        frame *= 1 - 0.85 * halo[..., None]
        return frame * (1 - self.alpha[..., None]) + self.rgb


def gear_mask(radius, teeth, angle, ss=4):
    """Anti-aliased gear silhouette, (2 * radius + 3) pixels square."""
    size = int(2 * radius + 3)
    offsets = (np.arange(size * ss) + 0.5) / ss - size / 2
    x, y = np.meshgrid(offsets, offsets)
    r = np.hypot(x, y)
    phase = (np.arctan2(y, x) * teeth / math.tau + angle * teeth / math.tau) % 1
    tooth = np.clip(1.6 - 4 * np.abs(phase - 0.5), 0, 1)
    edge = radius * 0.72 + radius * 0.28 * tooth
    solid = ((r < edge) & (r > radius * 0.3)) | (r < radius * 0.16)
    spokes = (np.abs(np.sin(np.arctan2(y, x) * 2 + angle * 2)) < 0.3) & (r < radius * 0.75)
    solid = solid & ((r > radius * 0.55) | spokes | (r < radius * 0.3))
    return solid.reshape(size, ss, size, ss).mean(axis=(1, 3))


def card_alpha(seconds, length, fade=0.3):
    return min(1.0, max(0.0, (length - seconds) / fade))


def draw_overlay(layer, tour, moment, zone):
    leg = moment.leg
    if moment.stop == ORRERY and not moment.flying:
        hold = moment.progress
        alpha = min(1.0, hold / 0.6) * card_alpha(hold, leg.hold, 0.5)
        local = (tour.when + timedelta(days=moment.days)).astimezone(zone)
        spin = moment.days * 0.12 + hold * 0.15
        gear = gear_mask(4.0, 8, spin)
        layer.stamp(gear, 1, 1, BRASS, alpha)
        layer.text(FONT_LINE, 13, 8, local.strftime("%b %d %Y").upper(), PALE if moment.days == 0 else BRASS, alpha)
        caption = "TODAY" if moment.days == 0 else f"+{moment.days:.0f} DAYS"
        layer.text(FONT_SMALL, 13, 15, caption, DIM_BRASS, alpha)
        return
    stop = moment.stop
    if stop == ORRERY:
        return
    if moment.flying:
        return
    body = sb.BODIES[stop]
    x = TEXT_LEFT[SIDES[stop]]
    hold = moment.progress
    out = card_alpha(hold, leg.hold, 0.35)
    layer.text(FONT_TITLE, x, 11, body.name, body.color, out, reveal=hold - 0.05, seed=len(stop))
    layer.emblem(stop, x + TEXT_WIDTH - 7, 3, DIM_BRASS, min(1.0, hold / 0.8) * out)
    cards = tour.cards(stop)
    k = int((hold - CARDS_START) // CARD_SECONDS)
    if 0 <= k < len(cards):
        local = hold - CARDS_START - k * CARD_SECONDS
        a = card_alpha(local, CARD_SECONDS - 0.15)
        line_a, line_b = cards[k]
        layer.text(FONT_LINE, x, 21, line_a, PALE, a, reveal=local, seed=k + 1)
        layer.text(FONT_LINE, x, 30, line_b, BRASS, a, reveal=local - 0.12, seed=k + 7)


def text_zone(frame, moment):
    """Dim the scene behind a close-up's text so moons and tracks pass under it quietly."""
    if moment.flying or moment.stop == ORRERY:
        return
    side = SIDES[moment.stop]
    columns = np.arange(WIDTH)
    if side == "left":
        ramp = smoothstep(TEXT_LEFT["left"] - 8, TEXT_LEFT["left"], columns)
    else:
        ramp = smoothstep(TEXT_LEFT["right"] + TEXT_WIDTH + 8, TEXT_LEFT["right"] + TEXT_WIDTH, columns)
    show = min(1.0, moment.progress / 0.6) * card_alpha(moment.progress, moment.leg.hold, 0.4)
    frame *= 1 - 0.55 * show * ramp[None, :, None]


# --- Frame ----------------------------------------------------------------------------------------------


ORRERY_ARMS = 0.3


def rig(moment):
    """Brightness of the brass arms overall, and of the arms holding the bodies the camera is with."""
    if not moment.flying:
        return (ORRERY_ARMS, {}) if moment.stop == ORRERY else (0.0, {moment.stop: 1.0})
    s = ease(moment.progress)
    level = (ORRERY_ARMS if moment.origin == ORRERY else 0.0) * (1 - s) + (ORRERY_ARMS if moment.stop == ORRERY else 0.0) * s
    return max(level, 0.6 * math.sin(math.pi * moment.progress) ** 2), {moment.origin: 1 - s, moment.stop: s}


def render_moment(tour, moment, elapsed, previous=None, zone=UTC):
    arms, focus = rig(moment)
    state = replace(tour.state, arms=arms, focus=focus)
    if moment.positions is not None:
        state = replace(state, positions={"sun": state.positions["sun"], **moment.positions}, days=moment.days)
    frame = render(state, moment.camera, elapsed, previous)
    text_zone(frame, moment)
    layer = TextLayer()
    draw_overlay(layer, tour, moment, zone)
    frame = layer.composite(frame)
    return Image.fromarray(np.clip(frame, 0, 255).astype(np.uint8))


def notice(sign, message):
    sign.canvas.Clear()
    graphics.DrawText(sign.canvas, sign.font57, 3, 19, graphics.Color(*DIM_BRASS), message)
    sign.canvas = sign.matrix.SwapOnVSync(sign.canvas)


def take_request():
    stop = shared_config.shared_space_stop.value
    if stop < 0:
        return None
    shared_config.shared_space_stop.value = -1
    return ITINERARY[stop] if stop < len(ITINERARY) else None


@planesign_mode_handler(DisplayMode.SPACE)
def space(sign):
    notice(sign, "Winding the orrery...")
    zone = shared_config.local_timezone or UTC
    try:
        sky = Sky(float(shared_config.CONF["SENSOR_LAT"]), float(shared_config.CONF["SENSOR_LON"]), zone)
    except (OSError, ValueError, RequestException) as error:
        if network.is_offline_error(error):
            raise
        logging.exception("Space mode could not load the planetary ephemeris")
        notice(sign, "Planet data unavailable")
        sign.wait_loop(30)
        return
    try:
        for key in sb.TEXTURES:
            sb.texture(key)
        military = shared_config.CONF.get("MILITARY_TIME", "false").lower() == "true"
        visit = 0
        first = take_request() or ORRERY
        tour = Tour(sky, psclock.now(UTC), military, visit, first)
        start = deadline = time.monotonic()
        previous = None
        while shared_config.shared_mode.value == DisplayMode.SPACE.value:
            seconds = time.monotonic() - start
            request = take_request()
            if request is not None or seconds >= tour.duration:
                here = tour.at(min(seconds, tour.duration))
                visit += 1
                crank = tour.crank_source
                tour = Tour(sky, psclock.now(UTC), military, visit, request or ORRERY, here.camera if request else None, here.stop if request else None)
                if request and here.days > 0 and crank is not None:
                    tour.unwind = (crank, here.days)
                start, seconds, previous = time.monotonic(), 0.0, None
            moment = tour.at(seconds)
            sign.canvas.SetImage(render_moment(tour, moment, seconds, previous, zone))
            sign.canvas = sign.matrix.SwapOnVSync(sign.canvas)
            previous = moment.camera
            tour.prefetch(moment)
            deadline = max(deadline + FRAME_SECONDS, time.monotonic())
            if sign.wait_loop(max(0.0, deadline - time.monotonic())):
                return
    except EphemerisRangeError as error:
        # A fake clock outside DE421's 1900-2053 span
        logging.warning("Space mode cannot place the planets: %s", error)
        notice(sign, "Date outside ephemeris")
        sign.wait_loop(30)
    finally:
        sky.close()
