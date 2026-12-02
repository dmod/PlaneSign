"""Renderer for Space mode's orrery tour.

The model is an orrery, not a scale model: each planet sits in its true heliocentric direction, but orbit
radii are compressed (space_bodies.track_radius) and the bodies are drawn far larger than life. Directions
stay real, so phases, sunlit hemispheres and ring tilts are correct for wherever the camera is.

World coordinates are ecliptic J2000 in model units, with z toward ecliptic north and the Sun at the origin.
A frame is built in float arrays: stars fixed on the celestial sphere and the Sun's corona as the
background; ray-cast spheres composited far to near into a depth buffer; then orbit tracks, orrery arms,
asteroids and distant planets as anti-aliased points, each depth-tested against the spheres.

The Pi renders this at about 20 fps only because every step works on whole arrays: keep per-frame Python
loops to a handful of iterations, and prefer one batched projection to many small ones.
"""

import math
from dataclasses import dataclass, field
from functools import cache, cached_property

import numpy as np
import space_bodies as sb

WIDTH, HEIGHT = 128, 32
CENTER_X, CENTER_Y = (WIDTH - 1) / 2, (HEIGHT - 1) / 2
UP = np.array((0.0, 0.0, 1.0))
PIXEL_Y, PIXEL_X = np.mgrid[0:HEIGHT, 0:WIDTH].astype(np.float32)

SUN_CORE = np.array((255, 216, 120), np.float32)
SUN_LIMB = np.array((236, 84, 8), np.float32)
SUN_GLOW = np.array((255, 104, 20), np.float32)
SUNSPOT = np.array((120, 40, 8), np.float32)
PROMINENCE = np.array((255, 70, 36), np.float32)
FLARE = np.array((255, 150, 70), np.float32)
BRASS = np.array((168, 116, 48), np.float32)
BRASS_GLINT = np.array((255, 228, 168), np.float32)
TRACK = np.array((46, 36, 22), np.float32)
ROCK = np.array((150, 132, 112), np.float32)
GLOW_FLOOR = 0.025  # glow strength at which the corona stops; see _corona
BLACK_FLOOR = 3.0  # values this faint are switched off entirely, so space stays black on the panel
# Planets (not moons) never shrink below this on screen; the radius floor tells them apart from moons
MIN_PLANET_PIXELS = 1.35
MIN_PLANET_RADIUS = 0.04
CITY_LIGHT = np.array((255, 178, 84), np.float32)
OCEAN_GLINT = np.array((255, 236, 200), np.float32)
CLOUD = np.array((242, 246, 255), np.float32)
SUNRISE_AIR = np.array((255, 150, 90), np.float32)
BEAM = np.array((255, 176, 84), np.float32)
# The tellurion's foreground, saturated so it stands out against deep black: the Moon's orbit as a neon ring (deep
# blue, cyan in its trail, white hot just behind the Moon), gold phase ticks and arm, and Earth's trail
RING = np.array((26, 70, 230), np.float32)
RING_TRAIL = np.array((30, 190, 255), np.float32)
RING_HOT = np.array((190, 250, 255), np.float32)
TICK = np.array((255, 178, 40), np.float32)
GOLD = np.array((255, 160, 30), np.float32)
EARTH_TRAIL = np.array((30, 150, 255), np.float32)


def normalize(v):
    """Unit vectors along the last axis."""
    return v / np.linalg.norm(v, axis=-1, keepdims=True)


def unit(v):
    return v / math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])


def cross(a, b):
    """Cross product of two 3-vectors; np.cross costs ten times as much for a single pair."""
    return np.array((a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]))


def smoothstep(edge0, edge1, x):
    t = np.clip((x - edge0) / (edge1 - edge0), 0.0, 1.0)
    return t * t * (3 - 2 * t)


# The tellurion enlarges Earth and the Moon and draws the Moon in closer, so all three bodies, the Moon's
# whole orbit and its phase read on a 32-pixel panel
SPOT_EARTH_RADIUS, SPOT_MOON_RADIUS, SPOT_MOON_DISTANCE = 0.10, 0.047, 0.22
MOON_POLE = sb.ecliptic_direction(269.9949, 66.5392)


def earth_radius(state):
    return sb.BODIES["earth"].radius + (SPOT_EARTH_RADIUS - sb.BODIES["earth"].radius) * state.spotlight


def moon_size(state):
    """The Moon's radius and its distance from Earth's center, in model units."""
    moon = sb.BODIES["earth"].moons[0]
    return moon.radius + (SPOT_MOON_RADIUS - moon.radius) * state.spotlight, moon.distance + (SPOT_MOON_DISTANCE - moon.distance) * state.spotlight


def disk_overlap(r1, r2, d):
    """Area where two circles of radii r1 and r2, with centers d apart, overlap."""
    d = np.maximum(d, 1e-9)
    c1 = np.clip((d * d + r1 * r1 - r2 * r2) / (2 * d * r1), -1, 1)
    c2 = np.clip((d * d + r2 * r2 - r1 * r1) / (2 * d * r2), -1, 1)
    k = np.sqrt(np.maximum((-d + r1 + r2) * (d + r1 - r2) * (d - r1 + r2) * (d + r1 + r2), 0))
    partial = r1 * r1 * np.arccos(c1) + r2 * r2 * np.arccos(c2) - 0.5 * k
    inside = math.pi * np.minimum(r1, r2) ** 2
    return np.where(d >= r1 + r2, 0.0, np.where(d <= np.abs(r1 - r2), inside, partial))


# Typical angular radii (radians) of Earth's shadow where the Moon crosses it, and of the Moon itself
UMBRA, PENUMBRA, MOON_DISK = 0.0122, 0.0215, 0.0045


def _scalar(values):
    return float(values) if np.ndim(values) == 0 else values


def lunar_eclipse(moon_direction, earth):
    """Share of the Moon inside Earth's real umbra and penumbra, from the Moon's true direction (or rows of them).

    The model's own shadows are far too wide to judge eclipses by: drawn to scale, the Moon would be 60 Earth radii
    out, and Earth's shadow only catches it on the rare full moons near the Moon's nodes.
    """
    angle = np.arccos(np.clip(moon_direction @ unit(earth), -1.0, 1.0))
    area = math.pi * MOON_DISK * MOON_DISK
    return _scalar(disk_overlap(MOON_DISK, UMBRA, angle) / area), _scalar(disk_overlap(MOON_DISK, PENUMBRA, angle) / area)


# Largest Sun-Moon separation, seen from Earth's center, at which the Moon's shadow still touches Earth, and
# below which its umbra (or antumbra) does too, making the eclipse total (or annular) somewhere: Earth's radius
# over the Moon's distance
SOLAR_LIMIT, CENTRAL_LIMIT = 0.0258, 0.0166


def solar_eclipse(moon_direction, earth):
    """How squarely the Moon's real shadow falls on Earth: 0 without a solar eclipse, 1 for a central one."""
    angle = np.arccos(np.clip(moon_direction @ -unit(earth), -1.0, 1.0))
    return _scalar(smoothstep(SOLAR_LIMIT, SOLAR_LIMIT * 0.35, angle))


def sun_visible(points, occluders):
    """Share of the Sun's disk each point sees past the occluding spheres: 0 in an umbra, between in a penumbra.

    The Sun is drawn hundreds of times larger than life, so shadows have broad penumbras, like a textbook diagram.
    """
    to_sun = -points
    d_sun = np.sqrt((to_sun * to_sun).sum(-1))
    a = np.arcsin(np.clip(sb.SUN.radius / d_sun, 0, 1))
    visible = np.ones(points.shape[:-1])
    for center, radius in occluders:
        rel = center - points
        d_occ = np.sqrt((rel * rel).sum(-1))
        b = np.arcsin(np.clip(radius / np.maximum(d_occ, radius), 0, 1))
        cos_sep = (to_sun * rel).sum(-1) / np.maximum(d_sun * d_occ, 1e-12)
        between = (cos_sep > 0) & (d_occ < d_sun)
        covered = disk_overlap(a, b, np.arccos(np.clip(cos_sep, -1, 1))) / (math.pi * a * a)
        visible = visible * (1 - np.where(between, np.clip(covered, 0, 1), 0.0))
    return visible


