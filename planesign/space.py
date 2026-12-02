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
from space_scene import CENTER_X, CENTRAL_LIMIT, HEIGHT, MOON_DISK, MOON_POLE, PENUMBRA, SOLAR_LIMIT, SPOT_EARTH_RADIUS, SPOT_MOON_DISTANCE, SPOT_MOON_RADIUS, UMBRA, WIDTH, Camera, SceneState, disk_overlap, lunar_eclipse, normalize, render, smoothstep, solar_eclipse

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
        moon, moon_velocity = (self.moon - self.earth).at(t).frame_xyz_and_velocity(ecliptic_J2000_frame)
        observer = self.place.at(t).frame_xyz(ecliptic_J2000_frame).km
        earth_axes = (to_ecliptic @ to_earth[0], to_ecliptic @ to_earth[2])
        moon_normal = normalize(np.cross(moon.km, moon_velocity.km_per_s))  # tilted about 5 degrees to Earth's orbit
        return SceneState(positions, normals, earth_axes, normalize(moon.km), normalize(observer), moon_normal=moon_normal)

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

    def lunar(self, when, military):
        """The Moon's phase now, the cards shown under its name in the tellurion, and each new (0) and full (2)
        moon in the month ahead as (kind, time, the Moon's apparent size over the Sun's)."""
        t = self.ts.from_datetime(when)
        phase = float(almanac.moon_phase(self.eph, t).degrees)
        seen = self.earth.at(t).observe(self.moon).apparent()
        times, kinds = almanac.find_discrete(t, t + 31, almanac.moon_phases(self.eph))
        syzygies = []
        for at, kind in zip(times, kinds):
            if kind in (0, 2):
                # As seen from the eclipse's path, about an Earth radius nearer the Moon than Earth's center is
                ratio = MOON_KM / ((self.moon - self.earth).at(at).distance().km - EARTH_KM) * (self.sun - self.earth).at(at).distance().km / SUN_KM
                syzygies.append((int(kind), at.utc_datetime(), float(ratio)))
        cards = [f"{seen.fraction_illuminated(self.sun):.0%} LIT"]
        for kind, label in ((2, "FULL"), (0, "NEW")):
            upcoming = times[kinds == kind]
            if len(upcoming):
                cards.append(f"{label} {upcoming[0].astimezone(self.zone).strftime('%b %-d').upper()}")
        cards.append(f"AGE {days_text(phase / 360 * SYNODIC_MONTH)}")
        cards.append(self.moon_sky(t, military))
        cards.append(f"{round(seen.distance().km / 1.609344, -2):,.0f} MI")
        return phase, cards, syzygies

    def moon_sky(self, t, military):
        """Where to find the Moon from the sign, in at most 13 characters."""
        local = self.observer.at(t)
        altitude, azimuth, _ = local.observe(self.moon).apparent().altaz()
        if altitude.degrees > 0:
            return f"UP NOW {utilities.direction_lookup(azimuth.degrees)} {altitude.degrees:.0f}\N{DEGREE SIGN}"
        rise = self.next_event(almanac.find_risings, self.moon, t)
        return f"RISE {self.clock(rise, military)}" if rise is not None else "BELOW HORIZON"


SYNODIC_MONTH = 29.530589  # days from new moon to new moon
MOON_KM, EARTH_KM, SUN_KM = 1737.4, 6371.0, 695700.0  # mean radii
PRINCIPAL_PHASES = ((0, ("NEW", "MOON")), (90, ("FIRST", "QUARTER")), (180, ("FULL", "MOON")), (270, ("LAST", "QUARTER")))


