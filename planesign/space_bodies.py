"""The bodies on Space mode's orrery: sizes, colors, spin axes, moons, surface textures and facts.

Textures are equirectangular float arrays (rows run north to south, columns east from the prime meridian),
built once from deterministic 3D noise sampled on the unit sphere, so they have no seam and no pole pinch.
"""

import csv
import logging
import math
import os
from dataclasses import dataclass
from functools import cache

import numpy as np
import shared_config
from PIL import Image

OBLIQUITY = math.radians(23.4392811)


def ecliptic_direction(ra, dec):
    """Unit vector in the ecliptic J2000 frame for a J2000 right ascension and declination in degrees."""
    ra, dec = math.radians(ra), math.radians(dec)
    x, y, z = math.cos(dec) * math.cos(ra), math.cos(dec) * math.sin(ra), math.sin(dec)
    c, s = math.cos(OBLIQUITY), math.sin(OBLIQUITY)
    return np.array((x, c * y + s * z, -s * y + c * z))


def track_radius(au):
    """Orbit radius on the orrery, in model units. Logarithmic, like the spacing of a real orrery's arms, so
    Mercury and Neptune fit one view while the asteroid belt still opens the gap between Mars and Jupiter."""
    return 0.9 + 0.988 * math.log(au / 0.387)


@dataclass(frozen=True)
class Moon:
    name: str
    radius: float  # model units
    distance: float  # model units from the planet's center; real moons sit far wider
    period: float  # seconds per orbit on the sign, keeping the real ratios between a planet's moons
    color: tuple
    phase: float  # starting angle, degrees
    tilt: float = 0.0  # inclination to the planet's equator, degrees; over 90 orbits backwards


@dataclass(frozen=True)
class Body:
    key: str
    au: float  # semi-major axis
    radius: float  # model units; far larger than life so they read on the panel
    portrait: float  # screen radius in pixels in the body's close-up
    color: tuple  # title and orbit trail
    dot: tuple  # color as a distant point
    pole: tuple  # IAU north pole (right ascension, declination), J2000 degrees
    spin: float  # seconds per turn on the sign (stylized); negative turns retrograde
    segment: str = ""  # DE421 segment, when it is not the key (the outer planets' barycenters)
    atmosphere: tuple | None = None  # rim color of a lit atmosphere
    moons: tuple = ()
    facts: tuple = ()  # (line, line) pairs; one is shown per visit, in turn

    @property
    def name(self):
        return self.key.upper()

    @property
    def target(self):
        return self.segment or self.key

    @property
    def track(self):
        return track_radius(self.au)

    @property
    def pole_vector(self):
        return ecliptic_direction(*self.pole)