@dataclass(frozen=True)
class Camera:
    eye: np.ndarray
    target: np.ndarray
    focal: float = 110.0  # pixels: 60 degrees across the panel
    center_x: float = CENTER_X  # column the optical axis lands on; moving it frames a subject off center
    up: np.ndarray | None = None  # world direction that points up the panel; None keeps ecliptic north up

    @cached_property
    def axes(self):
        """Rows: right, up, forward."""
        forward = unit(self.target - self.eye)
        right = cross(forward, UP if self.up is None else self.up)
        length = math.sqrt(right @ right)
        right = right / length if length > 1e-6 else np.array((1.0, 0.0, 0.0))
        return np.stack((right, cross(right, forward), forward))

    def project(self, points):
        """Screen x, y (pixel centers at whole numbers) and depth along the view axis."""
        view = (points - self.eye) @ self.axes.T
        z = view[..., 2]
        safe = np.where(z > 1e-6, z, np.nan)
        return self.center_x + self.focal * view[..., 0] / safe, CENTER_Y - self.focal * view[..., 1] / safe, z

    def rays(self, x, y):
        right, up, forward = self.axes
        d = forward + ((x - self.center_x) / self.focal)[..., None] * right + ((CENTER_Y - y) / self.focal)[..., None] * up
        return normalize(d)


@dataclass
class SceneState:
    """Everything that places the bodies; the renderer adds only decorative motion from elapsed."""

    positions: dict  # body key -> model position
    normals: dict  # planet key -> unit normal of its orbit
    earth_axes: tuple  # (prime meridian, pole) world vectors: Earth's real orientation
    moon_direction: np.ndarray  # Earth to the Moon, unit vector
    observer: np.ndarray | None  # the sign's place on Earth, unit vector in the world frame
    days: float = 0.0  # model days past the epoch of the asteroid belt's positions
    arms: float = 1.0  # brightness of the orrery's brass arms
    focus: dict = field(default_factory=dict)  # body key -> brightness of its own arm and post, over arms
    # 0 shows the orrery; 1 the tellurion: only the Sun, Earth and Moon, with Earth and Moon enlarged
    spotlight: float = 0.0
    moon_normal: np.ndarray | None = None  # pole of the Moon's orbit around Earth


# --- Points -----------------------------------------------------------------------------------------------


class Points:
    """Anti-aliased points gathered over a frame and splatted with one bincount per channel.

    Points carry RGB, or premultiplied RGBA when they must cover what is behind them rather than add light.
    """

    def __init__(self, channels=3):
        self.channels = channels
        self.parts = []

    def add(self, x, y, rgb, depth=None):
        if len(x):
            self.parts.append((x, y, rgb, np.full(len(x), -np.inf) if depth is None else depth))

    def render(self, zbuf=None, sharpness=0.0):
        out = np.zeros((HEIGHT * WIDTH, self.channels), np.float32)
        if not self.parts:
            return out.reshape(HEIGHT, WIDTH, self.channels)
        x, y, rgb, depth = (np.concatenate(column) for column in zip(*self.parts))
        keep = np.isfinite(x) & np.isfinite(y) & (x > -1) & (x < WIDTH) & (y > -1) & (y < HEIGHT)
        x, y, rgb, depth = x[keep], y[keep], rgb[keep], depth[keep]
        x0, y0 = np.floor(x), np.floor(y)
        fx, fy = x - x0, y - y0
        # Pull weight toward the nearest pixel so still points stay crisp; past 1, pull again, so points sit
        # almost wholly in one pixel and split only briefly as they cross into the next
        while sharpness > 0:
            pull = min(sharpness, 1.0)
            fx = fx + pull * (fx * fx * (3 - 2 * fx) - fx)
            fy = fy + pull * (fy * fy * (3 - 2 * fy) - fy)
            sharpness -= 1
        xi, yi = x0.astype(np.int64), y0.astype(np.int64)
        taps_x = np.concatenate((xi, xi + 1, xi, xi + 1))
        taps_y = np.concatenate((yi, yi, yi + 1, yi + 1))
        weight = np.concatenate(((1 - fx) * (1 - fy), fx * (1 - fy), (1 - fx) * fy, fx * fy))
        valid = (taps_x >= 0) & (taps_x < WIDTH) & (taps_y >= 0) & (taps_y < HEIGHT)
        index = np.where(valid, taps_y * WIDTH + taps_x, 0)
        if zbuf is not None:
            valid &= np.tile(depth, 4) < zbuf.ravel()[index]
        index = index[valid]
        weight = weight[valid]
        rgb = np.tile(rgb, (4, 1))[valid]
        for channel in range(self.channels):
            out[:, channel] = np.bincount(index, weights=weight * rgb[:, channel], minlength=HEIGHT * WIDTH)
        return out.reshape(HEIGHT, WIDTH, self.channels)


def _refine(camera, coarse, params, density=1.4, cap=400):
    """Resample polylines about 1/density pixel apart on screen, wherever they are on screen.

    coarse holds K polylines of world points (K, N, 3) at parameters params (K, N). Returns, per fine
    sample, its polyline, its parameter and the screen length it stands for.
    """
    x, y, z = camera.project(coarse)
    with np.errstate(invalid="ignore"):
        x0, x1, y0, y1 = x[:, :-1], x[:, 1:], y[:, :-1], y[:, 1:]
        visible = (z[:, :-1] > 1e-3) & (z[:, 1:] > 1e-3)
        visible &= (np.fmax(x0, x1) > -2) & (np.fmin(x0, x1) < WIDTH + 1) & (np.fmax(y0, y1) > -2) & (np.fmin(y0, y1) < HEIGHT + 1)
        length = np.where(visible, np.hypot(x1 - x0, y1 - y0), 0.0).ravel()
    counts = np.minimum(np.ceil(length * density), cap).astype(np.int64)
    total = int(counts.sum())
    if total == 0:
        return np.empty(0, np.int64), np.empty(0), np.empty(0)
    segment = np.repeat(np.arange(len(counts)), counts)
    step = np.arange(total) - np.repeat(np.cumsum(counts) - counts, counts)
    start = params[:, :-1].ravel()[segment]
    span = (params[:, 1:] - params[:, :-1]).ravel()[segment]
    fine = start + (step + 0.5) / counts[segment] * span
    return segment // (coarse.shape[1] - 1), fine, (length / np.maximum(counts, 1))[segment]


def _depth_cue(camera, depth):
    focus = math.dist(camera.target, camera.eye)
    return np.clip(focus / np.maximum(depth, 1e-3), 0.3, 1.7)


# --- Stars ------------------------------------------------------------------------------------------------


def _star_catalog():
    rng = np.random.default_rng(1977)  # the Voyagers' launch year
    field_stars = normalize(rng.normal(size=(2600, 3)))
    # The Milky Way, along the real galactic plane and densest toward the galactic center
    pole = sb.ecliptic_direction(192.85948, 27.12825)
    center = sb.ecliptic_direction(266.405, -28.93617)
    e1 = unit(center - pole * (center @ pole))
    e2 = cross(pole, e1)
    lon = rng.vonmises(0, 0.5, 3400)
    lat = rng.normal(0, np.radians(4.5), 3400) * (1.3 - 0.5 * np.cos(lon))
    band = np.cos(lat)[:, None] * (np.cos(lon)[:, None] * e1 + np.sin(lon)[:, None] * e2) + np.sin(lat)[:, None] * pole
    directions = np.vstack((field_stars, band))
    brightness = np.concatenate((10 + 235 * rng.uniform(0, 1, len(field_stars)) ** 7, 7 + 46 * rng.uniform(0, 1, len(band)) ** 3))
    tints = np.array(((1, 1, 1), (0.74, 0.86, 1), (1, 0.86, 0.66), (1, 0.7, 0.5)))
    tint = tints[rng.choice(4, len(directions), p=(0.5, 0.25, 0.17, 0.08))]
    phase, speed = rng.uniform(0, math.tau, len(directions)), rng.uniform(0.5, 1.6, len(directions))
    # The tellurion's look, drawn from a second generator so the tour's sky stays exactly as it was: fewer of the
    # faint specks, which read as grey dust on the LEDs, and the rest brighter and in saturated color
    vivid = np.random.default_rng(1969)  # Apollo 11
    faint = np.concatenate((brightness[: len(field_stars)] < 30, np.ones(len(band), bool)))
    kept = ~faint | (vivid.uniform(0, 1, len(directions)) < np.where(np.arange(len(directions)) < len(field_stars), 0.4, 0.22))
    bold = np.where(kept, np.concatenate((26 + 1.08 * (brightness[: len(field_stars)] - 10), 22 + 2.6 * (brightness[len(field_stars) :] - 7))), 0)
    return StarField(directions, brightness[:, None] * tint, bold[:, None] * _vivid_tints(vivid, len(directions)), phase, speed, vivid.uniform(0, 1, len(directions)), np.zeros(len(directions), bool))


DEEP_FIELD_COUNT, DEEP_FIELD_REACH = 3600, math.radians(34)