def phase_words(degrees):
    """The phase's name as two lines. A principal phase keeps its name for about 16 hours either side."""
    for angle, words in PRINCIPAL_PHASES:
        if abs((degrees - angle + 180) % 360 - 180) < 8:
            return words
    return (("WAXING", "CRESCENT"), ("WAXING", "GIBBOUS"), ("WANING", "GIBBOUS"), ("WANING", "CRESCENT"))[int(degrees % 360 // 90)]


def days_text(days):
    count = round(days)
    return f"{count} DAY" if count == 1 else f"{count} DAYS"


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


# --- Tellurion cameras ----------------------------------------------------------------------------------

LUNAR = "sun-earth-moon"
TELLURION_COLUMN = 106.5  # Earth's column from above: the Sun's limb fills the left edge, the text the middle
TOPDOWN_HEIGHT, TOPDOWN_FOCAL = 6.0, 360.0  # high and long: nearly flat, about 60 pixels per model unit
SHOT_FOCAL = 70.0  # wide, so the Sun and the body hiding it both fit the frame
# Distances behind Earth and the Moon at which each just covers the Sun, as in a total eclipse
ECLIPSE_DISTANCE, MOON_ECLIPSE_DISTANCE = 0.55, 0.21
ZENITH = np.array((0.0, 0.0, 1.0))


def flat(vector):
    return normalize(np.array((vector[0], vector[1], 0.0)))


def topdown_camera(state, seconds=0.0):
    """The tellurion from above Earth's north pole, turned so sunlight always runs left to right across the
    panel and Earth travels up it. Slow sway and tilt keep the shadows and stars alive."""
    earth = state.positions["earth"]
    away = turn(flat(earth), math.radians(2.5) * math.sin(math.tau * seconds / 61))
    ahead = np.cross(ZENITH, away)
    tilt = math.radians(16 + 3 * math.sin(math.tau * seconds / 47))
    eye = earth + (ZENITH * math.cos(tilt) - ahead * math.sin(tilt)) * TOPDOWN_HEIGHT
    return Camera(eye, earth, TOPDOWN_FOCAL, TELLURION_COLUMN, ahead)


def sunrise_cameras(state, moon):
    """Behind Earth, just far enough that its disk covers the Sun's: a ring of fire, then the Sun breaks out past
    the limb as the camera slides aside."""
    earth = state.positions["earth"]
    away = flat(earth)
    side = np.cross(ZENITH, away)
    behind = earth + away * ECLIPSE_DISTANCE
    start = Camera(behind - ZENITH * 0.003, earth, SHOT_FOCAL, CENTER_X, ZENITH)
    end = Camera(behind + side * 0.055 + ZENITH * 0.03, earth, SHOT_FOCAL, CENTER_X, ZENITH)
    return start, end


def diamond_cameras(state, moon):
    """Just beyond the Moon, where it covers the Sun: a total eclipse, then a diamond ring as the Sun breaks free."""
    away = flat(moon)
    side = np.cross(ZENITH, away)
    behind = moon + away * MOON_ECLIPSE_DISTANCE
    start = Camera(behind - ZENITH * 0.002, moon, SHOT_FOCAL, CENTER_X, ZENITH)
    end = Camera(behind + side * 0.02 + ZENITH * 0.012, moon, SHOT_FOCAL, CENTER_X, ZENITH)
    return start, end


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
    return Camera(eye, target, focal, center_x + (CENTER_X - center_x) * swing, blend_up(a, b, s))


def blend_up(a, b, s):
    """Roll smoothly from one camera's up direction to the other's; None while both keep ecliptic north up."""
    if a.up is None and b.up is None:
        return None
    up_a = ZENITH if a.up is None else a.up
    up_b = ZENITH if b.up is None else b.up
    return normalize(up_a + (up_b - up_a) * s)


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
    spotlight: float = 0.0  # 1 in the tellurion, which shows only the Sun, Earth and Moon
    segment: str = ""  # the tellurion's current shot: intro, view, dive, shot or rise
    letterbox: float = 0.0  # how far the cinema bars have closed in, 0-1
    sweep: float = 0.0  # degrees the time-lapse has carried the Moon around Earth
    part: int = 0  # index into TELLURION
    part_length: float = 0.0  # seconds the current part of the tellurion loop lasts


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
        self.origin_spotlight = 0.0  # set when leaving the tellurion, whose spotlight fades out on the way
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

    def render(self, moment, elapsed, previous, zone):
        return render_moment(self, moment, elapsed, previous, zone)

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
            if index == 0:
                moment.spotlight = self.origin_spotlight * (1 - ease(1.4 * u))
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


# --- Tellurion ------------------------------------------------------------------------------------------

# One loop: the view from above, a swoop down to watch the Sun break past Earth or the Moon, and back up for
# a longer view in which the Moon's month plays out as a time-lapse
TELLURION = (("view", 26.0), ("dive", 4.0), ("shot", 10.0), ("rise", 4.5), ("view", 24.0))
TELLURION_LOOP = sum(seconds for _, seconds in TELLURION)
TELLURION_INTRO = 5.0
# Into the second view the Moon runs once around Earth: SWEEP_SECONDS for the month, easing in and out over
# SWEEP_RAMP, plus the ECLIPSE_DWELL seconds for each eclipse on the way. Most of that is an even crawl across
# the shadow, a flat-topped bump ECLIPSE_WIDTH degrees either side of the greatest point, so each phase gets
# time in proportion to its real length; the rest brakes into it and speeds away, over a broad shoulder.
SWEEP_START, SWEEP_SECONDS, SWEEP_RAMP = 3.0, 9.0, 1.5
ECLIPSE_DWELL, ECLIPSE_WIDTH = (2.6, 0.6), (1.0, 4.0)  # (crawl, shoulder)
LUNAR_CARD_SECONDS = 4.4
FACTS_SECONDS = 600  # how often the phase and cards are worked out again


SIDEREAL_MONTH, YEAR = 27.321662, 365.25636  # days


def swept_moon(state, sweep):
    """The Moon's direction from Earth once the time-lapse has carried its phase on by sweep degrees (or a row
    per angle in an array of them).

    The Moon advances at its sidereal rate in its real, tilted orbit, and the view turns back with the Sun,
    so its latitude at each phase, and so every eclipse, comes out where the real orbit puts it.
    """
    days = np.asarray(sweep, dtype=float) / 360 * SYNODIC_MONTH
    normal = state.moon_normal if state.moon_normal is not None else ZENITH
    moon = rotate(state.moon_direction, normal, math.tau * days / SIDEREAL_MONTH)
    return rotate(moon, ZENITH, -math.tau * days / YEAR)


def sweep_eclipses(state):
    """Sweep angles at which the Moon's real orbit carries it through an eclipse in the coming month, each at
    the eclipse's greatest point."""
    angles = np.arange(0.25, 360.0, 0.25)
    moons = swept_moon(state, angles)
    earth = state.positions["earth"]
    depth = np.maximum(lunar_eclipse(moons, earth)[1], solar_eclipse(moons, earth))
    inside = np.flatnonzero(depth > 0.05)
    runs = np.split(inside, np.flatnonzero(np.diff(inside) > 1) + 1) if len(inside) else []
    return tuple(round(float(angles[run] @ depth[run] / depth[run].sum()), 2) for run in runs)


def cruise(seconds, length, ramp):
    """Share of a move done after seconds of length, at a steady pace between a smooth start and stop."""
    if seconds <= ramp:
        x = max(seconds, 0.0) / ramp
        covered = ramp * (x**3 - x**4 / 2)
    elif seconds < length - ramp:
        covered = seconds - ramp / 2
    else:
        x = max(length - seconds, 0.0) / ramp
        covered = length - ramp - ramp * (x**3 - x**4 / 2)
    return covered / (length - ramp)


@cache
def sweep_table(eclipses):
    """Each sweep angle, and the share of the time-lapse spent reaching it: around an eclipse the time stretches."""
    angles = np.linspace(0.0, 360.0, 2881)
    weight = np.ones_like(angles)
    per_second = 360 / (SWEEP_SECONDS - SWEEP_RAMP)
    (crawl, brake), (core, shoulder) = ECLIPSE_DWELL, ECLIPSE_WIDTH
    for eclipse in eclipses:
        x = angles - eclipse
        weight += per_second * crawl / (core * math.pi / math.sqrt(2)) / (1 + (x / core) ** 4)
        weight += per_second * brake / (shoulder * math.pi) / (1 + (x / shoulder) ** 2)
    share = np.concatenate(([0.0], np.cumsum(weight[1:] + weight[:-1])))
    return angles, share / share[-1]


def sweep_length(eclipses):
    return SWEEP_SECONDS + sum(ECLIPSE_DWELL) * len(eclipses)


def sweep_angle(seconds, eclipses):
    """Degrees the time-lapse has carried the Moon, seconds into its window."""
    share = cruise(seconds, sweep_length(eclipses), SWEEP_RAMP)
    if not eclipses:
        return 360 * share
    angles, shares = sweep_table(eclipses)
    return float(np.interp(share, shares, angles))


def slerp(a, b, s):
    angle = math.acos(max(-1.0, min(1.0, float(a @ b))))
    if angle < 1e-4:
        return a
    return (math.sin((1 - s) * angle) * a + math.sin(s * angle) * b) / math.sin(angle)


def swoop(a, b, u, pivot):
    """Swing the camera around a body instead of through it: heading and distance from the pivot are eased
    separately, so a dive turns down first and closes in after."""
    s = ease(u)
    da, db = a.eye - pivot, b.eye - pivot
    ra, rb = np.linalg.norm(da), np.linalg.norm(db)
    heading = slerp(da / ra, db / rb, ease(min(1.0, 1.3 * u)))
    eye = pivot + heading * math.exp(math.log(ra) + (math.log(rb) - math.log(ra)) * s)
    focal = math.exp(math.log(a.focal) + (math.log(b.focal) - math.log(a.focal)) * s)
    return Camera(eye, a.target + (b.target - a.target) * s, focal, a.center_x + (b.center_x - a.center_x) * s, blend_up(a, b, s))


def glide(a, b, u):
    """A slow, straight dolly between two framings."""
    s = ease(u)
    return Camera(a.eye + (b.eye - a.eye) * s, a.target + (b.target - a.target) * s, a.focal + (b.focal - a.focal) * s, a.center_x + (b.center_x - a.center_x) * s, blend_up(a, b, s))


class LunarProgram:
    """Space mode's Sun-Earth-Moon view: a tellurion, the orrery made to show the Moon's phases, filmed mostly
    from above so the three bodies and the Moon's place in its orbit read at a glance, now and then swooping down
    to watch the Sun break past Earth or the Moon. It runs until the web UI asks for something else."""

    def __init__(self, sky, when, military, origin=None, origin_stop=None, origin_spotlight=0.0):
        self.sky = sky
        self.when = when
        self.military = military
        self.state = replace(sky.scene(when), spotlight=1.0)
        self.phase, self.lunar_cards, self.syzygies = sky.lunar(when, military)
        self.eclipses = sweep_eclipses(self.state)
        self.facts_at = time.monotonic()
        self.origin, self.origin_stop, self.origin_spotlight = origin, origin_stop, origin_spotlight
        self.intro = TELLURION_INTRO if origin is not None else 0.0
        self.unwind = None
        self.crank = None
        self.shots = {}
        self.leg = Leg(LUNAR, 0.0, self.intro, math.inf)
        self.duration = math.inf

    @property
    def crank_source(self):
        return self.unwind[0] if self.unwind is not None else None

    @property
    def sweep_end(self):
        """Seconds into the second view at which the time-lapse has brought the Moon back to today."""
        return SWEEP_START + sweep_length(self.eclipses)

    def moon(self):
        return self.state.positions["earth"] + self.state.moon_direction * SPOT_MOON_DISTANCE

    def safe(self, camera):
        earth = self.state.positions["earth"]
        return np.linalg.norm(camera.eye - earth) > SPOT_EARTH_RADIUS * 1.4 and np.linalg.norm(camera.eye - self.moon()) > SPOT_MOON_RADIUS * 1.6

    def shot(self, loop):
        """The swoop for one loop: the two shots take turns, unless the Moon's place makes one unsafe."""
        if loop not in self.shots:
            self.shots.clear()
            order = (sunrise_cameras, diamond_cameras) if loop % 2 == 0 else (diamond_cameras, sunrise_cameras)
            for make in order:
                start, end = make(self.state, self.moon())
                if self.safe(start) and self.safe(end):
                    break
            pivot = self.state.positions["earth"] if make is sunrise_cameras else self.moon()
            self.shots[loop] = (start, end, pivot)
        return self.shots[loop]

    def at(self, seconds):
        if seconds < self.intro:
            u = seconds / self.intro
            moment = Moment(fly(self.origin, topdown_camera(self.state, self.intro), u), LUNAR, self.leg, True, u, self.origin_stop)
            moment.spotlight = self.origin_spotlight + (1 - self.origin_spotlight) * ease(u)
            moment.segment = "intro"
            if self.unwind is not None:
                crank_tour, days = self.unwind
                moment.days = days * (1 - ease(1.6 * u))
                moment.positions = crank_tour.crank_positions(moment.days)
            return moment
        loop, local = divmod(seconds - self.intro, TELLURION_LOOP)
        loop = int(loop)
        start = 0.0
        for index, (segment, length) in enumerate(TELLURION):
            if local < start + length or index == len(TELLURION) - 1:
                break
            start += length
        u = min(1.0, (local - start) / length)
        shot_start, shot_end, pivot = self.shot(loop)
        letterbox, sweep = 0.0, 0.0
        if segment == "view":
            camera = topdown_camera(self.state, seconds)
            if index == len(TELLURION) - 1 and SWEEP_START <= local - start < self.sweep_end:
                sweep = sweep_angle(local - start - SWEEP_START, self.eclipses)
        elif segment == "dive":
            camera = swoop(topdown_camera(self.state, seconds - (local - start)), shot_start, u, pivot)
            letterbox = ease(u)
        elif segment == "shot":
            camera = glide(shot_start, shot_end, u)
            letterbox = 1.0
        else:
            camera = swoop(shot_end, topdown_camera(self.state, seconds - (local - start) + length), u, pivot)
            letterbox = 1 - ease(u)
        return Moment(camera, LUNAR, self.leg, False, local - start, spotlight=1.0, segment=segment, letterbox=letterbox, sweep=sweep, part=index, part_length=length)

    def prefetch(self, moment):
        """Work the phase and cards out again now and then, during the first view from above, so the time-lapse
        in the second never changes course halfway round."""
        if moment.segment == "view" and moment.part == 0 and moment.progress > 1.0 and time.monotonic() - self.facts_at > FACTS_SECONDS:
            self.when = psclock.now(UTC)
            self.state = replace(self.sky.scene(self.when), spotlight=1.0)
            self.phase, self.lunar_cards, self.syzygies = self.sky.lunar(self.when, self.military)
            self.eclipses = sweep_eclipses(self.state)
            self.facts_at = time.monotonic()
            self.shots.clear()

    def render(self, moment, elapsed, previous, zone):
        state = replace(self.state, spotlight=moment.spotlight, arms=0.0, focus={"earth": 1.0})
        if moment.positions is not None:
            state = replace(state, positions={"sun": state.positions["sun"], **moment.positions})
        if moment.sweep:
            state = replace(state, moon_direction=swept_moon(state, moment.sweep))
        frame = render(state, moment.camera, elapsed, previous)
        layer = TextLayer()
        if moment.segment == "view":
            draw_tellurion_text(layer, frame, self, moment, state)
        letterbox(frame, moment.letterbox)
        frame = layer.composite(frame)
        return Image.fromarray(np.clip(frame, 0, 255).astype(np.uint8))


def rotate(vector, axis, angle):
    """Rodrigues' rotation of a vector about a unit axis. An array of angles gives a row per angle, and rows of
    vectors each turn by their own angle."""
    angle = np.asarray(angle, dtype=float)[..., None]
    c, s = np.cos(angle), np.sin(angle)
    return vector * c + np.cross(axis, vector) * s + axis * (vector @ axis)[..., None] * (1 - c)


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

    def paint(self, rgb, alpha, x, y):
        """An RGB patch with its own coverage, such as the Moon icon."""
        h, w = alpha.shape
        x0, y0, x1, y1 = max(0, x), max(0, y), min(WIDTH, x + w), min(HEIGHT, y + h)
        if x0 >= x1 or y0 >= y1:
            return
        a = alpha[y0 - y : y1 - y, x0 - x : x1 - x]
        region = self.alpha[y0:y1, x0:x1]
        np.maximum(region, a, out=region)
        self.rgb[y0:y1, x0:x1] = np.where(a[..., None] > 0, rgb[y0 - y : y1 - y, x0 - x : x1 - x] * a[..., None], self.rgb[y0:y1, x0:x1])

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


ICON_SIZE, ICON_SUPERSAMPLE = 15, 4
MOON_TINT = np.array((222, 226, 240), np.float32)
COPPER = np.array((255, 92, 40), np.float32)  # the Moon in Earth's umbra, lit by every sunrise and sunset on Earth
SUNLIGHT = np.array((255, 226, 160), np.float32)
CORONA = np.array((236, 232, 222), np.float32)
DIAMOND = np.array((255, 250, 238), np.float32)
SUN_ICON_RADIUS = 0.64  # the eclipsed Sun's radius in the icon, leaving room around it for the corona
MOON_SUN_RATIO = 1.03  # the Moon's apparent size over the Sun's, when no new moon is close enough to say
LUNAR_PALE = (214, 222, 240)
TELLURION_TEXT = (24, 92)  # columns between the Sun's limb and the Moon's orbit


@cache
def icon_grid():
    """Supersampled disk coordinates for the Moon icon (y up) and which samples fall on the disk."""
    n = ICON_SIZE * ICON_SUPERSAMPLE
    g = (np.arange(n) + 0.5) / n * 2 - 1
    x, y = np.meshgrid(g * ICON_SIZE / (ICON_SIZE - 1.2), -g * ICON_SIZE / (ICON_SIZE - 1.2))
    inside = x * x + y * y < 1
    return x, y, np.sqrt(np.clip(1 - x * x - y * y, 0, 1)), inside


def moon_icon(state):
    """The Moon as it looks from the sign right now: the real near side, turned as it stands in the local sky
    (zenith up), lit by the true Sun direction, with earthshine filling in the dark part. In an eclipse, Earth's
    shadow crosses it as it really does: the penumbra dims it, and the umbra's curved edge creeps over it,
    copper red and darkest toward the shadow's center.

    Returns (rgb, alpha) for an ICON_SIZE-pixel square.
    """
    m = state.moon_direction
    sun = normalize(-state.positions["earth"])
    right, up = sky_axes(state, m)
    light = np.array((sun @ right, sun @ up, -(sun @ m)))
    turn_by = math.atan2(-(MOON_POLE @ right), MOON_POLE @ up)
    x, y, z, inside = icon_grid()
    u = x * math.cos(turn_by) + y * math.sin(turn_by)
    v = -x * math.sin(turn_by) + y * math.cos(turn_by)
    photo = sb.moon_photo()
    if photo is None:
        albedo = np.full(x.shape, 0.5)
    else:
        size = photo.shape[0] - 1
        albedo = 0.12 + 1.05 * photo[np.clip(((1 - v) / 2 * size).astype(int), 0, size), np.clip(((u + 1) / 2 * size).astype(int), 0, size)]
    mu0 = x * light[0] + y * light[1] + z * light[2]
    earthshine = 0.07 * (1 + float(sun @ m)) / 2
    level = albedo * (smoothstep(-0.06, 0.16, mu0) * (0.3 + 0.7 * np.clip(mu0, 0, 1) ** 0.6) + earthshine)
    axis = -sun - m  # where Earth's shadow points, from the Moon's center
    gap = np.hypot(x - float(axis @ right) / MOON_DISK, y - float(axis @ up) / MOON_DISK) * MOON_DISK
    umbra = smoothstep(UMBRA + 0.0005, UMBRA - 0.0005, gap)
    penumbra = smoothstep(PENUMBRA, UMBRA, gap) ** 1.5
    blood = level * (0.26 + 0.34 * smoothstep(0.5 * UMBRA, UMBRA, gap))
    color = (level * (1 - 0.7 * penumbra) * (1 - umbra))[..., None] * MOON_TINT + (blood * umbra)[..., None] * COPPER
    return bin_icon(color * inside[..., None], inside.astype(np.float32))


def eclipsed_sun_icon(state, ratio):
    """The Sun as the Moon crosses it in a solar eclipse, centered in the icon: a bite that grows to a ring of
    fire when the Moon looks smaller than the Sun, or else to the corona, with a diamond ring either side.

    The bite reaches its deepest only for eclipses whose umbra (or antumbra) touches Earth somewhere.
    """
    m = state.moon_direction
    sun = normalize(-state.positions["earth"])
    right, up = sky_axes(state, m)
    x, y, _, _ = icon_grid()
    sx, sy = x / SUN_ICON_RADIUS, y / SUN_ICON_RADIUS
    r = np.hypot(sx, sy)
    annular = ratio < 1
    if annular:
        ratio = min(ratio, 0.84)  # a true-size ring of fire would be under a pixel wide
    separation = math.acos(max(-1.0, min(1.0, float(m @ sun))))
    reach = 2.1 * min(1.0, max(0.0, (separation - CENTRAL_LIMIT) / (SOLAR_LIMIT - CENTRAL_LIMIT)))
    dx, dy = float((m - sun) @ right), float((m - sun) @ up)
    length = math.hypot(dx, dy)
    dx, dy = (dx / length, dy / length) if length > 1e-9 else (1.0, 0.0)
    moon = np.hypot(sx - dx * reach, sy - dy * reach) < ratio
    disk = r < 1
    photosphere = (disk & ~moon) * (0.6 + 0.4 * np.sqrt(np.clip(1 - r * r, 0, 1)))
    covered = float(disk_overlap(ratio, 1.0, reach)) / math.pi
    totality = 0.0 if annular else float(smoothstep(0.93, 0.999, covered))
    theta = np.arctan2(sy, sx)
    rays = (0.5 + 0.5 * np.cos(7 * theta + 1.3) * np.cos(3 * theta - 0.4)) ** 2
    streamers = (0.5 + 0.5 * np.cos(2 * theta - 0.6)) ** 3
    out = np.maximum(r - 1, 0)
    edge = smoothstep(1.08, 0.78, np.hypot(x, y))  # glow fades out before the icon's square edge
    corona = (0.95 * np.exp(-out / 0.22) + 0.5 * np.exp(-out / 0.45) * rays + 0.4 * np.exp(-out / 0.9) * streamers) * (~disk & ~moon) * edge * totality
    fire = 0.45 * np.exp(-out / 0.25) * ~disk * edge * (float(smoothstep(0.55, 0.7, covered)) if annular else 0.0)
    flash = 0.0 if annular else float(smoothstep(0.8, 0.96, covered)) * (1 - totality)
    bead = np.exp(-((sx + dx) ** 2 + (sy + dy) ** 2) / 0.09) * flash
    color = (photosphere + fire)[..., None] * SUNLIGHT + corona[..., None] * CORONA + bead[..., None] * DIAMOND
    alpha = np.clip(disk + moon * totality + corona + fire + bead, 0, 1)
    return bin_icon(color, alpha)


def sky_axes(state, m):
    """Right and up on the sky around a direction, with up toward the sign's zenith."""
    zenith = state.observer if state.observer is not None else ZENITH
    up = zenith - (zenith @ m) * m
    up = normalize(up if np.linalg.norm(up) > 1e-6 else MOON_POLE - (MOON_POLE @ m) * m)
    return np.cross(m, up), up


def bin_icon(color, alpha):
    """Average a supersampled icon (color premultiplied by alpha) down to (rgb, alpha) at ICON_SIZE pixels."""
    k = ICON_SUPERSAMPLE
    coverage = alpha.reshape(ICON_SIZE, k, ICON_SIZE, k).mean(axis=(1, 3))
    rgb = color.reshape(ICON_SIZE, k, ICON_SIZE, k, 3).mean(axis=(1, 3)) / np.maximum(coverage, 1e-6)[..., None]
    return rgb, coverage.astype(np.float32)


def letterbox(frame, amount):
    """Cinema bars closing in from the top and bottom edges."""
    if amount <= 0:
        return
    depth = 2.0 * amount
    rows = int(depth)
    if rows:
        frame[:rows] = 0
        frame[HEIGHT - rows :] = 0
    if depth - rows > 0:
        frame[rows] *= 1 - (depth - rows)
        frame[HEIGHT - 1 - rows] *= 1 - (depth - rows)


def draw_tellurion_text(layer, frame, program, moment, state):
    """Beside the tellurion: the Moon as it looks tonight, its phase's name and a card underneath."""
    local = moment.progress
    alpha = min(1.0, local / 0.6) * card_alpha(local, moment.part_length, 0.5)
    if alpha <= 0:
        return
    left, right = TELLURION_TEXT
    columns = np.arange(WIDTH)
    zone = smoothstep(left - 5, left + 1, columns) * smoothstep(right + 4, right - 2, columns)
    frame *= 1 - 0.5 * alpha * zone[None, :, None]
    phase = (program.phase + moment.sweep) % 360
    days = moment.sweep / 360 * SYNODIC_MONTH
    umbral, penumbral = lunar_eclipse(state.moon_direction, state.positions["earth"])
    solar = solar_eclipse(state.moon_direction, state.positions["earth"])
    syzygy = None
    if umbral > 0.01 or penumbral > 0.05:
        words = ("LUNAR", "ECLIPSE") if umbral > 0.01 else ("PENUMBRAL", "ECLIPSE")
        syzygy = nearest_syzygy(program, 2, days)
    elif solar > 0.05:
        words = ("SOLAR", "ECLIPSE")
        syzygy = nearest_syzygy(program, 0, days)
    else:
        words = phase_words(phase)
    if words[0] == "SOLAR":
        rgb, coverage = eclipsed_sun_icon(state, syzygy[2] if syzygy is not None else MOON_SUN_RATIO)
    else:
        rgb, coverage = moon_icon(state)
    layer.paint(rgb, coverage * alpha, left, 4)
    last = moment.part == len(TELLURION) - 1
    sweeping = moment.sweep > 0 or (last and SWEEP_START <= local < program.sweep_end + 0.4)
    reveal = None if sweeping else local - 0.1
    layer.text(FONT_LINE, left + 18, 10, words[0], LUNAR_PALE, alpha, reveal=reveal, seed=3)
    layer.text(FONT_LINE, left + 18, 19, words[1], LUNAR_PALE, alpha, reveal=None if reveal is None else reveal - 0.1, seed=5)
    if sweeping:
        if syzygy is not None:
            line = syzygy[1].astimezone(program.sky.zone).strftime("%b %-d").upper()
        else:
            line = f"+{days_text(days)}" if days >= 0.5 else "TODAY"
        layer.text(FONT_LINE, left + 1, 30, line, BRASS, alpha)
        return
    start = program.sweep_end + 0.4 if last else 0.7
    if local < start:
        return
    k = int((local - start) // LUNAR_CARD_SECONDS)
    cards = program.lunar_cards
    card = cards[(k + moment.part * 3) % len(cards)]
    within = local - start - k * LUNAR_CARD_SECONDS
    a = alpha * card_alpha(within, LUNAR_CARD_SECONDS - 0.15)
    layer.text(FONT_LINE, left + 1, 30, card, BRASS, a, reveal=within, seed=k + 11)


def nearest_syzygy(program, kind, days):
    """The real new (0) or full (2) moon, as (kind, time, Moon-to-Sun size ratio), nearest the time-lapse's
    moment. The sweep runs the Moon at its mean pace, so its own day count can be a day out at an eclipse."""
    target = program.when + timedelta(days=days)
    near = [syzygy for syzygy in program.syzygies if syzygy[0] == kind and abs((syzygy[1] - target).total_seconds()) < 3 * 86400]
    return near[0] if near else None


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
        caption = "TODAY" if moment.days == 0 else f"+{days_text(moment.days)}"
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
    state = replace(tour.state, arms=arms, focus=focus, spotlight=moment.spotlight)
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


STOP_KEYS = (*ITINERARY, LUNAR)  # what the web UI can ask for, by index in shared_space_stop


def take_request():
    stop = shared_config.shared_space_stop.value
    if stop < 0:
        return None
    shared_config.shared_space_stop.value = -1
    return STOP_KEYS[stop] if stop < len(STOP_KEYS) else None


def next_program(sky, request, program, seconds, military, visit):
    """What a request, or the end of a tour, leads to: the camera flies on from wherever it is."""
    here = program.at(min(seconds, program.duration))
    crank = program.crank_source
    now = psclock.now(UTC)
    if request == LUNAR:
        upcoming = LunarProgram(sky, now, military, here.camera, here.stop, here.spotlight)
    elif request is not None:
        upcoming = Tour(sky, now, military, visit, request, here.camera, here.stop)
        upcoming.origin_spotlight = here.spotlight
    else:
        upcoming = Tour(sky, now, military, visit)
    if request is not None and here.days > 0 and crank is not None:
        upcoming.unwind = (crank, here.days)
    return upcoming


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
            for width in (32, 64, 128, 256):
                sb.texture_level(key, width)  # every size now, rather than a stall the first time a body grows
        military = shared_config.CONF.get("MILITARY_TIME", "false").lower() == "true"
        visit = 0
        first = take_request()
        if first is None:
            first = LUNAR if shared_config.shared_space_view.value == 1 else ORRERY
        shared_config.shared_space_view.value = int(first == LUNAR)
        program = LunarProgram(sky, psclock.now(UTC), military) if first == LUNAR else Tour(sky, psclock.now(UTC), military, visit, first)
        start = deadline = time.monotonic()
        previous = None
        while shared_config.shared_mode.value == DisplayMode.SPACE.value:
            seconds = time.monotonic() - start
            request = take_request()
            if request == LUNAR and isinstance(program, LunarProgram):
                request = None  # already there
            if request is not None or seconds >= program.duration:
                visit += 1
                program = next_program(sky, request, program, seconds, military, visit)
                if request is not None:
                    shared_config.shared_space_view.value = int(request == LUNAR)
                start, seconds, previous = time.monotonic(), 0.0, None
            moment = program.at(seconds)
            sign.canvas.SetImage(program.render(moment, seconds, previous, zone))
            sign.canvas = sign.matrix.SwapOnVSync(sign.canvas)
            previous = moment.camera
            program.prefetch(moment)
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