# Facts are evergreen (moon counts keep changing). Lines hold at most 16 characters of 5x7 text.
SUN = Body(key="sun", au=0.0, radius=0.40, portrait=22, color=(255, 196, 70), dot=(255, 220, 140), pole=(286.13, 63.87), spin=240, facts=(("SURFACE", "9,900\N{DEGREE SIGN}F"), ("HOLDS 99.8% OF", "ALL THE MASS"), ("AGE 4.6 BILLION", "YEARS")))
PLANETS = (
    Body(key="mercury", au=0.387, radius=0.045, portrait=7, color=(196, 180, 168), dot=(190, 178, 165), pole=(281.01, 61.45), spin=120, facts=(("ONE DAY LASTS", "TWO YEARS"), ("800\N{DEGREE SIGN}F BY DAY", "-290\N{DEGREE SIGN}F AT NIGHT"), ("SMALLEST", "PLANET"))),
    Body(key="venus", au=0.723, radius=0.07, portrait=10, color=(240, 206, 128), dot=(255, 236, 190), pole=(272.76, 67.16), spin=-200, atmosphere=(255, 225, 160), facts=(("HOTTEST PLANET", "867\N{DEGREE SIGN}F"), ("SPINS BACKWARD", "DAY 243 DAYS"), ("CLOUDS OF", "SULFURIC ACID"))),
    Body(
        key="earth",
        au=1.0,
        radius=0.075,
        portrait=11,
        color=(90, 160, 255),
        dot=(120, 175, 255),
        pole=(0.0, 90.0),
        spin=0,  # unused: Earth turns with its real orientation
        atmosphere=(110, 170, 255),
        moons=(Moon("MOON", 0.021, 0.30, 0, (175, 172, 166), 0),),
        facts=(("71% OCEAN", "1 MOON"), ("DAY 23H 56M", "YEAR 365.25 D")),
    ),
    Body(
        key="mars",
        au=1.524,
        radius=0.055,
        portrait=8,
        color=(236, 110, 60),
        dot=(240, 130, 80),
        pole=(317.68, 52.89),
        spin=70,
        atmosphere=(220, 150, 120),
        moons=(Moon("PHOBOS", 0.006, 0.105, 8, (120, 108, 96), 30), Moon("DEIMOS", 0.005, 0.16, 20, (140, 128, 112), 200)),
        facts=(("TALLEST VOLCANO", "OLYMPUS MONS"), ("DAY 24H 37M", "YEAR 687 DAYS"), ("TWO MOONS", "PHOBOS, DEIMOS")),
    ),
    Body(
        key="jupiter",
        au=5.203,
        radius=0.16,
        portrait=16,
        color=(228, 170, 118),
        dot=(240, 206, 160),
        pole=(268.06, 64.50),
        spin=45,
        segment="jupiter barycenter",
        # Io, Europa and Ganymede keep their 1:2:4 resonance
        moons=(Moon("IO", 0.016, 0.27, 12, (236, 206, 96), 10), Moon("EUROPA", 0.014, 0.34, 24, (222, 212, 192), 140), Moon("GANYMEDE", 0.022, 0.43, 48, (156, 146, 132), 250), Moon("CALLISTO", 0.020, 0.55, 112, (110, 100, 90), 320)),
        facts=(("LARGEST PLANET", "11 EARTHS WIDE"), ("DAY 9H 56M", "YEAR 11.9 YEARS"), ("GREAT RED SPOT", "WIDER THAN EARTH")),
    ),
    Body(
        key="saturn",
        au=9.537,
        radius=0.14,
        portrait=9,
        color=(232, 200, 128),
        dot=(236, 214, 160),
        pole=(40.59, 83.54),
        spin=50,
        segment="saturn barycenter",
        moons=(Moon("TITAN", 0.019, 0.58, 60, (224, 160, 72), 60), Moon("RHEA", 0.008, 0.44, 30, (196, 192, 186), 220)),
        facts=(("LIGHT ENOUGH TO", "FLOAT ON WATER"), ("DAY 10H 33M", "YEAR 29.5 YEARS"), ("RINGS SPAN", "170,000 MILES")),
    ),
    Body(
        key="uranus",
        au=19.19,
        radius=0.10,
        portrait=11,
        color=(130, 222, 226),
        dot=(160, 230, 235),
        pole=(257.31, -15.18),
        spin=-60,
        segment="uranus barycenter",
        atmosphere=(170, 240, 245),
        moons=(Moon("TITANIA", 0.011, 0.27, 40, (180, 172, 166), 40), Moon("OBERON", 0.011, 0.34, 62, (166, 156, 150), 210), Moon("ARIEL", 0.009, 0.20, 18, (196, 190, 186), 300)),
        facts=(("TILTED 98\N{DEGREE SIGN}", "ROLLS SIDEWAYS"), ("COLDEST AIR", "-371\N{DEGREE SIGN}F"), ("DAY 17H 14M", "YEAR 84 YEARS")),
    ),
    Body(
        key="neptune",
        au=30.07,
        radius=0.10,
        portrait=11,
        color=(86, 130, 255),
        dot=(110, 150, 255),
        pole=(299.36, 43.46),
        spin=55,
        segment="neptune barycenter",
        atmosphere=(120, 160, 255),
        moons=(Moon("TRITON", 0.016, 0.30, 36, (214, 190, 180), 120, tilt=157),),
        facts=(("WINDS 1,300 MPH", "FASTEST IN SKY"), ("FOUND BY MATH", "IN 1846"), ("DAY 16H 7M", "YEAR 165 YEARS")),
    ),
)
BODIES = {body.key: body for body in (SUN, *PLANETS)}
ASTEROID_BELT_AU = (2.1, 3.3)


# --- Noise -------------------------------------------------------------------------------------------------