def _deep_field():
    """Extra stars, for the tellurion only, around the south ecliptic pole: its long lens looks down past Earth at
    that patch of sky all year, and would otherwise frame barely a dozen stars."""
    count = DEEP_FIELD_COUNT
    rng = np.random.default_rng(1610)  # Galileo's Starry Messenger
    z = rng.uniform(math.cos(DEEP_FIELD_REACH), 1, count)
    around = rng.uniform(0, math.tau, count)
    ring = np.sqrt(1 - z * z)
    directions = np.stack((ring * np.cos(around), ring * np.sin(around), -z), axis=-1)
    bold = 34 + 221 * rng.uniform(0, 1, count) ** 2.6
    phase, speed = rng.uniform(0, math.tau, count), rng.uniform(0.5, 1.6, count)
    return StarField(directions, np.zeros((count, 3)), bold[:, None] * _vivid_tints(rng, count), phase, speed, rng.uniform(0, 1, count), np.ones(count, bool))


# Saturated star colors, hot blue to cool red with a little cyan and violet, for the tellurion: on the LEDs the
# pale tints of real stars read as grey
VIVID_TINTS = np.array(((90, 150, 255), (150, 192, 255), (70, 220, 255), (236, 242, 255), (255, 208, 100), (255, 146, 56), (255, 84, 64), (214, 116, 255)), np.float32) / 255
VIVID_SHARE = (0.21, 0.19, 0.1, 0.15, 0.15, 0.1, 0.06, 0.04)


def _vivid_tints(rng, count):
    return VIVID_TINTS[rng.choice(len(VIVID_TINTS), count, p=VIVID_SHARE)]


@dataclass(frozen=True)
class StarField:
    directions: np.ndarray
    pale: np.ndarray  # the orrery's color and brightness
    vivid: np.ndarray  # the tellurion's
    phase: np.ndarray
    speed: np.ndarray
    seed: np.ndarray  # 0 to 1, sets the rhythm of the star's flashes
    deep: np.ndarray  # stars of the deep field, which fade out as the lens widens

    def __getitem__(self, keep):
        return StarField(*(getattr(self, name)[keep] for name in self.__dataclass_fields__))

    def __add__(self, other):
        return StarField(*(np.concatenate((getattr(self, name), getattr(other, name))) for name in self.__dataclass_fields__))


STARS = _star_catalog()
ALL_STARS = STARS + _deep_field()
# A flash lasts FLASH_SECONDS, and a star flashes in FLASH_CHANCE of its beats when seen through FLASH_LENS, the
# tellurion's long lens from above, where about a hundred stars fill the frame. A wider lens takes in many more
# stars, so each flashes proportionally less often and the sky never turns to glitter.
FLASH_SECONDS, FLASH_CHANCE, FLASH_LENS = 1.0, 0.6, 360.0


def draw_stars(points, camera, elapsed, previous=None, vivid=0.0):
    """The sky. vivid, 0 to 1, turns it into the tellurion's: brighter, saturated, deeper and flashing."""
    stars = ALL_STARS if vivid > 0 else STARS
    view = stars.directions @ camera.axes.T
    z = view[:, 2]
    with np.errstate(divide="ignore", invalid="ignore"):
        x = camera.center_x + camera.focal * view[:, 0] / z
        y = CENTER_Y - camera.focal * view[:, 1] / z
    on = (z > 0.2) & (x > -2) & (x < WIDTH + 1) & (y > -2) & (y < HEIGHT + 1)
    stars, x, y = stars[on], x[on], y[on]
    presence = None
    if vivid > 0:
        presence = vivid * np.where(stars.deep, float(smoothstep(150, 320, camera.focal)), 1.0)
        color = stars.pale * (1 - vivid) * (0.8 + 0.2 * np.sin(stars.phase + elapsed * stars.speed))[:, None]
        color = color + stars.vivid * (presence * (0.72 + 0.28 * np.sin(stars.phase + elapsed * stars.speed * 1.7)))[:, None]
    else:
        color = stars.pale * (0.8 + 0.2 * np.sin(stars.phase + elapsed * stars.speed))[:, None]
    if previous is not None:
        # Streak stars across the path they swept since the last frame, so fast pans read as motion
        pview = stars.directions @ previous.axes.T
        pz = np.maximum(pview[:, 2], 0.2)
        px = previous.center_x + previous.focal * pview[:, 0] / pz
        py = CENTER_Y - previous.focal * pview[:, 1] / pz
        steps = np.clip(np.ceil(np.hypot(x - px, y - py)), 1, 14).astype(np.int64)
        if steps.max() > 1:
            star = np.repeat(np.arange(len(x)), steps)
            f = (np.arange(steps.sum()) - np.repeat(np.cumsum(steps) - steps, steps)) / steps[star]
            sx = x[star] + (px[star] - x[star]) * f
            sy = y[star] + (py[star] - y[star]) * f
            fade = (1 - f) ** 1.5 / np.sqrt(steps[star])
            points.add(sx, sy, color[star] * fade[:, None])
            return
    points.add(x, y, color)
    if presence is not None:
        # The brightest wear a faint cross even at rest, the sky's jewels
        jewel = color.max(axis=1) > 150
        if jewel.any():
            glint = color[jewel] * (0.22 * smoothstep(150, 230, color[jewel].max(axis=1)))[:, None]
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                points.add(x[jewel] + dx, y[jewel] + dy, glint)
        _star_flashes(points, stars, x, y, presence, elapsed, FLASH_CHANCE * min(1.0, camera.focal / FLASH_LENS))


def _star_flashes(points, stars, x, y, presence, elapsed, chance):
    """Now and then a star flares, white hot, and throws out a four-pointed glint in its own color.

    Each star keeps its own rhythm, and whether it flares in a given beat comes from a hash of the beat, so the
    flashes fall irregularly but every frame of a moment draws the same ones.
    """
    seed = stars.seed
    period = 9.0 + 14.0 * seed
    shifted = elapsed + 97.0 * seed
    beat = np.floor(shifted / period)
    roll = np.sin(seed * 12.9898 + beat * 78.233) * 43758.5453
    roll -= np.floor(roll)
    start = (roll * 7.77 % 1.0) * (period - FLASH_SECONDS)
    age = shifted - beat * period - start
    lit = (roll < chance) & (age > 0) & (age < FLASH_SECONDS) & (presence > 0.01)
    if not lit.any():
        return
    age, x, y = age[lit], np.round(x[lit]), np.round(y[lit])  # whole pixels, so the glint's arms stay one pixel wide
    tint = stars.vivid[lit] / np.maximum(stars.vivid[lit].max(axis=1, keepdims=True), 1e-6)
    glow = smoothstep(0.0, 0.05, age) * np.exp(-age / 0.28) * presence[lit]
    points.add(x, y, (0.4 * tint + 0.6) * (330 * glow)[:, None])  # overdriven, so the core burns white
    # Arms reach up to four pixels at the height of the flash and draw back in as it fades; a soft square of
    # light fills the corners between them
    reach = 1.2 + 3.3 * glow
    weight = np.clip(1 - ARM_STEPS[None, :] / (reach[:, None] + 0.5), 0, 1) ** 1.2 * glow[:, None]
    weight = np.concatenate((np.repeat(weight, 4, axis=1), np.repeat(0.25 * glow[:, None], 4, axis=1)), axis=1)
    points.add((x[:, None] + GLINT_OFFSETS[:, 0]).ravel(), (y[:, None] + GLINT_OFFSETS[:, 1]).ravel(), (tint[:, None, :] * (255 * weight)[..., None]).reshape(-1, 3))


ARM_STEPS = np.arange(1, 5, dtype=np.float32)
GLINT_OFFSETS = np.array([(dx * k, dy * k) for k in ARM_STEPS for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1))] + [(1, 1), (1, -1), (-1, 1), (-1, -1)], np.float32)


# --- Spheres ----------------------------------------------------------------------------------------------


def _footprint(camera, center, radius):
    """Screen center, radius and the half-size of the box that holds a sphere, or None if it is not in front."""
    distance = math.dist(center, camera.eye)
    if distance <= radius * 1.02:
        return None
    sx, sy, z = camera.project(center)
    if not z > 1e-3:
        return None
    screen_radius = camera.focal * radius / math.sqrt(distance * distance - radius * radius)
    off_axis = math.hypot(sx - camera.center_x, sy - CENTER_Y) / camera.focal
    return float(sx), float(sy), screen_radius, screen_radius * (1 + off_axis * off_axis) + 1.5


@cache
def _spin_frame(key):
    pole = sb.BODIES[key].pole_vector
    reference = unit(cross(UP if abs(pole[2]) < 0.99 else np.array((1.0, 0.0, 0.0)), pole))
    return pole, reference, cross(pole, reference)


def _body_axes(body, state, elapsed):
    """Rows: prime meridian, east and pole of a body as world vectors at this moment."""
    if body.key == "earth":
        meridian, pole = state.earth_axes
    else:
        pole, reference, quarter = _spin_frame(body.key)
        angle = math.tau * elapsed / body.spin
        meridian = reference * math.cos(angle) + quarter * math.sin(angle)
    return np.stack((meridian, cross(pole, meridian), pole))


