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


@dataclass(frozen=True)
class Camera:
    eye: np.ndarray
    target: np.ndarray
    focal: float = 110.0  # pixels: 60 degrees across the panel
    center_x: float = CENTER_X  # column the optical axis lands on; moving it frames a subject off center

    @cached_property
    def axes(self):
        """Rows: right, up, forward. Up is always toward ecliptic north."""
        forward = unit(self.target - self.eye)
        length = math.hypot(forward[0], forward[1])
        right = np.array((forward[1] / length, -forward[0] / length, 0.0)) if length > 1e-6 else np.array((1.0, 0.0, 0.0))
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
        if sharpness:  # pull weight toward the nearest pixel so still points stay crisp
            fx = fx + sharpness * (fx * fx * (3 - 2 * fx) - fx)
            fy = fy + sharpness * (fy * fy * (3 - 2 * fy) - fy)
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
    return directions, brightness[:, None] * tint, rng.uniform(0, math.tau, len(directions)), rng.uniform(0.5, 1.6, len(directions))


STARS = _star_catalog()


def draw_stars(points, camera, elapsed, previous=None):
    directions, color, phase, speed = STARS
    view = directions @ camera.axes.T
    z = view[:, 2]
    front = z > 0.2
    view, z, color, phase, speed = view[front], z[front], color[front], phase[front], speed[front]
    x = camera.center_x + camera.focal * view[:, 0] / z
    y = CENTER_Y - camera.focal * view[:, 1] / z
    on = (x > -2) & (x < WIDTH + 1) & (y > -2) & (y < HEIGHT + 1)
    x, y, color = x[on], y[on], color[on] * (0.8 + 0.2 * np.sin(phase[on] + elapsed * speed[on]))[:, None]
    if previous is not None:
        # Streak stars across the path they swept since the last frame, so fast pans read as motion
        pview = directions[front][on] @ previous.axes.T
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
    sunlit = _moon_shadows(surface, light, moons) if moons and surface is not None else 1.0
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
        shaded = shaded + np.asarray(body.atmosphere, np.float32) * (0.85 * rim)[:, None]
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


def _small_sphere(discs, camera, center, footprint, dot, light):
    """A disk a few pixels across: shaded samples splatted over its area, cheaper than casting rays."""
    sx, sy, screen_radius, _ = footprint
    right, up, forward = camera.axes
    normal = DISC_U[:, None] * right + DISC_V[:, None] * up - DISC_W[:, None] * forward
    lit = 0.06 + _daylight(normal @ light) if light is not None else np.ones(len(DISC_U))
    area = math.pi * screen_radius * screen_radius / len(DISC_U)
    rgba = np.column_stack((np.asarray(dot, np.float32)[None, :] * lit[:, None], np.ones(len(DISC_U)))) * area
    discs.add(sx + DISC_U * screen_radius, sy - DISC_V * screen_radius, rgba, np.full(len(DISC_U), (center - camera.eye) @ forward))


def _render_sphere(color, zbuf, camera, center, radius, shade, footprint, rings=None):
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
    if body.key == "earth":
        moon = body.moons[0]
        return [(moon, center + state.moon_direction * moon.distance)]
    placed = []
    for moon, u, v in _moon_orbits(body.key):
        angle = math.radians(moon.phase) + math.tau * elapsed / moon.period
        placed.append((moon, center + moon.distance * (u * math.cos(angle) + v * math.sin(angle))))
    return placed


def _corona(color, footprint, elapsed):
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
    # A short anamorphic streak through the Sun, like a cinema lens
    flare = np.exp(-np.abs(dy) / 0.55 - np.abs(dx) / (1.5 * screen_radius + 8)) * 0.16 * (r > screen_radius)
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
    rgb = (TRACK + TRACK_COLORS[track] * trail[:, None]) * (length * clear * _depth_cue(camera, z))[:, None]
    points.add(x, y, rgb, z)


def _draw_arms(points, camera, state):
    """The orrery's brass: a spindle under the Sun, and for each planet an arm out from it and a post up."""
    starts, ends, strengths = [np.array((0.0, 0.0, -sb.SUN.radius * 0.9))], [np.array((0.0, 0.0, -4.0))], [max(state.arms, state.focus.get("sun", 0.0))]
    for i, body in enumerate(sb.PLANETS):
        strength = max(state.arms, state.focus.get(body.key, 0.0))
        if strength <= 0:
            continue
        p = state.positions[body.key]
        foot = np.array((p[0], p[1], -0.22 - 0.045 * i))
        starts += [np.array((0.0, 0.0, foot[2])), foot]
        ends += [foot, p - np.array((0.0, 0.0, body.radius))]
        strengths += [strength, strength]
    strengths = np.array(strengths)
    if not strengths.any():
        return
    starts, ends = np.array(starts), np.array(ends)
    params = np.tile(np.linspace(0, 1, 9), (len(starts), 1))
    coarse = starts[:, None, :] + params[..., None] * (ends - starts)[:, None, :]
    arm, s, length = _refine(camera, coarse, params)
    if not len(s):
        return
    axis = normalize(ends - starts)[arm]
    world = starts[arm] + s[:, None] * (ends - starts)[arm]
    x, y, z = camera.project(world)
    light = normalize(-world)
    view = normalize(camera.eye - world)
    along = (light * axis).sum(1)
    diffuse = np.sqrt(np.clip(1 - along * along, 0, 1))
    glint = np.exp(-(((normalize(light + view) * axis).sum(1)) ** 2) / 0.003)
    rgb = (BRASS * (0.2 + 0.5 * diffuse)[:, None] + BRASS_GLINT * glint[:, None]) * (strengths[arm] * 0.75 * length * _depth_cue(camera, z))[:, None]
    points.add(x, y, rgb, z)