def _hash(x, y, z, seed):
    h = x * 374761393 + y * 668265263 + z * 1440662683 + seed * 1274126177
    h = (h ^ (h >> 13)) * 1103515245
    return ((h ^ (h >> 16)) & 0xFFFF) / 65535.0


def value_noise(p, seed):
    """Smooth 3D value noise in [0, 1] at points p (..., 3)."""
    cell = np.floor(p)
    f = p - cell
    c = cell.astype(np.int64)
    u = f * f * (3 - 2 * f)
    total = 0.0
    for dx in (0, 1):
        wx = u[..., 0] if dx else 1 - u[..., 0]
        for dy in (0, 1):
            wy = wx * (u[..., 1] if dy else 1 - u[..., 1])
            for dz in (0, 1):
                w = wy * (u[..., 2] if dz else 1 - u[..., 2])
                total = total + w * _hash(c[..., 0] + dx, c[..., 1] + dy, c[..., 2] + dz, seed)
    return total


def fbm(p, octaves=4, seed=0, gain=0.5):
    total, amplitude, norm = 0.0, 1.0, 0.0
    for octave in range(octaves):
        total = total + amplitude * value_noise(p * (2**octave), seed + 17 * octave)
        norm += amplitude
        amplitude *= gain
    return total / norm


def sphere_grid(width):
    """Latitude, longitude (radians) and unit vectors at the texel centers of an equirectangular map."""
    height = width // 2
    lat = (0.5 - (np.arange(height) + 0.5) / height) * math.pi
    lon = (np.arange(width) + 0.5) / width * math.tau
    lon, lat = np.meshgrid(lon, lat)
    return lat, lon, np.stack((np.cos(lat) * np.cos(lon), np.cos(lat) * np.sin(lon), np.sin(lat)), axis=-1)


def _bands(lat_degrees, stops):
    """Colors for latitudes from (latitude, rgb) stops, south to north."""
    positions = [position for position, _ in stops]
    return np.stack([np.interp(lat_degrees, positions, [rgb[channel] for _, rgb in stops]) for channel in range(3)], axis=-1)


def _blend(base, rgb, amount):
    return base + (np.asarray(rgb, dtype=float) - base) * np.clip(amount, 0, 1)[..., None]


def _spot(lat, lon, center_lat, center_lon, width, height):
    """Soft elliptical spot (1 at the center) with widths in degrees."""
    dlon = (np.degrees(lon) - center_lon + 180) % 360 - 180
    d = (dlon / width) ** 2 + ((np.degrees(lat) - center_lat) / height) ** 2
    return np.exp(-d * 2.5)


# --- Textures ----------------------------------------------------------------------------------------------


def _sun(width=256):
    _, _, p = sphere_grid(width)
    granules = fbm(p * 26, 3, seed=5)
    # Small spots in the active belts either side of the equator, never at the poles
    belts = smoothstep_band(np.abs(p[..., 2]), 0.1, 0.5)
    spots = np.clip((fbm(p * 11, 3, seed=9) - 0.7) * 14, 0, 1) * belts
    return np.stack((granules, spots, fbm(p * 9, 2, seed=13)), axis=-1)


def smoothstep_band(x, low, high, soft=0.08):
    rise = np.clip((x - low + soft) / (2 * soft), 0, 1)
    fall = np.clip((high + soft - x) / (2 * soft), 0, 1)
    return rise * fall


def _mercury(width=128):
    _, _, p = sphere_grid(width)
    tone = 0.75 + 0.35 * fbm(p * 4, 5, seed=21)
    craters = np.maximum(0, fbm(p * 14, 2, seed=23) - 0.68) * 3.0
    base = np.asarray((150, 138, 126), float) * tone[..., None]
    return _blend(base, (214, 206, 196), craters)


def _venus(width=128):
    lat, lon, p = sphere_grid(width)
    warp = fbm(p * 3, 3, seed=31)
    swirl = np.sin(lat * 7 + warp * 5 + np.cos(lon) * 0.8)
    tone = 0.92 + 0.06 * swirl + 0.06 * fbm(p * 6, 3, seed=33)
    return np.asarray((238, 214, 160), float) * tone[..., None]