def _level(screen_radius):
    """Texture width for a disk: about one texel per pixel across its middle."""
    return 1 << max(5, math.ceil(math.log2(max(1.0, 1.2 * math.tau * screen_radius))))


def _lookup(tex, local, lon_shift=0.0):
    height, width = tex.shape[:2]
    lat = np.arcsin(np.clip(local[:, 2], -1, 1))
    lon = np.arctan2(local[:, 1], local[:, 0]) - lon_shift
    row = np.clip(((0.5 - lat / math.pi) * height).astype(np.int64), 0, height - 1)
    column = ((lon / math.tau) % 1 * width).astype(np.int64) % width
    return tex[row, column]


def _daylight(mu0):
    """Diffuse light with a soft terminator; the lit side stays bright to the edge so crescents read on LEDs."""
    return smoothstep(-0.07, 0.2, mu0) * (0.2 + 0.8 * np.clip(mu0, 0, 1) ** 0.8)


def _shade_sun(normal, view, elapsed, screen_radius):
    local = normal @ _body_axes(sb.SUN, None, elapsed).T
    surface = sb.texture_level("sun", _level(screen_radius))
    granules, spots, faculae = _lookup(surface, local).T
    # A second, slowly drifting sample of the granulation keeps the surface boiling
    churn = _lookup(surface, local[:, [1, 2, 0]], elapsed * 0.05)[:, 0]
    mu = np.clip((normal * view).sum(-1), 0, 1)
    rgb = SUN_LIMB + (SUN_CORE - SUN_LIMB) * (mu**0.7)[:, None]
    rgb = rgb * (0.86 + 0.14 * (granules + churn) + 0.2 * faculae * (1 - mu) ** 2)[:, None]
    # Sunspots: a dark red-brown umbra, not a hole
    return rgb + (SUNSPOT - rgb) * (0.85 * spots)[:, None]


def _moon_shadows(surface, light, moons):
    """How much sunlight reaches each surface point past the planet's moons: their shadows cross its face."""
    lit = np.ones(len(surface))
    for center, radius in moons:
        rel = surface - center
        along = rel @ light
        miss = np.sqrt(np.maximum((rel * rel).sum(1) - along * along, 0))
        lit *= 1 - 0.85 * (along < 0) * smoothstep(radius * 1.25, radius * 0.75, miss)
    return lit


def _shade_planet(body, state, normal, view, light, elapsed, screen_radius, surface=None, moons=()):
    local = normal @ _body_axes(body, state, elapsed).T
    level = _level(screen_radius)
    albedo = _lookup(sb.texture_level(body.key, level), local)
    mu0 = normal @ light
    mu = np.clip((normal * view).sum(-1), 0, 1)
    if not moons or surface is None:
        sunlit = 1.0
    elif body.key == "earth":
        sunlit = sun_visible(surface, moons)  # the Moon's umbra and penumbra, in a real solar eclipse
    else:
        sunlit = _moon_shadows(surface, light, moons)
    day = _daylight(mu0) * sunlit
    rgb = albedo[:, :3]
    if body.key == "earth":
        land = albedo[:, 3]
        clouds = _lookup(sb.texture_level("earth_clouds", level), local, elapsed * 0.004)
        rgb = rgb + (CLOUD - rgb) * (0.9 * clouds)[:, None]
        night = smoothstep(0.04, -0.18, mu0)
        lights = _lookup(sb.texture_level("city_lights", level), local) * night * (1 - 0.7 * clouds)
        half = normalize(light + view)
        glint = (1 - land) * (1 - clouds) * np.clip((normal * half).sum(-1), 0, 1) ** 140 * (mu0 > 0) * sunlit
        shaded = rgb * (day * (0.8 + 0.2 * mu))[:, None] + lights[:, None] * CITY_LIGHT * 0.6 + glint[:, None] * OCEAN_GLINT * 0.55
    elif body.key in ("jupiter", "saturn", "uranus", "neptune"):
        shaded = rgb * (day * (0.45 + 0.55 * mu**0.6))[:, None]
    else:
        shaded = rgb * (day * (0.75 + 0.25 * mu))[:, None]
    shaded = shaded + rgb * 0.025  # a hint of the night side against black space
    if body.atmosphere is not None:
        rim = (1 - mu) ** 3 * smoothstep(-0.3, 0.35, mu0)
        # Seen against the Sun, the air at the limb glows with forward-scattered light
        backlit = np.clip(-(view @ light), 0, 1) ** 3 * (1 - mu) ** 4
        shaded = shaded + np.asarray(body.atmosphere, np.float32) * (0.85 * rim)[:, None] + SUNRISE_AIR * (1.3 * backlit)[:, None]
    return shaded


@cache
def _ring_profile(key):
    """Running integrals of a ring system's opacity and opacity-weighted color over radius (in planet radii),
    so any radial span can be averaged in constant time: rings stay smooth whatever their size on screen."""
    if key == "saturn":
        r, alpha, color = sb.saturn_ring_profile()
    else:
        r = np.linspace(1.1, 2.35, 512)
        # Far brighter than Uranus's sooty real rings: drawn as infrared telescopes show them
        alpha = 0.95 * np.exp(-(((r - 2.0) / 0.035) ** 2)) + 0.4 * np.exp(-(((r - 1.78) / 0.025) ** 2))
        color = np.tile(np.array((214, 228, 238), float), (len(r), 1))
    step = r[1] - r[0]
    table = np.vstack((np.zeros((1, 4)), np.cumsum(np.column_stack((alpha, alpha[:, None] * color)), axis=0) * step))
    return r[0] - step / 2, step, table


def _ring_average(key, rr, width):
    """Mean opacity and color of the rings over [rr - width / 2, rr + width / 2], in planet radii."""
    start, step, table = _ring_profile(key)
    n = len(table) - 1
    rr = np.nan_to_num(rr, nan=1e3, posinf=1e3, neginf=1e3)
    width = np.broadcast_to(np.maximum(width, step), rr.shape)

    def at(f):
        i = np.minimum(f.astype(np.int64), n - 1)
        w = (f - i)[:, None]
        return table[i] * (1 - w) + table[i + 1] * w

    sums = (at(np.clip((rr + width / 2 - start) / step, 0, n)) - at(np.clip((rr - width / 2 - start) / step, 0, n))) / width[:, None]
    return sums[:, 0], sums[:, 1:] / np.maximum(sums[:, :1], 1e-6)


def _rings_hit(key, center, radius, light, pole, camera, rays):
    """Opacity and lit color where rays cross a planet's ring plane, with the ring distance along each ray."""
    eye = camera.eye
    denom = rays @ pole
    with np.errstate(divide="ignore", invalid="ignore"):
        t = -((eye - center) @ pole) / denom
    rel = eye - center + t[:, None] * rays
    rr = np.sqrt((rel * rel).sum(1)) / radius
    # A pixel covers more of the ring plane the more obliquely it is seen
    footprint = np.abs(t) / camera.focal / radius / np.sqrt(np.maximum(np.abs(denom), 0.02))
    alpha, color = _ring_average(key, rr, footprint)
    alpha = np.where(t > 0, alpha, 0.0)
    # The face toward the Sun is lit; from the other side only light leaking through the gaps shows
    sun_side = light @ pole
    brightness = np.where(np.sign(sun_side) == np.sign(-denom), 0.3 + 0.7 * abs(sun_side) ** 0.3, 1.6 * (1 - alpha))
    along = rel @ light
    beside = rel - along[:, None] * light
    shadow = (along < 0) & ((beside * beside).sum(1) < radius * radius)
    brightness = np.where(shadow, 0.06, brightness)
    return alpha, color * brightness[:, None], t


def _ring_shadow(key, center, radius, light, pole, surface):
    with np.errstate(divide="ignore", invalid="ignore"):
        s = -((surface - center) @ pole) / (light @ pole)
    rel = surface + s[:, None] * light - center
    alpha, _ = _ring_average(key, np.sqrt((rel * rel).sum(1)) / radius, 0.02)
    return np.where(s > 0, 1 - 0.85 * alpha, 1.0)


def _disc_samples(count=6):
    """A grid of points filling the unit disk, as (right, up) offsets, for spheres too small to ray cast."""
    g = (np.arange(count) + 0.5) / count * 2 - 1
    u, v = np.meshgrid(g, g)
    inside = u * u + v * v < 1
    return u[inside], v[inside]


DISC_U, DISC_V = _disc_samples()
DISC_W = np.sqrt(np.clip(1 - DISC_U**2 - DISC_V**2, 0, 1))