def _draw_belt(points, camera, state):
    radius, theta0, z0, brightness, period = BELT
    theta = theta0 + math.tau * state.days / period
    world = np.stack((radius * np.cos(theta), radius * np.sin(theta), z0), axis=-1)
    x, y, z = camera.project(world)
    front = z > 0.02
    near = np.clip(0.35 / np.maximum(z, 0.02), 0, 4)
    rgb = ROCK * (brightness * (0.22 + 0.5 * near) * _depth_cue(camera, z))[:, None]
    points.add(x[front], y[front], rgb[front], z[front])


def _draw_home(points, camera, state, elapsed):
    """A pulsing ping on the sign's own location, once Earth is big enough to show it."""
    if state.observer is None:
        return
    earth = sb.BODIES["earth"]
    center = state.positions["earth"]
    footprint = _footprint(camera, center, earth.radius)
    if footprint is None or footprint[2] < 4:
        return
    spot = center + state.observer * earth.radius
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


def render(state, camera, elapsed, previous=None):
    """The scene as float RGB (HEIGHT, WIDTH, 3), before text."""
    background = Points()
    draw_stars(background, camera, elapsed, previous)
    color = background.render(sharpness=0.8)
    zbuf = np.full((HEIGHT, WIDTH), np.inf, np.float32)

    spheres = []  # (distance, center, radius, footprint, shader, rings, point color, light)
    sun_print = _footprint(camera, np.zeros(3), sb.SUN.radius)
    if sun_print is not None:
        _corona(color, sun_print, elapsed)
        plasma = Points()
        _prominences(plasma, sun_print, elapsed)
        color += plasma.render()
        spheres.append((math.dist(camera.eye, (0, 0, 0)), np.zeros(3), sb.SUN.radius, sun_print, lambda n, v, r, s: _shade_sun(n, v, elapsed, r), None, sb.SUN.dot, None))
    for body in sb.PLANETS:
        center = state.positions[body.key]
        light = unit(-center)
        moons = _moon_positions(body, center, state, elapsed)
        footprint = _footprint(camera, center, body.radius)
        if footprint is not None:
            rings = (body.key, body.pole_vector, light) if body.key in ("saturn", "uranus") else None
            casters = [(moon_center, moon.radius) for moon, moon_center in moons]

            def shade_planet(n, v, r, s, body=body, light=light, casters=casters):
                return _shade_planet(body, state, n, v, light, elapsed, r, s, casters)

            spheres.append((math.dist(center, camera.eye), center, body.radius, footprint, shade_planet, rings, body.dot, light))
        for moon, moon_center in moons:
            moon_print = _footprint(camera, moon_center, moon.radius)
            if moon_print is not None:
                moon_light = unit(-moon_center)
                moon_color = np.asarray(moon.color, np.float32)
                spheres.append((math.dist(moon_center, camera.eye), moon_center, moon.radius, moon_print, lambda n, v, r, s, c=moon_color, l=moon_light: c * (0.03 + _daylight(n @ l))[:, None], None, moon.color, moon_light))

    foreground = Points()
    discs = Points(channels=4)
    for _, center, radius, footprint, shade, rings, dot, light in sorted(spheres, key=lambda item: -item[0]):
        sx, sy, screen_radius, extent = footprint
        reach = extent * (2.45 if rings else 1)
        if sx + reach < 0 or sx - reach > WIDTH or sy + reach < 0 or sy - reach > HEIGHT:
            continue
        planet = radius >= MIN_PLANET_RADIUS
        if planet and screen_radius < MIN_PLANET_PIXELS:
            # Far planets keep a readable size; nearer, their true size takes over seamlessly
            footprint = (sx, sy, MIN_PLANET_PIXELS, extent)
            screen_radius = MIN_PLANET_PIXELS
        if screen_radius < 0.7:
            # Too small to shade: a point, as bright as its sunlit share of the disk but never lost
            lit = 1.0 if light is None else 0.5 + 0.5 * float(unit(camera.eye - center) @ light)
            strength = min(1.0, max(0.45, screen_radius * 2.2)) * (0.35 + 0.65 * lit)
            foreground.add(np.array([sx]), np.array([sy]), np.asarray(dot, np.float32)[None, :] * strength, np.array([(center - camera.eye) @ camera.axes[2]]))
        elif screen_radius < 2.5 and (rings is None or not planet):
            _small_sphere(discs, camera, center, footprint, dot, light)
        else:
            _render_sphere(color, zbuf, camera, center, radius, shade, footprint, rings)
        if screen_radius < 2.5 and planet:
            # Planets far off wear a faint four-point glint, so they read as the jewels of the orrery
            glint = np.asarray(dot, np.float32) * 0.2 * float(smoothstep(2.5, 0.8, screen_radius))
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
    color += foreground.render(zbuf)
    marks = Points()
    _draw_home(marks, camera, state, elapsed)
    color += marks.render()
    return np.maximum(color - BLACK_FLOOR, 0) * (255 / (255 - BLACK_FLOOR))