@cache
def _land(width):
    """Land coverage (0-1) from icons/space/earth.png, rasterized at one degree from datafiles' country and water outlines."""
    try:
        with Image.open(os.path.join(shared_config.icons_dir, "space", "earth.png")) as image:
            return np.asarray(image.convert("L").resize((width, width // 2), Image.Resampling.BOX), dtype=float) / 255
    except OSError as error:
        logging.warning("Space mode draws Earth without continents: %s", error)
        return np.zeros((width // 2, width))


def _earth(width=256):
    lat, lon, p = sphere_grid(width)
    # The land map starts at -180 degrees; the texture starts at the prime meridian
    land = np.roll(_land(width), -width // 2, axis=1)
    lat_d = np.degrees(lat)
    lon_d = (np.degrees(lon) + 180) % 360 - 180
    grain = fbm(p * 9, 4, seed=41)
    green = _blend(np.full(lat.shape + (3,), (40.0, 92, 36)), (96, 116, 54), grain)
    # Deserts in the dry belts, placed by region so wet coasts at the same latitudes stay green; noise
    # warps the regions' edges so none of them reads as a box
    warp = 9 * (fbm(p * 3.5, 3, seed=43) - 0.5)
    wlat, wlon = lat_d + warp, lon_d + 1.5 * warp
    desert = np.zeros_like(lat)
    for lat0, lat1, lon0, lon1 in ((14, 33, -17, 35), (13, 32, 35, 60), (24, 38, 50, 70), (36, 47, 76, 110), (-31, -19, 118, 145), (-28, -18, 13, 25), (28, 38, -117, -104), (-28, -16, -71, -67)):
        inside = np.minimum.reduce((wlat - lat0, lat1 - wlat, wlon - lon0, lon1 - wlon))
        desert = np.maximum(desert, np.clip(inside / 5, 0, 1))
    ground = _blend(green, (204, 170, 112), desert * (0.75 + 0.5 * grain))
    ground = _blend(ground, (92, 84, 62), np.clip((np.abs(lat_d) - 52) / 14, 0, 1))  # tundra
    ice = np.clip((np.abs(lat_d) - 66) / 6, 0, 1) * (lat_d < 0) + ((lat_d > 60) & (lon_d > -74) & (lon_d < -12)) + np.clip((lat_d - 76) / 4, 0, 1)
    ground = _blend(ground, (236, 240, 246), np.clip(ice, 0, 1))
    shallow = np.clip(1.6 * _blur(land, 2) - land, 0, 1)
    ocean = _blend(np.full(lat.shape + (3,), (14.0, 44, 120)), (34, 92, 160), shallow)
    rgb = ocean + (ground - ocean) * land[..., None]
    return np.concatenate((rgb, land[..., None]), axis=-1)


def _blur(image, radius):
    out = image.copy()
    for axis in (0, 1):
        out = sum(np.roll(out, shift, axis=axis) for shift in range(-radius, radius + 1)) / (2 * radius + 1)
    return out


def _earth_clouds(width=256):
    lat, _, p = sphere_grid(width)
    # Storm tracks at mid-latitudes and a thin equatorial band; clear subtropics
    belt = 0.55 + 0.35 * np.cos(np.radians(np.degrees(lat) * 3.3)) ** 2
    cover = fbm(p * 5 + fbm(p * 2, 2, seed=55)[..., None] * 1.6, 5, seed=51)
    return np.clip((cover - 0.53) * 4.5 * belt, 0, 1)


@cache
def city_lights(width=256):
    """Night-side glow from airport density: a rough but honest proxy for where people live."""
    lat, lon = [], []
    try:
        with open(os.path.join(shared_config.datafiles_dir, "airports.csv"), encoding="utf-8") as f:
            for row in csv.reader(f):
                try:
                    lat.append(float(row[2]))
                    lon.append(float(row[3]) % 360)
                except (IndexError, ValueError):
                    continue
    except OSError as error:
        logging.warning("Space mode draws Earth's night side without city lights: %s", error)
    height = width // 2
    counts, _, _ = np.histogram2d(np.asarray(lat), np.asarray(lon), bins=(height, width), range=((-90, 90), (0, 360)))
    # Only clusters light up, as cities do; a lone airfield stays dark
    return np.clip((np.log1p(counts[::-1]) - 0.8) / 2.2, 0, 1)


def _mars(width=128):
    lat, lon, p = sphere_grid(width)
    lat_d = np.degrees(lat)
    base = _blend(np.full(lat.shape + (3,), (196.0, 98, 54)), (222, 140, 92), fbm(p * 3, 3, seed=61))
    dark = np.clip((fbm(p * 2.6, 4, seed=63) - 0.5) * 4, 0, 1)
    dark = np.maximum(dark, _spot(lat, lon, 9, 69, 16, 22))  # Syrtis Major
    dark = np.maximum(dark, 0.8 * _spot(lat, lon, -20, -30, 40, 8))  # Mare Erythraeum
    dark = dark * (1 - _spot(lat, lon, -42, 70, 26, 14))  # bright Hellas basin
    rgb = _blend(base, (104, 58, 40), dark * 0.85)
    caps = np.clip((lat_d - 76) / 4, 0, 1) + np.clip((-lat_d - 80) / 3, 0, 1)
    return _blend(rgb, (244, 240, 236), caps)


def _jupiter(width=256):
    lat, lon, p = sphere_grid(width)
    turbulence = fbm(p * np.array((5, 5, 14)), 4, seed=71) - 0.5
    lat_w = np.degrees(lat) + 5 * turbulence
    stops = [
        (-90, (128, 116, 108)),
        (-58, (160, 142, 124)),
        (-38, (205, 182, 150)),
        (-30, (190, 150, 112)),
        (-26, (222, 196, 160)),
        (-20, (168, 102, 66)),
        (-11, (196, 136, 92)),
        (-7, (240, 226, 200)),
        (4, (236, 218, 186)),
        (8, (170, 104, 70)),
        (17, (188, 128, 90)),
        (20, (230, 212, 180)),
        (27, (176, 130, 96)),
        (31, (222, 202, 170)),
        (44, (190, 168, 140)),
        (62, (150, 136, 122)),
        (90, (128, 118, 110)),
    ]
    rgb = _bands(lat_w, stops)
    streaks = fbm(p * np.array((3, 3, 40)), 3, seed=73)
    rgb = rgb * (0.86 + 0.28 * streaks)[..., None]
    red_spot = _spot(lat, lon, -22, 60, 13, 6.5)
    rgb = _blend(rgb, (244, 232, 214), _spot(lat, lon, -22, 60, 18, 9.5) - red_spot)
    return _blend(rgb, (206, 92, 56), red_spot * 1.4)


def _saturn(width=256):
    lat, _, p = sphere_grid(width)
    lat_w = np.degrees(lat) + 2.5 * (fbm(p * np.array((4, 4, 12)), 3, seed=81) - 0.5)
    stops = [(-90, (150, 140, 118)), (-60, (190, 170, 128)), (-35, (214, 190, 140)), (-20, (204, 176, 124)), (-8, (240, 220, 168)), (8, (236, 214, 160)), (18, (206, 176, 124)), (32, (220, 196, 146)), (55, (192, 172, 132)), (72, (156, 150, 128)), (90, (140, 140, 126))]
    rgb = _bands(lat_w, stops)
    return rgb * (0.93 + 0.12 * fbm(p * np.array((3, 3, 30)), 2, seed=83))[..., None]


def _uranus(width=128):
    lat, _, p = sphere_grid(width)
    rgb = _bands(np.degrees(lat), [(-90, (196, 240, 240)), (-50, (156, 222, 226)), (0, (132, 206, 216)), (50, (142, 214, 222)), (90, (176, 232, 236))])
    return rgb * (0.97 + 0.05 * np.sin(lat * 14 + fbm(p * 3, 2, seed=91) * 3))[..., None]


def _neptune(width=128):
    lat, lon, p = sphere_grid(width)
    lat_w = np.degrees(lat) + 4 * (fbm(p * np.array((4, 4, 10)), 3, seed=101) - 0.5)
    rgb = _bands(lat_w, [(-90, (52, 84, 200)), (-45, (64, 104, 230)), (-25, (44, 76, 196)), (0, (70, 116, 244)), (30, (56, 96, 220)), (90, (48, 80, 196))])
    rgb = _blend(rgb, (24, 40, 120), _spot(lat, lon, -20, 120, 14, 7))  # Great Dark Spot
    clouds = np.clip((fbm(p * np.array((3, 3, 26)), 3, seed=103) - 0.62) * 6, 0, 1) * (np.abs(np.abs(np.degrees(lat)) - 28) < 9)
    clouds = np.maximum(clouds, _spot(lat, lon, -27, 128, 9, 2.5))
    return _blend(rgb, (220, 232, 255), clouds)


@cache
def moon_photo():
    """The bundled near-side photo of the Moon (icons/moon/moon.png) as albedo 0-1, lunar north up, or None."""
    try:
        with Image.open(os.path.join(shared_config.icons_dir, "moon", "moon.png")) as atlas:
            # The portrait needs -75 degrees to put lunar north up; the disk then fills the crop
            disk = atlas.convert("L").rotate(-75, Image.Resampling.BICUBIC).crop((25, 25, 275, 275))
    except OSError as error:
        logging.warning("Space mode draws the Moon without its near side: %s", error)
        return None
    return np.asarray(disk, dtype=float) / 255


def _moon(width=256):
    """The near side from the photo, wrapped onto the hemisphere that faces Earth, and an invented far side."""
    lat, lon, p = sphere_grid(width)
    craters = np.clip((fbm(p * 16, 2, seed=117) - 0.66) * 4, 0, 1)
    albedo = 0.62 + 0.3 * (fbm(p * 5, 4, seed=111) - 0.5) - 0.22 * np.clip((fbm(p * 1.7, 3, seed=113) - 0.64) * 5, 0, 1) + 0.25 * craters
    photo = moon_photo()
    if photo is not None:
        size = photo.shape[0] - 1
        x, y, facing = np.cos(lat) * np.sin(lon), np.sin(lat), np.cos(lat) * np.cos(lon)
        near = photo[np.clip(((1 - y) / 2 * size).astype(int), 0, size), np.clip(((x + 1) / 2 * size).astype(int), 0, size)]
        # The photo's limb is foreshortened to nothing, so the invented surface takes over before it
        weight = np.clip((facing - 0.12) / 0.3, 0, 1)
        albedo = albedo + (0.12 + 1.05 * near - albedo) * weight
    return np.clip(albedo, 0, 1.2)[..., None] * np.array((214.0, 210, 202))


TEXTURES = {"sun": _sun, "mercury": _mercury, "venus": _venus, "earth": _earth, "earth_clouds": _earth_clouds, "city_lights": lambda: city_lights(), "moon": _moon, "mars": _mars, "jupiter": _jupiter, "saturn": _saturn, "uranus": _uranus, "neptune": _neptune}


@cache
def texture(key):
    return np.ascontiguousarray(TEXTURES[key](), dtype=np.float32)


@cache
def texture_level(key, width):
    """The texture box-filtered down to at most width texels around, so small disks don't shimmer."""
    tex = texture(key)
    while tex.shape[1] > width and tex.shape[1] > 32:
        tex = 0.25 * (tex[0::2, 0::2] + tex[1::2, 0::2] + tex[0::2, 1::2] + tex[1::2, 1::2])
    return np.ascontiguousarray(tex)


def saturn_ring_profile(samples=512):
    """Opacity and color of Saturn's rings from 1.1 to 2.35 planet radii: the faint C ring, the bright B ring, the
    Cassini Division and the A ring."""
    r = np.linspace(1.1, 2.35, samples)
    rng = np.random.default_rng(6)
    ringlets = np.interp(r, np.linspace(1.1, 2.35, 160), rng.uniform(0.82, 1.12, 160))
    alpha = np.select([r < 1.239, r < 1.527, r < 1.951, r < 2.027, r < 2.269], [0.0, 0.18, 0.9, 0.1, 0.6], 0.0) * ringlets
    alpha[(r > 2.205) & (r < 2.222)] *= 0.2  # Encke Gap
    tone = np.select([r < 1.527, r < 1.951], [0.66, 1.0], 0.88) * ringlets
    color = np.asarray((228, 208, 168), float) * np.clip(tone, 0, 1.1)[:, None]
    return r, np.clip(alpha, 0, 1), color