def _small_sphere(discs, camera, center, footprint, dot, light, opacity=1.0):
    """A disk a few pixels across: shaded samples splatted over its area, cheaper than casting rays."""
    sx, sy, screen_radius, _ = footprint
    right, up, forward = camera.axes
    normal = DISC_U[:, None] * right + DISC_V[:, None] * up - DISC_W[:, None] * forward
    lit = 0.06 + _daylight(normal @ light) if light is not None else np.ones(len(DISC_U))
    area = math.pi * screen_radius * screen_radius / len(DISC_U) * opacity
    rgba = np.column_stack((np.asarray(dot, np.float32)[None, :] * lit[:, None], np.ones(len(DISC_U)))) * area
    discs.add(sx + DISC_U * screen_radius, sy - DISC_V * screen_radius, rgba, np.full(len(DISC_U), (center - camera.eye) @ forward))


def _render_sphere(color, zbuf, camera, center, radius, shade, footprint, rings=None, opacity=1.0):
    """Ray cast one sphere (and its rings) into the frame.

    Large disks take one ray per pixel with exact coverage at the limb; small ones are supersampled,
    since a few pixels must carry their whole crescent.
    """
    sx, sy, screen_radius, extent = footprint
    if rings is not None:
        extent *= 2.45
    x0, x1 = max(0, math.floor(sx - extent)), min(WIDTH, math.ceil(sx + extent) + 1)
    y0, y1 = max(0, math.floor(sy - extent)), min(HEIGHT, math.ceil(sy + extent) + 1)
    if x0 >= x1 or y0 >= y1:
        return
    ss = 1 if screen_radius >= 5 else 2 if screen_radius >= 2 else 3
    offsets = (np.arange(ss) + 0.5) / ss - 0.5
    xs = (np.arange(x0, x1)[:, None] + offsets).ravel()
    ys = (np.arange(y0, y1)[:, None] + offsets).ravel()
    gx, gy = np.meshgrid(xs, ys)
    rays = camera.rays(gx.ravel(), gy.ravel())
    oc = camera.eye - center
    b = rays @ oc
    miss2 = oc @ oc - b * b  # squared distance from the center to each ray
    inside = (miss2 < radius * radius) & (b < 0)
    if ss == 1:
        miss = np.sqrt(np.maximum(miss2, 0))
        coverage = np.clip(0.5 + (radius - miss) * camera.focal / np.maximum(-b, 1e-6), 0, 1) * (b < 0)
    else:
        coverage = inside.astype(np.float32)
    touched = coverage > 0
    # Rays just outside the limb shade the limb point nearest them
    t = np.where(inside, -b - np.sqrt(np.maximum(radius * radius - miss2, 0)), -b)
    rgb = np.zeros((len(rays), 3), np.float32)
    if touched.any():
        surface = camera.eye + t[touched, None] * rays[touched]
        shaded = shade(normalize(surface - center), -rays[touched], screen_radius, surface)
        if rings is not None:
            key, pole, light = rings
            shaded = shaded * _ring_shadow(key, center, radius, light, pole, surface)[:, None]
        rgb[touched] = shaded * coverage[touched, None]
    if rings is not None:
        key, pole, light = rings
        ring_alpha, ring_rgb, ring_t = _rings_hit(key, center, radius, light, pole, camera, rays)
        a = ring_alpha[:, None]
        front = (ring_t < np.where(touched, t, np.inf))[:, None]
        # In front, the ring covers the planet; behind, it shows only where the planet does not
        rgb = np.where(front, ring_rgb * a + rgb * (1 - a), rgb + ring_rgb * a * (1 - coverage[:, None]))
        coverage = np.where(front[:, 0], ring_alpha + coverage * (1 - ring_alpha), coverage + ring_alpha * (1 - coverage))
    depth = np.where(touched & (coverage > 0.5), t * (rays @ camera.axes[2]), np.inf)
    if opacity < 1:
        rgb, coverage = rgb * opacity, coverage * opacity
    h, w = y1 - y0, x1 - x0
    if ss > 1:
        rgb = rgb.reshape(h, ss, w, ss, 3).mean(axis=(1, 3))
        coverage = coverage.reshape(h, ss, w, ss).mean(axis=(1, 3))
        depth = depth.reshape(h, ss, w, ss).min(axis=(1, 3))
    region = color[y0:y1, x0:x1]
    region *= 1 - coverage.reshape(h, w, 1)
    region += rgb.reshape(h, w, 3)
    solid = (coverage.reshape(h, w) > 0.5) & np.isfinite(depth.reshape(h, w))
    np.minimum(zbuf[y0:y1, x0:x1], np.where(solid, depth.reshape(h, w), np.inf), out=zbuf[y0:y1, x0:x1])


@cache
def _moon_orbits(key):
    body = sb.BODIES[key]
    pole = body.pole_vector
    reference = unit(cross(UP, pole))
    orbits = []
    for moon in body.moons:
        normal, u = pole, reference
        if moon.tilt:
            tilt = math.radians(moon.tilt)
            normal = pole * math.cos(tilt) + reference * math.sin(tilt)
            u = unit(cross(normal, cross(reference, normal)))
        orbits.append((moon, u, cross(normal, u)))
    return orbits


def _moon_positions(body, center, state, elapsed):
    """(moon, center, radius) for each of a planet's moons."""
    if body.key == "earth":
        radius, distance = moon_size(state)
        return [(body.moons[0], center + state.moon_direction * distance, radius)]
    placed = []
    for moon, u, v in _moon_orbits(body.key):
        angle = math.radians(moon.phase) + math.tau * elapsed / moon.period
        placed.append((moon, center + moon.distance * (u * math.cos(angle) + v * math.sin(angle)), moon.radius))
    return placed


def _shade_luna(normal, view, screen_radius, moon_center, earth_center, eclipse):
    """Earth's Moon: its near side always faces Earth; earthshine lights its night side, and in Earth's umbra
    it turns the red of every sunset on Earth at once."""
    toward = unit(earth_center - moon_center)
    meridian = unit(toward - MOON_POLE * (toward @ MOON_POLE))
    local = normal @ np.stack((meridian, cross(MOON_POLE, meridian), MOON_POLE)).T
    albedo = _lookup(sb.texture_level("moon", _level(screen_radius)), local)
    light = unit(-moon_center)
    mu0 = normal @ light
    umbral, penumbral = eclipse
    visible = (1 - 0.97 * umbral) * (1 - 0.35 * (penumbral - umbral))
    day = _daylight(mu0) * visible
    # Earth's lit share as seen from the Moon sets how bright earthshine is
    earth_lit = 0.5 + 0.5 * float(unit(-earth_center) @ -toward)
    earthshine = 0.05 * earth_lit * np.clip(normal @ toward, 0, 1)
    blood = umbral * smoothstep(-0.05, 0.3, mu0) * 0.3
    return albedo * (day + earthshine)[:, None] + albedo * blood[:, None] * np.array((1.0, 0.24, 0.12), np.float32)


def _corona(color, footprint, elapsed, exposure=1.0):
    sx, sy, screen_radius, _ = footprint
    reach = 1.2 * screen_radius + 30
    x0, x1 = max(0, math.floor(sx - reach)), min(WIDTH, math.ceil(sx + reach))
    y0, y1 = max(0, math.floor(sy - reach)), min(HEIGHT, math.ceil(sy + reach))
    if x0 >= x1 or y0 >= y1:
        return
    dx, dy = PIXEL_X[y0:y1, x0:x1] - sx, PIXEL_Y[y0:y1, x0:x1] - sy
    r = np.hypot(dx, dy)
    h = np.maximum(r - screen_radius, 0)
    angle = np.arctan2(dy, dx)
    streamers = 1 + 0.4 * np.sin(4 * angle + 0.11 * elapsed) * np.sin(7 * angle - 0.07 * elapsed + 1.3)
    glow = 0.5 * np.exp(-h / (0.12 * screen_radius + 0.8)) + 0.2 * np.exp(-h / (0.5 * screen_radius + 2.5)) * streamers
    # A short anamorphic streak through the Sun, like a cinema lens; it needs the Sun itself in view
    flare = np.exp(-np.abs(dy) / 0.55 - np.abs(dx) / (1.5 * screen_radius + 8)) * 0.16 * exposure * (r > screen_radius)
    # Both end at a floor rather than fading forever: a faint tint across the panel reads as haze on LEDs
    glow = np.maximum(glow - GLOW_FLOOR, 0)
    flare = np.maximum(flare - GLOW_FLOOR, 0)
    color[y0:y1, x0:x1] += glow[..., None] * SUN_GLOW + flare[..., None] * FLARE


# Prominences: (position angle, angular span, height in solar radii, breathing period in seconds)
PROMINENCES = ((0.5, 0.22, 0.16, 23.0), (2.3, 0.3, 0.11, 31.0), (3.9, 0.16, 0.2, 17.0), (5.3, 0.26, 0.09, 41.0))


def _prominences(points, footprint, elapsed):
    """Glowing arches of plasma standing on the Sun's limb, once the disk is big enough to show them."""
    sx, sy, screen_radius, _ = footprint
    if screen_radius < 6:
        return
    fade = float(smoothstep(6, 10, screen_radius))
    for angle, span, height, period in PROMINENCES:
        lift = height * (0.8 + 0.25 * math.sin(math.tau * elapsed / period))
        count = int(max(24, span * screen_radius * 6))
        f = np.linspace(0, 1, count)
        for shell in (0.0, 0.45):
            reach = screen_radius * (1 + lift * np.sin(math.pi * f) * (1 - 0.3 * shell)) - shell
            theta = angle + span * (f - 0.5) * (1 + 0.2 * shell)
            weight = (0.55 - 0.25 * shell) * fade * np.sin(math.pi * f) ** 0.3 * (span * screen_radius / count) * 2.2
            points.add(sx + reach * np.cos(theta), sy - reach * np.sin(theta), PROMINENCE[None, :] * weight[:, None])


# --- Sunlight -----------------------------------------------------------------------------------------------


def _streaks(angle, elapsed):
    """Ray structure around the Sun: incommensurate ripples, slowly shimmering, so beams never repeat."""
    s = 0.5 + 0.22 * np.sin(29 * angle + 0.05 * elapsed) + 0.16 * np.sin(53 * angle - 0.04 * elapsed + 1.3) + 0.12 * np.sin(97 * angle + 0.03 * elapsed + 2.1)
    return s * s


def _sunlit_dust(color, camera, state, occluders, elapsed, strength):
    """Sunlight on a fine dust in the plane of the orbits, seen from above: beams fan out from the Sun and Earth
    and the Moon cut true umbra and penumbra cones out of them."""
    rays = camera.rays(PIXEL_X.ravel(), PIXEL_Y.ravel())
    with np.errstate(divide="ignore", invalid="ignore"):
        t = -camera.eye[2] / rays[:, 2]
    seen = np.isfinite(t) & (t > 0)
    if not seen.any():
        return
    plane = camera.eye + np.where(seen, t, 0)[:, None] * rays
    from_sun = np.hypot(plane[:, 0], plane[:, 1])
    falloff = (sb.BODIES["earth"].track / np.maximum(from_sun, sb.SUN.radius)) ** 1.5
    # Raised to a high power, the ripples leave distinct golden rays with deep black between them rather than a haze
    glow = strength * 0.14 * falloff * _streaks(np.arctan2(plane[:, 1], plane[:, 0]), elapsed) ** 2.5 * sun_visible(plane, occluders)
    glow = np.maximum(np.where(seen, glow, 0) - GLOW_FLOOR, 0)
    color += glow.reshape(HEIGHT, WIDTH, 1) * BEAM


GRID_Y, GRID_X = np.mgrid[0:HEIGHT:2, 0:WIDTH:2].astype(np.float32) + 0.5
RAY_STEPS = (np.arange(18, dtype=np.float32) + 0.5) / 18


def _exposed(sun_print, occluders):
    """Share of the Sun's disk left uncovered on screen, and the occluder covering most of it."""
    sx, sy, radius, _ = sun_print
    covered, main, most = 0.0, None, 0.0
    for ox, oy, orad in occluders:
        area = float(disk_overlap(radius, orad, math.hypot(ox - sx, oy - sy)))
        covered += area
        if area > most:
            main, most = (ox, oy, orad), area
    return max(0.0, 1 - covered / (math.pi * radius * radius)), main


def _god_rays(color, sun_print, occluders, elapsed, strength):
    """Light shafts on screen from whatever part of the Sun's disk shows, radial-blurred at half resolution:
    when Earth or the Moon hides most of the Sun, the rays burst from the sliver at the limb."""
    sx, sy, radius, _ = sun_print
    qx = GRID_X[..., None] + (sx - GRID_X[..., None]) * RAY_STEPS
    qy = GRID_Y[..., None] + (sy - GRID_Y[..., None]) * RAY_STEPS
    d = np.hypot(qx - sx, qy - sy)
    emit = np.clip((radius - d) / 1.5 + 0.5, 0, 1) + 0.3 * np.exp(-np.maximum(d - radius, 0) / (0.25 * radius + 1.5))
    for ox, oy, orad in occluders:
        emit = emit * np.clip((np.hypot(qx - ox, qy - oy) - orad) / 1.2 + 0.5, 0, 1)
    shafts = emit.mean(-1) * (0.35 + 0.65 * _streaks(np.arctan2(GRID_Y - sy, GRID_X - sx) * 0.5, elapsed))
    shafts = np.maximum(strength * 0.85 * shafts - GLOW_FLOOR, 0)
    color += np.repeat(np.repeat(shafts, 2, axis=0), 2, axis=1)[..., None] * BEAM


GHOSTS = ((0.45, 1.6, (120, 200, 255)), (0.9, 3.2, (150, 120, 255)), (1.45, 2.2, (255, 170, 90)))


def _flare(points, sun_print, occluders, elapsed, strength):
    """A starburst where the Sun breaks past a limb, brightest at the first sliver, and lens ghosts across the frame."""
    sx, sy, radius, _ = sun_print
    exposed, main = _exposed(sun_print, occluders)
    if exposed <= 0 or strength <= 0:
        return
    # The diamond: brightest the moment the Sun first peeks out, settling to a softer glare once it is clear
    burst = strength * (smoothstep(0.0, 0.04, exposed) * (1 - 0.75 * smoothstep(0.12, 0.6, exposed)))
    if main is not None and exposed < 0.999:
        ox, oy, _ = main
        away = math.atan2(sy - oy, sx - ox)
        px, py = sx + radius * 0.95 * math.cos(away), sy + radius * 0.95 * math.sin(away)
    else:
        px, py = sx, sy
    spin = 0.05 * elapsed
    reach = 5 + 22 * burst
    s = np.linspace(0, 1, 40)
    for i in range(6):
        angle = spin + i * math.pi / 3
        long = 1.0 if i % 3 == 0 else 0.6  # one long horizontal pair, as anamorphic lenses draw it
        fade = (1 - s) ** 2 * burst * 0.9 * (reach * long / len(s))
        points.add(px + np.cos(angle) * s * reach * long, py + np.sin(angle) * s * reach * long, np.outer(fade, (255, 236, 200)).astype(np.float32))
    core = np.linspace(0, math.tau, 12, endpoint=False)
    points.add(px + 0.7 * np.cos(core), py + 0.7 * np.sin(core), np.tile(np.float32((255, 244, 220)) * burst * 0.5, (12, 1)))
    # Ghosts lie on the line from the Sun through the middle of the frame
    for k, size, rgb in GHOSTS:
        gx, gy = CENTER_X + (CENTER_X - sx) * k, CENTER_Y + (CENTER_Y - sy) * k
        ring = np.linspace(0, math.tau, max(8, int(size * 7)), endpoint=False)
        glow = np.float32(rgb) * strength * min(1.0, exposed * 2) * 0.12 * (math.tau * size / len(ring))
        points.add(gx + size * np.cos(ring), gy + size * np.sin(ring), np.tile(glow, (len(ring), 1)))


def _air_halo(color, earth_print, sun_print, backlit):
    """Earth's atmosphere lit from behind: a thin bright ring around the dark disk, warmest toward the Sun."""
    ex, ey, radius, _ = earth_print
    sx, sy = sun_print[:2]
    reach = radius + 6
    x0, x1 = max(0, math.floor(ex - reach)), min(WIDTH, math.ceil(ex + reach) + 1)
    y0, y1 = max(0, math.floor(ey - reach)), min(HEIGHT, math.ceil(ey + reach) + 1)
    if x0 >= x1 or y0 >= y1:
        return
    dx, dy = PIXEL_X[y0:y1, x0:x1] - ex, PIXEL_Y[y0:y1, x0:x1] - ey
    d = np.hypot(dx, dy)
    toward = np.clip((dx * (sx - ex) + dy * (sy - ey)) / np.maximum(d * math.hypot(sx - ex, sy - ey), 1e-6), 0, 1)
    ring = np.exp(-(((d - radius - 0.6) / 1.3) ** 2)) * (0.15 + 0.85 * toward**6) * backlit
    color[y0:y1, x0:x1] += ring[..., None] * (SUNRISE_AIR * toward[..., None] ** 2 + np.float32((90, 140, 255)) * (1 - toward[..., None] ** 2))


# --- Orrery -----------------------------------------------------------------------------------------------


def _belt():
    rng = np.random.default_rng(1801)  # Ceres, the first asteroid found
    count = 360
    au = np.exp(rng.uniform(*np.log(sb.ASTEROID_BELT_AU), count))
    radius = np.array([sb.track_radius(a) for a in au])
    return radius, rng.uniform(0, math.tau, count), rng.normal(0, 0.035, count) * radius, rng.uniform(0.45, 1, count) ** 2, 365.25 * au**1.5


BELT = _belt()
TRACK_RADII = np.array([body.track for body in sb.PLANETS])
TRACK_COLORS = np.array([body.color for body in sb.PLANETS], np.float32) * 0.6
TRACK_CLEARANCE = np.array([body.radius for body in sb.PLANETS])
TRACK_KEYS = np.array([body.key for body in sb.PLANETS])
TRACK_ANGLES = np.tile(np.linspace(-math.pi, math.pi, 97), (len(sb.PLANETS), 1))
TRAIL_LENGTH = 1.15  # radians of orbit lit behind each planet


def _draw_tracks(points, camera, state):
    """Every planet's orbit as one batch: a brass line, lit in the planet's color for a stretch behind it."""
    a, b = [], []
    for body in sb.PLANETS:
        position, normal = state.positions[body.key], state.normals[body.key]
        ai = unit(position - normal * (position @ normal))
        a.append(ai)
        b.append(cross(normal, ai))
    a, b = np.array(a), np.array(b)
    coarse = TRACK_RADII[:, None, None] * (np.cos(TRACK_ANGLES)[..., None] * a[:, None, :] + np.sin(TRACK_ANGLES)[..., None] * b[:, None, :])
    track, theta, length = _refine(camera, coarse, TRACK_ANGLES)
    if not len(theta):
        return
    world = TRACK_RADII[track, None] * (np.cos(theta)[:, None] * a[track] + np.sin(theta)[:, None] * b[track])
    x, y, z = camera.project(world)
    behind = (-theta) % math.tau
    trail = np.exp(-behind / TRAIL_LENGTH) * (behind < math.pi)
    # Fade a track where it runs through its planet, so it never cuts across the disk
    chord = 2 * TRACK_RADII[track] * np.abs(np.sin(theta / 2))
    clear = smoothstep(TRACK_CLEARANCE[track] * 1.05, TRACK_CLEARANCE[track] * 2.4, chord)
    # The tellurion keeps only the glow trailing Earth, and only from above: edge-on it slices across the frame
    base = 1.0 - state.spotlight
    glow = np.where(TRACK_KEYS[track] == "earth", 1.0 - state.spotlight * (1 - _overhead(camera)), base)
    hue = np.where((TRACK_KEYS[track] == "earth")[:, None], TRACK_COLORS[track] + (EARTH_TRAIL - TRACK_COLORS[track]) * state.spotlight, TRACK_COLORS[track])
    rgb = (TRACK * base + hue * (trail * glow)[:, None]) * (length * clear * _depth_cue(camera, z))[:, None]
    points.add(x, y, rgb, z)


def _draw_rods(points, camera, starts, ends, strengths, gold=0.0):
    """Brass rods lit by the Sun, with a glint wherever a rod catches it toward the camera. gold, 0 to 1, polishes
    them to the tellurion's bright gold."""
    strengths = np.asarray(strengths, float)
    if not strengths.any():
        return
    starts, ends = np.array(starts), np.array(ends)
    params = np.tile(np.linspace(0, 1, 9), (len(starts), 1))
    coarse = starts[:, None, :] + params[..., None] * (ends - starts)[:, None, :]
    rod, s, length = _refine(camera, coarse, params)
    if not len(s):
        return
    axis = normalize(ends - starts)[rod]
    world = starts[rod] + s[:, None] * (ends - starts)[rod]
    x, y, z = camera.project(world)
    light = normalize(-world)
    view = normalize(camera.eye - world)
    along = (light * axis).sum(1)
    diffuse = np.sqrt(np.clip(1 - along * along, 0, 1))
    glint = np.exp(-(((normalize(light + view) * axis).sum(1)) ** 2) / 0.003)
    metal = BRASS + (GOLD - BRASS) * gold
    rgb = (metal * (0.2 + 0.5 * diffuse)[:, None] + BRASS_GLINT * glint[:, None]) * (strengths[rod] * (0.75 + 0.35 * gold) * length * _depth_cue(camera, z))[:, None]
    points.add(x, y, rgb, z)


def _draw_arms(points, camera, state):
    """The orrery's brass: a spindle under the Sun, and for each planet an arm out from it and a post up."""
    starts, ends, strengths = [np.array((0.0, 0.0, -sb.SUN.radius * 0.9))], [np.array((0.0, 0.0, -4.0))], [max(state.arms, state.focus.get("sun", 0.0))]
    for i, body in enumerate(sb.PLANETS):
        strength = max(state.arms, state.focus.get(body.key, 0.0)) * (1.0 if body.key == "earth" else 1.0 - state.spotlight)
        if strength <= 0:
            continue
        p = state.positions[body.key]
        foot = np.array((p[0], p[1], -0.22 - 0.045 * i))
        starts += [np.array((0.0, 0.0, foot[2])), foot]
        ends += [foot, p - np.array((0.0, 0.0, earth_radius(state) if body.key == "earth" else body.radius))]
        strengths += [strength, strength]
    _draw_rods(points, camera, starts, ends, strengths)


def _draw_lunar_rig(points, camera, state):
    """The tellurion's Moon: its orbit around Earth as a neon ring, white hot in the trail the Moon leaves behind it,
    gold ticks where the phases fall (fixed against the sunlight), which flare as the Moon reaches them, and a small
    gold arm out from Earth's post that carries it round like a clock hand."""
    spot = state.spotlight * _overhead(camera)
    if spot <= 0.01:
        return
    earth = state.positions["earth"]
    moon_radius, distance = moon_size(state)
    normal = UP if state.moon_normal is None else state.moon_normal
    a = unit(state.moon_direction - normal * (state.moon_direction @ normal))
    b = cross(normal, a)
    angles = np.linspace(-math.pi, math.pi, 73)[None, :]
    coarse = earth + distance * (np.cos(angles)[..., None] * a + np.sin(angles)[..., None] * b)
    _, theta, length = _refine(camera, coarse, angles)
    if len(theta):
        world = earth + distance * (np.cos(theta)[:, None] * a + np.sin(theta)[:, None] * b)
        x, y, z = camera.project(world)
        behind = (-theta) % math.tau
        trail = np.exp(-behind / 1.3) * (behind < 1.9 * math.pi)
        clear = smoothstep(moon_radius * 1.2, moon_radius * 2.0, 2 * distance * np.abs(np.sin(theta / 2)))
        rgb = RING + RING_TRAIL * trail[:, None] + RING_HOT * (0.8 * trail**3)[:, None]
        points.add(x, y, rgb * (length * clear * spot * _depth_cue(camera, z))[:, None], z)
    # New, first quarter, full and last quarter: where the Moon must be for each, whatever the date
    sunward = unit(-earth - normal * (-earth @ normal))
    quarter = cross(normal, sunward)
    for direction, level in ((sunward, 0.55), (quarter, 0.8), (-sunward, 1.0), (-quarter, 0.8)):
        reached = math.exp(-((math.acos(max(-1.0, min(1.0, float(a @ direction)))) / 0.14) ** 2))
        tick = earth + direction[None, :] * (distance + np.array((0.024, 0.038, 0.052)))[:, None]
        x, y, z = camera.project(tick)
        glow = TICK * level * (1 + 0.8 * reached) + BRASS_GLINT * reached
        points.add(x, y, np.tile(glow * spot, (3, 1)) * np.array((1.0, 0.85, 0.5))[:, None], z)
    moon = earth + state.moon_direction * distance
    joint = earth - np.array((0.0, 0.0, earth_radius(state) + 0.05))
    elbow = np.array((moon[0], moon[1], joint[2]))
    _draw_rods(points, camera, [joint, elbow], [elbow, moon - np.array((0.0, 0.0, moon_radius))], [spot, spot], gold=1.0)


def _draw_belt(points, camera, state):
    if state.spotlight >= 0.99:
        return
    radius, theta0, z0, brightness, period = BELT
    theta = theta0 + math.tau * state.days / period
    world = np.stack((radius * np.cos(theta), radius * np.sin(theta), z0), axis=-1)
    x, y, z = camera.project(world)
    front = z > 0.02
    near = np.clip(0.35 / np.maximum(z, 0.02), 0, 4)
    rgb = ROCK * (brightness * (0.22 + 0.5 * near) * (1 - state.spotlight) * _depth_cue(camera, z))[:, None]
    points.add(x[front], y[front], rgb[front], z[front])


def _draw_home(points, camera, state, elapsed):
    """A pulsing ping on the sign's own location, once Earth is big enough to show it."""
    if state.observer is None:
        return
    radius = earth_radius(state)
    center = state.positions["earth"]
    footprint = _footprint(camera, center, radius)
    if footprint is None or footprint[2] < 4:
        return
    spot = center + state.observer * radius
    facing = float(unit(camera.eye - spot) @ state.observer)
    fade = float(smoothstep(0.1, 0.35, facing) * smoothstep(4, 7, footprint[2]))
    if fade <= 0:
        return
    x, y, _ = camera.project(spot)
    beat = (elapsed % 1.6) / 1.6
    points.add(np.array([x]), np.array([y]), np.array([[255, 60, 36]], np.float32) * fade * (0.75 + 0.25 * math.cos(math.tau * beat)))
    angle = np.linspace(0, math.tau, 28, endpoint=False)
    reach = 0.8 + 3.4 * beat
    ring = np.array((255, 110, 70), np.float32) * fade * (1 - beat) ** 1.5 * (math.tau * reach / len(angle))
    points.add(x + reach * np.cos(angle), y + reach * np.sin(angle) * 0.9, np.tile(ring, (len(angle), 1)))


# --- Frame ------------------------------------------------------------------------------------------------


def _plain_shader(color, light):
    color = np.asarray(color, np.float32)
    return lambda n, v, r, s: color * (0.03 + _daylight(n @ light))[:, None]


def _luna_shader(moon_center, earth, eclipse):
    return lambda n, v, r, s: _shade_luna(n, v, r, moon_center, earth, eclipse)


@dataclass
class _Sphere:
    distance: float
    center: np.ndarray
    radius: float
    footprint: tuple
    shade: object
    dot: tuple
    light: np.ndarray | None
    planet: bool = False  # planets keep a minimum size and a glint when far off
    rings: tuple | None = None
    opacity: float = 1.0


def render(state, camera, elapsed, previous=None):
    """The scene as float RGB (HEIGHT, WIDTH, 3), before text."""
    background = Points()
    draw_stars(background, camera, elapsed, previous, state.spotlight)
    color = background.render(sharpness=0.8 + 1.2 * state.spotlight)
    zbuf = np.full((HEIGHT, WIDTH), np.inf, np.float32)
    spot = state.spotlight
    earth, earth_size = state.positions["earth"], earth_radius(state)

    spheres = []
    occluders = []
    if spot > 0:
        moon_radius, moon_distance = moon_size(state)
        occluders = [(earth, earth_size), (earth + state.moon_direction * moon_distance, moon_radius)]
    sun_print = _footprint(camera, np.zeros(3), sb.SUN.radius)
    if sun_print is not None:
        _corona(color, sun_print, elapsed, _exposed(sun_print, _screen_occluders(camera, occluders))[0] if occluders else 1.0)
        plasma = Points()
        _prominences(plasma, sun_print, elapsed)
        color += plasma.render()
        spheres.append(_Sphere(math.dist(camera.eye, (0, 0, 0)), np.zeros(3), sb.SUN.radius, sun_print, lambda n, v, r, s: _shade_sun(n, v, elapsed, r), sb.SUN.dot, None, planet=True))
    for body in sb.PLANETS:
        opacity = 1.0 if body.key == "earth" else 1.0 - spot
        if opacity <= 0.01:
            continue
        center = state.positions[body.key]
        light = unit(-center)
        radius = earth_size if body.key == "earth" else body.radius
        moons = _moon_positions(body, center, state, elapsed)
        footprint = _footprint(camera, center, radius)
        if footprint is not None:
            # The model Moon is far too close to judge solar eclipses by, so it shades Earth only during a real one
            casters = [(moon_center, moon_radius) for _, moon_center, moon_radius in moons]
            if body.key == "earth" and solar_eclipse(state.moon_direction, center) <= 0:
                casters = []

            def shade_planet(n, v, r, s, body=body, light=light, casters=casters):
                return _shade_planet(body, state, n, v, light, elapsed, r, s, casters)

            rings = (body.key, body.pole_vector, light) if body.key in ("saturn", "uranus") else None
            spheres.append(_Sphere(math.dist(center, camera.eye), center, radius, footprint, shade_planet, body.dot, light, True, rings, opacity))
        for moon, moon_center, moon_radius in moons:
            moon_print = _footprint(camera, moon_center, moon_radius)
            if moon_print is None:
                continue
            shade = _luna_shader(moon_center, earth, lunar_eclipse(state.moon_direction, earth)) if body.key == "earth" else _plain_shader(moon.color, unit(-moon_center))
            spheres.append(_Sphere(math.dist(moon_center, camera.eye), moon_center, moon_radius, moon_print, shade, moon.color, unit(-moon_center), opacity=opacity))

    if occluders:
        overhead = _overhead(camera)
        if overhead > 0:
            _sunlit_dust(color, camera, state, occluders, elapsed, spot * overhead)

    foreground = Points()
    discs = Points(channels=4)
    for sphere in sorted(spheres, key=lambda item: -item.distance):
        sx, sy, screen_radius, extent = footprint = sphere.footprint
        reach = extent * (2.45 if sphere.rings else 1)
        if sx + reach < 0 or sx - reach > WIDTH or sy + reach < 0 or sy - reach > HEIGHT:
            continue
        if sphere.planet and screen_radius < MIN_PLANET_PIXELS:
            # Far planets keep a readable size; nearer, their true size takes over seamlessly
            footprint = (sx, sy, MIN_PLANET_PIXELS, extent)
            screen_radius = MIN_PLANET_PIXELS
        light, center = sphere.light, sphere.center
        if screen_radius < 0.7:
            # Too small to shade: a point, as bright as its sunlit share of the disk but never lost
            lit = 1.0 if light is None else 0.5 + 0.5 * float(unit(camera.eye - center) @ light)
            strength = min(1.0, max(0.45, screen_radius * 2.2)) * (0.35 + 0.65 * lit) * sphere.opacity
            foreground.add(np.array([sx]), np.array([sy]), np.asarray(sphere.dot, np.float32)[None, :] * strength, np.array([(center - camera.eye) @ camera.axes[2]]))
        elif screen_radius < 2.5 and (sphere.rings is None or not sphere.planet):
            _small_sphere(discs, camera, center, footprint, sphere.dot, light, sphere.opacity)
        else:
            _render_sphere(color, zbuf, camera, center, sphere.radius, sphere.shade, footprint, sphere.rings, sphere.opacity)
        if screen_radius < 2.5 and sphere.planet:
            # Planets far off wear a faint four-point glint, so they read as the jewels of the orrery
            glint = np.asarray(sphere.dot, np.float32) * 0.2 * float(smoothstep(2.5, 0.8, screen_radius)) * sphere.opacity
            reach = screen_radius + 1.2
            depth = np.full(4, (center - camera.eye) @ camera.axes[2])
            foreground.add(sx + np.array((reach, -reach, 0, 0)), sy + np.array((0, 0, reach, -reach)), np.tile(glint, (4, 1)), depth)
    if discs.parts:
        rgba = discs.render(zbuf)
        cover = rgba[..., 3:]
        scale = 1 / np.maximum(cover, 1)  # overlapping samples cover a pixel at most once
        color = color * (1 - cover * scale) + rgba[..., :3] * scale

    _draw_tracks(foreground, camera, state)
    _draw_arms(foreground, camera, state)
    _draw_belt(foreground, camera, state)
    _draw_lunar_rig(foreground, camera, state)
    color += foreground.render(zbuf)
    marks = Points()
    _draw_home(marks, camera, state, elapsed)
    if occluders and sun_print is not None:
        _sun_spectacle(color, marks, camera, sun_print, occluders, elapsed, spot)
    color += marks.render()
    return np.maximum(color - BLACK_FLOOR, 0) * (255 / (255 - BLACK_FLOOR))


def _screen_occluders(camera, occluders):
    """(x, y, radius) on screen of the occluding spheres that stand between the camera and the Sun."""
    sun_depth = -camera.eye @ camera.axes[2]
    screen = []
    for center, radius in occluders:
        footprint = _footprint(camera, center, radius)
        if footprint is not None and (center - camera.eye) @ camera.axes[2] < sun_depth:
            screen.append(footprint[:3])
    return screen


def _overhead(camera):
    """How squarely the camera looks down on the plane of the orbits, 0 to 1."""
    return float(smoothstep(0.35, 0.8, -camera.axes[2][2]))


def _sun_spectacle(color, marks, camera, sun_print, occluders, elapsed, spot):
    """Looking toward the Sun past Earth or the Moon: god rays, the backlit air and the starburst as it breaks free."""
    toward = float(smoothstep(0.55, 0.92, unit(-camera.eye) @ camera.axes[2])) * spot * (1 - _overhead(camera))
    if toward <= 0:
        return
    screen = _screen_occluders(camera, occluders)
    _god_rays(color, sun_print, screen, elapsed, toward)
    earth_print = _footprint(camera, occluders[0][0], occluders[0][1])
    if earth_print is not None:
        backlit = max(0.0, float(unit(camera.eye - occluders[0][0]) @ unit(occluders[0][0]))) ** 2
        _air_halo(color, earth_print, sun_print, backlit * toward)
    _flare(marks, sun_print, screen, elapsed, toward)
