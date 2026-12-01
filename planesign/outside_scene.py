"""Quiet Valley pixel art. Static geometry is cached; only intended motion changes."""

import calendar
import math
import os
import random
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, fields, replace
from datetime import date, datetime, timedelta
from functools import lru_cache
from itertools import pairwise
from typing import TYPE_CHECKING

import numpy as np
import shared_config
from emulated_matrix import graphics as bitmap_graphics
from emulated_matrix.core import Canvas
from PIL import Image, ImageChops, ImageDraw, ImageStat

if TYPE_CHECKING:
    from outside import OutsideEnvironment

Color = tuple[int, int, int]
WIDTH, HEIGHT = 128, 32
OVERLAY_DARK_LUMINANCE = 0.01
OVERLAY_BRIGHT_LUMINANCE = 0.10
OVERLAY_NIGHT_OPACITY = 0.60
OVERLAY_LINEAR_LUT = [round(255 * (value / 255 / 12.92 if value <= 10 else ((value / 255 + 0.055) / 1.055) ** 2.4)) for value in range(256)] * 3
# Black and white have equal contrast at this relative luminance.
OVERLAY_POLARITY_LUMINANCE = math.sqrt(0.05 * 1.05) - 0.05
OVERLAY_POLARITY_HYSTERESIS = 0.01
OVERLAY_GAP = 5
# Labels sit this many pixels in from the top and outer edges, so sky frames black text that would
# otherwise merge into the unlit border around the panel.
OVERLAY_MARGIN = 1
# Stars stay this many pixels clear of the clock and temperature glyphs, so a twinkle never reads as part of a digit.
LABEL_STAR_MARGIN = 2
# Notices too wide for the space between the corner labels pause, then scroll.
NOTICE_SCROLL_SPEED = 12
NOTICE_SCROLL_PAUSE = 1.5
NOTICE_SCROLL_SPACING = 16
# OpenWeather condition descriptions; also the set of codes Outside accepts.
WEATHER_DESCRIPTIONS = {
    200: "thunderstorm with light rain",
    201: "thunderstorm with rain",
    202: "thunderstorm with heavy rain",
    210: "light thunderstorm",
    211: "thunderstorm",
    212: "heavy thunderstorm",
    221: "ragged thunderstorm",
    230: "thunderstorm with light drizzle",
    231: "thunderstorm with drizzle",
    232: "thunderstorm with heavy drizzle",
    300: "light intensity drizzle",
    301: "drizzle",
    302: "heavy intensity drizzle",
    310: "light intensity drizzle rain",
    311: "drizzle rain",
    312: "heavy intensity drizzle rain",
    313: "shower rain and drizzle",
    314: "heavy shower rain and drizzle",
    321: "shower drizzle",
    500: "light rain",
    501: "moderate rain",
    502: "heavy intensity rain",
    503: "very heavy rain",
    504: "extreme rain",
    511: "freezing rain",
    520: "light intensity shower rain",
    521: "shower rain",
    522: "heavy intensity shower rain",
    531: "ragged shower rain",
    600: "light snow",
    601: "snow",
    602: "heavy snow",
    611: "sleet",
    612: "light shower sleet",
    613: "shower sleet",
    615: "light rain and snow",
    616: "rain and snow",
    620: "light shower snow",
    621: "shower snow",
    622: "heavy shower snow",
    701: "mist",
    711: "smoke",
    721: "haze",
    731: "sand/dust whirls",
    741: "fog",
    751: "sand",
    761: "dust",
    762: "volcanic ash",
    771: "squalls",
    781: "tornado",
    800: "clear sky",
    801: "few clouds",
    802: "scattered clouds",
    803: "broken clouds",
    804: "overcast clouds",
}
# Clouds and precipitation dim the palette toward slate haze by cover * this amount.
WEATHER_DIM_CLOUDS = 0.0225
WEATHER_DIM_PRECIPITATION = 0.04
# Oklab grade tuned on the LED panel: art colors are muted slightly, then the finished
# frame gets deeper midtones and stronger saturation so the scene does not wash out.
PALETTE_CHROMA = 0.75
PALETTE_CONTRAST = 0.15
FRAME_BLACK_POINT = 0.03
FRAME_GAMMA = 1.36
FRAME_CONTRAST = 0.35
FRAME_CHROMA = 1.6
FRAME_VIBRANCE = 0.25
VIBRANCE_CHROMA = 0.16
SRGB_TO_LINEAR = tuple(value / 255 / 12.92 if value <= 10 else ((value / 255 + 0.055) / 1.055) ** 2.4 for value in range(256))
SRGB_TO_LINEAR_ARRAY = np.array(SRGB_TO_LINEAR)
LUMINANCE_WEIGHTS = np.array([0.2126, 0.7152, 0.0722])
LINEAR_TO_LMS = np.array([[0.4122214708, 0.5363325363, 0.0514459929], [0.2119034982, 0.6806995451, 0.1073969566], [0.0883024619, 0.2817188376, 0.6299787005]])
LMS_TO_OKLAB = np.array([[0.2104542553, 0.7936177850, -0.0040720468], [1.9779984951, -2.4285922050, 0.4505937099], [0.0259040371, 0.7827717662, -0.8086757660]])
OKLAB_TO_LMS = np.linalg.inv(LMS_TO_OKLAB)
LMS_TO_LINEAR = np.linalg.inv(LINEAR_TO_LMS)


def linear_to_srgb(value: float) -> int:
    value = max(0.0, min(1.0, value))
    return round(255 * (value * 12.92 if value <= 0.0031308 else 1.055 * value ** (1 / 2.4) - 0.055))


def mix(a: Color, b: Color, fraction: float) -> Color:
    """Interpolate in linear light so blends keep their brightness instead of turning muddy."""
    fraction = max(0, min(1, fraction))
    return tuple(linear_to_srgb(SRGB_TO_LINEAR[int(x)] + (SRGB_TO_LINEAR[int(y)] - SRGB_TO_LINEAR[int(x)]) * fraction) for x, y in zip(a, b))


def to_oklab(rgb: np.ndarray) -> np.ndarray:
    return np.cbrt(SRGB_TO_LINEAR_ARRAY[rgb] @ LINEAR_TO_LMS.T) @ LMS_TO_OKLAB.T


def from_oklab(lab: np.ndarray) -> np.ndarray:
    linear = np.clip(((lab @ OKLAB_TO_LMS.T) ** 3) @ LMS_TO_LINEAR.T, 0, 1)
    srgb = np.where(linear <= 0.0031308, linear * 12.92, 1.055 * np.power(linear, 1 / 2.4) - 0.055)
    return np.round(srgb * 255).astype(np.uint8)


def grade_oklab(lab: np.ndarray, *, chroma: float, contrast: float, black_point: float = 0, gamma: float = 1, vibrance: float = 0) -> np.ndarray:
    lightness = lab[..., 0]
    if black_point:
        lightness = np.clip((lightness - black_point) / (1 - black_point), 0, 1)
    if gamma != 1:
        lightness = np.power(np.clip(lightness, 0, 1), gamma)
    if contrast:
        curve = np.clip(lightness, 0, 1)
        lightness = lightness + (curve * curve * (3 - 2 * curve) - lightness) * contrast
    # Vibrance lifts muted colors more than already-saturated ones.
    scale = chroma * (1 + vibrance * (1 - np.clip(np.hypot(lab[..., 1], lab[..., 2]) / VIBRANCE_CHROMA, 0, 1)))
    return np.stack([lightness, lab[..., 1] * scale, lab[..., 2] * scale], axis=-1)


def grain(x: int, y: int, seed: int = 0) -> int:
    return ((x * 73 + y * 151 + seed * 199) ^ (x * y * 13)) % 97


@dataclass(frozen=True)
class Palette:
    top: Color
    middle: Color
    horizon: Color
    far: Color
    ridge: Color
    field: Color
    foreground: Color
    grass: Color
    leaf: Color
    leaf_light: Color
    leaf_dark: Color
    trunk: Color
    roof: Color
    hut: Color
    trim: Color
    water: Color
    glint: Color
    animal: Color
    snowcap: Color
    shingle: Color
    door: Color
    dog: Color


DUSK = Palette(
    (24, 46, 82),
    (99, 105, 136),
    (241, 162, 110),
    (95, 99, 125),
    (43, 71, 81),
    (62, 88, 76),
    (22, 48, 48),
    (116, 132, 94),
    (85, 84, 73),
    (159, 130, 78),
    (35, 56, 59),
    (32, 42, 49),
    (57, 47, 60),
    (190, 138, 98),
    (235, 198, 139),
    (68, 102, 121),
    (220, 163, 122),
    (170, 155, 122),
    (238, 196, 186),
    (76, 50, 46),
    (66, 42, 36),
    (242, 212, 174),
)
DAY = Palette(
    (48, 130, 175),
    (100, 175, 191),
    (194, 213, 181),
    (99, 147, 143),
    (54, 106, 91),
    (104, 153, 79),
    (43, 94, 53),
    (164, 183, 86),
    (63, 125, 65),
    (148, 181, 74),
    (40, 86, 57),
    (80, 62, 47),
    (67, 65, 72),
    (200, 154, 106),
    (239, 220, 171),
    (55, 147, 169),
    (167, 219, 208),
    (166, 119, 73),
    (232, 238, 245),
    (96, 62, 44),
    (84, 54, 36),
    (238, 228, 198),
)
NIGHT = Palette(
    (5, 11, 28),
    (16, 29, 55),
    (53, 67, 91),
    (36, 48, 70),
    (23, 42, 55),
    (29, 51, 51),
    (13, 30, 35),
    (59, 79, 60),
    (46, 62, 60),
    (83, 98, 70),
    (26, 44, 47),
    (18, 26, 34),
    (23, 28, 43),
    (86, 72, 64),
    (139, 149, 146),
    (34, 65, 85),
    (129, 159, 171),
    (122, 127, 108),
    (122, 137, 162),
    (34, 27, 31),
    (30, 23, 22),
    (116, 114, 106),
)
MATERIALS = tuple(field.name for field in fields(Palette))
INDEX = {name: index + 1 for index, name in enumerate(MATERIALS)}
INDEX["hill"] = len(MATERIALS) + 1
INDEX["peak"] = len(MATERIALS) + 2
INDEX["chimney"] = len(MATERIALS) + 3
INDEX["glass"] = len(MATERIALS) + 4
# One prominent peak right of center keeps the rest of the horizon low so the night sky stays open.
MOUNTAIN = ((62, 23), (66, 22), (70, 20), (74, 17), (77, 15), (80, 14), (83, 13), (86, 14), (89, 15), (92, 17), (96, 20), (100, 21), (106, 23), (127, 23))
MOUNTAIN_SUMMIT = min(MOUNTAIN, key=lambda point: point[1])
# The east (left, sunrise) face runs from the summit down this spur to the foot of the mountain; the rest is the west face.
MOUNTAIN_EAST_FACE = ((83, 13), (80, 14), (77, 15), (74, 17), (70, 20), (66, 22), (62, 23), (78, 23), (80, 19), (82, 15))
# The mountain is darkened in linear light so it stands out from the bright horizon behind it; with the sun
# down or hidden, its east face is then lifted back toward the horizon color.
MOUNTAIN_SHADE, MOUNTAIN_LIT = 0.3, 0.16
# A low sun rakes the mountain: the face toward it warms and the other falls into cool shadow. The effect ramps
# in over the first pair of sun altitudes (degrees) and eases over the second, to MOUNTAIN_DAY_LIGHT of its
# strength on the mountain (clouds lose it entirely) while the sun is high.
SUN_RAKE_RISE, SUN_RAKE_FADE = (-4, 0), (6, 28)
MOUNTAIN_DAY_LIGHT = 0.45
MOUNTAIN_SUNLIT, MOUNTAIN_SHADOWED = 0.3, 0.45
# The faces trade light gradually over this many columns of the sun's path, centered on the summit's column.
MOUNTAIN_TERMINATOR = 24
# Cloud cover that blocks direct sunlight, so overcast skies cast no shadows.
SUN_BLOCK_COVER = 0.8
# The mountain's shadow in the warm air on the side away from a low sun: strongest over the first pair of sun
# altitudes and gone over the second. Its edge climbs (sun below the horizon) or sinks this many rows per column
# per degree, it fades out SKY_SHADOW_LENGTH pixels from the mountain's outline, and it is weaker while the sun
# is within SKY_SHADOW_ALIGN columns of the summit, where the shadow points at the viewer.
SKY_SHADOW_RISE, SKY_SHADOW_FADE = (-8, -3), (3, 14)
SKY_SHADOW_SLOPE = 0.06
SKY_SHADOW_LENGTH = 48
SKY_SHADOW_DEPTH = 0.7
SKY_SHADOW_DIM = 0.5
SKY_SHADOW_ALIGN = 24
# Clouds turn their lit side toward the sun over this many columns either side of it.
CLOUD_TERMINATOR = 16
CLOUD_SHADOW_DEPTH = 1.3
TREE_X, TREE_CANOPY_Y = 111, 15
# Small conifers flanking the hut: (trunk x, base row, height); the apex is at row base - height.
CONIFERS = ((4, 28, 12), (39, 25, 7))
# The hut stands on row 26, just above the fence posts, between the lamp's lens (x <= 18) and the right conifer.
HUT_WALLS = (20, 20, 35, 26)
HUT_ROOF = ((18, 20), (27, 14), (28, 14), (37, 20))
# Snow settles along the roof's top edge, above the eave line.
HUT_SNOW = ((18, 19), (27, 14), (28, 14), (37, 19))
HUT_DOOR = (26, 22, 29, 26)
HUT_KNOB = (28, 24)
HUT_WINDOWS = ((22, 21, 24, 23), (31, 21, 33, 23))
# A small stone chimney on the right roof slope: body box, cap row, and the flue mouth the smoke leaves from.
CHIMNEY = (32, 15, 33, 18)
CHIMNEY_CAP = (32, 14, 33, 14)
CHIMNEY_FLUE = (32.5, 13.5)
# The windows are lit while the yard lamp is; lit glass spills WINDOW_HALO of its light onto the wall around it.
WINDOW_LIGHT = (255, 196, 112)
WINDOW_HALO = 0.12
LAMP_POST_X = 14
LAMP_LENS = (17, 17)
LAMP_GROUND_Y = 26
LAMP_WARMUP_SECONDS = 40
# Sun altitude (degrees) at which the scene palette becomes pure night.
NIGHT_ALTITUDE = -10
# Lights start during twilight, independently of the palette and wildlife's nightfall.
LAMP_ALTITUDE = -5
LAMP_LIGHT = (255, 200, 120)
LAMP_GLOW = (255, 236, 190)
# A full, lobed maple: a 2 px trunk forks into limbs ((points), width) under a shaded core crown
# ringed by nine small lobes, which gives a scalloped edge instead of one smooth blob.
TREE_LIMBS = (
    (((111, 31), (111, 22)), 2),
    (((111, 23), (107, 19), (104, 16), (102, 13)), 1),
    (((112, 23), (116, 19), (119, 16), (120, 13)), 1),
    (((111, 22), (111, 16), (110, 11)), 1),
    (((111, 18), (115, 14), (116, 11)), 1),
    (((111, 18), (107, 15), (106, 11)), 1),
    (((107, 19), (103, 19)), 1),
    (((116, 19), (120, 19)), 1),
)
TREE_FLARE = ((109, 31), (114, 31))
TREE_TWIG_LENGTH = 2.34
TREE_CROWN = (111, 14.8)
# Foliage clumps, back to front: (x, y, rx, ry).
TREE_CLUMPS = (
    (*TREE_CROWN, 6.84, 4.32),
    *((TREE_CROWN[0] + 7.38 * math.cos(angle), TREE_CROWN[1] + 4.14 * math.sin(angle), 2.61, 2.16) for angle in (-math.pi / 2 + i * 2 * math.pi / 9 for i in range(9))),
)
# The temperature label owns rows 1-6; leaves never start above this row.
TREE_FOLIAGE_TOP = 7
TREE_BLOSSOMS = ((-8, -3), (-2, -5), (5, 1), (4, 2), (7, -3))
# The maple's year as (day of the year, value) keyframes, days counted from January 1 = 0 in a non-leap northern
# year; the south runs six months behind. Cover is the share of leaves on the tree: it leafs out from mid-March,
# holds until October 10, is mostly bare by mid-November and fully bare by December 1.
MAPLE_COVER = ((73, 0), (94, 0.15), (114, 0.6), (129, 1), (282, 1), (292, 0.9), (304, 0.62), (315, 0.28), (323, 0.12), (334, 0))
# How far the leaves have turned: from September 1, outer and upper leaves first, peaking in late October.
MAPLE_TURN = ((243, 0), (258, 0.15), (273, 0.5), (290, 0.95), (300, 1))
# The last leaves fade toward russet through November.
MAPLE_WITHER = ((304, 0), (334, 0.75))
# Spring's fresh green and pink tint eases in through March and out through May, so summer follows without a jump.
MAPLE_SPRING = ((59, 0), (80, 1), (129, 1), (150, 0))
# Each leaf starts turning at its own point along MAPLE_TURN, spread over the first MAPLE_TURN_SPREAD of it, and
# takes MAPLE_TURN_SPAN of it to reach full color.
MAPLE_TURN_SPREAD, MAPLE_TURN_SPAN = 0.7, 0.3
# Fall colors in daylight, before the frame grade, which saturates them a lot (these come out gold, orange, red and
# crimson; brighter ones all clip to the same flat red): (leaf_dark, leaf, leaf_light) for each stop, from the yellow
# interior out to the crimson crown. Each leaf takes a color between two neighboring stops.
MAPLE_AUTUMN = (
    ((150, 130, 60), (206, 184, 96), (226, 210, 130)),
    ((160, 104, 58), (212, 146, 84), (230, 176, 110)),
    ((140, 72, 56), (186, 104, 80), (214, 136, 108)),
    ((110, 56, 58), (160, 78, 76), (196, 112, 104)),
)
# Above 1, more of the canopy takes the yellow and orange stops than the red ones.
MAPLE_AUTUMN_BIAS = 1.25
MAPLE_WITHERED = ((84, 60, 40), (128, 88, 58), (160, 120, 84))
# Twig pixels appear one by one as the cover drops from the first value to the second.
MAPLE_TWIG_COVER = (0.95, 0.55)


def blend_palette(a: Palette, b: Palette, fraction: float) -> Palette:
    return Palette(*(mix(getattr(a, name), getattr(b, name), fraction) for name in MATERIALS))


def precipitation(environment: "OutsideEnvironment") -> tuple[float, float]:
    w = environment.weather
    if w.code is None:
        return 0, 0
    rain, snow = w.rain, w.snow
    if rain is None:
        rain = 0.35 if 300 <= w.code < 400 else 1.2 if 200 <= w.code < 300 or 500 <= w.code < 600 or w.code in (611, 612, 613, 615, 616) else 0
    if snow is None:
        snow = 0.7 if 600 <= w.code < 700 else 0
    return rain, snow


def cloud_cover(environment: "OutsideEnvironment") -> float:
    w = environment.weather
    if w.clouds is not None:
        return w.clouds
    if w.code is None:
        return 0.25
    return {800: 0, 801: 0.15, 802: 0.4, 803: 0.7, 804: 1}.get(w.code, 0.85)


def moonlight(environment: "OutsideEnvironment") -> float:
    if environment.moon_altitude is None or environment.moon_altitude <= 0:
        return 0
    fraction = (1 - math.cos(math.radians(environment.moon_phase))) / 2
    return fraction * min(1, environment.moon_altitude / 25) * (1 - cloud_cover(environment) * 0.8)


def keyframes(points: tuple[tuple[float, float], ...], day: float) -> float:
    """Linear between (day, value) points, holding the first and last values outside them."""
    if day <= points[0][0]:
        return points[0][1]
    for (d0, v0), (d1, v1) in pairwise(points):
        if day <= d1:
            return v0 + (v1 - v0) * (day - d0) / (d1 - d0)
    return points[-1][1]


@dataclass(frozen=True)
class Foliage:
    cover: float
    turn: float
    wither: float
    spring: float


# Stands in for a missing date: the middle of each season.
SEASON_MIDDLE_DAY = {"winter": 15, "spring": 105, "summer": 196, "autumn": 288}


def foliage_state(environment: "OutsideEnvironment") -> Foliage:
    """The maple on the displayed date, read along the MAPLE_* keyframes; in steps of a 64th, so its layers stay cached."""
    shown = environment.local_date
    if shown is None:
        day = SEASON_MIDDLE_DAY[environment.season]
    else:
        month = shown.month if environment.hemisphere == "north" else (shown.month + 5) % 12 + 1
        day = date(2001, month, min(shown.day, calendar.monthrange(2001, month)[1])).timetuple().tm_yday - 1

    def step(value: float) -> float:
        return round(value * 64) / 64

    return Foliage(step(keyframes(MAPLE_COVER, day)), step(keyframes(MAPLE_TURN, day)), step(keyframes(MAPLE_WITHER, day)), step(keyframes(MAPLE_SPRING, day)))


def scene_daylight(environment: "OutsideEnvironment") -> float:
    altitude = 0 if environment.sun_altitude is None else environment.sun_altitude
    return max(0.12, min(1, (altitude + 10) / 20))


def scene_palette(environment: "OutsideEnvironment") -> Palette:
    altitude = environment.sun_altitude
    altitude = 0 if altitude is None else altitude
    if altitude < 0:
        palette = blend_palette(NIGHT, DUSK, 1 - altitude / NIGHT_ALTITUDE)
    else:
        palette = blend_palette(DUSK, DAY, altitude / 14)
    daylight = scene_daylight(environment)
    foliage = foliage_state(environment)
    # The maple takes its own fall colors (maple_layers); the meadow browns along with it.
    if foliage.turn > 0:
        palette = replace(palette, grass=mix(palette.grass, (167, 142, 76), daylight * 0.2 * foliage.turn))
    if foliage.spring > 0:
        tint = daylight * foliage.spring
        palette = replace(palette, leaf=mix(palette.leaf, (112, 145, 82), tint * 0.5), leaf_light=mix(palette.leaf_light, (210, 176, 169), tint * 0.65), field=mix(palette.field, (108, 141, 84), tint * 0.3))
    if environment.season == "winter":
        palette = replace(palette, field=mix(palette.field, (132, 135, 119), daylight * 0.65), foreground=mix(palette.foreground, (77, 92, 92), daylight * 0.55), grass=mix(palette.grass, (153, 150, 121), daylight * 0.5))
    rain, snow = precipitation(environment)
    temperature = environment.weather.temperature
    if temperature is not None and temperature <= 32 and snow == 0:
        palette = replace(palette, grass=mix(palette.grass, (181, 199, 195), daylight * 0.35), water=mix(palette.water, (131, 168, 180), daylight * 0.25))
    if snow > 0:
        palette = replace(palette, field=mix(palette.field, (207, 218, 226), daylight * 0.85 + 0.1), foreground=mix(palette.foreground, (151, 180, 199), daylight * 0.8 + 0.1), grass=mix(palette.grass, (236, 235, 226), daylight * 0.75))
    holidays = holiday_features(environment)
    if HALLOWEEN in holidays:
        eerie = holiday_darkness(environment)
        palette = replace(palette, top=mix(palette.top, HALLOWEEN_SKY_TOP, eerie * 0.55), middle=mix(palette.middle, HALLOWEEN_SKY_MIDDLE, eerie * 0.45))
    if ST_PATRICKS in holidays:
        # The pond is dyed green; the dye keeps the water's brightness, so the pond still darkens at night.
        dye = tuple(round(value * max(palette.water) / max(DAY.water)) for value in POND_DYE)
        sheen = tuple(round(value * max(palette.glint) / max(DAY.glint)) for value in POND_DYE_GLINT)
        palette = replace(palette, water=mix(palette.water, dye, POND_DYE_MIX), glint=mix(palette.glint, sheen, POND_DYE_MIX))
    # Vesuvius's ash darkens the sky and dims the land, in steps so the cached palettes and landscapes are reused.
    ash = round(vesuvius_ash(environment) * 24) / 24
    if ash > 0:
        top, middle, horizon = VESUVIUS_ASH_SKY
        palette = replace(palette, top=mix(palette.top, top, ash * VESUVIUS_ASH_SKY_MIX), middle=mix(palette.middle, middle, ash * VESUVIUS_ASH_SKY_MIX), horizon=mix(palette.horizon, horizon, ash * VESUVIUS_ASH_SKY_MIX))
        palette = Palette(*(mix(getattr(palette, name), VESUVIUS_ASH_HAZE, ash * VESUVIUS_ASH_LAND_MIX) for name in MATERIALS))
    dim = cloud_cover(environment) * (WEATHER_DIM_PRECIPITATION if rain or snow else WEATHER_DIM_CLOUDS)
    return graded_palette(Palette(*(mix(getattr(palette, name), (45, 60, 75), dim) for name in MATERIALS)))


@lru_cache(maxsize=512)
def graded_palette(palette: Palette) -> Palette:
    lab = grade_oklab(to_oklab(np.array([getattr(palette, name) for name in MATERIALS])), chroma=PALETTE_CHROMA, contrast=PALETTE_CONTRAST)
    return Palette(*(tuple(int(value) for value in color) for color in from_oklab(lab)))


def grade_frame(image: Image.Image) -> Image.Image:
    lab = grade_oklab(to_oklab(np.asarray(image)), chroma=FRAME_CHROMA, contrast=FRAME_CONTRAST, black_point=FRAME_BLACK_POINT, gamma=FRAME_GAMMA, vibrance=FRAME_VIBRANCE)
    return Image.fromarray(from_oklab(lab), "RGB")


def geometry(hut: bool = True) -> tuple[Image.Image, Image.Image, Image.Image, tuple[tuple[int, int, str, int], ...]]:
    """The land, the leafy and bare tree masks and the maple's leaf pixels; without the hut when `hut` is False."""
    land = Image.new("P", (WIDTH, HEIGHT), 0)
    d = ImageDraw.Draw(land)

    def hill(points, material):
        d.polygon([(0, 31), *points, (127, 31)], fill=INDEX[material])

    hill([*MOUNTAIN], "far")
    d.polygon(MOUNTAIN_EAST_FACE, fill=INDEX["peak"])
    hill([(0, 23), (20, 22), (35, 23), (57, 22), (76, 23), (97, 22), (127, 23)], "hill")
    for x in range(0, 100, 4):
        height = 2 + grain(x, 24) % 3
        if grain(x, 24, 3) < 55:
            d.ellipse((x - 2, 24 - height, x + 2, 24), fill=INDEX["ridge"])
        else:
            d.polygon([(x, 24 - height), (x - 2, 24), (x + 2, 24)], fill=INDEX["ridge"])
    hill([(0, 26), (29, 25), (51, 27), (82, 25), (110, 26), (127, 25)], "field")
    # Wood hut: plank walls with corner posts, a shingled roof, a front door with a knob and a window either side.
    if hut:
        left, top, right, bottom = HUT_WALLS
        d.rectangle(HUT_WALLS, fill=INDEX["hut"])
        for y in range(top + 2, bottom + 1, 2):
            d.line((left, y, right, y), fill=INDEX["trunk"])
        d.line((left, top, left, bottom), fill=INDEX["trunk"])
        d.line((right, top, right, bottom), fill=INDEX["trunk"])
        d.polygon(HUT_ROOF, fill=INDEX["shingle"])
        (eave_left, eave), (ridge_left, ridge), _, (eave_right, _) = HUT_ROOF
        for y in (ridge + 2, ridge + 4):
            inset = math.ceil((eave - y) * (ridge_left - eave_left) / (eave - ridge))
            d.line((eave_left + inset, y, eave_right - inset, y), fill=INDEX["trunk"])
        d.line(HUT_ROOF[:2], fill=INDEX["trunk"])
        d.line((eave_left, eave, eave_right, eave), fill=INDEX["trunk"])
        d.rectangle(CHIMNEY, fill=INDEX["chimney"])
        d.rectangle(CHIMNEY_CAP, fill=INDEX["roof"])
        for window in HUT_WINDOWS:
            d.rectangle(window, fill=INDEX["glass"])
        d.rectangle(HUT_DOOR, fill=INDEX["door"])
        d.point(HUT_KNOB, fill=INDEX["trim"])
    # Yard lamp: a post with an arm reaching toward the hut and a hood that shines down.
    lens_x, lens_y = LAMP_LENS
    d.line((LAMP_POST_X, lens_y - 1, LAMP_POST_X, LAMP_GROUND_Y), fill=INDEX["roof"])
    d.line((LAMP_POST_X - 1, LAMP_GROUND_Y, LAMP_POST_X + 1, LAMP_GROUND_Y), fill=INDEX["roof"])
    d.line((LAMP_POST_X, lens_y - 1, lens_x + 1, lens_y - 1), fill=INDEX["roof"])
    d.line((lens_x - 1, lens_y, lens_x + 1, lens_y), fill=INDEX["roof"])
    for x, base, height in CONIFERS:
        d.line((x, base - height, x, base), fill=INDEX["trunk"])
        for offset in range(2, height - 1, 2):
            w, y = max(1, offset // 3), base - height + offset
            d.polygon([(x, y - 2), (x - w, y + 1), (x + w, y + 1)], fill=INDEX["leaf_dark"])
            d.line((x - w, y + 1, x, y), fill=INDEX["leaf"])
    hill([(0, 29), (20, 28), (45, 30), (79, 28), (102, 29), (127, 28)], "foreground")
    for y in range(29, 32):
        for x in range(WIDTH):
            if grain(x, y, 2) < 9:
                d.point((x, y), fill=INDEX["grass"])
    d.ellipse((51, 26, 80, 29), fill=INDEX["water"])
    d.line((3, 28, 40, 28), fill=INDEX["grass"])
    for x in range(3, 41, 6):
        d.line((x, 27, x, 31), fill=INDEX["trunk"])
        d.point((x, 27), fill=INDEX["trim"])
    leafy = Image.new("P", (WIDTH, HEIGHT), 0)
    bare = Image.new("P", (WIDTH, HEIGHT), 0)
    trunk = INDEX["trunk"]
    for mask in (leafy, bare):
        td = ImageDraw.Draw(mask)
        for points, width in TREE_LIMBS:
            td.line(points, fill=trunk, width=width)
            if width > 1:
                # PIL centers wide lines; fill the joints so bends stay solid.
                for x, y in points[1:-1]:
                    td.rectangle((x, y, x + width - 1, y), fill=trunk)
        td.line(TREE_FLARE, fill=trunk)
    # Winter twigs: two fan out from each limb tip, and one leaves the last bend of longer limbs.
    td = ImageDraw.Draw(bare)
    for points, width in TREE_LIMBS:
        if width > 1:
            continue
        (x0, y0), (x1, y1) = points[-2:]
        angle = math.atan2(y1 - y0, x1 - x0)
        for turn in (-0.62, 0.55):
            td.line((x1, y1, round(x1 + math.cos(angle + turn) * TREE_TWIG_LENGTH), round(y1 + math.sin(angle + turn) * TREE_TWIG_LENGTH)), fill=trunk)
        if len(points) >= 3:
            (mx, my), (nx, ny) = points[-3:-1]
            angle = math.atan2(ny - my, nx - mx) + (-0.9 if nx < TREE_X else 0.9)
            td.line((nx, ny, round(nx + math.cos(angle) * TREE_TWIG_LENGTH * 0.8), round(ny + math.sin(angle) * TREE_TWIG_LENGTH * 0.8)), fill=trunk)
    # Foliage: each pixel belongs to the front-most clump containing it. Clumps are shaded from the
    # upper left, a front lobe casts a dark rim onto the clump behind it, and a few pixels open to the sky.
    owner = {}
    for y in range(TREE_FOLIAGE_TOP, HEIGHT):
        for x in range(TREE_X - 14, min(WIDTH, TREE_X + 15)):
            for index, (cx, cy, rx, ry) in enumerate(TREE_CLUMPS):
                nx, ny = (x - cx) / rx, (y - cy) / ry
                if nx * nx + ny * ny < 1 + (grain(x, y, 12 + index) - 48) / 210:
                    owner[x, y] = (index, nx, ny)
    pixels = leafy.load()
    leaves = []
    for (x, y), (index, nx, ny) in owner.items():
        n = grain(x, y, 31)
        shade = -(0.55 * nx + 0.85 * ny) + (n - 48) / 160
        material = "leaf_light" if shade > 0.42 else "leaf_dark" if shade < -0.38 else "leaf"
        above, left = owner.get((x, y - 1)), owner.get((x - 1, y))
        if (above and above[0] > index) or (left and left[0] > index and n < 60):
            material = "leaf_dark"
        if owner.get((x, y + 1)) is None and material == "leaf_light":
            material = "leaf"
        if n < 4 and shade < 0.2:
            continue
        pixels[x, y] = INDEX[material]
        leaves.append((x, y, material, index))
    return land, leafy, bare, tuple(leaves)


LAND, LEAFY_TREE, BARE_TREE, MAPLE_LEAF_PIXELS = geometry()
CHIMNEY_MASK = Image.new("L", (WIDTH, HEIGHT), 0)
ImageDraw.Draw(CHIMNEY_MASK).rectangle(CHIMNEY, fill=255)
ImageDraw.Draw(CHIMNEY_MASK).rectangle(CHIMNEY_CAP, fill=255)
# Wall pixels beside the window glass, which catch some of its light; the roof's eave above them stays dark.
WINDOW_GLASS = {(x, y) for x0, y0, x1, y1 in HUT_WINDOWS for x in range(x0, x1 + 1) for y in range(y0, y1 + 1)}
WINDOW_HALO_PIXELS = tuple(sorted({(x + dx, y + dy) for x, y in WINDOW_GLASS for dx, dy in ((-1, 0), (1, 0), (0, -1), (0, 1)) if y + dy > HUT_ROOF[0][1]} - WINDOW_GLASS))
TREE_FOLIAGE = LEAFY_TREE.point([value if value in (INDEX["leaf"], INDEX["leaf_light"], INDEX["leaf_dark"]) else 0 for value in range(256)])
TREE_WOOD = LEAFY_TREE.point([value if value == INDEX["trunk"] else 0 for value in range(256)])
# The bare tree's twigs and the cover below which each one shows.
MAPLE_TWIG_YS, MAPLE_TWIG_XS = np.nonzero((np.asarray(BARE_TREE) != 0) & (np.asarray(TREE_WOOD) == 0))
MAPLE_TWIG_AT = MAPLE_TWIG_COVER[1] + (MAPLE_TWIG_COVER[0] - MAPLE_TWIG_COVER[1]) * np.array([grain(x, y, 71) / 96 for x, y in zip(MAPLE_TWIG_XS, MAPLE_TWIG_YS)])


def maple_leaves() -> tuple[np.ndarray, ...]:
    """Per leaf pixel: column, row, shade (0 dark, 1 mid, 2 light), drop order, turn start and daylight fall color.
    Outer and upper leaves turn first and fall first, in small clusters; the crown turns red, the interior yellow."""
    xs = np.array([x for x, _, _, _ in MAPLE_LEAF_PIXELS])
    ys = np.array([y for _, y, _, _ in MAPLE_LEAF_PIXELS])
    shades = np.array([("leaf_dark", "leaf", "leaf_light").index(material) for _, _, material, _ in MAPLE_LEAF_PIXELS])
    clumps = np.array([grain(index, index * 3, 47) / 96 for _, _, _, index in MAPLE_LEAF_PIXELS])
    cx, cy = TREE_CROWN
    outer = np.clip(np.hypot((xs - cx) / 14, (ys - cy) / 8.5), 0, 1)
    upper = np.clip((cy - ys) / 8, -1, 1)

    def noise(seed: int, block: int) -> np.ndarray:
        return np.array([grain(x // block, y // block, seed) / 96 for x, y in zip(xs, ys)])

    def order(score: np.ndarray) -> np.ndarray:
        """Each leaf's place, 0 to 1, when sorted by score."""
        return np.argsort(np.argsort(score, kind="stable"), kind="stable") / len(score)

    drop = order(0.45 * noise(53, 2) + 0.2 * noise(59, 1) + 0.35 * outer)
    turn_at = (1 - order(0.45 * outer + 0.25 * upper + 0.3 * noise(61, 2))) * MAPLE_TURN_SPREAD
    stops = np.array(MAPLE_AUTUMN, float)
    position = order(0.45 * outer + 0.25 * clumps + 0.3 * noise(67, 3)) ** MAPLE_AUTUMN_BIAS * (len(stops) - 1)
    low = np.minimum(position.astype(int), len(stops) - 2)
    fraction = (position - low)[:, None]
    fall = stops[low, shades] * (1 - fraction) + stops[low + 1, shades] * fraction
    return xs, ys, shades, drop, turn_at, fall


MAPLE_XS, MAPLE_YS, MAPLE_SHADES, MAPLE_DROP, MAPLE_TURN_AT, MAPLE_FALL = maple_leaves()
MAPLE_CLUMPS = np.array([index for _, _, _, index in MAPLE_LEAF_PIXELS])
# Leaves in the crown's core, which holds still and shows behind a lobe that leans away.
MAPLE_CORE = ((MAPLE_XS - TREE_CROWN[0]) / TREE_CLUMPS[0][2]) ** 2 + ((MAPLE_YS - TREE_CROWN[1]) / TREE_CLUMPS[0][3]) ** 2 < 1
MAPLE_TWIST_PHASE = np.array([grain(x, y, 83) / 96 * math.tau for x, y in zip(MAPLE_XS, MAPLE_YS)])
MAPLE_CLUMP_AT = {(x, y): index for x, y, _, index in MAPLE_LEAF_PIXELS}


@lru_cache(maxsize=64)
def clump_at(x: int, y: int) -> int:
    """The foliage clump at a canopy point, or the nearest leaf's, so things on the canopy move with their lobe."""
    if (x, y) in MAPLE_CLUMP_AT:
        return MAPLE_CLUMP_AT[x, y]
    return int(MAPLE_CLUMPS[np.argmin((MAPLE_XS - x) ** 2 + (MAPLE_YS - y) ** 2)])


@lru_cache(maxsize=96)
def maple_layers(palette: Palette, foliage: Foliage, daylight: float) -> tuple[Image.Image | None, Image.Image | None]:
    """(twigs, leaves) as RGBA layers. Twigs appear behind the leaves as the canopy thins. A turned leaf is as bright
    as the green it replaces and fades back into it as daylight goes, so the colors go out at night."""
    twigs = None
    shown = MAPLE_TWIG_AT > foliage.cover
    if shown.any():
        rgba = np.zeros((HEIGHT, WIDTH, 4), np.uint8)
        rgba[MAPLE_TWIG_YS[shown], MAPLE_TWIG_XS[shown]] = (*palette.trunk, 255)
        twigs = Image.fromarray(rgba, "RGBA")
    present = MAPLE_DROP < foliage.cover
    if not present.any():
        return twigs, None
    shades = np.array([palette.leaf_dark, palette.leaf, palette.leaf_light], float)
    day = graded_palette(DAY)
    reference = np.array([day.leaf_dark, day.leaf, day.leaf_light], float)
    green = shades[MAPLE_SHADES]
    fall = MAPLE_FALL + (np.array(MAPLE_WITHERED, float)[MAPLE_SHADES] - MAPLE_FALL) * foliage.wither
    light = (shades.sum(axis=1) / reference.sum(axis=1))[MAPLE_SHADES][:, None]
    lit = green + (np.minimum(fall * light, 255) - green) * daylight
    turned = np.clip((foliage.turn - MAPLE_TURN_AT) / MAPLE_TURN_SPAN, 0, 1)[:, None]
    colors = np.rint(green + (lit - green) * turned).astype(np.uint8)
    rgba = np.zeros((HEIGHT, WIDTH, 4), np.uint8)
    rgba[MAPLE_YS[present], MAPLE_XS[present], :3] = colors[present]
    rgba[MAPLE_YS[present], MAPLE_XS[present], 3] = 255
    return twigs, Image.fromarray(rgba, "RGBA")


# The Big Dipper (Ursa Major) right of the mountain, projected from the real stars at 0.7 px per degree in its
# autumn-evening pose (bowl upright, handle to the left), turned 20 degrees to level the handle:
# (x, y, peak brightness from magnitude, color). Dubhe and Merak, the pointers, form the bowl's right edge.
BIG_DIPPER = (
    (81, 5, 0.98, (232, 240, 255)),  # Alkaid
    (85, 4, 0.87, (232, 240, 255)),  # Mizar
    (88, 4, 1.0, (232, 240, 255)),  # Alioth
    (92, 5, 0.55, (232, 240, 255)),  # Megrez
    (93, 8, 0.81, (232, 240, 255)),  # Phecda
    (99, 7, 0.83, (232, 240, 255)),  # Merak
    (99, 3, 1.0, (255, 222, 180)),  # Dubhe
)
# The other constellations use the Dipper's brightness scale, peak = min(1, 1 - 0.29 * (magnitude - 1.8)), and are
# drawn as seen when facing them. Orion's three belt stars sit just left of center, projected at 2.2 px per degree
# (larger than the Dipper so they separate) with the spacing evened out.
ORION_BELT = (
    (54, 11, 1.0, (218, 230, 255)),  # Alnitak
    (57, 9, 1.0, (218, 230, 255)),  # Alnilam
    (60, 7, 0.87, (218, 230, 255)),  # Mintaka
)
# South of the equator Orion stands on his head: the belt is the base of "the Saucepan" and the sword its handle,
# rising above the belt. The same projection turned 180 degrees, set lower to leave room for the handle.
SAUCEPAN = (
    (54, 15, 0.87, (218, 230, 255)),  # Mintaka
    (57, 13, 1.0, (218, 230, 255)),  # Alnilam
    (60, 11, 1.0, (218, 230, 255)),  # Alnitak
    (56, 5, 0.25, (218, 230, 255)),  # 42 Orionis
    (56, 4, 0.36, (232, 222, 236)),  # The Orion Nebula's Trapezium
    (56, 3, 0.72, (218, 230, 255)),  # Iota Orionis, the handle's tip
)
# The Southern Cross (Crux) where the Dipper stands in the north, upright as it is when highest, with its
# Pointers (Alpha and Beta Centauri) leading up to it from the lower left. Projected at 1.4 px per degree, turned 10 degrees.
SOUTHERN_CROSS = (
    (94, 2, 1.0, (255, 196, 150)),  # Gacrux, a red giant
    (91, 5, 1.0, (222, 232, 255)),  # Mimosa
    (97, 5, 0.71, (222, 232, 255)),  # Delta Crucis
    (95, 7, 0.48, (232, 240, 255)),  # Epsilon Crucis
    (94, 10, 1.0, (222, 232, 255)),  # Acrux
)
POINTERS = (
    (71, 9, 1.0, (255, 240, 214)),  # Alpha Centauri
    (78, 7, 1.0, (222, 232, 255)),  # Hadar (Beta Centauri)
)
# Each hemisphere's star groups; the hemisphere comes from SENSOR_LAT (or the Outside lab). The Pointers share the
# Cross's field-star clearing, so no stray star breaks the line between them.
CONSTELLATIONS = {"north": (BIG_DIPPER, ORION_BELT), "south": (SOUTHERN_CROSS + POINTERS, SAUCEPAN)}
# Haze near the horizon hides faint stars, so field stars stay more than this many pixels from any land.
STAR_HORIZON_CLEARANCE = 4
LAND_ROWS, LAND_COLUMNS = np.nonzero(np.asarray(LAND))


def field_stars(groups) -> tuple[tuple[int, int, int], ...]:
    # Random field stars keep a 3 px berth around each star group so its shape reads cleanly.
    bounds = [(min(s[0] for s in g) - 3, min(s[1] for s in g) - 3, max(s[0] for s in g) + 3, max(s[1] for s in g) + 3) for g in groups]
    return tuple(
        (x, y, grain(x, y, 5))
        for y in range(1, 21)
        for x in range(2, 126)
        if grain(x, y, 9) < 2
        and not any(left <= x <= right and top <= y <= bottom for left, top, right, bottom in bounds)
        and np.min(np.hypot(LAND_COLUMNS - x, LAND_ROWS - y)) > STAR_HORIZON_CLEARANCE
    )


STARS = {hemisphere: field_stars(groups) for hemisphere, groups in CONSTELLATIONS.items()}
CONSTELLATION_STARS = {hemisphere: tuple(star for group in groups for star in group) for hemisphere, groups in CONSTELLATIONS.items()}
STAR_COLORS = ((232, 244, 255), (255, 239, 207), (225, 231, 255))
RIPPLES = ((60, 27, 15, 0), (55, 28, 9, 2.3), (68, 29, 7, 4.5))
PARTICLES = tuple((grain(i, 3) / 97 * 128, grain(i, 9) / 97 * 35, 0.7 + grain(i, 5) / 97, grain(i, 7)) for i in range(80))
MOON_DIAMETER = 7
# Photo samples per sign pixel along each axis; the phase is cut at this resolution and averaged
# down, so the limb and terminator land on partial pixels instead of stepping on and off.
MOON_SUPERSAMPLE = 32
MOON_LIT = (239, 226, 186)
MOON_EARTHSHINE = (76, 82, 94)
# How much of the photo's albedo range survives: 1 keeps the full maria contrast, 0 paints a flat disk.
MOON_TEXTURE_CONTRAST = 0.7


@lru_cache(maxsize=1)
def moon_textures() -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Linear albedo of the sunlit and earthshine photos (1 = bright highlands) and the disk coverage, supersampled."""
    size = MOON_DIAMETER * MOON_SUPERSAMPLE
    lit = Image.open(f"{shared_config.icons_dir}/moon/moon.png").convert("RGBA")
    disk = lit.getchannel("A").getbbox()
    lit = lit.crop(disk).resize((size, size), Image.LANCZOS)
    dark = Image.open(f"{shared_config.icons_dir}/moon/moonbg.png").convert("RGB").crop(disk).resize((size, size), Image.LANCZOS)
    coverage = np.asarray(lit.getchannel("A"), dtype=np.float64) / 255

    def albedo(photo: Image.Image) -> np.ndarray:
        luminance = SRGB_TO_LINEAR_ARRAY[np.asarray(photo)[..., :3]] @ (0.2126, 0.7152, 0.0722)
        relative = np.clip(luminance / np.percentile(luminance[coverage > 0.99], 98), 0, 1)
        return 1 - MOON_TEXTURE_CONTRAST * (1 - relative)

    return albedo(lit), albedo(dark), coverage


@lru_cache(maxsize=64)
def moon_sprite(phase: int) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Premultiplied linear color and coverage of the sunlit and earthshine sides for a phase in whole degrees
    (0 new, 180 full), shrunk from the photos. The sunlit side faces right while waxing."""
    lit_albedo, dark_albedo, coverage = moon_textures()
    size = MOON_DIAMETER * MOON_SUPERSAMPLE
    axis = (np.arange(size) + 0.5) / size * 2 - 1
    across, down = axis[None, :], axis[:, None]
    edge = np.sqrt(np.clip(1 - down * down, 0, None))
    angle = math.radians(phase)
    sunlit = across >= math.cos(angle) * edge if angle <= math.pi else across <= -math.cos(angle) * edge
    lit_coverage = coverage * sunlit
    dark_coverage = coverage - lit_coverage

    def shrink(values: np.ndarray) -> np.ndarray:
        return values.reshape(MOON_DIAMETER, MOON_SUPERSAMPLE, MOON_DIAMETER, MOON_SUPERSAMPLE).mean(axis=(1, 3))

    def tint(color: Color) -> np.ndarray:
        return SRGB_TO_LINEAR_ARRAY[np.array(color)]

    return (
        shrink(lit_albedo * lit_coverage)[..., None] * tint(MOON_LIT),
        shrink(lit_coverage),
        shrink(dark_albedo * dark_coverage)[..., None] * tint(MOON_EARTHSHINE),
        shrink(dark_coverage),
    )


def draw_moon(image: Image.Image, cx: int, cy: int, phase: float, lit_strength: float, earthshine_strength: float):
    """Blend the moon sprite over the sky in linear light; the earthshine side also hides the stars behind it."""
    lit_color, lit_alpha, dark_color, dark_alpha = moon_sprite(round(phase) % 360)
    left, top = cx - MOON_DIAMETER // 2, cy - MOON_DIAMETER // 2
    box = (max(0, left), max(0, top), min(WIDTH, left + MOON_DIAMETER), min(HEIGHT, top + MOON_DIAMETER))
    if box[0] >= box[2] or box[1] >= box[3]:
        return
    window = (slice(box[1] - top, box[3] - top), slice(box[0] - left, box[2] - left))
    sky = SRGB_TO_LINEAR_ARRAY[np.asarray(image.crop(box))]
    alpha = lit_alpha[window] * lit_strength + dark_alpha[window] * earthshine_strength
    linear = sky * (1 - alpha[..., None]) + lit_color[window] * lit_strength + dark_color[window] * earthshine_strength
    image.paste(Image.fromarray(linear_to_srgb_array(linear), "RGB"), box)


@dataclass(frozen=True)
class MountainFaces:
    east: Color
    west: Color
    east_snow: Color
    west_snow: Color


def trapezoid(value: float, rise: tuple[float, float], fade: tuple[float, float]) -> float:
    """0 below `rise`, easing to 1 across it, holding, then easing back to 0 across `fade`."""
    return smoothstep(*rise, value) * (1 - smoothstep(*fade, value))


def sun_color(altitude: float) -> Color:
    return mix((255, 164, 94), (255, 235, 170), altitude / 20)


def direct_sunlight(environment: "OutsideEnvironment") -> float:
    """How much of the sun's direct light gets through: 1 under a clear sky, 0 when overcast, raining or under Vesuvius's ash."""
    rain, snow = precipitation(environment)
    if rain or snow:
        return 0.0
    return max(0.0, 1 - cloud_cover(environment) / SUN_BLOCK_COVER) * (1 - vesuvius_ash(environment))


def sun_rake(environment: "OutsideEnvironment") -> float:
    """How strongly a low sun models the scene; 0 with the sun high, down or hidden."""
    altitude = environment.sun_altitude
    return 0.0 if altitude is None else trapezoid(altitude, SUN_RAKE_RISE, SUN_RAKE_FADE) * direct_sunlight(environment)


def mountain_light(environment: "OutsideEnvironment") -> float:
    """How strongly the sun models the mountain's faces: fully while low, MOUNTAIN_DAY_LIGHT while high, 0 when down or hidden."""
    altitude = environment.sun_altitude
    if altitude is None:
        return 0.0
    high = smoothstep(*SUN_RAKE_FADE, altitude)
    return smoothstep(*SUN_RAKE_RISE, altitude) * (1 - high * (1 - MOUNTAIN_DAY_LIGHT)) * direct_sunlight(environment)


def mountain_faces(palette: Palette, environment: "OutsideEnvironment") -> MountainFaces:
    mountain = mix(palette.far, (0, 0, 0), MOUNTAIN_SHADE)
    east, west = mix(mountain, palette.horizon, MOUNTAIN_LIT), mountain
    east_snow, west_snow = palette.snowcap, mix(palette.snowcap, mountain, 0.35)
    rake = mountain_light(environment)
    if rake <= 0:
        return MountainFaces(east, west, east_snow, west_snow)
    # With the sun up the resting relief evens out, so the faces match as it passes over the summit.
    even = smoothstep(*SUN_RAKE_RISE, environment.sun_altitude) * direct_sunlight(environment)
    face, snow = mix(mountain, palette.horizon, MOUNTAIN_LIT / 2), mix(palette.snowcap, mountain, 0.175)
    east, west, east_snow, west_snow = mix(east, face, even), mix(west, face, even), mix(east_snow, snow, even), mix(west_snow, snow, even)
    sun = sun_color(environment.sun_altitude)
    lit, shadow = mix(mountain, sun, MOUNTAIN_SUNLIT), mix(mountain, mix(palette.top, (0, 0, 0), 0.7), MOUNTAIN_SHADOWED)
    lit_snow, shadow_snow = mix(palette.snowcap, sun, 0.35), mix(palette.snowcap, shadow, 0.55)
    # 1 when the sun is well left of the summit (lighting the east face), 0 when well right of it.
    toward_east = 1 - smoothstep(-MOUNTAIN_TERMINATOR / 2, MOUNTAIN_TERMINATOR / 2, celestial_x(environment.sun_azimuth) - MOUNTAIN_SUMMIT[0])
    lit_east, lit_west = mix(shadow, lit, toward_east), mix(shadow, lit, 1 - toward_east)
    snow_east, snow_west = mix(shadow_snow, lit_snow, toward_east), mix(shadow_snow, lit_snow, 1 - toward_east)
    return MountainFaces(mix(east, lit_east, rake), mix(west, lit_west, rake), mix(east_snow, snow_east, rake), mix(west_snow, snow_west, rake))


def window_light(environment: "OutsideEnvironment", elapsed: float, seed: int) -> float:
    """How brightly the hut's windows glow: they keep the yard lamp's schedule and, on Halloween, flicker with it. In
    steps of a sixteenth, so the lit landscape stays cached."""
    level = lamp_level(environment)
    if level > 0 and HALLOWEEN in holiday_features(environment):
        level *= lamp_flicker(elapsed, seed)
    return round(level * 16) / 16


@lru_cache(maxsize=96)
def land_table(palette: Palette, faces: MountainFaces, lit: float = 0.0) -> tuple[int, ...]:
    """The land masks' color table: each material index's color under `palette`."""
    table = [0, 0, 0]
    for name in MATERIALS:
        table.extend(faces.west if name == "far" else getattr(palette, name))
    table.extend(mix(palette.far, palette.ridge, 0.6))
    table.extend(faces.east)
    table.extend(mix(palette.roof, palette.trim, 0.3))
    # Window glass reflects the sky; lit from inside, it takes the window light instead.
    glass = mix(mix(mix(palette.middle, palette.top, 0.4), (0, 0, 0), 0.35), WINDOW_LIGHT, lit)
    table.extend(glass)
    table.extend([0] * (768 - len(table)))
    return tuple(table)


def colorize_mask(mask: Image.Image, table: tuple[int, ...]) -> Image.Image:
    indexed = mask.copy()
    indexed.putpalette(table)
    image = indexed.convert("RGBA")
    image.putalpha(mask.point([0] + [255] * 255, "L"))
    return image


@lru_cache(maxsize=96)
def landscape(palette: Palette, snow: bool, snowcap: bool, faces: MountainFaces, lit: float = 0.0):
    table = land_table(palette, faces, lit)

    def colorize(mask):
        return colorize_mask(mask, table)

    land = colorize(LAND)
    wood = colorize(TREE_WOOD)
    if lit > 0:
        pixels = land.load()
        for x, y in WINDOW_HALO_PIXELS:
            pixels[x, y] = (*mix(pixels[x, y][:3], WINDOW_LIGHT, WINDOW_HALO * lit), 255)
    if snow:
        d = ImageDraw.Draw(land)
        for x in range(128):
            # The hut's bottom row is on this row too.
            if grain(x, 26, 1) < 25 and LAND.getpixel((x, 26)) not in (0, INDEX["water"]) and not HUT_WALLS[0] <= x <= HUT_WALLS[2]:
                d.point((x, 26), fill=palette.grass)
        chimney = land.copy()
        d.line(HUT_SNOW, fill=palette.trim)
        # The roof's snow stops at the chimney, which carries its own cap of snow.
        land.paste(chimney, (0, 0), CHIMNEY_MASK)
        d.line((CHIMNEY_CAP[0], CHIMNEY_CAP[1] - 1, CHIMNEY_CAP[2], CHIMNEY_CAP[1] - 1), fill=palette.trim)
        d.line((3, 27, 40, 27), fill=palette.grass)
    if snowcap:
        d = ImageDraw.Draw(land)
        summit = min(y for _, y in MOUNTAIN)
        for y in range(summit, summit + 4):
            for x in range(WIDTH):
                material = LAND.getpixel((x, y))
                if material in (INDEX["far"], INDEX["peak"]) and y < summit + 2 + grain(x, y, 4) % 2:
                    d.point((x, y), fill=faces.east_snow if material == INDEX["peak"] else faces.west_snow)
    return land, wood


SET_ALTITUDE = -0.833
CELESTIAL_CENTER_X, CELESTIAL_SWING_X = 68.5, 89.5
CELESTIAL_SET_Y, CELESTIAL_ZENITH_Y = 25.5, 2


def celestial_x(azimuth: float) -> float:
    # Half the azimuth from south keeps the mapping monotonic, so a setting body keeps moving
    # right past the tree instead of folding back at due west; due east and west land near the
    # edges, and the center is clamped so a summer sun slides down the edge rather than leaving.
    swing = math.sin(math.radians((azimuth % 360 - 180) / 2))
    return min(WIDTH - 2, max(1, CELESTIAL_CENTER_X + CELESTIAL_SWING_X * swing))


def celestial_position(altitude: float, azimuth: float) -> tuple[int, int]:
    # The square root spreads low altitudes out, so bodies visibly sink into the land and are
    # fully below the right-hand horizon (y=23) at SET_ALTITUDE.
    height = math.sqrt(max(0, altitude - SET_ALTITUDE) / (90 - SET_ALTITUDE))
    return round(celestial_x(azimuth)), round(CELESTIAL_SET_Y - (CELESTIAL_SET_Y - CELESTIAL_ZENITH_Y) * height)


@lru_cache(maxsize=1)
def mountain_ridge() -> np.ndarray:
    """The mountain's top row in each column; infinite where there is no mountain."""
    ridge = np.full(WIDTH, np.inf)
    for (x0, y0), (x1, y1) in pairwise(MOUNTAIN):
        if y0 < 23 or y1 < 23:
            for x in range(x0, x1 + 1):
                ridge[x] = min(ridge[x], y0 + (y1 - y0) * (x - x0) / (x1 - x0))
    return ridge


@lru_cache(maxsize=64)
def mountain_shadow_shape(direction: int, slope: float) -> np.ndarray:
    """The depth (0-1) of the mountain's shadow in the air, cast along rays that run `direction` (+1 rightward)
    and sink `slope` rows per column. A sky pixel is shaded when its ray back toward the sun meets the mountain,
    and the shadow thins away from the mountain's outline, as scattered light fills it in."""
    ridge = mountain_ridge()
    columns = np.flatnonzero(np.isfinite(ridge))
    # Four samples per pixel row soften the edge without a dithered staircase.
    rows = (CLOUD_ROWS[:, None] + np.array([-0.375, -0.125, 0.125, 0.375])[None, :]).ravel()
    shape = np.zeros((HEIGHT, WIDTH), dtype=np.float32)
    for x in range(WIDTH):
        distance = (x - columns) * direction
        toward_sun = distance > 0
        if not toward_sun.any():
            continue
        distance, tops = distance[toward_sun], ridge[columns[toward_sun]]
        # Tracing back toward the sun from row y meets the mountain where y - slope * distance >= ridge.
        hits = (rows[:, None] >= tops[None, :] + slope * distance[None, :]).any(axis=1)
        outline = np.hypot(distance[None, :], np.maximum(0, tops[None, :] - rows[:, None])).min(axis=1)
        depth = np.where(hits, np.clip(1 - outline / SKY_SHADOW_LENGTH, 0, 1), 0)
        shape[:, x] = depth.reshape(HEIGHT, -1).mean(axis=1)
    return shape


def sky_shadow(environment: "OutsideEnvironment") -> np.ndarray | None:
    """Per-pixel opacity of the mountain's shadow in the sky, or None when there is none."""
    altitude = environment.sun_altitude
    if altitude is None:
        return None
    offset = celestial_x(environment.sun_azimuth) - MOUNTAIN_SUMMIT[0]
    strength = SKY_SHADOW_DEPTH * trapezoid(altitude, SKY_SHADOW_RISE, SKY_SHADOW_FADE) * direct_sunlight(environment) * smoothstep(0, SKY_SHADOW_ALIGN, abs(offset))
    if strength < 0.01:
        return None
    slope = round(max(-0.6, min(0.6, altitude * SKY_SHADOW_SLOPE)) * 50) / 50
    return mountain_shadow_shape(1 if offset < 0 else -1, slope) * strength


def shade_sky(pixels: np.ndarray, shadow: np.ndarray, cool: Color) -> np.ndarray:
    """Pull sRGB `pixels` toward a dimmer, cooler version of themselves: the air in the shadow keeps its
    brightness gradient but loses the warm, directly sunlit glow."""
    linear = SRGB_TO_LINEAR_ARRAY[np.clip(np.round(pixels), 0, 255).astype(np.intp)]
    tint = SRGB_TO_LINEAR_ARRAY[list(cool)]
    tint = tint / max(1e-4, float(tint @ LUMINANCE_WEIGHTS))
    target = (linear @ LUMINANCE_WEIGHTS)[..., None] * SKY_SHADOW_DIM * tint
    return linear_to_srgb_array(linear + (target - linear) * shadow[..., None]).astype(np.float32)


CLOUD_TILE = 256
CLOUD_STREAK_MAX_COVER = 0.35
CLOUD_COLUMNS = np.arange(WIDTH)
CLOUD_ROWS = np.arange(HEIGHT)
CLOUD_FLASH_CATCH = np.array([0.95, 0.8, 0.6, 0.4], dtype=np.float32)


@dataclass(frozen=True)
class CloudLayer:
    salt: int
    count: int
    width: tuple[int, int]
    base: tuple[int, int]
    speed: float
    wind: float
    haze: float


# Small, hazy, slow clouds high up behind larger, lower cumulus that drift faster with the wind.
CLOUD_LAYERS = (CloudLayer(salt=3, count=26, width=(10, 24), base=(8, 12), speed=0.12, wind=0.012, haze=0.35), CloudLayer(salt=7, count=24, width=(16, 38), base=(15, 19), speed=0.3, wind=0.03, haze=0.0))


def periodic_noise(cell_x: int, cell_y: int, salt: int) -> np.ndarray:
    """Smooth value noise that wraps horizontally across CLOUD_TILE columns."""
    columns = CLOUD_TILE // cell_x
    grid = np.random.default_rng(salt).random((HEIGHT // cell_y + 2, columns))
    x, y = np.arange(CLOUD_TILE) / cell_x, np.arange(HEIGHT) / cell_y
    x0, y0 = np.floor(x).astype(int), np.floor(y).astype(int)
    fx, fy = x - x0, y - y0
    fx, fy = fx * fx * (3 - 2 * fx), fy * fy * (3 - 2 * fy)
    x1 = (x0 + 1) % columns
    top = grid[y0][:, x0] + (grid[y0][:, x1] - grid[y0][:, x0]) * fx
    bottom = grid[y0 + 1][:, x0] + (grid[y0 + 1][:, x1] - grid[y0 + 1][:, x0]) * fx
    return top + (bottom - top) * fy[:, None]


@lru_cache(maxsize=len(CLOUD_LAYERS))
def cumulus(layer: CloudLayer) -> tuple[tuple[int, np.ndarray], ...]:
    """Cloud tone patches, in the order clouds appear as cover rises: (base row, tones) where tones stacks the
    tile-wide tones lit from the upper left over the same cloud lit from the upper right."""
    rng = random.Random(layer.salt)
    clouds = []
    for _ in range(layer.count):
        width = rng.uniform(*layer.width)
        height = width * rng.uniform(0.26, 0.36)
        center, base = rng.uniform(0, CLOUD_TILE), rng.randint(*layer.base)
        puffs = max(3, round(width / 6))
        circles = []
        for index in range(puffs):
            # Puffs rise into a dome over a flat base.
            radius = height * (0.55 + 0.45 * math.sin(math.pi * (index + 0.5) / puffs)) * rng.uniform(0.8, 1.1)
            px = center - width / 2 + (index + 0.5) * width / puffs + rng.uniform(-1.5, 1.5)
            circles.append((px, base - radius * 0.75, radius))
        tones = np.full((2, HEIGHT, CLOUD_TILE), -1, dtype=np.int8)
        for side, order in ((1, circles), (-1, circles[::-1])):
            # Puffs nearer the light overlap the ones behind them, so each shows its own lit rim.
            lit = tones[0 if side > 0 else 1]
            for px, py, radius in order:
                rows = np.arange(max(0, math.floor(py - radius)), min(HEIGHT, base + 1))
                columns = np.arange(math.floor(px - radius), math.ceil(px + radius) + 1)
                dx, dy = columns[None, :] - px, rows[:, None] - py
                inside = dx * dx + dy * dy <= radius * radius
                light = (side * dx * 0.6 + dy) / radius
                patch = np.where(light < -0.8, 0, np.where(light < -0.35, 1, 2)).astype(np.int8)
                view = lit[rows[0] : rows[-1] + 1]
                wrapped = columns % CLOUD_TILE
                view[:, wrapped] = np.where(inside, patch, view[:, wrapped])
            lit[(lit >= 0) & (CLOUD_ROWS[:, None] == base)] = 3
        clouds.append((base, tones))
    return tuple(clouds)


@lru_cache(maxsize=64)
def cloud_tones(layer: CloudLayer, coverage: int) -> np.ndarray:
    """Posterized tone per pixel, lit from the left and from the right: 0 rim light, 1 sunlit body, 2 body,
    3 shadowed base; -1 is clear sky."""
    clouds = cumulus(layer)
    shown = clouds[: round(len(clouds) * max(0, min(1, (coverage / 20 - 0.1) / 0.9)) ** 1.4)]
    tones = np.full((2, HEIGHT, CLOUD_TILE), -1, dtype=np.int8)
    # Higher (more distant) clouds first, so lower ones overlap them.
    for _, patch in sorted(shown, key=lambda cloud: cloud[0]):
        tones = np.where(patch[0] >= 0, patch, tones)
    return tones


@lru_cache(maxsize=32)
def ceiling_tones(coverage: int) -> np.ndarray | None:
    """An overcast stratus ceiling that lowers from the top of the sky as cover approaches 100%."""
    thickness = max(0, min(1, (coverage / 20 - 0.65) / 0.35)) * 9
    if thickness < 1:
        return None
    edge = thickness + (periodic_noise(64, HEIGHT, 11)[0] - 0.5) * 5 + (periodic_noise(16, HEIGHT, 12)[0] - 0.5) * 2
    rows = CLOUD_ROWS[:, None]
    cloud = rows < edge[None, :]
    streaks = periodic_noise(32, 2, 13) > 0.62
    tones = np.where(cloud, np.where(streaks, 1, 2), -1).astype(np.int8)
    tones[cloud & (rows >= edge[None, :] - 1)] = 3
    # The flat ceiling has no sunward side, so both lightings match.
    return np.stack((tones, tones))


def cloud_palette(palette: Palette, haze: float, gloom: float, rake: float = 0, sun: Color = (0, 0, 0)) -> np.ndarray:
    # The palette's snow color is a neutral, time-of-day-lit white: white-blue by day, pink at dusk, cool at night.
    light = mix(palette.snowcap, palette.horizon, 0.25)
    body = mix(palette.snowcap, palette.top, 0.45)
    shadow = mix(body, palette.roof, 0.45)
    tones = [light, mix(light, body, 0.5), body, shadow]
    if rake > 0:
        # A low sun warms the sunward rims and deepens the shaded undersides.
        shade = mix(palette.top, palette.roof, 0.3)
        tones = [mix(tones[0], sun, rake * 0.35), mix(tones[1], sun, rake * 0.18), mix(tones[2], shade, rake * 0.12), mix(tones[3], shade, rake * 0.3)]
    # Rain clouds darken from the base up; distant clouds fade toward the sky.
    tones = [mix(tone, mix(palette.top, palette.roof, 0.4), gloom * (0.35 + index * 0.2)) for index, tone in enumerate(tones)]
    return np.array([mix(tone, palette.middle, haze) for tone in tones], dtype=np.float32)


def draw_cloudscape(image: Image.Image, environment: "OutsideEnvironment", palette: Palette, elapsed: float, glows: list[tuple[int, int, Color, float]], lightning: "tuple[LightningEvent, float] | None", shadow: np.ndarray | None = None) -> np.ndarray:
    """Draw the cloud layers and return the mask of cloud pixels. `shadow` is the mountain's shadow in the sky."""
    covered = np.zeros((HEIGHT, WIDTH), dtype=bool)
    coverage = round(cloud_cover(environment) * 20)
    if coverage < 4:
        return covered
    rain, snow = precipitation(environment)
    # Overcast skies turn dull and gray; rain clouds darker still.
    gloom = 0.55 if rain or snow else 0.4 * max(0, min(1, (coverage / 20 - 0.7) / 0.3))
    wind = min(30, environment.weather.wind or 0)
    altitude = environment.sun_altitude
    rake, sun = sun_rake(environment), sun_color(altitude or 0)
    # Clouds left of the sun take their right-lit tones; with the sun well down they keep the default left light.
    if altitude is None:
        sunward = np.zeros(WIDTH, dtype=np.float32)
    else:
        toward = np.clip((celestial_x(environment.sun_azimuth) - CLOUD_COLUMNS) / (2 * CLOUD_TERMINATOR) + 0.5, 0, 1)
        sunward = (smoothstep(-6, -1, altitude) * toward * toward * (3 - 2 * toward)).astype(np.float32)
    pixels = np.asarray(image, dtype=np.float32).copy()
    layers = [(ceiling_tones(coverage), 0.05, 0.006, 0.2), *((cloud_tones(layer, coverage), layer.speed, layer.wind, layer.haze) for layer in CLOUD_LAYERS)]
    for tile, speed, drift, haze in layers:
        if tile is None:
            continue
        offset = int(elapsed * (speed + wind * drift)) % CLOUD_TILE
        lit_left, lit_right = np.take(tile, (CLOUD_COLUMNS + offset) % CLOUD_TILE, axis=2)
        cloud = lit_left >= 0
        if not cloud.any():
            continue
        tone_colors = cloud_palette(palette, haze, gloom, rake, sun)
        colors = tone_colors[np.maximum(lit_left, 0)]
        colors += (tone_colors[np.maximum(lit_right, 0)] - colors) * sunward[None, :, None]
        tones = np.where(sunward[None, :] >= 0.5, lit_right, lit_left)
        # Silver linings: cloud edges near the sun or moon catch its light.
        for cx, cy, color, strength in glows:
            glow = strength * np.exp(-(((CLOUD_COLUMNS[None, :] - cx) / 18) ** 2 + ((CLOUD_ROWS[:, None] - cy) / 7) ** 2))
            colors += (np.array(color, dtype=np.float32) - colors) * (glow * np.where(tones <= 1, 0.75, 0.3))[..., None]
        if shadow is not None:
            # Sunlit clouds outshine the clear air, so they lose more in the mountain's shadow.
            colors = shade_sky(colors, np.minimum(1, shadow * CLOUD_SHADOW_DEPTH), palette.middle)
        if lightning is not None and lightning[1] >= 0:
            event, age = lightning
            base, local, spread = LIGHTNING_LIGHT[event.kind]
            light = event.intensity(age) * (base + local * np.exp(-0.5 * ((CLOUD_COLUMNS - event.center) / spread) ** 2))
            # Lit from within: billow tops catch the most light, so the cloud shapes stay readable.
            catch = CLOUD_FLASH_CATCH[np.maximum(tones, 0)]
            colors += (np.array(LIGHTNING_BRANCH, dtype=np.float32) - colors) * (np.clip(light * 1.1, 0, 1)[None, :] * catch)[..., None]
        pixels[cloud] = colors[cloud]
        covered |= cloud
    image.paste(Image.fromarray(np.round(pixels).astype(np.uint8), "RGB"))
    return covered


SHOOTING_STAR_SLOT_SECONDS = 30
SHOOTING_STAR_CHANCE = 0.35
SHOOTING_STAR_TRAIL = 8
SHOOTING_STAR_LOWEST_ROW = 17
SHOOTING_STAR_COLOR = (238, 244, 255)


@dataclass(frozen=True)
class ShootingStar:
    start: float
    duration: float
    origin: tuple[float, float]
    velocity: tuple[float, float]
    peak: float


@lru_cache(maxsize=16)
def shooting_star(slot: int, seed: int) -> ShootingStar | None:
    """At most one meteor per slot, streaking down and across the upper sky."""
    rng = random.Random(seed * 7919 + slot * 104729 + 11)
    if rng.random() > SHOOTING_STAR_CHANCE:
        return None
    duration = rng.uniform(0.45, 0.9)
    direction = rng.choice((-1, 1))
    x = rng.uniform(12, 88) if direction > 0 else rng.uniform(40, 116)
    y = rng.uniform(3, 9)
    angle = math.radians(rng.uniform(15, 38))
    distance = min(rng.uniform(18, 34), (SHOOTING_STAR_LOWEST_ROW - y) / math.sin(angle))
    start = slot * SHOOTING_STAR_SLOT_SECONDS + rng.uniform(0, SHOOTING_STAR_SLOT_SECONDS - duration)
    velocity = (direction * distance * math.cos(angle) / duration, distance * math.sin(angle) / duration)
    return ShootingStar(start, duration, (x, y), velocity, rng.uniform(0.75, 1.0))


Box = tuple[int, int, int, int]


def in_boxes(x: int, y: int, boxes: tuple[Box, ...]) -> bool:
    return any(left <= x <= right and top <= y <= bottom for left, top, right, bottom in boxes)


def shooting_star_state(elapsed: float, seed: int) -> ShootingStar | None:
    """The meteor streaking at `elapsed`, if any; it only shows where stars do."""
    star = shooting_star(math.floor(elapsed / SHOOTING_STAR_SLOT_SECONDS), seed)
    return star if star is not None and star.start <= elapsed < star.start + star.duration else None


def starlight(environment: "OutsideEnvironment") -> float:
    """How strongly stars show: 0 in daylight, dimmed by cloud cover, moonlight and Vesuvius's ash."""
    altitude = environment.sun_altitude
    night = max(0, min(1, -(altitude + 4) / 7)) if altitude is not None else 0
    return night * (1 - cloud_cover(environment) * 0.92) * (1 - moonlight(environment) * 0.25) * (1 - vesuvius_ash(environment))


def draw_shooting_star(image: Image.Image, elapsed: float, visibility: float, seed: int, clearings: tuple[Box, ...] = ()):
    star = shooting_star_state(elapsed, seed)
    if star is None:
        return
    age = elapsed - star.start
    progress = age / star.duration
    # Flares quickly, then burns out toward the end of its path.
    envelope = star.peak * min(1, progress / 0.15) * min(1, (1 - progress) / 0.45)
    speed = math.hypot(*star.velocity)
    trail = min(SHOOTING_STAR_TRAIL, speed * age)
    head_x, head_y = star.origin[0] + star.velocity[0] * age, star.origin[1] + star.velocity[1] * age
    strengths: dict[tuple[int, int], float] = {}
    samples = max(1, math.ceil(trail * 2))
    for index in range(samples + 1):
        back = trail * index / samples
        x = round(head_x - star.velocity[0] / speed * back)
        y = round(head_y - star.velocity[1] / speed * back)
        if 0 <= x < WIDTH and 0 <= y < HEIGHT and not in_boxes(x, y, clearings):
            fade = (1 - back / SHOOTING_STAR_TRAIL) ** 1.6
            strengths[(x, y)] = max(strengths.get((x, y), 0), fade)
    d = ImageDraw.Draw(image)
    for (x, y), fade in strengths.items():
        d.point((x, y), fill=mix(image.getpixel((x, y)), SHOOTING_STAR_COLOR, min(1, visibility * envelope * fade)))


def draw_sky(image: Image.Image, environment: "OutsideEnvironment", palette: Palette, elapsed: float, lightning: "tuple[LightningEvent, float] | None" = None, seed: int = 0, star_clearings: tuple[Box, ...] = ()) -> np.ndarray:
    """Draw the sky and return the mask of cloud pixels. Stars skip `star_clearings`; the sky color does not."""
    # The mountain's shadow falls on the air and its clouds; stars and the moon shine through it unchanged.
    shadow = sky_shadow(environment)
    if shadow is not None:
        image.paste(Image.fromarray(shade_sky(np.asarray(image, dtype=np.float32), shadow, palette.middle).astype(np.uint8), "RGB"))
    d = ImageDraw.Draw(image)
    altitude = environment.sun_altitude
    night = max(0, min(1, -(altitude + 4) / 7)) if altitude is not None else 0
    cover = cloud_cover(environment)
    visibility = starlight(environment)
    for x, y, phase in STARS[environment.hemisphere]:
        if star_clearings and in_boxes(x, y, star_clearings):
            continue
        swell = 0.5 + 0.5 * math.sin(elapsed * (0.65 + phase / 160) + phase)
        sparkle = 0.85 + 0.15 * (0.5 + 0.5 * math.sin(elapsed * (1.8 + phase / 110) + phase * 0.37))
        shimmer = 0.04 + 0.96 * swell * swell * sparkle
        strength = visibility * shimmer
        if strength > 0:
            d.point((x, y), fill=mix(image.getpixel((x, y)), STAR_COLORS[phase % len(STAR_COLORS)], strength))
    # Constellations twinkle only gently so their shapes never drop out.
    for index, (x, y, peak, color) in enumerate(CONSTELLATION_STARS[environment.hemisphere]):
        strength = visibility * peak * (0.85 + 0.15 * math.sin(elapsed * (1.1 + index * 0.23) + index * 1.7))
        if strength > 0:
            d.point((x, y), fill=mix(image.getpixel((x, y)), color, strength))
    if visibility > 0:
        draw_shooting_star(image, elapsed, visibility, seed, star_clearings)
    glows = []
    if altitude is not None and altitude > SET_ALTITUDE:
        cx, cy = celestial_position(altitude, environment.sun_azimuth)
        # Through Vesuvius's ash the sun shows as a dim red disk.
        ash = vesuvius_ash(environment)
        sun = mix(sun_color(altitude), VESUVIUS_ASH_SUN, ash)
        d.ellipse((cx - 4, cy - 4, cx + 4, cy + 4), fill=mix(palette.middle, sun, 0.23 * (1 - 0.6 * ash)))
        d.ellipse((cx - 2, cy - 2, cx + 2, cy + 2), fill=sun)
        glows.append((cx, cy, sun, 0.8 * (1 - 0.7 * ash)))
    if environment.moon_altitude is not None and environment.moon_altitude > SET_ALTITUDE:
        cx, cy = celestial_position(environment.moon_altitude, environment.moon_azimuth)
        phase = math.radians(environment.moon_phase)
        fraction = (1 - math.cos(phase)) / 2
        strength = max(0.18, night) * (1 - cover * 0.5)
        glows.append((cx, cy, (214, 222, 235), fraction * night * 0.6))
        halo = Image.new("RGBA", (WIDTH, HEIGHT))
        hd = ImageDraw.Draw(halo)
        for radius, alpha in ((5, 10), (4, 18)):
            hd.ellipse((cx - radius, cy - radius, cx + radius, cy + radius), fill=(155, 178, 192, round(alpha * fraction * night * (1 - cover))))
        image.paste(halo, (0, 0), halo)
        # Daylight scatters over the earthshine side, so it only shows once night falls.
        draw_moon(image, cx, cy, environment.moon_phase, strength, night * (1 - cover * 0.5))
    clouds = draw_cloudscape(image, environment, palette, elapsed, glows, lightning, shadow)
    d = ImageDraw.Draw(image)
    wind = environment.weather.wind or 0
    # Thin streaks carry light cloud cover; the cloudscape takes over as the sky fills in.
    cloud_count = 1 + round(cover * 5) if cover < CLOUD_STREAK_MAX_COVER else 0
    streaks = Image.new("L", (WIDTH, HEIGHT)) if shadow is not None and cloud_count else None
    for index in range(cloud_count):
        width = 16 + (index * 7) % 19
        x = round(((index * 37 + 12 + elapsed * (0.18 + min(30, wind) * 0.02)) % (128 + width)) - width)
        y = 3 + (index * 5) % 11
        color = mix(palette.middle, palette.horizon, 0.22 + index * 0.07)
        if cover > 0.65:
            color = mix(color, palette.roof, cover * 0.35)
        if lightning is not None and lightning[1] >= 0:
            # Clouds near the bolt light up from within.
            color = mix(color, LIGHTNING_BRANCH, min(1, lightning_light(lightning[0], lightning[0].intensity(lightning[1]), x + width / 2) * 1.1))
        d.line((x + 3, y, x + width - 5, y), fill=color)
        d.line((x + 7, y - 1, x + width - 9, y - 1), fill=mix(color, palette.top, 0.1))
        d.line((x, y + 1, x + width, y + 1), fill=mix(color, palette.middle, 0.2))
        if streaks is not None:
            sd = ImageDraw.Draw(streaks)
            for line in ((x + 3, y, x + width - 5, y), (x + 7, y - 1, x + width - 9, y - 1), (x, y + 1, x + width, y + 1)):
                sd.line(line, fill=255)
    if streaks is not None:
        shaded = Image.fromarray(shade_sky(np.asarray(image, dtype=np.float32), shadow, palette.middle).astype(np.uint8), "RGB")
        image.paste(shaded, (0, 0), streaks)
    return clouds


# Columns a visiting deer, fox or rabbit stops at (a partner deer stands to its right). While the October pumpkins
# or the St. Patrick's pot of gold sit on that spot, they stop on the pond's near bank instead, the partner still clear of
# them.
WILDLIFE_TARGETS = (86, 91, 96)
WILDLIFE_PUMPKIN_TARGETS = (54, 58, 62)
WILDLIFE_SLOT_SECONDS = 100

RABBIT_STRIDE = 13
RABBIT_APEX = 4
RABBIT_AIR_SECONDS = 0.65
RABBIT_BOUND_SECONDS = RABBIT_AIR_SECONDS + 0.46
RABBIT_SPRITES = {
    "listen": (".....s.w...", ".....w.p...", "......ww...", "......wwe..", "...wwwwwww.", ".twwwwws...", "..sww..s...", "..sss..sw.."),
    "crouch": ("....s.w....", ".....w.ww..", ".....wwwwe.", "..wwwwwwwww", ".twwwwwss..", "..swww.ss.."),
    "launch": (".....s.w...", "......wpw..", ".......wwe.", "....wwwwwww", "..twwwww.s.", "..www......", ".ss........"),
    "stretch": ("...sww.....", "....swwwwe.", "..twwwwwwww", ".sswwww..ss", "ss........."),
    "land": ("....sw.w...", "......www..", "..twwwwwwe.", "..wwwwwwwww", "...ss...s..", "........sw."),
}
RABBIT_FUR = {"w": (222, 222, 222), "t": (249, 249, 249), "s": (159, 161, 163), "p": (196, 160, 164), "e": (37, 32, 36)}


def rabbit_bound(age: float, distance: float) -> tuple[float, int, str]:
    """Distance covered, lift above the bank and pose. The feet stay planted between bounds."""
    hops, beat = divmod(age, RABBIT_BOUND_SECONDS)
    covered = hops * RABBIT_STRIDE
    if covered >= distance:
        return distance, 0, "listen"
    stride = min(RABBIT_STRIDE, distance - covered)
    if beat < RABBIT_AIR_SECONDS:
        u = beat / RABBIT_AIR_SECONDS
        pose = "launch" if u < 0.28 else "stretch" if u < 0.72 else "land"
        return covered + stride * u, round(4 * RABBIT_APEX * u * (1 - u)), pose
    crouched = beat < RABBIT_AIR_SECONDS + 0.15 or RABBIT_BOUND_SECONDS - beat < 0.14
    return covered + stride, 0, "crouch" if crouched else "listen"


def rabbit_pose(age: float, duration: float, target: int) -> tuple[float, int, int, str]:
    edge = WIDTH + 8
    distance = edge - target
    travel = math.ceil(distance / RABBIT_STRIDE) * RABBIT_BOUND_SECONDS
    if age < travel:
        shift, lift, pose = rabbit_bound(age, distance)
        return edge - shift, HEIGHT - 1 - lift, -1, pose
    if age >= duration - travel:
        shift, lift, pose = rabbit_bound(age - (duration - travel), distance)
        return target + shift, HEIGHT - 1 - lift, 1, pose

    # Investigate the bank one bound at a time, but only if there's time to return before departure.
    idle = age - travel
    lap, beat = divmod(idle, 8)
    if (lap + 1) * 8 > duration - 2 * travel:
        return target, HEIGHT - 1, 1, "crouch" if beat % 3.6 < 0.6 else "listen"
    facing = -1 if beat < 4 else 1
    start = target if facing < 0 else target - RABBIT_STRIDE
    step = beat % 4
    if step < 1:
        return start, HEIGHT - 1, facing, "crouch" if step > 0.8 else "listen"
    shift, lift, pose = rabbit_bound(step - 1, RABBIT_STRIDE)
    return start + facing * shift, HEIGHT - 1 - lift, facing, pose


@lru_cache(maxsize=64)
def rabbit_colors(snowcap: Color) -> dict[str, Color]:
    light = max(0.45, min(1.0, sum(snowcap) / 660))
    return {key: mix((0, 0, 0), rgb, light) for key, rgb in RABBIT_FUR.items()}


FOX_SPRITES = {
    "listen": ("..........s.s.", "..........cmc.", "ww......cccsk.", ".wmmccccccwwwk", "..mcccccsc.w..", ".....sc..ss...", ".....k...k...."),
    "extend": (".........s.s..", ".........cmc..", "www....cccsk..", ".wmcccccccwwwk", "...ccscccs.w..", "....ss...ss...", "...kk.....kk.."),
    "pass": ("..........s.s.", "..........cmc.", ".......ccccsk.", "wwmcccccccwwwk", ".mmccscccs.w..", ".....ss.ss....", "......k.k....."),
    "sit": ("........s.s...", "........cmc...", "........csk...", "......cccwwk..", ".....ccscw....", "...wmsccss....", "...wwmmssk...."),
    "wrap": ("........s.s...", "........cmc...", "........csk...", "......cccwwk..", ".....ccscw....", ".....cssmmw...", ".....ksmmmww.."),
    "crouch": ("..ww..........", "..wm.....s.s..", "...mmcccccmc..", "....ccccccck..", "....sscss.wwk.", "....kk..kk...."),
    "dive": ("ww............", ".mm...........", "..mcc.........", "..cccc........", ".sk.sccs.s....", "k....sccmc....", ".......ccwk..."),
}
# Anchor the back and planted hooves in the same rows so only the neck and head dip to graze.
DOE_SPRITES = {
    "listen": ("........c..c.", ".........cmc.", ".........ccck", "........cmw..", "wccccccccsw..", ".ccccmcccs...", "..cs....cs...", "..s.....s....", "..s.....s....", "..k.....k...."),
    "extend": ("........c..c.", ".........cmc.", ".........ccck", "........cmw..", "wccccccccsw..", ".ccccmcccs...", "..cs....cs...", "..s......s...", ".s.......s...", "k.........k.."),
    "pass": (".........c.c.", ".........cmc.", ".........ccck", "........cmw..", "wccccccccsw..", ".ccccmcccs...", "...cs..cs....", "...cs..s.....", "....ss.s.....", ".....k.k....."),
    "lower": (".........c.c.", ".........cmc.", "wccccccccmcwk", ".ccccmcccs.w.", "..cs....cs...", "..s.....s....", "..s.....s....", "..k.....k...."),
    "graze": ("wcccccccc....", ".ccccmcccsc.c", "..cs....cscmc", "..s.....s.cc.", "..s.....s..cw", "..k.....k..ck"),
}
MEADOW_FUR = {
    "fox": {"c": (193, 113, 64), "s": (125, 87, 67), "m": (221, 158, 94)},
    "deer": {"c": (175, 132, 93), "s": (113, 96, 81), "m": (207, 171, 126)},
}
MEADOW_EDGE = WIDTH + 10
MEADOW_STRIDE = 6
FOX_TROT_SECONDS = 0.74
DOE_STEP_SECONDS = 1.02
# Leave the right-hand doe clear of its partner without pushing it into the October pumpkins.
DOE_PAIR_GAP = 14


@lru_cache(maxsize=128)
def meadow_colors(species: str, snowcap: Color) -> dict[str, Color]:
    light = max(0.30, min(1.0, sum(snowcap) / 660))
    colors = {**MEADOW_FUR[species], "w": (226, 218, 198), "k": (60, 53, 49)}
    return {char: mix((0, 0, 0), rgb, light) for char, rgb in colors.items()}


def meadow_step(phase: float) -> str:
    return "extend" if 0.15 < phase < 0.54 else "pass"


def meadow_walk(age: float, distance: float, period: float) -> tuple[float, str]:
    steps, phase = divmod(age / period, 1)
    covered = steps * MEADOW_STRIDE
    if covered >= distance:
        return distance, "listen"
    return covered + min(MEADOW_STRIDE, distance - covered) * phase, meadow_step(phase)


def doe_at_bank(beat: float) -> str:
    if 2.2 <= beat <= 5.4:
        return "lower" if int((beat - 2.2) / 0.75) % 2 else "graze"
    return "lower" if 1.4 < beat < 6.2 else "listen"


def fox_at_bank(beat: float, target: int, facing: int) -> tuple[float, int, int, str]:
    if 2 <= beat < 2.8:
        return target, 31, facing, "crouch"
    if 2.8 <= beat < 3.45:
        u = (beat - 2.8) / 0.65
        return target + facing * 6 * u, 31 - round(24 * u * (1 - u)), facing, "extend" if u < 0.48 else "dive"
    if 3.45 <= beat < 4.3:
        return target + facing * 6, 31, facing, "dive"
    if 4.3 <= beat < 4.3 + FOX_TROT_SECONDS:
        shift, pose = meadow_walk(beat - 4.3, 6, FOX_TROT_SECONDS)
        return target + facing * (6 - shift), 31, -facing, pose
    if beat >= 4.3 + FOX_TROT_SECONDS:
        return target, 31, -facing, "sit" if beat < 6.2 else "wrap"
    return target, 31, facing, "listen"


def meadow_pose(species: str, age: float, duration: float, target: int, partner: bool) -> tuple[float, int, int, str]:
    period = FOX_TROT_SECONDS if species == "fox" else DOE_STEP_SECONDS
    distance = MEADOW_EDGE - target
    travel = math.ceil(distance / MEADOW_STRIDE) * period
    # The partner follows on the way in and leads on the way out, so the pair never crosses.
    delay = 0.43 if partner else 0
    arrive, depart = travel + delay, duration - travel - delay
    if partner:
        target += DOE_PAIR_GAP
    if age < arrive or age >= depart:
        inbound = age < arrive
        shift, pose = meadow_walk(max(0, age - delay if inbound else age - depart), distance, period)
        return target + (distance - shift if inbound else shift), 31, -1 if inbound else 1, pose
    lap, beat = divmod(age - arrive, 8)
    facing = -1 if int(lap) % 2 == 0 else 1
    if (lap + 1) * 8 > depart - arrive:
        return target, 31, facing, "listen"
    if species == "fox":
        return fox_at_bank(beat, target, facing)
    return target, 31, facing, doe_at_bank(beat)


@lru_cache(maxsize=64)
def wildlife_visit(slot: int, seed: int):
    rng = random.Random(seed + slot * 317)
    return rng.random() < 0.8, rng.choice(("deer", "deer", "fox", "rabbit")), rng.uniform(4, 15), rng.uniform(50, 65), rng.randrange(len(WILDLIFE_TARGETS)), rng.random() < 0.5


def wildlife_allowed(environment: "OutsideEnvironment") -> bool:
    """Nothing comes out on Halloween or while Vesuvius erupts, turkeys take the meadow on Thanksgiving, the hotdog mascot
    has it to himself on July 4, animals keep away from a burning campfire, and heavy rain or snow keeps them away."""
    holidays = holiday_features(environment)
    rain, snow = precipitation(environment)
    return HALLOWEEN not in holidays and THANKSGIVING not in holidays and HOTDOG not in holidays and VESUVIUS not in holidays and rain < 3 and snow < 2 and campfire_state(environment) is None


def wildlife_state(environment: "OutsideEnvironment", elapsed: float, seed: int):
    """Return (species, visit age, duration, target x, pair) for the visit under way, or None. Deer, foxes and rabbits
    stay away whenever their visit would overlap the dog's time outside, an alien abduction, which brings its own deer,
    the October skeleton's dance or the St. Patrick's leprechaun's visit or conga line."""
    if not wildlife_allowed(environment):
        return None
    slot, age = divmod(elapsed, WILDLIFE_SLOT_SECONDS)
    present, species, start, duration, target, pair = wildlife_visit(int(slot), seed)
    if not present or not start <= age < start + duration:
        return None
    visit = slot * WILDLIFE_SLOT_SECONDS + start
    if dog_allowed(environment) and next(dog_outings_between(seed, visit, visit + duration), None) is not None:
        return None
    if abduction_overlaps(environment, visit - elapsed, visit + duration - elapsed):
        return None
    if skeleton_allowed(environment) and any(skeleton_visit_shown(environment, skeleton, seed, elapsed) for skeleton in skeleton_visits_between(seed, visit, visit + duration)):
        return None
    if leprechaun_allowed(environment) and any(leprechaun_visit_shown(environment, leprechaun, seed, elapsed) for leprechaun in leprechaun_visits_between(seed, visit, visit + duration)):
        return None
    if conga_present(environment, seed, visit, visit + duration, elapsed):
        return None
    return species, age - start, duration, (WILDLIFE_PUMPKIN_TARGETS if holiday_features(environment) & NEAR_BANK_HOLIDAYS else WILDLIFE_TARGETS)[target], pair


# Songbirds and geese fly only while the sun is above this altitude.
BIRD_SUN_ALTITUDE = -5


def birds_allowed(environment: "OutsideEnvironment") -> bool:
    """The songbird flock and the migrating geese fly by day in light weather, but not in a thunderstorm, on Halloween, on
    July 4 or on Vesuvius day."""
    rain, snow = precipitation(environment)
    sun_altitude = environment.sun_altitude
    holidays = holiday_features(environment)
    code = environment.weather.code
    thunderstorm = code is not None and 200 <= code < 300
    return sun_altitude is not None and sun_altitude > BIRD_SUN_ALTITUDE and rain < 1.5 and snow < 1 and not thunderstorm and HALLOWEEN not in holidays and HOTDOG not in holidays and VESUVIUS not in holidays


def draw_wildlife(image: Image.Image, palette: Palette, environment: "OutsideEnvironment", elapsed: float, seed: int):
    """Deer, foxes and rabbits, then the geese and the songbird flock. Nothing comes out on Halloween; on Thanksgiving
    turkeys and geese take their places."""
    holidays = holiday_features(environment)
    if HALLOWEEN in holidays:
        return
    thanksgiving = THANKSGIVING in holidays
    d = ImageDraw.Draw(image)
    wildlife = wildlife_state(environment, elapsed, seed)
    if wildlife is not None and wildlife[0] == "rabbit":
        _, visit_age, duration, target, _ = wildlife
        x, feet, facing, pose = rabbit_pose(visit_age, duration, target)
        draw_standing_sprite(d, RABBIT_SPRITES[pose], x, feet, facing, rabbit_colors(palette.snowcap))
    elif wildlife is not None:
        species, visit_age, duration, target, pair = wildlife
        sprites = FOX_SPRITES if species == "fox" else DOE_SPRITES
        colors = meadow_colors(species, palette.snowcap)
        for partner in (False, True) if species == "deer" and pair else (False,):
            x, feet, facing, pose = meadow_pose(species, visit_age, duration, target, partner)
            draw_standing_sprite(d, sprites[pose], x, feet, facing, colors)
    if thanksgiving:
        # Thanksgiving's geese fly in any weather and replace the songbirds.
        draw_geese(image, palette, environment, elapsed, seed)
        return
    if birds_allowed(environment):
        draw_geese(image, palette, environment, elapsed, seed)
        flock_age = (elapsed + seed % 30) % 85
        flock_start = elapsed - flock_age
        # Small birds keep clear of the sky while an eagle is hunting, geese are passing or the skywriter is up.
        eagle_near = next(eagle_visits_present(environment, seed, flock_start, flock_start + 35), None) is not None
        geese_near = next(geese_flights_present(environment, seed, flock_start, flock_start + 35), None) is not None
        skywriter_near = next(skywriter_shows_present(environment, seed, flock_start, flock_start + 35), None) is not None
        if flock_age < 35 and not eagle_near and not geese_near and not skywriter_near:
            for index in range(3 if environment.season != "winter" else 2):
                x = round(-12 + flock_age * 4.5 - index * 7)
                y = 7 + index % 2 + round(math.sin(elapsed * 0.2 + index) * 1.5)
                wing = 1 if math.sin(elapsed * 7 + index) > 0 else -1
                d.line((x - 1, y - wing, x, y, x + 1, y - wing), fill=palette.roof)


DOG_SLOT_SECONDS = 120
DOG_OUTING_CHANCE = 0.275
DOG_DOOR_SECONDS = 0.6
DOG_DOORWAY = (27.5, 25)
DOG_PORCH = (27.5, 26)
# The fenced yard in front of the hut connects to the meadow past the fence's end.
DOG_GATE = ((44, 26), (47, 29))
DOG_DARK = (30, 24, 22)
# Soft-coated wheaten terrier, facing right: c coat, s shaded coat, t wagging tail, e eye, n nose.
DOG_SPRITES = {
    "run": ("t.....ec", ".ccccccn", ".cccccs.", "s.....s."),
    "gather": ("......ec", "tccccccn", ".cccccs.", "..s.s..."),
    "sit": (".....ec.", ".....ccn", "t..cccs.", ".ccccs.."),
    "sniff": ("........", "tcccc...", ".cccccec", ".s..s.cn"),
    "bow": ("t.......", ".cc.....", ".cccc.ec", ".s..cccn"),
}


@dataclass(frozen=True)
class DogStep:
    start: float
    end: float
    pose: str
    origin: tuple[float, float]
    target: tuple[float, float]
    facing: int
    leap: float


@dataclass(frozen=True)
class DogOuting:
    start: float
    end: float
    steps: tuple[DogStep, ...]


@lru_cache(maxsize=16)
def dog_outing(slot: int, seed: int) -> DogOuting | None:
    """One energetic trip outside: out the door, zoomies around the yard and meadow, then home."""
    rng = random.Random(seed * 6151 + slot * 92821 + 5)
    if rng.random() > DOG_OUTING_CHANCE:
        return None
    start = slot * DOG_SLOT_SECONDS + rng.uniform(2, 18)
    t = start + DOG_DOOR_SECONDS
    steps: list[DogStep] = []
    position, facing, zone = DOG_DOORWAY, 1, "yard"

    def hold(pose: str, seconds: float):
        nonlocal t
        steps.append(DogStep(t, t + seconds, pose, position, position, facing, 0))
        t += seconds

    def go(target: tuple[float, float], speed: float, pose: str = "run"):
        nonlocal t, position, facing
        distance = math.dist(position, target)
        if target[0] != position[0]:
            facing = 1 if target[0] > position[0] else -1
        leap = rng.uniform(2.5, 4) if pose == "run" and distance > 18 and rng.random() < 0.3 else 0
        seconds = max(0.05, distance / speed)
        steps.append(DogStep(t, t + seconds, pose, position, target, facing, leap))
        t += seconds
        position = target

    hold("gather", 0.5)
    go(DOG_PORCH, 10, "trot")
    play_until = t + rng.uniform(35, 65)
    while t < play_until:
        meadow = rng.random() < 0.7
        target = (rng.uniform(48, 100), rng.randint(29, 31)) if meadow else (rng.uniform(9, 40), 26)
        if meadow != (zone == "meadow"):
            for gate in DOG_GATE if meadow else reversed(DOG_GATE):
                go(gate, rng.uniform(22, 30))
        go(target, rng.uniform(22, 34))
        zone = "meadow" if meadow else "yard"
        roll = rng.random()
        if roll < 0.15:
            hold("sniff", rng.uniform(1, 2.5))
        elif roll < 0.27:
            hold("sit", rng.uniform(1.5, 3))
        elif roll < 0.37:
            hold("bow", rng.uniform(0.6, 1))
    if zone == "meadow":
        for gate in reversed(DOG_GATE):
            go(gate, 26)
    go(DOG_PORCH, 24)
    go(DOG_DOORWAY, 8, "trot")
    t += 0.3
    return DogOuting(start, t + DOG_DOOR_SECONDS, tuple(steps))


def dog_allowed(environment: "OutsideEnvironment") -> bool:
    """Dry daylight only, and the dog stays in on Halloween and while Vesuvius erupts."""
    rain, snow = precipitation(environment)
    return environment.sun_altitude is not None and environment.sun_altitude > -0.833 and rain == 0 and snow == 0 and not holiday_features(environment) & {HALLOWEEN, VESUVIUS}


def dog_outings_between(seed: int, first: float, last: float):
    for slot in range(math.floor(first / DOG_SLOT_SECONDS) - 1, math.floor(last / DOG_SLOT_SECONDS) + 1):
        outing = dog_outing(slot, seed)
        if outing is not None and outing.start < last and outing.end > first:
            yield outing


def dog_state(environment: "OutsideEnvironment", elapsed: float, seed: int):
    """Return (door openness, dog pose or None) at `elapsed`."""
    if not dog_allowed(environment):
        return 0.0, None
    outing = next(dog_outings_between(seed, elapsed, elapsed), None)
    if outing is None:
        return 0.0, None
    door = max(0.0, min(1.0, (elapsed - outing.start) / DOG_DOOR_SECONDS, (outing.end - elapsed) / DOG_DOOR_SECONDS))
    step = next((step for step in outing.steps if step.start <= elapsed < step.end), None)
    if step is None:
        return door, None
    progress = (elapsed - step.start) / (step.end - step.start)
    x = step.origin[0] + (step.target[0] - step.origin[0]) * progress
    y = step.origin[1] + (step.target[1] - step.origin[1]) * progress
    pose = step.pose
    if pose in ("run", "trot"):
        stride = int(math.dist(step.origin, (x, y)) / 2.5) % 2
        pose = "gather" if stride else "run"
        if step.leap:
            y -= step.leap * math.sin(math.pi * progress)
        elif step.pose == "run" and stride:
            y -= 1
    # How much of the dog has emerged from the doorway: it steps out gradually and back in the same way.
    reveal = 1.0
    if step.origin == DOG_DOORWAY:
        reveal = 0.0 if step.target == DOG_DOORWAY else progress
    elif step.target == DOG_DOORWAY:
        reveal = 1 - progress
    return door, (x, y, step.facing, pose, reveal)


# The fireplace is lit below this temperature (°F); colder days burn a thicker plume.
SMOKE_MAX_TEMPERATURE = 45
# Cartoon smoke: the flue pops out a round puff every SMOKE_INTERVAL seconds, and each puff
# swells and rises on its own path, so the plume reads as a chain of separate puffs.
SMOKE_INTERVAL = 0.9
SMOKE_LIFETIME = 4.5
# Buoyant rise (px/s at the flue) decays over SMOKE_RISE_SECONDS; wind bends it over, so by
# SMOKE_BEND_WIND mph the rise has halved and puffs leave the flue nearly sideways.
SMOKE_RISE = 4.0
SMOKE_RISE_SECONDS = 2.0
SMOKE_BEND_WIND = 4
# Puffs leave the flue at SMOKE_RADIUS px and swell by SMOKE_GROWTH px/s up to SMOKE_MAX_RADIUS;
# each is up to ±SMOKE_LUMP larger or smaller, so the chain looks hand-drawn.
SMOKE_RADIUS = 1.2
SMOKE_GROWTH = 0.8
SMOKE_MAX_RADIUS = 3.0
SMOKE_LUMP = 0.2
# Puffs hold their opacity, then dissolve over their last SMOKE_FADE_SECONDS.
SMOKE_FADE_SECONDS = 1.2
# The clock label (as wide as "12:59P") sits right above the chimney on rows 1-6, so smoke
# thins out over SMOKE_CEILING_FADE rows and is gone by SMOKE_CEILING.
SMOKE_CEILING = 8
SMOKE_CEILING_FADE = 2
# Wind carries puffs right, like the flag, rain and snow, at this many px/s per mph; it also
# shreds them sooner.
SMOKE_WIND_DRIFT = 0.3
SMOKE_OPACITY = 0.85
SMOKE_COLOR = (214, 214, 220)
# Light from above: a puff's top is brightened and its underside shaded by up to this fraction.
SMOKE_SHADING = 0.3
# Puffs wider than SMOKE_RIM_RADIUS get a rim this much darker, which outlines each puff
# against the one behind it like an ink line.
SMOKE_RIM = 0.22
SMOKE_RIM_RADIUS = 1.3


def smoke_puffs(environment: "OutsideEnvironment", elapsed: float, seed: int) -> list[tuple[float, float, float, float]]:
    """(x, y, radius, opacity) for chimney smoke puffs, oldest first; none unless a known temperature is cold enough,
    except that the fire burns all Thanksgiving whatever the weather."""
    temperature = environment.weather.temperature
    cold = temperature is not None and temperature < SMOKE_MAX_TEMPERATURE
    if not cold and THANKSGIVING not in holiday_features(environment):
        return []
    # No fire burns in a wrecked hut.
    ruin = hut_ruin(environment)
    if ruin is not None and ruin.wrecked:
        return []
    wind = min(30, environment.weather.wind or 0)
    strength = 0.7 + 0.3 * min(1, (SMOKE_MAX_TEMPERATURE - temperature) / 25) if cold else 0.7
    life = SMOKE_LIFETIME / (1 + wind / 60)
    rise = SMOKE_RISE / (1 + wind / SMOKE_BEND_WIND)
    drift = wind * SMOKE_WIND_DRIFT
    newest = math.floor(elapsed / SMOKE_INTERVAL)
    puffs = []
    for n in range(newest - math.ceil(life / SMOKE_INTERVAL), newest + 1):
        age = elapsed - n * SMOKE_INTERVAL
        if not 0 <= age < life:
            continue
        phase = grain(n % 9973, 17, seed) / 97 * math.tau
        lump = 1 + SMOKE_LUMP * (grain(n % 9973, 29, seed) / 48.5 - 1)
        up = rise * SMOKE_RISE_SECONDS * (1 - math.exp(-age / SMOKE_RISE_SECONDS))
        # Puffs pick up the wind's speed within a fraction of a second of leaving the flue.
        across = drift * (age - 0.4 * (1 - math.exp(-age / 0.4)))
        # A faint sway keeps a calm column alive without leaning it; gusts toss puffs more.
        wobble = math.sin(age * 1.7 + phase) * (0.3 + wind / 40) * min(1, age)
        x = CHIMNEY_FLUE[0] + across + wobble
        y = CHIMNEY_FLUE[1] - up + math.cos(age * 2.3 + phase) * wind / 60 * min(1, age)
        opacity = SMOKE_OPACITY * strength * min(1, age / 0.15) * min(1, (life - age) / SMOKE_FADE_SECONDS)
        radius = min(SMOKE_MAX_RADIUS, SMOKE_RADIUS + SMOKE_GROWTH * age) * lump
        puffs.append((x, y, radius, opacity))
    return puffs


def draw_smoke(image: Image.Image, palette: Palette, environment: "OutsideEnvironment", elapsed: float, seed: int) -> Image.Image:
    puffs = smoke_puffs(environment, elapsed, seed)
    if not puffs:
        return image
    left = max(0, math.floor(min(x - r for x, _, r, _ in puffs)) - 1)
    right = min(WIDTH, math.ceil(max(x + r for x, _, r, _ in puffs)) + 1)
    top = max(SMOKE_CEILING, math.floor(min(y - r for _, y, r, _ in puffs)) - 1)
    bottom = min(HEIGHT, math.ceil(max(y + r for _, y, r, _ in puffs)) + 1)
    if left >= right or top >= bottom:
        return image
    columns = np.arange(left, right, dtype=np.float32)[None, :] + 0.5
    rows = np.arange(top, bottom, dtype=np.float32)[:, None] + 0.5
    ceiling = np.clip((rows - SMOKE_CEILING) / SMOKE_CEILING_FADE, 0, 1)
    illumination = min(1.0, max(palette.leaf_light) / max(DAY.leaf_light))
    color = np.array(mix(palette.horizon, SMOKE_COLOR, 0.35 + 0.4 * illumination), dtype=np.float32) * (0.45 + 0.55 * illumination)
    pixels = np.array(image, dtype=np.float32)
    region = pixels[top:bottom, left:right]
    # Oldest first, so each newer puff overlaps the one above it and its lit top edge
    # separates the two.
    for x, y, radius, opacity in puffs:
        distance = np.hypot(columns - x, rows - y)
        # A crisp disc, antialiased over one pixel so it glides smoothly between pixels.
        cover = np.clip(radius + 0.5 - distance, 0, 1) * opacity * ceiling
        shade = 1 - SMOKE_SHADING * np.clip((rows - y) / radius, -1, 1)
        if radius > SMOKE_RIM_RADIUS:
            shade = shade * (1 - SMOKE_RIM * np.clip(distance - radius + 1.3, 0, 1))
        tint = np.clip(color[None, None, :] * shade[..., None], 0, 255)
        region += (tint - region) * cover[..., None]
    pixels[top:bottom, left:right] = region
    return Image.fromarray(np.round(pixels).astype(np.uint8), "RGB")


def draw_hut_and_dog(image: Image.Image, palette: Palette, door: float, dog, elapsed: float):
    d = ImageDraw.Draw(image)
    x0, y0, x1, y1 = HUT_DOOR
    if door > 0:
        d.rectangle(HUT_DOOR, fill=mix(palette.door, (6, 4, 4), 0.75))
        panel = round((x1 - x0 + 1) * (1 - door))
        if panel > 0:
            d.rectangle((x0, y0, x0 + panel - 1, y1), fill=palette.door)
            if panel >= 3:
                d.point((x0 + panel - 1, HUT_KNOB[1]), fill=palette.trim)
        else:
            # The open door, seen edge-on at its hinge.
            d.line((x0, y0, x0, y1), fill=mix(palette.door, palette.trunk, 0.5))
    if dog is None:
        return
    x, y, facing, pose, reveal = dog
    coat, shade = palette.dog, mix(palette.dog, palette.trunk, 0.3)
    colors = {"c": coat, "s": shade, "t": coat, "e": DOG_DARK, "n": DOG_DARK}
    wag = int(elapsed * 7) % 2
    sprite = DOG_SPRITES[pose]
    left, top = round(x) - 4, round(y) - len(sprite) + 1
    for row, line in enumerate(sprite):
        for column, char in enumerate(line):
            if char == ".":
                continue
            px = left + (column if facing > 0 else len(line) - 1 - column)
            py = top + row - (wag if char == "t" else 0)
            # Only the part of the dog that has come out through the doorway shows.
            if reveal < 1 and not (x0 - reveal * 10 <= px <= x1 + reveal * 10 and py >= y0):
                continue
            if 0 <= px < WIDTH and 0 <= py < HEIGHT:
                d.point((px, py), fill=colors[char])


def draw_sprite(image: Image.Image, rows: tuple[str, ...], anchor: str, x: float, y: float, facing: int, colors: dict[str, Color]):
    """Draw a right-facing character sprite (mirrored when facing left) with its anchor pixel at (x, y)."""
    anchor_y = next(row for row, line in enumerate(rows) if anchor in line)
    anchor_x = rows[anchor_y].index(anchor)
    d = ImageDraw.Draw(image)
    for row, line in enumerate(rows):
        for column, char in enumerate(line):
            if char == ".":
                continue
            px = round(x) + (column - anchor_x) * (1 if facing >= 0 else -1)
            py = round(y) + row - anchor_y
            if 0 <= px < WIDTH and 0 <= py < HEIGHT:
                d.point((px, py), fill=colors[char])


OWL_SLOT_SECONDS = 300
OWL_VISIT_CHANCE = 0.65
# Owls come out once civil twilight has ended.
OWL_SUN_ALTITUDE = -6
# Feet on the tip of the tree's lower-left limb, clear of the temperature label.
OWL_PERCH = (103, 19)
# Where the flying owl's body meets the perched owl's chest, so landing and takeoff do not jump.
OWL_PERCH_BODY = (OWL_PERCH[0], OWL_PERCH[1] - 3)
OWL_FLIGHT_SPEED = 17
OWL_LANDING_SECONDS = 0.4
OWL_EYES = (255, 208, 40)
OWL_BLINK_WINDOW = 4.0
OWL_BLINK_SECONDS = 0.2
# Slow, deep wingbeats in bursts, then a short glide on level wings.
OWL_WINGBEAT_SECONDS = 0.75
OWL_WINGBEATS = 3
OWL_GLIDE_SECONDS = 1.1
# Perched sprites face the viewer: u ear tufts, e eyes, k beak, f feathers, c chest, t talons.
# Flight sprites face right (mirrored for left), anchored on the body b, with h the head and no eyeshine.
OWL_SPRITES = {
    "perch": (("u.u", "eke", "fff", "fcf", "fcf", ".t."), "t"),
    "flare": (("f...f", "fekef", ".fff.", ".fcf.", ".fcf.", "..t.."), "t"),
    "up": (("f...........f", "ff.........ff", ".fff.....fff.", "...fff.fhh...", "....ffbfhh...", ".....ccc....."), "b"),
    "lift": (("ff.........ff", ".ffff...ffff.", "....ff.f.hh..", "....ffbfhh...", ".....ccc....."), "b"),
    "glide": (("f...........f", ".fffff.fffff.", "....ffbfhh...", ".....ccc....."), "b"),
    "stroke": ((".........hh..", "...fffbfhhf..", ".fff.ccc.fff.", "ff.........ff"), "b"),
    "down": ((".........hh..", "....ffbfhh...", "...ffcccff...", "..ff.....ff..", ".ff.......ff.", "f...........f"), "b"),
}
# Wing positions from fully raised to fully lowered.
OWL_STROKE = ("up", "lift", "glide", "stroke", "down")


@dataclass(frozen=True)
class OwlVisit:
    arrive: float
    land: float
    leave: float
    gone: float
    entry: tuple[float, float]
    exit: tuple[float, float]


@lru_cache(maxsize=16)
def owl_visit(slot: int, seed: int) -> OwlVisit | None:
    """Glide in from either edge, perch on the tree for a few minutes, then fly off. Never spans two slots."""
    rng = random.Random(seed * 7919 + slot * 104729 + 11)
    if rng.random() > OWL_VISIT_CHANCE:
        return None
    arrive = slot * OWL_SLOT_SECONDS + rng.uniform(5, 40)
    # Low enough that raised wings stay clear of the corner labels.
    entry = (rng.choice((-7, WIDTH + 6)), rng.uniform(11, 14))
    exit = (rng.choice((-7, WIDTH + 6)), rng.uniform(10, 13))
    land = arrive + math.dist(entry, OWL_PERCH_BODY) / OWL_FLIGHT_SPEED
    leave = land + rng.uniform(150, 220)
    return OwlVisit(arrive, land, leave, leave + math.dist(OWL_PERCH_BODY, exit) / OWL_FLIGHT_SPEED, entry, exit)


@lru_cache(maxsize=64)
def owl_blinks(window: int, seed: int) -> tuple[float, ...]:
    """Blink start times within a window: usually one, sometimes a quick double."""
    rng = random.Random(seed * 3571 + window * 7307 + 3)
    first = rng.uniform(0.2, OWL_BLINK_WINDOW - 0.8)
    return (first, first + 0.38) if rng.random() < 0.3 else (first,)


def owl_allowed(environment: "OutsideEnvironment") -> bool:
    rain, snow = precipitation(environment)
    return environment.sun_altitude is not None and environment.sun_altitude < OWL_SUN_ALTITUDE and rain == 0 and snow < 1 and (environment.weather.wind or 0) < 25 and not holiday_features(environment) & {HALLOWEEN, HOTDOG, VESUVIUS} and not tree_ornaments_shown(environment)


def owl_flight(origin: tuple[float, float], target: tuple[float, float], progress: float, age: float):
    """A swooping flight: bursts of slow, deep wingbeats between short glides on level wings."""
    x = origin[0] + (target[0] - origin[0]) * progress
    y = origin[1] + (target[1] - origin[1]) * progress + 3 * math.sin(math.pi * progress)
    flapping = OWL_WINGBEATS * OWL_WINGBEAT_SECONDS
    beat = age % (flapping + OWL_GLIDE_SECONDS)
    # Wing height from 1 (raised) to -1 (lowered). Each beat starts and ends level, so glides join it smoothly.
    lift = math.sin(2 * math.pi * beat / OWL_WINGBEAT_SECONDS) if beat < flapping else 0.0
    pose = OWL_STROKE[round((1 - lift) * 2)]
    # The downstroke heaves the body up; it sinks again as the wings rise.
    return x, y + 0.6 * lift, 1 if target[0] > origin[0] else -1, pose


def owl_state(environment: "OutsideEnvironment", elapsed: float, seed: int):
    """Return (x, y, facing, pose, eye openness) or None while the owl is away."""
    if not owl_allowed(environment):
        return None
    visit = owl_visit(math.floor(elapsed / OWL_SLOT_SECONDS), seed)
    if visit is None or not visit.arrive <= elapsed < visit.gone:
        return None
    if elapsed < visit.land:
        # Eyeshine only shows once the owl has settled on the branch and faces the viewer.
        if elapsed >= visit.land - OWL_LANDING_SECONDS:
            return *OWL_PERCH, 1, "flare", 0.0
        progress = (elapsed - visit.arrive) / (visit.land - OWL_LANDING_SECONDS - visit.arrive)
        return *owl_flight(visit.entry, OWL_PERCH_BODY, progress, elapsed - visit.arrive), 0.0
    if elapsed >= visit.leave:
        progress = (elapsed - visit.leave) / (visit.gone - visit.leave)
        return *owl_flight(OWL_PERCH_BODY, visit.exit, progress, elapsed - visit.leave), 0.0
    window, moment = divmod(elapsed, OWL_BLINK_WINDOW)
    openness = 1.0
    for blink in owl_blinks(int(window), seed):
        if blink <= moment < blink + OWL_BLINK_SECONDS:
            # The lids snap shut, stay closed briefly, then open again.
            phase = (moment - blink) / OWL_BLINK_SECONDS
            openness = 0.35 if phase < 0.25 or phase >= 0.75 else 0.0
    return *OWL_PERCH, 1, "perch", openness


def draw_owl(image: Image.Image, palette: Palette, owl):
    if owl is None:
        return
    x, y, facing, pose, openness = owl
    feathers = mix(palette.animal, palette.trunk, 0.2)
    colors = {
        "u": mix(feathers, palette.trunk, 0.3),
        "f": feathers,
        "c": mix(palette.animal, palette.trim, 0.35),
        "b": feathers,
        # A pale facial disc picks the head out against the dark back.
        "h": mix(palette.animal, palette.trim, 0.5),
        "k": mix(feathers, palette.trunk, 0.5),
        "t": mix(palette.animal, palette.trim, 0.5),
        # Eyeshine stays bright in the dark; a blink dims it to the surrounding feathers.
        "e": mix(feathers, OWL_EYES, openness),
    }
    rows, anchor = OWL_SPRITES[pose]
    draw_sprite(image, rows, anchor, x, y, facing, colors)


EAGLE_SLOT_SECONDS = 240
EAGLE_VISIT_CHANCE = 0.5
EAGLE_SUN_ALTITUDE = 5
# Seconds the dog must be indoors, door shut, before and after an eagle visit.
EAGLE_DOG_CLEARANCE = 10
# Soaring circles over the pond: center x, center y and vertical radius of the orbit ellipse.
EAGLE_ORBIT = (66, 10, 2.5)
EAGLE_GLIDE_SPEED = 15
EAGLE_DIVE_SECONDS = 1.3
EAGLE_STRIKE_SECONDS = 0.55
EAGLE_CLIMB_SPEED = 15
# Body row while the talons are in the pond.
EAGLE_STRIKE_Y = 25
EAGLE_WATER_Y = 27
EAGLE_SPLASH_SECONDS = 0.8
EAGLE_RIPPLE_SECONDS = 2.2
# |cos| of the orbit angle, i.e. how squarely the eagle crosses the view: above SIDE it shows its profile, above
# SPREAD it is banking through a three-quarter view, and below that it flies straight away from or toward the viewer
# with both wings outstretched.
EAGLE_SIDE_VIEW = 0.8
EAGLE_SPREAD_VIEW = 0.4
EAGLE_DARK = (74, 50, 34)
EAGLE_WHITE = (242, 240, 228)
EAGLE_GOLD = (238, 182, 52)
# Bald eagle facing right: d dark plumage, b body (anchor), w white head and tail, y beak and talons.
EAGLE_SPRITES = {
    # Profile: the near wing sweeps back over a long, low body.
    "glide": ("....dd.......", ".....ddd..ww.", "wwdddddbddwwy"),
    "up": ("...d.........", "....dd.......", ".....ddd..ww.", "wwdddddbddwwy"),
    "down": ("..........ww.", "wwdddddbddwwy", "......dd.....", ".....d......."),
    # Banking away or toward the viewer: the wings open out as the body foreshortens.
    "three_back": ("d........w...", ".ddddddbdddd.", "..wwdddd....."),
    "three_front": ("d........ww..", ".ddddddbdwwy.", "...ddddd....."),
    # Flying straight away (white tail fan below) or straight toward the viewer (white head and beak above).
    "back": ("d.......w.......d", ".dddddddbddddddd.", "...ddddwwwdddd..."),
    "front": (".......www.......", "d......wyw......d", ".dddddddbddddddd.", "...ddddddddddd..."),
    "stoop": ("ww......", "..dd....", "...dbd..", "....ddww", "......wy"),
    "flare": ("..d.d....", "...dd....", "...dd..ww", "wwddbddww", ".....yy.."),
}
SPLASH_DROPS = ((-1.6, 13), (-0.8, 17), (0, 19), (0.8, 16), (1.7, 12), (-2.6, 9), (2.5, 10))
# The eagle's quarry, a cartoon trout facing right: b slate-blue back, s silver flank, w white belly, e eye, t tail.
# The back stays dark so the trout stands out against the blue pond. It is anchored at its middle.
FISH_SPRITES = (("t..bbb..", ".tsssses", "t..www.."), ("...bbb..", "ttsssses", "...www.."))
FISH_COLORS = {"b": (70, 100, 140), "s": (214, 228, 238), "w": (255, 255, 255), "e": (10, 14, 24), "t": (110, 146, 188)}
# The fish surfaces this long before the eagle glides in, so the eagle's arrival is no surprise.
FISH_LEAD_SECONDS = 6
# It swims back and forth along the pond's middle row, its anchor between these columns (the pond's widest span).
FISH_SWIM = (58, 73)
FISH_ROW = 27
FISH_SWIM_PERIOD = 9
# It leaps clear of the water when it surfaces and every so often after, until shortly before the eagle stoops.
FISH_HOP_EVERY = 6
FISH_HOP_SECONDS = 0.9
FISH_HOP_HEIGHT = 5
FISH_HOP_CLEARANCE = 2
FISH_RING_SECONDS = 1.2
# How much of the pond's color tints the fish while it is under water.
FISH_SUBMERGED = 0.1


@dataclass(frozen=True)
class EagleVisit:
    # The fish surfaces at `start`; the eagle glides in at `arrive`.
    start: float
    arrive: float
    soar: float
    dive: float
    strike: float
    climb: float
    end: float
    heading: int
    entry: tuple[float, float]
    radius: float
    lap: float
    strike_x: float
    exit: tuple[float, float]
    # Phase of the fish's swim, solved so that it is right under strike_x at the strike.
    fish_phase: float

    def orbit_point(self, t: float) -> tuple[float, float, float, float]:
        """Position on the soaring circle, plus the cosine and sine of the orbit angle at time t. The cosine (times
        `heading`) is the sign of horizontal travel; a positive sine means the eagle is heading away from the viewer."""
        cx, cy, ry = EAGLE_ORBIT
        angle = 2 * math.pi * (t - self.soar) / self.lap
        return cx + self.heading * self.radius * math.sin(angle), cy - ry * math.cos(angle), self.heading * math.cos(angle), math.sin(angle)

    def fish_x(self, t: float) -> tuple[float, int]:
        """The swimming fish's anchor column and the way it faces."""
        low, high = FISH_SWIM
        angle = 2 * math.pi * (t - self.strike) / FISH_SWIM_PERIOD + self.fish_phase
        return (low + high) / 2 + (high - low) / 2 * math.sin(angle), 1 if math.cos(angle) >= 0 else -1

    def fish_leap(self, t: float) -> float | None:
        """When the fish's latest leap at or before t began, or None if there is none: it leaps as it surfaces and every
        FISH_HOP_EVERY seconds after, but only while a whole leap ends well before the eagle stoops."""
        if t < self.start:
            return None
        leap = self.start + (t - self.start) // FISH_HOP_EVERY * FISH_HOP_EVERY
        return leap if leap + FISH_HOP_SECONDS <= self.dive - FISH_HOP_CLEARANCE else None

    def fish_hop(self, t: float) -> float | None:
        """Progress (0 to 1) through a leap at time t, or None while the fish swims."""
        leap = self.fish_leap(t)
        if leap is None or t - leap >= FISH_HOP_SECONDS:
            return None
        return (t - leap) / FISH_HOP_SECONDS


@lru_cache(maxsize=16)
def eagle_visit(slot: int, seed: int) -> EagleVisit | None:
    """A fish surfaces in the pond; the eagle glides in, circles over the pond, stoops to snatch the fish, then labors
    away with it. Never spans two slots."""
    rng = random.Random(seed * 4421 + slot * 65537 + 17)
    if rng.random() > EAGLE_VISIT_CHANCE:
        return None
    cx, cy, ry = EAGLE_ORBIT
    heading = rng.choice((-1, 1))
    entry = (-8 if heading > 0 else WIDTH + 7, rng.uniform(7, 9))
    start = slot * EAGLE_SLOT_SECONDS + rng.uniform(5, 60)
    arrive = start + FISH_LEAD_SECONDS
    soar = arrive + math.dist(entry, (cx, cy - ry)) / EAGLE_GLIDE_SPEED
    radius = rng.uniform(20, 26)
    lap = 2 * math.pi * radius / EAGLE_GLIDE_SPEED
    # Laps end at the far left or right of the circle, where the eagle turns and stoops toward the pond.
    dive = soar + lap * rng.choice((1.25, 1.75, 2.25))
    strike = dive + EAGLE_DIVE_SECONDS
    climb = strike + EAGLE_STRIKE_SECONDS
    low, high = FISH_SWIM
    strike_x = rng.uniform(low, high)
    # Either branch of the arcsine puts the fish at strike_x; they differ in which way it is swimming.
    reach = math.asin(max(-1.0, min(1.0, (strike_x - (low + high) / 2) / ((high - low) / 2))))
    fish_phase = reach if rng.random() < 0.5 else math.pi - reach
    exit = (rng.choice((-8, WIDTH + 7)), rng.uniform(7, 10))
    end = climb + abs(exit[0] - strike_x) / EAGLE_CLIMB_SPEED
    return EagleVisit(start, arrive, soar, dive, strike, climb, end, heading, entry, radius, lap, strike_x, exit, fish_phase)


def eagle_visits_between(seed: int, first: float, last: float):
    for slot in range(math.floor(first / EAGLE_SLOT_SECONDS), math.floor(last / EAGLE_SLOT_SECONDS) + 1):
        visit = eagle_visit(slot, seed)
        if visit is not None and visit.start < last and visit.end > first:
            yield visit


def eagle_visits_present(environment: "OutsideEnvironment", seed: int, first: float, last: float):
    """Visits that actually happen: the dog is scared of the eagle, so it skips any visit near a dog outing, and it keeps
    out of the sky while the skywriter is up."""
    if not eagle_allowed(environment):
        return
    dog_out = dog_allowed(environment)
    for visit in eagle_visits_between(seed, first, last):
        if dog_out and next(dog_outings_between(seed, visit.start - EAGLE_DOG_CLEARANCE, visit.end + EAGLE_DOG_CLEARANCE), None) is not None:
            continue
        if next(skywriter_shows_present(environment, seed, visit.start, visit.end), None) is not None:
            continue
        yield visit


def eagle_allowed(environment: "OutsideEnvironment") -> bool:
    """Daytime fair weather only: clear to broken clouds, dry, not too windy or foggy, and an unfrozen pond. The ghost owns
    Halloween's sky, and the eagle stays away on July 4, Vesuvius day and from Thanksgiving's dinner on."""
    w = environment.weather
    rain, snow = precipitation(environment)
    age = dinner_seconds(environment)
    return (
        environment.sun_altitude is not None
        and environment.sun_altitude > EAGLE_SUN_ALTITUDE
        and not holiday_features(environment) & {HALLOWEEN, HOTDOG, VESUVIUS}
        and (age is None or age < 0)
        and w.code in (800, 801, 802, 803)
        and cloud_cover(environment) <= 0.75
        and rain == 0
        and snow == 0
        and (w.wind or 0) < 25
        and (w.visibility is None or w.visibility >= 5000)
        and (w.temperature is None or w.temperature > 32)
    )


@dataclass(frozen=True)
class EagleState:
    visit: EagleVisit
    # The eagle's body (x, y), the way it faces and its EAGLE_SPRITES pose; None until it glides in.
    bird: tuple[float, float, int, str] | None
    # The swimming fish's anchor (x, y) and facing, and its leap progress (None while swimming); None once caught.
    fish: tuple[float, float, int, float | None] | None
    carrying: bool


def orbit_view(cosine: float, sine: float) -> str:
    """The eagle's pose for a point on its soaring circle: profile while crossing, wings outstretched in the turns."""
    if abs(cosine) >= EAGLE_SIDE_VIEW:
        return "glide"
    away = sine > 0
    if abs(cosine) >= EAGLE_SPREAD_VIEW:
        return "three_back" if away else "three_front"
    return "back" if away else "front"


def eagle_state(environment: "OutsideEnvironment", elapsed: float, seed: int) -> EagleState | None:
    """The eagle and its fish at `elapsed`, or None while no visit is under way. On Thanksgiving it skips any visit that
    would still be going when the dinner story starts."""
    visit = next(eagle_visits_present(environment, seed, elapsed, elapsed), None)
    if visit is None or not before_dinner(environment, elapsed, visit.end):
        return None
    t = elapsed
    fish = None
    if t < visit.strike:
        x, facing = visit.fish_x(t)
        hop = visit.fish_hop(t)
        lift = FISH_HOP_HEIGHT * 4 * hop * (1 - hop) if hop is not None else 0
        fish = (x, FISH_ROW - lift, facing, hop)
    if t < visit.arrive:
        return EagleState(visit, None, fish, False)
    cx, cy, ry = EAGLE_ORBIT
    if t < visit.soar:
        progress = (t - visit.arrive) / (visit.soar - visit.arrive)
        x = visit.entry[0] + (cx - visit.entry[0]) * progress
        y = visit.entry[1] + (cy - ry - visit.entry[1]) * progress
        return EagleState(visit, (x, y, visit.heading, "glide"), fish, False)
    if t < visit.dive:
        x, y, travel, sine = visit.orbit_point(t)
        pose = orbit_view(travel, sine)
        # A lazy wingbeat now and then between long glides, seen while the eagle is in profile.
        beat = (t - visit.soar) % 7
        if pose == "glide" and beat < 0.72:
            pose = ("up", "glide", "down", "glide")[int(beat / 0.18) % 4]
        return EagleState(visit, (x, y, 1 if travel >= 0 else -1, pose), fish, False)
    x0, y0, travel, sine = visit.orbit_point(visit.dive)
    toward_pond = 1 if visit.strike_x >= x0 else -1
    if t < visit.strike:
        progress = (t - visit.dive) / EAGLE_DIVE_SECONDS
        x = x0 + (visit.strike_x - x0) * progress
        y = y0 + (EAGLE_STRIKE_Y - y0) * progress * progress
        # It finishes its turn, folds its wings and stoops.
        if progress < 0.12:
            pose = orbit_view(travel, sine)
        elif progress < 0.25:
            pose = "three_back" if sine > 0 else "three_front"
        else:
            pose = "stoop"
        return EagleState(visit, (x, y, toward_pond, pose), fish, False)
    if t < visit.climb:
        return EagleState(visit, (visit.strike_x, EAGLE_STRIKE_Y, toward_pond, "flare"), None, True)
    progress = (t - visit.climb) / (visit.end - visit.climb)
    x = visit.strike_x + (visit.exit[0] - visit.strike_x) * progress
    y = EAGLE_STRIKE_Y + (visit.exit[1] - EAGLE_STRIKE_Y) * (1 - (1 - progress) ** 2)
    # Hard, quick wingbeats carrying the catch.
    pose = ("up", "glide", "down", "glide")[int((t - visit.climb) / 0.12) % 4]
    return EagleState(visit, (x, y, 1 if visit.exit[0] > visit.strike_x else -1, pose), None, True)


def draw_pond_rings(image: Image.Image, palette: Palette, x: float, since: float, seconds: float, strength: float):
    """Rings spreading across the pond from column x, `since` seconds after the water was broken."""
    if not 0 <= since < seconds:
        return
    d = ImageDraw.Draw(image)
    water = mix(palette.glint, (240, 246, 246), 0.5)
    fade = 1 - since / seconds
    reach = 1.5 + since * 5
    for dx, dy in ((-reach, 0), (reach, 0), (-reach * 0.7, 1), (reach * 0.7, 1)):
        px, py = round(x + dx), EAGLE_WATER_Y + dy
        if 0 <= px < WIDTH and LAND.getpixel((px, py)) == INDEX["water"]:
            d.point((px, py), fill=mix(image.getpixel((px, py)), water, fade * strength))


def draw_fish(image: Image.Image, palette: Palette, x: float, y: float, facing: int, elapsed: float, in_pond: bool):
    """The cartoon fish, its tail flicking. In the pond, the part below the surface takes on the water's color and
    nothing shows on the banks."""
    rows = FISH_SPRITES[int(elapsed * 6) % 2]
    anchor_y = len(rows) // 2
    anchor_x = len(rows[anchor_y]) // 2
    colors = FISH_COLORS
    d = ImageDraw.Draw(image)
    surface = WATER_ROWS[0] if in_pond else HEIGHT
    for row, line in enumerate(rows):
        for column, char in enumerate(line):
            if char == ".":
                continue
            px = round(x) + (column - anchor_x) * (1 if facing >= 0 else -1)
            py = round(y) + row - anchor_y
            if not (0 <= px < WIDTH and 0 <= py < HEIGHT):
                continue
            color = colors[char]
            if py >= surface:
                if not WATER[py, px]:
                    continue
                color = mix(color, palette.water, FISH_SUBMERGED)
            d.point((px, py), fill=color)


def draw_pond_fish(image: Image.Image, palette: Palette, eagle: EagleState | None, elapsed: float):
    """The fish swimming in the pond before the eagle takes it, and the rings where it breaks the surface."""
    if eagle is None or eagle.fish is None:
        return
    visit = eagle.visit
    # The water breaks where each leap leaves and re-enters it.
    leap = visit.fish_leap(elapsed)
    if leap is not None:
        for moment in (leap, leap + FISH_HOP_SECONDS):
            draw_pond_rings(image, palette, visit.fish_x(moment)[0], elapsed - moment, FISH_RING_SECONDS, 0.5)
    x, y, facing, _ = eagle.fish
    draw_fish(image, palette, x, y, facing, elapsed, True)


def draw_eagle(image: Image.Image, palette: Palette, eagle: EagleState | None, elapsed: float):
    if eagle is None or eagle.bird is None:
        return
    visit = eagle.visit
    x, y, facing, pose = eagle.bird
    d = ImageDraw.Draw(image)
    since_strike = elapsed - visit.strike
    draw_pond_rings(image, palette, visit.strike_x, since_strike, EAGLE_RIPPLE_SECONDS, 0.7)
    if eagle.carrying:
        # The catch hangs head-first below the talons, still wriggling; in the flare it is just leaving the water.
        draw_fish(image, palette, x, y + 3, facing, elapsed, pose == "flare")
    lit = mix(EAGLE_DARK, palette.animal, 0.15)
    colors = {"d": lit, "b": lit, "w": mix(EAGLE_WHITE, palette.snowcap, 0.3), "y": EAGLE_GOLD}
    draw_sprite(image, EAGLE_SPRITES[pose], "b", x, y, facing, colors)
    if eagle.carrying and pose != "flare":
        bx, by = round(x), round(y)
        if 0 <= bx < WIDTH and 0 <= by + 1 < HEIGHT:
            d.point((bx, by + 1), fill=EAGLE_GOLD)
    if 0 <= since_strike < EAGLE_SPLASH_SECONDS:
        water = mix(palette.glint, (240, 246, 246), 0.5)
        fade = 1 - since_strike / EAGLE_SPLASH_SECONDS
        for vx, vy in SPLASH_DROPS:
            px = round(visit.strike_x + vx * since_strike * 4)
            py = round(EAGLE_WATER_Y - (vy * since_strike - 24 * since_strike * since_strike))
            if 0 <= px < WIDTH and 0 <= py <= EAGLE_WATER_Y:
                d.point((px, py), fill=mix(image.getpixel((px, py)), water, 0.9 * fade))


FIREFLY_COUNT = 12
# Fireflies rise from the grass at dusk and thin out a couple of hours after nightfall.
FIREFLY_DUSK_ALTITUDE = -3
FIREFLY_DUSK_RAMP = 3
FIREFLY_SECONDS = 2.25 * 3600
FIREFLY_FADE_SECONDS = 3600
FIREFLY_MIN_TEMPERATURE = 60
FIREFLY_WARM_TEMPERATURE = 75
FIREFLY_MAX_WIND = 10
FIREFLY_FLASH_SECONDS = 0.55
FIREFLY_FLASH_CHANCE = 0.85
FIREFLY_ANSWER_CHANCE = 0.8
FIREFLY_JITTER = 0.8
# Each flash is a short rising "J" stroke.
FIREFLY_RISE = 2
FIREFLY_ROWS = (20, 30)
FIREFLY_COLUMNS = (2, 102)
FIREFLY_LIGHT = (214, 255, 92)
FIREFLY_GLOW = (120, 170, 40)
# Followers answer the flash of the firefly they court.
FIREFLY_PAIRS = {1: 0, 6: 5}
# Pond reflections mirror about the water's top edge.
POND_MIRROR_Y = 51


@dataclass(frozen=True)
class Firefly:
    home: tuple[float, float]
    reach: tuple[float, float]
    rates: tuple[float, float]
    phases: tuple[float, float]
    period: float
    offset: float
    leader: int
    delay: float


def unit_hash(*values: int) -> float:
    """A cheap, stable hash of integers to [0, 1)."""
    h = 2166136261
    for value in values:
        h = ((h ^ (value & 0xFFFFFFFF)) * 16777619) & 0xFFFFFFFF
    h ^= h >> 15
    h = (h * 2246822519) & 0xFFFFFFFF
    h ^= h >> 13
    return h / 2**32


@lru_cache(maxsize=4)
def fireflies(seed: int) -> tuple[Firefly, ...]:
    """Fixed flight paths and flash rhythms, listed in the order they appear as activity rises."""
    rng = random.Random(seed * 6271 + 29)
    flies: list[Firefly] = []
    for index in range(FIREFLY_COUNT):
        leader = FIREFLY_PAIRS.get(index, index)
        if leader != index:
            hx = flies[leader].home[0]
            home = (min(FIREFLY_COLUMNS[1] - 4, max(FIREFLY_COLUMNS[0] + 4, hx + rng.choice((-1, 1)) * rng.uniform(6, 12))), rng.uniform(23, 28))
        else:
            home = (rng.uniform(FIREFLY_COLUMNS[0] + 4, FIREFLY_COLUMNS[1] - 4), rng.uniform(22, 28))
        flies.append(Firefly(
            home=home,
            reach=(rng.uniform(4, 9), rng.uniform(1, 2.2)),
            rates=(rng.uniform(0.05, 0.11), rng.uniform(0.12, 0.25)),
            phases=(rng.uniform(0, math.tau), rng.uniform(0, math.tau)),
            period=rng.uniform(2.5, 5),
            offset=rng.uniform(0, 5),
            leader=leader,
            delay=rng.uniform(0.5, 0.9) if leader != index else 0.0,
        ))
    return tuple(flies)


def firefly_activity(environment: "OutsideEnvironment") -> float:
    """0..1: warm, calm, dry summer evenings only, from dusk until a couple of hours after nightfall."""
    w = environment.weather
    altitude = environment.sun_altitude
    if environment.season != "summer" or altitude is None or w.code is None or w.temperature is None or holiday_features(environment) & {HALLOWEEN, VESUVIUS}:
        return 0.0
    rain, snow = precipitation(environment)
    if rain > 0 or snow > 0 or (w.wind or 0) >= FIREFLY_MAX_WIND or w.temperature < FIREFLY_MIN_TEMPERATURE:
        return 0.0
    since = environment.since_nightfall
    if since is not None and since < 12 * 3600:
        evening = (FIREFLY_SECONDS - since) / FIREFLY_FADE_SECONDS
    elif altitude > NIGHT_ALTITUDE and environment.sun_azimuth >= 180:
        # Evening twilight before tonight's nightfall; the setting sun is always in the west.
        evening = 1.0
    else:
        return 0.0
    dusk = (FIREFLY_DUSK_ALTITUDE - altitude) / FIREFLY_DUSK_RAMP
    warmth = (w.temperature - FIREFLY_MIN_TEMPERATURE) / (FIREFLY_WARM_TEMPERATURE - FIREFLY_MIN_TEMPERATURE)
    return max(0.0, min(1.0, evening, dusk)) * (0.35 + 0.65 * max(0.0, min(1.0, warmth)))


def firefly_flash(index: int, fly: Firefly, flies: tuple[Firefly, ...], elapsed: float, seed: int) -> float | None:
    """Seconds into the current flash, or None while the firefly is dark."""
    source = flies[fly.leader]
    t = elapsed - fly.delay
    cycle = math.floor((t - source.offset) / source.period)
    if unit_hash(seed, fly.leader, cycle, 1) > FIREFLY_FLASH_CHANCE:
        return None
    if index != fly.leader and unit_hash(seed, index, cycle, 2) > FIREFLY_ANSWER_CHANCE:
        return None
    age = t - (source.offset + cycle * source.period + unit_hash(seed, fly.leader, cycle, 3) * FIREFLY_JITTER)
    return age if 0 <= age < FIREFLY_FLASH_SECONDS else None


def firefly_glows(environment: "OutsideEnvironment", elapsed: float, seed: int) -> list[tuple[float, float, float]]:
    """Return (x, y, brightness) for each firefly currently lit."""
    present = firefly_activity(environment) * FIREFLY_COUNT
    flies = fireflies(seed)
    lit = []
    for index, fly in enumerate(flies[:math.ceil(present)]):
        age = firefly_flash(index, fly, flies, elapsed, seed)
        if age is None:
            continue
        # A quick rise, a short hold, then a fading afterglow.
        envelope = age / 0.08 if age < 0.08 else 1.0 if age < 0.2 else ((FIREFLY_FLASH_SECONDS - age) / (FIREFLY_FLASH_SECONDS - 0.2)) ** 2
        (hx, hy), (ax, ay), (fx, fy), (px, py) = fly.home, fly.reach, fly.rates, fly.phases
        x = hx + ax * math.sin(elapsed * fx + px) + 0.4 * ax * math.sin(elapsed * fx * 2.3 + px * 1.7)
        y = hy + ay * math.sin(elapsed * fy + py) - FIREFLY_RISE * (age / FIREFLY_FLASH_SECONDS) ** 1.5
        x = min(FIREFLY_COLUMNS[1], max(FIREFLY_COLUMNS[0], x))
        y = min(FIREFLY_ROWS[1], max(FIREFLY_ROWS[0], y))
        lit.append((x, y, envelope * min(1.0, present - index)))
    return lit


def draw_fireflies(image: Image.Image, glows: list[tuple[float, float, float]]):
    d = ImageDraw.Draw(image)
    for fx, fy, strength in glows:
        x, y = round(fx), round(fy)
        if strength > 0.5:
            for dx, dy in ((-1, 0), (1, 0), (0, -1), (0, 1)):
                px, py = x + dx, y + dy
                if 0 <= px < WIDTH and 0 <= py < HEIGHT:
                    d.point((px, py), fill=mix(image.getpixel((px, py)), FIREFLY_GLOW, (strength - 0.5) * 0.45))
        reflection = POND_MIRROR_Y - y
        if 0 <= reflection < HEIGHT and LAND.getpixel((x, reflection)) == INDEX["water"]:
            d.point((x, reflection), fill=mix(image.getpixel((x, reflection)), FIREFLY_LIGHT, strength * 0.35))
        d.point((x, y), fill=mix(image.getpixel((x, y)), FIREFLY_LIGHT, strength))


LEAF_SLOT_SECONDS = 45
LEAF_GUST_CHANCE = 0.72
LEAF_GUST_SIZE = 6
# More of a gust's leaves come down in a breeze, a strong wind and a gale.
LEAF_BREEZE_MPH = 8
LEAF_GUST_MPH = 16
LEAF_GALE_MPH = 30
# A leaf fades in on the front of the canopy and trembles there before it lets go.
LEAF_HANG_SECONDS = 0.9
LEAF_TREMBLE_RATE = 3.2
LEAF_REST_SECONDS = 3
LEAF_FADE_SECONDS = 4
# Pendulum fall: the leaf dips through the middle of each swing and rises this many pixels toward its ends.
LEAF_SWING_RISE = 2.0
# Swings build up after the leaf lets go and die away over the end of its fall, so it settles onto the grass.
LEAF_SWING_EASE_IN = 1.2
LEAF_SETTLE_FROM = 0.72
LEAF_LOOP_CHANCE = 0.55
# On landing the tip bounces up twice before the leaf lies flat: (start, end) seconds after touchdown.
LEAF_PLOP = ((0, 0.14), (0.3, 0.4))
# Leaves start to fall once the maple has turned this far along MAPLE_TURN (late September).
LEAF_DROP_TURN = 0.3
# Leaf centers on the rim of the canopy, so a trembling leaf shows before it falls.
TREE_LEAF_SPOTS = ((103, 17), (107, 20), (104, 12), (110, 10), (113, 20), (116, 19), (119, 15))
# 3x3 sprites around the leaf's center with the tip up and up-right; quarter turns give the other six headings.
# F is the lit half and D the shaded half. Slim and stemless: a round body with a stem reads as a drumstick, and
# a symmetric diamond for the straight headings reads as a plus-sign sparkle.
LEAF_SPRITE_UP = (".F.", ".FD", ".D.")
LEAF_SPRITE_UP_RIGHT = ("..F", ".FD", "FD.")
# Daylight colors before the frame grade, which deepens them a lot: (lit, alternate lit) for each hue; a leaf
# picks a shade between the two. Yellow and orange come up most, as on the tree, with some green and a little red.
AUTUMN_LEAF_HUES = (
    ((216, 192, 100), (222, 176, 92)),
    ((214, 146, 84), (220, 162, 86)),
    ((146, 168, 88), (178, 180, 92)),
    ((184, 104, 80), (200, 122, 82)),
)
AUTUMN_LEAF_WEIGHTS = (3, 3, 2, 1.5)
AUTUMN_LEAF_SHADE = (92, 52, 40)
SPRING_PETAL_COLORS = ((239, 186, 182), (215, 146, 166))
# Petals stay small: one or two pixels that tumble as they fall.
PETAL_SHAPES = (((0, 0), (1, 0)), ((0, 0),), ((0, 0), (1, 1)), ((0, 0),), ((0, 0), (0, 1)), ((0, 0),), ((0, 0), (-1, 1)), ((0, 0),))


def leaf_sprites() -> tuple[tuple[tuple[int, int, str], ...], ...]:
    """Pixels (dx, dy, part) for the eight headings, clockwise from tip-up."""
    poses = []
    for heading in range(8):
        grid = LEAF_SPRITE_UP if heading % 2 == 0 else LEAF_SPRITE_UP_RIGHT
        size = len(grid)
        for _ in range(heading // 2):
            grid = tuple("".join(grid[size - 1 - x][y] for x in range(size)) for y in range(size))
        poses.append(tuple((x - size // 2, y - size // 2, part) for y, row in enumerate(grid) for x, part in enumerate(row) if part != "."))
    return tuple(poses)


LEAF_SPRITES = leaf_sprites()


def smoothstep(edge0: float, edge1: float, value: float) -> float:
    t = max(0.0, min(1.0, (value - edge0) / (edge1 - edge0)))
    return t * t * (3 - 2 * t)


# The canopy rustles lobe by lobe in the gusting wind (`canopy_wind`), and each wind speed has its own character, set
# by these (mph, value) keyframes. Light air stirs a lobe now and then; a breeze swings each lobe about a pixel; a fresh
# wind swings them further and faster and starts to hold them downwind; from about 30 mph the whole crown bends over
# while the lobes thrash and flutter.
# How far an outer lobe swings, in pixels.
RUSTLE_SWING = ((0, 0), (3, 0.75), (8, 1.0), (14, 1.45), (22, 1.9), (30, 2.3), (45, 2.7))
# The share of that swing held downwind instead of swinging back.
RUSTLE_HOLD = ((16, 0), (24, 0.3), (32, 0.5), (45, 0.65))
# How far the whole crown, the core included, bends downwind, in pixels.
RUSTLE_BEND = ((20, 0), (28, 0.6), (36, 1.0), (50, 1.4))
# Quick flicks of each lobe on top of its swing, in pixels, at RUSTLE_FLUTTER_HZ.
RUSTLE_FLUTTER = ((20, 0), (30, 0.6), (45, 1.0))
RUSTLE_FLUTTER_HZ = 3.2
# How far the top lobes dip, in pixels.
RUSTLE_DIP = ((0, 0), (10, 0.6), (30, 1.0), (45, 1.4))
# How strongly pushed leaves twist (half show pale undersides, half turn edge-on into shadow), and how far through
# its swing a lobe must be pushed before they do: a strong wind twists leaves through most of every swing.
RUSTLE_TWIST = ((0, 0), (4, 0.08), (12, 0.3), (20, 0.4), (30, 0.55), (45, 0.7))
RUSTLE_TWIST_ONSET = ((12, 0.55), (30, 0.3), (45, 0.15))
# Paces read at the steady wind, never the gusting one, so a gust cannot jump a phase: the lobes' swing (a multiple of
# their base rhythm) and how fast twisting leaves change, in rad/s.
RUSTLE_PACE = ((0, 0.7), (12, 1.0), (25, 1.5), (35, 2.1), (50, 2.6))
RUSTLE_TWIST_RATE = ((0, 1.0), (12, 1.3), (30, 3.5), (45, 5.0))
# Gusts swing the wind between RUSTLE_LULL and RUSTLE_GUST times its reading.
RUSTLE_LULL, RUSTLE_GUST = 0.4, 1.1
RUSTLE_DIPPING_LOBES = (1, 2, 9)
TREE_TWIST_SHADOW = 0.45
TREE_TWIST_SOFTNESS = 0.3
LEAF_UNDERSIDE = (214, 222, 190)
# The core's old place shows this much darker in the gap a leaning lobe leaves.
TREE_CORE_SHADE = 0.72


@dataclass(frozen=True)
class CanopyWind:
    # The gusting wind, mph.
    gusting: float
    # Whole-pixel (dx, dy) of each foliage clump.
    offsets: tuple[tuple[int, int], ...]
    # How hard each clump is pushed, 0-1; it sets how many of its leaves twist.
    push: tuple[float, ...]


def canopy_wind(elapsed: float, wind: float) -> CanopyWind:
    """How the wind moves each foliage clump. Lobes swing right and dip down, never up, so none climbs into the
    temperature label's rows; the core (clump 0) only moves when the whole crown bends."""
    swell = 0.8 * math.sin(elapsed * 0.37) * math.sin(elapsed * 0.13 + 1) + 0.2 * math.sin(elapsed * 1.7 + 0.5)
    gusting = wind * (RUSTLE_LULL + (RUSTLE_GUST - RUSTLE_LULL) * (0.5 + 0.5 * swell))
    pace = keyframes(RUSTLE_PACE, wind)
    swing, hold, bend = keyframes(RUSTLE_SWING, gusting), keyframes(RUSTLE_HOLD, gusting), keyframes(RUSTLE_BEND, gusting)
    flutter, dip = keyframes(RUSTLE_FLUTTER, gusting), keyframes(RUSTLE_DIP, gusting)
    offsets, push = [(round(bend), 0)], [hold]
    for clump in range(1, len(TREE_CLUMPS)):
        rhythm = elapsed * (0.9 + 0.11 * clump) * pace + clump * 2.1
        lean = hold + (1 - hold) * (0.5 + 0.5 * math.sin(rhythm))
        flick = flutter * math.sin(elapsed * math.tau * RUSTLE_FLUTTER_HZ * (0.8 + 0.05 * clump) + clump * 1.3)
        drop = round(dip * (0.5 + 0.5 * math.sin(rhythm * 1.7))) if clump in RUSTLE_DIPPING_LOBES else 0
        offsets.append((max(0, round(swing * lean + bend + flick)), drop))
        push.append(lean)
    return CanopyWind(gusting, tuple(offsets), tuple(push))


def lobe_offsets(elapsed: float, wind: float) -> tuple[tuple[int, int], ...]:
    return canopy_wind(elapsed, wind).offsets


def rustle_canopy(leaves: Image.Image, elapsed: float, wind: float, light: float) -> Image.Image:
    """The leaf layer with each lobe moved by `canopy_wind` and its leaves twisting; `light` (daylight) scales the
    twist, so leaves never flash pale in the dark."""
    if wind <= 0:
        return leaves
    moving = canopy_wind(elapsed, wind)
    layer = np.asarray(leaves)
    present = layer[MAPLE_YS, MAPLE_XS, 3] > 0
    original = layer[MAPLE_YS, MAPLE_XS, :3].astype(float)
    onset = keyframes(RUSTLE_TWIST_ONSET, moving.gusting)
    twist = np.clip((np.array(moving.push)[MAPLE_CLUMPS] - onset) / (0.95 - onset), 0, 1) * keyframes(RUSTLE_TWIST, moving.gusting) * light
    turn = np.sin(MAPLE_TWIST_PHASE + elapsed * keyframes(RUSTLE_TWIST_RATE, wind))
    colors = original * (1 - TREE_TWIST_SHADOW * twist * np.clip(-turn / TREE_TWIST_SOFTNESS, 0, 1))[:, None]
    colors += (np.array(LEAF_UNDERSIDE, float) - colors) * (twist * np.clip(turn / TREE_TWIST_SOFTNESS, 0, 1))[:, None]
    colors = np.rint(colors).astype(np.uint8)
    out = np.zeros_like(layer)
    core = present & MAPLE_CORE
    out[MAPLE_YS[core], MAPLE_XS[core], :3] = np.rint(original[core] * TREE_CORE_SHADE).astype(np.uint8)
    out[MAPLE_YS[core], MAPLE_XS[core], 3] = 255
    # Back to front, one clump at a time, so front lobes cover the ones behind them.
    for clump, (dx, dy) in enumerate(moving.offsets):
        moved = present & (MAPLE_CLUMPS == clump) & (MAPLE_XS + dx < WIDTH) & (MAPLE_YS + dy < HEIGHT)
        out[MAPLE_YS[moved] + dy, MAPLE_XS[moved] + dx, :3] = colors[moved]
        out[MAPLE_YS[moved] + dy, MAPLE_XS[moved] + dx, 3] = 255
    return Image.fromarray(out, "RGBA")


@dataclass(frozen=True)
class LeafDrift:
    # When the leaf lets go; it appears on the canopy LEAF_HANG_SECONDS earlier.
    release: float
    origin: tuple[int, int]
    flight_seconds: float
    ground_y: int
    phase: float
    hue: int
    tint: float
    swing: float
    swing_period: float
    # +1 when the first swing heads right.
    first_swing: int
    # Flight time at which a loop-the-loop starts, and its radius; 0 for none.
    loop_at: float
    loop_radius: float


def leaf_loop(rng: random.Random, origin: tuple[int, int], flight: float, ground_y: int, period: float, first_swing: int) -> tuple[float, float]:
    """A loop-the-loop starts mid-swing while the leaf glides left with the breeze, and rises over the top."""
    radius = rng.uniform(2.6, 3.8)
    first = 0.5 if first_swing > 0 else 1.0
    starts = []
    for cycle in range(12):
        start = (first + cycle) * period
        y = origin[1] + (ground_y - origin[1]) * start / flight
        if LEAF_SWING_EASE_IN <= start and start + 0.5 <= flight * LEAF_SETTLE_FROM and y - 2 * radius - 2 >= TREE_FOLIAGE_TOP:
            starts.append(start)
    if not starts or rng.random() > LEAF_LOOP_CHANCE:
        return 0.0, 0.0
    return rng.choice(starts), radius


@lru_cache(maxsize=16)
def leaf_gust(slot: int, seed: int, spring: bool) -> tuple[LeafDrift, ...]:
    """Fixed release order: wind adds leaves to a gust without reshuffling its paths."""
    rng = random.Random(seed * 7919 + slot * 104729 + 43)
    if rng.random() > LEAF_GUST_CHANCE:
        return ()
    start = slot * LEAF_SLOT_SECONDS + rng.uniform(4, 10)
    leaves = []
    for index in range(LEAF_GUST_SIZE):
        if spring:
            dx, dy = rng.choice(TREE_BLOSSOMS)
            origin = (TREE_X + dx, TREE_CANOPY_Y + dy)
        else:
            origin = rng.choice(TREE_LEAF_SPOTS)
        flight = rng.uniform(10, 13)
        ground_y = rng.randrange(29, 31)
        period = rng.uniform(2.6, 3.4)
        first_swing = rng.choice((-1, 1))
        # Neighbors in a gust never share a hue.
        hues = [hue for hue in range(len(AUTUMN_LEAF_HUES)) if not leaves or hue != leaves[-1].hue]
        hue = rng.choices(hues, [AUTUMN_LEAF_WEIGHTS[hue] for hue in hues])[0]
        loop_at, loop_radius = leaf_loop(rng, origin, flight, ground_y, period, first_swing)
        leaves.append(LeafDrift(
            release=start + index * rng.uniform(0.9, 1.4),
            origin=origin,
            flight_seconds=flight,
            ground_y=ground_y,
            phase=rng.uniform(0, math.tau),
            hue=hue,
            tint=rng.random(),
            swing=rng.uniform(3.5, 5.5),
            swing_period=period,
            first_swing=first_swing,
            loop_at=loop_at,
            loop_radius=loop_radius,
        ))
    return tuple(leaves)


def leaf_loop_seconds(leaf: LeafDrift, travel: float) -> float:
    """The loop keeps the speed the leaf enters it with, swing and breeze together, so it sweeps in and out without a jolt."""
    if not leaf.loop_radius:
        return 0.0
    speed = leaf.swing * math.tau / leaf.swing_period + travel / leaf.flight_seconds
    return math.tau * leaf.loop_radius / speed


def leaf_position(leaf: LeafDrift, travel: float, start_x: float, age: float) -> tuple[float, float]:
    """Where a leaf is `age` seconds after it lets go: the breeze carries it left while it swings like a pendulum."""
    loop_seconds = leaf_loop_seconds(leaf, travel)
    age = max(0.0, min(age, leaf.flight_seconds + loop_seconds))
    flight, loop_x, loop_y = age, 0.0, 0.0
    into = age - leaf.loop_at
    if loop_seconds and into > 0:
        # The fall pauses for the loop and picks up where it left off, so the loop stays round in any wind.
        flight = age - min(into, loop_seconds)
        if into < loop_seconds:
            turn = math.tau * into / loop_seconds
            loop_x, loop_y = -leaf.loop_radius * math.sin(turn), -leaf.loop_radius * (1 - math.cos(turn))
    progress = flight / leaf.flight_seconds
    omega = math.tau / leaf.swing_period
    envelope = smoothstep(0, LEAF_SWING_EASE_IN, flight) * (1 - smoothstep(LEAF_SETTLE_FROM, 1, progress))
    x = start_x - travel * progress + leaf.first_swing * leaf.swing * envelope * math.sin(omega * flight) + loop_x
    y = leaf.origin[1] + (leaf.ground_y - leaf.origin[1]) * progress - LEAF_SWING_RISE * envelope * (1 - math.cos(2 * omega * flight)) / 2 + loop_y
    return x, y


def leaf_heading(dx: float, dy: float) -> int:
    """The nearest of the eight sprite headings, clockwise from up, for a direction of travel."""
    return round(math.atan2(dx, -dy) / (math.pi / 4)) % 8


def leaves_allowed(environment: "OutsideEnvironment") -> bool:
    """Dry leaves fall while the maple sheds its turned leaves and blossom petals in spring, in a known wind; the tree
    holds its leaves on Halloween."""
    weather = environment.weather
    if weather.code is None or weather.wind is None or HALLOWEEN in holiday_features(environment):
        return False
    if environment.season != "spring":
        foliage = foliage_state(environment)
        if foliage.turn < LEAF_DROP_TURN or foliage.cover == 0:
            return False
    rain, snow = precipitation(environment)
    return rain == 0 and snow == 0


def leaf_particles(environment: "OutsideEnvironment", elapsed: float, seed: int) -> list[tuple[int, int, int, LeafDrift, float]]:
    """(x, y, heading, leaf, opacity) for each falling leaf or petal."""
    if not leaves_allowed(environment):
        return []
    wind = min(30, environment.weather.wind)
    count = 2 + (wind >= LEAF_BREEZE_MPH) + (wind >= LEAF_GUST_MPH) + 2 * (wind >= LEAF_GALE_MPH)
    spring = environment.season == "spring"
    if not spring:
        # Fewer leaves are left to fall from a thinning tree.
        count = min(count, 1 + math.ceil(foliage_state(environment).cover * (LEAF_GUST_SIZE - 1)))
    particles = []
    for leaf in leaf_gust(math.floor(elapsed / LEAF_SLOT_SECONDS), seed, spring)[:count]:
        age = elapsed - leaf.release
        if age < -LEAF_HANG_SECONDS:
            continue
        opacity = min(1.0, (age + LEAF_HANG_SECONDS) / 0.3)
        lobe = clump_at(*leaf.origin)
        if age < 0:
            # Hanging tip down, it trembles on its leaning lobe.
            tremble = 1 if math.sin(age * math.tau * LEAF_TREMBLE_RATE + leaf.phase) > 0 else -1
            particles.append((leaf.origin[0] + lobe_offsets(elapsed, wind)[lobe][0], leaf.origin[1], 4 + tremble, leaf, opacity))
            continue
        # The breeze carries leaves left into the meadow; only strong gusts reach the yard.
        travel = min(leaf.origin[0] - 3, 3 + wind * 4)
        start_x = leaf.origin[0] + lobe_offsets(leaf.release, wind)[lobe][0]
        airborne = leaf.flight_seconds + leaf_loop_seconds(leaf, travel)
        end = airborne + LEAF_REST_SECONDS + LEAF_FADE_SECONDS
        if age >= end:
            continue
        opacity = min(opacity, (end - age) / LEAF_FADE_SECONDS)
        x, y = leaf_position(leaf, travel, start_x, age)
        if age < airborne:
            ahead, behind = leaf_position(leaf, travel, start_x, age + 0.05), leaf_position(leaf, travel, start_x, age - 0.05)
            heading = leaf_heading(ahead[0] - behind[0], ahead[1] - behind[1])
        else:
            # It lands flat, tip toward where it was headed, and the tip bounces up twice.
            last = leaf_position(leaf, travel, start_x, airborne - 0.1)
            flat = 6 if last[0] >= x else 2
            since = age - airborne
            heading = (flat + (1 if flat == 6 else -1)) % 8 if any(a <= since < b for a, b in LEAF_PLOP) else flat
        particles.append((round(x), round(y), heading, leaf, opacity))
    return particles


def draw_leaves(image: Image.Image, palette: Palette, environment: "OutsideEnvironment", elapsed: float, seed: int):
    particles = leaf_particles(environment, elapsed, seed)
    if not particles:
        return
    illumination = min(1.0, max(palette.leaf_light) / max(DAY.leaf_light))

    def lit(color: Color) -> Color:
        return (round(color[0] * illumination), round(color[1] * illumination), round(color[2] * illumination))

    d = ImageDraw.Draw(image)
    for x, y, heading, leaf, opacity in particles:
        if environment.season == "spring":
            color = lit(mix(*SPRING_PETAL_COLORS, leaf.tint))
            age = elapsed - leaf.release
            pixels = ((dx, dy, color) for dx, dy in PETAL_SHAPES[int(age * 2.5 + leaf.phase) % len(PETAL_SHAPES)])
        else:
            face = mix(*AUTUMN_LEAF_HUES[leaf.hue], leaf.tint)
            colors = {"F": lit(face), "D": lit(mix(face, AUTUMN_LEAF_SHADE, 0.3))}
            pixels = ((dx, dy, colors[part]) for dx, dy, part in LEAF_SPRITES[heading])
        for dx, dy, color in pixels:
            px, py = x + dx, y + dy
            if 0 <= px < WIDTH and TREE_FOLIAGE_TOP <= py < HEIGHT:
                d.point((px, py), fill=mix(image.getpixel((px, py)), color, opacity))


def lamp_level(environment: "OutsideEnvironment") -> float:
    """The yard lamp comes on at LAMP_ALTITUDE, warming up over 40 s, and switches off at local midnight.
    Only a lights-on crossing since local noon counts, so one after midnight (high-latitude summer) leaves it off."""
    since, left = environment.since_lights_on, environment.until_midnight
    if since is None or left is None or not 0 <= since < 12 * 3600 - left:
        return 0.0
    return min(1.0, since / LAMP_WARMUP_SECONDS, left / 20)


def lamp_light_mask() -> np.ndarray:
    """A faint downward cone from the lamp's lens, a pool of light on the ground, and a small halo."""
    lens_x, lens_y = LAMP_LENS
    rows, columns = np.arange(HEIGHT)[:, None], np.arange(WIDTH)[None, :]
    depth = (rows - lens_y) / (LAMP_GROUND_Y - lens_y)
    across = np.clip(1 - np.abs(columns - lens_x) / (0.6 + depth * 4.4), 0, 1)
    cone = np.where((depth > 0) & (depth <= 1.15), across**0.7 * (0.3 - 0.16 * np.clip(depth, 0, 1)), 0)
    reach = ((columns - lens_x) / 6.5) ** 2 + ((rows - (LAMP_GROUND_Y + 0.5)) / 1.8) ** 2
    pool = np.clip(1 - reach, 0, 1) * 0.38
    halo = np.clip(1 - np.hypot(columns - lens_x, (rows - lens_y) * 1.3) / 2.6, 0, 1) * 0.55
    return np.maximum(np.maximum(cone, pool), halo).astype(np.float32)


LAMP_MASK = lamp_light_mask()


def draw_lamp_light(image: Image.Image, level: float) -> Image.Image:
    pixels = np.asarray(image, dtype=np.float32)
    pixels = pixels + (np.array(LAMP_LIGHT, dtype=np.float32) - pixels) * (LAMP_MASK * level)[..., None]
    lit = Image.fromarray(np.round(pixels).astype(np.uint8), "RGB")
    lit.putpixel(LAMP_LENS, mix(image.getpixel(LAMP_LENS), LAMP_GLOW, level))
    return lit


RAIN_SPEED = 52
RAIN_COLOR = (206, 221, 234)
RAIN_GAP = 12


def draw_rain(image: Image.Image, rate: float, wind: float, elapsed: float):
    """Fast, wind-slanted streaks that end in a brief splash on the ground."""
    d = ImageDraw.Draw(image)
    slant = min(wind, 30) / 60
    count = min(60, round(8 + rate * 8))
    strength = min(1, 0.75 + rate * 0.06)
    for x0, y0, pace, phase in PARTICLES[:count]:
        # Faster drops leave longer motion streaks.
        length = 3 if pace < 1.2 else 4
        speed = RAIN_SPEED * (0.6 + 0.4 * pace)
        landing = 26 + phase % 6
        period = landing + length + RAIN_GAP + phase % 9
        travel, cycle = math.fmod(y0 / 35 * period + elapsed * speed, period), math.floor((y0 / 35 * period + elapsed * speed) / period)
        head = travel - length
        x = x0 + cycle * 53 + slant * head
        if head <= landing:
            for k in range(length):
                py = round(head) - k
                if 0 <= py < HEIGHT:
                    px = round(x - slant * k) % WIDTH
                    d.point((px, py), fill=mix(image.getpixel((px, py)), RAIN_COLOR, (0.8 - k * 0.18 + (phase % 5) * 0.02) * strength))
        elif head - landing < 3:
            px = round(x - slant * (head - landing))
            for dx, dy, amount in ((-1, 0, 0.4), (1, 0, 0.4), (0, -1, 0.25)):
                sx, sy = (px + dx) % WIDTH, landing + dy
                d.point((sx, sy), fill=mix(image.getpixel((sx, sy)), RAIN_COLOR, amount * strength))


LIGHTNING_SLOT_SECONDS = 4.0
LIGHTNING_LEADER_SECONDS = 0.1
LIGHTNING_CRAWL_SECONDS = 0.14
# Each stroke holds full brightness long enough to land on at least one ~20 fps frame, then decays.
LIGHTNING_HOLD_SECONDS = 0.06
LIGHTNING_DECAY_SECONDS = 0.08
LIGHTNING_AFTERGLOW_SECONDS = 0.6
LIGHTNING_FLASH = (226, 222, 255)
LIGHTNING_GLOW = (160, 140, 255)
LIGHTNING_BRANCH = (235, 230, 255)
LIGHTNING_CORE = (255, 255, 255)
# Relative storm activity per thunderstorm code; lightning frequency scales with it.
THUNDERSTORM_ACTIVITY = {200: 0.7, 201: 1.0, 202: 1.4, 210: 0.5, 211: 1.0, 212: 1.6, 221: 1.1, 230: 0.6, 231: 0.9, 232: 1.2}
# How strongly each lightning kind lights the whole sky versus the region around the bolt, and that region's width.
LIGHTNING_LIGHT = {"ground": (0.5, 0.45, 26), "cloud": (0.22, 0.6, 18), "sheet": (0.12, 0.35, 34)}
SURFACE = tuple(next(y for y in range(HEIGHT) if LAND.getpixel((x, y))) for x in range(WIDTH))
SCENERY = (np.asarray(LAND) > 0) | (np.asarray(LEAFY_TREE) > 0) | (np.asarray(BARE_TREE) > 0)
# Scenery catches less of the flash than open sky.
FLASH_RECEIVE = np.where(SCENERY, 0.38, 1.0)
FLASH_COLUMNS = np.arange(WIDTH)
FLASH_FALLOFF = np.linspace(1, 0.65, HEIGHT)


@dataclass(frozen=True)
class LightningEvent:
    kind: str
    start: float
    strokes: tuple[tuple[float, float], ...]
    center: int
    channel: tuple[tuple[int, int], ...]
    branches: tuple[tuple[int, int], ...]
    strike: tuple[int, int] | None

    @property
    def end(self) -> float:
        return self.strokes[-1][0] + LIGHTNING_AFTERGLOW_SECONDS

    def intensity(self, age: float) -> float:
        level = 0.0
        for offset, strength in self.strokes:
            since = age - offset
            if since >= 0:
                level = max(level, strength if since < LIGHTNING_HOLD_SECONDS else strength * math.exp(-(since - LIGHTNING_HOLD_SECONDS) / LIGHTNING_DECAY_SECONDS))
        return level


def trace(points: list[tuple[int, int]]) -> list[tuple[int, int]]:
    pixels: list[tuple[int, int]] = []
    for (x0, y0), (x1, y1) in pairwise(points):
        steps = max(abs(x1 - x0), abs(y1 - y0), 1)
        for step in range(steps + 1):
            pixel = (round(x0 + (x1 - x0) * step / steps), round(y0 + (y1 - y0) * step / steps))
            if 0 <= pixel[0] < WIDTH and 0 <= pixel[1] < HEIGHT and (not pixels or pixels[-1] != pixel):
                pixels.append(pixel)
    return pixels


def ground_bolt(rng: random.Random):
    target = rng.randint(6, 100)
    x, y = max(4, min(100, target + rng.randint(-18, 18))), rng.randint(1, 4)
    points = [(x, y)]
    if rng.random() < 0.5:
        # Sometimes the channel crawls along the cloud base before it drops.
        side = rng.choice((-1, 1))
        for _ in range(rng.randint(2, 4)):
            x, y = max(4, min(100, x + side * rng.randint(3, 6))), max(0, min(6, y + rng.choice((-1, 0, 1))))
            points.append((x, y))
    while True:
        previous_x, previous_y = x, y
        y += rng.randint(2, 4)
        # Wander, drifting toward the strike target, until the bolt meets the land surface.
        x = max(2, min(102, round(x + max(-2, min(2, (target - x) / 4)) + rng.choice((-3, -2, -1, 0, 1, 2, 3)))))
        if y >= SURFACE[x] - 1:
            if SURFACE[x] - 1 < previous_y:
                x = previous_x
            points.append((x, SURFACE[x] - 1))
            break
        points.append((x, y))
    channel = trace(points)
    branches = []
    for _ in range(rng.randint(2, 4)):
        bx, by = channel[rng.randrange(max(1, len(channel) * 3 // 4))]
        side = rng.choice((-1, 1))
        fork = [(bx, by)]
        for _ in range(rng.randint(2, 5)):
            bx, by = bx + side * rng.randint(1, 3), by + rng.randint(1, 3)
            if by >= SURFACE[max(0, min(WIDTH - 1, bx))] - 1:
                break
            fork.append((bx, by))
        branches.extend(trace(fork)[1:])
    return x, tuple(channel), tuple(dict.fromkeys(branches)), (x, SURFACE[x])


def cloud_bolt(rng: random.Random):
    direction = rng.choice((-1, 1))
    x = rng.randint(10, 60) if direction > 0 else rng.randint(68, 118)
    y = rng.randint(3, 9)
    end = x + direction * rng.randint(24, 56)
    points = [(x, y)]
    while (x - end) * direction < 0:
        x += direction * rng.randint(3, 6)
        y = max(1, min(12, y + rng.choice((-2, -1, 0, 0, 1, 2))))
        points.append((x, y))
    channel = trace(points)
    branches = []
    for _ in range(rng.randint(2, 4)):
        bx, by = channel[rng.randrange(len(channel))]
        fork = [(bx, by)]
        for _ in range(rng.randint(1, 3)):
            bx, by = bx + rng.choice((-2, -1, 1, 2)), max(0, min(14, by + rng.choice((-2, 1, 2, 2))))
            fork.append((bx, by))
        branches.extend(trace(fork)[1:])
    xs = [px for px, _ in channel]
    return (min(xs) + max(xs)) // 2, tuple(channel), tuple(dict.fromkeys(branches)), None


@lru_cache(maxsize=32)
def lightning_event(slot: int, seed: int, activity: float) -> LightningEvent | None:
    rng = random.Random(seed * 7919 + slot * 104729 + 17)
    if rng.random() >= min(0.85, 0.42 * activity):
        return None
    start = slot * LIGHTNING_SLOT_SECONDS + rng.uniform(0.2, LIGHTNING_SLOT_SECONDS - 0.2)
    roll = rng.random()
    kind = "ground" if roll < 0.45 else "cloud" if roll < 0.85 else "sheet"
    if kind == "ground":
        center, channel, branches, strike = ground_bolt(rng)
        strokes, offset = [(0.0, 1.0)], 0.0
        for _ in range(rng.choice((1, 2, 2, 3))):
            offset += rng.uniform(0.06, 0.16)
            strokes.append((offset, rng.uniform(0.45, 0.95)))
    elif kind == "cloud":
        center, channel, branches, strike = cloud_bolt(rng)
        strokes, offset = [(0.0, 0.9)], 0.0
        for _ in range(rng.randint(2, 4)):
            offset += rng.uniform(0.04, 0.12)
            strokes.append((offset, rng.uniform(0.35, 0.85)))
    else:
        center, channel, branches, strike = rng.randint(10, 118), (), (), None
        strokes, offset = [(0.0, rng.uniform(0.3, 0.5))], 0.0
        for _ in range(rng.randint(1, 3)):
            offset += rng.uniform(0.05, 0.14)
            strokes.append((offset, rng.uniform(0.2, 0.45)))
    return LightningEvent(kind, start, tuple(strokes), center, channel, branches, strike)


def lightning_at(environment: "OutsideEnvironment", elapsed: float, seed: int) -> tuple[LightningEvent, float] | None:
    """Return the lightning event visible at `elapsed` and its age, or None outside thunderstorms."""
    code = environment.weather.code
    if code is None or not 200 <= code < 300:
        return None
    activity = THUNDERSTORM_ACTIVITY.get(code, 1.0)
    slot = math.floor(elapsed / LIGHTNING_SLOT_SECONDS)
    for candidate in (slot, slot - 1):
        event = lightning_event(candidate, seed, activity)
        if event is not None:
            age = elapsed - event.start
            if (-LIGHTNING_LEADER_SECONDS if event.kind == "ground" else 0) <= age <= event.end:
                return event, age
    return None


def lightning_light(event: LightningEvent, intensity: float, column: float) -> float:
    base, local, spread = LIGHTNING_LIGHT[event.kind]
    return intensity * (base + local * math.exp(-0.5 * ((column - event.center) / spread) ** 2))


def flash_scene(image: Image.Image, event: LightningEvent, intensity: float, clouds: np.ndarray) -> Image.Image:
    base, local, spread = LIGHTNING_LIGHT[event.kind]
    across = base + local * np.exp(-0.5 * ((FLASH_COLUMNS - event.center) / spread) ** 2)
    # Clouds are already lit from within, so the general flash only half-lights them to keep their shape.
    receive = np.where(clouds, FLASH_RECEIVE * 0.5, FLASH_RECEIVE)
    light = np.clip(intensity * across[None, :] * FLASH_FALLOFF[:, None] * receive, 0, 0.92)[..., None]
    pixels = np.asarray(image, dtype=np.float32)
    return Image.fromarray(np.round(pixels + (np.array(LIGHTNING_FLASH, dtype=np.float32) - pixels) * light).astype(np.uint8), "RGB")


def draw_lightning(image: Image.Image, event: LightningEvent, age: float):
    d = ImageDraw.Draw(image)

    def light(pixels, color, amount):
        for x, y in pixels:
            if not SCENERY[y, x]:
                d.point((x, y), fill=mix(image.getpixel((x, y)), color, amount))

    if age < 0:
        # The faint stepped leader feels its way down before the return stroke.
        reveal = (age + LIGHTNING_LEADER_SECONDS) / LIGHTNING_LEADER_SECONDS
        light(event.channel[: max(1, round(len(event.channel) * reveal))], LIGHTNING_GLOW, 0.5)
        return
    intensity = event.intensity(age)
    channel = event.channel
    if event.kind == "cloud":
        channel = channel[: max(1, round(len(channel) * min(1, age / LIGHTNING_CRAWL_SECONDS)))]
    if intensity >= 0.22:
        on_channel = set(channel)
        halo = {(x + dx, y + dy) for x, y in channel for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1))}
        light([(x, y) for x, y in halo - on_channel if 0 <= x < WIDTH and 0 <= y < HEIGHT], LIGHTNING_GLOW, min(1, intensity * 0.75))
        light(channel, LIGHTNING_CORE, min(1, intensity * 1.6))
        if len(channel) == len(event.channel):
            light(event.branches, LIGHTNING_BRANCH, min(1, intensity * 1.1) * 0.85)
        if event.strike is not None:
            sx, sy = event.strike
            for dx, dy, amount in ((0, 0, 0.95), (-1, 0, 0.7), (1, 0, 0.7), (0, 1, 0.55), (-2, 0, 0.35), (2, 0, 0.35)):
                x, y = sx + dx, sy + dy
                if 0 <= x < WIDTH and 0 <= y < HEIGHT:
                    d.point((x, y), fill=mix(image.getpixel((x, y)), (255, 246, 228), amount * min(1, intensity * 1.3)))
    elif intensity > 0.03:
        # The channel lingers as a fading violet afterimage between strokes.
        light(channel, LIGHTNING_GLOW, min(1, intensity * 2.2))


def holiday_span_matches(day: date, span: tuple[int, ...]) -> bool:
    month, first, last, *weekday = span
    return day.month == month and first <= day.day <= last and (not weekday or day.weekday() == weekday[0])


def holiday_span_start(span: tuple[int, ...], year: int) -> date:
    """The first day of `year` that a HOLIDAYS span covers."""
    month, first, last, *_ = span
    return next(day for day in (date(year, month, number) for number in range(first, last + 1)) if holiday_span_matches(day, span))


def holiday_features(environment: "OutsideEnvironment") -> frozenset[str]:
    """Holiday easter eggs for the displayed local date, plus an overnight holiday's until the next sunrise."""
    day = environment.local_date
    if day is None:
        return frozenset()
    days = [day]
    yesterday = day - timedelta(days=1)
    if environment.before_sunrise and (yesterday.month, yesterday.day) in HOLIDAY_NIGHTS:
        days.append(yesterday)
    return frozenset(feature for feature, (_, spans) in HOLIDAYS.items() if any(holiday_span_matches(moment, span) for moment in days for span in spans))


def holiday_darkness(environment: "OutsideEnvironment") -> float:
    """0 in daylight to 1 once dusk deepens; emitted holiday light glows into its surroundings only after dark."""
    altitude = environment.sun_altitude
    return max(0, min(1, -(altitude + 2) / 8)) if altitude is not None else 0


# Christmas lights stay up from December 1 through the day after Christmas.
CHRISTMAS_LAST_DAY = 26
# US Thanksgiving, the fourth Thursday of November, always falls on November 22-28 (weekday 3 is Thursday).
THANKSGIVING_SPAN = (11, 22, 28, 3)
# The anniversary of the eruption of Vesuvius in AD 79, the date Pliny the Younger's letters give.
VESUVIUS = "vesuvius"
ST_PATRICKS = "st_patricks"
# Holiday easter eggs, active all day on the displayed local date: feature -> (label, (month, first day, last day[, weekday])
# spans). A span with a weekday covers only that weekday within its days. The Outside lab builds its holiday shortcuts
# from this table.
HOLIDAYS = {
    "christmas_lights": ("Christmas lights", ((12, 1, CHRISTMAS_LAST_DAY),)),
    "santa": ("Santa", ((12, 24, 24),)),
    "fireworks": ("Fireworks", ((12, 31, 31), (1, 1, 1), (7, 4, 4))),
    "flag": ("Flag", ((7, 4, 4),)),
    "cannon": ("Cannon", ((7, 4, 4),)),
    "fountains": ("Fountains", ((7, 4, 4),)),
    "hotdog": ("Hotdog mascot", ((7, 4, 4),)),
    "fife_drum": ("Fife and drum", ((7, 4, 4),)),
    "jet": ("Fighter jets", ((7, 4, 4),)),
    "pumpkins": ("Pumpkins", ((10, 1, 31),)),
    "skeleton": ("Skeleton", ((10, 1, 31),)),
    "witch": ("Witch", ((10, 1, 31),)),
    "halloween": ("Halloween", ((10, 31, 31),)),
    "thanksgiving": ("Thanksgiving", (THANKSGIVING_SPAN,)),
    VESUVIUS: ("Vesuvius eruption", ((8, 24, 24),)),
    ST_PATRICKS: ("St. Patrick's Day", ((3, 17, 17),)),
}
# (month, day) of holidays whose whole scene stays up through the following night, until sunrise the next morning.
HOLIDAY_NIGHTS = frozenset({(7, 4)})
CHRISTMAS_COLORS = ((255, 28, 28), (24, 255, 64), (40, 96, 255), (255, 172, 16), (255, 52, 196))
TOPPER_GOLD = (255, 206, 60)
TOPPER_CORE = (255, 250, 214)
# Through the Christmas lights season, once the windows go dark at midnight, a candle burns in each one until sunrise.
# Each catches this many seconds after midnight (someone going from window to window), its flame growing over
# WINDOW_CANDLE_CATCH_SECONDS; candle_flicker drives them under these flame indices.
WINDOW_CANDLE_HOLIDAY = "christmas_lights"
WINDOW_CANDLE_LIGHTING = (4.0, 9.5)
WINDOW_CANDLE_CATCH_SECONDS = 1.5
WINDOW_CANDLE_FLAMES = (20, 21)
WINDOW_CANDLE_WAX = (236, 226, 204)
WINDOW_CANDLE_HOLDER = (176, 134, 60)
# Candlelight on the dark glass and frame; muted, because the frame grade clips CANDLE_GLOW there to flat red.
WINDOW_CANDLE_SPILL = (255, 200, 140)


def christmas_bulbs() -> tuple[tuple[int, int], ...]:
    """Bulbs strung along the hut's gable (passing behind the chimney) and wound around each conifer."""
    bulbs = [point for point in trace(list(HUT_ROOF))[::2] if not CHIMNEY_MASK.getpixel(point)]
    foliage = (INDEX["leaf"], INDEX["leaf_dark"])
    for cx, base, height in CONIFERS:
        top = base - height
        for y in range(top + 2, base):
            row = [x for x in range(cx - 3, cx + 4) if LAND.getpixel((x, y)) in foliage]
            # Garlands spiral down the tree: one bulb per row, swinging from side to side.
            if row and (y - top) % 2 == 0:
                bulbs.append((row[0] if (y - top) % 4 == 0 else row[-1], y))
    return tuple(dict.fromkeys(bulbs))


CHRISTMAS_BULBS = christmas_bulbs()
CHRISTMAS_BULB_ROWS = np.array([y for _, y in CHRISTMAS_BULBS])
CHRISTMAS_BULB_COLUMNS = np.array([x for x, _ in CHRISTMAS_BULBS])
CHRISTMAS_BULB_INDEX = np.arange(len(CHRISTMAS_BULBS))
CHRISTMAS_BULB_LIGHT = SRGB_TO_LINEAR_ARRAY[np.array([CHRISTMAS_COLORS[index % len(CHRISTMAS_COLORS)] for index in range(len(CHRISTMAS_BULBS))])]
# Each bulb's neighbors catch a little of its color after dark: (row, column, bulb index).
CHRISTMAS_HALO = np.array([(y + dy, x + dx, index) for index, (x, y) in enumerate(CHRISTMAS_BULBS) for dx, dy in ((-1, 0), (1, 0), (0, -1), (0, 1)) if (x + dx, y + dy) not in CHRISTMAS_BULBS and 0 <= x + dx < WIDTH and 0 <= y + dy < HEIGHT])
# A star sits just above each conifer's apex.
TREE_TOPPERS = tuple((cx, base - height - 2) for cx, base, height in CONIFERS)
# A sparse, lopsided handful of glass balls hangs from the bare maple's twigs: (left x, top row) of each 2x2 ball,
# just under a twig. The wood never sways, so neither do they.
TREE_ORNAMENTS = ((100, 13), (122, 12), (116, 15), (100, 21), (118, 20))
TREE_ORNAMENT_COLORS = ((236, 22, 34), (52, 98, 255), (255, 170, 20), (30, 206, 82), (238, 50, 170))
# After dark the unlit glass fades toward this dim, cool gray instead of glowing like the Christmas lights.
TREE_ORNAMENT_NIGHT = (34, 38, 56)
# Shading across each ball, lit from the upper left: (dx, dy, brightness).
TREE_ORNAMENT_SHADE = ((1, 0, 0.92), (0, 1, 0.78), (1, 1, 0.5))
# Each ball catches a brief glint once per cycle, at its own moment.
TREE_ORNAMENT_GLINT_SECONDS, TREE_ORNAMENT_GLINT_LENGTH = 7.0, 0.5


def linear_to_srgb_array(linear: np.ndarray) -> np.ndarray:
    linear = np.clip(linear, 0, 1)
    return np.round(np.where(linear <= 0.0031308, linear * 12.92, 1.055 * np.power(linear, 1 / 2.4) - 0.055) * 255).astype(np.uint8)


def draw_christmas_lights(image: Image.Image, environment: "OutsideEnvironment", elapsed: float) -> Image.Image:
    night = holiday_darkness(environment)
    twinkle = 0.5 + 0.5 * np.sin(elapsed * (1.1 + (CHRISTMAS_BULB_INDEX % 7) * 0.23) + CHRISTMAS_BULB_INDEX * 2.4)
    # Blend in linear light, converting only the pixels the lights touch.
    pixels = np.array(image)
    if night > 0:
        rows, columns, bulbs = CHRISTMAS_HALO.T
        halo = SRGB_TO_LINEAR_ARRAY[pixels[rows, columns]]
        halo += (CHRISTMAS_BULB_LIGHT[bulbs] - halo) * (0.28 * night * (0.72 + 0.28 * twinkle[bulbs]))[:, None]
        pixels[rows, columns] = linear_to_srgb_array(halo)
    bulb = SRGB_TO_LINEAR_ARRAY[pixels[CHRISTMAS_BULB_ROWS, CHRISTMAS_BULB_COLUMNS]]
    bulb += (CHRISTMAS_BULB_LIGHT - bulb) * 0.9
    pixels[CHRISTMAS_BULB_ROWS, CHRISTMAS_BULB_COLUMNS] = linear_to_srgb_array(bulb + (1 - bulb) * (0.12 * twinkle)[:, None])
    image = Image.fromarray(pixels, "RGB")
    d = ImageDraw.Draw(image)
    for index, (x, y) in enumerate(TREE_TOPPERS):
        shine = 0.5 + 0.5 * math.sin(elapsed * 2.1 + index * 1.9)
        if night > 0:
            for dx, dy in ((-2, 0), (2, 0), (0, -2), (-1, -1), (1, -1), (-1, 1), (1, 1)):
                point = (x + dx, y + dy)
                d.point(point, fill=mix(image.getpixel(point), TOPPER_GOLD, night * (0.16 + 0.1 * shine)))
        for dx, dy in ((-1, 0), (1, 0), (0, -1), (0, 1)):
            d.point((x + dx, y + dy), fill=mix(image.getpixel((x + dx, y + dy)), TOPPER_GOLD, 0.8 + 0.2 * shine))
        d.point((x, y), fill=TOPPER_CORE)
        # Now and then the star glints with a brief diagonal sparkle.
        glint = (elapsed + index * 1.7) % 3.2
        if glint < 0.35:
            strength = math.sin(math.pi * glint / 0.35)
            for dx, dy in ((-1, -1), (1, -1), (-1, 1), (1, 1)):
                point = (x + dx, y + dy)
                d.point(point, fill=mix(image.getpixel(point), TOPPER_CORE, 0.7 * strength))
    return image


def window_candles(environment: "OutsideEnvironment") -> tuple[float, ...] | None:
    """How far each window's candle has caught (0..1) between midnight and sunrise in the Christmas season, else None."""
    moment = environment.moment
    if WINDOW_CANDLE_HOLIDAY not in holiday_features(environment) or not environment.before_sunrise or moment is None or lamp_level(environment) > 0:
        return None
    clock = moment.hour * 3600 + moment.minute * 60 + moment.second + moment.microsecond / 1e6
    return tuple(max(0.0, min(1.0, (clock - start) / WINDOW_CANDLE_CATCH_SECONDS)) for start in WINDOW_CANDLE_LIGHTING)


def draw_window_candles(image: Image.Image, candles: tuple[float, ...], elapsed: float):
    """A candle on a brass holder in each dark window: its flame flickers and gutters, a draft leans its warmth from
    side to side, and it faintly lights the wax, the glass and the frame around it."""
    pixels = image.load()

    def light(point: tuple[int, int], color: Color, amount: float):
        pixels[point] = mix(pixels[point], color, amount)

    for (x0, y0, x1, y1), caught, index in zip(HUT_WINDOWS, candles, WINDOW_CANDLE_FLAMES):
        if caught <= 0:
            continue
        flame = candle_flicker(index, elapsed) * caught
        lean = 0.6 * math.sin(elapsed * 0.9 + index * 2.1) + 0.4 * math.sin(elapsed * 2.3 + index)
        cx = (x0 + x1) // 2
        for x in range(x0, x1 + 1):
            for y in range(y0, y1 + 1):
                if x == cx:
                    continue
                side = lean if x > cx else -lean
                # Strongest beside the flame and on the side it leans toward, fading down the glass.
                light((x, y), WINDOW_CANDLE_SPILL, flame * (0.3 + 0.2 * side) * (1 - 0.35 * (y - y0)))
        light((cx, y0), mix(CANDLE_GLOW, CANDLE_FLAME, 0.3 + 0.7 * flame), 0.55 + 0.45 * caught * min(1.0, flame + 0.2))
        light((cx, y0 + 1), mix(WINDOW_CANDLE_WAX, CANDLE_FLAME, 0.25), 0.35 + 0.5 * flame)
        light((cx, y1), WINDOW_CANDLE_HOLDER, 0.25 + 0.35 * flame)
        # A faint spill on the frame and the wall around the window.
        for point in ((x0 - 1, y0), (x1 + 1, y0), (x0 - 1, y0 + 1), (x1 + 1, y0 + 1), (cx, y1 + 1)):
            light(point, WINDOW_CANDLE_SPILL, 0.08 * flame)


def tree_ornaments_shown(environment: "OutsideEnvironment") -> bool:
    """Ornaments hang only on the bare winter maple while the Christmas lights are up; the owl stays away then."""
    return environment.season == "winter" and "christmas_lights" in holiday_features(environment)


def draw_tree_ornaments(image: Image.Image, night: float, elapsed: float):
    """Glass balls on the bare maple; each highlight shimmers slowly and now and then glints white."""
    d = ImageDraw.Draw(image)
    for index, ((x, y), color) in enumerate(zip(TREE_ORNAMENTS, TREE_ORNAMENT_COLORS)):
        body = mix(color, TREE_ORNAMENT_NIGHT, 0.62 * night)
        shimmer = 0.5 + 0.5 * math.sin(elapsed * (0.9 + index * 0.17) + index * 2.3)
        moment = (elapsed + index * TREE_ORNAMENT_GLINT_SECONDS * 0.37) % TREE_ORNAMENT_GLINT_SECONDS
        glint = math.sin(math.pi * moment / TREE_ORNAMENT_GLINT_LENGTH) if moment < TREE_ORNAMENT_GLINT_LENGTH else 0
        for dx, dy, shade in TREE_ORNAMENT_SHADE:
            d.point((x + dx, y + dy), fill=mix(mix(body, (0, 0, 0), 1 - shade), body, 0.3 * glint))
        # The highlight and glint soften after dark too, so the glass only catches a little of the lights.
        d.point((x, y), fill=mix(body, (255, 255, 255), (0.22 + 0.18 * shimmer + 0.5 * glint) * (1 - 0.45 * night)))


SANTA_SLOT_SECONDS = 30
SANTA_REINDEER = 4
SANTA_REINDEER_SPACING = 9
SANTA_SLEIGH_GAP = 3
SANTA_SPRITE_WIDTH = {"sleigh": 10, "reindeer": 7}
SANTA_LENGTH = SANTA_SPRITE_WIDTH["sleigh"] + SANTA_SLEIGH_GAP + SANTA_REINDEER * SANTA_REINDEER_SPACING
SANTA_TRAIL_SECONDS = 0.9
SANTA_DUST_SPACING = 2.5
# Facing right. Santa: w pompom, r suit, f face, W beard, k toy sack, s sleigh, g gold trim, y runners.
SANTA_SLEIGH = ("...w......", "..rr......", "kkrf.....y", "kkrW.....y", "gsrrssssgy", "sssssssss.", "yyyyyyyyy.")
# Reindeer in two gallop frames: a antlers, b coat, t tail, l legs, n nose (Rudolph's glows red).
SANTA_REINDEER_SPRITES = (("....a.a", ".....bn", "tbbbbb.", ".bbbb..", "l....l."), ("....a.a", ".....bn", "tbbbbb.", ".bbbb..", "..l.l.."))
SANTA_COLORS = {"w": (255, 255, 255), "r": (240, 44, 44), "f": (250, 196, 160), "W": (245, 245, 245), "k": (128, 86, 52), "s": (150, 14, 26), "g": (255, 196, 54), "y": (255, 204, 70), "a": (205, 170, 120), "b": (150, 96, 54), "t": (235, 225, 205), "l": (105, 64, 36)}
RUDOLPH_NOSE = (255, 36, 28)
SANTA_REINS = (200, 160, 60)
SANTA_DUST = ((255, 236, 150), (255, 255, 255), (255, 200, 90))


@dataclass(frozen=True)
class SantaPass:
    start: float
    duration: float
    speed: float
    direction: int
    altitude: float
    climb: float


@lru_cache(maxsize=8)
def santa_pass(slot: int, seed: int) -> SantaPass:
    """Santa's sleigh streaks across the sky once per slot on Christmas Eve."""
    rng = random.Random(seed * 3571 + slot * 65537 + 23)
    speed = rng.uniform(40, 52)
    duration = (WIDTH + SANTA_LENGTH + SANTA_TRAIL_SECONDS * speed) / speed
    start = slot * SANTA_SLOT_SECONDS + rng.uniform(0, SANTA_SLOT_SECONDS - duration)
    return SantaPass(start, duration, speed, rng.choice((-1, 1)), rng.uniform(9.5, 11), rng.uniform(-1.5, 1.5))


def santa_path(santa: SantaPass, distance: float) -> tuple[float, float]:
    """Position along the flight path `distance` px after the team's front entered the sky."""
    x = distance - 1 if santa.direction > 0 else WIDTH - distance
    y = santa.altitude + santa.climb * distance / (WIDTH + SANTA_LENGTH) + math.sin(distance * 0.07)
    return x, y


def draw_santa_sprite(image: Image.Image, rows: tuple[str, ...], center_x: float, top: float, direction: int, colors: dict[str, Color]):
    width = len(rows[0])
    left, top = round(center_x - (width - 1) / 2), round(top)
    points: dict[str, list[tuple[int, int]]] = {}
    for row, line in enumerate(rows):
        for column, char in enumerate(line):
            if char == ".":
                continue
            x, y = left + (column if direction > 0 else width - 1 - column), top + row
            if 0 <= x < WIDTH and 0 <= y < HEIGHT:
                points.setdefault(char, []).append((x, y))
    d = ImageDraw.Draw(image)
    for char, pixels in points.items():
        d.point(pixels, fill=colors[char])


def santa_state(elapsed: float, seed: int) -> SantaPass | None:
    """The pass under way at `elapsed`; the caller shows it only on Christmas Eve."""
    santa = santa_pass(math.floor(elapsed / SANTA_SLOT_SECONDS), seed)
    return santa if 0 <= elapsed - santa.start < santa.duration else None


def draw_santa(image: Image.Image, environment: "OutsideEnvironment", elapsed: float, seed: int):
    santa = santa_state(elapsed, seed)
    if santa is None:
        return
    age = elapsed - santa.start
    night = holiday_darkness(environment)
    traveled = age * santa.speed
    sleigh_width = SANTA_SPRITE_WIDTH["sleigh"]
    sleigh_back = traveled - SANTA_LENGTH
    d = ImageDraw.Draw(image)
    # Magic dust trails off the back of the sleigh, drifting down and twinkling out.
    newest = math.floor(sleigh_back / SANTA_DUST_SPACING)
    for index in range(newest, newest - math.ceil(SANTA_TRAIL_SECONDS * santa.speed / SANTA_DUST_SPACING), -1):
        emitted = index * SANTA_DUST_SPACING
        if emitted < -sleigh_width:
            break
        since = (sleigh_back - emitted) / santa.speed
        x, y = santa_path(santa, emitted)
        x += (unit_hash(index, seed, 1) - 0.5) * 2
        y += 4 + (unit_hash(index, seed, 2) - 0.5) * 4 + since * 4
        sparkle = unit_hash(index, math.floor(elapsed * 14), 3)
        strength = (1 - since / SANTA_TRAIL_SECONDS) * (0.45 + 0.55 * sparkle)
        px, py = round(x), round(y)
        if strength > 0 and 0 <= px < WIDTH and 0 <= py < HEIGHT:
            d.point((px, py), fill=mix(image.getpixel((px, py)), SANTA_DUST[index % len(SANTA_DUST)], strength))
    sleigh_x, sleigh_y = santa_path(santa, sleigh_back + sleigh_width / 2)
    front = traveled - SANTA_SPRITE_WIDTH["reindeer"] / 2
    lead_x, lead_y = santa_path(santa, front)
    # Reins run from the sleigh's dash to the lead reindeer; the team is drawn over them.
    reins = trace([(round(sleigh_x + santa.direction * sleigh_width / 2), round(sleigh_y) - 1), (round(lead_x), round(lead_y))])
    d.point(reins, fill=SANTA_REINS)
    draw_santa_sprite(image, SANTA_SLEIGH, sleigh_x, sleigh_y - 4, santa.direction, SANTA_COLORS)
    for index in range(SANTA_REINDEER):
        x, y = santa_path(santa, front - index * SANTA_REINDEER_SPACING)
        frame = (math.floor(elapsed * 8) + index) % 2
        lead = index == 0
        colors = {**SANTA_COLORS, "n": RUDOLPH_NOSE if lead else SANTA_COLORS["b"]}
        draw_santa_sprite(image, SANTA_REINDEER_SPRITES[frame], x, y - 3 + frame, santa.direction, colors)
        if lead and night > 0:
            nose_x, nose_y = round(x + santa.direction * 3), round(y - 2 + frame)
            for dx, dy in ((-1, 0), (1, 0), (0, -1), (0, 1)):
                point = (nose_x + dx, nose_y + dy)
                if 0 <= point[0] < WIDTH and 0 <= point[1] < HEIGHT and point != (nose_x - santa.direction, nose_y):
                    d.point(point, fill=mix(image.getpixel(point), RUDOLPH_NOSE, 0.35 * night))


SKYWRITER_SLOT_SECONDS = 420
SKYWRITER_CHANCE = 0.6
# Skywriting needs sunshine: the sun well up, a nearly clear sky, and a light, known wind that will not shred the smoke.
SKYWRITER_SUN_ALTITUDE = 10
SKYWRITER_MAX_COVER = 0.3
SKYWRITER_MAX_WIND = 15
SKYWRITER_MIN_VISIBILITY = 8000
# Designs fill the open sky above the treeline, right of the chimney's smoke and left of the mountain.
SKYWRITER_CENTER = (57, 7.5)
SKYWRITER_CENTER_JITTER = 2
# The plane enters and leaves level along these rows, below the corner labels, and turns in or out at gates this many
# columns either side of the design's center, short of the labels' columns.
SKYWRITER_ENTRY_ROWS = (10, 12)
SKYWRITER_GATE = 22
SKYWRITER_SPEED = 16
# Turns between strokes are never tighter than this, so the plane loops around to start the next stroke.
SKYWRITER_TURN = 9
SKYWRITER_PATH_STEP = 0.2
# Smoke leaves the tail, this far behind the plane's center.
SKYWRITER_TAIL = 5
SKYWRITER_PUFF_SPACING = 1.15
SKYWRITER_PUFF_JITTER = 0.35
# A fresh puff billows from the first radius toward the second over SKYWRITER_GROW_SECONDS, varying by SKYWRITER_LUMP.
SKYWRITER_PUFF_RADIUS = (0.6, 1.3)
SKYWRITER_GROW_SECONDS = 3.0
SKYWRITER_LUMP = 0.35
SKYWRITER_OPACITY = 0.95
# Wind carries the design right at this many px/s per mph, so older strokes lean downwind like real skywriting.
SKYWRITER_WIND_DRIFT = 0.015
SKYWRITER_BILLOW = 0.3
SKYWRITER_HOLD_SECONDS = 15
SKYWRITER_FADE_SECONDS = 4
# Puffs start fading up to this much later than the first, so the design breaks up instead of dimming evenly.
SKYWRITER_FADE_STAGGER = 2
# A fading puff spreads by this many pixels as it thins out.
SKYWRITER_FADE_SPREAD = 0.6
SKYWRITER_SUNLIT = (250, 249, 243)
SKYWRITER_SHADE = (172, 180, 192)
# The sunlit side is lighter and the far side darker by up to this fraction of the lit-to-shade range.
SKYWRITER_SHADING = 0.45
# Puffs get a slightly darker rim, which separates each puff from the one behind it.
SKYWRITER_RIM = 0.3
# The plane in side profile, upright and flying right, then nose down at 45 degrees: r fuselage and fin, w wing root,
# c canopy, n white cowling, p propeller disc. The anchor is the fuselage's center. Climbs and dives are exact quarter
# turns of these and leftward headings are mirror images, so the canopy always stays on top.
SKYWRITER_PLANE = ("r..........", "rr....cc..p", "rrrrrrrrrnp", ".rrwwwwrrnp")
SKYWRITER_PLANE_ANCHOR = (5, 2)
SKYWRITER_PLANE_DIAGONAL = (".r........", ".rr.......", "rrrr......", ".rrrcc....", "..wrrrc...", "...wwrrn..", ".....rnn.p", "........p.", ".......p..")
SKYWRITER_PLANE_DIAGONAL_ANCHOR = (4, 4)
SKYWRITER_PLANE_COLORS = {"r": (214, 36, 34), "w": (140, 20, 22), "c": (34, 52, 74), "n": (246, 238, 226)}
SKYWRITER_PROPELLER = (226, 226, 218)
SKYWRITER_HEADINGS = 8


def skywriter_arc(cx: float, cy: float, rx: float, ry: float, start: float, end: float) -> list[tuple[float, float]]:
    """Points along an elliptical arc from `start` to `end` degrees, measured clockwise on screen from the right."""
    steps = max(8, math.ceil(abs(end - start) / 3))
    return [(cx + rx * math.cos(math.radians(start + (end - start) * i / steps)), cy + ry * math.sin(math.radians(start + (end - start) * i / steps))) for i in range(steps + 1)]


def skywriter_curve(function: Callable[[float], tuple[float, float]], start: float, end: float, steps: int = 240) -> list[tuple[float, float]]:
    return [function(start + (end - start) * i / steps) for i in range(steps + 1)]


def heart_point(t: float) -> tuple[float, float]:
    # The classic heart curve spans x ±16 and y -12 to 17; scaled to fill the design's rows.
    return 0.52 * 16 * math.sin(t) ** 3, -0.47 * (13 * math.cos(t) - 5 * math.cos(2 * t) - 2 * math.cos(3 * t) - math.cos(4 * t)) - 1.2


def star_outline() -> list[tuple[float, float]]:
    points = []
    for index in range(11):
        radius = 7.6 if index % 2 == 0 else 3.4
        angle = math.radians(-90 + index * 36)
        points.append((radius * math.cos(angle), radius * math.sin(angle) + 0.7))
    return points


def infinity_point(t: float) -> tuple[float, float]:
    scale = 1 + math.sin(t) ** 2
    return 14 * math.cos(t) / scale, 1.35 * 14 * math.sin(t) * math.cos(t) / scale


def spiral_point(t: float) -> tuple[float, float]:
    radius = 0.5 + 6.6 * t / (3.5 * math.pi)
    return radius * math.cos(t - math.pi / 2), radius * math.sin(t - math.pi / 2)


def loop_point(t: float) -> tuple[float, float]:
    # A prolate cycloid: the plane rolls forward through a loop at the top of every turn.
    return 1.9 * t - 6 * math.sin(t) - 1.9 * 2 * math.pi, -6 * math.cos(t) + 0.5


# Each design is a list of strokes in pixels from its center (y down), traced in order with smoke on;
# the plane turns between strokes with the smoke off. The rotation alternates through them in this order.
SKYWRITER_DESIGNS = {
    "smiley": (skywriter_arc(0, 0, 6.8, 6.8, -90, 275), [(-2.3, -3.0), (-2.3, -1.7)], [(2.3, -3.0), (2.3, -1.7)], skywriter_arc(0, -0.6, 3.8, 3.6, 150, 30)),
    "heart": (skywriter_curve(heart_point, 0, 2 * math.pi + 0.1),),
    "star": (star_outline() + [star_outline()[1]],),
    "infinity": (skywriter_curve(infinity_point, math.pi / 2, 2.5 * math.pi + 0.15),),
    "spiral": (skywriter_curve(spiral_point, 0, 3.5 * math.pi),),
    "hi": ([(-8, -6.5), (-8, 6.5)], [(-8, 0), (-2.5, 0)], [(-2.5, -6.5), (-2.5, 6.5)], [(2, -6.5), (7, -6.5)], [(4.5, -6.5), (4.5, 6.5)], [(2, 6.5), (7, 6.5)]),
    "loops": (skywriter_curve(loop_point, -math.pi, 5 * math.pi, 480),),
}
# Through October a witch on a broomstick flies the skywriter's shows instead of the plane, Halloween included. She
# only ever writes "Boo" in dark smoke, then vanishes in a burst of sparks rather than flying off.
WITCH = "witch"
# A tall B (its stem, then both bumps in one stroke) and two lowercase o's on the same baseline.
WITCH_DESIGN = (
    [(-13, 6.5), (-13, -6.5), *skywriter_arc(-13, -3.25, 5.2, 3.25, -90, 90)[1:], *skywriter_arc(-13, 3.25, 5.8, 3.25, -90, 90)[1:]],
    skywriter_arc(-1.2, 3.2, 3.4, 3.3, -90, 275),
    skywriter_arc(9.2, 3.2, 3.4, 3.3, -90, 275),
)
# Flying right, the anchor at her middle: h hat, c cloak, f face and hand, b broomstick, y bristles, s boots.
WITCH_SPRITE = ("....h.......", "....hh......", "...hhhh.....", "..hhhhhhh...", "...cfff.....", "..ccccf.....", "yybbbbbbbbbb", "yy..ss......")
WITCH_ANCHOR = (5, 5)
# She enters lower than the plane, so her taller hat clears the corner labels.
WITCH_ENTRY_ROWS = (13, 14)
# Rows her broom tilts per column into climbs and dives.
WITCH_TILT = 0.5
WITCH_COLORS = {"h": (54, 22, 74), "c": (74, 28, 98), "f": (112, 196, 78), "b": (122, 78, 40), "y": (214, 172, 76), "s": (24, 16, 26)}
# Her smoke is sooty rather than white.
WITCH_SMOKE_SUNLIT = (104, 98, 112)
WITCH_SMOKE_SHADE = (30, 26, 36)
WITCH_VANISH_SECONDS = 1.1
WITCH_SPARKS = 10
WITCH_SPARK_REACH = 6.0
WITCH_SPARK_COLORS = ((150, 255, 110), (210, 120, 255), (255, 236, 150))


def unit_vector(dx: float, dy: float) -> tuple[float, float]:
    length = math.hypot(dx, dy)
    return (dx / length, dy / length) if length > 1e-9 else (1.0, 0.0)


def hermite(p0: tuple[float, float], m0: tuple[float, float], p1: tuple[float, float], m1: tuple[float, float], steps: int = 60) -> list[tuple[float, float]]:
    points = []
    for i in range(steps + 1):
        u = i / steps
        h00, h10, h01, h11 = 2 * u**3 - 3 * u**2 + 1, u**3 - 2 * u**2 + u, -2 * u**3 + 3 * u**2, u**3 - u**2
        points.append((h00 * p0[0] + h10 * m0[0] + h01 * p1[0] + h11 * m1[0], h00 * p0[1] + h10 * m0[1] + h01 * p1[1] + h11 * m1[1]))
    return points


def turn(p0: tuple[float, float], heading0: tuple[float, float], p1: tuple[float, float], heading1: tuple[float, float]) -> list[tuple[float, float]]:
    """A smooth smoke-off maneuver from one stroke's end to the next stroke's start, matching both headings."""
    reach = max(math.dist(p0, p1), SKYWRITER_TURN)
    return hermite(p0, (heading0[0] * reach, heading0[1] * reach), p1, (heading1[0] * reach, heading1[1] * reach))


@dataclass(frozen=True, eq=False)
class SkywriterShow:
    start: float
    end: float
    design: str
    # The flight path, sampled every SKYWRITER_PATH_STEP px from entry to exit.
    path_x: np.ndarray
    path_y: np.ndarray
    # Puff centers, emission times after `start`, size lumps, billow phases and fade delays.
    puff_x: np.ndarray
    puff_y: np.ndarray
    puff_emit: np.ndarray
    puff_lump: np.ndarray
    puff_phase: np.ndarray
    puff_stagger: np.ndarray
    # The design is finished `done` seconds after `start`; it then holds, and fades from `fade`.
    done: float
    fade: float
    center: tuple[float, float]

    def plane(self, age: float) -> tuple[float, float, float] | None:
        """The plane's center and heading (radians, screen coordinates) `age` seconds into the show, or None once it has left."""
        distance = age * SKYWRITER_SPEED
        last = (len(self.path_x) - 1) * SKYWRITER_PATH_STEP
        if not 0 <= distance <= last:
            return None
        stops = np.array([distance - 1.5, distance, distance + 1.5]) / SKYWRITER_PATH_STEP
        indices = np.arange(len(self.path_x))
        xs, ys = np.interp(stops, indices, self.path_x), np.interp(stops, indices, self.path_y)
        return float(xs[1]), float(ys[1]), math.atan2(ys[2] - ys[0], xs[2] - xs[0])


def skywriter_flight(design: tuple[list[tuple[float, float]], ...], center: tuple[float, float], entry_side: int, rng: random.Random, vanish: bool = False) -> tuple[list[tuple[list[tuple[float, float]], bool]], int]:
    """The flier's legs, each (points, smoking), from entry to exit, and the side it leaves by. It crosses the corners
    level, below the labels, and only maneuvers between the gates on either side of the design. One that vanishes
    flies on just far enough for its trailing smoke to finish the last stroke, and leaves no side (0)."""
    rows = WITCH_ENTRY_ROWS if vanish else SKYWRITER_ENTRY_ROWS
    cx, cy = center
    strokes = [[(cx + x, cy + y) for x, y in stroke] for stroke in design]
    row = rng.uniform(*rows)
    entry = (-12.0 if entry_side > 0 else WIDTH + 11.0, row)
    gate = (cx - entry_side * SKYWRITER_GATE, row)
    legs: list[tuple[list[tuple[float, float]], bool]] = [([entry, gate], False)]
    position, heading = gate, (float(entry_side), 0.0)
    for stroke in strokes:
        first = unit_vector(stroke[1][0] - stroke[0][0], stroke[1][1] - stroke[0][1])
        legs.append((turn(position, heading, stroke[0], first), False))
        legs.append((stroke, True))
        position, heading = stroke[-1], unit_vector(stroke[-1][0] - stroke[-2][0], stroke[-1][1] - stroke[-2][1])
    if vanish:
        legs.append(([position, (position[0] + heading[0] * SKYWRITER_TAIL, position[1] + heading[1] * SKYWRITER_TAIL)], False))
        return legs, 0
    exit_side = (1 if heading[0] > 0 else -1) if abs(heading[0]) > 0.3 else rng.choice((-1, 1))
    row = rng.uniform(*SKYWRITER_ENTRY_ROWS)
    gate = (cx + exit_side * SKYWRITER_GATE, row)
    legs.append((turn(position, heading, gate, (float(exit_side), 0.0)), False))
    legs.append(([gate, (WIDTH + 11.0 if exit_side > 0 else -12.0, row)], False))
    return legs, exit_side


@lru_cache(maxsize=8)
def skywriter_show(slot: int, seed: int, witch: bool = False) -> SkywriterShow | None:
    """A red stunt plane flies in, traces one design in puffy smoke, and leaves; the smoke holds, then breaks up.
    Designs alternate from slot to slot. In October the witch flies the same slots instead, writes "Boo" and vanishes.
    Never spans two slots."""
    rng = random.Random(seed * 7919 + slot * 65537 + 41)
    if rng.random() > SKYWRITER_CHANCE:
        return None
    names = tuple(SKYWRITER_DESIGNS)
    design = "boo" if witch else names[(slot + seed) % len(names)]
    center = (SKYWRITER_CENTER[0] + rng.uniform(-SKYWRITER_CENTER_JITTER, SKYWRITER_CENTER_JITTER), SKYWRITER_CENTER[1])
    legs, _ = skywriter_flight(WITCH_DESIGN if witch else SKYWRITER_DESIGNS[design], center, rng.choice((-1, 1)), rng, witch)
    # Lay the legs end to end, then resample the whole flight at an even step.
    points, smoking, lengths = [], [], [0.0]
    for leg, smoke in legs:
        for a, b in pairwise(leg):
            points.append(a)
            smoking.append(smoke)
            lengths.append(lengths[-1] + math.dist(a, b))
    points.append(legs[-1][0][-1])
    xs, ys = np.array([p[0] for p in points]), np.array([p[1] for p in points])
    cumulative = np.array(lengths)
    samples = np.arange(0, cumulative[-1], SKYWRITER_PATH_STEP)
    path_x, path_y = np.interp(samples, cumulative, xs), np.interp(samples, cumulative, ys)
    # Puffs every SKYWRITER_PUFF_SPACING px along the smoking legs, nudged across the path so the trail is lumpy.
    puffs = []
    for index, smoke in enumerate(smoking):
        if not smoke:
            continue
        a, b = cumulative[index], cumulative[index + 1]
        first = math.ceil(a / SKYWRITER_PUFF_SPACING)
        for n in range(first, math.floor(b / SKYWRITER_PUFF_SPACING) + 1):
            distance = n * SKYWRITER_PUFF_SPACING
            fraction = (distance - a) / (b - a) if b > a else 0
            x, y = xs[index] + (xs[index + 1] - xs[index]) * fraction, ys[index] + (ys[index + 1] - ys[index]) * fraction
            across = unit_vector(ys[index + 1] - ys[index], xs[index] - xs[index + 1])
            jitter = (unit_hash(n, seed, slot, 1) - 0.5) * 2 * SKYWRITER_PUFF_JITTER
            puffs.append((x + across[0] * jitter, y + across[1] * jitter, (distance + SKYWRITER_TAIL) / SKYWRITER_SPEED, n))
    flight = cumulative[-1] / SKYWRITER_SPEED
    done = max(p[2] for p in puffs)
    fade = done + SKYWRITER_HOLD_SECONDS
    duration = max(flight, fade + SKYWRITER_FADE_STAGGER + SKYWRITER_FADE_SECONDS)
    start = slot * SKYWRITER_SLOT_SECONDS + rng.uniform(5, SKYWRITER_SLOT_SECONDS - duration - 5)
    ids = [p[3] for p in puffs]
    return SkywriterShow(
        start,
        start + duration,
        design,
        path_x,
        path_y,
        np.array([p[0] for p in puffs], dtype=np.float32),
        np.array([p[1] for p in puffs], dtype=np.float32),
        np.array([p[2] for p in puffs], dtype=np.float32),
        np.array([1 + SKYWRITER_LUMP * (unit_hash(n, seed, slot, 2) * 2 - 1) for n in ids], dtype=np.float32),
        np.array([unit_hash(n, seed, slot, 3) * math.tau for n in ids], dtype=np.float32),
        np.array([unit_hash(n, seed, slot, 4) * SKYWRITER_FADE_STAGGER for n in ids], dtype=np.float32),
        done,
        fade,
        center,
    )


def skywriter_allowed(environment: "OutsideEnvironment") -> bool:
    """Sunny daylight with a light, known wind. The plane stays away when the sky is already busy: on Christmas Eve while
    Santa crosses, on fireworks days, on Vesuvius day and under the St. Patrick's rainbow. In October the witch flies in
    any weather, but only by day; on Halloween the ghost and the spider skip her shows."""
    w = environment.weather
    rain, snow = precipitation(environment)
    holidays = holiday_features(environment)
    daylight = environment.sun_altitude is not None and environment.sun_altitude > SKYWRITER_SUN_ALTITUDE
    if WITCH in holidays:
        return daylight
    return (
        daylight
        and w.code in (800, 801)
        and cloud_cover(environment) <= SKYWRITER_MAX_COVER
        and rain == 0
        and snow == 0
        and w.wind is not None
        and w.wind < SKYWRITER_MAX_WIND
        and (w.visibility is None or w.visibility >= SKYWRITER_MIN_VISIBILITY)
        and not holidays & {"santa", "fireworks", VESUVIUS, ST_PATRICKS}
    )


def skywriter_shows_present(environment: "OutsideEnvironment", seed: int, first: float, last: float):
    """Shows under way at any time in [first, last] under the current conditions. The eagle and the songbird flock or
    geese, and on Halloween the ghost and the spider, keep out of the sky while one is on, so nothing hides the flier or
    its design."""
    if not skywriter_allowed(environment):
        return
    witch = WITCH in holiday_features(environment)
    for slot in range(math.floor(first / SKYWRITER_SLOT_SECONDS), math.floor(last / SKYWRITER_SLOT_SECONDS) + 1):
        show = skywriter_show(slot, seed, witch)
        if show is not None and show.start <= last and show.end > first:
            yield show


def skywriter_state(environment: "OutsideEnvironment", elapsed: float, seed: int) -> tuple[SkywriterShow, float] | None:
    """The show under way at `elapsed` and how far into it, or None."""
    show = next(skywriter_shows_present(environment, seed, elapsed, elapsed), None)
    return None if show is None else (show, elapsed - show.start)


def plane_cells(rows: tuple[str, ...], anchor: tuple[int, int], quarter_turns: int = 0, mirror: bool = False) -> tuple[tuple[int, int, str], ...]:
    pixels = []
    for row, line in enumerate(rows):
        for column, part in enumerate(line):
            if part == ".":
                continue
            dx, dy = column - anchor[0], row - anchor[1]
            for _ in range(quarter_turns % 4):
                dx, dy = -dy, dx
            pixels.append((-dx if mirror else dx, dy, part))
    return tuple(pixels)


@lru_cache(maxsize=SKYWRITER_HEADINGS)
def skywriter_plane_sprite(heading_index: int) -> tuple[tuple[int, int, str], ...]:
    """The plane's pixels (dx, dy, part) for one of eight headings, clockwise from flying right. Quarter turns and
    mirroring are exact, so the small sprite never breaks up the way a resampled one does."""
    level, diagonal = (SKYWRITER_PLANE, SKYWRITER_PLANE_ANCHOR), (SKYWRITER_PLANE_DIAGONAL, SKYWRITER_PLANE_DIAGONAL_ANCHOR)
    # (sprite, clockwise quarter turns, mirrored) per heading; a climb is a dive turned back a quarter.
    return plane_cells(*{0: (*level, 0, False), 1: (*diagonal, 0, False), 2: (*level, 1, False), 3: (*diagonal, 0, True), 4: (*level, 0, True), 5: (*diagonal, 3, True), 6: (*level, 3, False), 7: (*diagonal, 3, False)}[heading_index])


def skywriter_light(environment: "OutsideEnvironment", center: tuple[float, float]) -> tuple[float, float]:
    """The unit direction from the design toward the sun on screen; straight up when the sun sits right behind it."""
    if environment.sun_altitude is None:
        return 0.0, -1.0
    sx, sy = celestial_position(environment.sun_altitude, environment.sun_azimuth)
    dx, dy = sx - center[0], sy - center[1]
    return unit_vector(dx, dy) if math.hypot(dx, dy) > 3 else (0.0, -1.0)


def draw_skywriter(image: Image.Image, palette: Palette, environment: "OutsideEnvironment", elapsed: float, seed: int) -> Image.Image:
    state = skywriter_state(environment, elapsed, seed)
    if state is None:
        return image
    show, age = state
    witch = show.design == "boo"
    shown = show.puff_emit <= age
    if shown.any():
        image = draw_skywriting_smoke(image, palette, environment, show, age, shown, (WITCH_SMOKE_SUNLIT, WITCH_SMOKE_SHADE) if witch else (SKYWRITER_SUNLIT, SKYWRITER_SHADE))
    plane = show.plane(age)
    d = ImageDraw.Draw(image)
    if plane is None:
        if witch:
            draw_witch_vanish(d, show, age)
        return image
    x, y, heading = plane
    index = round(heading / math.tau * SKYWRITER_HEADINGS) % SKYWRITER_HEADINGS
    if witch:
        for dx, dy, part in witch_sprite(index):
            px, py = round(x) + dx, round(y) + dy
            if 0 <= px < WIDTH and 0 <= py < HEIGHT:
                d.point((px, py), fill=WITCH_COLORS[part])
        return image
    spin = 0.5 + 0.5 * math.sin(elapsed * 41)
    for dx, dy, part in skywriter_plane_sprite(index):
        px, py = round(x) + dx, round(y) + dy
        if not (0 <= px < WIDTH and 0 <= py < HEIGHT):
            continue
        if part == "p":
            # The spinning propeller is a faint, flickering disc.
            d.point((px, py), fill=mix(image.getpixel((px, py)), SKYWRITER_PROPELLER, 0.3 + 0.35 * spin * unit_hash(dx, dy, math.floor(elapsed * 20))))
        else:
            d.point((px, py), fill=SKYWRITER_PLANE_COLORS[part])
    return image


@lru_cache(maxsize=SKYWRITER_HEADINGS)
def witch_sprite(heading_index: int) -> tuple[tuple[int, int, str], ...]:
    """The witch's pixels (dx, dy, part) for one of eight headings, clockwise from flying right. She tilts her broom up
    to 45 degrees into climbs and dives, and stays upright (mirrored) flying left, so her hat always points up."""
    level = plane_cells(WITCH_SPRITE, WITCH_ANCHOR)
    mirror = heading_index in (3, 4, 5)
    # Her nose is at +dx; the broom's tip drops into dives and lifts into climbs while she sits upright on it.
    slope = WITCH_TILT if heading_index in (1, 2, 3) else -WITCH_TILT if heading_index in (5, 6, 7) else 0
    cells = [(-dx if mirror else dx, dy + (round(dx * slope) if part in "bys" else 0), part) for dx, dy, part in level]
    # She sits in front of her broom, which passes behind her when it tilts.
    return tuple(sorted(cells, key=lambda cell: cell[2] not in "bys"))


def draw_witch_vanish(d: ImageDraw.ImageDraw, show: SkywriterShow, age: float):
    """Where her flight ends she vanishes in a ring of sparks that bursts outward and winks out."""
    since = age - (len(show.path_x) - 1) * SKYWRITER_PATH_STEP / SKYWRITER_SPEED
    if not 0 <= since < WITCH_VANISH_SECONDS:
        return
    progress = since / WITCH_VANISH_SECONDS
    cx, cy = float(show.path_x[-1]), float(show.path_y[-1])
    for spark in range(WITCH_SPARKS):
        angle = math.tau * (spark + 0.5 * unit_hash(spark, round(show.start), 5)) / WITCH_SPARKS
        reach = WITCH_SPARK_REACH * (0.6 + 0.4 * unit_hash(spark, round(show.start), 6)) * (1 - (1 - progress) ** 2)
        # Sparks twinkle out at their own moments as the burst spreads.
        if progress > 0.5 + 0.5 * unit_hash(spark, round(show.start), 7) or math.floor(since * 16 + spark) % 3 == 0:
            continue
        px, py = round(cx + math.cos(angle) * reach), round(cy + math.sin(angle) * reach * 0.8)
        if 0 <= px < WIDTH and 0 <= py < HEIGHT:
            d.point((px, py), fill=WITCH_SPARK_COLORS[spark % len(WITCH_SPARK_COLORS)])
    if progress < 0.25:
        # A bright pop where she was.
        for dx, dy in ((0, 0), (-1, 0), (1, 0), (0, -1), (0, 1)):
            if 0 <= round(cx) + dx < WIDTH and 0 <= round(cy) + dy < HEIGHT:
                d.point((round(cx) + dx, round(cy) + dy), fill=WITCH_SPARK_COLORS[2] if (dx, dy) == (0, 0) else WITCH_SPARK_COLORS[0])


def draw_skywriting_smoke(image: Image.Image, palette: Palette, environment: "OutsideEnvironment", show: SkywriterShow, age: float, shown: np.ndarray, colors: tuple[Color, Color]) -> Image.Image:
    """Puffy smoke: every puff billows out from the tail, drifts downwind, and is lit from the sun's side. Where puffs
    overlap, the newer one is in front, so each keeps its own lit edge and rim. `colors` are its sunlit and shaded tones."""
    since = age - show.puff_emit[shown]
    fading = np.clip((age - show.fade - show.puff_stagger[shown]) / SKYWRITER_FADE_SECONDS, 0, 1)
    opacity = SKYWRITER_OPACITY * np.clip(since / 0.15, 0, 1) * (1 - fading) ** 1.5
    keep = opacity > 0.01
    if not keep.any():
        return image
    since, fading, opacity = since[keep], fading[keep], opacity[keep]
    lump, phase = show.puff_lump[shown][keep], show.puff_phase[shown][keep]
    low, high = SKYWRITER_PUFF_RADIUS
    radius = (low + (high - low) * (1 - np.exp(-since / SKYWRITER_GROW_SECONDS))) * lump + SKYWRITER_FADE_SPREAD * fading
    settle = np.clip(since / 4, 0, 1) * SKYWRITER_BILLOW
    wind = min(SKYWRITER_MAX_WIND, environment.weather.wind or 0)
    x = show.puff_x[shown][keep] + wind * SKYWRITER_WIND_DRIFT * since + np.sin(since * 0.6 + phase) * settle
    y = show.puff_y[shown][keep] + np.cos(since * 0.5 + phase * 1.3) * settle
    left, right = max(0, math.floor(float((x - radius).min())) - 1), min(WIDTH, math.ceil(float((x + radius).max())) + 2)
    top, bottom = max(0, math.floor(float((y - radius).min())) - 1), min(HEIGHT, math.ceil(float((y + radius).max())) + 2)
    if left >= right or top >= bottom:
        return image
    columns = np.arange(left, right, dtype=np.float32)[None, None, :] + 0.5
    rows = np.arange(top, bottom, dtype=np.float32)[None, :, None] + 0.5
    dx, dy = columns - x[:, None, None], rows - y[:, None, None]
    distance = np.hypot(dx, dy)
    r = radius[:, None, None]
    # Each puff is a disc antialiased over one pixel, so it glides smoothly as it drifts.
    cover = np.clip(r + 0.5 - distance, 0, 1) * opacity[:, None, None]
    alpha = 1 - np.prod(1 - cover, axis=0)
    # The densest puff over a pixel shades it; among equals, the newest, which is in front.
    front = len(cover) - 1 - np.argmax(cover[::-1], axis=0)
    pick = (front[None], np.arange(bottom - top)[None, :, None], np.arange(right - left)[None, None, :])
    lx, ly = skywriter_light(environment, show.center)
    front_radius = radius[front]
    lit = np.clip((dx * lx + dy * ly)[pick][0] / front_radius, -1, 1)
    rim = np.clip(distance[pick][0] - front_radius + 1.2, 0, 1)
    tone = np.clip(0.75 + SKYWRITER_SHADING * lit - SKYWRITER_RIM * rim, 0, 1)
    sunlit, shaded = colors
    shade = np.array(mix(palette.middle, shaded, 0.6), dtype=np.float32)
    tint = shade + (np.array(sunlit, dtype=np.float32) - shade) * tone[..., None]
    pixels = np.array(image, dtype=np.float32)
    region = pixels[top:bottom, left:right]
    region += (tint - region) * alpha[..., None]
    return Image.fromarray(np.round(pixels).astype(np.uint8), "RGB")


# An alien saucer beams up a deer at these local clock times through the night, (hour, minute), but never once the sun
# is up. They are times on the displayed clock, so the label reads 11:11 PM as the saucer arrives.
ABDUCTION_TIMES = ((23, 11), (0, 12), (1, 11), (2, 22), (3, 33), (4, 44), (5, 55))
# Seconds from the event's clock time: the deer wander in and graze, then the saucer swoops in and beams one up.
ABDUCTION_DEER_ARRIVE = -24.0
ABDUCTION_WALK_SECONDS = 16.0
ABDUCTION_SWOOP_SECONDS = 4.0
ABDUCTION_BEAM = 4.5
ABDUCTION_BEAM_GROW = 0.6
ABDUCTION_LIFT = (5.5, 12.0)
ABDUCTION_RETRACT_SECONDS = 0.6
ABDUCTION_LEAVE = 13.5
# Once the deer is aboard, the saucer recedes toward ABDUCTION_VANISH in the night sky, shrinking with distance until it
# is ABDUCTION_ZOOM_DEPTH times farther away, then vanishes in a star-like twinkle flash there.
ABDUCTION_ZOOM_SECONDS = 2.2
ABDUCTION_ZOOM_DEPTH = 24
ABDUCTION_VANISH = (68.0, 5.0)
ABDUCTION_FLASH_SECONDS = 1.8
# Peak length of the flash's cross rays; the diagonal rays reach a little over half as far.
ABDUCTION_FLASH_RAY = 10
ABDUCTION_FLASH_COLOR = np.array((0.92, 1.0, 0.95), dtype=np.float32)
ABDUCTION_FLASH = ABDUCTION_LEAVE + ABDUCTION_ZOOM_SECONDS
ABDUCTION_END = ABDUCTION_FLASH + ABDUCTION_FLASH_SECONDS
# The sun must be this far below the horizon at the event's clock time. It never climbs faster than SUN_MAX_CLIMB
# degrees a second, so checking each frame against that bound keeps an event that started from vanishing partway.
ABDUCTION_SUN_ALTITUDE = SET_ALTITUDE - 0.75
SUN_MAX_CLIMB = 0.25 / 60
ABDUCTION_MAX_WIND = 30
# The abducted deer grazes at one of these columns, so the saucer hovering over it clears the tree; a partner grazes
# DOE_PAIR_GAP columns right of it and bolts when the beam comes on. While the October pumpkins or the St. Patrick's
# pot of gold sit on that spot, the deer graze on the pond's near bank instead.
ABDUCTION_TARGETS = (84, 87, 90)
ABDUCTION_PUMPKIN_TARGETS = (56, 59, 62)
ABDUCTION_PAIR_CHANCE = 0.6
ABDUCTION_FLEE_SPEED = 16
# The saucer's hull row while it hovers, below the corner labels; the beam reaches the meadow's bottom row.
ABDUCTION_HOVER_ROW = 10
ABDUCTION_GROUND = 31
ABDUCTION_BEAM_HALF_WIDTH = (3.0, 7.0)
ABDUCTION_BEAM_COLOR = np.array((0.35, 1.0, 0.45), dtype=np.float32)
ABDUCTION_SPARKS = 6
# A classic saucer: d glass dome with its green pilot a, h silver hull, r rim with chasing lights l, u underside.
SAUCER = ("....ddddd....", "...dddaddd...", ".hhhhhhhhhhh.", "lrrlrrlrrlrrl", "..uuuuuuuuu..")
SAUCER_ANCHOR = (6, 2)
# Smaller saucers for the zoom into the distance, (smallest scale shown, rows, anchor), largest first.
SAUCER_SIZES = ((0.7, SAUCER, SAUCER_ANCHOR), (0.45, ("...ddd...", ".hhhhhhh.", "lrlrlrlrl", "..uuuuu.."), (4, 1)), (0.28, ("..d..", "hhhhh", ".lrl."), (2, 1)), (0.14, ("hlh",), (1, 0)), (0.0, ("l",), (0, 0)))
SAUCER_COLORS = {"d": (112, 186, 182), "a": (110, 235, 90), "h": (168, 174, 188), "r": (104, 110, 126), "u": (62, 66, 80)}
SAUCER_LIGHTS = ((255, 70, 70), (255, 214, 64), (80, 255, 120), (90, 170, 255))


@dataclass(frozen=True)
class Abduction:
    # The event's clock time, as a Unix timestamp.
    at: float
    target: int
    pair: bool

    @property
    def hover(self) -> tuple[float, float]:
        # Centered over the deer's body and head.
        return float(self.target), float(ABDUCTION_HOVER_ROW)


def abduction_allowed(environment: "OutsideEnvironment") -> bool:
    """Fair weather with deer about: no thunderstorm, steady rain or snow, fog or gale, and a meadow the deer may visit
    (not Halloween, Thanksgiving or July 4, and not while the campfire burns). The clock and the sun are checked
    separately, so the lab can tell whether tonight's weather allows one."""
    w = environment.weather
    rain, snow = precipitation(environment)
    return w.code is not None and not 200 <= w.code < 300 and w.code not in (701, 711, 721, 741) and rain < 1.5 and snow < 1 and (w.visibility is None or w.visibility >= FOG_VISIBILITY) and (w.wind is None or w.wind < ABDUCTION_MAX_WIND) and wildlife_allowed(environment)


def abduction_times(moment: datetime, first: float, last: float):
    """Clock times of abductions whose window, from the deer's arrival to the saucer's exit, overlaps [first, last]
    seconds from `moment`."""
    now = moment.timestamp()
    for days in (-1, 0, 1):
        day = moment.date() + timedelta(days=days)
        for hour, minute in ABDUCTION_TIMES:
            at = datetime(day.year, day.month, day.day, hour, minute, tzinfo=moment.tzinfo).timestamp()
            if at + ABDUCTION_DEER_ARRIVE <= now + last and at + ABDUCTION_END > now + first:
                yield at


def abduction_dark(environment: "OutsideEnvironment", at: float) -> bool:
    """Whether the sun is sure to be down at clock time `at`, judged from its altitude now."""
    altitude = environment.sun_altitude
    return altitude is not None and environment.moment is not None and altitude + SUN_MAX_CLIMB * (at - environment.moment.timestamp()) < ABDUCTION_SUN_ALTITUDE


def abduction_overlaps(environment: "OutsideEnvironment", first: float, last: float) -> bool:
    """Whether an abduction is on at any time between `first` and `last` seconds from the displayed moment."""
    if environment.moment is None or not abduction_allowed(environment):
        return False
    return any(abduction_dark(environment, at) for at in abduction_times(environment.moment, first, last))


@lru_cache(maxsize=16)
def abduction_plan(at: int) -> tuple[int, bool]:
    """(index into the target columns, whether a partner comes along) for the abduction at clock time `at`."""
    rng = random.Random(at * 7 + 13)
    return rng.randrange(len(ABDUCTION_TARGETS)), rng.random() < ABDUCTION_PAIR_CHANCE


def abduction_state(environment: "OutsideEnvironment") -> tuple[Abduction, float] | None:
    """The abduction under way at the displayed moment and the seconds since its clock time, or None."""
    if environment.moment is None or not abduction_allowed(environment):
        return None
    for at in abduction_times(environment.moment, 0, 0):
        if abduction_dark(environment, at):
            target, pair = abduction_plan(round(at))
            columns = ABDUCTION_PUMPKIN_TARGETS if holiday_features(environment) & NEAR_BANK_HOLIDAYS else ABDUCTION_TARGETS
            return Abduction(at, columns[target], pair), environment.moment.timestamp() - at
    return None


def abduction_starts(moment: datetime) -> list[datetime]:
    """The abduction clock times in the day after `moment`, soonest first, for the lab to try."""
    starts = []
    for days in (0, 1):
        day = moment.date() + timedelta(days=days)
        for hour, minute in ABDUCTION_TIMES:
            at = datetime(day.year, day.month, day.day, hour, minute, tzinfo=moment.tzinfo)
            if moment.timestamp() < at.timestamp() <= moment.timestamp() + 86400:
                starts.append(at)
    return sorted(starts, key=datetime.timestamp)


def saucer_position(abduction: Abduction, age: float) -> tuple[float, float, float] | None:
    """The saucer's anchor and scale `age` seconds after the event's clock time: it swoops in from the upper left and
    hovers with a gentle bob; then it recedes into the night sky, its path converging on ABDUCTION_VANISH as it shrinks
    with distance, until it is gone."""
    hx, hy = abduction.hover
    if not 0 <= age < ABDUCTION_FLASH:
        return None
    if age < ABDUCTION_SWOOP_SECONDS:
        u = age / ABDUCTION_SWOOP_SECONDS
        return hx - 48 * (1 - u) ** 3, -6 + (hy + 6) * (1 - (1 - u) ** 2), 1.0
    bob = math.sin((age - ABDUCTION_SWOOP_SECONDS) * 2.4) * 0.6
    if age < ABDUCTION_LEAVE:
        return hx, hy + bob, 1.0
    u = (age - ABDUCTION_LEAVE) / ABDUCTION_ZOOM_SECONDS
    # Distance grows ever faster; on screen the saucer slows as it shrinks toward the vanishing point.
    scale = 1 / (1 + ABDUCTION_ZOOM_DEPTH * u**3)
    vx, vy = ABDUCTION_VANISH
    return vx + (hx - vx) * scale, vy + (hy + bob - vy) * scale, scale


def vanish_flash(age: float) -> np.ndarray | None:
    """Where the saucer vanished, a star flares: a bright core with cross rays that shoot out and twinkle, and shorter
    diagonal rays, fading after a quick peak. A (row, column, rgb) light array, or None outside the flash."""
    t = (age - ABDUCTION_FLASH) / ABDUCTION_FLASH_SECONDS
    if not 0 <= t < 1:
        return None
    peak = t / 0.06 if t < 0.06 else (1 - (t - 0.06) / 0.94) ** 1.3
    reach = ABDUCTION_FLASH_RAY * (0.4 + 0.6 * smoothstep(0, 0.25, t))
    twinkle = 0.85 + 0.15 * math.sin(age * 37)
    vx, vy = ABDUCTION_VANISH
    dx, dy = np.abs(FIREWORK_X - vx), np.abs(FIREWORK_Y - vy)
    core = np.exp(-(dx * dx + dy * dy) / 1.6)
    halo = 0.3 * np.exp(-np.hypot(dx, dy) / 2.2)
    cross = np.exp(-2.5 * dy) * np.clip(1 - dx / reach, 0, 1) ** 0.7 + np.exp(-2.5 * dx) * np.clip(1 - dy / reach, 0, 1) ** 0.7
    diagonal = np.exp(-3 * np.abs(dx - dy)) * np.clip(1 - (dx + dy) / (reach * 1.2), 0, 1) ** 0.8
    strength = peak * np.clip(core + halo + twinkle * (cross + 0.6 * diagonal), 0, 1)
    return strength[..., None] * ABDUCTION_FLASH_COLOR


def abduction_beam(cx: float, top: int, extent: float, age: float) -> np.ndarray:
    """The tractor beam's light as a (row, column, rgb) array: a translucent green cone from the saucer to the ground,
    brighter at its edges, with bands rising through it, a glowing pool where it lands and sparks drifting up."""
    narrow, wide = ABDUCTION_BEAM_HALF_WIDTH
    span = ABDUCTION_GROUND - top
    bottom = top + (span + 1) * extent
    xs, ys = FIREWORK_X, FIREWORK_Y
    depth = np.clip((ys - top) / span, 0, 1)
    half = narrow + (wide - narrow) * depth
    offset = np.abs(xs - cx)
    cover = np.clip(half + 0.5 - offset, 0, 1) * np.clip(bottom - ys, 0, 1) * (ys >= top)
    edge = np.clip(1 - (half - offset), 0, 1)
    bands = 0.5 + 0.5 * np.sin(ys * 1.2 + age * 10)
    strength = (0.2 + 0.2 * edge + 0.08 * bands) * cover
    landed = min(1.0, max(0.0, bottom - ABDUCTION_GROUND))
    if landed > 0:
        strength = strength + 0.3 * landed * np.clip(1 - ((xs - cx) / (wide + 2)) ** 2 - ((ys - ABDUCTION_GROUND) / 1.6) ** 2, 0, 1)
    light = strength[..., None] * ABDUCTION_BEAM_COLOR
    for index in range(ABDUCTION_SPARKS):
        rise = (age * 8 + index * span / ABDUCTION_SPARKS) % span
        y = round(min(bottom, ABDUCTION_GROUND) - rise)
        if y < top:
            continue
        reach = narrow + (wide - narrow) * (y - top) / span - 1
        x = round(cx + math.sin(index * 2.1 + age * 1.3) * reach * 0.8)
        if 0 <= x < WIDTH and 0 <= y < HEIGHT:
            light[y, x] += np.array((0.45, 0.6, 0.45), dtype=np.float32)
    return light


def draw_saucer(image: Image.Image, x: float, y: float, scale: float, age: float, beam: float):
    rows, anchor = next((rows, anchor) for smallest, rows, anchor in SAUCER_SIZES if scale >= smallest)
    d = ImageDraw.Draw(image)
    left, top = round(x) - anchor[0], round(y) - anchor[1]
    lights = 0
    for row, line in enumerate(rows):
        for column, part in enumerate(line):
            if part == ".":
                continue
            if part == "l":
                color = SAUCER_LIGHTS[(lights + math.floor(age * 6)) % len(SAUCER_LIGHTS)]
                lights += 1
            else:
                color = SAUCER_COLORS[part]
                # The beam lights the saucer's belly.
                if part == "u" and beam > 0:
                    color = mix(color, (110, 255, 140), 0.5 * beam)
            px, py = left + column, top + row
            if 0 <= px < WIDTH and 0 <= py < HEIGHT:
                d.point((px, py), fill=color)


def draw_abduction(image: Image.Image, palette: Palette, environment: "OutsideEnvironment") -> Image.Image:
    """The deer wander in and graze; the saucer swoops in, beams one deer up into its belly while the other bolts,
    then zooms off into the stars and vanishes in a twinkle."""
    state = abduction_state(environment)
    if state is None:
        return image
    abduction, age = state
    target = abduction.target
    d = ImageDraw.Draw(image)
    colors = meadow_colors("deer", palette.snowcap)
    saucer = saucer_position(abduction, age)
    belly = round(saucer[1]) + len(SAUCER) - 1 - SAUCER_ANCHOR[1] if saucer is not None else None
    walk_age = age - ABDUCTION_DEER_ARRIVE
    if walk_age < ABDUCTION_WALK_SECONDS:
        distance = MEADOW_EDGE - target
        travel = math.ceil(distance / MEADOW_STRIDE) * DOE_STEP_SECONDS
        for offset in (0, DOE_PAIR_GAP) if abduction.pair else (0,):
            delay = 0.43 if offset else 0
            fraction = max(0, walk_age - delay) / (ABDUCTION_WALK_SECONDS - delay)
            shift, pose = meadow_walk(fraction * travel, distance, DOE_STEP_SECONDS)
            draw_standing_sprite(d, DOE_SPRITES[pose], MEADOW_EDGE - shift + offset, ABDUCTION_GROUND, -1, colors)
    else:
        pose = doe_at_bank((walk_age - ABDUCTION_WALK_SECONDS) % 8) if age < 0 else "listen"
        if abduction.pair:
            bolt = ABDUCTION_BEAM + 0.3
            if age < bolt:
                draw_standing_sprite(d, DOE_SPRITES[pose], target + DOE_PAIR_GAP, ABDUCTION_GROUND, 1, colors)
            else:
                fled = (age - bolt) * ABDUCTION_FLEE_SPEED
                draw_standing_sprite(d, DOE_SPRITES[meadow_step(fled / MEADOW_STRIDE % 1)], target + DOE_PAIR_GAP + fled, ABDUCTION_GROUND, 1, colors)
        if age < ABDUCTION_LIFT[1]:
            # It grazes until the saucer comes, freezes in the beam, then kicks as it rises into the saucer's belly.
            lifting = age >= ABDUCTION_LIFT[0] and belly is not None
            if not lifting:
                draw_standing_sprite(d, DOE_SPRITES[pose], target, ABDUCTION_GROUND, 1, colors)
            else:
                lift = round(smoothstep(*ABDUCTION_LIFT, age) * (ABDUCTION_GROUND - belly))
                layer = Image.new("RGBA", (WIDTH, HEIGHT))
                draw_standing_sprite(ImageDraw.Draw(layer), DOE_SPRITES[meadow_step(age * 2.5 % 1)], target, ABDUCTION_GROUND - lift, 1, colors)
                pixels = np.array(layer)
                pixels[: max(0, belly + 1), :, 3] = 0
                layer = Image.fromarray(pixels, "RGBA")
                image.paste(layer, (0, 0), layer)
    if saucer is None:
        flash = vanish_flash(age)
        return image if flash is None else composite_light(image, flash)
    beam = min(1.0, max(0.0, (age - ABDUCTION_BEAM) / ABDUCTION_BEAM_GROW)) * (1 - min(1.0, max(0.0, (age - ABDUCTION_LIFT[1]) / ABDUCTION_RETRACT_SECONDS)))
    if beam > 0:
        image = composite_light(image, abduction_beam(saucer[0], belly + 1, beam, age))
    draw_saucer(image, *saucer, age, beam)
    return image


FIREWORK_SLOT_SECONDS = 0.7
FIREWORK_CHANCE = 0.9
# Each cycle ends with a finale that fires several shells per slot.
FIREWORK_FINALE_PERIOD = 75
FIREWORK_FINALE_SECONDS = 7
FIREWORK_MAX_SECONDS = 4.2
FIREWORK_HORIZON = 24
FIREWORK_COLORS = ((255, 40, 40), (255, 190, 40), (40, 255, 90), (60, 130, 255), (200, 80, 255), (255, 255, 255), (255, 110, 200), (40, 230, 255))
FIREWORK_PATRIOTIC = ((255, 30, 40), (255, 255, 255), (80, 150, 255))
FIREWORK_WILLOW = (255, 176, 70)
FIREWORK_GLITTER = (255, 244, 210)
FIREWORK_ROCKET = (255, 214, 150)
FIREWORK_X, FIREWORK_Y = np.meshgrid(np.arange(WIDTH, dtype=np.float32), np.arange(HEIGHT, dtype=np.float32))
WATER = np.asarray(LAND) == INDEX["water"]
WATER_ROWS = (int(np.flatnonzero(WATER.any(axis=1))[0]), int(np.flatnonzero(WATER.any(axis=1))[-1]) + 1)


@dataclass(frozen=True, eq=False)
class FireworkShell:
    launch: float
    rise: float
    origin: float
    burst: tuple[float, float]
    kind: str
    life: float
    gravity: float
    radius: float
    salt: int
    angles: np.ndarray
    speeds: np.ndarray
    colors: np.ndarray


@lru_cache(maxsize=32)
def firework_shells(slot: int, seed: int, patriotic: bool) -> tuple[FireworkShell, ...]:
    rng = random.Random(seed * 2741 + slot * 48611 + 31)
    start = slot * FIREWORK_SLOT_SECONDS
    finale = start % FIREWORK_FINALE_PERIOD >= FIREWORK_FINALE_PERIOD - FIREWORK_FINALE_SECONDS
    count = rng.choice((1, 2, 2, 3)) if finale else int(rng.random() < FIREWORK_CHANCE)
    palette = FIREWORK_PATRIOTIC if patriotic else FIREWORK_COLORS
    shells = []
    for _ in range(count):
        kind = rng.choice(("peony", "peony", "ring", "willow", "crackle"))
        radius = rng.uniform(4.5, 7.5) if kind != "ring" else rng.uniform(5, 7)
        burst = (rng.uniform(10, 118), rng.uniform(radius + 5, 15))
        stars = round(radius * (3.6 if kind != "ring" else 2.8))
        angles = np.array([2 * math.pi * (i + rng.uniform(-0.25, 0.25)) / stars for i in range(stars)], dtype=np.float32)
        if kind == "ring":
            speeds = np.full(stars, radius, dtype=np.float32)
        else:
            # Shells read as filled spheres: most stars fly near full radius, some stay in the core.
            speeds = np.array([radius * (rng.uniform(0.85, 1.05) if rng.random() < 0.7 else rng.uniform(0.35, 0.65)) for _ in range(stars)], dtype=np.float32)
        outer, inner = rng.sample(palette, 2)
        if kind == "willow":
            colors = np.tile(np.array(FIREWORK_WILLOW, dtype=np.float32) / 255, (stars, 1))
        else:
            colors = np.where((speeds < radius * 0.7)[:, None], np.array(inner, dtype=np.float32) / 255, np.array(outer, dtype=np.float32) / 255)
        life = rng.uniform(2.4, 2.9) if kind == "willow" else rng.uniform(1.5, 2.1)
        shells.append(
            FireworkShell(
                launch=start + rng.uniform(0, FIREWORK_SLOT_SECONDS), rise=rng.uniform(0.7, 1.1), origin=burst[0] + rng.uniform(-4, 4), burst=burst, kind=kind, life=life, gravity=3.2 if kind == "willow" else 1.4, radius=radius, salt=rng.randrange(2**30), angles=angles, speeds=speeds, colors=colors
            )
        )
    return tuple(shells)


def splat(light: np.ndarray, xs: np.ndarray, ys: np.ndarray, colors: np.ndarray, weights: np.ndarray):
    columns, rows = np.rint(xs).astype(int), np.rint(ys).astype(int)
    keep = (columns >= 0) & (columns < WIDTH) & (rows >= 0) & (rows < HEIGHT) & (weights > 0.004)
    np.add.at(light, (rows[keep], columns[keep]), colors[keep] * weights[keep, None])


def firework_light(elapsed: float, seed: int, patriotic: bool, night: float) -> np.ndarray | None:
    """Light from distant fireworks, as a (row, column, rgb) array in 0..1, or None when the sky is quiet."""
    light = np.zeros((HEIGHT, WIDTH, 3), dtype=np.float32)
    active = False
    for slot in range(math.floor((elapsed - FIREWORK_MAX_SECONDS) / FIREWORK_SLOT_SECONDS), math.floor(elapsed / FIREWORK_SLOT_SECONDS) + 1):
        for shell in firework_shells(slot, seed, patriotic):
            age = elapsed - shell.launch
            if not 0 <= age < shell.rise + shell.life:
                continue
            active = True
            bx, by = shell.burst
            if age < shell.rise:
                # The rocket climbs from behind the hills, slowing as it nears the top, with a short spark trail.
                for back, weight in ((0, 0.9), (0.05, 0.45), (0.1, 0.22), (0.15, 0.1)):
                    progress = max(0, age - back) / shell.rise
                    climb = 1 - (1 - progress) ** 2
                    x = shell.origin + (bx - shell.origin) * climb + math.sin(age * 23 + shell.salt) * 0.4
                    y = FIREWORK_HORIZON + (by - FIREWORK_HORIZON) * climb
                    splat(light, np.array([x]), np.array([y]), np.array([FIREWORK_ROCKET], dtype=np.float32) / 255, np.array([weight]))
                continue
            age -= shell.rise
            fade = 1.0 if age < 0.15 else max(0.0, 1 - (age - 0.15) / (shell.life - 0.15)) ** 1.3
            # The burst opens with a white-hot flash that briefly lights the sky around it after dark.
            heat = max(0.0, 1 - age / 0.2)
            colors = shell.colors + (1 - shell.colors) * heat * 0.8
            glow = 0.42 * math.exp(-age / 0.3) * (0.15 + 0.85 * night)
            if glow > 0.01:
                distance = (FIREWORK_X - bx) ** 2 + (FIREWORK_Y - by) ** 2
                tint = shell.colors.mean(axis=0) * 0.6 + 0.4
                light += np.exp(-distance / (2 * (shell.radius * 1.3) ** 2))[..., None] * tint * glow
            trail = 6 if shell.kind == "willow" else 3
            for step in range(trail + 1):
                at = age - step * 0.05
                if at < 0:
                    break
                reach = shell.speeds * (1 - math.exp(-at / 0.28))
                xs = bx + reach * np.cos(shell.angles)
                ys = by + reach * np.sin(shell.angles) * 0.9 + shell.gravity * at * at
                weights = np.full(len(xs), fade * (0.72 if shell.kind == "willow" else 0.5) ** step, dtype=np.float32)
                if shell.kind == "crackle" and age > shell.life * 0.45:
                    # Crackle shells end in strobing white glitter.
                    flicker = np.array([unit_hash(shell.salt, index, math.floor(elapsed * 16)) for index in range(len(xs))], dtype=np.float32)
                    sparkle = np.array(FIREWORK_GLITTER, dtype=np.float32) / 255
                    splat(light, xs, ys, np.tile(sparkle, (len(xs), 1)), weights * (flicker > 0.45) * 1.3)
                    continue
                splat(light, xs, ys, colors, weights)
            if age < 0.08:
                splat(light, np.array([bx]), np.array([by]), np.ones((1, 3), dtype=np.float32), np.array([1.0]))
    return light if active else None


def composite_light(image: Image.Image, light: np.ndarray) -> Image.Image:
    """Lay emitted light over the scene as premultiplied color, so stars keep their saturation even against a daytime sky."""
    light = np.clip(light, 0, 1)
    base = np.asarray(image, dtype=np.float32) / 255
    return Image.fromarray(np.round((base * (1 - light.max(axis=-1, keepdims=True)) + light) * 255).astype(np.uint8), "RGB")


def reflect_fireworks(image: Image.Image, light: np.ndarray, elapsed: float) -> Image.Image:
    """Bursts shimmer on the pond below them."""
    top, bottom = WATER_ROWS
    shimmer = 0.5 + 0.5 * np.sin(FIREWORK_X[top:bottom] * 0.9 + FIREWORK_Y[top:bottom] * 2.3 - elapsed * 4)
    reflection = np.clip(light.max(axis=0), 0, 1)[None, :, :] * (WATER[top:bottom] * shimmer * 0.5)[..., None]
    pond = image.crop((0, top, WIDTH, bottom))
    image.paste(composite_light(pond, reflection), (0, top))
    return image


FLAG_POLE_X = 43
FLAG_TOP = 6
FLAG_GROUND = 26
# Seven stripes and a starred canton, 13 x 7 like the real flag's 1.9:1 proportions.
FLAG_ROWS = ("sbsbsbRRRRRRR", "bbbbbbWWWWWWW", "bsbsbsRRRRRRR", "bbbbbbWWWWWWW", "RRRRRRRRRRRRR", "WWWWWWWWWWWWW", "RRRRRRRRRRRRR")
FLAG_COLORS = {"R": (206, 22, 44), "W": (246, 246, 240), "b": (28, 46, 150), "s": (246, 246, 240)}
FLAG_POLE = (196, 200, 206)
FLAG_FINIAL = (255, 204, 70)
# A ground floodlight at the pole's foot, aimed up at the flag; it switches on and off with the yard lamp.
FLAG_FLOOD_HOUSING = ((45, 26), (46, 26))
FLAG_FLOOD_LENS = (46, 25)
FLAG_FLOOD_AIM = (50, 9)
# Beam half-width gained per pixel of travel; wide enough to take in the whole fly by the flag's rows.
FLAG_FLOOD_SPREAD = 0.5
FLAG_FLOOD_LIGHT = (255, 244, 222)
FLAG_FLOOD_GLOW = (255, 250, 236)


def flag_flood_masks() -> tuple[np.ndarray, np.ndarray]:
    """How strongly the floodlight falls on the flag and pole at each pixel, and the faint beam it leaves in the air."""
    lens_x, lens_y = FLAG_FLOOD_LENS
    axis = np.array(FLAG_FLOOD_AIM, dtype=np.float32) - FLAG_FLOOD_LENS
    reach = float(np.hypot(*axis))
    ux, uy = axis / reach
    rows, columns = np.arange(HEIGHT)[:, None] - lens_y, np.arange(WIDTH)[None, :] - lens_x
    along = columns * ux + rows * uy
    across = np.abs(columns * uy - rows * ux)
    inside = np.clip(1 - across / (0.6 + np.maximum(along, 0) * FLAG_FLOOD_SPREAD), 0, 1)
    ahead = (along > 0) & (along <= reach + 5)
    # The flag is lit nearly evenly across the cone, a little brighter nearer the lamp.
    surface = np.where(ahead, np.clip(inside * 2.2, 0, 1) * (1 - 0.25 * np.clip(along / reach, 0, 1)), 0)
    haze = np.where(ahead, inside * (0.1 + 0.3 * np.clip(1 - along / reach, 0, 1)), 0)
    halo = np.clip(1 - np.hypot(columns, rows * 1.3) / 2.2, 0, 1) * 0.5
    return surface.astype(np.float32), np.maximum(haze, halo).astype(np.float32)


FLAG_FLOOD_SURFACE, FLAG_FLOOD_HAZE = flag_flood_masks()
FLAG_FLOOD_TINT = np.array(FLAG_FLOOD_LIGHT, dtype=np.float32) / 255
FLAG_FLOOD_FIXTURE_COLUMNS, FLAG_FLOOD_FIXTURE_ROWS = (np.array(axis) for axis in zip(*FLAG_FLOOD_HOUSING, FLAG_FLOOD_LENS))
FLAG_CLOTH = np.array([[FLAG_COLORS[char] for char in line] for line in FLAG_ROWS], dtype=np.float32)
FLAG_CLOTH_ROWS = FLAG_TOP + np.arange(len(FLAG_ROWS))[:, None]
FLAG_CLOTH_COLUMNS = np.arange(len(FLAG_ROWS[0]))
# The pole from its gold finial down to the ground.
FLAG_STAFF_ROWS = np.arange(FLAG_TOP - 1, FLAG_GROUND + 1)
FLAG_STAFF = np.array([FLAG_FINIAL, *[FLAG_POLE] * (len(FLAG_STAFF_ROWS) - 1)], dtype=np.float32)


def draw_flag(image: Image.Image, palette: Palette, wind: float, elapsed: float, flood: float = 0.0):
    """A big American flag rippling on a pole beside the hut, floodlit from the ground after dark."""
    illumination = min(1.0, max(palette.leaf_light) / max(DAY.leaf_light))

    def lit(colors: np.ndarray, rows: np.ndarray, columns: np.ndarray) -> np.ndarray:
        light = np.minimum(1.0, illumination + (flood * FLAG_FLOOD_SURFACE[rows, columns])[..., None] * FLAG_FLOOD_TINT)
        return colors * light

    breeze = 0.6 + min(wind, 25) / 25
    speed = 3.5 + min(wind, 25) * 0.15
    phase = FLAG_CLOTH_COLUMNS * 0.75 - elapsed * speed
    # Ripples grow away from the hoist; their slopes catch more or less light.
    lift = np.round(breeze * np.sin(phase) * FLAG_CLOTH_COLUMNS / 12).astype(int)
    shade = 1 + 0.2 * np.cos(phase) * np.minimum(1, FLAG_CLOTH_COLUMNS / 3)
    rows = FLAG_CLOTH_ROWS + lift
    columns = np.broadcast_to(FLAG_POLE_X + 1 + FLAG_CLOTH_COLUMNS, rows.shape)
    pixels = np.array(image)
    pixels[FLAG_STAFF_ROWS, FLAG_POLE_X] = np.round(np.minimum(255, lit(FLAG_STAFF, FLAG_STAFF_ROWS, np.full_like(FLAG_STAFF_ROWS, FLAG_POLE_X))))
    pixels[FLAG_FLOOD_FIXTURE_ROWS, FLAG_FLOOD_FIXTURE_COLUMNS] = palette.roof
    pixels[rows, columns] = np.round(np.minimum(255, lit(FLAG_CLOTH, rows, columns) * shade[:, None]))
    image.paste(Image.fromarray(pixels, "RGB"))


def flag_flood_level(environment: "OutsideEnvironment") -> float:
    """The floodlight comes on at LAMP_ALTITUDE, warming up like the yard lamp, and burns until sunrise."""
    altitude = environment.sun_altitude
    if altitude is None or not (altitude < LAMP_ALTITUDE or environment.before_sunrise):
        return 0.0
    since = environment.since_lights_on
    return min(1.0, since / LAMP_WARMUP_SECONDS) if since is not None and 0 <= since < LAMP_WARMUP_SECONDS else 1.0


def draw_flag_flood(image: Image.Image, level: float) -> Image.Image:
    """The floodlight's faint beam through the night air and the glow of its lens."""
    pixels = np.asarray(image, dtype=np.float32)
    pixels = pixels + (np.array(FLAG_FLOOD_LIGHT, dtype=np.float32) - pixels) * (FLAG_FLOOD_HAZE * level)[..., None]
    lit = Image.fromarray(np.round(pixels).astype(np.uint8), "RGB")
    lit.putpixel(FLAG_FLOOD_LENS, mix(image.getpixel(FLAG_FLOOD_LENS), FLAG_FLOOD_GLOW, level))
    return lit


# A cartoon cannon left of the tree fires salutes: a fuse that sputters down to the breech, a blinding blast, a ball
# that streaks out of frame, and a shower of embers that smolder on the ground.
CANNON_MUZZLE_X = 90
CANNON_GROUND = 29
# Barrel elevation as rise per pixel; the ball leaves along it.
CANNON_SLOPE = 0.8
CANNON_BARREL_LENGTH = 11
CANNON_BARREL_RADIUS = 1.6
CANNON_MUZZLE_SWELL = 0.4
# The wheel's hub, as (distance along the barrel, offset below it).
CANNON_HUB = (9.5, 2.4)
CANNON_WHEEL = ("..www..", ".wdwdw.", "wddwddw", "wwwowww", "wddwddw", ".wdwdw.", "..www..")
CANNON_TRAIL_LENGTH = 7
CANNON_COLORS = {"O": (14, 14, 18), "R": (96, 98, 112), "H": (150, 154, 170), "K": (58, 60, 70), "k": (26, 27, 32), "b": (230, 184, 64), "w": (146, 104, 62), "d": (66, 44, 28), "o": (230, 184, 64), "C": (120, 84, 50)}
CANNON_SLOT_SECONDS = 14
CANNON_FIRE_CHANCE = 0.8
# Blast, flight, embers and smoke; a shot, with the fuse burning before it, never crosses its slot.
CANNON_SHOT_SECONDS = 6.0
# The fuse burns down for this long before the cannon fires, so the blast can be seen coming.
CANNON_FUSE_SECONDS = 2.5
# Its sparks flare up over the last moments before the blast.
CANNON_FUSE_FLARE_SECONDS = 0.6
# The wick curls up and back from the touch hole, listed from the hole to its tip.
CANNON_FUSE = ((0, 0), (0, -1), (1, -2), (2, -2))
CANNON_FUSE_COLOR = (170, 140, 92)
CANNON_FUSE_SPARKS = 7
CANNON_RECOIL_SECONDS = 0.45
# Px/s along the barrel; the ball clears the top of the frame in about a third of a second.
CANNON_BALL_SPEED = 110
CANNON_BALL = (40, 40, 46)
CANNON_BALL_SHINE = (150, 152, 166)
# After dark the red-hot ball still shows against the sky.
CANNON_BALL_HOT = (255, 120, 40)
CANNON_SMOKE = (226, 226, 228)
CANNON_SMOKE_SECONDS = 4.0
# Smoke puffs: (angle from the barrel in radians, reach in px, final radius in px).
CANNON_PUFFS = ((0.0, 7.5, 3.4), (-0.45, 5.5, 2.8), (0.45, 5.5, 2.8), (-0.9, 3.5, 2.4), (0.9, 3.5, 2.4), (0.2, 2.0, 2.2), (-0.2, 9.5, 2.4))
CANNON_FLASH_SECONDS = 0.9
# Decay time constant of the blast's light.
CANNON_FLASH_DECAY = 0.2
# A ring of fire bursts out from the muzzle at this many px/s and is gone after CANNON_SHOCK_SECONDS.
CANNON_SHOCK_SPEED = 70
CANNON_SHOCK_SECONDS = 0.35
FLASH_CORE = (255, 252, 230)
FLASH_FIRE = (255, 196, 60)
FLASH_TIP = (255, 110, 30)
CANNON_EMBERS = 36
CANNON_EMBER_GRAVITY = 14
CANNON_EMBER_DRAG = 1.6
# Embers that land settle on the meadow at this row and smolder; those over the pond go out.
CANNON_EMBER_GROUND = 27
CANNON_MUZZLE_SMOLDER_SECONDS = 1.5
EMBER_HOT = np.array((255, 236, 170), dtype=np.float32) / 255
EMBER_WARM = np.array((255, 130, 30), dtype=np.float32) / 255
EMBER_COOL = np.array((190, 34, 8), dtype=np.float32) / 255


def cannon_sprite() -> tuple[dict[tuple[int, int], str], tuple[float, float], tuple[float, float]]:
    """Absolute pixels -> material key, the muzzle's center, and the unit vector from the muzzle back to the breech."""
    ux, uy = 1 / math.hypot(1, CANNON_SLOPE), CANNON_SLOPE / math.hypot(1, CANNON_SLOPE)
    length, radius = CANNON_BARREL_LENGTH, CANNON_BARREL_RADIUS
    barrel = {}
    for y in range(-4, length + 4):
        for x in range(-4, length + 4):
            along, below = x * ux + y * uy, -x * uy + y * ux
            reach = radius + (CANNON_MUZZLE_SWELL if along < 1.6 else 0)
            if -0.5 <= along <= length and abs(below) <= reach:
                barrel[(x, y)] = "R" if along < 1 else "H" if below < -reach * 0.35 else "k" if below > reach * 0.4 else "K"
    barrel[(round((length + 0.9) * ux), round((length + 0.9) * uy))] = "b"
    hub_along, hub_below = CANNON_HUB
    hub = (round(hub_along * ux - hub_below * uy), round(hub_along * uy + hub_below * ux))
    ground = hub[1] + len(CANNON_WHEEL) // 2
    sprite = {}
    # The carriage's trail runs from the axle back to the ground, two pixels thick.
    for step in range(CANNON_TRAIL_LENGTH * 4 + 1):
        x = hub[0] + step / 4
        y = round(hub[1] + (ground - hub[1]) * step / (CANNON_TRAIL_LENGTH * 4))
        sprite[(round(x), y)] = sprite[(round(x), y - 1)] = "C"
    # A dark outline keeps the barrel readable against the hills.
    for x, y in barrel:
        for point in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)):
            if point not in barrel:
                sprite[point] = "O"
    sprite.update(barrel)
    for row, line in enumerate(CANNON_WHEEL):
        for column, key in enumerate(line):
            if key != ".":
                sprite[(hub[0] - len(line) // 2 + column, hub[1] - len(CANNON_WHEEL) // 2 + row)] = key
    shift_x, shift_y = CANNON_MUZZLE_X, CANNON_GROUND - ground
    return {(x + shift_x, y + shift_y): key for (x, y), key in sprite.items()}, (float(shift_x), float(shift_y)), (ux, uy)


CANNON_PIXELS, CANNON_MUZZLE, CANNON_AXIS = cannon_sprite()
CANNON_GROUPS = {key: [point for point, value in CANNON_PIXELS.items() if value == key] for key in CANNON_COLORS}
# The ball leaves just past the muzzle, along the barrel.
CANNON_LAUNCH = (CANNON_MUZZLE[0] - CANNON_AXIS[0], CANNON_MUZZLE[1] - CANNON_AXIS[1])


def cannon_fuse_pixels() -> tuple[tuple[int, int], ...]:
    """The wick's pixels, from the touch hole on top of the breech out to its tip."""
    ux, uy = CANNON_AXIS
    along, above = CANNON_BARREL_LENGTH - 2, CANNON_BARREL_RADIUS + 1
    # (uy, -ux) points up, off the barrel's top.
    hole = (round(CANNON_MUZZLE[0] + ux * along + uy * above), round(CANNON_MUZZLE[1] + uy * along - ux * above))
    return tuple((hole[0] + dx, hole[1] + dy) for dx, dy in CANNON_FUSE)


CANNON_FUSE_PIXELS = cannon_fuse_pixels()


@dataclass(frozen=True)
class CannonShot:
    slot: int
    fire: float


def cannon_shot(slot: int, seed: int) -> CannonShot | None:
    if unit_hash(seed, slot, 401) >= CANNON_FIRE_CHANCE:
        return None
    return CannonShot(slot, slot * CANNON_SLOT_SECONDS + CANNON_FUSE_SECONDS + unit_hash(seed, slot, 402) * (CANNON_SLOT_SECONDS - CANNON_SHOT_SECONDS - CANNON_FUSE_SECONDS))


def cannon_state(elapsed: float, seed: int) -> tuple[CannonShot, float] | None:
    """The shot under way and seconds since it fired (negative while the fuse burns), or None between shots."""
    shot = cannon_shot(math.floor(elapsed / CANNON_SLOT_SECONDS), seed)
    if shot is None or not -CANNON_FUSE_SECONDS <= elapsed - shot.fire < CANNON_SHOT_SECONDS:
        return None
    return shot, elapsed - shot.fire


def cannon_fuse_left(state: tuple[CannonShot, float] | None) -> float:
    """How much of the wick is left, 1 when it is unlit; it is gone once the cannon fires and is replaced after the shot."""
    if state is None:
        return 1.0
    return max(0.0, -state[1] / CANNON_FUSE_SECONDS)


def draw_cannon(image: Image.Image, palette: Palette, state: tuple[CannonShot, float] | None):
    """The cannon itself, jumping back a pixel as it fires."""
    illumination = min(1.0, max(palette.leaf_light) / max(DAY.leaf_light))
    recoil = 1 if state is not None and 0 <= state[1] < CANNON_RECOIL_SECONDS else 0
    d = ImageDraw.Draw(image)
    for key, points in CANNON_GROUPS.items():
        color = tuple(round(value * (0.25 + 0.75 * illumination)) for value in CANNON_COLORS[key])
        d.point([(x + recoil, y) for x, y in points], fill=color)
    left = cannon_fuse_left(state)
    if left > 0:
        wick = CANNON_FUSE_PIXELS[: math.ceil(left * len(CANNON_FUSE_PIXELS))]
        d.point(wick, fill=tuple(round(value * (0.25 + 0.75 * illumination)) for value in CANNON_FUSE_COLOR))


def draw_cannon_smoke(image: Image.Image, palette: Palette, state: tuple[CannonShot, float] | None, wind: float) -> Image.Image:
    """The blast's billowing smoke."""
    if state is None or state[1] < 0:
        return image
    _, age = state
    illumination = min(1.0, max(palette.leaf_light) / max(DAY.leaf_light))
    if age < CANNON_SMOKE_SECONDS:
        smoke = Image.new("RGBA", (WIDTH, HEIGHT))
        sd = ImageDraw.Draw(smoke)
        gray = tuple(round(value * (0.25 + 0.75 * illumination)) for value in CANNON_SMOKE)
        # The puffs are lit orange by the blast for an instant.
        color = mix(gray, FLASH_FIRE, max(0.0, 1 - age / 0.25) * 0.7)
        heading = math.atan2(-CANNON_AXIS[1], -CANNON_AXIS[0])
        burst = 1 - math.exp(-age / 0.3)
        opacity = 0.85 * (1 - age / CANNON_SMOKE_SECONDS) ** 1.5
        for angle, reach, radius in CANNON_PUFFS:
            x = CANNON_LAUNCH[0] + math.cos(heading + angle) * reach * burst + min(wind, 25) * age * SMOKE_WIND_DRIFT
            y = CANNON_LAUNCH[1] + math.sin(heading + angle) * reach * burst - age * 0.8
            r = 0.8 + (radius - 0.8) * (1 - math.exp(-age / 0.5))
            sd.ellipse((x - r, y - r, x + r, y + r), fill=(*color, round(255 * opacity)))
        image = Image.alpha_composite(image.convert("RGBA"), smoke).convert("RGB")
    return image


def draw_cannon_ball(image: Image.Image, palette: Palette, state: tuple[CannonShot, float] | None, night: float):
    """The ball bursting out of the blast and streaking out of frame; drawn over the blast's light so the flash
    cannot hide it."""
    if state is None or state[1] < 0:
        return
    age = state[1]
    illumination = min(1.0, max(palette.leaf_light) / max(DAY.leaf_light))
    travel = age * CANNON_BALL_SPEED
    x, y = CANNON_LAUNCH[0] - CANNON_AXIS[0] * travel, CANNON_LAUNCH[1] - CANNON_AXIS[1] * travel
    if x < -2 or y < -2:
        return
    d = ImageDraw.Draw(image)
    ball = mix(tuple(round(value * (0.5 + 0.5 * illumination)) for value in CANNON_BALL), CANNON_BALL_HOT, 0.75 * night)
    shine = mix(tuple(round(value * (0.4 + 0.6 * illumination)) for value in CANNON_BALL_SHINE), FLASH_CORE, 0.6 * night)
    # A smear behind the ball, about one frame long, sells its speed; it leaves no lasting path.
    for back, opacity in ((5.0, 0.15), (3.5, 0.3), (2.0, 0.5)):
        if travel > back:
            px, py = round(x + CANNON_AXIS[0] * back), round(y + CANNON_AXIS[1] * back)
            for point in ((px, py), (px + 1, py), (px, py + 1)):
                if 0 <= point[0] < WIDTH and 0 <= point[1] < HEIGHT:
                    d.point(point, fill=mix(image.getpixel(point), ball, opacity))
    # A round 3x3 ball: half-blended corners, and a glint near its top.
    bx, by = round(x), round(y)
    for dy in (-1, 0, 1):
        for dx in (-1, 0, 1):
            point = (bx + dx, by + dy)
            if 0 <= point[0] < WIDTH and 0 <= point[1] < HEIGHT:
                color = shine if (dx, dy) == (0, -1) else ball
                d.point(point, fill=mix(image.getpixel(point), color, 0.55 if dx and dy else 1.0))


def cannon_flash_rays() -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """A cartoon starburst: spiky rays, longest along the barrel, as (along, x, y, color) samples from the muzzle."""
    heading = math.atan2(-CANNON_AXIS[1], -CANNON_AXIS[0])
    alongs, xs, ys, colors = [], [], [], []
    for ray in range(12):
        angle = heading + ray * 2 * math.pi / 12
        forward = math.cos(angle - heading)
        length = 4.5 + 4.5 * max(0.0, forward) + 7 * max(0.0, forward) ** 6 + (2.0 if ray % 2 else 0)
        for step in np.arange(0, length + 0.01, 0.5):
            fraction = step / length
            alongs.append(fraction)
            xs.append(math.cos(angle) * step)
            ys.append(math.sin(angle) * step)
            colors.append(FLASH_CORE if fraction < 0.35 else FLASH_FIRE if fraction < 0.75 else FLASH_TIP)
    # A solid white-hot ball of fire at the heart of the burst.
    for dy in range(-3, 4):
        for dx in range(-3, 4):
            if dx * dx + dy * dy <= 9:
                alongs.append(0.0)
                xs.append(float(dx))
                ys.append(float(dy))
                colors.append(FLASH_CORE)
    return np.array(alongs, dtype=np.float32), np.array(xs, dtype=np.float32), np.array(ys, dtype=np.float32), np.array(colors, dtype=np.float32) / 255


CANNON_FLASH_RAYS = cannon_flash_rays()
CANNON_FLASH_DISTANCE = (FIREWORK_X - CANNON_LAUNCH[0]) ** 2 + (FIREWORK_Y - CANNON_LAUNCH[1]) ** 2
CANNON_FLASH_GLOW = np.exp(-CANNON_FLASH_DISTANCE / (2 * 14.0**2))[..., None] * (np.array(FLASH_FIRE, dtype=np.float32) / 255)
# The blast floods the right side of the scene with light, by day as well as by night.
CANNON_FLASH_WASH = np.exp(-CANNON_FLASH_DISTANCE / (2 * 36.0**2))[..., None] * (np.array((255, 214, 150), dtype=np.float32) / 255)


@lru_cache(maxsize=4)
def cannon_embers(slot: int, seed: int) -> tuple[np.ndarray, ...]:
    """Each shot's burning embers: (heading cos, heading sin, speed px/s, lifetime s, flicker salt)."""
    rng = random.Random(seed * 7919 + slot * 104729 + 17)
    heading = math.atan2(-CANNON_AXIS[1], -CANNON_AXIS[0])
    embers = []
    for _ in range(CANNON_EMBERS):
        angle = heading + rng.gauss(0, 0.7)
        embers.append((math.cos(angle), math.sin(angle), rng.uniform(6, 32), rng.uniform(1.4, 3.6), rng.randrange(2**20)))
    return tuple(np.array(values, dtype=np.float32 if index < 4 else np.int64) for index, values in enumerate(zip(*embers)))


def cannon_light(state: tuple[CannonShot, float] | None, night: float, wind: float, seed: int) -> np.ndarray | None:
    """The fuse's sputtering sparks; then the muzzle blast's blinding starburst and ring of fire, and embers that drift
    down, cool from yellow to red and smolder where they land, as emitted light."""
    if state is None:
        return None
    shot, age = state
    light = np.zeros((HEIGHT, WIDTH, 3), dtype=np.float32)
    if age < 0:
        return cannon_fuse_light(light, age, seed)
    if age < CANNON_FLASH_SECONDS:
        strength = math.exp(-age / CANNON_FLASH_DECAY)
        grow = min(1.0, 0.45 + age / 0.05)
        light += CANNON_FLASH_GLOW * (strength * (0.7 + 0.5 * night)) + CANNON_FLASH_WASH * (strength * (0.55 + 0.25 * night))
        alongs, xs, ys, colors = CANNON_FLASH_RAYS
        splat(light, CANNON_LAUNCH[0] + xs * grow, CANNON_LAUNCH[1] + ys * grow, colors, strength * 1.8 * (1 - 0.4 * alongs) * (alongs <= grow))
    if age < CANNON_SHOCK_SECONDS:
        radius = 3 + age * CANNON_SHOCK_SPEED
        angles = np.linspace(0, math.tau, max(24, round(radius * 7)), endpoint=False, dtype=np.float32)
        fade = 1 - age / CANNON_SHOCK_SECONDS
        color = (np.array(FLASH_FIRE, dtype=np.float32) + (np.array(FLASH_CORE, dtype=np.float32) - np.array(FLASH_FIRE, dtype=np.float32)) * fade) / 255
        splat(light, CANNON_LAUNCH[0] + np.cos(angles) * radius, CANNON_LAUNCH[1] + np.sin(angles) * radius * 0.8, np.tile(color, (len(angles), 1)), np.full(len(angles), 0.5 * fade, dtype=np.float32))
    if age < CANNON_MUZZLE_SMOLDER_SECONDS:
        smolder = 1 - age / CANNON_MUZZLE_SMOLDER_SECONDS
        splat(light, np.array([CANNON_MUZZLE[0] - 0.5]), np.array([CANNON_MUZZLE[1]]), (EMBER_COOL + (EMBER_WARM - EMBER_COOL) * smolder)[None], np.array([0.7 * smolder]))
    cos, sin, speed, life, salt = cannon_embers(shot.slot, seed)
    heat = np.clip(1 - age / life, 0, 1)
    travel = speed / CANNON_EMBER_DRAG * (1 - math.exp(-CANNON_EMBER_DRAG * age))
    xs = CANNON_LAUNCH[0] + cos * travel + min(wind, 25) * SMOKE_WIND_DRIFT * 0.5 * age
    ys = CANNON_LAUNCH[1] + sin * travel + 0.5 * CANNON_EMBER_GRAVITY * age * age
    landed = ys >= CANNON_EMBER_GROUND
    ys = np.minimum(ys, CANNON_EMBER_GROUND)
    columns = np.clip(np.rint(xs).astype(int), 0, WIDTH - 1)
    # Embers that drop into the pond hiss out; the rest glow on in the grass.
    doused = landed & WATER[CANNON_EMBER_GROUND, columns]
    flicker = 0.55 + 0.45 * np.array([unit_hash(int(value), math.floor(age * 12)) for value in salt], dtype=np.float32)
    weights = (0.25 + 0.75 * heat) * flicker * (heat > 0) * ~doused * np.where(landed, 0.8, 1.0)
    colors = np.where((heat > 0.6)[:, None], EMBER_WARM + (EMBER_HOT - EMBER_WARM) * ((heat - 0.6) / 0.4)[:, None], EMBER_COOL + (EMBER_WARM - EMBER_COOL) * (heat / 0.6)[:, None])
    splat(light, xs, ys, colors, weights.astype(np.float32))
    return light if light.any() else None


def cannon_fuse_light(light: np.ndarray, age: float, seed: int) -> np.ndarray:
    """The lit fuse: a white-hot point at the end of the wick throwing sparks, which flare up just before the blast."""
    left = -age / CANNON_FUSE_SECONDS
    # The burning point creeps from the wick's tip down to the touch hole.
    position = left * (len(CANNON_FUSE_PIXELS) - 1)
    low = CANNON_FUSE_PIXELS[math.floor(position)]
    high = CANNON_FUSE_PIXELS[min(len(CANNON_FUSE_PIXELS) - 1, math.floor(position) + 1)]
    fraction = position - math.floor(position)
    x, y = low[0] + (high[0] - low[0]) * fraction, low[1] + (high[1] - low[1]) * fraction
    flare = 1 + 1.5 * max(0.0, 1 - -age / CANNON_FUSE_FLARE_SECONDS)
    frame = math.floor(age * 15)
    glow = np.exp(-((FIREWORK_X - x) ** 2 + (FIREWORK_Y - y) ** 2) / (2 * 2.5**2))[..., None]
    light += glow * (np.array(FLASH_FIRE, dtype=np.float32) / 255 * 0.25 * flare)
    count = round(CANNON_FUSE_SPARKS * flare)
    angles = np.array([unit_hash(seed, frame, 411, index) for index in range(count)], dtype=np.float32) * math.tau
    reach = np.array([unit_hash(seed, frame, 412, index) for index in range(count)], dtype=np.float32) * (1.5 + flare)
    # Sparks spray mostly upward.
    xs = x + np.cos(angles) * reach
    ys = y - np.abs(np.sin(angles)) * reach
    colors = np.tile(np.array(FLASH_FIRE, dtype=np.float32) / 255, (count, 1))
    splat(light, xs, ys, colors, np.full(count, 0.8, dtype=np.float32))
    splat(light, np.array([x]), np.array([y]), np.array([FLASH_CORE], dtype=np.float32) / 255, np.array([1.0], dtype=np.float32))
    return light


# Ground fountains on the pond's far bank, red, white and blue: they burn in turns while the fireworks fly, and all
# together through each finale. (column, spark color)
FOUNTAINS = ((58, (255, 52, 44)), (66, (255, 240, 214)), (74, (70, 140, 255)))
FOUNTAIN_ROW = 24
FOUNTAIN_HEIGHT = 8
FOUNTAIN_GRAVITY = 30
FOUNTAIN_SPARKS = 40
FOUNTAIN_SLOT_SECONDS = 12
FOUNTAIN_CHANCE = 0.6
FOUNTAIN_BURN = (5, 9)
FOUNTAIN_IGNITE_SECONDS = 0.5
FOUNTAIN_DIE_SECONDS = 1.0
FOUNTAIN_HOT = np.array((255, 250, 225), dtype=np.float32) / 255


def fountain_sparks() -> dict[str, np.ndarray]:
    """Every fountain's fixed spark streams in one flat table, each spark listed twice: itself and a dimmer point
    trailing it."""
    columns: dict[str, list] = {name: [] for name in ("owner", "x", "phase", "life", "sin", "cos", "speed", "tint", "spark")}
    for index, (x, color) in enumerate(FOUNTAINS):
        rng = random.Random(7301 + index * 31)
        for spark in range(FOUNTAIN_SPARKS):
            angle = rng.uniform(-0.5, 0.5)
            values = {"owner": index, "x": x, "phase": rng.random(), "life": rng.uniform(0.9, 1.5), "sin": math.sin(angle), "cos": math.cos(angle), "speed": rng.uniform(0.8, 1.02), "tint": np.array(color) / 255, "spark": index * FOUNTAIN_SPARKS + spark}
            for name, value in values.items():
                columns[name].append(value)
    table = {name: np.array(values * 2, dtype=np.int64 if name in ("owner", "spark") else np.float32) for name, values in columns.items()}
    count = len(FOUNTAINS) * FOUNTAIN_SPARKS
    table["back"] = np.repeat(np.array((0.0, 0.04), dtype=np.float32), count)
    table["streak"] = np.repeat(np.array((1.0, 0.45), dtype=np.float32), count)
    return table


FOUNTAIN_SPARK_TABLE = fountain_sparks()
FOUNTAIN_MOUTHS = np.array([x for x, _ in FOUNTAINS], dtype=np.float32)
# Each fountain's glow on the bank, kept to a small box around its base: (columns, glow) within FOUNTAIN_GLOW_ROWS.
FOUNTAIN_GLOW_ROWS = slice(FOUNTAIN_ROW - 7, FOUNTAIN_ROW + 6)
FOUNTAIN_GLOWS = tuple((slice(x - 9, x + 10), (np.exp(-((FIREWORK_X - x) ** 2 + ((FIREWORK_Y - FOUNTAIN_ROW) * 1.6) ** 2) / (2 * 3.0**2))[..., None] * (np.array(color, dtype=np.float32) / 255 * 0.5 + 0.5))[FOUNTAIN_GLOW_ROWS, x - 9 : x + 10]) for x, color in FOUNTAINS)


def burn_window(t: float, start: float, end: float) -> float:
    """0..1 for a fountain lit at `start` and spent at `end`: it flares up, then sputters out."""
    if t < start or t >= end + FOUNTAIN_DIE_SECONDS:
        return 0.0
    return min(1.0, (t - start) / FOUNTAIN_IGNITE_SECONDS, 1 - (t - end) / FOUNTAIN_DIE_SECONDS)


def fountain_level(index: int, elapsed: float, seed: int) -> float:
    cycle = elapsed % FIREWORK_FINALE_PERIOD
    finale = FIREWORK_FINALE_PERIOD - FIREWORK_FINALE_SECONDS - 1
    level = max(burn_window(cycle, finale, FIREWORK_FINALE_PERIOD), burn_window(cycle + FIREWORK_FINALE_PERIOD, finale, FIREWORK_FINALE_PERIOD))
    slot = math.floor(elapsed / FOUNTAIN_SLOT_SECONDS)
    if unit_hash(seed, slot, index, 501) < FOUNTAIN_CHANCE:
        burn = FOUNTAIN_BURN[0] + unit_hash(seed, slot, index, 502) * (FOUNTAIN_BURN[1] - FOUNTAIN_BURN[0])
        start = slot * FOUNTAIN_SLOT_SECONDS + unit_hash(seed, slot, index, 503) * (FOUNTAIN_SLOT_SECONDS - burn - FOUNTAIN_DIE_SECONDS)
        level = max(level, burn_window(elapsed, start, start + burn))
    return level


def draw_fountain_tubes(image: Image.Image, palette: Palette):
    d = ImageDraw.Draw(image)
    for x, _ in FOUNTAINS:
        d.point(((x, FOUNTAIN_ROW), (x, FOUNTAIN_ROW + 1)), fill=palette.roof)


def fountain_light(elapsed: float, seed: int, night: float) -> np.ndarray | None:
    """Sparks gushing up from each lit fountain and falling back, as emitted light."""
    levels = np.array([fountain_level(index, elapsed, seed) for index in range(len(FOUNTAINS))], dtype=np.float32)
    if not levels.any():
        return None
    light = np.zeros((HEIGHT, WIDTH, 3), dtype=np.float32)
    sparks = FOUNTAIN_SPARK_TABLE
    level = levels[sparks["owner"]]
    # Fountains flare up to full height as they ignite and shrink as they sputter out.
    speed = sparks["speed"] * math.sqrt(2 * FOUNTAIN_GRAVITY * FOUNTAIN_HEIGHT) * (0.35 + 0.65 * level)
    life = sparks["life"]
    age = (elapsed / life + sparks["phase"]) % 1 * life - sparks["back"]
    xs = sparks["x"] + sparks["sin"] * speed * age
    ys = FOUNTAIN_ROW - sparks["cos"] * speed * age + 0.5 * FOUNTAIN_GRAVITY * age * age
    # Sparks crackle on and off, a different set each tick.
    crackle = 0.35 + 0.65 * (np.modf(np.sin(sparks["spark"] * 12.9898 + math.floor(elapsed * 15) * 78.233) * 43758.5453)[0] ** 2 > 0.1)
    colors = np.where((age < 0.08)[:, None], FOUNTAIN_HOT, sparks["tint"])
    weights = level * sparks["streak"] * crackle * np.clip(1 - age / life, 0, 1) ** 1.2 * (age >= 0) * (ys <= FOUNTAIN_ROW)
    # The white-hot mouth of each tube.
    splat(light, np.concatenate((xs, FOUNTAIN_MOUTHS)), np.concatenate((ys, np.full(len(FOUNTAINS), FOUNTAIN_ROW, dtype=np.float32))), np.vstack((colors, np.tile(FOUNTAIN_HOT, (len(FOUNTAINS), 1)))), np.concatenate((weights, levels)))
    for (columns, glow), lit in zip(FOUNTAIN_GLOWS, levels):
        if lit > 0:
            light[FOUNTAIN_GLOW_ROWS, columns] += glow * (lit * (0.12 + 0.3 * night))
    return light


HALLOWEEN = "halloween"
# The jack-o'-lanterns sit out and glow all October; only on Halloween does one now and then roll away.
PUMPKINS = "pumpkins"
# The night sky turns a bruised violet as dusk deepens.
HALLOWEEN_SKY_TOP = (34, 10, 54)
HALLOWEEN_SKY_MIDDLE = (60, 26, 78)
# Ground mist: two noise layers drifting in opposite directions, (tile, px/s, weight).
HALLOWEEN_MIST_TOP = 15
HALLOWEEN_MIST_DEPTH = 9
HALLOWEEN_MIST_BREATH = 1.5
# The first row the mist can reach at the top of its breath.
HALLOWEEN_MIST_ROW = math.floor(HALLOWEEN_MIST_TOP - HALLOWEEN_MIST_BREATH)
HALLOWEEN_MIST_ROWS = np.arange(HALLOWEEN_MIST_ROW, HEIGHT, dtype=np.float32)[:, None]
# Tiles are doubled horizontally so a scrolled window is a plain slice.
HALLOWEEN_MIST_LAYERS = tuple((np.tile(periodic_noise(cell_x, cell_y, salt)[HALLOWEEN_MIST_ROW:], 2).astype(np.float32), speed, weight) for cell_x, cell_y, salt, speed, weight in ((32, 5, 61, 1.7, 0.6), (16, 3, 62, -2.6, 0.4)))
HALLOWEEN_MIST_DAY = (178, 188, 198)
HALLOWEEN_MIST_NIGHT = (98, 136, 126)
# Carved pumpkins facing the viewer: s stem, p rind, r rib shadow; e eyes and nose and m mouth glow with the candle inside.
JACK_SPRITES = {
    "big": ("....s....", "..prprp..", ".ppppppp.", "ppepppepp", "peepepeep", "pmmmmmmmp", "ppmpmpmpp", ".ppppppp."),
    "small": ("...s...", ".prprp.", "pepppep", "pppeppp", "pmmmmmp", ".pmpmp."),
}
# (center column, bottom row, size): two sit in the meadow and one beside the tree, clear of the hut and the cobweb.
JACK_O_LANTERNS = ((87, 31, "big"), (95, 31, "small"), (104, 31, "big"))
PUMPKIN_RIND = (240, 132, 26)
PUMPKIN_RIB = (170, 78, 16)
PUMPKIN_STEM = (84, 104, 40)
PUMPKIN_CARVED = (46, 16, 6)
CANDLE_FLAME = (255, 204, 70)
CANDLE_GLOW = (255, 136, 32)
# Now and then an end pumpkin rolls away along the ground, wraps around the screen and settles back upright in its
# spot: pumpkin index -> direction (-1 rolls left).
JACK_ROLLERS = {0: -1, 2: 1}
JACK_ROLL_SLOT_SECONDS = 60
JACK_ROLL_CHANCE = 0.5
# Average speed in px/s; each roll eases out of its spot and back into it.
JACK_ROLL_SPEED = 18
JACK_ROLL_STEPS = 16
# The candle gutters while the pumpkin tumbles.
JACK_ROLL_FLAME = 0.6
# The yard lamp burns all Halloween evening on a dying bulb: dim against daylight, it buzzes unsteadily the whole
# time and, during some slots, keeps cutting out at LAMP_FLICKER_RATE Hz.
LAMP_HALLOWEEN_DAYLIGHT = 0.3
LAMP_FLICKER_SLOT_SECONDS = 2.5
LAMP_FLICKER_CHANCE = 0.5
LAMP_FLICKER_RATE = 14
LAMP_DROPOUT_CHANCE = (0.08, 0.45)
LAMP_DROPOUT_LEVEL = 0.12
GHOST_SLOT_SECONDS = 20
GHOST_CHANCE = 0.95
# Peak speed (px/s) of a swoop; the ghost eases into and out of each one.
GHOST_PEAK_SPEED = (60, 85)
GHOST_HOVER_SECONDS = (1.6, 3.2)
GHOST_BOO_SECONDS = 0.8
GHOST_COLUMNS = (8, 120)
# Anchor rows keep the 7 px sprite below the corner labels and above the ground.
GHOST_ROWS = (10, 21)
GHOST_TRAIL = 4
GHOST_TRAIL_SPACING = 0.04
GHOST_OPACITY = 0.88
GHOST_WHITE = (236, 246, 255)
GHOST_EYES = (12, 6, 24)
GHOST_GLOW = (120, 255, 190)
# Facing right, anchored on the center pixel: w sheet, k eyes and mouth. Each pose has two tail frames.
GHOST_BODIES = {
    "hover": ("..www..", ".wwwww.", ".wkwkw.", ".wwwww.", "wwwkwww", ".wwwww."),
    "fly": ("...www.", "..wwwww", "..wwkwk", ".wwwwww", "wwwwwkw", "wwwww.."),
    "boo": ("..www..", "wwwwwww", "wwkwkww", ".wwwww.", ".wkkkw.", ".wwkww."),
}
GHOST_TAILS = {"hover": ("ww.w.ww", ".w.w.w."), "fly": ("w.w....", ".w.w..."), "boo": ("ww.w.ww", ".w.w.w.")}
# A cobweb strung between the tree's right limb, its low spur, the trunk and the ground: radials run clockwise from
# the hub to anchors under the spur, the spur tip, the open air, the ground (three), the trunk and the limb.
COBWEB_HUB = (119, 24)
COBWEB_RADIALS = ((119, 20), (123, 20), (126, 23), (124, 28), (119, 28), (114, 28), (112, 25), (115, 20))
# Radials start this far out, leaving the open free zone around the hub that keeps it from reading as a blob.
COBWEB_FREE_ZONE = 2
# One ring at this radius; at 1 px a smaller ring merges into the radials and more rings fill the web in solid.
COBWEB_RING = 4
# Guy lines tie the radial that ends in the air to the spur tip and to the ground.
COBWEB_GUYS = (((126, 23), (121, 19)), ((126, 23), (127, 28)))
COBWEB_SILK = (212, 220, 232)
COBWEB_OPACITY = {"radial": 0.8, "ring": 0.65, "guy": 0.6}
COBWEB_NIGHT_FADE = 0.25
COBWEB_DEW = (240, 248, 255)
COBWEB_DEW_DROPS = 5
# The web's resident, waiting on the ring below and right of the hub: l legs, b body.
COBWEB_SPIDER = ("l.l", ".b.", "l.l")
SHADOW_SLOT_SECONDS = 45
SHADOW_CHANCE = 0.85
# Where the figure lurks, (center column, feet row): between the conifer and the lamp, past the fence's end, and on
# the pond's far shore. It glides only between neighbouring spots right of the hut, so it never crosses in front of it.
SHADOW_SPOTS = ((9, 26), (46, 27), (61, 25), (76, 25))
SHADOW_GLIDES = {1: (2,), 2: (1, 3), 3: (2,)}
SHADOW_GLIDE_SPEED = 2.5
SHADOW_FADE_SECONDS = 2.0
SHADOW_LOOK_SECONDS = (1.6, 2.8)
SHADOW_EYE_FADE_SECONDS = 0.25
SHADOW_COLOR = (12, 8, 16)
SHADOW_OPACITY = 0.9
SHADOW_HEM_OPACITY = 0.55
SHADOW_EYES = (255, 34, 20)
# A hooded figure seen from behind, and turned to look back: s shadow, r eyes. Its ragged hem has two frames.
SHADOW_BODIES = {
    "away": ("..s..", ".sss.", ".sss.", ".sss.", "sssss", "sssss", "sssss", "sssss", "sssss", "sssss"),
    "toward": ("..s..", ".sss.", ".rsr.", ".sss.", "sssss", "sssss", "sssss", "sssss", "sssss", "sssss"),
}
SHADOW_HEMS = ("s.s.s", ".s.s.")
SPIDER_SLOT_SECONDS = 40
SPIDER_CHANCE = 0.8
# The silk hangs from above the frame into the open sky between the hut and the mountain.
SPIDER_COLUMNS = (46, 56)
# Rows of the abdomen's top while hanging; the legs then end above the hills.
SPIDER_REST_ROWS = (9, 12)
SPIDER_DROP_SECONDS = 0.6
SPIDER_HANG_SECONDS = (12, 22)
SPIDER_CLIMB_SPEED = 5
SPIDER_LUNGE_SECONDS = 0.7
SPIDER_LUNGE_DEPTH = 4
SPIDER_COLORS = {"b": (82, 70, 102), "l": (126, 114, 148), "c": (98, 86, 118), "h": (230, 28, 28), "r": (255, 36, 24), "f": (186, 182, 196)}
SPIDER_SILK = (200, 206, 220)
# A black widow hanging head down, anchored where the silk meets the abdomen: l legs, b abdomen, h hourglass,
# c head, r eyes, f fangs.
SPIDER_SPRITES = {
    "spread": ("l.....bbb.....l", ".l...bbbbb...l.", "..l.bbhhhbb.l..", "...lbbbhbbbl...", "llllbbhhhbbllll", "....l.bbb.l....", "...l.lcccl.l...", "..l.l.rcr.l.l..", ".l..l.f.f.l..l.", "l...l.....l...l"),
    "flex": ("......bbb......", "l....bbbbb....l", ".l..bbhhhbb..l.", "..llbbbhbbbll..", "....bbhhhbb....", "lllll.bbb.lllll", "....llcccll....", "...l..rcr..l...", "..l...f.f...l..", ".l...........l."),
    "climb": ("..l...bbb...l..", "...l.bbbbb.l...", "....bbhhhbb....", "..llbbbhbbbll..", ".l..bbhhhbb..l.", "l..l..bbb..l..l", "..l..lcccl..l..", ".l..l.rcr.l..l.", "....l.f.f.l....", "...l.......l..."),
}
SPIDER_HEIGHT = len(SPIDER_SPRITES["spread"])


def sprite_overlay(groups) -> Image.Image:
    """An RGBA layer from groups of (points as an (n, 2) array of x, y, color, opacity); later groups cover earlier ones."""
    layer = np.zeros((HEIGHT, WIDTH, 4), dtype=np.uint8)
    for points, color, opacity in groups:
        points = points[(points[:, 0] >= 0) & (points[:, 0] < WIDTH) & (points[:, 1] >= 0) & (points[:, 1] < HEIGHT)]
        layer[points[:, 1], points[:, 0]] = (*color, round(255 * min(1.0, opacity)))
    return Image.fromarray(layer, "RGBA")


def paste_overlay(image: Image.Image, groups):
    overlay = sprite_overlay(groups)
    image.paste(overlay, (0, 0), overlay)


def draw_halloween_mist(image: Image.Image, night: float, elapsed: float) -> Image.Image:
    """A low bank of mist creeping across the valley floor, pale by day and ghostly green after dark."""
    density = 0
    for tile, speed, weight in HALLOWEEN_MIST_LAYERS:
        offset = elapsed * speed % CLOUD_TILE
        start = math.floor(offset)
        window = tile[:, start : start + WIDTH + 1]
        density = density + weight * (window[:, :-1] + (window[:, 1:] - window[:, :-1]) * (offset - start))
    # The bank breathes up and down; its top edge stays ragged where the noise thins out.
    depth = np.clip((HALLOWEEN_MIST_ROWS - HALLOWEEN_MIST_TOP - HALLOWEEN_MIST_BREATH * math.sin(elapsed * 0.3)) / HALLOWEEN_MIST_DEPTH, 0, 1)
    thickness = np.clip((density * (0.5 + 0.5 * depth) - 0.25) / 0.4, 0, 1)
    alpha = thickness * thickness * (3 - 2 * thickness) * depth * (0.36 + 0.08 * night)
    pixels = np.array(image)
    band = pixels[HALLOWEEN_MIST_ROW:].astype(np.float32)
    band += (np.array(mix(HALLOWEEN_MIST_DAY, HALLOWEEN_MIST_NIGHT, night), dtype=np.float32) - band) * alpha[..., None]
    pixels[HALLOWEEN_MIST_ROW:] = np.round(band).astype(np.uint8)
    return Image.fromarray(pixels, "RGB")


def jack_center(index: int) -> tuple[float, float]:
    """The middle of a pumpkin's sprite at its spot; it rolls about this point."""
    cx, bottom, size = JACK_O_LANTERNS[index]
    rows = JACK_SPRITES[size]
    return cx - len(rows[0]) // 2 + (len(rows[0]) - 1) / 2, bottom - (len(rows) - 1) / 2


@lru_cache(maxsize=len(JACK_SPRITES))
def jack_rotations(size: str) -> tuple[tuple[tuple[int, int, str], ...], ...]:
    """Per rotation step (counterclockwise), the sprite's pixels as integer offsets from the pixel at or just above
    and left of its middle. Each screen pixel samples the sprite through the inverse rotation, so no pixel is lost
    when an even side puts the middle between pixels."""
    rows = JACK_SPRITES[size]
    width, height = len(rows[0]), len(rows)
    middle_x, middle_y = (width - 1) / 2, (height - 1) / 2
    reach = math.ceil(math.hypot(width, height) / 2) + 1
    frames = []
    for step in range(JACK_ROLL_STEPS):
        angle = math.tau * step / JACK_ROLL_STEPS
        cos, sin = math.cos(angle), math.sin(angle)
        pixels = []
        for j in range(-reach, reach + 1):
            for i in range(-reach, reach + 1):
                # Screen y points down, so a counterclockwise turn on screen maps back through the transpose.
                dx, dy = i - middle_x % 1, j - middle_y % 1
                column, row = math.floor(cos * dx - sin * dy + middle_x + 0.5), math.floor(sin * dx + cos * dy + middle_y + 0.5)
                if 0 <= column < width and 0 <= row < height and rows[row][column] != ".":
                    pixels.append((i, j, rows[row][column]))
        frames.append(tuple(pixels))
    return tuple(frames)


@lru_cache(maxsize=8)
def jack_roll(slot: int, seed: int) -> tuple[int, float, float] | None:
    """(pumpkin index, start, duration) of the roll in this slot, if any. Never spans two slots."""
    rng = random.Random(seed * 4073 + slot * 60013 + 67)
    if rng.random() > JACK_ROLL_CHANCE:
        return None
    duration = WIDTH / JACK_ROLL_SPEED
    return rng.choice(tuple(JACK_ROLLERS)), slot * JACK_ROLL_SLOT_SECONDS + rng.uniform(1, JACK_ROLL_SLOT_SECONDS - duration - 1), duration


def jack_roll_state(elapsed: float, seed: int) -> tuple[int, float, int] | None:
    """(pumpkin index, horizontal travel so far, rotation step) while a pumpkin rolls, else None."""
    roll = jack_roll(math.floor(elapsed / JACK_ROLL_SLOT_SECONDS), seed)
    if roll is None or not roll[1] <= elapsed < roll[1] + roll[2]:
        return None
    index, start, duration = roll
    progress = (elapsed - start) / duration
    travel = WIDTH * (progress - math.sin(math.tau * progress) / math.tau)
    # A whole number of turns over the trip, so it comes to rest upright.
    width = len(JACK_SPRITES[JACK_O_LANTERNS[index][2]][0])
    turns = max(1, round(WIDTH / (math.pi * width)))
    step = round(travel / WIDTH * turns * JACK_ROLL_STEPS) * -JACK_ROLLERS[index] % JACK_ROLL_STEPS
    return index, JACK_ROLLERS[index] * travel, step


def jack_pixels(index: int, roll) -> list[tuple[int, int, str]]:
    """A pumpkin's pixels where it is now, wrapping around the screen's sides while it rolls."""
    cx, cy = jack_center(index)
    step, travel = 0, 0.0
    if roll is not None and roll[0] == index:
        travel, step = roll[1], roll[2]
    anchor_x, anchor_y = math.floor(cx) + math.floor(travel + 0.5), math.floor(cy)
    return [((anchor_x + i) % WIDTH, anchor_y + j, char) for i, j, char in jack_rotations(JACK_O_LANTERNS[index][2])[step] if 0 <= anchor_y + j < HEIGHT]


def candle_glow_mask(cx: float, face_y: float, reach: float) -> np.ndarray:
    # Horizontal distance wraps, so a pumpkin rolling off one side lights the other.
    dx = (FIREWORK_X - cx + WIDTH / 2) % WIDTH - WIDTH / 2
    return np.exp(-(dx**2 + ((FIREWORK_Y - face_y) * 1.4) ** 2) / (2 * reach**2)) * 0.6


def jack_glow(index: int, roll) -> np.ndarray:
    """How strongly a pumpkin's candle lights the pixels around it (zero on the pumpkin itself)."""
    cx, cy = jack_center(index)
    size = JACK_O_LANTERNS[index][2]
    mask = candle_glow_mask(cx + (roll[1] if roll is not None and roll[0] == index else 0), cy, 4.2 if size == "big" else 3.4)
    for x, y, _ in jack_pixels(index, roll):
        mask[y, x] = 0
    return mask


JACK_GLOW = np.stack([jack_glow(index, None) for index in range(len(JACK_O_LANTERNS))])
# Candlelight only reaches the rows from here down.
JACK_GLOW_ROW = int(np.flatnonzero((JACK_GLOW > 0.004).any(axis=(0, 2)))[0])
JACK_GLOW = JACK_GLOW[:, JACK_GLOW_ROW:]


def candle_flicker(index: int, elapsed: float, roll=None) -> float:
    """0..1 candle brightness: a restless flame that now and then gutters."""
    level = 0.82 + 0.1 * math.sin(elapsed * 11.3 + index * 1.9) + 0.08 * math.sin(elapsed * 17.9 + index * 4.3)
    if roll is not None and roll[0] == index:
        level *= JACK_ROLL_FLAME
    return level * 0.55 if unit_hash(index, math.floor(elapsed * 5), 71) < 0.08 else level


def draw_jack_o_lanterns(image: Image.Image, palette: Palette, night: float, elapsed: float, roll):
    d = ImageDraw.Draw(image)
    illumination = min(1.0, max(palette.leaf_light) / max(DAY.leaf_light))

    def lit(color: Color) -> Color:
        return tuple(round(value * illumination) for value in color)

    # A rolling pumpkin passes behind the ones still sitting in their spots.
    order = sorted(range(len(JACK_O_LANTERNS)), key=lambda index: roll is None or roll[0] != index)
    for index in order:
        flame = candle_flicker(index, elapsed, roll)
        # By day the carved face reads dark with a faint candle; after dark it blazes and warms the rind from inside.
        face = mix(PUMPKIN_CARVED, CANDLE_FLAME, flame * (0.2 + 0.8 * night))
        warmth = 0.35 * night * flame
        colors = {"p": mix(lit(PUMPKIN_RIND), CANDLE_GLOW, warmth), "r": mix(lit(PUMPKIN_RIB), CANDLE_GLOW, warmth * 0.6), "s": lit(PUMPKIN_STEM), "e": face, "m": face}
        for x, y, char in jack_pixels(index, roll):
            d.point((x, y), fill=colors[char])


def draw_jack_o_lantern_glow(image: Image.Image, night: float, elapsed: float, roll) -> Image.Image:
    """After dark each candle throws a flickering orange glow onto the ground, the mist and anything passing by."""
    if night <= 0:
        return image
    masks = JACK_GLOW
    if roll is not None:
        masks = masks.copy()
        masks[roll[0]] = jack_glow(roll[0], roll)[JACK_GLOW_ROW:]
    flames = np.array([candle_flicker(index, elapsed, roll) for index in range(len(JACK_O_LANTERNS))], dtype=np.float32)
    light = np.clip(np.tensordot(flames, masks, axes=1) * night, 0, 0.6)
    pixels = np.array(image)
    band = pixels[JACK_GLOW_ROW:].astype(np.float32)
    band += (np.array(CANDLE_GLOW, dtype=np.float32) - band) * light[..., None]
    pixels[JACK_GLOW_ROW:] = np.round(band).astype(np.uint8)
    return Image.fromarray(pixels, "RGB")


def lamp_flicker(elapsed: float, seed: int) -> float:
    """Halloween's failing power: a hum with dropouts, shared by the lamp and the hut's windows."""
    hum = 0.84 + 0.09 * math.sin(elapsed * 23.7) + 0.07 * math.sin(elapsed * 37.1 + 1.3)
    stormy = unit_hash(seed, math.floor(elapsed / LAMP_FLICKER_SLOT_SECONDS), 91) < LAMP_FLICKER_CHANCE
    if unit_hash(seed, math.floor(elapsed * LAMP_FLICKER_RATE), 93) < LAMP_DROPOUT_CHANCE[stormy]:
        hum *= LAMP_DROPOUT_LEVEL
    return hum


def halloween_lamp(night: float, elapsed: float, seed: int) -> float:
    return (LAMP_HALLOWEEN_DAYLIGHT + (1 - LAMP_HALLOWEEN_DAYLIGHT) * night) * lamp_flicker(elapsed, seed)


@dataclass(frozen=True, eq=False)
class GhostVisit:
    start: float
    arrive: float
    leave: float
    end: float
    swoop_in: tuple[np.ndarray, np.ndarray]
    swoop_out: tuple[np.ndarray, np.ndarray]
    hover: tuple[float, float]
    boo: bool


def ghost_path(points: list[tuple[float, float]]) -> tuple[np.ndarray, np.ndarray]:
    """A Catmull-Rom curve through the points, sampled as (points, cumulative distance)."""
    padded = [points[0], *points, points[-1]]
    samples = []
    for p0, p1, p2, p3 in zip(padded, padded[1:], padded[2:], padded[3:]):
        for step in range(12):
            t = step / 12
            samples.append(tuple(0.5 * (2 * b + (c - a) * t + (2 * a - 5 * b + 4 * c - d) * t * t + (3 * b - a - 3 * c + d) * t**3) for a, b, c, d in zip(p0, p1, p2, p3)))
    samples.append(points[-1])
    xy = np.array(samples)
    return xy, np.concatenate(([0.0], np.cumsum(np.hypot(*np.diff(xy, axis=0).T))))


@lru_cache(maxsize=8)
def ghost_visit(slot: int, seed: int) -> GhostVisit | None:
    """Swoop in along a looping path, hover (sometimes ending in a boo), then zoom away. Never spans two slots."""
    rng = random.Random(seed * 5167 + slot * 77003 + 41)
    if rng.random() > GHOST_CHANCE:
        return None

    def waypoint():
        return rng.uniform(*GHOST_COLUMNS), rng.uniform(*GHOST_ROWS)

    def edge():
        return rng.choice((-5, WIDTH + 4)), rng.uniform(9, 16)

    hover = (rng.uniform(28, 100), rng.uniform(14, 19))
    swoop_in = ghost_path([edge(), *(waypoint() for _ in range(rng.randint(1, 3))), hover])
    swoop_out = ghost_path([hover, *(waypoint() for _ in range(rng.randint(1, 3))), edge()])
    peak = rng.uniform(*GHOST_PEAK_SPEED)
    hold = rng.uniform(*GHOST_HOVER_SECONDS)
    # An eased swoop peaks at twice its average speed.
    fly_in, fly_out = 2 * float(swoop_in[1][-1]) / peak, 2 * float(swoop_out[1][-1]) / peak
    room = GHOST_SLOT_SECONDS - 1 - hold
    if fly_in + fly_out > room:
        fly_in, fly_out = fly_in * room / (fly_in + fly_out), fly_out * room / (fly_in + fly_out)
    start = slot * GHOST_SLOT_SECONDS + rng.uniform(0, room - fly_in - fly_out)
    return GhostVisit(start, start + fly_in, start + fly_in + hold, start + fly_in + hold + fly_out, swoop_in, swoop_out, hover, rng.random() < 0.5)


def ghost_along(path: tuple[np.ndarray, np.ndarray], progress: float) -> tuple[float, float]:
    xy, distance = path
    s = distance[-1] * (progress - math.sin(math.tau * progress) / math.tau)
    return float(np.interp(s, distance, xy[:, 0])), float(np.interp(s, distance, xy[:, 1]))


def ghost_state(environment: "OutsideEnvironment", elapsed: float, seed: int):
    """Return (x, y, facing, pose, speed) or None while no ghost is about. It skips any visit that would cross the
    witch's skywriting."""
    visit = ghost_visit(math.floor(elapsed / GHOST_SLOT_SECONDS), seed)
    if visit is None or not visit.start <= elapsed < visit.end:
        return None
    if next(skywriter_shows_present(environment, seed, visit.start, visit.end), None) is not None:
        return None
    if visit.arrive <= elapsed < visit.leave:
        held = elapsed - visit.arrive
        x, y = visit.hover[0] + 0.8 * math.sin(held * 2.1), visit.hover[1] + 1.2 * math.sin(held * 2.9)
        if visit.boo and elapsed >= visit.leave - GHOST_BOO_SECONDS:
            # Boo! It rears up and shudders.
            return x + (1 if math.sin(held * 45) > 0 else 0), y - 1, 1, "boo", 0.0
        return x, y, 1, "hover", 0.0
    path, first, last = (visit.swoop_in, visit.start, visit.arrive) if elapsed < visit.arrive else (visit.swoop_out, visit.leave, visit.end)
    x, y = ghost_along(path, (elapsed - first) / (last - first))
    px, py = ghost_along(path, max(0.0, (elapsed - 0.02 - first) / (last - first)))
    speed = math.hypot(x - px, y - py) / 0.02
    return x, y, 1 if x >= px else -1, "fly" if speed > 12 else "hover", speed


@lru_cache(maxsize=16)
def ghost_pixels(pose: str, frame: int, facing: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Offsets from the anchor of the sheet, the eyes and mouth, and the 1 px halo around the sprite."""
    rows = (*GHOST_BODIES[pose], GHOST_TAILS[pose][frame])
    cells = {((column - 3) * facing, row - 3): char for row, line in enumerate(rows) for column, char in enumerate(line) if char != "."}
    halo = {(x + dx, y + dy) for x, y in cells for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1))} - cells.keys()
    return tuple(np.array(sorted(points), dtype=int).reshape(-1, 2) for points in ([p for p, c in cells.items() if c == "w"], [p for p, c in cells.items() if c == "k"], halo))


GHOST_TRAIL_COLOR = mix(GHOST_WHITE, GHOST_GLOW, 0.5)


def draw_ghost(image: Image.Image, environment: "OutsideEnvironment", night: float, elapsed: float, seed: int):
    ghost = ghost_state(environment, elapsed, seed)
    if ghost is None:
        return
    x, y, facing, pose, speed = ghost
    frame = math.floor(elapsed * 6) % 2
    groups = []
    if pose == "fly":
        # Afterimages smear out behind it while it zooms.
        for back in range(GHOST_TRAIL, 0, -1):
            past = ghost_state(environment, elapsed - back * GHOST_TRAIL_SPACING, seed)
            if past is not None:
                fade = 0.38 * (1 - back / (GHOST_TRAIL + 1)) * min(1, speed / 60)
                groups.append((ghost_pixels(past[3], frame, past[2])[0] + (round(past[0]), round(past[1])), GHOST_TRAIL_COLOR, fade))
    sheet, eyes, halo = (offsets + (round(x), round(y)) for offsets in ghost_pixels(pose, frame, facing))
    if night > 0:
        groups.append((halo, GHOST_GLOW, 0.3 * night))
    groups += [(sheet, GHOST_WHITE, GHOST_OPACITY), (eyes, GHOST_EYES, 0.95)]
    paste_overlay(image, groups)


@dataclass(frozen=True)
class ShadowVisit:
    start: float
    leave: float
    settle: float
    end: float
    origin: tuple[int, int]
    target: tuple[int, int]
    looks: tuple[tuple[float, float], ...]


@lru_cache(maxsize=8)
def shadow_visit(slot: int, seed: int) -> ShadowVisit | None:
    """Fade in at a lurking spot, maybe glide to a neighbouring one, look back now and then, fade away. Never spans two slots."""
    rng = random.Random(seed * 8231 + slot * 91873 + 59)
    if rng.random() > SHADOW_CHANCE:
        return None
    index = rng.randrange(len(SHADOW_SPOTS))
    glides = SHADOW_GLIDES.get(index, ())
    target_index = rng.choice(glides) if glides and rng.random() < 0.6 else index
    origin, target = SHADOW_SPOTS[index], SHADOW_SPOTS[target_index]
    first = rng.uniform(6, 12)
    glide = abs(target[0] - origin[0]) / SHADOW_GLIDE_SPEED
    second = rng.uniform(5, 10) if target_index != index else 0
    total = SHADOW_FADE_SECONDS * 2 + first + glide + second
    start = slot * SHADOW_SLOT_SECONDS + rng.uniform(0.5, SHADOW_SLOT_SECONDS - total - 0.5)
    leave = start + SHADOW_FADE_SECONDS + first
    settle = leave + glide
    looks = []
    # It only looks back while standing still and fully there.
    for begin, length in ((start + SHADOW_FADE_SECONDS, first), (settle, second)):
        if length > 4 and (not looks or rng.random() < 0.6):
            look = rng.uniform(*SHADOW_LOOK_SECONDS)
            at = begin + rng.uniform(0.8, length - look - 0.8)
            looks.append((at, at + look))
    return ShadowVisit(start, leave, settle, start + total, origin, target, tuple(looks))


def shadow_state(elapsed: float, seed: int):
    """Return (x, feet row, opacity, eye level 0..1) or None while nothing lurks."""
    visit = shadow_visit(math.floor(elapsed / SHADOW_SLOT_SECONDS), seed)
    if visit is None or not visit.start <= elapsed < visit.end:
        return None
    opacity = min(1.0, (elapsed - visit.start) / SHADOW_FADE_SECONDS, (visit.end - elapsed) / SHADOW_FADE_SECONDS)
    progress = 0.0 if elapsed < visit.leave else 1.0 if elapsed >= visit.settle else (elapsed - visit.leave) / (visit.settle - visit.leave)
    progress = progress * progress * (3 - 2 * progress)
    x = visit.origin[0] + (visit.target[0] - visit.origin[0]) * progress
    y = visit.origin[1] + (visit.target[1] - visit.origin[1]) * progress
    eyes = max((min(1.0, (elapsed - first) / SHADOW_EYE_FADE_SECONDS, (last - elapsed) / SHADOW_EYE_FADE_SECONDS) for first, last in visit.looks if first <= elapsed < last), default=0.0)
    return x, y, opacity, eyes


@lru_cache(maxsize=4)
def shadow_pixels(pose: str, frame: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Offsets from the feet of the body, the hem and the eyes."""
    rows = (*SHADOW_BODIES[pose], SHADOW_HEMS[frame])
    cells = {(column - 2, row - len(rows) + 1): char for row, line in enumerate(rows) for column, char in enumerate(line) if char != "."}
    hem = {point for point in cells if point[1] == 0}
    return tuple(np.array(sorted(points), dtype=int).reshape(-1, 2) for points in ([p for p, c in cells.items() if c == "s" and p not in hem], sorted(hem), [p for p, c in cells.items() if c == "r"]))


def draw_shadow_figure(image: Image.Image, shadow, elapsed: float):
    """The figure itself, among the scenery; its eyes are drawn later so no light tints them."""
    if shadow is None:
        return
    x, y, opacity, eyes = shadow
    body, hem, _ = shadow_pixels("toward" if eyes > 0 else "away", math.floor(elapsed * 3) % 2)
    feet = (round(x), round(y))
    paste_overlay(image, [(body + feet, SHADOW_COLOR, SHADOW_OPACITY * opacity), (hem + feet, SHADOW_COLOR, SHADOW_HEM_OPACITY * opacity)])


def draw_shadow_eyes(image: Image.Image, shadow, night: float, elapsed: float):
    if shadow is None or shadow[3] <= 0:
        return
    x, y, _, eyes = shadow
    pupils = shadow_pixels("toward", math.floor(elapsed * 3) % 2)[2] + (round(x), round(y))
    glow = np.array(sorted({(px + dx, py + dy) for px, py in pupils.tolist() for dx, dy in ((-1, 0), (1, 0), (0, -1), (0, 1))} - set(map(tuple, pupils.tolist()))), dtype=int).reshape(-1, 2)
    # A slow, menacing pulse.
    pulse = 0.85 + 0.15 * math.sin(elapsed * 5)
    paste_overlay(image, [(glow, SHADOW_EYES, 0.35 * eyes * (0.4 + 0.6 * night) * pulse), (pupils, SHADOW_EYES, eyes * pulse)])


@dataclass(frozen=True)
class SpiderVisit:
    start: float
    landed: float
    climb: float
    end: float
    x: int
    rest: float
    lunge: float


@lru_cache(maxsize=8)
def spider_visit(slot: int, seed: int) -> SpiderVisit | None:
    """Drop on a silk line, bounce, dangle and twitch, lunge once, then climb back out. Never spans two slots."""
    rng = random.Random(seed * 2903 + slot * 31337 + 53)
    if rng.random() > SPIDER_CHANCE:
        return None
    x, rest, hang = rng.randint(*SPIDER_COLUMNS), rng.uniform(*SPIDER_REST_ROWS), rng.uniform(*SPIDER_HANG_SECONDS)
    climb_seconds = (rest + SPIDER_HEIGHT) / SPIDER_CLIMB_SPEED
    start = slot * SPIDER_SLOT_SECONDS + rng.uniform(1, SPIDER_SLOT_SECONDS - SPIDER_DROP_SECONDS - hang - climb_seconds - 1)
    landed = start + SPIDER_DROP_SECONDS
    return SpiderVisit(start, landed, landed + hang, landed + hang + climb_seconds, x, rest, landed + rng.uniform(3, hang - 2))


def spider_state(environment: "OutsideEnvironment", elapsed: float, seed: int):
    """Return (silk column, x, abdomen top row, pose) or None while the spider is away. It hangs where the witch writes,
    so it skips any visit that would cross her skywriting."""
    visit = spider_visit(math.floor(elapsed / SPIDER_SLOT_SECONDS), seed)
    if visit is None or not visit.start <= elapsed < visit.end:
        return None
    if next(skywriter_shows_present(environment, seed, visit.start, visit.end), None) is not None:
        return None
    if elapsed < visit.landed:
        progress = (elapsed - visit.start) / SPIDER_DROP_SECONDS
        return visit.x, visit.x, -SPIDER_HEIGHT + (visit.rest + SPIDER_HEIGHT) * progress * progress, "flex"
    if elapsed >= visit.climb:
        return visit.x, visit.x, visit.rest - (elapsed - visit.climb) * SPIDER_CLIMB_SPEED, ("climb", "spread")[math.floor(elapsed * 6) % 2]
    since = elapsed - visit.landed
    # The silk stretches and recoils after the drop; then the spider sways and breathes on it.
    y = visit.rest + 2.5 * math.exp(-since / 0.45) * math.sin(since * 11) + 0.5 * math.sin(since * 0.9)
    x = visit.x + 0.7 * math.sin(since * 0.55)
    lunge = elapsed - visit.lunge
    if 0 <= lunge < SPIDER_LUNGE_SECONDS:
        y += SPIDER_LUNGE_DEPTH * (lunge / 0.12 if lunge < 0.12 else 1 - (lunge - 0.12) / (SPIDER_LUNGE_SECONDS - 0.12))
        return visit.x, x, y, "spread"
    twitching = unit_hash(seed, math.floor(elapsed * 3), 7) < 0.3
    return visit.x, x, y, "flex" if twitching and math.floor(elapsed * 10) % 2 else "spread"


def cobweb_geometry() -> dict[str, np.ndarray]:
    """Pixels of the radials, the ring and the guy lines; each pixel belongs to its most visible thread."""
    hx, hy = COBWEB_HUB

    def along(end: tuple[int, int], radius: float) -> tuple[int, int]:
        reach = math.hypot(end[0] - hx, end[1] - hy)
        return round(hx + (end[0] - hx) * radius / reach), round(hy + (end[1] - hy) * radius / reach)

    ring = [along(end, COBWEB_RING) for end in COBWEB_RADIALS]
    threads = {
        "radial": [COBWEB_HUB, *(pixel for end in COBWEB_RADIALS for pixel in trace([along(end, COBWEB_FREE_ZONE), end]))],
        "ring": trace([*ring, ring[0]]),
        "guy": [pixel for guy in COBWEB_GUYS for pixel in trace(list(guy))],
    }
    taken: set[tuple[int, int]] = set()
    geometry = {}
    for name, pixels in threads.items():
        unique = [pixel for pixel in dict.fromkeys(pixels) if pixel not in taken]
        taken.update(unique)
        geometry[name] = np.array(unique, dtype=int).reshape(-1, 2)
    return geometry


COBWEB = cobweb_geometry()
COBWEB_SPIDER_AT = (COBWEB_HUB[0] + 2, COBWEB_HUB[1] + 3)
COBWEB_SPIDER_PIXELS = tuple(
    (np.array([(column - 1 + COBWEB_SPIDER_AT[0], row - 1 + COBWEB_SPIDER_AT[1]) for row, line in enumerate(COBWEB_SPIDER) for column, c in enumerate(line) if c == char], dtype=int).reshape(-1, 2), SPIDER_COLORS[char])
    for char in "lb"
)


def draw_cobweb(image: Image.Image, night: float, elapsed: float, seed: int):
    """The web catches the light by day and fades a little after dark; dew drops glint on the ring."""
    fade = 1 - COBWEB_NIGHT_FADE * night
    groups = [(COBWEB[name], COBWEB_SILK, opacity * fade) for name, opacity in COBWEB_OPACITY.items()]
    ring = COBWEB["ring"]
    for drop in range(COBWEB_DEW_DROPS):
        # Each drop twinkles briefly at a fixed spot, at its own pace.
        cycle, moment = divmod(elapsed + drop * 1.3, 2.6 + drop * 0.4)
        if moment < 0.5:
            index = int(unit_hash(seed, drop, int(cycle), 97) * len(ring))
            groups.append((ring[index : index + 1], COBWEB_DEW, 0.9 * math.sin(math.pi * moment / 0.5) * fade))
    groups += [(pixels, color, 1.0) for pixels, color in COBWEB_SPIDER_PIXELS]
    paste_overlay(image, groups)


@lru_cache(maxsize=len(SPIDER_SPRITES))
def spider_pixels(pose: str) -> tuple[tuple[np.ndarray, Color], ...]:
    """Offsets from the silk's attachment point per color, then the eye glow around the eyes, off the sprite."""
    rows = SPIDER_SPRITES[pose]
    cells = {(column - 7, row): char for row, line in enumerate(rows) for column, char in enumerate(line) if char != "."}
    eyes = [point for point, char in cells.items() if char == "r"]
    glow = {(x + dx, y + dy) for x, y in eyes for dx, dy in ((-1, 0), (1, 0), (0, 1))} - cells.keys()
    parts = tuple((np.array(sorted(p for p, c in cells.items() if c == char), dtype=int).reshape(-1, 2), color) for char, color in SPIDER_COLORS.items())
    return (*parts, (np.array(sorted(glow), dtype=int).reshape(-1, 2), SPIDER_COLORS["r"]))


def draw_spider(image: Image.Image, environment: "OutsideEnvironment", night: float, elapsed: float, seed: int):
    spider = spider_state(environment, elapsed, seed)
    if spider is None:
        return
    silk, x, y, pose = spider
    anchor = (round(x), round(y))
    groups = []
    if anchor[1] > 0:
        groups.append((np.array(trace([(silk, 0), (anchor[0], anchor[1] - 1)]), dtype=int).reshape(-1, 2), SPIDER_SILK, 0.45))
    *parts, (glow, red) = spider_pixels(pose)
    groups += [(offsets + anchor, color, 1.0) for offsets, color in parts]
    if night > 0:
        # Its eyes glow red in the dark.
        groups.append((glow + anchor, red, 0.3 * night))
    paste_overlay(image, groups)


THANKSGIVING = "thanksgiving"
# A harvest display stands in the meadow between the pond and the maple, where Halloween's pumpkins sit:
# (sprite, left column, bottom row), back to front. A corn shock (c tassels, s/S stalks striped by column, t/T twine),
# a straw bale (H top, B straw, w twine) carrying a pumpkin and a lantern (m frame, L glass), and a big pumpkin
# (p rind, o ribs, g stem).
HARVEST_DISPLAY = (
    (("..c...c..", "c..c.c..c", ".c.cSc.c.", "..cSsSc..", "...sSs...", "...tTt...", "...SsS...", "..sSsSs..", "..sSsSs..", ".SsSsSsS.", ".SsSsSsS.", "sSsSsSsSs"), 82, 30),
    (("HHHHHHHHH", "BBwBBBwBB", "BBwBBBwBB", "BBwBBBwBB"), 91, 31),
    (("..g..", ".pop.", "popop", ".ppp."), 92, 27),
    ((".m.", "mLm", "mLm", "mmm"), 97, 27),
    (("...g...", ".poppo.", "popopop", "popopop", ".ppppp."), 101, 31),
)
HARVEST_COLORS = {
    "c": (232, 206, 128), "s": (196, 160, 86), "S": (142, 110, 58), "t": (120, 70, 40), "T": (90, 52, 30),
    "H": (230, 196, 110), "B": (192, 150, 70), "w": (140, 100, 50),
    "p": PUMPKIN_RIND, "o": PUMPKIN_RIB, "g": PUMPKIN_STEM, "m": (52, 46, 44),
}
# The lantern's glass by day, before the candle inside outshines it after dark.
LANTERN_DAY_GLASS = (150, 128, 84)
# Lantern candles flicker with the jack-o'-lantern flame model under this candle index.
LANTERN_CANDLE = 0
LANTERN_GLOW_REACH = 5.0


def harvest_pixels() -> tuple[tuple[str, np.ndarray], ...]:
    cells: dict[tuple[int, int], str] = {}
    for rows, left, bottom in HARVEST_DISPLAY:
        for row, line in enumerate(rows):
            for column, char in enumerate(line):
                if char != ".":
                    cells[left + column, bottom - len(rows) + 1 + row] = char
    return tuple((char, np.array(sorted(point for point, c in cells.items() if c == char), dtype=int).reshape(-1, 2)) for char in dict.fromkeys(cells.values()))


HARVEST_PIXELS = harvest_pixels()
LANTERN_GLASS = next(points for char, points in HARVEST_PIXELS if char == "L")


def lantern_glow() -> tuple[int, np.ndarray]:
    """(first row, mask) of how strongly the lantern's candle lights the pixels around it, leaving the glass itself."""
    cx, cy = LANTERN_GLASS.mean(axis=0)
    mask = candle_glow_mask(float(cx), float(cy), LANTERN_GLOW_REACH)
    mask[LANTERN_GLASS[:, 1], LANTERN_GLASS[:, 0]] = 0
    top = int(np.flatnonzero((mask > 0.004).any(axis=1))[0])
    return top, mask[top:]


LANTERN_GLOW_ROW, LANTERN_GLOW = lantern_glow()


def draw_harvest_display(image: Image.Image, palette: Palette, night: float, elapsed: float):
    illumination = min(1.0, max(palette.leaf_light) / max(DAY.leaf_light))
    flame = candle_flicker(LANTERN_CANDLE, elapsed)
    groups = []
    for char, points in HARVEST_PIXELS:
        if char == "L":
            color = mix(tuple(round(value * illumination) for value in LANTERN_DAY_GLASS), CANDLE_FLAME, flame * (0.25 + 0.75 * night))
        else:
            color = tuple(round(value * illumination) for value in HARVEST_COLORS[char])
        groups.append((points, color, 1.0))
    paste_overlay(image, groups)


def draw_lantern_glow(image: Image.Image, night: float, elapsed: float) -> Image.Image:
    """After dark the lantern throws a flickering warm pool over the bale, the pumpkins and anything passing by."""
    if night <= 0:
        return image
    light = LANTERN_GLOW * (candle_flicker(LANTERN_CANDLE, elapsed) * night)
    pixels = np.array(image)
    band = pixels[LANTERN_GLOW_ROW:].astype(np.float32)
    band += (np.array(CANDLE_GLOW, dtype=np.float32) - band) * light[..., None]
    pixels[LANTERN_GLOW_ROW:] = np.round(band).astype(np.uint8)
    return Image.fromarray(pixels, "RGB")


# On Thanksgiving a tom turkey has the run of the meadow all day and night, and by day small flocks of hens wander
# through. Together they take the place of the deer, foxes and rabbits.
TURKEY_SPEED = 4.5
TURKEY_FEET_ROWS = (29, 31)
TURKEY_STRUT_SECONDS = (6, 12)
# While foraging, each bird picks what to do next every TURKEY_BEHAVIOR_SECONDS.
TURKEY_BEHAVIOR_SECONDS = 1.3
TURKEY_PECK_CHANCE = 0.55
TURKEY_TURN_CHANCE = 0.2
TURKEY_PECK_RATE = 3
# A strutting tom gobbles every TURKEY_GOBBLE_PERIOD seconds.
TURKEY_GOBBLE_PERIOD = 2.8
TURKEY_GOBBLE_SECONDS = 0.5
# The tom plans one slot at a time. Each slot starts and ends at a spot drawn from that slot alone, so any moment
# is a pure function of `elapsed` without replaying earlier slots.
TOM_SLOT_SECONDS = 60
TOM_COLUMNS = (42, 122)
# New activities stop starting this long before the slot ends, leaving time for the longest one plus the trip to the
# next slot's spot.
TOM_RESERVE_SECONDS = 26
# Chances of each activity when he picks the next one; the rest are short wanders.
TOM_ZOOMIES_CHANCE = 0.4
TOM_STRUT_CHANCE = 0.2
TOM_FORAGE_CHANCE = 0.25
TOM_FORAGE_SECONDS = (3, 8)
TOM_WANDER = (8, 25)
# Zoomies: a few zigzag dashes, wings flapping, then a moment to catch his breath.
TOM_RUN_SPEED = (26, 36)
TOM_RUN_LEGS = (2, 4)
TOM_RUN_DASH = (18, 45)
TOM_RUN_STRIDE = 2.5
TOM_RUN_REST = (0.6, 1.5)
# By day small flocks of hens wander through, entering on one side and leaving on the other.
TURKEY_SLOT_SECONDS = 150
TURKEY_VISIT_CHANCE = 0.7
# The lead hen stops to forage in the open meadow in front of the pond, clear of the pilgrims and the harvest display.
TURKEY_STOP_COLUMNS = (44, 62)
TURKEY_FORAGE_SECONDS = (8, 16)
# Each hen trails the one ahead by this many pixels and seconds, so the flock bunches up and strings out as it goes.
TURKEY_GAP = (7, 11)
TURKEY_LAG = (0.8, 2.0)
TURKEY_HENS = (2, 4)
# Facing right and standing on the bottom row: b body, i bronze sheen, t tail, h bare head, k beak, r wattle, l legs,
# W barred wing feathers. The tom faces the viewer to strut, his fan spread behind him: k buff tips, d dark band,
# T chestnut feathers.
TURKEY_SPRITES = {
    "tom": {
        "stand": (".......h..", "......hhk.", "......hr..", "......br..", "...bbbbbb.", ".tbiiiibbb", "tbbiiibbbb", "tbbbbbbbb.", "..bbbbbb..", "...l..l..."),
        "step": (".......h..", "......hhk.", "......hr..", "......br..", "...bbbbbb.", ".tbiiiibbb", "tbbiiibbbb", "tbbbbbbbb.", "..bbbbbb..", "....ll...."),
        "peck": ("..........", "..........", "..........", "..........", "...bbbbb..", ".tbiiiibbb", "tbbiiibbbr", "tbbbbbbbbh", "..bbbbbb.h", "...l..l..k"),
        "strut": ("....kkkkkkk....", "..kkTTTTTTTkk..", ".kTTdddddddTTk.", "kTTdTTTTTTTdTTk", "kTdTTTThTTTTdTk", "kTdTTbbhbbTTdTk", "kTdTiibrbiiTdTk", ".kdbbbbrbbbbdk.", "....bbbrbbb....", ".....l...l....."),
        "gobble": ("....kkkkkkk....", "..kkTTTTTTTkk..", ".kTTdddhdddTTk.", "kTTdTTThTTTdTTk", "kTdTTTTrTTTTdTk", "kTdTTbbrbbTTdTk", "kTdTiibrbiiTdTk", ".kdbbbbrbbbbdk.", "....bbbrbbb....", ".....l...l....."),
        # Running flat out with his neck stretched forward, wings beating up and down.
        "run_up": ("..WiWiW...", "...WiWi...", "....iii...", ".....ii.hk", "tbbbbbbbh.", "tbiiiibbr.", "tbbiibbb..", ".bbbbbbb..", "l.......l."),
        "run_down": ("..........", "..........", "..........", "........hk", "tbbbbbbbh.", "tbiiWiWbr.", "..WiWiWb..", ".bbbbbbb..", "...ll....."),
    },
    "hen": {
        "stand": ("....h..", "....hk.", "...bb..", "tbbbb..", "tbibbb.", ".bbbb..", "..l.l.."),
        "step": ("....h..", "....hk.", "...bb..", "tbbbb..", "tbibbb.", ".bbbb..", "...ll.."),
        "peck": (".......", ".......", ".......", "tbbbb..", "tbibbb.", ".bbbbbh", "..l.l.k"),
    },
}
TURKEY_COLORS = {
    "tom": {"b": (56, 44, 38), "i": (118, 98, 64), "t": (110, 76, 50), "h": (176, 204, 232), "k": (226, 196, 140), "r": (222, 36, 36), "l": (214, 120, 84), "d": (40, 30, 26), "T": (150, 100, 60), "W": (196, 186, 166)},
    "hen": {"b": (98, 74, 52), "i": (140, 112, 74), "t": (110, 80, 54), "h": (150, 170, 190), "k": (210, 186, 140), "r": (170, 80, 80), "l": (200, 120, 90)},
}
# The wattle flushes bright while he gobbles.
TURKEY_GOBBLE_WATTLE = (255, 40, 52)


@dataclass(frozen=True)
class TomStep:
    start: float
    end: float
    # "walk", "run", "forage", "strut" or "stand".
    action: str
    origin: tuple[float, float]
    target: tuple[float, float]
    facing: int


def tom_spot(slot: int, seed: int) -> tuple[float, int]:
    """Where the tom is (x, feet row) as slot `slot` begins."""
    rng = random.Random(seed * 8513 + slot * 27277 + 61)
    return rng.uniform(*TOM_COLUMNS), rng.randint(*TURKEY_FEET_ROWS)


@lru_cache(maxsize=8)
def tom_plan(slot: int, seed: int) -> tuple[TomStep, ...]:
    """The tom's steps from this slot's spot to the next one's, covering the whole slot."""
    rng = random.Random(seed * 4691 + slot * 39119 + 53)
    t = slot * TOM_SLOT_SECONDS
    end = t + TOM_SLOT_SECONDS
    position: tuple[float, float] = tom_spot(slot, seed)
    facing = rng.choice((-1, 1))
    steps: list[TomStep] = []

    def hold(action: str, seconds: float):
        nonlocal t
        steps.append(TomStep(t, t + seconds, action, position, position, facing))
        t += seconds

    def move(target: tuple[float, float], speed: float, action: str):
        nonlocal t, position, facing
        if target[0] != position[0]:
            facing = 1 if target[0] > position[0] else -1
        seconds = max(0.1, math.dist(position, target) / speed)
        steps.append(TomStep(t, t + seconds, action, position, target, facing))
        t += seconds
        position = target

    def toward(reach: tuple[float, float], direction: int) -> tuple[float, int]:
        x = position[0] + direction * rng.uniform(*reach)
        if not TOM_COLUMNS[0] <= x <= TOM_COLUMNS[1]:
            x = position[0] - direction * rng.uniform(*reach)
        return max(TOM_COLUMNS[0], min(TOM_COLUMNS[1], x)), rng.randint(*TURKEY_FEET_ROWS)

    while t < end - TOM_RESERVE_SECONDS:
        roll = rng.random()
        if roll < TOM_ZOOMIES_CHANCE:
            direction = rng.choice((-1, 1))
            for _ in range(rng.randint(*TOM_RUN_LEGS)):
                move(toward(TOM_RUN_DASH, direction), rng.uniform(*TOM_RUN_SPEED), "run")
                direction = -facing
            hold("stand", rng.uniform(*TOM_RUN_REST))
        elif roll < TOM_ZOOMIES_CHANCE + TOM_STRUT_CHANCE:
            hold("strut", rng.uniform(*TURKEY_STRUT_SECONDS))
        elif roll < TOM_ZOOMIES_CHANCE + TOM_STRUT_CHANCE + TOM_FORAGE_CHANCE:
            hold("forage", rng.uniform(*TOM_FORAGE_SECONDS))
        else:
            move(toward(TOM_WANDER, rng.choice((-1, 1))), TURKEY_SPEED, "walk")
    # Make for the next slot's spot, hurrying if time is short, and forage there until the slot ends.
    target = tom_spot(slot + 1, seed)
    speed = max(TURKEY_SPEED, math.dist(position, target) / (end - t - 0.5))
    move(target, speed, "run" if speed > 3 * TURKEY_SPEED else "walk")
    hold("forage", end - t)
    return tuple(steps)


def tom_state(elapsed: float, seed: int) -> tuple[float, int, int, int, str]:
    """(x, feet row, rows lifted off the ground, facing, pose) of the resident tom."""
    slot = math.floor(elapsed / TOM_SLOT_SECONDS)
    plan = tom_plan(slot, seed)
    step = next((step for step in plan if elapsed < step.end), plan[-1])
    progress = max(0.0, min(1.0, (elapsed - step.start) / (step.end - step.start)))
    x = step.origin[0] + (step.target[0] - step.origin[0]) * progress
    feet = round(step.origin[1] + (step.target[1] - step.origin[1]) * progress)
    travelled = math.dist(step.origin, step.target) * progress
    if step.action == "run":
        # He bounds along, lifting off the ground on every upstroke.
        up = int(travelled / TOM_RUN_STRIDE) % 2 == 0
        return x, feet, int(up), step.facing, "run_up" if up else "run_down"
    if step.action == "walk":
        return x, feet, 0, step.facing, "step" if int(travelled / 2) % 2 else "stand"
    held = elapsed - step.start
    if step.action == "strut":
        return x, feet, 0, step.facing, "gobble" if held % TURKEY_GOBBLE_PERIOD > TURKEY_GOBBLE_PERIOD - TURKEY_GOBBLE_SECONDS else "strut"
    if step.action == "forage":
        beat = math.floor(elapsed / TURKEY_BEHAVIOR_SECONDS)
        facing = -step.facing if unit_hash(seed, beat, 9) < TURKEY_TURN_CHANCE else step.facing
        pecking = unit_hash(seed, beat, 11) < TURKEY_PECK_CHANCE and elapsed * TURKEY_PECK_RATE % 1 < 0.5
        return x, feet, 0, facing, "peck" if pecking else "stand"
    return x, feet, 0, step.facing, "stand"


@dataclass(frozen=True)
class TurkeyVisit:
    slot: int
    start: float
    end: float
    heading: int
    # The lead hen's walk: (start, end, from x, to x); a leg that stays put is a stop to forage.
    legs: tuple[tuple[float, float, float, float], ...]
    # (gap behind the leader in px, lag behind the leader in seconds, feet row), leader first.
    hens: tuple[tuple[float, float, int], ...]


@lru_cache(maxsize=8)
def turkey_visit(slot: int, seed: int) -> TurkeyVisit | None:
    """The hens wander in from one side, forage at two spots, then wander off the other side. Never spans two slots."""
    rng = random.Random(seed * 3571 + slot * 51787 + 23)
    if rng.random() > TURKEY_VISIT_CHANCE:
        return None
    heading = rng.choice((-1, 1))
    hens, gap, lag = [], 0.0, 0.0
    for index in range(rng.randint(*TURKEY_HENS)):
        if index:
            gap, lag = gap + rng.uniform(*TURKEY_GAP), lag + rng.uniform(*TURKEY_LAG)
        hens.append((gap, lag, rng.randint(*TURKEY_FEET_ROWS)))
    margin = 8
    entry = -margin if heading > 0 else WIDTH + margin
    exit_x = WIDTH + margin + gap if heading > 0 else -margin - gap
    stops = sorted((rng.uniform(*TURKEY_STOP_COLUMNS), rng.uniform(*TURKEY_STOP_COLUMNS)), reverse=heading < 0)
    plan, t, x = [], 0.0, float(entry)
    for stop in stops:
        plan.append((t, t + abs(stop - x) / TURKEY_SPEED, x, stop))
        t, x = plan[-1][1], stop
        hold = rng.uniform(*TURKEY_FORAGE_SECONDS)
        plan.append((t, t + hold, x, x))
        t += hold
    plan.append((t, t + abs(exit_x - x) / TURKEY_SPEED, x, exit_x))
    duration = plan[-1][1] + lag
    start = slot * TURKEY_SLOT_SECONDS + rng.uniform(1, TURKEY_SLOT_SECONDS - duration - 1)
    legs = tuple((start + a, start + b, x0, x1) for a, b, x0, x1 in plan)
    return TurkeyVisit(slot, start, start + duration, heading, legs, tuple(hens))


def turkeys_allowed(environment: "OutsideEnvironment") -> bool:
    """Hens visit in daylight on Thanksgiving, whatever the weather, until the dinner story starts."""
    age = dinner_seconds(environment)
    return THANKSGIVING in holiday_features(environment) and (age is None or age < 0) and environment.sun_altitude is not None and environment.sun_altitude > SET_ALTITUDE


def turkey_state(environment: "OutsideEnvironment", elapsed: float, seed: int) -> TurkeyVisit | None:
    """The hens' visit under way, if any. Like the deer, they keep clear of the dog's outings and of the eagle, and they
    leave before the dinner story starts."""
    if not turkeys_allowed(environment):
        return None
    visit = turkey_visit(math.floor(elapsed / TURKEY_SLOT_SECONDS), seed)
    if visit is None or not visit.start <= elapsed < visit.end or not before_dinner(environment, elapsed, visit.end):
        return None
    if dog_allowed(environment) and next(dog_outings_between(seed, visit.start, visit.end), None) is not None:
        return None
    if next(eagle_visits_present(environment, seed, visit.start, visit.end), None) is not None:
        return None
    return visit


def turkey_pose(visit: TurkeyVisit, index: int, elapsed: float, seed: int) -> tuple[float, int, int, str]:
    """(x, feet row, facing, pose) of one hen in the flock."""
    gap, lag, feet = visit.hens[index]
    t = elapsed - lag
    leg = next((leg for leg in visit.legs if t < leg[1]), visit.legs[-1])
    start, end, x0, x1 = leg
    progress = max(0.0, min(1.0, (t - start) / (end - start)))
    x = x0 + (x1 - x0) * progress - visit.heading * gap
    if x0 != x1 or t < visit.legs[0][0]:
        # Strides alternate every couple of pixels walked.
        return x, feet, visit.heading, "step" if int(abs(x - visit.legs[0][2]) / 2) % 2 else "stand"
    beat = math.floor(t / TURKEY_BEHAVIOR_SECONDS)
    facing = -visit.heading if unit_hash(seed, visit.slot, index, beat, 5) < TURKEY_TURN_CHANCE else visit.heading
    if unit_hash(seed, visit.slot, index, beat, 3) < TURKEY_PECK_CHANCE and t * TURKEY_PECK_RATE % 1 < 0.5:
        return x, feet, facing, "peck"
    return x, feet, facing, "stand"


def draw_standing_sprite(d: ImageDraw.ImageDraw, rows: tuple[str, ...], x: float, feet: int, facing: int, colors: dict[str, Color]):
    """Draw a right-facing sprite (mirrored when facing left) centered on column `x`, its bottom row on row `feet`."""
    width = len(rows[0])
    left = round(x) - (width - 1) // 2
    for row, line in enumerate(rows):
        for column, char in enumerate(line):
            if char == ".":
                continue
            px = left + (column if facing > 0 else width - 1 - column)
            py = feet - len(rows) + 1 + row
            if 0 <= px < WIDTH and 0 <= py < HEIGHT:
                d.point((px, py), fill=colors[char])


# A pilgrim couple stands at the pond's near shore beside the harvest display. They are nearest the viewer, so they
# stand a little taller than the hut.
# Facing the viewer: K black hat and shoes, G gold buckles, H hair, S skin, E eyes, W white linen (collar, cuffs,
# coif, apron, stockings), C coat, B breeches, D dress. Each pose keeps its columns, so a gesture never shifts the body.
PILGRIM_SPRITES = {
    "man": {
        "stand": ("..KKK...", "..KGK...", "KKKKKKK.", "..ESE...", "..SSS...", ".WWWWW..", "CCWWWCC.", "CCCCCCC.", "CCCGCCC.", "WCCCCCW.", "SBBBBBS.", ".BB.BB..", ".WW.WW..", "KKK.KKK."),
        # Lifting his hat off his head with his left hand (on the viewer's right).
        "tip": ("..KKK...", "..KGK...", "KKKKKKK.", "..HHHSW.", "..ESE.C.", "..SSS.C.", ".WWWWWC.", "CCWWWCC.", "CCCCCC..", "CCCGCC..", "WCCCCC..", "SBBBBB..", ".BB.BB..", ".WW.WW..", "KKK.KKK."),
    },
    "woman": {
        "stand": ("..WWW...", ".WWWWW..", ".WESEW..", ".WSSSW..", ".WWWWW..", "DDWWWDD.", "DDDDDDD.", "WDWWWDW.", "SDWWWDS.", ".DWWWD..", "DDWWWDD.", "DDDDDDD.", ".K...K.."),
        # Waving her left hand (on the viewer's right) above her shoulder.
        "wave": ("..WWW..S", ".WWWWW.W", ".WESEW.D", ".WSSSWD.", ".WWWWWD.", "DDWWWDD.", "DDDDDDD.", "WDWWWD..", "SDWWWD..", ".DWWWD..", "DDWWWDD.", "DDDDDDD.", ".K...K.."),
    },
}
PILGRIM_COLORS = {"K": (26, 24, 30), "G": (236, 190, 64), "H": (110, 70, 40), "S": (232, 182, 140), "E": (54, 36, 30), "W": (236, 234, 222), "C": (40, 38, 46), "B": (34, 32, 38), "D": (70, 62, 66)}
# (kind, center column, feet row): the man just in front of his wife, beside the corn shock.
PILGRIMS = (("woman", 78, 30), ("man", 70, 31))
# Every PILGRIM_GESTURE_SECONDS each pilgrim may tip his hat or wave for part of the slot.
PILGRIM_GESTURE_SECONDS = 6.0
PILGRIM_GESTURE_CHANCE = 0.35
PILGRIM_GESTURE_LENGTH = (1.2, 2.2)


def pilgrims_out(environment: "OutsideEnvironment") -> bool:
    """Out on Thanksgiving, whatever the weather, from first light until the yard lamp goes off in the evening. Once they
    carry out the dinner table they stay with it."""
    age = dinner_seconds(environment)
    if age is not None and age >= DINNER_CARRY_START:
        return True
    altitude = environment.sun_altitude
    if THANKSGIVING not in holiday_features(environment) or altitude is None:
        return False
    return altitude > NIGHT_ALTITUDE or lamp_level(environment) > 0


def pilgrim_pose(index: int, elapsed: float, seed: int) -> str:
    kind = PILGRIMS[index][0]
    slot = math.floor(elapsed / PILGRIM_GESTURE_SECONDS)
    if unit_hash(seed, slot, index, 41) >= PILGRIM_GESTURE_CHANCE:
        return "stand"
    length = PILGRIM_GESTURE_LENGTH[0] + (PILGRIM_GESTURE_LENGTH[1] - PILGRIM_GESTURE_LENGTH[0]) * unit_hash(seed, slot, index, 43)
    start = (PILGRIM_GESTURE_SECONDS - length) * unit_hash(seed, slot, index, 47)
    if not start <= elapsed - slot * PILGRIM_GESTURE_SECONDS < start + length:
        return "stand"
    if kind == "woman":
        # The wave swings between raised and lowered.
        return "wave" if math.floor((elapsed - slot * PILGRIM_GESTURE_SECONDS - start) * 3) % 2 == 0 else "stand"
    return "tip"


# At DINNER_HOUR on Thanksgiving the pilgrims walk off and carry a table back in over their heads, set it down in the
# open meadow in front of the pond and stand either side of it. The tom hops up, struts, then spins faster and faster
# into a blur until, with a poof, he is a roast turkey dinner that steams until midnight. Like the abduction, the story
# runs on the displayed clock, so the label reads 4:00 PM as the pilgrims set off; the times below are seconds after it.
DINNER_HOUR = 16
PILGRIM_WALK_SPEED = 7.0
DINNER_CARRY_START = 12.0
DINNER_CARRY_SPEED = 5.0
# The table on the ground (left column, feet row). c cloth, C its shaded hem, l legs. The pilgrims hold the hem from
# below, TABLE_GRIPS columns from its left end (woman, man), so its legs hang down beside their heads while it is carried.
TABLE_LEFT = 50
TABLE_FEET = 30
TABLE_SPRITE = ("ccccccccccccccccccc", "CCCCCCCCCCCCCCCCCCC", ".l...............l.", ".l...............l.", ".l...............l.", ".l...............l.")
TABLE_COLORS = {"c": (236, 228, 206), "C": (186, 172, 146), "l": (112, 74, 44)}
TABLE_GRIPS = (4, 14)
TABLE_CENTER = TABLE_LEFT + len(TABLE_SPRITE[0]) // 2
# The hands' row while the table is overhead (just above the hats) and once it stands on the ground.
TABLE_CARRY_HANDS = 17
TABLE_GROUND_HANDS = TABLE_FEET - len(TABLE_SPRITE) + 3
DINNER_SET = DINNER_CARRY_START + (WIDTH + 1 - TABLE_LEFT) / DINNER_CARRY_SPEED
DINNER_LOWER_SECONDS = 1.6
DINNER_STEP_ASIDE = DINNER_SET + DINNER_LOWER_SECONDS + 0.4
# Where the pilgrims stand once the table is down (woman, man), either side of it.
DINNER_PILGRIMS = ((44, 30), (73, 31))
# The tom heads for the front of the table, arriving within TOM_APPROACH_SECONDS, hops up onto it and struts.
DINNER_TOM = DINNER_STEP_ASIDE + 2.0
TOM_APPROACH_SECONDS = 4.0
DINNER_HOP = DINNER_TOM + TOM_APPROACH_SECONDS
TOM_HOP_SECONDS = 0.9
TOM_HOP_HEIGHT = 3
TOM_TABLE_FEET = TABLE_FEET - len(TABLE_SPRITE)
DINNER_SPIN = DINNER_HOP + TOM_HOP_SECONDS + 3.0
# The spin speeds up exponentially between these rates (turns a second) and blurs between SPIN_BLUR_RATES.
SPIN_SECONDS = 12.0
SPIN_RATES = (0.5, 10.0)
SPIN_BLUR_RATES = (3.0, 7.0)
# The blur is this much more opaque than the share of frames covering each pixel, so it reads as a solid whirl
# rather than a see-through bird. Pale glints sweep SPIN_GLINT_REACH columns either side of center over these rows.
SPIN_BLUR_DENSITY = 1.6
SPIN_GLINT = (236, 214, 170)
SPIN_GLINT_REACH = 5
SPIN_GLINT_ROWS = (1, 8)
DINNER_POOF = DINNER_SPIN + SPIN_SECONDS
POOF_SECONDS = 1.5
# The poof's cloud is thickest here, hiding the swap from the tom to his dinner.
DINNER_SERVED = DINNER_POOF + 0.25
POOF_RADIUS = 8.0
POOF_PUFFS = 9
POOF_COLORS = ((250, 250, 246), (196, 196, 206))
# Spin frames, a quarter turn apart: the strut from the front, his side with the fan seen edge-on (drawn mirrored for
# the other side), and his back. Parts as TURKEY_SPRITES.
TOM_SPIN_SPRITES = (
    TURKEY_SPRITES["tom"]["strut"],
    ("k......h..", "T.....hhk.", "Td....hr..", "Td....br..", "Tdbbbbbbb.", "Tdbiiiibbb", "Tdbiiibbbb", "Tdbbbbbbb.", ".dbbbbbb..", "...l..l..."),
    ("....kkkkkkk....", "..kkTTTTTTTkk..", ".kTTdddddddTTk.", "kTTdTTTTTTTdTTk", "kTdTTTTTTTTTdTk", "kTdTTTiiiTTTdTk", "kTdTTiiiiiTTdTk", ".kdTiiiiiiiTdk.", "....bbiiibb....", ".....l...l....."),
)
# Roast turkey in profile on a platter, its near drumstick raised: f paper frill, o bone, d drumstick, G golden skin,
# H highlights, g browned edge, p platter, v parsley, r cranberries.
DINNER_SPRITE = (
    ".............f.f.",
    ".............fff.",
    "..............o..",
    "....GGGGGG...oo..",
    "..GGGHHHGGGGdd...",
    ".GGHHHGGGGGdddd..",
    ".GGHGGGGGGddddd..",
    ".GGGGGGGGGGdddg..",
    "..gGGGGGGGGGgg...",
    "...ggggggggggg...",
    "vrppppppppppppprv",
)
# Muted on purpose: the frame grade pushes golden browns to a flat red-orange.
DINNER_COLORS = {"f": (250, 250, 248), "o": (232, 222, 204), "d": (150, 100, 62), "G": (176, 124, 76), "H": (222, 182, 124), "g": (118, 78, 48), "p": (184, 182, 180), "v": (70, 140, 60), "r": (176, 40, 52)}
# Steam rises in wisps from the top of the roast's back (column offsets from the table's center), each a chain of
# drifting puffs starting just above the skin.
STEAM_WISPS = (-4, -2, 0)
STEAM_PUFFS = 5
STEAM_RATE = 0.32
STEAM_RISE = 10
STEAM_BASE_ROW = TOM_TABLE_FEET - len(DINNER_SPRITE) + next(row for row, line in enumerate(DINNER_SPRITE) if "G" in line)
STEAM_OPACITY = 0.55
STEAM_COLOR = (238, 238, 242)


def dinner_seconds(environment: "OutsideEnvironment") -> float | None:
    """Seconds from DINNER_HOUR on Thanksgiving's displayed date (negative before it), or None on other days."""
    moment = environment.moment
    if moment is None or THANKSGIVING not in holiday_features(environment):
        return None
    # DINNER_HOUR as an absolute time, so the story starts on it exactly across DST.
    return moment.timestamp() - datetime(moment.year, moment.month, moment.day, DINNER_HOUR, tzinfo=moment.tzinfo).timestamp()


def before_dinner(environment: "OutsideEnvironment", elapsed: float, end: float) -> bool:
    """Whether something that ends at animation time `end` is over before the dinner story starts. Hens and the eagle
    use it so nothing wanders through the dinner."""
    age = dinner_seconds(environment)
    return age is None or end <= elapsed - age


# Walking front-on: the bottom rows of each stride, replacing those of the standing sprite.
PILGRIM_STRIDES = {"man": ((".WW.WW..", "KKK.KKK."), ("KKK.WW..", "....KKK."), (".WW.KKK.", "KKK.....")), "woman": ((".K...K..",), (".K......",), (".....K..",))}
# Without their hanging arms, for carrying; the arms are drawn from the shoulder row to wherever the hands are.
PILGRIM_ARMLESS = {
    "man": ("..KKK...", "..KGK...", "KKKKKKK.", "..ESE...", "..SSS...", ".WWWWW..", "CCWWWCC.", ".CCCCC..", ".CCGCC..", ".CCCCC..", ".BBBBB..", ".BB.BB..", ".WW.WW..", "KKK.KKK."),
    "woman": ("..WWW...", ".WWWWW..", ".WESEW..", ".WSSSW..", ".WWWWW..", "DDWWWDD.", ".DDDDD..", ".DWWWD..", ".DWWWD..", ".DWWWD..", "DDWWWDD.", "DDDDDDD.", ".K...K.."),
}
# (shoulder row in PILGRIM_ARMLESS, sleeve part) of each pilgrim.
PILGRIM_SHOULDERS = {"man": (6, "C"), "woman": (5, "D")}


def with_legs(rows: tuple[str, ...], kind: str, stride: int) -> tuple[str, ...]:
    """`rows` with the legs of a stride: standing, one foot up, standing, the other foot up, in turn."""
    legs = PILGRIM_STRIDES[kind][(0, 1, 0, 2)[stride % 4]]
    return rows[: len(rows) - len(legs)] + legs


@dataclass(frozen=True)
class DinnerPilgrim:
    x: float
    feet: int
    rows: tuple[str, ...]
    # The hands' row while they hold the table; None when the arms hang as drawn in `rows`.
    hands: int | None


def dinner_pilgrims(age: float, elapsed: float, seed: int, out: bool) -> list[DinnerPilgrim]:
    """The pilgrims during the dinner story: walking off (only if they were out), carrying the table in, lowering it,
    then stepping out either side of it to stand as usual."""
    pilgrims = []
    for index, (kind, x, feet) in enumerate(PILGRIMS):
        grip = TABLE_LEFT + TABLE_GRIPS[index]
        if age < DINNER_CARRY_START:
            travelled = PILGRIM_WALK_SPEED * age
            if out and x + travelled - 4 < WIDTH:
                pilgrims.append(DinnerPilgrim(x + travelled, feet, with_legs(PILGRIM_SPRITES[kind]["stand"], kind, int(travelled / 2)), None))
        elif age < DINNER_SET:
            left = carried_table_left(age)
            pilgrims.append(DinnerPilgrim(left + TABLE_GRIPS[index], feet, with_legs(PILGRIM_ARMLESS[kind], kind, (WIDTH + 1 - left) // 2), TABLE_CARRY_HANDS))
        elif age < DINNER_STEP_ASIDE:
            hands = TABLE_CARRY_HANDS + (TABLE_GROUND_HANDS - TABLE_CARRY_HANDS) * smoothstep(DINNER_SET, DINNER_SET + DINNER_LOWER_SECONDS, age)
            pilgrims.append(DinnerPilgrim(grip, feet, PILGRIM_ARMLESS[kind], round(hands)))
        else:
            target, row = DINNER_PILGRIMS[index]
            distance = abs(target - grip)
            travelled = min(distance, PILGRIM_WALK_SPEED * (age - DINNER_STEP_ASIDE))
            if travelled < distance:
                rows = with_legs(PILGRIM_SPRITES[kind]["stand"], kind, int(travelled / 2) + 1)
            else:
                rows = PILGRIM_SPRITES[kind][pilgrim_pose(index, elapsed, seed)]
            pilgrims.append(DinnerPilgrim(grip + math.copysign(travelled, target - grip), row, rows, None))
    return pilgrims


def carried_table_left(age: float) -> int:
    """The carried table's left column, whole so the table and both pilgrims holding it move in step."""
    return WIDTH + 1 - round(DINNER_CARRY_SPEED * (age - DINNER_CARRY_START))


def dinner_table(age: float) -> tuple[int, int] | None:
    """(left column, hands' row) of the table once the pilgrims bring it in; it rests on their hands."""
    if age < DINNER_CARRY_START:
        return None
    if age < DINNER_SET:
        return carried_table_left(age), TABLE_CARRY_HANDS
    if age < DINNER_STEP_ASIDE:
        return TABLE_LEFT, round(TABLE_CARRY_HANDS + (TABLE_GROUND_HANDS - TABLE_CARRY_HANDS) * smoothstep(DINNER_SET, DINNER_SET + DINNER_LOWER_SECONDS, age))
    return TABLE_LEFT, TABLE_GROUND_HANDS


@dataclass(frozen=True)
class DinnerTom:
    x: float
    feet: float
    facing: int
    pose: str
    # Turns spun so far and how blurred he is (0-1), while he spins.
    turns: float | None = None
    blur: float = 0.0


def dinner_tom(age: float, elapsed: float, seed: int) -> DinnerTom | None:
    """The tom's part in the story, from when he heads for the table until he is served; None outside it."""
    if not DINNER_TOM <= age < DINNER_SERVED:
        return None
    # Where he was when he set off, a pure function of the animation clock at that moment.
    x0, feet0, _, facing, _ = tom_state(elapsed - (age - DINNER_TOM), seed)
    target = (float(TABLE_CENTER), TURKEY_FEET_ROWS[1])
    if target[0] != x0:
        facing = 1 if target[0] > x0 else -1
    if age < DINNER_HOP:
        distance = math.dist((x0, feet0), target)
        speed = max(TURKEY_SPEED, distance / (TOM_APPROACH_SECONDS - 0.5))
        travelled = min(distance, speed * (age - DINNER_TOM))
        progress = travelled / distance if distance else 1.0
        x, feet = x0 + (target[0] - x0) * progress, feet0 + (target[1] - feet0) * progress
        if travelled >= distance:
            return DinnerTom(x, target[1], facing, "stand")
        if speed > 3 * TURKEY_SPEED:
            up = int(travelled / TOM_RUN_STRIDE) % 2 == 0
            return DinnerTom(x, round(feet) - int(up), facing, "run_up" if up else "run_down")
        return DinnerTom(x, round(feet), facing, "step" if int(travelled / 2) % 2 else "stand")
    if age < DINNER_HOP + TOM_HOP_SECONDS:
        u = (age - DINNER_HOP) / TOM_HOP_SECONDS
        feet = target[1] + (TOM_TABLE_FEET - target[1]) * u - TOM_HOP_HEIGHT * math.sin(math.pi * u)
        return DinnerTom(target[0], feet, facing, "run_up" if int((age - DINNER_HOP) / 0.12) % 2 == 0 else "run_down")
    if age < DINNER_SPIN:
        held = age - DINNER_HOP - TOM_HOP_SECONDS
        return DinnerTom(target[0], TOM_TABLE_FEET, 1, "gobble" if held % TURKEY_GOBBLE_PERIOD > TURKEY_GOBBLE_PERIOD - TURKEY_GOBBLE_SECONDS else "strut")
    spun = age - DINNER_SPIN
    slow, fast = SPIN_RATES
    growth = math.log(fast / slow) / SPIN_SECONDS
    early = min(spun, SPIN_SECONDS)
    turns = slow / growth * (math.exp(growth * early) - 1) + fast * (spun - early)
    rate = slow * math.exp(growth * early)
    return DinnerTom(target[0], TOM_TABLE_FEET, 1, "spin", turns, smoothstep(*SPIN_BLUR_RATES, rate))


def tom_spin_layers() -> tuple[tuple[np.ndarray, ...], np.ndarray]:
    """Premultiplied RGBA float arrays of the tom's spin frames (front, right, back, left), bottom-aligned and centered
    on one canvas, and of their blur: each row smeared into bands of its average color, as opaque as the frames cover it."""
    width, height = max(len(rows[0]) for rows in TOM_SPIN_SPRITES), max(len(rows) for rows in TOM_SPIN_SPRITES)
    colors = TURKEY_COLORS["tom"]
    front, side, back = TOM_SPIN_SPRITES
    frames = []
    for rows, facing in ((front, 1), (side, 1), (back, 1), (side, -1)):
        layer = np.zeros((height, width, 4), dtype=np.float32)
        left = (width - 1) // 2 - (len(rows[0]) - 1) // 2
        for row, line in enumerate(rows):
            for column, char in enumerate(line if facing > 0 else line[::-1]):
                if char != ".":
                    layer[height - len(rows) + row, left + column] = (*colors[char], 1.0)
        frames.append(layer)
    stack = np.stack(frames)
    band = stack[..., :3].sum(axis=(0, 2)) / np.maximum(stack[..., 3].sum(axis=(0, 2)), 1e-6)[:, None]
    alpha = np.clip(stack[..., 3].mean(axis=0) * SPIN_BLUR_DENSITY, 0, 1)
    return tuple(frames), np.concatenate((band[:, None, :] * alpha[..., None], alpha[..., None]), axis=2)


TOM_SPIN_FRAMES, TOM_SPIN_BLUR = tom_spin_layers()


def draw_spinning_tom(image: Image.Image, tom: DinnerTom, illumination: float):
    frame = TOM_SPIN_FRAMES[math.floor(tom.turns * 4) % 4]
    layer = frame + (TOM_SPIN_BLUR - frame) * tom.blur
    alpha = layer[..., 3:]
    rgb = np.where(alpha > 0, layer[..., :3] / np.maximum(alpha, 1e-6), 0)
    height, width = layer.shape[:2]
    # Glints sweep across the blur as he turns, flickering at full speed.
    for offset in (0.0, 0.5):
        column = (width - 1) // 2 + round(SPIN_GLINT_REACH * math.sin(2 * math.pi * (tom.turns + offset)))
        rows = slice(*SPIN_GLINT_ROWS)
        rgb[rows, column] += (np.array(SPIN_GLINT, dtype=np.float32) - rgb[rows, column]) * (0.5 * tom.blur * (alpha[rows, column] > 0))
    rgb *= illumination
    patch = Image.fromarray(np.round(np.concatenate((rgb, alpha * 255), axis=2)).clip(0, 255).astype(np.uint8), "RGBA")
    image.paste(patch, (round(tom.x) - (width - 1) // 2, round(tom.feet) - height + 1), patch)


def draw_poof(image: Image.Image, age: float, center: tuple[float, float], illumination: float):
    """A cartoon poof: a bright puff that bursts into a ring of smoke balls, swelling and fading."""
    u = (age - DINNER_POOF) / POOF_SECONDS
    if not 0 <= u < 1:
        return
    cx, cy = center
    light, shade = (tuple(round(value * max(illumination, 0.5)) for value in color) for color in POOF_COLORS)
    overlay = Image.new("RGBA", (WIDTH, HEIGHT))
    d = ImageDraw.Draw(overlay)
    fade = round(255 * (1 - u) ** 1.5)
    spread = 2 + (POOF_RADIUS - 2) * (1 - (1 - u) ** 2)
    if u < 0.25:
        core = 5 * (1 - u / 0.25) + 1
        d.ellipse((cx - core, cy - core, cx + core, cy + core), fill=(*light, fade))
    for index in range(POOF_PUFFS):
        angle = 2 * math.pi * (index + 0.3 * unit_hash(index, 71)) / POOF_PUFFS
        reach = spread * (0.8 + 0.3 * unit_hash(index, 73))
        x, y = cx + math.cos(angle) * reach, cy + math.sin(angle) * reach * 0.8 - u * 2
        size = 1.6 + 1.2 * u + 0.6 * unit_hash(index, 79)
        d.ellipse((x - size, y - size, x + size, y + size), fill=(*(shade if math.sin(angle) > 0.3 else light), fade))
    image.paste(overlay, (0, 0), overlay)


def draw_steam(image: Image.Image, elapsed: float, wind: float, illumination: float):
    """Wisps of steam curling up off the roast, carried right by the wind and thinning as they rise."""
    d = ImageDraw.Draw(image)
    for wisp, offset in enumerate(STEAM_WISPS):
        for puff in range(STEAM_PUFFS):
            rise = (elapsed * STEAM_RATE + puff / STEAM_PUFFS + 0.37 * wisp) % 1
            x = round(TABLE_CENTER + offset + 1.2 * math.sin(rise * 6 + elapsed * 1.3 + wisp * 2) + rise * min(wind, 20) * 0.15)
            y = round(STEAM_BASE_ROW - rise * STEAM_RISE)
            opacity = STEAM_OPACITY * math.sin(math.pi * rise) * max(illumination, 0.4)
            for py in (y, y - 1):
                if 0 <= x < WIDTH and 0 <= py < HEIGHT:
                    d.point((x, py), fill=mix(image.getpixel((x, py)), STEAM_COLOR, opacity * (1 if py == y else 0.5)))


def draw_carried_pilgrim(d: ImageDraw.ImageDraw, kind: str, pilgrim: DinnerPilgrim, colors: dict[str, Color]):
    """An armless pilgrim with arms from the shoulders to the hands holding the table, outside the body's columns."""
    draw_standing_sprite(d, pilgrim.rows, pilgrim.x, pilgrim.feet, 1, colors)
    shoulder_index, sleeve = PILGRIM_SHOULDERS[kind]
    shoulder = pilgrim.feet - len(pilgrim.rows) + 1 + shoulder_index
    hands = pilgrim.hands
    step = -1 if hands < shoulder else 1
    for column in (round(pilgrim.x) - 4, round(pilgrim.x) + 4):
        for y in range(shoulder, hands + step, step):
            part = "S" if y == hands else "W" if y == hands - step else sleeve
            if 0 <= column < WIDTH and 0 <= y < HEIGHT:
                d.point((column, y), fill=colors[part])


def draw_thanksgiving_figures(image: Image.Image, palette: Palette, environment: "OutsideEnvironment", elapsed: float, seed: int):
    """The tom, any visiting hens and the pilgrims, back to front by the row each stands on; on a shared row the pilgrims
    stand behind the birds. From DINNER_HOUR the pilgrims bring out the table and the tom becomes dinner."""
    illumination = min(1.0, max(palette.leaf_light) / max(DAY.leaf_light))

    def lit(colors: dict[str, Color]) -> dict[str, Color]:
        return {char: tuple(round(value * illumination) for value in color) for char, color in colors.items()}

    d = ImageDraw.Draw(image)

    def sprite(rows, x, row, facing, colors):
        return lambda: draw_standing_sprite(d, rows, x, round(row), facing, colors)

    age = dinner_seconds(environment)
    story = age is not None and age >= 0
    # (feet row, layer on a shared row, draw): the table sits behind anyone on its row, and what stands on it
    # (the tom, then his dinner) in front of it.
    figures = []
    tom = dinner_tom(age, elapsed, seed) if story else None
    tom_colors = lit(TURKEY_COLORS["tom"])
    if tom is not None:
        layer = (TABLE_FEET, -0.5) if age >= DINNER_HOP else (round(tom.feet), 1)
        if tom.pose == "gobble":
            tom_colors["r"] = TURKEY_GOBBLE_WATTLE
        if tom.turns is not None:
            figures.append((*layer, lambda: draw_spinning_tom(image, tom, illumination)))
        else:
            figures.append((*layer, sprite(TURKEY_SPRITES["tom"][tom.pose], tom.x, tom.feet, tom.facing, tom_colors)))
    elif not story or age < DINNER_TOM:
        x, feet, lift, facing, pose = tom_state(elapsed, seed)
        if pose == "gobble":
            tom_colors["r"] = TURKEY_GOBBLE_WATTLE
        figures.append((feet, 1, sprite(TURKEY_SPRITES["tom"][pose], x, feet - lift, facing, tom_colors)))
    visit = turkey_state(environment, elapsed, seed)
    if visit is not None:
        hen_colors = lit(TURKEY_COLORS["hen"])
        for index in range(len(visit.hens)):
            x, feet, facing, pose = turkey_pose(visit, index, elapsed, seed)
            figures.append((feet, 1, sprite(TURKEY_SPRITES["hen"][pose], x, feet, facing, hen_colors)))
    pilgrim_colors = lit(PILGRIM_COLORS)
    if story:
        table = dinner_table(age)
        if table is not None:
            left, hands = table
            # In front of the pilgrims while they hold it, so it stays in sight as they lower it; behind anyone on its row
            # once they have stepped clear.
            layer = (TABLE_FEET + 1, 2) if age < DINNER_TOM else (TABLE_FEET, -1)
            figures.append((*layer, sprite(TABLE_SPRITE, left + len(TABLE_SPRITE[0]) // 2, hands + len(TABLE_SPRITE) - 3, 1, lit(TABLE_COLORS))))
        if age >= DINNER_SERVED:
            figures.append((TABLE_FEET, -0.5, sprite(DINNER_SPRITE, TABLE_CENTER, TOM_TABLE_FEET, 1, lit(DINNER_COLORS))))
        for index, pilgrim in enumerate(dinner_pilgrims(age, elapsed, seed, pilgrims_out(environment))):
            kind = PILGRIMS[index][0]
            if pilgrim.hands is None:
                figures.append((pilgrim.feet, 0, sprite(pilgrim.rows, pilgrim.x, pilgrim.feet, 1, pilgrim_colors)))
            else:
                figures.append((pilgrim.feet, 0, lambda kind=kind, pilgrim=pilgrim: draw_carried_pilgrim(d, kind, pilgrim, pilgrim_colors)))
    elif pilgrims_out(environment):
        for index, (kind, x, feet) in enumerate(PILGRIMS):
            figures.append((feet, 0, sprite(PILGRIM_SPRITES[kind][pilgrim_pose(index, elapsed, seed)], x, feet, 1, pilgrim_colors)))
    for _, _, draw in sorted(figures, key=lambda figure: figure[:2]):
        draw()
    if story and age >= DINNER_SERVED:
        draw_steam(image, elapsed, environment.weather.wind or 0, illumination)
    if story:
        draw_poof(image, age, (TABLE_CENTER, TOM_TABLE_FEET - 5), illumination)


# On July 4 a hotdog mascot in sunglasses now and then walks in along the front of the meadow with a ketchup bottle in
# one glove and a mustard bottle in the other, performs a routine between the flag and the cannon (a groove, a round of
# squirting both condiments out to the sides, a headspin) and walks off the other side.
# Deer, foxes, rabbits, songbirds, the eagle and the owl stay away for the whole July 4 scene.
HOTDOG = "hotdog"
HOTDOG_SLOT_SECONDS = 80
HOTDOG_CHANCE = 0.45
HOTDOG_SPEED = 10
HOTDOG_FEET_ROW = 31
HOTDOG_DANCE_COLUMNS = (58, 76)
HOTDOG_STEP_SECONDS = 0.2
HOTDOG_TICK_SECONDS = 0.15
# Facing the viewer: S sausage, B bun, b bun shade, M mustard, K sunglasses, G their glint, m mouth. From behind the
# bun's hinge hides the sausage; from the side one bun half does, and the mustard shows along his front.
HOTDOG_BODIES = {
    "front": (
        "....SSS....",
        "...SSSSS...",
        "..KKKKKKK..",
        "...GKSGK...",
        "...SSSSS...",
        "..BSmmmSB..",
        ".bBSSMSSBb.",
        ".bBSMSSSBb.",
        ".bBSSMSSBb.",
        ".bBSSSMSBb.",
        ".bBSSMSSBb.",
        ".bBBSSSBBb.",
        "..bbbbbbb..",
    ),
    "back": (
        "....SSS....",
        "...SSSSS...",
        "..KSSSSSK..",
        "...SSSSS...",
        "...SSSSS...",
        "..BBSSSBB..",
        ".bBBBSBBBb.",
        ".bBBBBBBBb.",
        ".bBBBBBBBb.",
        ".bBBBBBBBb.",
        ".bBBBBBBBb.",
        ".bBBBBBBBb.",
        "..bbbbbbb..",
    ),
    "side": (
        "....SSS....",
        "...SSSSS...",
        "...SSSKKK..",
        "...SSSSGK..",
        "...SSSSS...",
        "..bBBSSm...",
        "..bBBSSM...",
        "..bBBSMS...",
        "..bBBSSM...",
        "..bBBSMS...",
        "..bBBSSM...",
        "..bBBBSS...",
        "...bbbb....",
    ),
}
HOTDOG_BODIES["side_l"] = tuple(row[::-1] for row in HOTDOG_BODIES["side"])
# l legs, R sneakers. Splits and the squat are one row, so the body drops a row.
HOTDOG_LEGS = {"stand": ("....l.l....", "...RR.RR..."), "stride": ("...l...l...", "..RR...RR.."), "kick": ("....l..lRR.", "...RR......"), "squat": (".RRl...lRR.",), "split": ("RRlllllllRR",), "side": ("....ll.....", "....RRR...."), "slide": ("...l..l....", "..RR..RR...")}
HOTDOG_LEGS["kick_l"] = tuple(row[::-1] for row in HOTDOG_LEGS["kick"])
HOTDOG_LEGS["side_l"] = tuple(row[::-1] for row in HOTDOG_LEGS["side"])
HOTDOG_LEGS["slide_l"] = tuple(row[::-1] for row in HOTDOG_LEGS["slide"])
# The left arm as (column, row) overlays on the body: a arm, W glove, then the bottle from the glove out to its cap.
# The right arm mirrors it. Columns left of the body need the sprite's margin.
HOTDOG_MARGIN = 3
HOTDOG_ARMS = {
    "down": ((0, 7, "a"), (0, 8, "W"), (0, 9, "x"), (0, 10, "x"), (0, 11, "z")),
    "fwd": ((0, 6, "a"), (0, 7, "W"), (0, 8, "x"), (0, 9, "x"), (0, 10, "z")),
    "back": ((0, 8, "a"), (0, 9, "W"), (0, 10, "x"), (0, 11, "x"), (0, 12, "z")),
    "up": ((1, 5, "a"), (0, 4, "a"), (0, 3, "W"), (0, 2, "x"), (0, 1, "x"), (0, 0, "z")),
    "out": ((0, 6, "W"), (-1, 6, "x"), (-2, 6, "x"), (-3, 6, "z")),
    "aim": ((1, 5, "a"), (0, 4, "W"), (-1, 3, "x"), (-2, 2, "x"), (-3, 1, "z")),
    "low": ((0, 7, "a"), (0, 8, "W"), (-1, 9, "x"), (-2, 10, "x"), (-3, 11, "z")),
}
# The ketchup is in his right glove (the viewer's left while he faces out): k bottle, c its cap; the mustard bottle y
# has a red cap r.
HOTDOG_BOTTLES = {"left": ("k", "c"), "right": ("y", "r")}
HOTDOG_COLORS = {"S": (210, 74, 48), "B": (240, 184, 100), "b": (178, 116, 56), "M": (255, 222, 30), "K": (10, 10, 14), "G": (180, 220, 255), "m": (92, 20, 20), "a": (178, 116, 56), "W": (246, 246, 240), "l": (52, 36, 30), "R": (224, 28, 40), "k": (196, 18, 22), "c": (246, 246, 240), "y": (255, 214, 24), "r": (224, 28, 40)}
# What each cap squirts, and where it lands.
HOTDOG_SAUCES = {"c": (204, 16, 16), "r": (255, 200, 0)}
HOTDOG_SQUIRT_SPEED = 26
HOTDOG_SQUIRT_LOFT = 7
HOTDOG_SQUIRT_GRAVITY = 50
# A squeezed bottle sends out a drop this often; at the frame rate they join into a stream.
HOTDOG_SQUIRT_SECONDS = 0.015
HOTDOG_SPLAT_SECONDS = 1.2


def hotdog_move(view, left, right, legs, ticks, lift=0, sway=0, turn=0, squirt=""):
    """One move of the routine, held for `ticks`; `squirt` names the caps ("c" ketchup, "r" mustard) being squeezed."""
    return ((view, left, right, legs, lift, sway, turn, squirt), ticks)


def hotdog_spin(views, legs, ticks, turn=0, arms=("up", "up"), lift=0):
    return tuple(hotdog_move(view, *arms, leg, ticks, lift, 0, turn) for view, leg in zip(views, legs))


HOTDOG_TURNS = ("front", "side", "back", "side_l")
# Each act is a list of moves. The groove pumps the bottles overhead, kicks, shimmies, strikes disco points,
# moonwalks, pirouettes and jumps.
HOTDOG_ACTS = {
    "groove": (
        *(hotdog_move("front", "up", "up", "stride", 2, 1), hotdog_move("front", "down", "down", "stand", 2)) * 2,
        hotdog_move("front", "down", "up", "kick", 2, 0, 1),
        hotdog_move("front", "down", "down", "stand", 1),
        hotdog_move("front", "up", "down", "kick_l", 2, 0, -1),
        hotdog_move("front", "down", "down", "stand", 1),
        *(hotdog_move("front", "out", "out", "stand", 1, 0, side) for side in (1, -1) * 4),
        *(hotdog_move("front", "aim", "low", "kick_l", 3), hotdog_move("front", "low", "aim", "kick", 3)) * 2,
        *(hotdog_move("side", "down", "down", legs, 1, 0, sway) for sway, legs in zip(range(0, -6, -1), ("side", "slide") * 3)),
        *(hotdog_move("side_l", "down", "down", legs, 1, 0, sway) for sway, legs in zip(range(-6, 0), ("side_l", "slide_l") * 3)),
        *hotdog_spin(HOTDOG_TURNS * 2, ("stand", "side", "stand", "side_l") * 2, 1, lift=1),
        hotdog_move("front", "up", "up", "stand", 2, 1),
        hotdog_move("front", "down", "down", "squat", 1),
        hotdog_move("front", "up", "up", "stride", 3, 2),
        hotdog_move("front", "out", "out", "split", 5),
        hotdog_move("front", "up", "up", "stand", 3),
    ),
    # He whips the bottles out and squirts each to its own side, trades shots faster and faster, sprays both, then
    # lobs both in high arcs while wiggling.
    "squirt": (
        hotdog_move("front", "out", "out", "stand", 3),
        hotdog_move("front", "out", "out", "kick_l", 4, 0, 0, 0, "c"),
        hotdog_move("front", "out", "out", "stand", 1),
        hotdog_move("front", "out", "out", "kick", 4, 0, 0, 0, "r"),
        hotdog_move("front", "out", "out", "stand", 1),
        *(hotdog_move("front", "out", "out", legs, 2, 0, 0, 0, cap) for legs, cap in (("kick_l", "c"), ("kick", "r")) * 3),
        hotdog_move("front", "out", "out", "stride", 6, 0, 0, 0, "cr"),
        hotdog_move("front", "aim", "aim", "stand", 2),
        *(hotdog_move("front", "aim", "aim", legs, 2, 0, sway, 0, "cr") for legs, sway in (("stand", 1), ("stride", 0), ("stand", -1), ("stride", 0)) * 2),
        hotdog_move("front", "up", "up", "stride", 3, 1),
        hotdog_move("front", "up", "up", "stand", 3),
    ),
    # He drops to a squat, tips onto his head and spins, faster and faster, holds a freeze in the splits, then rolls back
    # up and throws the bottles high.
    "headspin": (
        hotdog_move("front", "down", "down", "squat", 3),
        hotdog_move("front", "out", "out", "squat", 2, 0, 0, 1),
        hotdog_move("front", "out", "out", "stand", 3, 0, 0, 2),
        *hotdog_spin(HOTDOG_TURNS * 2, ("stride", "side", "kick", "side_l") * 2, 2, 2, ("out", "out")),
        *hotdog_spin(HOTDOG_TURNS * 5, ("stride", "side", "kick_l", "side_l", "stride", "side", "kick", "side_l") * 3, 1, 2, ("out", "out")),
        hotdog_move("front", "out", "out", "split", 7, 0, 0, 2),
        hotdog_move("front", "out", "out", "squat", 2, 0, 0, 3),
        hotdog_move("front", "down", "down", "squat", 2),
        hotdog_move("front", "up", "up", "stride", 2, 2),
        hotdog_move("front", "up", "up", "stand", 4),
    ),
}
# The routine always opens with the groove; the squirting and the headspin follow in either order.
HOTDOG_ROUTINES = (("groove", "squirt", "headspin"), ("groove", "headspin", "squirt"))


@lru_cache(maxsize=4)
def hotdog_frames(acts: tuple[str, ...]) -> tuple[tuple, ...]:
    """The routine as one move per tick."""
    return tuple(move for act in acts for move, ticks in HOTDOG_ACTS[act] for _ in range(ticks))


@dataclass(frozen=True)
class HotdogVisit:
    start: float
    enter: float
    spot: float
    leave: float
    acts: tuple[str, ...]

    @property
    def walk_in(self) -> float:
        return abs(self.spot - self.enter) / HOTDOG_SPEED

    @property
    def dance(self) -> float:
        return len(hotdog_frames(self.acts)) * HOTDOG_TICK_SECONDS

    @property
    def end(self) -> float:
        # Walking off takes longer than his last squirt takes to land and soak in.
        return self.start + self.walk_in + self.dance + abs(self.leave - self.spot) / HOTDOG_SPEED


@dataclass(frozen=True)
class HotdogPose:
    x: float
    lift: int
    sprite: tuple[str, ...]
    # Condiment in flight or on the ground: (column, row, color, opacity).
    drops: tuple[tuple[int, int, Color, float], ...] = ()


@lru_cache(maxsize=8)
def hotdog_visit(slot: int, seed: int) -> HotdogVisit | None:
    """The mascot's visit in this slot, if any; it never spans two slots."""
    rng = random.Random(seed * 6007 + slot * 90001 + 53)
    if rng.random() >= HOTDOG_CHANCE:
        return None
    # He starts and ends just out of frame, half his width past the edge.
    edges = (-6.0, WIDTH + 5.0)
    enter, leave = edges if rng.random() < 0.5 else edges[::-1]
    visit = HotdogVisit(0.0, enter, rng.uniform(*HOTDOG_DANCE_COLUMNS), leave, rng.choice(HOTDOG_ROUTINES))
    duration = visit.end
    return replace(visit, start=slot * HOTDOG_SLOT_SECONDS + rng.uniform(0, HOTDOG_SLOT_SECONDS - duration))


def hotdog_allowed(environment: "OutsideEnvironment") -> bool:
    return HOTDOG in holiday_features(environment)


def hotdog_visit_shown(environment: "OutsideEnvironment", visit: HotdogVisit, seed: int) -> bool:
    return not dog_allowed(environment) or next(dog_outings_between(seed, visit.start, visit.end), None) is None


@lru_cache(maxsize=128)
def hotdog_sprite(view: str, left: str, right: str, legs: str, turn: int = 0) -> tuple[str, ...]:
    """The mascot, turned `turn` quarter turns counterclockwise, with blank rows trimmed so whatever is lowest (feet,
    head or side) rests on the ground. Side views hide the arms and bottles behind the body."""
    body = HOTDOG_BODIES[view]
    width = len(body[0])
    pad = "." * HOTDOG_MARGIN
    rows = [list(pad + line + pad) for line in (*body, *HOTDOG_LEGS[legs])]
    if view in ("front", "back"):
        # From behind, his right glove (the ketchup) is on the viewer's right.
        sides = (("left", left, False), ("right", right, True)) if view == "front" else (("right", left, False), ("left", right, True))
        for bottle_side, arm, mirrored in sides:
            bottle, cap = HOTDOG_BOTTLES[bottle_side]
            for column, row, char in HOTDOG_ARMS[arm]:
                column = width - 1 - column if mirrored else column
                rows[row][HOTDOG_MARGIN + column] = {"x": bottle, "z": cap}.get(char, char)
    for _ in range(turn % 4):
        rows = [[line[len(rows[0]) - 1 - r] for line in rows] for r in range(len(rows[0]))]
    lines = ["".join(line) for line in rows]
    while lines and set(lines[-1]) == {"."}:
        lines.pop()
    while lines and set(lines[0]) == {"."}:
        lines.pop(0)
    return tuple(lines)


@lru_cache(maxsize=64)
def hotdog_nozzles(sprite: tuple[str, ...]) -> tuple[tuple[str, int, int, float, float], ...]:
    """Each bottle cap in the sprite as (cap, column, row, x, y), with (x, y) the unit direction the bottle points."""
    nozzles = []
    for row, line in enumerate(sprite):
        for column, char in enumerate(line):
            if char not in HOTDOG_SAUCES:
                continue
            bottle = HOTDOG_BOTTLES["left" if char == HOTDOG_BOTTLES["left"][1] else "right"][0]
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1)):
                r, c = row - dy, column - dx
                if 0 <= r < len(sprite) and 0 <= c < len(line) and sprite[r][c] == bottle:
                    length = math.hypot(dx, dy)
                    nozzles.append((char, column, row, dx / length, dy / length))
                    break
    return tuple(nozzles)


def hotdog_frame_pose(visit: HotdogVisit, frame: tuple) -> tuple[float, int, tuple[str, ...]]:
    view, left, right, legs, lift, sway, turn, _ = frame
    return visit.spot + sway, lift, hotdog_sprite(view, left, right, legs, turn)


@lru_cache(maxsize=4)
def hotdog_squirts(visit: HotdogVisit) -> dict[str, np.ndarray]:
    """Every drop the routine squirts, as arrays: when (seconds into the routine) and where it leaves its cap, its
    velocity, how long it flies before it lands, and its sauce. Each drop leaves its cap on a tick that squeezes it and
    then flies on its own, so a stream keeps arcing after the squeeze stops and lands as a splat."""
    frames = hotdog_frames(visit.acts)
    g = HOTDOG_SQUIRT_GRAVITY
    drops = []
    for index in range(round(len(frames) * HOTDOG_TICK_SECONDS / HOTDOG_SQUIRT_SECONDS)):
        squeezed = index * HOTDOG_SQUIRT_SECONDS
        frame = frames[min(math.floor(squeezed / HOTDOG_TICK_SECONDS), len(frames) - 1)]
        if not frame[7]:
            continue
        x, lift, sprite = hotdog_frame_pose(visit, frame)
        left = round(x) - (len(sprite[0]) - 1) // 2
        top = HOTDOG_FEET_ROW - lift - len(sprite) + 1
        for cap, column, row, dx, dy in hotdog_nozzles(sprite):
            if cap not in frame[7]:
                continue
            vx, vy = dx * HOTDOG_SQUIRT_SPEED, dy * HOTDOG_SQUIRT_SPEED - HOTDOG_SQUIRT_LOFT
            # The drop starts a step beyond the cap, so the stream leaves the nozzle.
            px, py = left + column + dx, top + row + dy
            # It lands when py + vy t + g t^2 / 2 reaches the ground.
            landed = (-vy + math.sqrt(vy * vy + 2 * g * max(0.0, HOTDOG_FEET_ROW - py))) / g
            drops.append((squeezed, px, py, vx, vy, landed, "".join(HOTDOG_SAUCES).index(cap)))
    columns = np.array(drops, dtype=float).reshape(-1, 7).T
    return dict(zip(("squeezed", "x", "y", "vx", "vy", "landed", "sauce"), columns))


def hotdog_drops(visit: HotdogVisit, dancing: float) -> tuple[tuple[int, int, Color, float], ...]:
    """The condiment in flight or soaking in `dancing` seconds into the routine."""
    squirts = hotdog_squirts(visit)
    age = dancing - squirts["squeezed"]
    shown = (age > 0) & (age < squirts["landed"] + HOTDOG_SPLAT_SECONDS)
    if not shown.any():
        return ()
    age, landed = age[shown], squirts["landed"][shown]
    flight = np.minimum(age, landed)
    xs = np.rint(squirts["x"][shown] + squirts["vx"][shown] * flight).astype(int)
    ys = np.rint(squirts["y"][shown] + squirts["vy"][shown] * flight + HOTDOG_SQUIRT_GRAVITY * flight * flight / 2).astype(int)
    opacities = np.where(age < landed, 1.0, 1 - (age - landed) / HOTDOG_SPLAT_SECONDS)
    sauces = tuple(HOTDOG_SAUCES.values())
    drops = {}
    for x, y, opacity, sauce in zip(xs.tolist(), ys.tolist(), opacities.tolist(), squirts["sauce"][shown].astype(int).tolist()):
        if 0 <= x < WIDTH and 0 <= y < HEIGHT and opacity > drops.get((x, y), (None, 0.0))[1]:
            drops[(x, y)] = (sauces[sauce], opacity)
    return tuple((x, y, color, opacity) for (x, y), (color, opacity) in drops.items())


def hotdog_state(environment: "OutsideEnvironment", elapsed: float, seed: int) -> HotdogPose | None:
    """The mascot's pose, or None. He skips any visit that would overlap the dog's time outside."""
    if not hotdog_allowed(environment):
        return None
    visit = hotdog_visit(math.floor(elapsed / HOTDOG_SLOT_SECONDS), seed)
    if visit is None or not visit.start <= elapsed < visit.end or not hotdog_visit_shown(environment, visit, seed):
        return None
    age = elapsed - visit.start
    dancing = age - visit.walk_in
    drops = hotdog_drops(visit, dancing) if dancing >= 0 else ()
    if 0 <= dancing < visit.dance:
        frames = hotdog_frames(visit.acts)
        x, lift, sprite = hotdog_frame_pose(visit, frames[min(math.floor(dancing / HOTDOG_TICK_SECONDS), len(frames) - 1)])
        return HotdogPose(x, lift, sprite, drops)
    if dancing < 0:
        origin, target, walked = visit.enter, visit.spot, age
    else:
        origin, target, walked = visit.spot, visit.leave, dancing - visit.dance
    heading = 1 if target > origin else -1
    step = math.floor(walked / HOTDOG_STEP_SECONDS) % 2
    # A one-row bob on each stride, swinging the bottles.
    arms = (("fwd", "back"), ("back", "fwd"))[step]
    return HotdogPose(origin + heading * HOTDOG_SPEED * walked, step, hotdog_sprite("front", *arms, ("stand", "stride")[step]), drops)


def draw_hotdog(image: Image.Image, palette: Palette, pose: HotdogPose | None):
    if pose is None:
        return
    illumination = min(1.0, max(palette.leaf_light) / max(DAY.leaf_light))
    # He stays readable after dark, when the fireworks are flying.
    shade = 0.35 + 0.65 * illumination
    colors = {char: tuple(round(value * shade) for value in color) for char, color in HOTDOG_COLORS.items()}
    draw_standing_sprite(ImageDraw.Draw(image), pose.sprite, pose.x, HOTDOG_FEET_ROW - pose.lift, 1, colors)
    for x, y, color, opacity in pose.drops:
        sauce = tuple(round(value * shade) for value in color)
        image.putpixel((x, y), sauce if opacity >= 1 else mix(image.getpixel((x, y)), sauce, opacity))


# On July 4 a Spirit of '76 fife and drum trio now and then marches along the front of the meadow: a drummer leads, a
# fifer with a bandaged head plays behind him and a flag bearer brings up the rear with the old thirteen-star flag. They
# halt between the flag and the cannon to mark time through a drum roll, turn to face the front one at a time, leader
# first, then turn back the same way and march off the other side. They skip the dog's outings and the hotdog mascot's
# visits.
FIFE_DRUM = "fife_drum"
FIFE_DRUM_SLOT_SECONDS = 110
FIFE_DRUM_CHANCE = 0.45
FIFE_DRUM_SPEED = 7
FIFE_DRUM_FEET_ROW = 31
# Columns between neighbours in the file.
FIFE_DRUM_SPACING = 11
# Where the fifer, in the middle, halts.
FIFE_DRUM_HALT_COLUMNS = (58, 72)
# Seconds they mark time on arriving.
FIFE_DRUM_MARK_SECONDS = (2.0, 4.0)
# Between one marcher's turn and the next.
FIFE_DRUM_TURN_SECONDS = 0.4
# From the last one facing the front to the first one turning back.
FIFE_DRUM_FRONT_SECONDS = 2.0
FIFE_DRUM_STEP_SECONDS = 0.25
FIFE_DRUM_ROLL_SECONDS = 0.08
FIFE_DRUM_WAVE_SECONDS = 0.15
FIFE_DRUM_WIDTH = 11
# Facing right, by row from the top of the head: K tricorn, H hair, S skin, E eye, w bandage, x its bloodstain,
# W stock, cross-belt and stockings, C coat, c sleeve, V waistcoat, F coat lining, B breeches, L shoes.
FIFE_DRUM_HEADS = {"hat": ("....KKK....", "..KKKKKKK..", "....HSES...", "....HSSS..."), "bandage": ("....HHH....", "...wxwww...", "....HSES...", "....HSSS...")}
FIFE_DRUM_TORSO = (".....WW....", "....CCVV...", "....CWVV...", "....CCWV...", "....CCVV...", "...FCCBB...")
# "lift" raises the front knee to mark time.
FIFE_DRUM_LEGS = {"stand": (".....BB....", ".....WW....", ".....WW....", ".....LLL..."), "stride": ("....BBBB...", "....W..W...", "...W....W..", "..LL....LL."), "lift": (".....BBBB..", ".....W..W..", ".....W..LL.", ".....LL....")}
# (column, row, char) overlays, rows counted like the sprite rows above.
# R hoops, D brass shell, Y its rope; t sticks. The near stick and the far one strike in turn.
FIFE_DRUM_DRUM = ((7, 7, "R"), (8, 7, "R"), (9, 7, "R"), (10, 7, "R"), (7, 8, "D"), (8, 8, "Y"), (9, 8, "D"), (10, 8, "Y"), (7, 9, "Y"), (8, 9, "D"), (9, 9, "Y"), (10, 9, "D"), (7, 10, "R"), (8, 10, "R"), (9, 10, "R"), (10, 10, "R"))
FIFE_DRUM_STICKS = {"near": ((5, 6, "c"), (6, 6, "S"), (7, 5, "t"), (8, 4, "t"), (9, 6, "t"), (10, 6, "t")), "far": ((5, 6, "c"), (6, 6, "S"), (7, 6, "t"), (8, 6, "t"), (9, 5, "t"), (10, 4, "t")), "both": ((5, 6, "c"), (6, 5, "S"), (7, 4, "t"), (8, 3, "t"), (9, 4, "t"), (10, 3, "t"))}
# f fife, held at his mouth.
FIFE_DRUM_FIFE = ((6, 5, "c"), (7, 4, "S"), (8, 3, "f"), (9, 3, "f"), (10, 3, "f"), (9, 4, "S"))
# P pole and g its finial; the flag flies behind the pole. b blue canton, s stars, R and W stripes.
FIFE_DRUM_POLE_COLUMN = 8
FIFE_DRUM_POLE_TOP = -8
FIFE_DRUM_BEARER = ((6, 6, "c"), (7, 6, "c"), (8, 6, "S"), (7, 5, "c"), (8, 4, "S"))
FIFE_DRUM_FLAG = ("RRRRbsb", "WWWWsbs", "RRRRbsb", "WWWWWWW", "RRRRRRR")
FIFE_DRUM_FLAG_TOP = -7
# Facing the viewer, with the same rows and overlays. The cross-belts cross on his chest; the drummer's sticks strike
# in turn ("left", "right") or both go up, the fifer holds his fife out to his right and the bearer holds the pole at
# his right side, the flag flying downwind.
FIFE_DRUM_FRONT_HEADS = {"hat": ("....KKK....", "..KKKKKKK..", "...HESEH...", "....SSS...."), "bandage": ("....HHH....", "...wwxww...", "...HESEH...", "....SSS....")}
FIFE_DRUM_FRONT_TORSO = ("....WWW....", "..CWVVVWC..", "..CCWVWCC..", "..CCVWVCC..", "..CCWVWCC..", "..CCBBBCC..")
FIFE_DRUM_FRONT_LEGS = ("...BBBBB...", "....W.W....", "....W.W....", "...LL.LL...")
FIFE_DRUM_FRONT_ARM = {"left": ((1, 5, "c"), (1, 6, "c"), (1, 7, "c"), (1, 8, "c"), (1, 9, "S")), "right": ((9, 5, "c"), (9, 6, "c"), (9, 7, "c"), (9, 8, "c"), (9, 9, "S"))}
FIFE_DRUM_FRONT_DRUM = tuple((column, row, line[column - 3]) for row, line in zip(range(7, 11), ("RRRRR", "DYDYD", "YDYDY", "RRRRR")) for column in range(3, 8))
FIFE_DRUM_FRONT_STICKS = {
    "left": ((1, 5, "c"), (1, 6, "c"), (2, 6, "S"), (2, 5, "t"), (2, 4, "t"), (9, 5, "c"), (9, 6, "c"), (8, 6, "S"), (7, 6, "t"), (6, 6, "t")),
    "right": ((9, 5, "c"), (9, 6, "c"), (8, 6, "S"), (8, 5, "t"), (8, 4, "t"), (1, 5, "c"), (1, 6, "c"), (2, 6, "S"), (3, 6, "t"), (4, 6, "t")),
    "up": ((1, 6, "c"), (1, 5, "c"), (1, 4, "S"), (0, 3, "t"), (0, 2, "t"), (9, 6, "c"), (9, 5, "c"), (9, 4, "S"), (10, 3, "t"), (10, 2, "t")),
}
FIFE_DRUM_FRONT_FIFE = ((0, 3, "f"), (1, 3, "f"), (2, 3, "f"), (3, 3, "f"), (1, 5, "c"), (1, 4, "S"), (3, 4, "S"), *FIFE_DRUM_FRONT_ARM["right"])
FIFE_DRUM_FRONT_POLE_COLUMN = 1
FIFE_DRUM_FRONT_BEARER = ((1, 6, "S"), *FIFE_DRUM_FRONT_ARM["right"])
FIFE_DRUM_COLORS = {"K": (24, 22, 28), "H": (110, 70, 40), "S": (232, 182, 140), "E": (54, 36, 30), "w": (240, 238, 228), "x": (176, 30, 34), "W": (236, 234, 222), "C": (40, 60, 136), "c": (30, 44, 104), "V": (222, 204, 160), "F": (176, 36, 40), "B": (206, 186, 140), "L": (26, 24, 30), "R": (206, 22, 44), "D": (214, 178, 96), "Y": (240, 238, 228), "t": (214, 170, 110), "f": (196, 150, 90), "P": (150, 110, 70), "g": (255, 204, 70), "b": (28, 46, 150), "s": (246, 246, 240)}


@dataclass(frozen=True)
class FifeDrumVisit:
    start: float
    heading: int
    # The fifer's column where they halt.
    halt: float
    # Seconds they mark time before turning to the front.
    mark: float

    @property
    def enter(self) -> float:
        """The fifer's column as the drummer steps in from just out of frame."""
        return -6.0 - FIFE_DRUM_SPACING if self.heading > 0 else WIDTH + 5.0 + FIFE_DRUM_SPACING

    @property
    def leave(self) -> float:
        """The fifer's column as the flag bearer steps out of frame."""
        return WIDTH + 5.0 + FIFE_DRUM_SPACING if self.heading > 0 else -6.0 - FIFE_DRUM_SPACING

    @property
    def march_in(self) -> float:
        return abs(self.halt - self.enter) / FIFE_DRUM_SPEED

    @property
    def halt_seconds(self) -> float:
        # Three turns to the front, the pause, three turns back and a beat before stepping off.
        return self.mark + 5 * FIFE_DRUM_TURN_SECONDS + FIFE_DRUM_FRONT_SECONDS

    def facing_front(self, index: int, halted: float) -> bool:
        """Whether marcher `index` (0 leads) faces the viewer `halted` seconds into the halt."""
        turn_in = self.mark + index * FIFE_DRUM_TURN_SECONDS
        return turn_in <= halted < turn_in + 2 * FIFE_DRUM_TURN_SECONDS + FIFE_DRUM_FRONT_SECONDS

    @property
    def end(self) -> float:
        return self.start + self.march_in + self.halt_seconds + abs(self.leave - self.halt) / FIFE_DRUM_SPEED


@dataclass(frozen=True)
class FifeDrumPose:
    # (column, rows lifted, sprite, facing) for each marcher, front to back.
    marchers: tuple[tuple[float, int, tuple[str, ...], int], ...]


@lru_cache(maxsize=8)
def fife_drum_visit(slot: int, seed: int) -> FifeDrumVisit | None:
    """The trio's visit in this slot, if any; it never spans two slots."""
    rng = random.Random(seed * 7121 + slot * 70003 + 17)
    if rng.random() >= FIFE_DRUM_CHANCE:
        return None
    visit = FifeDrumVisit(0.0, 1 if rng.random() < 0.5 else -1, rng.uniform(*FIFE_DRUM_HALT_COLUMNS), rng.uniform(*FIFE_DRUM_MARK_SECONDS))
    return replace(visit, start=slot * FIFE_DRUM_SLOT_SECONDS + rng.uniform(0, FIFE_DRUM_SLOT_SECONDS - visit.end))


def fife_drum_allowed(environment: "OutsideEnvironment") -> bool:
    return FIFE_DRUM in holiday_features(environment)


def hotdog_visits_between(seed: int, first: float, last: float):
    for slot in range(math.floor(first / HOTDOG_SLOT_SECONDS), math.floor(last / HOTDOG_SLOT_SECONDS) + 1):
        visit = hotdog_visit(slot, seed)
        if visit is not None and visit.start < last and visit.end > first:
            yield visit


def fife_drum_visit_shown(environment: "OutsideEnvironment", visit: FifeDrumVisit, seed: int) -> bool:
    """Whether a visit goes ahead: not while the dog is out or the hotdog mascot is on the meadow."""
    if dog_allowed(environment) and next(dog_outings_between(seed, visit.start, visit.end), None) is not None:
        return False
    return not hotdog_allowed(environment) or not any(hotdog_visit_shown(environment, other, seed) for other in hotdog_visits_between(seed, visit.start, visit.end))


@lru_cache(maxsize=128)
def fife_drum_sprite(role: str, legs: str, hands: str = "", wave: int = 0, front: bool = False) -> tuple[str, ...]:
    """A marcher facing right, or the viewer when `front` (standing only): role "drum" (hands names the sticks), "fife"
    or "flag" (wave is the flag's ripple frame)."""
    top = FIFE_DRUM_POLE_TOP if role == "flag" else 0
    heads, torso = (FIFE_DRUM_FRONT_HEADS, FIFE_DRUM_FRONT_TORSO) if front else (FIFE_DRUM_HEADS, FIFE_DRUM_TORSO)
    lower = FIFE_DRUM_FRONT_LEGS if front else FIFE_DRUM_LEGS[legs]
    figure = (*heads["bandage" if role == "fife" else "hat"], *torso, *lower)
    rows = [["."] * FIFE_DRUM_WIDTH for _ in range(top, len(figure))]

    def put(column, row, char):
        rows[row - top][column] = char

    for row, line in enumerate(figure):
        for column, char in enumerate(line):
            if char != ".":
                put(column, row, char)
    if role == "drum":
        overlays = (*FIFE_DRUM_FRONT_DRUM, *FIFE_DRUM_FRONT_STICKS[hands]) if front else (*FIFE_DRUM_DRUM, *FIFE_DRUM_STICKS[hands])
    elif role == "fife":
        overlays = FIFE_DRUM_FRONT_FIFE if front else FIFE_DRUM_FIFE
    else:
        # Seen from the side the flag flies behind the pole; from the front it flies downwind, to the right.
        pole, away = (FIFE_DRUM_FRONT_POLE_COLUMN, 1) if front else (FIFE_DRUM_POLE_COLUMN, -1)
        put(pole, top, "g")
        for row in range(top + 1, len(heads["hat"]) + len(torso)):
            put(pole, row, "P")
        # Ripples run out from the pole, and the fly end flutters a column shorter on alternate frames.
        cloth = len(FIFE_DRUM_FLAG[0])
        for distance in range(cloth - wave % 2):
            drop = 1 if distance >= 2 and (distance - wave) % 4 in (0, 1) else 0
            for row, line in enumerate(FIFE_DRUM_FLAG):
                put(pole + away * (1 + distance), FIFE_DRUM_FLAG_TOP + row + drop, line[cloth - 1 - distance])
        overlays = FIFE_DRUM_FRONT_BEARER if front else FIFE_DRUM_BEARER
    for column, row, char in overlays:
        put(column, row, char)
    return tuple("".join(line) for line in rows)


def fife_drum_position(visit: FifeDrumVisit, age: float) -> float:
    """The fifer's column `age` seconds into the visit."""
    if age < visit.march_in:
        return visit.enter + visit.heading * FIFE_DRUM_SPEED * age
    if age < visit.march_in + visit.halt_seconds:
        return visit.halt
    return visit.halt + visit.heading * FIFE_DRUM_SPEED * (age - visit.march_in - visit.halt_seconds)


def fife_drum_state(environment: "OutsideEnvironment", elapsed: float, seed: int) -> FifeDrumPose | None:
    if not fife_drum_allowed(environment):
        return None
    visit = fife_drum_visit(math.floor(elapsed / FIFE_DRUM_SLOT_SECONDS), seed)
    if visit is None or not visit.start <= elapsed < visit.end or not fife_drum_visit_shown(environment, visit, seed):
        return None
    age = elapsed - visit.start
    halted = age - visit.march_in
    step = math.floor(age / FIFE_DRUM_STEP_SECONDS) % 2
    wave = math.floor(age / FIFE_DRUM_WAVE_SECONDS) % 4
    roll = ("near", "far")[math.floor(halted / FIFE_DRUM_ROLL_SECONDS) % 2]
    x = fife_drum_position(visit, age)
    spacing = visit.heading * FIFE_DRUM_SPACING
    marchers = []
    for index, role in enumerate(("drum", "fife", "flag")):
        column = x + (1 - index) * spacing
        flag_wave = wave if role == "flag" else 0
        if not 0 <= halted < visit.halt_seconds:
            # One drum stroke per step, and a one-row bob as the legs pass.
            legs, sticks, lift, front = ("stand", "stride")[step], ("near", "far")[step], 1 - step, False
        elif halted < visit.mark:
            # Marking time through a drum roll.
            legs, sticks, lift, front = ("stand", "lift")[step], roll, 0, False
        elif visit.facing_front(index, halted):
            # The drummer rolls on until halfway through the pause, then holds both sticks up.
            rolling = halted < visit.mark + 2 * FIFE_DRUM_TURN_SECONDS + FIFE_DRUM_FRONT_SECONDS / 2
            legs, sticks, lift, front = "stand", ("left", "right")[roll == "far"] if rolling else "up", 0, True
        else:
            # Standing at attention, waiting to turn or to step off.
            legs, sticks, lift, front = "stand", "both", 0, False
        sprite = fife_drum_sprite(role, legs, sticks if role == "drum" else "", flag_wave, front)
        marchers.append((column, lift, sprite, 1 if front else visit.heading))
    return FifeDrumPose(tuple(marchers))


def draw_fife_drum(image: Image.Image, palette: Palette, pose: FifeDrumPose | None):
    if pose is None:
        return
    illumination = min(1.0, max(palette.leaf_light) / max(DAY.leaf_light))
    # They stay readable after dark, when the fireworks are flying.
    shade = 0.35 + 0.65 * illumination
    colors = {char: tuple(round(value * shade) for value in color) for char, color in FIFE_DRUM_COLORS.items()}
    d = ImageDraw.Draw(image)
    for x, lift, sprite, facing in pose.marchers:
        draw_standing_sprite(d, sprite, x, FIFE_DRUM_FEET_ROW - lift, facing, colors)


# On July 4 a vic of three fighter jets now and then streaks across the sky with their afterburners lit, each firing a
# burst or two of tracers out ahead. Seen from the side, the leader flies in front with one wingman trailing above it
# and one below. They fly in front of the mountain but behind the hills, the hut, the flag and the tree, and like every
# sky visitor they skip skywriting shows (though the plane stays away on fireworks days anyway).
JET = "jet"
JET_SLOT_SECONDS = 50
JET_CHANCE = 0.4
JET_SPEED = 46
# The leader's top row; the wingmen then stay below the corner labels and above the treeline.
JET_ROWS = (11, 12)
# (columns ahead, rows down, seconds each burst starts late) of each jet from the leader. The wingmen sit far enough
# apart that their sprites never touch, and fire a beat after the leader so the flashes ripple down the formation.
JET_FORMATION = ((0, 0, 0.0), (-19, -3, 0.08), (-19, 3, 0.16))
JET_BURSTS = (1, 2)
JET_BURST_SECONDS = (0.35, 0.6)
# The wingmen fire only while their muzzles are over these columns (mirrored on a leftward pass), so every jet's flash
# is on screen and the tracers have room to fly.
JET_FIRING_COLUMNS = (14, 92)
JET_ROUND_SECONDS = 0.05
# Rounds leave the muzzle this much faster than the jet, spreading up or down by up to JET_ROUND_SPREAD px/s.
JET_ROUND_SPEED = 120
JET_ROUND_SPREAD = 5
# Facing right: T tail fin, R W b its flag flash, H fuselage, h its underside, c canopy, C its glint, n nose cone,
# E nozzle.
JET_SPRITE = (
    "TR..............",
    "TWb.......cC....",
    "TTHHHHHHHccCH...",
    "EHHHHHHHHHHHHHHn",
    ".hhhhhhhhhhhh...",
)
JET_COLORS = {"T": (118, 124, 138), "R": (206, 22, 44), "W": (246, 246, 240), "b": (28, 46, 150), "H": (160, 166, 178), "h": (104, 108, 120), "c": (40, 60, 92), "C": (190, 226, 255), "n": (84, 88, 98), "E": (52, 52, 58)}
# (column, row) in the sprite: the gun's muzzle at the nose, the nozzle at the tail.
JET_MUZZLE = (15, 3)
JET_NOZZLE = (0, 3)
JET_FLAME = ((255, 244, 200), (255, 184, 70), (230, 90, 30))
JET_FLAME_SECONDS = 0.05
# Two flash shapes alternate shot by shot, so a burst flickers but never goes dark between frames: (columns ahead of
# the muzzle, rows down, char).
JET_FLASH_COLORS = {"W": (255, 255, 236), "Y": (255, 226, 110), "O": (255, 150, 50)}
JET_FLASHES = (
    ((0, 0, "W"), (1, 0, "W"), (2, 0, "Y"), (3, 0, "O"), (1, -1, "Y"), (1, 1, "Y"), (2, -2, "O"), (2, 2, "O")),
    ((0, 0, "W"), (1, 0, "Y"), (2, 0, "O"), (1, -1, "O"), (1, 1, "O")),
)
# The flash lights the sky around the muzzle.
JET_GLOW_RADIUS = 3.5
JET_GLOW = 0.5
JET_GLOW_COLOR = (255, 214, 140)
# (columns ahead of the muzzle, rows down, strength) of each glowing pixel, centered a little ahead of the muzzle.
JET_GLOW_KERNEL = tuple(
    (dx, dy, JET_GLOW * (1 - math.hypot(dx - 1.5, dy) / JET_GLOW_RADIUS))
    for dy in range(-math.ceil(JET_GLOW_RADIUS), math.ceil(JET_GLOW_RADIUS) + 1)
    for dx in range(-math.ceil(JET_GLOW_RADIUS), math.ceil(JET_GLOW_RADIUS) + 3)
    if math.hypot(dx - 1.5, dy) < JET_GLOW_RADIUS
)
# A tracer's head, then the streak behind it.
JET_TRACER = ((255, 246, 190), (255, 196, 80), (230, 120, 40), (150, 70, 30))
# Where the jets show: the sky and the mountain. The hills, the hut and the trees in front of them hide them.
JET_BACKDROP = Image.fromarray((np.isin(np.asarray(LAND), (0, INDEX["far"], INDEX["peak"])) * 255).astype(np.uint8))


@dataclass(frozen=True)
class JetPass:
    start: float
    heading: int
    row: int
    # (seconds into the pass, seconds long) of each burst of fire.
    bursts: tuple[tuple[float, float], ...]

    @property
    def enter(self) -> float:
        """The leader's column as he flies in, just out of frame."""
        return -9.0 if self.heading > 0 else WIDTH + 8.0

    @property
    def end(self) -> float:
        """When the trailing wingmen are out of frame."""
        trail = max(-ahead for ahead, _, _ in JET_FORMATION)
        return self.start + (WIDTH + 17.0 + trail) / JET_SPEED

    def x(self, age: float, jet: int = 0) -> float:
        return self.enter + self.heading * (JET_SPEED * age + JET_FORMATION[jet][0])


@dataclass(frozen=True)
class JetPose:
    heading: int
    flame: int
    # (column, top row, flash shape lit at the muzzle or None) of each jet.
    jets: tuple[tuple[float, int, int | None], ...]
    # (column, row) of each tracer's head.
    tracers: tuple[tuple[float, float], ...]


def jet_column(x: float, column: int, heading: int) -> int:
    """The scene column of sprite column `column` with the sprite centered on `x`, as draw_standing_sprite places it."""
    width = len(JET_SPRITE[0])
    left = round(x) - (width - 1) // 2
    return left + (column if heading > 0 else width - 1 - column)


@lru_cache(maxsize=8)
def jet_pass(slot: int, seed: int) -> JetPass | None:
    """The formation's pass in this slot, if any; it never spans two slots."""
    rng = random.Random(seed * 3943 + slot * 50021 + 71)
    if rng.random() >= JET_CHANCE:
        return None
    heading = 1 if rng.random() < 0.5 else -1
    flight = JetPass(0.0, heading, rng.randint(*JET_ROWS), ())
    # When the wingmen's muzzles cross the firing span, which the bursts then split between them.
    muzzle = JET_MUZZLE[0] - (len(JET_SPRITE[0]) - 1) // 2 + min(ahead for ahead, _, _ in JET_FORMATION)
    first, last = JET_FIRING_COLUMNS if heading > 0 else (WIDTH - 1 - JET_FIRING_COLUMNS[0], WIDTH - 1 - JET_FIRING_COLUMNS[1])
    opens, closes = ((column - muzzle * heading - flight.enter) / (heading * JET_SPEED) for column in (first, last))
    count = rng.randint(*JET_BURSTS)
    share = (closes - opens) / count
    bursts = []
    for index in range(count):
        length = rng.uniform(*JET_BURST_SECONDS)
        bursts.append((opens + index * share + rng.uniform(0, max(0.0, share - length)), length))
    flight = replace(flight, bursts=tuple(bursts))
    return replace(flight, start=slot * JET_SLOT_SECONDS + rng.uniform(0, JET_SLOT_SECONDS - flight.end))


def jet_allowed(environment: "OutsideEnvironment") -> bool:
    return JET in holiday_features(environment)


def jet_state(environment: "OutsideEnvironment", elapsed: float, seed: int) -> JetPose | None:
    if not jet_allowed(environment):
        return None
    flight = jet_pass(math.floor(elapsed / JET_SLOT_SECONDS), seed)
    if flight is None or not flight.start <= elapsed < flight.end or next(skywriter_shows_present(environment, seed, flight.start, flight.end), None) is not None:
        return None
    age = elapsed - flight.start
    muzzle = JET_MUZZLE[0] - (len(JET_SPRITE[0]) - 1) // 2
    jets = []
    tracers = []
    for jet, (_, down, delay) in enumerate(JET_FORMATION):
        row = flight.row + down
        flash = None
        for burst, (opens, length) in enumerate(flight.bursts):
            opens += delay
            rounds = math.floor(length / JET_ROUND_SECONDS) + 1
            if opens <= age < opens + rounds * JET_ROUND_SECONDS:
                flash = math.floor((age - opens) / JET_ROUND_SECONDS) % len(JET_FLASHES)
            for index in range(rounds):
                fired = opens + index * JET_ROUND_SECONDS
                if fired >= age:
                    break
                flight_time = age - fired
                spread = (unit_hash(seed, round(flight.start * 10), jet, burst * 97 + index) * 2 - 1) * JET_ROUND_SPREAD
                x = flight.x(fired, jet) + flight.heading * (muzzle + (JET_SPEED + JET_ROUND_SPEED) * flight_time)
                if -len(JET_TRACER) <= x < WIDTH + len(JET_TRACER):
                    tracers.append((x, row + JET_MUZZLE[1] + spread * flight_time))
        jets.append((flight.x(age, jet), row, flash))
    return JetPose(flight.heading, math.floor(age / JET_FLAME_SECONDS), tuple(jets), tuple(tracers))


def draw_jets(image: Image.Image, palette: Palette, pose: JetPose | None) -> Image.Image:
    if pose is None:
        return image
    layer = image.copy()
    d = ImageDraw.Draw(layer)
    heading = pose.heading
    illumination = min(1.0, max(palette.leaf_light) / max(DAY.leaf_light))
    shade = 0.3 + 0.7 * illumination
    colors = {char: tuple(round(value * shade) for value in color) for char, color in JET_COLORS.items()}
    pixels = layer.load()
    for jet, (x, row, flash) in enumerate(pose.jets):
        muzzle_x, muzzle_y = jet_column(x, JET_MUZZLE[0], heading), row + JET_MUZZLE[1]
        if flash is not None:
            for ahead, down, strength in JET_GLOW_KERNEL:
                gx, gy = muzzle_x + heading * ahead, muzzle_y + down
                if 0 <= gx < WIDTH and 0 <= gy < HEIGHT:
                    pixels[gx, gy] = mix(pixels[gx, gy], JET_GLOW_COLOR, strength)
        draw_standing_sprite(d, JET_SPRITE, x, row + len(JET_SPRITE) - 1, heading, colors)
        # The afterburner flickers between two and three pixels long, each jet on its own beat.
        flame = pose.flame + jet
        nozzle_x = jet_column(x, JET_NOZZLE[0], heading)
        for step in range(2 + int(unit_hash(flame, 7, 11) < 0.5)):
            column = nozzle_x - heading * (step + 1)
            if 0 <= column < WIDTH:
                d.point((column, row + JET_NOZZLE[1]), fill=JET_FLAME[min(step + flame % 2, len(JET_FLAME) - 1)])
    for x, y in pose.tracers:
        head, row = round(x), round(y)
        for step, color in enumerate(JET_TRACER):
            column = head - heading * step
            if 0 <= column < WIDTH and 0 <= row < HEIGHT:
                d.point((column, row), fill=color)
    # The flashes go on last, so no tracer or neighbour hides them.
    for x, row, flash in pose.jets:
        if flash is None:
            continue
        muzzle_x, muzzle_y = jet_column(x, JET_MUZZLE[0], heading), row + JET_MUZZLE[1]
        for ahead, down, char in JET_FLASHES[flash]:
            fx, fy = muzzle_x + heading * (1 + ahead), muzzle_y + down
            if 0 <= fx < WIDTH and 0 <= fy < HEIGHT:
                d.point((fx, fy), fill=JET_FLASH_COLORS[char])
    return Image.composite(layer, image, JET_BACKDROP)


# Through October a skeleton now and then jigs in along the front of the meadow, stops to dance or breakdance at a few
# spots across the valley and jigs off the other side. It skips the dog's outings and alien abductions, and deer, foxes
# and rabbits skip its visits.
SKELETON = "skeleton"
SKELETON_SLOT_SECONDS = 120
SKELETON_CHANCE = 0.45
SKELETON_SPEED = 9
SKELETON_FEET_ROW = 31
# Where it stops to dance, clear of the pumpkins: below the lamp, in front of the hut, on the pond's near bank and past
# the tree. A visit dances at a few of them, in the order it passes them.
SKELETON_SPOTS = (14, 34, 56, 72, 119)
SKELETON_STOPS = (2, 3)
SKELETON_DANCE_SECONDS = (4.0, 7.0)
# At each spot it breakdances instead of dancing with this chance, and every visit breakdances at least once.
SKELETON_BREAK_CHANCE = 0.5
SKELETON_STEP_SECONDS = 0.18
SKELETON_BEAT_SECONDS = 0.26
# Facing the viewer: s skull, k eye and nose sockets, b bones. Arms are overlaid on the torso and the legs hang below.
# The skull's other views show it turning while it spins on its head.
SKELETON_SKULLS = {
    "front": ("...sss...", "..sssss..", "..sksks..", "..sskss..", "...sss..."),
    "right": ("...sss...", "..sssss..", "..sssks..", "..ssssk..", "...sss..."),
    "back": ("...sss...", "..sssss..", "..sssss..", "..sssss..", "...sss..."),
}
SKELETON_SKULLS["left"] = tuple(row[::-1] for row in SKELETON_SKULLS["right"])
SKELETON_TORSO = ("....b....", "..bbbbb..", "....b....", "...bbb...", "....b....", "...bbb...")
# The left arm as (column, row) from the torso's top row, reaching up past the skull's sides; the right arm mirrors it.
SKELETON_ARMS = {
    "down": ((1, 2), (1, 3), (1, 4)),
    "up": ((1, 0), (1, -1), (0, -2)),
    "out": ((1, 1), (0, 1), (0, 2)),
    "jazz": ((1, 2), (0, 1), (0, 0)),
    "swing": ((1, 2), (0, 3)),
}
SKELETON_LEGS = {
    "stand": ("...b.b...", "...b.b...", "..bb.bb.."),
    "knees": ("..b...b..", "...b.b...", "..bb.bb.."),
    "stride": ("..b...b..", ".b.....b.", "bb.....bb"),
    "kick_l": ("..b..b...", ".b...b...", "b....bb.."),
    "squat": (".b.....b.", "..bb.bb.."),
}
SKELETON_LEGS["kick_r"] = tuple(row[::-1] for row in SKELETON_LEGS["kick_l"])
SKELETON_SKULL_COLOR = (238, 234, 214)
SKELETON_BONE = (206, 202, 184)
SKELETON_SOCKET = (16, 10, 22)
# After dark the sockets smoulder a faint green.
SKELETON_SOCKET_GLOW = (110, 255, 150)
SKELETON_GLOW = 0.6
# The dance, one move per beat: (left arm, right arm, legs, rows lifted, columns swayed, rows the skull pops up off
# its neck). Knees knock, legs kick, then it jumps and its skull flies up and settles back.
SKELETON_DANCE = (
    ("up", "up", "knees", 0, 0, 0),
    ("down", "down", "stand", 0, 0, 0),
    ("up", "up", "knees", 1, 0, 0),
    ("down", "down", "stand", 0, 0, 0),
    ("up", "down", "kick_l", 0, -1, 0),
    ("out", "out", "stand", 0, 0, 0),
    ("down", "up", "kick_r", 0, 1, 0),
    ("out", "out", "stand", 0, 0, 0),
    ("jazz", "jazz", "knees", 0, -1, 0),
    ("jazz", "jazz", "stand", 0, 0, 0),
    ("jazz", "jazz", "knees", 0, 1, 0),
    ("jazz", "jazz", "stand", 0, 0, 0),
    ("up", "up", "stand", 1, 0, 2),
    ("up", "up", "stand", 0, 0, 1),
    ("down", "down", "knees", 0, 0, 0),
    ("out", "out", "stand", 0, 0, 0),
)
# The breakdance, one move per tick: (left arm, right arm, legs, skull view, quarter turns counterclockwise, ticks held).
# It toprocks, drops to a squat, backspins on the ground, kicks up onto its skull and spins, faster and faster, holds a
# freeze, then rolls back onto its feet and throws its arms up.
SKELETON_BREAK_TICK = 0.13
SKELETON_HEADSPIN = (("up", "up", "kick_l", "front", 2), ("out", "out", "stride", "right", 2), ("up", "up", "kick_r", "back", 2), ("out", "out", "stand", "left", 2))
SKELETON_BREAK = (
    ("up", "up", "knees", "front", 0, 2),
    ("down", "down", "stand", "front", 0, 2),
    ("out", "out", "kick_l", "front", 0, 2),
    ("out", "out", "kick_r", "front", 0, 2),
    ("down", "down", "squat", "front", 0, 3),
    *(("down", "up", "kick_r", "front", 1, 1), ("down", "jazz", "stand", "back", 1, 1), ("up", "down", "kick_l", "front", 3, 1), ("jazz", "down", "stand", "back", 3, 1)) * 3,
    ("up", "up", "stand", "front", 2, 3),
    *((*move, 2) for move in SKELETON_HEADSPIN),
    *((*move, 1) for move in SKELETON_HEADSPIN * 4),
    ("jazz", "up", "kick_l", "front", 2, 7),
    ("out", "out", "squat", "front", 3, 2),
    ("down", "down", "squat", "front", 0, 2),
    ("up", "up", "stand", "front", 0, 7),
)
# One entry per tick.
SKELETON_BREAK_FRAMES = tuple(move[:5] for move in SKELETON_BREAK for _ in range(move[5]))
SKELETON_BREAK_SECONDS = len(SKELETON_BREAK_FRAMES) * SKELETON_BREAK_TICK


@dataclass(frozen=True)
class SkeletonVisit:
    start: float
    # The entry edge, each spot it dances at, then the exit edge.
    path: tuple[float, ...]
    # Seconds danced at each spot.
    dances: tuple[float, ...]
    # Whether it breakdances at each spot.
    breaks: tuple[bool, ...]

    @property
    def end(self) -> float:
        return self.start + sum(abs(b - a) for a, b in zip(self.path, self.path[1:])) / SKELETON_SPEED + sum(self.dances)


@dataclass(frozen=True)
class SkeletonPose:
    x: float
    lift: int
    arms: tuple[str, str]
    legs: str
    pop: int
    skull: str = "front"
    turn: int = 0


@lru_cache(maxsize=8)
def skeleton_visit(slot: int, seed: int) -> SkeletonVisit | None:
    """The skeleton's visit in this slot, if any; it never spans two slots."""
    rng = random.Random(seed * 5303 + slot * 80021 + 89)
    if rng.random() >= SKELETON_CHANCE:
        return None
    # It starts and ends just out of frame.
    edges = (-6.0, WIDTH + 5.0)
    rightward = rng.random() < 0.5
    stops = sorted(rng.sample(SKELETON_SPOTS, rng.randint(*SKELETON_STOPS)), reverse=not rightward)
    enter, leave = edges if rightward else edges[::-1]
    breaks = [rng.random() < SKELETON_BREAK_CHANCE for _ in stops]
    if not any(breaks):
        breaks[rng.randrange(len(breaks))] = True
    breaks = tuple(breaks)
    dances = tuple(SKELETON_BREAK_SECONDS if breaking else rng.uniform(*SKELETON_DANCE_SECONDS) for breaking in breaks)
    visit = SkeletonVisit(0.0, (enter, *stops, leave), dances, breaks)
    return replace(visit, start=slot * SKELETON_SLOT_SECONDS + rng.uniform(0, SKELETON_SLOT_SECONDS - visit.end))


def skeleton_allowed(environment: "OutsideEnvironment") -> bool:
    return SKELETON in holiday_features(environment)


def skeleton_visits_between(seed: int, first: float, last: float):
    for slot in range(math.floor(first / SKELETON_SLOT_SECONDS), math.floor(last / SKELETON_SLOT_SECONDS) + 1):
        visit = skeleton_visit(slot, seed)
        if visit is not None and visit.start < last and visit.end > first:
            yield visit


def skeleton_visit_shown(environment: "OutsideEnvironment", visit: SkeletonVisit, seed: int, elapsed: float) -> bool:
    """Whether a visit goes ahead: not while the dog is out or an abduction is on (`elapsed` is the animation clock at
    the displayed moment)."""
    if dog_allowed(environment) and next(dog_outings_between(seed, visit.start, visit.end), None) is not None:
        return False
    return not abduction_overlaps(environment, visit.start - elapsed, visit.end - elapsed)


def skeleton_state(environment: "OutsideEnvironment", elapsed: float, seed: int) -> SkeletonPose | None:
    if not skeleton_allowed(environment):
        return None
    visit = skeleton_visit(math.floor(elapsed / SKELETON_SLOT_SECONDS), seed)
    if visit is None or not visit.start <= elapsed < visit.end or not skeleton_visit_shown(environment, visit, seed, elapsed):
        return None
    age = elapsed - visit.start
    for index, (origin, target) in enumerate(zip(visit.path, visit.path[1:])):
        travel = abs(target - origin) / SKELETON_SPEED
        if age < travel:
            # A skipping jig between spots: arms swing in turn and it bobs a row on every other step.
            step = math.floor(age / SKELETON_STEP_SECONDS) % 2
            heading = 1 if target > origin else -1
            return SkeletonPose(origin + heading * SKELETON_SPEED * age, step, (("swing", "down"), ("down", "swing"))[step], ("stride", "knees")[step], 0)
        age -= travel
        if index < len(visit.dances):
            if age < visit.dances[index]:
                if visit.breaks[index]:
                    left, right, legs, skull, turn = SKELETON_BREAK_FRAMES[min(math.floor(age / SKELETON_BREAK_TICK), len(SKELETON_BREAK_FRAMES) - 1)]
                    return SkeletonPose(target, 0, (left, right), legs, 0, skull, turn)
                left, right, legs, lift, sway, pop = SKELETON_DANCE[math.floor(age / SKELETON_BEAT_SECONDS) % len(SKELETON_DANCE)]
                return SkeletonPose(target + sway, lift, (left, right), legs, pop)
            age -= visit.dances[index]
    return None


@lru_cache(maxsize=128)
def skeleton_sprite(left: str, right: str, legs: str, pop: int, skull: str = "front", turn: int = 0) -> tuple[str, ...]:
    """The upright skeleton, turned `turn` quarter turns counterclockwise, with blank rows trimmed so whatever is lowest
    (feet, skull or side) rests on the ground."""
    head = SKELETON_SKULLS[skull]
    blank = "." * len(SKELETON_TORSO[0])
    rows = [list(line) for line in (*head, *(blank,) * pop, *SKELETON_TORSO, *SKELETON_LEGS[legs])]
    top = len(head) + pop
    last = len(blank) - 1
    for name, mirrored in ((left, False), (right, True)):
        for column, row in SKELETON_ARMS[name]:
            rows[top + row][last - column if mirrored else column] = "b"
    for _ in range(turn % 4):
        rows = [[line[len(rows[0]) - 1 - r] for line in rows] for r in range(len(rows[0]))]
    lines = ["".join(line) for line in rows]
    while lines and set(lines[-1]) == {"."}:
        lines.pop()
    while lines and set(lines[0]) == {"."}:
        lines.pop(0)
    return tuple(lines)


def draw_skeleton(image: Image.Image, palette: Palette, pose: SkeletonPose | None, night: float):
    if pose is None:
        return
    illumination = min(1.0, max(palette.leaf_light) / max(DAY.leaf_light))
    # The bones stay pale after dark, as if moonlit.
    shade = 0.45 + 0.55 * illumination
    colors = {
        "s": tuple(round(value * shade) for value in SKELETON_SKULL_COLOR),
        "b": tuple(round(value * shade) for value in SKELETON_BONE),
        "k": mix(SKELETON_SOCKET, SKELETON_SOCKET_GLOW, SKELETON_GLOW * night),
    }
    draw_standing_sprite(ImageDraw.Draw(image), skeleton_sprite(*pose.arms, pose.legs, pose.pop, pose.skull, pose.turn), pose.x, SKELETON_FEET_ROW - pose.lift, 1, colors)


# On St. Patrick's Day a rainbow arcs over the valley and comes down in a pot of gold on the pond's right bank (the
# pumpkins' spot), shamrocks dot the meadow and the pond is dyed green, as Chicago dyes its river. Now and then a
# leprechaun pops in at the top of the rainbow, slides down it into his pot, hops out to tip his hat, dance a jig, click
# his heels and flip a coin, then vanishes in a puff of sparkles. With no rainbow up, he pops in beside the pot instead.
# Holidays whose props stand on the pond's right bank, so visiting deer, foxes and rabbits (and the abduction's deer)
# stop on its near bank instead.
NEAR_BANK_HOLIDAYS = frozenset({PUMPKINS, ST_PATRICKS})
# The pot stands centered on POT_X with its legs on POT_BOTTOM: o/O coins (O catch the light), k black iron, h its sheen.
POT_OF_GOLD = ("..oOo..", ".oOoOo.", "kkkkkkk", ".hkkkk.", ".hkkkk.", "..kkk..", ".k...k.")
POT_X, POT_BOTTOM = 89, 31
POT_TOP = POT_BOTTOM - len(POT_OF_GOLD) + 1
# The rim's row in the sprite. The rim and the rows below it are the pot's front, which hides a leprechaun inside.
POT_RIM = 2
POT_COLORS = {"o": (214, 150, 28), "O": (255, 224, 92), "k": (30, 30, 36), "h": (96, 98, 112)}
# Each coin pixel flashes pale gold with this chance per tick, at this many ticks a second.
POT_GLINT = (255, 250, 214)
POT_GLINT_CHANCE = 0.08
POT_GLINT_RATE = 4
# After dark the gold keeps its shine and glows, lighting the grass and anyone beside it.
POT_GLOW = (255, 196, 60)
POT_GLOW_REACH = 4.5
POT_GLOW_STRENGTH = 0.8
# The rainbow is the arc of a circle centered below the meadow, with one-pixel bands from red outside to violet inside.
# Its middle band comes down on the pot's coins, in front of the mountain and hills; its left foot sinks behind the
# hills. The apex stays below the corner labels.
RAINBOW_COLORS = ((236, 60, 56), (246, 142, 48), (246, 222, 84), (84, 204, 92), (72, 124, 236), (146, 84, 206))
RAINBOW_RADIUS = 24
RAINBOW_MIDDLE = RAINBOW_RADIUS - len(RAINBOW_COLORS) / 2
RAINBOW_CENTER_Y = 30.5
RAINBOW_CENTER_X = POT_X - math.sqrt(RAINBOW_MIDDLE**2 - (RAINBOW_CENTER_Y - POT_TOP) ** 2)
# How far down the right side (radians from the apex) the middle band reaches the coins.
RAINBOW_FOOT_ANGLE = math.acos((RAINBOW_CENTER_Y - POT_TOP) / RAINBOW_MIDDLE)
RAINBOW_OPACITY = 0.6
# The rainbow fades in over this many degrees of sun altitude after sunrise and out before sunset, and dims under cloud.
RAINBOW_FADE_DEGREES = 4
RAINBOW_CLOUD_DIM = 0.5
# Under a bright moon a faint, nearly white moonbow shows instead.
MOONBOW_TINT = 0.75
MOONBOW_WHITE = (226, 232, 242)
MOONBOW_OPACITY = 0.3
MOONBOW_GAIN = 1.5
# Glints of gold slide down the rainbow into the pot, each taking this many seconds from the apex.
RAINBOW_GLINTS = 3
RAINBOW_GLINT_SECONDS = 2.6
# Clover in the meadow's front rows, clear of the fence, the pond, the pot, the leprechaun's spot and the maple's trunk:
# (center column, top row). L leaves, D where they meet, s stem.
SHAMROCK = (".L.", "LDL", ".s.")
SHAMROCKS = ((44, 29), (49, 29), (96, 29), (102, 29), (106, 27), (118, 29), (124, 28))
SHAMROCK_COLORS = {"L": (64, 196, 84), "D": (30, 120, 50), "s": (44, 112, 46)}
# The dye keeps the water's brightness; the glint on the ripples turns pale green with it.
POND_DYE = (24, 176, 86)
POND_DYE_GLINT = (150, 236, 170)
POND_DYE_MIX = 0.8
LEPRECHAUN_SLOT_SECONDS = 90
LEPRECHAUN_CHANCE = 0.6
LEPRECHAUN_TICK = 0.12
# He appears halfway through the puff he pops in on and is gone halfway through the one he vanishes in.
LEPRECHAUN_POP_SECONDS = 0.7
LEPRECHAUN_PERCH_SECONDS = 0.8
LEPRECHAUN_SLIDE_SECONDS = 1.8
LEPRECHAUN_SPLASH_SECONDS = 1.7
LEPRECHAUN_HOP_SECONDS = 0.5
LEPRECHAUN_HOP_HEIGHT = 5
LEPRECHAUN_ENTRY_SECONDS = LEPRECHAUN_POP_SECONDS + LEPRECHAUN_PERCH_SECONDS + LEPRECHAUN_SLIDE_SECONDS + LEPRECHAUN_SPLASH_SECONDS + LEPRECHAUN_HOP_SECONDS
# He slides only while the rainbow or moonbow shows at least this strongly.
LEPRECHAUN_SLIDE_LEVEL = 0.25
# He dances just left of the pot, in front of the pond's right end.
LEPRECHAUN_SPOT = (80, 31)
# Sunk into the pot up to his beard, bobbing, while coins splash out to either side (px/s up, px/s sideways), each a
# little after the last, and drop into the grass on this row.
LEPRECHAUN_POT_FEET = 29
LEPRECHAUN_SPLASH_COINS = 6
LEPRECHAUN_SPLASH_SPEED = (18, 24)
LEPRECHAUN_SPLASH_DRIFT = (6, 12)
LEPRECHAUN_SPLASH_STAGGER = 0.05
LEPRECHAUN_SPLASH_GROUND = 30
COIN_GRAVITY = 44
# A flipped coin leaves his raised hand at this speed (px/s), spinning, and drops back into it.
LEPRECHAUN_FLIP_SPEED = 22
LEPRECHAUN_FLIP_HAND = (-3, -9)
COIN_SPIN_RATE = 12
# Facing the viewer: H hat, K hat band, belt and shoes, G gold buckles, B red beard and hair, S skin, E eyes, C green coat
# and breeches, W white stockings. "tip" lifts his hat off his hair with his left hand and "flip" raises his right hand
# (the viewer's left, inside the rainbow's arc, so the coin shows against the mountain) to flick a coin; "slide" sits
# with his arms flung up.
LEPRECHAUN_SPRITES = {
    "stand": ("..HHH..", "..HHH..", "..KGK..", "HHHHHHH", ".BESEB.", ".BSSSB.", "..BBB..", ".CCBCC.", "SCCCCCS", ".KKGKK.", ".CC.CC.", ".W...W.", "KK...KK"),
    "hips": ("..HHH..", "..HHH..", "..KGK..", "HHHHHHH", ".BESEB.", ".BSSSB.", "..BBB..", "CCCBCCC", "C.CCC.C", "SKKGKKS", ".CC.CC.", ".W...W.", "KK...KK"),
    "crouch": ("..HHH..", "..HHH..", "..KGK..", "HHHHHHH", ".BESEB.", ".BSSSB.", "..BBB..", ".CCBCC.", "SCCCCCS", ".KKGKK.", ".CC.CC.", "KK...KK"),
    "kick": ("..HHH..", "..HHH..", "..KGK..", "HHHHHHH", ".BESEB.", ".BSSSB.", "..BBB..", ".CCBCC.", "SCCCCCS", ".KKGKK.", ".CC.CCW", ".W...KK", "KK....."),
    "click": ("..HHH..", "..HHH..", "..KGK..", "HHHHHHH", ".BESEB.", ".BSSSB.", "S.BBB.S", "CCCBCCC", ".CCCCC.", ".KKGKK.", "..CCC..", "...WW..", "...KKKK"),
    "tip": ("..HHH..", "..HHH..", "..KGK..", "HHHHHHS", "..BBB.C", ".BESEBC", ".BSSSBC", "..BBBC.", ".CCBCC.", "SCCCCC.", ".KKGKK.", ".CC.CC.", ".W...W.", "KK...KK"),
    "flip": ("..HHH..", "..HHH..", "..KGK..", "HHHHHHH", "SBESEB.", "CBSSSB.", ".CBBB..", ".CCBCC.", ".CCCCCS", ".KKGKK.", ".CC.CC.", ".W...W.", "KK...KK"),
    "slide": ("..HHH..", "..HHH..", "..KGK..", "HHHHHHH", ".BESEB.", "SBSSSBS", "C.BBB.C", "CCCBCCC", ".KKGKK.", "KWCCCWK"),
}
LEPRECHAUN_SPRITES["kick_l"] = tuple(row[::-1] for row in LEPRECHAUN_SPRITES["kick"])
LEPRECHAUN_COLORS = {"H": (24, 124, 52), "K": (18, 18, 22), "G": (255, 204, 48), "B": (232, 104, 28), "S": (240, 190, 150), "E": (40, 24, 20), "C": (52, 180, 80), "W": (240, 240, 232)}
# Sparkles of the puff he pops in and out on, swirling outward as they fade.
LEPRECHAUN_PUFF_COLORS = ((96, 255, 120), (255, 214, 64), (255, 255, 236))
LEPRECHAUN_PUFF_SPARKS = 10
LEPRECHAUN_PUFF_RADIUS = 6
LEPRECHAUN_PUFF_FLASH = (190, 255, 200)


def leprechaun_act(name: str) -> tuple[tuple[str, int, int], ...]:
    """One act of his routine, one (pose, rows lifted, ticks since he flipped a coin or -1) per tick."""

    def hold(pose: str, ticks: int, lift: int = 0) -> list[tuple[str, int, int]]:
        return [(pose, lift, -1)] * ticks

    if name == "tip":
        return tuple(hold("stand", 3) + hold("tip", 10) + hold("stand", 3))
    if name == "jig":
        # Irish step dancing: arms held stiffly at his sides while his feet fly.
        return tuple(hold("kick", 2, 1) + hold("stand", 1) + hold("kick_l", 2, 1) + hold("stand", 1)) * 4
    if name == "click":
        return tuple(hold("crouch", 2) + [("click", 2, -1), ("click", 3, -1), ("click", 3, -1), ("click", 2, -1)] + hold("crouch", 2) + hold("hips", 4))
    flight = math.ceil(2 * LEPRECHAUN_FLIP_SPEED / COIN_GRAVITY / LEPRECHAUN_TICK)
    return tuple(hold("hips", 2) + [("flip", 0, tick) for tick in range(flight)] + hold("hips", 3))


LEPRECHAUN_ACTS = {name: leprechaun_act(name) for name in ("tip", "jig", "click", "flip")}


@dataclass(frozen=True)
class LeprechaunVisit:
    start: float
    # His routine beside the pot, one (pose, rows lifted, ticks since he flipped a coin or -1) per tick.
    frames: tuple[tuple[str, int, int], ...]

    @property
    def end(self) -> float:
        return self.start + LEPRECHAUN_ENTRY_SECONDS + len(self.frames) * LEPRECHAUN_TICK + LEPRECHAUN_POP_SECONDS


@dataclass(frozen=True)
class LeprechaunPose:
    # (sprite, center column, feet row), or None while he is hidden in a puff.
    figure: tuple[str, float, float] | None
    # Sitting in the pot, so its front hides him below the rim.
    in_pot: bool
    # (x, y, seconds into it) of the puff of sparkles he pops in or vanishes in.
    puff: tuple[float, float, float] | None
    # (x, y, face showing) of each coin in the air.
    coins: tuple[tuple[float, float, bool], ...]


@lru_cache(maxsize=8)
def leprechaun_visit(slot: int, seed: int) -> LeprechaunVisit | None:
    """The leprechaun's visit in this slot, if any. He always tips his hat first and clicks his heels last; it never
    spans two slots."""
    rng = random.Random(seed * 7019 + slot * 90001 + 97)
    if rng.random() >= LEPRECHAUN_CHANCE:
        return None
    middle = ["jig", "flip"]
    rng.shuffle(middle)
    if rng.random() < 0.5:
        middle.insert(rng.randint(0, len(middle)), rng.choice(("jig", "click")))
    frames = tuple(frame for act in ("tip", *middle, "click") for frame in LEPRECHAUN_ACTS[act])
    visit = LeprechaunVisit(0.0, frames)
    return replace(visit, start=slot * LEPRECHAUN_SLOT_SECONDS + rng.uniform(0, LEPRECHAUN_SLOT_SECONDS - visit.end))


def leprechaun_allowed(environment: "OutsideEnvironment") -> bool:
    return ST_PATRICKS in holiday_features(environment)


def leprechaun_visits_between(seed: int, first: float, last: float):
    for slot in range(math.floor(first / LEPRECHAUN_SLOT_SECONDS), math.floor(last / LEPRECHAUN_SLOT_SECONDS) + 1):
        visit = leprechaun_visit(slot, seed)
        if visit is not None and visit.start < last and visit.end > first:
            yield visit


def leprechaun_visit_shown(environment: "OutsideEnvironment", visit: LeprechaunVisit, seed: int, elapsed: float) -> bool:
    """Whether a visit goes ahead: he is shy of the dog and of alien abductions, and stays out of the conga line's way
    (`elapsed` is the animation clock at the displayed moment)."""
    if dog_allowed(environment) and next(dog_outings_between(seed, visit.start, visit.end), None) is not None:
        return False
    if conga_present(environment, seed, visit.start, visit.end, elapsed):
        return False
    return not abduction_overlaps(environment, visit.start - elapsed, visit.end - elapsed)


def rainbow_point(angle: float) -> tuple[float, float]:
    """The point on the rainbow's middle band `angle` radians right of its apex."""
    return RAINBOW_CENTER_X + RAINBOW_MIDDLE * math.sin(angle), RAINBOW_CENTER_Y - RAINBOW_MIDDLE * math.cos(angle)


def coin_height(speed: float, age: float) -> float:
    return speed * age - COIN_GRAVITY * age * age / 2


def leprechaun_state(environment: "OutsideEnvironment", elapsed: float, seed: int) -> LeprechaunPose | None:
    if not leprechaun_allowed(environment):
        return None
    visit = leprechaun_visit(math.floor(elapsed / LEPRECHAUN_SLOT_SECONDS), seed)
    if visit is None or not visit.start <= elapsed < visit.end or not leprechaun_visit_shown(environment, visit, seed, elapsed):
        return None
    age = elapsed - visit.start
    spot_x, spot_feet = LEPRECHAUN_SPOT
    puff_y = spot_feet - len(LEPRECHAUN_SPRITES["stand"]) // 2
    half_puff = LEPRECHAUN_POP_SECONDS / 2
    if age < LEPRECHAUN_ENTRY_SECONDS:
        if max(rainbow_levels(environment)) < LEPRECHAUN_SLIDE_LEVEL:
            arrive = LEPRECHAUN_ENTRY_SECONDS - LEPRECHAUN_POP_SECONDS
            if age < arrive:
                return None
            return LeprechaunPose(("hips", spot_x, spot_feet) if age - arrive >= half_puff else None, False, (spot_x, puff_y, age - arrive), ())
        if age < LEPRECHAUN_POP_SECONDS + LEPRECHAUN_PERCH_SECONDS:
            x, feet = rainbow_point(0)
            puff = (x, feet - len(LEPRECHAUN_SPRITES["slide"]) // 2, age) if age < LEPRECHAUN_POP_SECONDS else None
            return LeprechaunPose(("slide", x, feet) if age >= half_puff else None, False, puff, ())
        age -= LEPRECHAUN_POP_SECONDS + LEPRECHAUN_PERCH_SECONDS
        if age < LEPRECHAUN_SLIDE_SECONDS:
            # He gathers speed like a sled on a hill.
            return LeprechaunPose(("slide", *rainbow_point(RAINBOW_FOOT_ANGLE * (age / LEPRECHAUN_SLIDE_SECONDS) ** 2)), False, None, ())
        age -= LEPRECHAUN_SLIDE_SECONDS
        if age < LEPRECHAUN_SPLASH_SECONDS:
            coins = []
            for index in range(LEPRECHAUN_SPLASH_COINS):
                low, high = LEPRECHAUN_SPLASH_SPEED
                speed = low + (high - low) * unit_hash(seed, round(visit.start), index, 1)
                side = 1 if index % 2 else -1
                drift = side * (LEPRECHAUN_SPLASH_DRIFT[0] + (LEPRECHAUN_SPLASH_DRIFT[1] - LEPRECHAUN_SPLASH_DRIFT[0]) * unit_hash(seed, round(visit.start), index, 2))
                flight = age - index * LEPRECHAUN_SPLASH_STAGGER
                height = coin_height(speed, flight)
                if flight > 0 and height >= POT_TOP - LEPRECHAUN_SPLASH_GROUND:
                    coins.append((POT_X + drift * flight, POT_TOP - height, math.floor(flight * COIN_SPIN_RATE + index) % 2 == 0))
            bob = math.floor(age * 5) % 2
            return LeprechaunPose(("slide", POT_X, LEPRECHAUN_POT_FEET - bob), True, None, tuple(coins))
        progress = (age - LEPRECHAUN_SPLASH_SECONDS) / LEPRECHAUN_HOP_SECONDS
        x = POT_X + (spot_x - POT_X) * progress
        feet = LEPRECHAUN_POT_FEET + (spot_feet - LEPRECHAUN_POT_FEET) * progress - LEPRECHAUN_HOP_HEIGHT * 4 * progress * (1 - progress)
        return LeprechaunPose(("click", x, feet), False, None, ())
    age -= LEPRECHAUN_ENTRY_SECONDS
    tick = math.floor(age / LEPRECHAUN_TICK)
    if tick < len(visit.frames):
        pose, lift, flipped = visit.frames[tick]
        coins = ()
        if flipped >= 0:
            flight = age - (tick - flipped) * LEPRECHAUN_TICK
            height = coin_height(LEPRECHAUN_FLIP_SPEED, flight)
            if height >= 0:
                hand_x, hand_y = LEPRECHAUN_FLIP_HAND
                coins = ((spot_x + hand_x, spot_feet + hand_y - height, math.floor(flight * COIN_SPIN_RATE) % 2 == 0),)
        return LeprechaunPose((pose, spot_x, spot_feet - lift), False, None, coins)
    gone = age - len(visit.frames) * LEPRECHAUN_TICK
    return LeprechaunPose(("stand", spot_x, spot_feet) if gone < half_puff else None, False, (spot_x, puff_y, gone), ())


def rainbow_levels(environment: "OutsideEnvironment") -> tuple[float, float]:
    """(rainbow, moonbow) strength, each 0..1, on St. Patrick's Day: the rainbow while the sun is up, dimmed by cloud,
    and the moonbow under a bright moon after dark."""
    altitude = environment.sun_altitude
    if ST_PATRICKS not in holiday_features(environment) or altitude is None:
        return 0.0, 0.0
    day = max(0.0, min(1.0, (altitude - SET_ALTITUDE) / RAINBOW_FADE_DEGREES)) * (1 - RAINBOW_CLOUD_DIM * cloud_cover(environment))
    return day, min(1.0, moonlight(environment) * MOONBOW_GAIN) * holiday_darkness(environment)


def rainbow_bands() -> np.ndarray:
    """Each pixel's band, 0 (red) to 5 (violet), or -1 where the rainbow does not show."""
    ys, xs = np.mgrid[0:HEIGHT, 0:WIDTH]
    band = np.floor(RAINBOW_RADIUS - np.hypot(xs - RAINBOW_CENTER_X, ys - RAINBOW_CENTER_Y)).astype(int)
    # Left of center it shows only against the sky; right of center it comes down in front of the land onto the coins.
    shown = (band >= 0) & (band < len(RAINBOW_COLORS)) & np.where(xs < RAINBOW_CENTER_X, np.asarray(LAND) == 0, ys < POT_TOP + POT_RIM)
    return np.where(shown, band, -1)


RAINBOW_BANDS = rainbow_bands()
RAINBOW_ROWS = slice(int(np.flatnonzero((RAINBOW_BANDS >= 0).any(axis=1))[0]), int(np.flatnonzero((RAINBOW_BANDS >= 0).any(axis=1))[-1]) + 1)
RAINBOW_SHOWN = (RAINBOW_BANDS >= 0)[RAINBOW_ROWS, :, None].astype(np.float32)
RAINBOW_LAYER = np.array(RAINBOW_COLORS, dtype=np.float32)[RAINBOW_BANDS.clip(0)][RAINBOW_ROWS]
MOONBOW_LAYER = RAINBOW_LAYER + (np.array(MOONBOW_WHITE, dtype=np.float32) - RAINBOW_LAYER) * MOONBOW_TINT


def draw_rainbow(image: Image.Image, levels: tuple[float, float], elapsed: float, seed: int) -> Image.Image:
    day, moon = levels
    if day <= 0 and moon <= 0:
        return image
    pixels = np.array(image)
    band = pixels[RAINBOW_ROWS].astype(np.float32)
    for layer, strength in ((MOONBOW_LAYER, MOONBOW_OPACITY * moon), (RAINBOW_LAYER, RAINBOW_OPACITY * day)):
        if strength > 0:
            band += (layer - band) * RAINBOW_SHOWN * strength
    pixels[RAINBOW_ROWS] = np.round(band).astype(np.uint8)
    image = Image.fromarray(pixels, "RGB")
    d = ImageDraw.Draw(image)
    level = max(day, moon * MOONBOW_OPACITY / RAINBOW_OPACITY)
    for index in range(RAINBOW_GLINTS):
        cycle, progress = divmod(elapsed / RAINBOW_GLINT_SECONDS + index / RAINBOW_GLINTS, 1)
        radius = RAINBOW_RADIUS - 0.5 - math.floor(unit_hash(seed, index, int(cycle), 101) * len(RAINBOW_COLORS))
        angle = RAINBOW_FOOT_ANGLE * progress**1.6
        x, y = round(RAINBOW_CENTER_X + radius * math.sin(angle)), round(RAINBOW_CENTER_Y - radius * math.cos(angle))
        if 0 <= x < WIDTH and 0 <= y < HEIGHT and RAINBOW_BANDS[y, x] >= 0:
            d.point((x, y), fill=mix(image.getpixel((x, y)), POT_GLINT, level * math.sin(math.pi * progress) ** 0.5 * 0.9))
    return image


def shamrock_pixels() -> tuple[tuple[int, int, str], ...]:
    return tuple((x - 1 + column, top + row, char) for x, top in SHAMROCKS for row, line in enumerate(SHAMROCK) for column, char in enumerate(line) if char != ".")


SHAMROCK_PIXELS = shamrock_pixels()
POT_PIXELS = tuple((POT_X - len(POT_OF_GOLD[0]) // 2 + column, POT_TOP + row, char) for row, line in enumerate(POT_OF_GOLD) for column, char in enumerate(line) if char != ".")


def draw_shamrocks(image: Image.Image, palette: Palette):
    illumination = min(1.0, max(palette.leaf_light) / max(DAY.leaf_light))
    d = ImageDraw.Draw(image)
    for x, y, char in SHAMROCK_PIXELS:
        d.point((x, y), fill=tuple(round(value * illumination) for value in SHAMROCK_COLORS[char]))


def draw_pot_of_gold(image: Image.Image, palette: Palette, night: float, elapsed: float, front_only: bool = False):
    illumination = min(1.0, max(palette.leaf_light) / max(DAY.leaf_light))
    tick = math.floor(elapsed * POT_GLINT_RATE)
    d = ImageDraw.Draw(image)
    for x, y, char in POT_PIXELS:
        if front_only and y < POT_TOP + POT_RIM:
            continue
        color = POT_COLORS[char]
        lit = tuple(round(value * illumination) for value in color)
        if char in "oO":
            # The gold keeps its shine after dark.
            lit = mix(lit, color, night * 0.8)
            if unit_hash(x, y, tick, 103) < POT_GLINT_CHANCE:
                lit = POT_GLINT
        d.point((x, y), fill=lit)


def pot_glow() -> tuple[int, np.ndarray]:
    """(first row, mask) of how strongly the gold lights the pixels around it, leaving the pot itself."""
    mask = candle_glow_mask(POT_X, POT_TOP + 1, POT_GLOW_REACH)
    for x, y, _ in POT_PIXELS:
        mask[y, x] = 0
    top = int(np.flatnonzero((mask > 0.004).any(axis=1))[0])
    return top, mask[top:]


POT_GLOW_ROW, POT_GLOW_MASK = pot_glow()


def draw_pot_glow(image: Image.Image, night: float, elapsed: float) -> Image.Image:
    if night <= 0:
        return image
    light = POT_GLOW_MASK * (POT_GLOW_STRENGTH * night * (0.85 + 0.15 * math.sin(elapsed * 1.7)))
    pixels = np.array(image)
    band = pixels[POT_GLOW_ROW:].astype(np.float32)
    band += (np.array(POT_GLOW, dtype=np.float32) - band) * light[..., None]
    pixels[POT_GLOW_ROW:] = np.round(band).astype(np.uint8)
    return Image.fromarray(pixels, "RGB")


def draw_leprechaun_puff(image: Image.Image, x: float, y: float, age: float):
    progress = age / LEPRECHAUN_POP_SECONDS
    if not 0 <= progress < 1:
        return
    d = ImageDraw.Draw(image)
    if progress < 0.4:
        flash = (1 - progress / 0.4) * 0.8
        for dx, dy in ((0, 0), (-1, 0), (1, 0), (0, -1), (0, 1)):
            px, py = round(x) + dx, round(y) + dy
            if 0 <= px < WIDTH and 0 <= py < HEIGHT:
                d.point((px, py), fill=mix(image.getpixel((px, py)), LEPRECHAUN_PUFF_FLASH, flash * (1 if dx == dy == 0 else 0.6)))
    radius = 1 + (LEPRECHAUN_PUFF_RADIUS - 1) * (1 - (1 - progress) ** 2)
    for index in range(LEPRECHAUN_PUFF_SPARKS):
        angle = math.tau * index / LEPRECHAUN_PUFF_SPARKS + progress * 1.5
        reach = radius * (0.7 + 0.15 * (index % 3))
        px, py = round(x + math.cos(angle) * reach), round(y + math.sin(angle) * reach * 0.85)
        twinkle = 0.55 if (index + math.floor(age * 20)) % 3 == 0 else 1.0
        if 0 <= px < WIDTH and 0 <= py < HEIGHT:
            d.point((px, py), fill=mix(image.getpixel((px, py)), LEPRECHAUN_PUFF_COLORS[index % len(LEPRECHAUN_PUFF_COLORS)], (1 - progress) * twinkle))


def draw_leprechaun(image: Image.Image, palette: Palette, pose: LeprechaunPose | None, night: float, elapsed: float):
    if pose is None:
        return
    d = ImageDraw.Draw(image)
    if pose.figure is not None:
        sprite, x, feet = pose.figure
        illumination = min(1.0, max(palette.leaf_light) / max(DAY.leaf_light))
        shade = 0.4 + 0.6 * illumination
        colors = {char: tuple(round(value * shade) for value in color) for char, color in LEPRECHAUN_COLORS.items()}
        draw_standing_sprite(d, LEPRECHAUN_SPRITES[sprite], x, round(feet), 1, colors)
        if pose.in_pot:
            draw_pot_of_gold(image, palette, night, elapsed, front_only=True)
    for x, y, face in pose.coins:
        px, py = round(x), round(y)
        if 0 <= px < WIDTH and 0 <= py < HEIGHT:
            d.point((px, py), fill=POT_COLORS["O" if face else "o"])
    if pose.puff is not None:
        draw_leprechaun_puff(image, *pose.puff)


# The leprechauns get so excited on St. Patrick's Day that now and then a whole conga line of them dances in along the
# front of the meadow, tips onto the frame's right edge and climbs it, crosses the top upside down, comes down the left
# edge and dances off along the meadow, all doing three steps and a kick together. Each dancer's feet follow the
# frame's border, so his head always points into the picture; as soon as his nose touches the next edge he tips up onto
# it (conga_path). Over the top the line passes under the corner labels, which are drawn after it.
CONGA_SLOT_SECONDS = 150
CONGA_CHANCE = 0.4
CONGA_DANCERS = 7
# Feet to feet along the path; each follower's hands then rest on the back of the dancer ahead.
CONGA_SPACING = 6
CONGA_SPEED = 14
# Rotation steps per quarter turn while tipping around a corner.
CONGA_TURN_STEPS = 6
CONGA_BEAT_SECONDS = 0.3
# The leader enters from beyond the left edge and the last dancer leaves beyond the right one.
CONGA_ENTRY_X, CONGA_EXIT_X = -5, WIDTH + 4
# Facing right, in the leprechaun's colors; the feet sit on the bottom row under CONGA_ANCHOR. A follower reaches for the
# shoulder ahead; the leader pumps a fist. The legs step apart and together, then kick out behind.
CONGA_HEAD = ("..HHH...", "..HHH...", "..KKG...", ".HHHHH..", "..BSES..", "..BBBS..", "..BBB...")
CONGA_ARMS = {"reach": ((".CCCCSS.", ".CCCC..."), {}), "up": ((".CCCC...", ".CCCC..."), {0: (6, "S"), 1: (6, "C"), 2: (6, "C"), 3: (6, "C")}), "forward": ((".CCCCC..", ".CCCC..."), {5: (7, "S"), 6: (6, "C")})}
CONGA_LEGS = {"apart": (".KKGK...", ".CW.CW..", ".K..KK.."), "together": (".KKGK...", "..CW....", "..KKK..."), "kick": ("CKKGK...", "W..CW...", "...KK...")}
CONGA_ANCHOR = 3
# One (legs, rows hopped, leader's arm) per beat.
CONGA_STEPS = (("apart", 0, "up"), ("together", 0, "forward"), ("apart", 0, "up"), ("kick", 1, "up"))


@lru_cache(maxsize=8)
def conga_sprite(arms: str, legs: str) -> tuple[str, ...]:
    body, hand = CONGA_ARMS[arms]
    rows = [list(line) for line in (*CONGA_HEAD, *body, *CONGA_LEGS[legs])]
    for row, (column, char) in hand.items():
        rows[row][column] = char
    return tuple("".join(line) for line in rows)


# Part order of the color table draw_conga builds.
CONGA_PARTS = tuple(LEPRECHAUN_COLORS)


@lru_cache(maxsize=4 * CONGA_TURN_STEPS * len(CONGA_ARMS) * len(CONGA_LEGS))
def conga_pixels(arms: str, legs: str, step: int) -> tuple[np.ndarray, np.ndarray]:
    """(offsets from the feet as (n, 2) x, y, index into CONGA_PARTS) of a dancer turned `step` / CONGA_TURN_STEPS
    quarter turns counterclockwise on screen. Each screen pixel samples the sprite through the inverse turn, so
    in-between angles lose no pixels."""
    rows = conga_sprite(arms, legs)
    height, width = len(rows), len(rows[0])
    angle = math.pi / 2 * step / CONGA_TURN_STEPS
    forward, up = (math.cos(angle), -math.sin(angle)), (-math.sin(angle), -math.cos(angle))
    reach = max(height, width) + 1
    pixels = []
    for dy in range(-reach, reach + 1):
        for dx in range(-reach, reach + 1):
            column = math.floor(dx * forward[0] + dy * forward[1] + 0.5) + CONGA_ANCHOR
            row = height - 1 - math.floor(dx * up[0] + dy * up[1] + 0.5)
            if 0 <= column < width and 0 <= row < height and rows[row][column] != ".":
                pixels.append((dx, dy, CONGA_PARTS.index(rows[row][column])))
    table = np.array(pixels, dtype=int)
    return table[:, :2], table[:, 2]


def conga_path() -> tuple[tuple[float, tuple[float, float], tuple[float, float] | None, int], ...]:
    """(length, start, pivot, quarter turns) legs of the feet's path. A dancer walks each edge until his nose touches
    the next one, then tips onto it as a rigid body, turning a quarter counterclockwise about a pivot inside the corner,
    so he lands with his feet on the new edge and his back against the old one. A leg with no pivot runs straight to the
    next leg's start."""
    right, bottom = WIDTH - 1, HEIGHT - 1
    corners = ((right, bottom), (right, 0), (0, 0), (0, bottom))
    headings = ((1, 0), (0, -1), (-1, 0), (0, 1), (1, 0))
    front = len(CONGA_HEAD[0]) - 1 - CONGA_ANCHOR
    middle = (front + CONGA_ANCHOR) / 2
    legs, point = [], (float(CONGA_ENTRY_X), float(bottom))
    for turn, ((cx, cy), (fx, fy), (nx, ny)) in enumerate(zip(corners, headings, headings[1:])):
        touch = (cx - front * fx, cy - front * fy)
        legs.append((math.dist(point, touch), point, None, turn))
        pivot = (cx - middle * fx + middle * nx, cy - middle * fy + middle * ny)
        legs.append((math.dist(touch, pivot) * math.pi / 2, touch, pivot, turn))
        point = (cx + CONGA_ANCHOR * nx, cy + CONGA_ANCHOR * ny)
    legs.append((CONGA_EXIT_X - point[0], point, None, 4))
    return tuple(legs)


CONGA_PATH = conga_path()
CONGA_LENGTH = sum(leg[0] for leg in CONGA_PATH)


def conga_place(distance: float) -> tuple[float, float, float]:
    """(x, y, quarter turns) of feet `distance` px along the path."""
    for index, (length, (x0, y0), pivot, turn) in enumerate(CONGA_PATH):
        if distance <= length:
            t = distance / length
            if pivot is None:
                x1, y1 = CONGA_PATH[index + 1][1] if index + 1 < len(CONGA_PATH) else (CONGA_EXIT_X, HEIGHT - 1)
                return x0 + (x1 - x0) * t, y0 + (y1 - y0) * t, float(turn)
            # Turning counterclockwise on screen, where y points down.
            angle, (px, py) = math.pi / 2 * t, pivot
            dx, dy = x0 - px, y0 - py
            return px + dx * math.cos(angle) + dy * math.sin(angle), py - dx * math.sin(angle) + dy * math.cos(angle), turn + t
        distance -= length
    return float(CONGA_EXIT_X), float(HEIGHT - 1), 4.0


@lru_cache(maxsize=8)
def conga_visit(slot: int, seed: int) -> tuple[float, float] | None:
    """(start, end) of the conga line in this slot, if any; it never spans two slots."""
    rng = random.Random(seed * 6133 + slot * 70913 + 109)
    if rng.random() >= CONGA_CHANCE:
        return None
    duration = (CONGA_LENGTH + (CONGA_DANCERS - 1) * CONGA_SPACING) / CONGA_SPEED
    start = slot * CONGA_SLOT_SECONDS + rng.uniform(0, CONGA_SLOT_SECONDS - duration)
    return start, start + duration


def conga_allowed(environment: "OutsideEnvironment") -> bool:
    return ST_PATRICKS in holiday_features(environment)


def conga_visits_between(seed: int, first: float, last: float):
    for slot in range(math.floor(first / CONGA_SLOT_SECONDS), math.floor(last / CONGA_SLOT_SECONDS) + 1):
        visit = conga_visit(slot, seed)
        if visit is not None and visit[0] < last and visit[1] > first:
            yield visit


def conga_visit_shown(environment: "OutsideEnvironment", visit: tuple[float, float], seed: int, elapsed: float) -> bool:
    """Whether the line dances: not while the dog is out or an abduction is on."""
    start, end = visit
    if dog_allowed(environment) and next(dog_outings_between(seed, start, end), None) is not None:
        return False
    return not abduction_overlaps(environment, start - elapsed, end - elapsed)


def conga_present(environment: "OutsideEnvironment", seed: int, first: float, last: float, elapsed: float) -> bool:
    """Whether a conga line dances at any time in [first, last]; the lone leprechaun and the animals keep out of its way."""
    return conga_allowed(environment) and any(conga_visit_shown(environment, visit, seed, elapsed) for visit in conga_visits_between(seed, first, last))


def conga_state(environment: "OutsideEnvironment", elapsed: float, seed: int) -> tuple[tuple[int, int, int, str, str], ...] | None:
    """(x, y, rotation step, arms, legs) of each dancer in view, leader first."""
    if not conga_allowed(environment):
        return None
    visit = conga_visit(math.floor(elapsed / CONGA_SLOT_SECONDS), seed)
    if visit is None or not visit[0] <= elapsed < visit[1] or not conga_visit_shown(environment, visit, seed, elapsed):
        return None
    legs, hop, pump = CONGA_STEPS[math.floor((elapsed - visit[0]) / CONGA_BEAT_SECONDS) % len(CONGA_STEPS)]
    travelled = (elapsed - visit[0]) * CONGA_SPEED
    dancers = []
    for index in range(CONGA_DANCERS):
        distance = travelled - index * CONGA_SPACING
        if not 0 <= distance <= CONGA_LENGTH:
            continue
        x, y, turns = conga_place(distance)
        step = round(turns * CONGA_TURN_STEPS)
        # A hop lifts him off whichever edge he dances on.
        angle = math.pi / 2 * turns
        x, y = x - hop * math.sin(angle), y - hop * math.cos(angle)
        dancers.append((round(x), round(y), step % (4 * CONGA_TURN_STEPS), "up" if index == 0 and pump == "up" else "forward" if index == 0 else "reach", legs))
    return tuple(dancers)


def draw_conga(image: Image.Image, palette: Palette, dancers):
    if not dancers:
        return
    illumination = min(1.0, max(palette.leaf_light) / max(DAY.leaf_light))
    colors = np.round(np.array([LEPRECHAUN_COLORS[part] for part in CONGA_PARTS]) * (0.4 + 0.6 * illumination)).astype(np.uint8)
    pixels = np.array(image)
    # Leader first, so each follower's hands land on top of the back ahead of him.
    for x, y, step, arms, legs in dancers:
        offsets, parts = conga_pixels(arms, legs, step)
        xs, ys = offsets[:, 0] + x, offsets[:, 1] + y
        shown = (xs >= 0) & (xs < WIDTH) & (ys >= 0) & (ys < HEIGHT)
        pixels[ys[shown], xs[shown]] = colors[parts[shown]]
    image.paste(Image.fromarray(pixels, "RGB"))


# Every so often on St. Patrick's Day a wave of big four-leaf clovers comes rolling along the front of the meadow like
# wheels, left to right (the way every wind effect blows), bouncing as they go and leaving a trail of lucky gold glints
# that twinkle out behind them. The fastest leads, so they spread out as they cross. A wave skips the conga line.
CLOVER_SLOT_SECONDS = 45
CLOVER_CHANCE = 0.7
CLOVER_COUNT = 3
# One leaf, pointing down at the clover's middle from above (L leaf, h sheen, d midrib); the other three are its quarter
# turns. The stem leaves the middle between the right and bottom leaves: (dx, dy) from the middle. o is the dark rim
# drawn around the turned clover.
CLOVER_LEAF = (".LL.LL.", "LhLLLLL", "LLLdLLL", "LLLdLLL", ".LLdLL.", "..LdL..", "...d...")
CLOVER_STEM = ((2, 2), (3, 3), (4, 4), (5, 5), (5, 6))
CLOVER_COLORS = {"L": (56, 186, 76), "h": (160, 236, 150), "d": (28, 118, 48), "s": (44, 132, 52), "o": (12, 46, 22)}
CLOVER_PARTS = tuple(CLOVER_COLORS)
# Its middle rolls along this row, so the leaf tips brush the meadow's bottom row; it turns one radian per this many px.
CLOVER_AXLE_ROW = HEIGHT - 1 - len(CLOVER_LEAF)
CLOVER_RADIUS = len(CLOVER_LEAF) + 0.5
CLOVER_TURN_STEPS = 32
# Px/s; each clover after the first sets off this many seconds after the one ahead.
CLOVER_SPEED = (16, 24)
CLOVER_LAG = (0.8, 2.0)
# It bounces up to CLOVER_HOP rows once every CLOVER_HOP_LENGTH px rolled.
CLOVER_HOP, CLOVER_HOP_LENGTH = 2, 22
# Gold glints mark spots every CLOVER_GLINT_SPACING px it rolls past and twinkle out over CLOVER_GLINT_TRAIL px behind it.
CLOVER_GLINT_SPACING = 5
CLOVER_GLINT_TRAIL = 18
CLOVER_GLINT_ROWS = (24, 30)
CLOVER_START_X, CLOVER_END_X = -CLOVER_RADIUS - 1, WIDTH + CLOVER_RADIUS + 1 + CLOVER_GLINT_TRAIL


def clover_cells() -> dict[tuple[int, int], str]:
    cells = {(0, 0): "d"}
    middle = len(CLOVER_LEAF[0]) // 2
    for row, line in enumerate(CLOVER_LEAF):
        for column, char in enumerate(line):
            if char == ".":
                continue
            dx, dy = column - middle, row - len(CLOVER_LEAF)
            for _ in range(4):
                cells[dx, dy] = char
                dx, dy = -dy, dx
    cells.update(dict.fromkeys(CLOVER_STEM, "s"))
    return cells


CLOVER_CELLS = clover_cells()


@lru_cache(maxsize=CLOVER_TURN_STEPS)
def clover_pixels(step: int) -> tuple[np.ndarray, np.ndarray]:
    """(offsets from the middle as (n, 2) x, y, index into CLOVER_PARTS), turned `step` / CLOVER_TURN_STEPS of a turn
    clockwise. Each screen pixel samples the clover through the inverse turn, so no pixel is lost between angles."""
    angle = math.tau * step / CLOVER_TURN_STEPS
    cos, sin = math.cos(angle), math.sin(angle)
    reach = math.ceil(max(math.hypot(*cell) for cell in CLOVER_CELLS)) + 1
    pixels = []
    for dy in range(-reach, reach + 1):
        for dx in range(-reach, reach + 1):
            cell = (math.floor(dx * cos + dy * sin + 0.5), math.floor(-dx * sin + dy * cos + 0.5))
            if cell in CLOVER_CELLS:
                pixels.append((dx, dy, CLOVER_PARTS.index(CLOVER_CELLS[cell])))
    # A dark rim around the turned silhouette keeps it apart from the green meadow behind it.
    filled = {(dx, dy) for dx, dy, _ in pixels}
    rim = {(dx + ox, dy + oy) for dx, dy in filled for ox, oy in ((1, 0), (-1, 0), (0, 1), (0, -1))} - filled
    table = np.array([*((dx, dy, CLOVER_PARTS.index("o")) for dx, dy in sorted(rim)), *pixels], dtype=int)
    return table[:, :2], table[:, 2]


@lru_cache(maxsize=8)
def clover_wave(slot: int, seed: int) -> tuple[tuple[float, float], ...] | None:
    """(start, speed) of each clover in this slot's wave, if any, fastest first; it never spans two slots."""
    rng = random.Random(seed * 5701 + slot * 81919 + 113)
    if rng.random() >= CLOVER_CHANCE:
        return None
    speeds = sorted((rng.uniform(*CLOVER_SPEED) for _ in range(CLOVER_COUNT)), reverse=True)
    lags = [0.0]
    for _ in range(CLOVER_COUNT - 1):
        lags.append(lags[-1] + rng.uniform(*CLOVER_LAG))
    length = max(lag + (CLOVER_END_X - CLOVER_START_X) / speed for lag, speed in zip(lags, speeds))
    start = slot * CLOVER_SLOT_SECONDS + rng.uniform(0, CLOVER_SLOT_SECONDS - length)
    return tuple((start + lag, speed) for lag, speed in zip(lags, speeds))


def clover_wave_span(wave: tuple[tuple[float, float], ...]) -> tuple[float, float]:
    return wave[0][0], max(start + (CLOVER_END_X - CLOVER_START_X) / speed for start, speed in wave)


def clovers_allowed(environment: "OutsideEnvironment") -> bool:
    return ST_PATRICKS in holiday_features(environment)


def clover_state(environment: "OutsideEnvironment", elapsed: float, seed: int) -> tuple[tuple[int, float], ...] | None:
    """(clover index, distance rolled) of each clover under way, or None between waves."""
    if not clovers_allowed(environment):
        return None
    wave = clover_wave(math.floor(elapsed / CLOVER_SLOT_SECONDS), seed)
    if wave is None:
        return None
    first, last = clover_wave_span(wave)
    if not first <= elapsed < last or conga_present(environment, seed, first, last, elapsed):
        return None
    return tuple((index, (elapsed - start) * speed) for index, (start, speed) in enumerate(wave) if 0 <= (elapsed - start) * speed <= CLOVER_END_X - CLOVER_START_X)


def draw_clovers(image: Image.Image, palette: Palette, clovers, elapsed: float, seed: int):
    if not clovers:
        return
    illumination = min(1.0, max(palette.leaf_light) / max(DAY.leaf_light))
    colors = np.round(np.array([CLOVER_COLORS[part] for part in CLOVER_PARTS]) * (0.4 + 0.6 * illumination)).astype(np.uint8)
    pixels = np.array(image)
    # Gold glints twinkle out along the trail behind each clover; any clover rolling over them hides them.
    glints = []
    low, high = CLOVER_GLINT_ROWS
    for index, distance in clovers:
        tail = CLOVER_START_X + distance - CLOVER_RADIUS
        for spot in range(math.ceil((tail - CLOVER_GLINT_TRAIL) / CLOVER_GLINT_SPACING), math.floor(tail / CLOVER_GLINT_SPACING) + 1):
            gx = spot * CLOVER_GLINT_SPACING
            fade = 1 - (tail - gx) / CLOVER_GLINT_TRAIL
            if 0 <= gx < WIDTH and 0 < fade <= 1:
                twinkle = 1.0 if unit_hash(seed, index, spot, math.floor(elapsed * 10), 117) < 0.6 else 0.35
                glints.append((gx, low + math.floor(unit_hash(seed, index, spot, 119) * (high - low + 1)), fade * twinkle))
    if glints:
        gx, gy, strength = (np.array(values) for values in zip(*glints))
        lit = pixels[gy, gx].astype(np.float32)
        pixels[gy, gx] = np.round(lit + (np.array(POT_GLINT, dtype=np.float32) - lit) * strength[:, None]).astype(np.uint8)
    for _, distance in clovers:
        step = round(distance / CLOVER_RADIUS / math.tau * CLOVER_TURN_STEPS) % CLOVER_TURN_STEPS
        hop = round(CLOVER_HOP * abs(math.sin(math.pi * distance / CLOVER_HOP_LENGTH)))
        offsets, parts = clover_pixels(step)
        xs, ys = offsets[:, 0] + round(CLOVER_START_X + distance), offsets[:, 1] + CLOVER_AXLE_ROW - hop
        shown = (xs >= 0) & (xs < WIDTH) & (ys >= 0) & (ys < HEIGHT)
        pixels[ys[shown], xs[shown]] = colors[parts[shown]]
    image.paste(Image.fromarray(pixels, "RGB"))


# Geese fly over in a V through the spring and fall migrations, (month, day, month, day) spans per hemisphere, with the
# south's six months from the north's. On Thanksgiving they come over far more often and replace the songbird flock.
GEESE_MIGRATIONS = {"north": ((2, 20, 4, 30), (9, 15, 11, 30)), "south": ((3, 15, 5, 31), (8, 20, 10, 31))}
GEESE_SLOT_SECONDS = 75
GEESE_CHANCE = 0.55
GEESE_MIGRATION_CHANCE = 0.15
GEESE_SPEED = 10
GEESE_COUNT = (5, 7)
# The leader's row; the V's arms then stay below the corner labels and above the treeline.
GEESE_ROW = 13
# Each rank back along an arm trails by this many columns and spreads by this many rows.
GEESE_RANK_SPACING = (5, 2)
GEESE_FLAP_RATE = 4.5
# Wingbeats ripple back along the arms, each rank this many radians behind the one ahead.
GEESE_FLAP_LAG = 0.7


@lru_cache(maxsize=8)
def geese_flight(slot: int, seed: int) -> tuple[float, float, int, int, float]:
    """(start, end, heading, count, roll) of the skein that may cross in this slot. It crosses when `roll` falls under
    the day's chance, so a quieter day's crossings are a subset of a busier day's. Never spans two slots."""
    rng = random.Random(seed * 2953 + slot * 70001 + 37)
    roll = rng.random()
    count = rng.randint(*GEESE_COUNT)
    length = (count // 2 + 1) * GEESE_RANK_SPACING[0]
    duration = (WIDTH + 2 * length + 4) / GEESE_SPEED
    start = slot * GEESE_SLOT_SECONDS + rng.uniform(1, GEESE_SLOT_SECONDS - duration - 1)
    return start, start + duration, rng.choice((-1, 1)), count, roll


def geese_migrating(environment: "OutsideEnvironment") -> bool:
    day = environment.local_date
    if day is None:
        return False
    return any((first_month, first_day) <= (day.month, day.day) <= (last_month, last_day) for first_month, first_day, last_month, last_day in GEESE_MIGRATIONS[environment.hemisphere])


def geese_chance(environment: "OutsideEnvironment") -> float:
    """The chance of a crossing per slot: high by day on Thanksgiving whatever the weather, occasional during a migration,
    and none otherwise or in weather that grounds the other birds."""
    if THANKSGIVING in holiday_features(environment):
        altitude = environment.sun_altitude
        return GEESE_CHANCE if altitude is not None and altitude > BIRD_SUN_ALTITUDE else 0.0
    if not birds_allowed(environment):
        return 0.0
    return GEESE_MIGRATION_CHANCE if geese_migrating(environment) else 0.0


def geese_flights_present(environment: "OutsideEnvironment", seed: int, first: float, last: float):
    """(start, end, heading, count) of crossings under way at any time in [first, last]; like the songbirds, the geese
    keep clear of the eagle and the skywriter."""
    chance = geese_chance(environment)
    if chance <= 0:
        return
    for slot in range(math.floor(first / GEESE_SLOT_SECONDS), math.floor(last / GEESE_SLOT_SECONDS) + 1):
        start, end, heading, count, roll = geese_flight(slot, seed)
        if roll >= chance or start > last or end <= first:
            continue
        if next(eagle_visits_present(environment, seed, start, end), None) is not None:
            continue
        if next(skywriter_shows_present(environment, seed, start, end), None) is not None:
            continue
        yield start, end, heading, count


def geese_state(environment: "OutsideEnvironment", elapsed: float, seed: int) -> tuple[float, float, int, int] | None:
    """The skein crossing at `elapsed`, if any."""
    return next(geese_flights_present(environment, seed, elapsed, elapsed), None)


def draw_geese(image: Image.Image, palette: Palette, environment: "OutsideEnvironment", elapsed: float, seed: int):
    flight = geese_state(environment, elapsed, seed)
    if flight is None:
        return
    start, _, heading, count = flight
    length = (count // 2 + 1) * GEESE_RANK_SPACING[0]
    travel = (elapsed - start) * GEESE_SPEED - length
    lead_x = travel if heading > 0 else WIDTH - 1 - travel
    d = ImageDraw.Draw(image)
    for index in range(count):
        # Geese alternate between the two arms of the V, one rank further back each pair.
        rank, arm = (index + 1) // 2, 1 if index % 2 else -1
        x = round(lead_x - heading * rank * GEESE_RANK_SPACING[0])
        y = GEESE_ROW + arm * rank * GEESE_RANK_SPACING[1]
        wing = 1 if math.sin(elapsed * GEESE_FLAP_RATE - rank * GEESE_FLAP_LAG) > 0 else -1
        for px, py in ((x - 1, y - wing), (x, y), (x + 1, y - wing)):
            if 0 <= px < WIDTH and 0 <= py < HEIGHT:
                d.point((px, py), fill=palette.roof)


# The scene draws fog below this visibility (m).
FOG_VISIBILITY = 5000
# Comfortable beach weather puts a beach umbrella up on the pond's right bank: a temperature range (°F), the highest
# dew point (°F, which measures mugginess better than relative humidity), the most cloud cover and wind (mph), and the
# lowest sun altitude. Once up, it stays up until a reading passes its limit by the margin, so a reading hovering at a
# limit cannot flicker it on and off between weather refreshes.
BEACH_TEMPERATURE, BEACH_TEMPERATURE_MARGIN = (75, 95), 2.5
BEACH_DEW_POINT, BEACH_DEW_POINT_MARGIN = 68, 2
BEACH_CLOUDS, BEACH_CLOUDS_MARGIN = 0.4, 0.1
BEACH_WIND, BEACH_WIND_MARGIN = 15, 3
BEACH_SUN_ALTITUDE, BEACH_SUN_MARGIN = 10, 2
# Clear, few and scattered clouds; every other condition (drizzle, rain, storms, snow, haze, fog, heavy cloud) keeps it down.
BEACH_CODES = frozenset({800, 801, 802})
# The July 4 cannon, the October jack-o'-lanterns, the Thanksgiving harvest display and the pot of gold stand on the
# umbrella's spot, and nobody sits out under Vesuvius's ash.
BEACH_HOLIDAYS = frozenset({"cannon", PUMPKINS, THANKSGIVING, VESUVIUS, ST_PATRICKS})
# A red and white striped beach umbrella leaning a little right, with "o" the foot of its pole at UMBRELLA_FOOT.
# R and W are the lit panels, r and w their shaded rim, T the finial and P the pole.
UMBRELLA_SPRITE = (
    ".......T.....",
    ".....RRRW....",
    "..RRWWRRWWR..",
    "RRRWWRRRRWWRR",
    "rr.wwRRRRWWRR",
    "......rr.ww.r",
    "......P......",
    ".....P.......",
    ".....P.......",
    "....P........",
    "....o........",
)
UMBRELLA_FOOT = (85, 28)
UMBRELLA_COLORS = {"R": (206, 70, 62), "r": (156, 50, 52), "W": (238, 236, 228), "w": (176, 178, 184), "T": (206, 70, 62), "P": (150, 146, 140), "o": (150, 146, 140)}
# Shade on the grass under the canopy: center, radii and darkness at the center.
UMBRELLA_SHADE = ((89, 28.6), (4.6, 1.1), 0.35)


def beach_weather(environment: "OutsideEnvironment", up: bool) -> bool:
    """Whether the beach umbrella stands: comfortable, dry, sunny daylight. Pass whether it stands now, for the margins.
    An unknown reading keeps it down."""
    weather = environment.weather
    if weather.code not in BEACH_CODES or weather.temperature is None or weather.dew_point is None or weather.wind is None or environment.sun_altitude is None:
        return False
    if holiday_features(environment) & BEACH_HOLIDAYS or (weather.visibility is not None and weather.visibility < FOG_VISIBILITY) or any(precipitation(environment)):
        return False
    slack = 1 if up else 0
    low, high = BEACH_TEMPERATURE
    return (
        low - slack * BEACH_TEMPERATURE_MARGIN <= weather.temperature <= high + slack * BEACH_TEMPERATURE_MARGIN
        and weather.dew_point <= BEACH_DEW_POINT + slack * BEACH_DEW_POINT_MARGIN
        and cloud_cover(environment) <= BEACH_CLOUDS + slack * BEACH_CLOUDS_MARGIN
        and weather.wind <= BEACH_WIND + slack * BEACH_WIND_MARGIN
        and environment.sun_altitude >= BEACH_SUN_ALTITUDE - slack * BEACH_SUN_MARGIN
    )


def umbrella_geometry() -> tuple[tuple[tuple[int, int, str], ...], tuple[tuple[int, int, float], ...]]:
    """The umbrella's pixels (x, y, part) and its shade on the grass (x, y, darkness)."""
    foot_x, foot_y = next((x, y) for y, row in enumerate(UMBRELLA_SPRITE) for x, part in enumerate(row) if part == "o")
    pixels = tuple((UMBRELLA_FOOT[0] + x - foot_x, UMBRELLA_FOOT[1] + y - foot_y, part) for y, row in enumerate(UMBRELLA_SPRITE) for x, part in enumerate(row) if part != ".")
    (cx, cy), (rx, ry), darkness = UMBRELLA_SHADE
    ground = (INDEX["field"], INDEX["foreground"], INDEX["grass"])
    shade = []
    for y in range(math.floor(cy - ry), math.ceil(cy + ry) + 1):
        for x in range(math.floor(cx - rx), math.ceil(cx + rx) + 1):
            reach = ((x - cx) / rx) ** 2 + ((y - cy) / ry) ** 2
            if reach < 1 and 0 <= x < WIDTH and 0 <= y < HEIGHT and LAND.getpixel((x, y)) in ground:
                shade.append((x, y, darkness * (1 - reach)))
    return pixels, tuple(shade)


UMBRELLA_PIXELS, UMBRELLA_SHADOW = umbrella_geometry()


def draw_beach_umbrella(image: Image.Image, palette: Palette):
    illumination = min(1.0, max(palette.leaf_light) / max(DAY.leaf_light))
    d = ImageDraw.Draw(image)
    for x, y, darkness in UMBRELLA_SHADOW:
        d.point((x, y), fill=mix(image.getpixel((x, y)), (0, 0, 0), darkness))
    for x, y, part in UMBRELLA_PIXELS:
        color = UMBRELLA_COLORS[part]
        d.point((x, y), fill=(round(color[0] * illumination), round(color[1] * illumination), round(color[2] * illumination)))


# On a crisp evening (clear, cold, dry and calm) a campfire burns between the pond and the maple from sunset until local
# midnight, but never on a holiday. Weather limits: a temperature range (°F), the least gap between temperature and dew point (°F,
# which keeps the air dry), and the most cloud cover and wind (mph). Like the beach umbrella's, each limit has a margin
# once the fire is lit, so a reading hovering at a limit cannot light and douse it between weather refreshes.
CRISP_TEMPERATURE, CRISP_TEMPERATURE_MARGIN = (25, 48), 2.5
CRISP_DEW_POINT_SPREAD, CRISP_DEW_POINT_MARGIN = 8, 2
CRISP_CLOUDS, CRISP_CLOUDS_MARGIN = 0.25, 0.1
CRISP_WIND, CRISP_WIND_MARGIN = 10, 3
CRISP_CODES = frozenset({800, 801, 802})
# The coals catch first, then the flames build as the sun sinks this many degrees below sunset. Over the last
# CAMPFIRE_BURN_DOWN_SECONDS before midnight the flames die down, and the coals go dark over the last CAMPFIRE_COALS_SECONDS.
CAMPFIRE_KINDLE_DEGREES = 1.5
CAMPFIRE_BURN_DOWN_SECONDS = 15 * 60
CAMPFIRE_COALS_SECONDS = 60
# Only the evening's half of the night counts; after midnight the fire stays out until the next sunset.
CAMPFIRE_EVENING_SECONDS = 12 * 3600
# A low, uneven pile beside the pond: joined segments give each log a crooked silhouette. The rear log rides higher
# and reaches past the front log at both ends, so the two cut ends on each side stagger and read as separate logs. The
# front log stays below the flames so it cannot hide them. Logs are ((end), (end), thickness, in front of the flames);
# an end that no other segment shares is a cut end. Stones are (x, y, radius); the coal bed (center, radii) glows
# behind the flames' base. Pixel centers are integers.
CAMPFIRE_LOGS = (((86, 27.0), (91, 26.6), 2.0, False), ((91, 26.6), (97, 27.6), 1.8, False), ((89, 29), (91, 25), 1.8, False), ((91, 25), (93, 24), 1.0, False), ((86.5, 29.4), (90, 30), 1.5, True), ((90, 30), (95, 29.4), 2.0, True))
# Rear logs are burnt black where they pass through the flames, within this many px of the flames' axis.
CAMPFIRE_CHARRED = 2.5
CAMPFIRE_STONES = ((85, 28.5, 0.8), (97, 30, 1.0))
CAMPFIRE_COAL_BED = ((91, 28), (3.5, 0.7))
# Parts: B/b lit and shaded bark, E end grain on a cut end, k ash and charred wood; S/s lit and shaded stone; c coals.
# Picked by their graded result: a dark underside outlines each log against the firelit ground, and paler or warmer
# end grain grades to stone gray or to the flames' gold.
CAMPFIRE_COLORS = {"B": (150, 118, 86), "b": (58, 44, 36), "E": (214, 204, 186), "k": (38, 28, 24), "S": (132, 128, 122), "s": (84, 82, 82)}
# The flames rise from this point, just above the front log.
CAMPFIRE_X, CAMPFIRE_BASE = 91.0, 28.4
# Full-size flames: height and half-width at the base (px). Wind leans their tips right by this many px per mph.
CAMPFIRE_FLAME_HEIGHT = 12.0
CAMPFIRE_FLAME_WIDTH = 4.4
CAMPFIRE_WIND_LEAN = 0.12
# Turbulence rises through the flames at these speeds (px/s); faster small eddies ride on slower large ones.
CAMPFIRE_RISE = (7.0, 11.0)
# Heat to color, from the flames' dim red edges to their pale yellow core. Picked by their graded result on the panel.
CAMPFIRE_HEAT = (0.12, 0.26, 0.4, 0.55, 0.72, 0.92)
CAMPFIRE_FIRE = np.array(((120, 16, 2), (196, 38, 6), (246, 90, 12), (255, 146, 28), (255, 206, 76), (255, 244, 196)), dtype=np.float32) / 255
CAMPFIRE_COAL = (np.array((150, 18, 4), dtype=np.float32) / 255, np.array((255, 110, 20), dtype=np.float32) / 255)
# Firelight: a flickering warm wash reaching this far (px) over the ground, the trunk and the underside of the canopy.
# Open air catches only CAMPFIRE_AIR_GLOW of it, a faint halo rather than a lit box of sky.
CAMPFIRE_LIGHT = (255, 146, 58)
CAMPFIRE_LIGHT_REACH = 6.5
CAMPFIRE_LIGHT_STRENGTH = 0.5
CAMPFIRE_AIR_GLOW = 0.22
# A steady stream of embers rides the plume up, joined now and then by a burst when a log pops. Each ember slows over
# CAMPFIRE_EMBER_SLOW seconds and cools as it rises, and every ember is out by CAMPFIRE_EMBER_CEILING, below the
# temperature label.
CAMPFIRE_EMBER_INTERVAL = 0.22
CAMPFIRE_EMBER_CHANCE = 0.75
CAMPFIRE_EMBER_SPEED = (6.0, 13.0)
CAMPFIRE_EMBER_LIFE = (1.2, 3.0)
CAMPFIRE_EMBER_SLOW = 1.6
CAMPFIRE_EMBER_CEILING = 9
CAMPFIRE_POP_SECONDS = 5.0
CAMPFIRE_POP_CHANCE = 0.45
CAMPFIRE_POP_EMBERS = (3, 6)
CAMPFIRE_POP_SPEED = (12.0, 18.0)


def crisp_weather(environment: "OutsideEnvironment", lit: bool) -> bool:
    """Whether the evening is crisp enough for the campfire: clear, cold, dry and calm. Pass whether the fire is lit
    now, for the margins. An unknown reading keeps it out."""
    weather = environment.weather
    if weather.code not in CRISP_CODES or weather.temperature is None or weather.dew_point is None or weather.wind is None:
        return False
    if (weather.visibility is not None and weather.visibility < FOG_VISIBILITY) or any(precipitation(environment)):
        return False
    slack = 1 if lit else 0
    low, high = CRISP_TEMPERATURE
    return (
        low - slack * CRISP_TEMPERATURE_MARGIN <= weather.temperature <= high + slack * CRISP_TEMPERATURE_MARGIN
        and weather.temperature - weather.dew_point >= CRISP_DEW_POINT_SPREAD - slack * CRISP_DEW_POINT_MARGIN
        and cloud_cover(environment) <= CRISP_CLOUDS + slack * CRISP_CLOUDS_MARGIN
        and weather.wind <= CRISP_WIND + slack * CRISP_WIND_MARGIN
    )


def campfire_state(environment: "OutsideEnvironment") -> tuple[float, float] | None:
    """(flames, coals), each 0..1, while the campfire burns: on a crisp evening between sunset and local midnight, on
    no holiday (which includes all of October, while the pumpkins sit on its spot)."""
    altitude, left = environment.sun_altitude, environment.until_midnight
    if not environment.crisp or altitude is None or left is None or altitude >= SET_ALTITUDE or left > CAMPFIRE_EVENING_SECONDS:
        return None
    if holiday_features(environment):
        return None
    kindle = min(1.0, (SET_ALTITUDE - altitude) / CAMPFIRE_KINDLE_DEGREES)
    return min(kindle, left / CAMPFIRE_BURN_DOWN_SECONDS), min(1.0, kindle * 3, left / CAMPFIRE_COALS_SECONDS)


def campfire_pixels() -> tuple[dict[tuple[int, int], str], dict[tuple[int, int], str]]:
    """The campfire's pixels by part (see CAMPFIRE_COLORS): those behind the flames, then those in front of them."""
    back: dict[tuple[int, int], str] = {}
    front: dict[tuple[int, int], str] = {}
    shared = Counter(point for start, end, *_ in CAMPFIRE_LOGS for point in (start, end))
    for (ax, ay), (bx, by), thickness, ahead in CAMPFIRE_LOGS:
        cells = front if ahead else back
        # A lying log is measured down each column and a standing one across each row, so it keeps an even thickness
        # in pixels and its ends are cut square to the screen: a cut end shows as one clean column (or row) of end grain.
        lying = abs(bx - ax) >= abs(by - ay)
        (a, b), (c, d) = ((ax, bx), (ay, by)) if lying else ((ay, by), (ax, bx))
        # The lit side faces up on a lying log and toward the fire on a standing one.
        lit = -1 if lying else 1 if CAMPFIRE_X > ax else -1
        first, last = (math.ceil(a), math.floor(b)) if a < b else (math.floor(a), math.ceil(b))
        cuts = {first: shared[ax, ay] == 1, last: shared[bx, by] == 1}
        for along in range(min(first, last), max(first, last) + 1):
            middle = c + (d - c) * (along - a) / (b - a)
            for across in range(math.floor(middle - thickness), math.ceil(middle + thickness) + 1):
                side = (across - middle) * lit
                if not -thickness / 2 < side <= thickness / 2:
                    continue
                x, y = (along, across) if lying else (across, along)
                if not ahead and abs(x - CAMPFIRE_X) < CAMPFIRE_CHARRED:
                    cells[x, y] = "k"
                elif cuts.get(along):
                    cells[x, y] = "E"
                else:
                    cells[x, y] = "B" if side > 0 else "b"
    (cx, cy), (rx, ry) = CAMPFIRE_COAL_BED
    for y in range(math.floor(cy - ry), math.ceil(cy + ry) + 1):
        for x in range(math.floor(cx - rx), math.ceil(cx + rx) + 1):
            if ((x - cx) / rx) ** 2 + ((y - cy) / ry) ** 2 <= 1:
                # Dark ash breaks up the glowing bed.
                back[x, y] = "k" if grain(x, y, 47) < 30 else "c"
    for sx, sy, radius in CAMPFIRE_STONES:
        for y in range(math.floor(sy - radius), math.ceil(sy + radius) + 1):
            for x in range(math.floor(sx - radius), math.ceil(sx + radius) + 1):
                if math.hypot(x - sx, y - sy) < radius + 0.3:
                    # Lit from the fire's side and from above.
                    front[x, y] = "S" if y < sy or (x - sx) * (CAMPFIRE_X - sx) > 0 else "s"
    back = {point: char for point, char in back.items() if point not in front}
    return tuple({point: char for point, char in cells.items() if 0 <= point[0] < WIDTH and 0 <= point[1] < HEIGHT} for cells in (back, front))


def campfire_layer(cells: dict[tuple[int, int], str]) -> tuple[np.ndarray, np.ndarray]:
    """(points, base colors) of a layer's solid pixels, leaving out the glowing coals."""
    solid = [(point, CAMPFIRE_COLORS[char]) for point, char in cells.items() if char != "c"]
    return np.array([point for point, _ in solid], dtype=int), np.array([color for _, color in solid], dtype=np.float32)


CAMPFIRE_BACK_CELLS, CAMPFIRE_FRONT_CELLS = campfire_pixels()
CAMPFIRE_COAL_PIXELS = np.array([point for point, char in CAMPFIRE_BACK_CELLS.items() if char == "c"], dtype=int)
CAMPFIRE_BACK, CAMPFIRE_BACK_COLORS = campfire_layer(CAMPFIRE_BACK_CELLS)
CAMPFIRE_FRONT, CAMPFIRE_FRONT_COLORS = campfire_layer(CAMPFIRE_FRONT_CELLS)
# The fire lights its own logs and stones this much: their colors brighten toward full and warm toward the firelight,
# rather than taking the ground's wash, which would flood them into one orange block.
CAMPFIRE_SELF_LIGHT, CAMPFIRE_SELF_WARMTH = 0.85, 0.08


def wrapping_noise(size: int, cell: int, salt: int) -> np.ndarray:
    """Smooth value noise on a square tile that wraps both ways, so it can scroll forever."""
    count = size // cell
    grid = np.random.default_rng(salt).random((count, count))
    steps = np.arange(size) / cell
    low = np.floor(steps).astype(int)
    fraction = steps - low
    fraction = fraction * fraction * (3 - 2 * fraction)
    high = (low + 1) % count
    rows = grid[low] + (grid[high] - grid[low]) * fraction[:, None]
    return (rows[:, low] + (rows[:, high] - rows[:, low]) * fraction[None, :]).astype(np.float32)


CAMPFIRE_NOISE_SIZE = 64
CAMPFIRE_NOISE = (wrapping_noise(CAMPFIRE_NOISE_SIZE, 4, 401), wrapping_noise(CAMPFIRE_NOISE_SIZE, 2, 402))


def sample_noise(tile: np.ndarray, xs: np.ndarray, ys: np.ndarray) -> np.ndarray:
    """Bilinear samples of a wrapping noise tile at fractional coordinates, so scrolling noise moves smoothly."""
    x0, y0 = np.floor(xs), np.floor(ys)
    fx, fy = xs - x0, ys - y0
    x0, y0 = x0.astype(int) % CAMPFIRE_NOISE_SIZE, y0.astype(int) % CAMPFIRE_NOISE_SIZE
    x1, y1 = (x0 + 1) % CAMPFIRE_NOISE_SIZE, (y0 + 1) % CAMPFIRE_NOISE_SIZE
    top = tile[y0, x0] + (tile[y0, x1] - tile[y0, x0]) * fx
    bottom = tile[y1, x0] + (tile[y1, x1] - tile[y1, x0]) * fx
    return top + (bottom - top) * fy


# The flames are evaluated in this box (rows, columns) around their base.
CAMPFIRE_FLAME_ROWS = np.arange(math.floor(CAMPFIRE_BASE - CAMPFIRE_FLAME_HEIGHT * 1.5), math.ceil(CAMPFIRE_BASE) + 1)
CAMPFIRE_FLAME_COLUMNS = np.arange(math.floor(CAMPFIRE_X) - 8, math.ceil(CAMPFIRE_X) + 9)
CAMPFIRE_FLAME_Y, CAMPFIRE_FLAME_X = np.meshgrid(CAMPFIRE_FLAME_ROWS.astype(np.float32), CAMPFIRE_FLAME_COLUMNS.astype(np.float32), indexing="ij")
CAMPFIRE_SURFACES = (np.asarray(LAND) != 0) | (np.asarray(LEAFY_TREE) != 0) | (np.asarray(BARE_TREE) != 0)
CAMPFIRE_GLOW = np.exp(-((FIREWORK_X - CAMPFIRE_X) ** 2 + ((FIREWORK_Y - (CAMPFIRE_BASE - 3)) * 1.3) ** 2) / (2 * CAMPFIRE_LIGHT_REACH**2)) * CAMPFIRE_LIGHT_STRENGTH * np.where(CAMPFIRE_SURFACES, 1.0, CAMPFIRE_AIR_GLOW)
CAMPFIRE_GLOW[CAMPFIRE_GLOW < 0.004] = 0
# Everything the fire lights, from the firelight to the farthest embers, falls in this corner (top row, left column),
# so only it is blended each frame.
CAMPFIRE_REGION = (min(int(np.flatnonzero(CAMPFIRE_GLOW.any(axis=1))[0]), CAMPFIRE_EMBER_CEILING - 1), min(int(np.flatnonzero(CAMPFIRE_GLOW.any(axis=0))[0]), math.floor(CAMPFIRE_X) - 18))
CAMPFIRE_GLOW = CAMPFIRE_GLOW[CAMPFIRE_REGION[0] :, CAMPFIRE_REGION[1] :, None].astype(np.float32)
# Heat to premultiplied flame color, as a lookup table over CAMPFIRE_HEAT's range.
CAMPFIRE_RAMP_HEAT = np.linspace(CAMPFIRE_HEAT[0], CAMPFIRE_HEAT[-1], 256)
CAMPFIRE_RAMP = (np.stack([np.interp(CAMPFIRE_RAMP_HEAT, CAMPFIRE_HEAT, CAMPFIRE_FIRE[:, channel]) for channel in range(3)], axis=-1) * np.clip((CAMPFIRE_RAMP_HEAT - CAMPFIRE_HEAT[0]) / (CAMPFIRE_HEAT[1] - CAMPFIRE_HEAT[0]), 0, 1)[:, None]).astype(np.float32)


def campfire_flicker(elapsed: float) -> float:
    """0..1 brightness of the whole fire: a slow breathing with quicker flutters on top, never a hard jump."""
    return 0.86 + 0.07 * math.sin(elapsed * 4.3) + 0.04 * math.sin(elapsed * 7.9 + 1.1) + 0.03 * math.sin(elapsed * 13.1 + 2.3)


def campfire_flames(light: np.ndarray, flames: float, elapsed: float, wind: float):
    """Add the flames to `light`: a teardrop of heat eroded by turbulence rising through it, so tongues lick up, split
    and break off as wisps. Everything is continuous in `elapsed`, so the motion is smooth at any frame rate."""
    if flames <= 0.02:
        return
    height = CAMPFIRE_FLAME_HEIGHT * (0.25 + 0.75 * flames) * (1 + 0.07 * math.sin(elapsed * 3.1) + 0.05 * math.sin(elapsed * 5.3 + 1.7))
    width = CAMPFIRE_FLAME_WIDTH * (0.55 + 0.45 * flames)
    xs, ys = CAMPFIRE_FLAME_X, CAMPFIRE_FLAME_Y
    rise = np.clip((CAMPFIRE_BASE - ys) / height, 0, None)
    large, small = CAMPFIRE_NOISE
    # The flames lean with the wind and sway on their own, and rising eddies bend each tongue, more toward the tips.
    sway = 0.45 * math.sin(elapsed * 1.7) + 0.3 * math.sin(elapsed * 2.9 + 0.7)
    warp = (sample_noise(large, xs * 0.7 + 31, ys * 0.6 + elapsed * CAMPFIRE_RISE[0]) - 0.5) * 2.6
    lean = min(wind, 20) * CAMPFIRE_WIND_LEAN * rise**1.5 + sway * rise**1.2 + warp * rise
    across = (xs - CAMPFIRE_X - lean) / (width * np.clip(1 - 0.7 * rise, 0.2, 1))
    body = np.clip(1 - across**2, 0, 1) * np.clip(1.1 - rise, 0, 1) ** 0.6
    turbulence = 0.55 * sample_noise(large, xs * 0.9, ys * 0.8 + elapsed * CAMPFIRE_RISE[0]) + 0.45 * sample_noise(small, xs * 2.2 + 17, ys * 0.7 + elapsed * CAMPFIRE_RISE[1])
    # Turbulence eats into the flames harder toward the tips, which breaks them into tongues and loose wisps; the
    # small eddies are stretched upright, so the tongues split along the way the flames rise.
    heat = body * (0.3 + 1.2 * turbulence) - (1 - turbulence) * (0.1 + 0.8 * rise)
    # The fire is hottest low down, where it feeds on the logs.
    heat = heat + 0.2 * body * np.clip(1 - 2 * rise, 0, 1)
    heat = heat * (0.75 + 0.25 * campfire_flicker(elapsed))
    index = np.clip((heat - CAMPFIRE_HEAT[0]) * (255 / (CAMPFIRE_HEAT[-1] - CAMPFIRE_HEAT[0])), 0, 255).astype(int)
    rows = slice(CAMPFIRE_FLAME_ROWS[0], CAMPFIRE_FLAME_ROWS[-1] + 1)
    columns = slice(CAMPFIRE_FLAME_COLUMNS[0], CAMPFIRE_FLAME_COLUMNS[-1] + 1)
    light[rows, columns] = np.maximum(light[rows, columns], CAMPFIRE_RAMP[index])


def campfire_coals(light: np.ndarray, coals: float, flames: float, elapsed: float):
    """The bed of coals glows and pulses unevenly, each coal on its own slow rhythm."""
    if coals <= 0:
        return
    xs, ys = CAMPFIRE_COAL_PIXELS[:, 0].astype(np.float32), CAMPFIRE_COAL_PIXELS[:, 1].astype(np.float32)
    pulse = sample_noise(CAMPFIRE_NOISE[1], xs * 3.7, ys * 5.3 + elapsed * 1.3)
    warmth = np.clip(0.25 + 0.75 * pulse * (0.6 + 0.4 * flames), 0, 1)[:, None]
    colors = (CAMPFIRE_COAL[0] + (CAMPFIRE_COAL[1] - CAMPFIRE_COAL[0]) * warmth) * (coals * (0.4 + 0.5 * warmth))
    light[CAMPFIRE_COAL_PIXELS[:, 1], CAMPFIRE_COAL_PIXELS[:, 0]] = np.maximum(light[CAMPFIRE_COAL_PIXELS[:, 1], CAMPFIRE_COAL_PIXELS[:, 0]], colors)


def campfire_embers(flames: float, elapsed: float, seed: int, wind: float) -> list[tuple[float, float, float, float]]:
    """(x, y, heat, brightness) of each ember in the air. Embers are numbered by when they leave the fire, and each
    one's path is a pure function of its number, so any moment can be drawn without replaying the ones before it.
    A smaller fire throws fewer embers, dropping them in a fixed order."""
    embers = []
    newest = math.floor(elapsed / CAMPFIRE_EMBER_INTERVAL)
    oldest = math.floor((elapsed - CAMPFIRE_EMBER_LIFE[1]) / CAMPFIRE_EMBER_INTERVAL) - 1
    # (launch time, ember number, hash salt, speed range, sideways spread)
    launches = [(n * CAMPFIRE_EMBER_INTERVAL + unit_hash(seed, n, 501) * CAMPFIRE_EMBER_INTERVAL, n, 0, CAMPFIRE_EMBER_SPEED, 1.0) for n in range(oldest, newest + 1) if unit_hash(seed, n, 502) < CAMPFIRE_EMBER_CHANCE * flames]
    # When a log pops it throws a quick burst of faster embers, spread wider.
    for slot in range(math.floor((elapsed - CAMPFIRE_EMBER_LIFE[1]) / CAMPFIRE_POP_SECONDS), math.floor(elapsed / CAMPFIRE_POP_SECONDS) + 1):
        if flames < 0.3 or unit_hash(seed, slot, 511) > CAMPFIRE_POP_CHANCE:
            continue
        at = (slot + 0.1 + 0.8 * unit_hash(seed, slot, 512)) * CAMPFIRE_POP_SECONDS
        count = CAMPFIRE_POP_EMBERS[0] + math.floor(unit_hash(seed, slot, 513) * (CAMPFIRE_POP_EMBERS[1] - CAMPFIRE_POP_EMBERS[0] + 1))
        launches += [(at + index * 0.03, slot * 16 + index, 50, CAMPFIRE_POP_SPEED, 2.5) for index in range(count)]
    for start, n, salt, (slowest, fastest), spread in launches:
        age = elapsed - start
        life = CAMPFIRE_EMBER_LIFE[0] + (CAMPFIRE_EMBER_LIFE[1] - CAMPFIRE_EMBER_LIFE[0]) * unit_hash(seed, n, salt + 503)
        if not 0 <= age < life:
            continue
        speed = slowest + (fastest - slowest) * unit_hash(seed, n, salt + 504)
        phase = unit_hash(seed, n, salt + 505) * math.tau
        x = CAMPFIRE_X + (unit_hash(seed, n, salt + 506) - 0.5) * 3 * (0.5 + 0.5 * flames)
        x += ((unit_hash(seed, n, salt + 507) - 0.5) * 3.2 * spread + min(wind, 25) * SMOKE_WIND_DRIFT * 0.6) * age
        x += 0.8 * math.sin(age * 3.1 + phase) * min(1.0, age)
        y = CAMPFIRE_BASE - 2 - 2 * flames - speed * CAMPFIRE_EMBER_SLOW * (1 - math.exp(-age / CAMPFIRE_EMBER_SLOW))
        heat = 1 - age / life
        ceiling = min(1.0, max(0.0, (y - CAMPFIRE_EMBER_CEILING) / 3))
        twinkle = 0.7 + 0.3 * math.sin(age * 15 + phase * 3)
        brightness = (0.35 + 0.65 * heat) * twinkle * ceiling * min(1.0, age / 0.08) * min(1.0, heat / 0.15)
        if brightness > 0.02:
            embers.append((x, y, heat, brightness))
    return embers


def draw_campfire(image: Image.Image, palette: Palette):
    """The coal bed's dark ashes; the logs, stones and the glow are drawn with the fire's light."""
    ash = tuple(round(value * min(1.0, max(palette.leaf_light) / max(DAY.leaf_light))) for value in CAMPFIRE_COLORS["k"])
    paste_overlay(image, [(CAMPFIRE_COAL_PIXELS, ash, 1.0)])


def firelit(colors: np.ndarray, illumination: float, glow: float) -> np.ndarray:
    lit = colors * (illumination + (1 - illumination) * CAMPFIRE_SELF_LIGHT * glow)
    return lit + (np.array(CAMPFIRE_LIGHT, dtype=np.float32) - lit) * (CAMPFIRE_SELF_WARMTH * glow)


def draw_campfire_light(image: Image.Image, palette: Palette, state: tuple[float, float], night: float, elapsed: float, seed: int, wind: float) -> Image.Image:
    """Firelight washes over the ground, the trunk and the leaves above; the coals, flames and embers glow over it and
    over the sticks behind them, so they stay saturated, and the firelit front log and stones stand below the flames."""
    flames, coals = state
    glow = max(flames, 0.35 * coals) * campfire_flicker(elapsed) * (0.35 + 0.65 * night)
    top, left = CAMPFIRE_REGION
    pixels = np.array(image)
    region = pixels[top:, left:].astype(np.float32)
    region = np.round(region + (np.array(CAMPFIRE_LIGHT, dtype=np.float32) - region) * (CAMPFIRE_GLOW * glow))
    illumination = min(1.0, max(palette.leaf_light) / max(DAY.leaf_light))
    region[CAMPFIRE_BACK[:, 1] - top, CAMPFIRE_BACK[:, 0] - left] = firelit(CAMPFIRE_BACK_COLORS, illumination, glow)
    light = np.zeros((HEIGHT, WIDTH, 3), dtype=np.float32)
    campfire_coals(light, coals, flames, elapsed)
    campfire_flames(light, flames, elapsed, wind)
    embers = campfire_embers(flames, elapsed, seed, wind)
    if embers:
        xs, ys, heats, weights = (np.array(values, dtype=np.float32) for values in zip(*embers))
        colors = np.where((heats > 0.6)[:, None], EMBER_WARM + (EMBER_HOT - EMBER_WARM) * ((heats - 0.6) / 0.4)[:, None], EMBER_COOL + (EMBER_WARM - EMBER_COOL) * (heats / 0.6)[:, None])
        splat(light, xs, ys, colors, weights)
    # Laid over the scene as premultiplied light, like composite_light, within the fire's corner only.
    light = np.clip(light[top:, left:], 0, 1)
    region = region * (1 - light.max(axis=-1, keepdims=True)) + light * 255
    region[CAMPFIRE_FRONT[:, 1] - top, CAMPFIRE_FRONT[:, 0] - left] = firelit(CAMPFIRE_FRONT_COLORS, illumination, glow)
    pixels[top:, left:] = np.round(region).astype(np.uint8)
    return Image.fromarray(pixels, "RGB")


# August 24: the mountain re-enacts the eruption of Vesuvius in AD 79, after Pliny the Younger's letters, compressed into
# one day on the displayed clock. Steam and ash puff from the summit through the morning, with small blasts that shake the
# ground; the ground rumbles in the last minute before noon; at noon exactly the vent blasts open and a Plinian column
# shoots up and spreads into Pliny's "umbrella pine", hurling glowing bombs, flickering with lightning and darkening the
# sky while pumice rains downwind (white first, then gray, as at Pompeii). Toward evening the column collapses into glowing
# pyroclastic flows and fires blaze on the flanks ("broad sheets of fire"). Then it dies down, gone before midnight.
# Phase times are seconds from noon: the morning smoke (first wisps, steady, thickest); the rumble; the column and vent
# dying down; then (rise, fade) for trapezoid(): the ash darkness, the ash deck spreading over the whole sky, the ash
# blanket settling on the scene, the flows and the fires.
VESUVIUS_SMOKE = (-5 * 3600, -4 * 3600, -1800)
VESUVIUS_RUMBLE_SECONDS = 40
VESUVIUS_WANE = (8.5 * 3600, 11.9 * 3600)
VESUVIUS_ASH = ((0, 1.5 * 3600), (8 * 3600, 11 * 3600))
VESUVIUS_DECK = ((60, 1.5 * 3600), (8.5 * 3600, 11.6 * 3600))
VESUVIUS_BLANKET = ((0.2 * 3600, 7 * 3600), (10 * 3600, 11.8 * 3600))
VESUVIUS_FLOWS = ((5 * 3600, 6 * 3600), (9 * 3600, 10.5 * 3600))
VESUVIUS_FIRES = ((1.5 * 3600, 4.5 * 3600), (9.5 * 3600, 11.8 * 3600))
# The morning smoke turns from steam to ash over this last stretch before noon.
VESUVIUS_SMOKE_DARKENS = (-2 * 3600, 0)
# Pumice falls white at first and gray once the column starts to collapse.
VESUVIUS_GRAY_PUMICE = (4.5 * 3600, 5.5 * 3600)
VESUVIUS_VENT = (float(MOUNTAIN_SUMMIT[0]), MOUNTAIN_SUMMIT[1] - 0.5)
# The smoke and ash column only exist above the vent, so only these top rows are computed.
VESUVIUS_PLUME_ROWS = math.ceil(VESUVIUS_VENT[1]) + 1
# The column's top row at full strength, and how fast (seconds) it shoots up there at noon; the umbrella spreads over
# VESUVIUS_SPREAD_SECONDS and the high winds stretch it up to VESUVIUS_DRIFT pixels downwind (always to the right, like
# every wind effect) over VESUVIUS_DRIFT_SECONDS.
VESUVIUS_TOP = 1.5
VESUVIUS_RISE_SECONDS = 2.2
VESUVIUS_SPREAD_SECONDS = 20.0
VESUVIUS_DRIFT = 45
VESUVIUS_DRIFT_SECONDS = 2 * 3600
# Billows rise through the column at this many rows a second and roll along the umbrella at VESUVIUS_ROLL.
VESUVIUS_BILLOW_SPEED = 1.6
VESUVIUS_ROLL = 0.6
# The ash deck spreads out from the umbrella, a little upwind and further downwind: VESUVIUS_DECK_REACH (upwind,
# downwind) columns at full strength. Its lumpy base sinks from VESUVIUS_DECK_BASE rows. It covers a bit over half the
# sky, so the open sky to the left and above the horizon still shows the weather. After dark its belly glows with the
# vent and the fires below, over VESUVIUS_DECK_GLOW_REACH columns either side of the vent.
VESUVIUS_DECK_REACH = (34, 60)
VESUVIUS_DECK_BASE = (2.5, 7.5)
VESUVIUS_DECK_GLOW_REACH = 35
# The ash darkness pulls the sky toward these colors and everything else toward the haze; the sun turns a dim red.
VESUVIUS_ASH_SKY = ((96, 80, 70), (136, 108, 84), (178, 128, 86))
VESUVIUS_ASH_HAZE = (58, 52, 48)
VESUVIUS_ASH_SKY_MIX, VESUVIUS_ASH_LAND_MIX = 0.6, 0.3
VESUVIUS_ASH_SUN = (200, 118, 84)
# Plume colors: shaded and sunlit ash, the morning's steam, and the vent's incandescence reflected from below.
VESUVIUS_ASH_SHADE = (52, 47, 46)
VESUVIUS_ASH_LIT = (178, 166, 152)
VESUVIUS_STEAM = (214, 212, 206)
VESUVIUS_HEAT = (255, 104, 28)
# Ash bursts (morning) and pyroclastic flows (evening) are scheduled per slot and never cross its end; each slot's chance
# scales with the phase's level when the event starts.
VESUVIUS_BURST_SLOT, VESUVIUS_BURST_SECONDS, VESUVIUS_BURST_CHANCE = 180.0, 30.0, 0.8
VESUVIUS_FLOW_SLOT, VESUVIUS_FLOW_SECONDS, VESUVIUS_FLOW_CHANCE = 70.0, 34.0, 0.85
# A flow's front runs down its path with this time constant; its cloud thickens downhill and fades over its last part.
VESUVIUS_FLOW_TAU = 3.0
# Flows run down the skyline either side of the summit, and down the spur on the face toward the viewer.
VESUVIUS_FLOW_PATHS = (
    tuple(MOUNTAIN[: MOUNTAIN.index(MOUNTAIN_SUMMIT) + 1][::-1]),
    tuple(MOUNTAIN[MOUNTAIN.index(MOUNTAIN_SUMMIT) : -1]),
    (MOUNTAIN_SUMMIT, *MOUNTAIN_EAST_FACE[:-4:-1]),
)
VESUVIUS_FLOW_ASH = (150, 138, 126)
VESUVIUS_FLOW_GLOW = np.array((1.0, 0.5, 0.18), dtype=np.float32)
# Volcanic lightning in the ash: one chance per slot for a bolt that flickers through a few quick strokes, scaled by the
# column's strength, so a full column throws 20 bolts a minute. It crawls
# through the umbrella and deck, runs up the column, or strikes down to the mountain: (kind, weight).
VESUVIUS_BOLT_SLOT, VESUVIUS_BOLT_CHANCE = 3.0, 1.0
VESUVIUS_BOLT_KINDS = (("cloud", 0.45), ("column", 0.25), ("ground", 0.3))
VESUVIUS_BOLT_STROKES = (2, 4)
VESUVIUS_BOLT_AFTER = 8.0
# Glowing bombs: a launch chance per slot from a rate per second (the opening barrage decays to a steady rate), thrown
# from the vent under screen gravity (px/s²), then cooling where they land on the flank.
VESUVIUS_BOMB_SLOT = 0.05
VESUVIUS_BOMB_RATE = (16.0, 3.0)
VESUVIUS_BOMB_BARRAGE_SECONDS = 40.0
VESUVIUS_GRAVITY = 9.0
VESUVIUS_BOMB_RISE = (6.0, 14.5)
VESUVIUS_BOMB_SIDEWAYS = 7.0
VESUVIUS_BOMB_MAX_FLIGHT = 4.0
VESUVIUS_BOMB_EMBER_SECONDS = 3.5
VESUVIUS_BOMB_HOT = np.array((1.0, 0.8, 0.45), dtype=np.float32)
VESUVIUS_BOMB_TRAIL = np.array((0.85, 0.3, 0.06), dtype=np.float32)
VESUVIUS_BOMB_EMBER = np.array((0.8, 0.2, 0.04), dtype=np.float32)
VESUVIUS_VENT_GLOW = np.array((1.0, 0.72, 0.3), dtype=np.float32)
VESUVIUS_FIRE = np.array((1.0, 0.5, 0.15), dtype=np.float32)
VESUVIUS_FLAME_TIP = np.array((1.0, 0.78, 0.3), dtype=np.float32)
# Fires catch on the mountain's face first, then spread down to the hills and the tree line before it.
VESUVIUS_FIRE_SPOTS = (14, 10)
# A fountain of glowing spatter keeps leaping from the crater while the column stands: (particles, launch speeds px/s).
VESUVIUS_FOUNTAIN = (14, (10.0, 18.0))
# Each fire spot lights a small patch of the flank around it.
VESUVIUS_FIRE_HALO = np.exp(-(np.arange(-2, 3)[:, None] ** 2 + np.arange(-2, 3)[None, :] ** 2) / 1.3).astype(np.float32) * 0.9
# At noon: a flash and a shock ring racing out through the air; the scene shakes (amplitude in pixels) through the rumble,
# the blast and each morning burst's first moments.
VESUVIUS_FLASH_SECONDS = 2.0
VESUVIUS_FLASH = np.array((1.0, 0.93, 0.8), dtype=np.float32)
VESUVIUS_RING_SECONDS, VESUVIUS_RING_SPEED = 1.0, 70.0
VESUVIUS_RING = np.array((0.85, 0.88, 0.95), dtype=np.float32)
VESUVIUS_SHAKE = {"rumble": 1.0, "blast": 2.0, "burst": 1.0}
VESUVIUS_BLAST_SHAKE_SECONDS, VESUVIUS_BURST_SHAKE_SECONDS = 15.0, 1.2
# The corner labels and notice step aside from the start of the rumble until this many seconds after noon.
VESUVIUS_LABELS_RETURN_SECONDS = 5.0
# Falling pumice drifts down and right of the vent's column; (x, y, pace, phase).
VESUVIUS_ASHFALL = tuple((grain(i, 41) / 97 * 140, grain(i, 43) / 97 * 36, 0.6 + grain(i, 47) / 97 * 0.8, grain(i, 53)) for i in range(110))
# The fall starts this far left, under the umbrella, and spreads upwind with the deck.
VESUVIUS_ASHFALL_LEFT = 64
VESUVIUS_PUMICE = ((226, 220, 204), (126, 122, 118))
VESUVIUS_NOISE = (wrapping_noise(CAMPFIRE_NOISE_SIZE, 4, 501), wrapping_noise(CAMPFIRE_NOISE_SIZE, 2, 502), wrapping_noise(CAMPFIRE_NOISE_SIZE, 8, 503))
# The eruption shows on the sky and the mountain only: the hills, the hut and the trees stand in front of it.
VESUVIUS_SKY = np.asarray(LAND) == 0
VESUVIUS_BACKDROP = np.isin(np.asarray(LAND), (0, INDEX["far"], INDEX["peak"]))
# The fires also burn on the hills and the tree line in front of the mountain, but behind the meadow, hut and trees.
VESUVIUS_FIRE_GROUND = np.isin(np.asarray(LAND), (0, INDEX["far"], INDEX["peak"], INDEX["hill"], INDEX["ridge"]))
# The settled ash, by the order land layers stand in from back to front: a pixel's top catches ash when the pixel above it
# is sky or something farther back. Windows and the door stay clear.
VESUVIUS_LAYER_RANKS = {"far": 1, "peak": 1, "hill": 2, "ridge": 3, "field": 4, "water": 5, "leaf": 7, "leaf_dark": 7, "foreground": 8, "grass": 8}
VESUVIUS_LAYER_DEFAULT_RANK = 6
VESUVIUS_BARE = ("glass", "door")
# Ash settles grain by grain: (first threshold, spread, opacity) of the blanket level at which each pixel of a kind turns
# gray. Exposed tops come first, then a second row beneath them, then a dusting over the open ground, pond and mountain.
VESUVIUS_SETTLE = {"top": (0.0, 0.45, 0.85), "under": (0.45, 0.35, 0.7), "dust": (0.3, 1.1, 0.45)}
VESUVIUS_DUST = ("field", "foreground", "grass", "water", "far", "peak", "hill")
VESUVIUS_SETTLED = (164, 158, 150)


@dataclass(frozen=True)
class Eruption:
    # Seconds from noon on the displayed clock; negative in the morning.
    age: float
    smoke: float
    column: float
    ash: float
    flows: float
    fires: float
    deck: float
    blanket: float
    # How far Jupiter has cleared the sky of the ash and the eruption's sky effects (0-1) while he is there.
    hush: float = 0.0


def vesuvius_levels(age: float) -> Eruption:
    """Each phase's strength (0-1) `age` seconds from noon."""
    first, steady, thickest = VESUVIUS_SMOKE
    smoke = smoothstep(first, steady, age) * (0.35 + 0.65 * smoothstep(steady, thickest, age)) if age < 0 else 0.0
    column = 1 - smoothstep(*VESUVIUS_WANE, age) if age >= 0 else 0.0
    return Eruption(age, smoke, column, trapezoid(age, *VESUVIUS_ASH), trapezoid(age, *VESUVIUS_FLOWS), trapezoid(age, *VESUVIUS_FIRES), trapezoid(age, *VESUVIUS_DECK), trapezoid(age, *VESUVIUS_BLANKET))


def vesuvius_state(environment: "OutsideEnvironment") -> Eruption | None:
    """The eruption on August 24 at the displayed moment, or None."""
    moment = environment.moment
    if moment is None or VESUVIUS not in holiday_features(environment):
        return None
    # Noon as an absolute time, so the blast lands on it exactly.
    eruption = vesuvius_levels(moment.timestamp() - datetime(moment.year, moment.month, moment.day, 12, tzinfo=moment.tzinfo).timestamp())
    ruin = hut_ruin(environment)
    return eruption if ruin is None or ruin.hush <= 0 else replace(eruption, hush=ruin.hush)


def vesuvius_ash(environment: "OutsideEnvironment") -> float:
    eruption = vesuvius_state(environment)
    return 0.0 if eruption is None else eruption.ash * (1 - eruption.hush)


@lru_cache(maxsize=64)
def vesuvius_burst_plan(slot: int, seed: int) -> tuple[float, float]:
    rng = random.Random(seed * 17 + slot * 6151 + 1)
    return rng.random(), rng.uniform(0, VESUVIUS_BURST_SLOT - VESUVIUS_BURST_SECONDS)


def vesuvius_burst(eruption: Eruption | None, elapsed: float, seed: int) -> float | None:
    """Seconds into the morning ash burst under way, or None. Bursts end before the rumble."""
    if eruption is None:
        return None
    slot, into = divmod(elapsed, VESUVIUS_BURST_SLOT)
    roll, start = vesuvius_burst_plan(int(slot), seed)
    if not start <= into < start + VESUVIUS_BURST_SECONDS:
        return None
    age = into - start
    began = eruption.age - age
    if began + VESUVIUS_BURST_SECONDS > -VESUVIUS_RUMBLE_SECONDS or roll >= VESUVIUS_BURST_CHANCE * vesuvius_levels(began).smoke:
        return None
    return age


@lru_cache(maxsize=64)
def vesuvius_flow_plan(slot: int, seed: int) -> tuple[float, float, tuple[tuple[int, float], ...]]:
    """(chance roll, start in the slot, ((path, delay), ...)): a collapse sends flows down one or two paths."""
    rng = random.Random(seed * 23 + slot * 7393 + 2)
    roll, start = rng.random(), rng.uniform(0, VESUVIUS_FLOW_SLOT - VESUVIUS_FLOW_SECONDS - 3)
    paths = rng.sample(range(len(VESUVIUS_FLOW_PATHS)), 2 if rng.random() < 0.5 else 1)
    return roll, start, tuple((path, 0.0 if index == 0 else rng.uniform(0.5, 3.0)) for index, path in enumerate(paths))


def vesuvius_flows(eruption: Eruption | None, elapsed: float, seed: int) -> tuple[tuple[int, float], ...]:
    """(path, seconds since its flow started) for each pyroclastic flow under way."""
    if eruption is None or eruption.age < 0:
        return ()
    slot, into = divmod(elapsed, VESUVIUS_FLOW_SLOT)
    roll, start, paths = vesuvius_flow_plan(int(slot), seed)
    if not start <= into or roll >= VESUVIUS_FLOW_CHANCE * vesuvius_levels(eruption.age - (into - start)).flows:
        return ()
    return tuple((path, into - start - delay) for path, delay in paths if 0 <= into - start - delay < VESUVIUS_FLOW_SECONDS)


@lru_cache(maxsize=1)
def vesuvius_flow_geometry() -> tuple[tuple[np.ndarray, np.ndarray, float], ...]:
    """For each flow path: per pixel, the distance along the path to its nearest point and the distance from it, and the
    path's length."""
    geometry = []
    for path in VESUVIUS_FLOW_PATHS:
        points, lengths, total = [], [], 0.0
        for (x0, y0), (x1, y1) in pairwise(path):
            length = math.hypot(x1 - x0, y1 - y0)
            steps = max(1, math.ceil(length * 4))
            for step in range(steps):
                points.append((x0 + (x1 - x0) * step / steps, y0 + (y1 - y0) * step / steps))
                lengths.append(total + length * step / steps)
            total += length
        points.append(path[-1])
        lengths.append(total)
        xs, ys = (np.array(values, dtype=np.float32) for values in zip(*points))
        distance = np.hypot(FIREWORK_X[..., None] - xs, FIREWORK_Y[..., None] - ys)
        geometry.append((np.array(lengths, dtype=np.float32)[distance.argmin(axis=-1)], distance.min(axis=-1), total))
    return tuple(geometry)


@dataclass(frozen=True)
class VolcanicBolt:
    roll: float
    # Seconds into the slot.
    start: float
    kind: str
    # Where along the cloud or column it starts (0-1); a ground strike's side of the vent.
    anchor: float
    # The jagged channel and a fork leaving it at step `fork`, as offsets from the start.
    steps: tuple[tuple[int, int], ...]
    fork: int
    branch: tuple[tuple[int, int], ...]
    # (start, end) of each stroke, seconds after the bolt starts.
    strokes: tuple[tuple[float, float], ...]


def jagged(rng: random.Random, count: int, across: tuple[int, ...], down: tuple[int, int]) -> tuple[tuple[int, int], ...]:
    x = y = 0
    steps = [(0, 0)]
    for _ in range(count):
        x, y = x + rng.choice(across), y + rng.randint(*down)
        steps.append((x, y))
    return tuple(steps)


@lru_cache(maxsize=256)
def vesuvius_bolt_plan(slot: int, seed: int) -> VolcanicBolt:
    rng = random.Random(seed * 29 + slot * 104729 + 3)
    roll, anchor = rng.random(), rng.random()
    kind = rng.choices([kind for kind, _ in VESUVIUS_BOLT_KINDS], [weight for _, weight in VESUVIUS_BOLT_KINDS])[0]
    if kind == "ground":
        lean = 1 if anchor >= 0.5 else -1
        # Strikes reach out from the cloud to the flanks rather than running down the column.
        steps = jagged(rng, 16, (-lean, 0, 2 * lean, 2 * lean, 3 * lean), (1, 2))
    elif kind == "column":
        steps = jagged(rng, rng.randint(5, 8), (-2, -1, 1, 2), (-2, -1))
    else:
        steps = jagged(rng, rng.randint(6, 10), (-3, -2, 2, 3, 3), (-1, 1))
    fork = rng.randint(1, max(1, len(steps) // 2))
    branch = jagged(rng, rng.randint(2, 4), (-2, -1, 1, 2), (0, 2))
    strokes, at = [], 0.0
    for _ in range(rng.randint(*VESUVIUS_BOLT_STROKES)):
        length = rng.uniform(0.05, 0.08)
        strokes.append((at, at + length))
        at += length + rng.uniform(0.04, 0.12)
    return VolcanicBolt(roll, rng.uniform(0, VESUVIUS_BOLT_SLOT - at), kind, anchor, steps, fork, branch, tuple(strokes))


def vesuvius_bolt(eruption: Eruption | None, elapsed: float, seed: int) -> tuple[VolcanicBolt, float] | None:
    """(plan, seconds since it struck) for the volcanic lightning bolt under way, or None."""
    if eruption is None or eruption.age < VESUVIUS_BOLT_AFTER or eruption.column < 0.3 or eruption.hush > 0:
        return None
    slot, into = divmod(elapsed, VESUVIUS_BOLT_SLOT)
    bolt = vesuvius_bolt_plan(int(slot), seed)
    if bolt.roll >= VESUVIUS_BOLT_CHANCE * eruption.column or not bolt.start <= into < bolt.start + bolt.strokes[-1][1]:
        return None
    return bolt, into - bolt.start


def vesuvius_ground(x: float) -> float:
    """The mountain's skyline row at column `x`, or the hills' top where there is no mountain."""
    column = round(x)
    ridge = mountain_ridge()[column] if 0 <= column < WIDTH else math.inf
    return ridge if math.isfinite(ridge) else 22.0


@lru_cache(maxsize=4096)
def vesuvius_bomb(slot: int, seed: int) -> tuple[float, float, float, float, float]:
    """(chance roll, sideways speed, upward speed, flight seconds, landing depth) of the bomb that may launch in `slot`."""
    rng = random.Random(seed * 31 + slot * 7919 + 5)
    roll, vx, vy, depth = rng.random(), rng.uniform(-VESUVIUS_BOMB_SIDEWAYS, VESUVIUS_BOMB_SIDEWAYS), -rng.uniform(*VESUVIUS_BOMB_RISE), rng.uniform(0.5, 3.0)
    x0, y0 = VESUVIUS_VENT
    flight = 0.1
    while flight < VESUVIUS_BOMB_MAX_FLIGHT:
        if vy + VESUVIUS_GRAVITY * flight > 0 and y0 + vy * flight + VESUVIUS_GRAVITY * flight * flight / 2 >= vesuvius_ground(x0 + vx * flight) + depth:
            break
        flight += 0.02
    return roll, vx, vy, flight, depth


def vesuvius_bombs(light: np.ndarray, eruption: Eruption, elapsed: float, seed: int):
    """Glowing bombs arc out of the vent, trailing sparks, and cool where they land on the flank."""
    x0, y0 = VESUVIUS_VENT
    xs, ys, colors, weights = [], [], [], []
    newest = math.floor(elapsed / VESUVIUS_BOMB_SLOT)
    for slot in range(newest - math.ceil((VESUVIUS_BOMB_MAX_FLIGHT + VESUVIUS_BOMB_EMBER_SECONDS) / VESUVIUS_BOMB_SLOT), newest + 1):
        age = elapsed - slot * VESUVIUS_BOMB_SLOT
        launched = eruption.age - age
        if age < 0 or launched < 0:
            continue
        roll, vx, vy, flight, _ = vesuvius_bomb(slot, seed)
        rate = (1 - smoothstep(*VESUVIUS_WANE, launched)) * (VESUVIUS_BOMB_RATE[0] * math.exp(-launched / VESUVIUS_BOMB_BARRAGE_SECONDS) + VESUVIUS_BOMB_RATE[1])
        if roll >= rate * VESUVIUS_BOMB_SLOT:
            continue
        if age < flight:
            for lag, color, weight in ((0.0, VESUVIUS_BOMB_HOT, 1.0), (0.05, VESUVIUS_BOMB_TRAIL, 0.6), (0.1, VESUVIUS_BOMB_TRAIL, 0.3)):
                t = max(0.0, age - lag)
                xs.append(x0 + vx * t)
                ys.append(y0 + vy * t + VESUVIUS_GRAVITY * t * t / 2)
                colors.append(color)
                weights.append(weight * (1 - 0.4 * age / flight))
        elif age < flight + VESUVIUS_BOMB_EMBER_SECONDS:
            xs.append(x0 + vx * flight)
            ys.append(y0 + vy * flight + VESUVIUS_GRAVITY * flight * flight / 2)
            colors.append(VESUVIUS_BOMB_EMBER)
            weights.append(0.7 * (1 - (age - flight) / VESUVIUS_BOMB_EMBER_SECONDS) ** 1.5)
    if xs:
        splat(light, np.array(xs, dtype=np.float32), np.array(ys, dtype=np.float32), np.array(colors), np.array(weights, dtype=np.float32))


@lru_cache(maxsize=1)
def vesuvius_fire_spots() -> tuple[tuple[int, int], ...]:
    """Spots that catch fire, in the order they light, a few pixels apart: on the mountain's face below the skyline, then
    on the hills and the tree line before it, with room above each for its flames."""
    land = np.asarray(LAND)
    mountain = (INDEX["far"], INDEX["peak"])
    lowland = (INDEX["hill"], INDEX["ridge"])
    groups = (
        sorted((grain(x, y, 71), x, y) for y in range(15, 22) for x in range(64, 105) if land[y, x] in mountain and land[y - 2, x] in mountain),
        sorted((grain(x, y, 73), x, y) for y in range(21, 25) for x in range(44, 112) if land[y, x] in lowland and VESUVIUS_FIRE_GROUND[y - 2, x]),
    )
    spots: list[tuple[int, int]] = []
    for candidates, count in zip(groups, VESUVIUS_FIRE_SPOTS):
        placed = 0
        for _, x, y in candidates:
            if placed < count and all(max(abs(x - sx), abs(y - sy)) >= 4 for sx, sy in spots):
                spots.append((x, y))
                placed += 1
    return tuple(spots)


@lru_cache(maxsize=3)
def vesuvius_settling(surface: str) -> tuple[np.ndarray, ...]:
    """(rows, columns, threshold, opacity, tone) of the pixels Vesuvius's ash settles on, on the "land", the wrecked hut's
    land ("wreck") or the tree's "foliage": exposed tops, the row beneath them, and (on the land) a dusting over open
    ground, the pond and the mountain."""
    names = {value: name for name, value in INDEX.items()}
    foliage = surface == "foliage"
    mask = np.asarray({"land": LAND, "wreck": LAND_WRECK, "foliage": TREE_FOLIAGE}[surface])

    def rank(value: int) -> int:
        if value == 0:
            return 0
        return 1 if foliage else VESUVIUS_LAYER_RANKS.get(names[value], VESUVIUS_LAYER_DEFAULT_RANK)

    kinds: dict[tuple[int, int], str] = {}
    for y in range(HEIGHT):
        for x in range(WIDTH):
            value = int(mask[y, x])
            if value == 0 or names[value] in VESUVIUS_BARE or rank(int(mask[y - 1, x]) if y > 0 else 0) >= rank(value):
                continue
            kinds[x, y] = "top"
            if y + 1 < HEIGHT and mask[y + 1, x] == value:
                kinds.setdefault((x, y + 1), "under")
    if not foliage:
        dust = [INDEX[name] for name in VESUVIUS_DUST]
        for y, x in zip(*np.nonzero(np.isin(mask, dust))):
            kinds.setdefault((int(x), int(y)), "dust")
    cells = sorted(kinds.items())
    settle = [VESUVIUS_SETTLE[kind] for _, kind in cells]
    return (
        np.array([y for (_, y), _ in cells]),
        np.array([x for (x, _), _ in cells]),
        # Smooth noise with a little grain: ash gathers in patches that spread, with ragged edges, rather than as specks.
        np.array([first + spread * (0.75 * VESUVIUS_NOISE[0][y * 2 % CAMPFIRE_NOISE_SIZE, x % CAMPFIRE_NOISE_SIZE] + 0.25 * grain(x, y, 83) / 97) for ((x, y), _), (first, spread, _) in zip(cells, settle)], dtype=np.float32),
        np.array([opacity for _, _, opacity in settle], dtype=np.float32),
        np.array([0.85 + 0.25 * grain(x, y, 89) / 97 for (x, y), _ in cells], dtype=np.float32),
    )


@lru_cache(maxsize=96)
def vesuvius_blanket_overlay(level: int, brightness: int, surface: str) -> Image.Image | None:
    """The settled ash as an RGBA layer, for a blanket level in 32nds and a brightness in 16ths."""
    rows, columns, thresholds, opacities, tones = vesuvius_settling(surface)
    alpha = opacities * np.clip((level / 32 - thresholds) / 0.06, 0, 1)
    if not alpha.any():
        return None
    pixels = np.zeros((HEIGHT, WIDTH, 4), dtype=np.uint8)
    pixels[rows, columns, :3] = np.clip(np.array(VESUVIUS_SETTLED, dtype=np.float32) * (brightness / 16) * tones[:, None], 0, 255).astype(np.uint8)
    pixels[rows, columns, 3] = np.round(alpha * 255).astype(np.uint8)
    return Image.fromarray(pixels, "RGBA")


def vesuvius_blanket(palette: Palette, level: float, surface: str) -> Image.Image | None:
    """The ash that has settled so far (`level`, 0-1), grain by grain, in steps so the layers stay cached; dim at night."""
    if level <= 0:
        return None
    illumination = min(1.0, max(palette.leaf_light) / max(DAY.leaf_light))
    return vesuvius_blanket_overlay(round(level * 32), round((0.3 + 0.7 * illumination) * 16), surface)


def vesuvius_fountain(light: np.ndarray, glow: float, elapsed: float):
    """Glowing spatter leaping a few rows above the crater and falling back, each blob on its own beat."""
    count, (slow, fast) = VESUVIUS_FOUNTAIN
    vx, vy = VESUVIUS_VENT
    xs, ys, weights = [], [], []
    for index in range(count):
        speed = slow + (fast - slow) * grain(index, 61) / 97
        flight = 2 * speed / VESUVIUS_GRAVITY / 2.2
        t = (elapsed + grain(index, 67) / 97 * flight) % flight
        # A stronger pull than the bombs' keeps the spatter low and quick.
        xs.append(vx + (grain(index, 59) / 97 - 0.5) * 4 * t)
        ys.append(vy - speed * t + VESUVIUS_GRAVITY * 2.2 * t * t / 2)
        weights.append(glow * (1 - 0.5 * t / flight))
    splat(light, np.array(xs, dtype=np.float32), np.array(ys, dtype=np.float32), np.repeat(VESUVIUS_BOMB_HOT[None, :], count, axis=0), np.array(weights, dtype=np.float32))


def vesuvius_plume(eruption: Eruption, wind: float, elapsed: float, burst: float | None) -> tuple[np.ndarray, np.ndarray, float, float, float] | None:
    """(density, how ashy rather than steamy, the column's top row, its top column, the ash cloud's (left, right) ends) of
    the morning smoke or the eruption column with its umbrella and the ash deck, or None when there is none. The arrays
    cover the top VESUVIUS_PLUME_ROWS rows. Jupiter's hush thins it all away."""
    if eruption.hush >= 1:
        return None
    vx, vy = VESUVIUS_VENT
    X, Y = FIREWORK_X[:VESUVIUS_PLUME_ROWS], FIREWORK_Y[:VESUVIUS_PLUME_ROWS]
    height_above = np.clip(vy - Y, 0, None)
    billow = 0.6 * sample_noise(VESUVIUS_NOISE[0], X * 0.8 + 7, Y + elapsed * VESUVIUS_BILLOW_SPEED) + 0.4 * sample_noise(VESUVIUS_NOISE[1], X + 3, Y + elapsed * VESUVIUS_BILLOW_SPEED * 1.3)
    wind = min(30.0, wind)
    if eruption.age < 0:
        boost = 0.0 if burst is None else smoothstep(0, 2, burst) * (1 - smoothstep(VESUVIUS_BURST_SECONDS * 0.3, VESUVIUS_BURST_SECONDS, burst))
        if eruption.smoke <= 0 and boost <= 0:
            return None
        height = 4 + 7 * eruption.smoke + 4 * boost
        bend = 0.04 + wind * 0.012
        center = vx + bend * height_above**1.4
        half = (0.6 + 0.4 * boost + (0.18 + 0.1 * boost) * height_above) * (0.7 + 0.6 * billow)
        # The smoke thins out as it rises instead of ending in a hard top.
        density = np.clip(half + 0.5 - np.abs(X - center), 0, 1) * np.clip(1 - height_above / height, 0, 1) ** 0.8 * (Y <= vy + 0.5)
        density *= min(1.0, 0.35 + 0.45 * eruption.smoke + 0.25 * boost)
        ashy = 0.6 * smoothstep(*VESUVIUS_SMOKE_DARKENS, eruption.age) + 0.4 * boost
        return density.astype(np.float32), np.full_like(density, ashy, dtype=np.float32), vy - height, vx + bend * height**1.4, (vx, vx)
    column = eruption.column
    if column <= 0:
        return None
    rise = 1 - math.exp(-eruption.age / VESUVIUS_RISE_SECONDS)
    top = vy - (vy - VESUVIUS_TOP) * rise * column**0.6
    bend = wind * 0.004
    center = vx + bend * height_above**1.4
    half = (1.3 + 0.7 * column + 0.25 * height_above) * (0.75 + 0.5 * billow)
    # The jet's head swells into a cauliflower cap as it shoots up.
    half = half + 2.2 * np.exp(-((Y - top - 1.5) ** 2) / 3) * (1 - smoothstep(2, 10, eruption.age))
    shaft = np.clip(half + 0.5 - np.abs(X - center), 0, 1) * np.clip(Y - top + 0.5 + (billow - 0.5) * 1.5, 0, 1) * (Y <= vy + 0.5)
    # The umbrella: a rounded upwind end and a long tail that the high winds stretch downwind and thin out.
    spread = (1 - math.exp(-max(0.0, eruption.age - 1.5) / VESUVIUS_SPREAD_SECONDS)) * column**0.5
    ux = vx + bend * (vy - top) ** 1.4
    left = ux - 3 - 13 * spread
    right = ux + 3 + 16 * spread + VESUVIUS_DRIFT * smoothstep(0, VESUVIUS_DRIFT_SECONDS, eruption.age) * column
    middle = top + 1.3 + 0.8 * spread
    thickness = 1.0 + 1.6 * spread
    across = np.where(X < ux, (ux - X) / (ux - left), (X - ux) / (right - ux))
    taper = np.sqrt(np.clip(1 - np.where(X < ux, across**2, across**3), 0, 1))
    roll = X * 0.7 - elapsed * VESUVIUS_ROLL
    bottom = middle + thickness * taper * (0.7 + 0.7 * sample_noise(VESUVIUS_NOISE[0], roll, Y * 0.8 + 11))
    ceiling = middle - thickness * taper * (0.6 + 0.5 * sample_noise(VESUVIUS_NOISE[1], roll + 5, Y * 0.5 + 3))
    canopy = np.clip(bottom - Y + 0.5, 0, 1) * np.clip(Y - ceiling + 0.5, 0, 1) * (taper > 0) * (1 - 0.45 * np.clip(across, 0, 1) * (X > ux))
    density = np.maximum(shaft, canopy) * min(1.0, 0.97 * column * 1.5)
    if eruption.deck > 0:
        # The umbrella spreads into a deck that takes over the sky, its lumpy base sagging over the column and sinking
        # as the afternoon wears on; it rolls slowly downwind.
        upwind, downwind = (12 + reach * eruption.deck for reach in VESUVIUS_DECK_REACH)
        drift = X * 0.5 - elapsed * VESUVIUS_ROLL
        lumps = sample_noise(VESUVIUS_NOISE[0], drift, Y * 0.6 + 29)
        swells = sample_noise(VESUVIUS_NOISE[2], X * 0.6 - elapsed * VESUVIUS_ROLL * 0.7, 17)
        edge = np.clip((np.where(X < ux, upwind, downwind) * (0.85 + 0.3 * lumps) - np.abs(X - ux)) / 4, 0, 1)
        low, high = VESUVIUS_DECK_BASE
        # Broad swells and smaller lumps hang from its base, so it rolls like a storm front instead of a flat ceiling.
        base = low + (high - low) * eruption.deck + 1.6 * np.exp(-np.abs(X - ux) / 18) + 4.0 * (swells - 0.5) + 1.8 * (lumps - 0.5)
        sheet = np.clip(base - Y + 0.5, 0, 1) * edge * (0.8 + 0.2 * sample_noise(VESUVIUS_NOISE[1], drift + 9, Y * 0.9)) * min(1.0, eruption.deck * 1.6)
        density = np.maximum(density, sheet)
        left, right = max(0.0, min(left, ux - upwind)), min(float(WIDTH), max(right, ux + downwind))
    return (density * (1 - eruption.hush)).astype(np.float32), np.ones_like(density, dtype=np.float32), top, ux, (left, right)


def draw_vesuvius_plume(image: Image.Image, palette: Palette, environment: "OutsideEnvironment", eruption: Eruption, plume, elapsed: float) -> Image.Image:
    """The ash in the sky, behind the land: lit from above by day, and from below by the vent after dark."""
    density, ashy, _, _, _ = plume
    vx, vy = VESUVIUS_VENT
    illumination = min(1.0, max(palette.leaf_light) / max(DAY.leaf_light))
    rows = VESUVIUS_PLUME_ROWS
    X, Y = FIREWORK_X[:rows], FIREWORK_Y[:rows]
    texture = sample_noise(VESUVIUS_NOISE[1], X * 1.1 + 13, Y * 1.1 + elapsed * VESUVIUS_BILLOW_SPEED * 1.2)
    above = np.vstack([np.zeros((1, WIDTH), dtype=np.float32), density[:-1]])
    below = np.vstack([density[1:], np.zeros((1, WIDTH), dtype=np.float32)])
    # Big billows shade the ash broadly, so a sky full of it still has rolling forms.
    billows = sample_noise(VESUVIUS_NOISE[2], X * 0.9 - elapsed * VESUVIUS_ROLL * 0.8 + 21, Y * 1.2 + 5)
    tone = np.clip(0.45 + 0.6 * (texture - 0.5) + 0.7 * (billows - 0.5) + 0.55 * np.clip(density - above, 0, 1) - 0.35 * np.clip(density - below, 0, 1), 0, 1)[..., None]
    shade, lit, steam = (np.array(color, dtype=np.float32) for color in (VESUVIUS_ASH_SHADE, VESUVIUS_ASH_LIT, VESUVIUS_STEAM))
    colors = shade + (lit - shade) * tone
    colors = colors + (steam * (0.8 + 0.2 * tone) - colors) * (1 - ashy[..., None])
    colors = colors * (0.22 + 0.78 * illumination)
    glow = eruption.column if eruption.age >= 0 else 0.25 * smoothstep(-3600, 0, eruption.age)
    if glow > 0:
        night = holiday_darkness(environment)
        heat = glow * (0.9 * np.exp(-np.hypot(X - vx, (Y - vy) * 0.8) / 2.0) + 0.55 * night * np.exp(-np.clip(vy - Y, 0, None) / 4.5))
        # After dark the vent and the fires below light the ash deck's belly, reddening the whole sky over the volcano.
        heat = heat + max(glow, eruption.fires) * night * 0.45 * np.exp(-np.abs(X - vx) / VESUVIUS_DECK_GLOW_REACH) * np.clip((Y - 1) / 9, 0, 1)
        colors = colors + (np.array(VESUVIUS_HEAT, dtype=np.float32) - colors) * np.clip(heat, 0, 1)[..., None]
    pixels = np.array(image)
    region = pixels[:rows].astype(np.float32)
    pixels[:rows] = np.round(np.clip(region + (colors - region) * density[..., None], 0, 255)).astype(np.uint8)
    return Image.fromarray(pixels, "RGB")


def draw_vesuvius_mountain(image: Image.Image, palette: Palette, environment: "OutsideEnvironment", eruption: Eruption, plume, elapsed: float, seed: int) -> Image.Image:
    """In front of the mountain but behind the hills: pyroclastic flows, flank fires, the glowing vent, bombs, volcanic
    lightning inside the ash and the noon shock ring."""
    night = holiday_darkness(environment)
    illumination = min(1.0, max(palette.leaf_light) / max(DAY.leaf_light))
    light = np.zeros((HEIGHT, WIDTH, 3), dtype=np.float32)
    flows = vesuvius_flows(eruption, elapsed, seed)
    if flows:
        pixels = np.asarray(image, dtype=np.float32)
        ash = np.array(VESUVIUS_FLOW_ASH, dtype=np.float32) * (0.25 + 0.75 * illumination)
        for path, age in flows:
            along, away, length = vesuvius_flow_geometry()[path]
            reach = length * min(1.0, (1 - math.exp(-age / VESUVIUS_FLOW_TAU)) * 1.12)
            billow = sample_noise(VESUVIUS_NOISE[0], FIREWORK_X * 0.8 + 17 * path, FIREWORK_Y * 0.8 + age * 0.9)
            head = 1.8 * np.exp(-(((along - reach) / 2.2) ** 2))
            thickness = ((0.6 + 0.09 * along) * (0.7 + 0.05 * age) + head) * (0.65 + 0.7 * billow)
            front = np.clip(reach - along + 1.0, 0, 1)
            fade = 1 - smoothstep(VESUVIUS_FLOW_SECONDS * 0.4, VESUVIUS_FLOW_SECONDS, age)
            cover = np.clip(thickness + 0.5 - away, 0, 1) * front * fade * VESUVIUS_BACKDROP
            tone = (0.75 + 0.5 * (billow - 0.5))[..., None]
            pixels = pixels + (ash * tone - pixels) * cover[..., None]
            # The avalanche glows while it is hot, its base brightest, and most of all after dark.
            hot = 1 - smoothstep(6, VESUVIUS_FLOW_SECONDS * 0.8, age)
            core = 0.75 * np.clip(2.0 - away, 0, 1) + 0.3 * cover
            light += (core * front * hot * (0.35 + 0.65 * night) * VESUVIUS_BACKDROP)[..., None] * VESUVIUS_FLOW_GLOW
        image = Image.fromarray(np.round(np.clip(pixels, 0, 255)).astype(np.uint8), "RGB")
    fire = np.zeros((HEIGHT, WIDTH, 3), dtype=np.float32)
    if eruption.fires > 0:
        strength = eruption.fires * (0.4 + 0.6 * night)
        spots = vesuvius_fire_spots()
        for index, (x, y) in enumerate(spots):
            level = min(1.0, max(0.0, eruption.fires * len(spots) - index)) * strength
            if level <= 0:
                break
            flicker = 0.55 + 0.25 * math.sin(elapsed * (4.1 + index * 0.37) + index * 1.9) + 0.2 * math.sin(elapsed * (9.3 + index * 0.53) + index)
            fire[y - 2 : y + 3, x - 2 : x + 3] += VESUVIUS_FIRE_HALO[..., None] * VESUVIUS_FIRE * flicker * level
            fire[y - 1, x] += VESUVIUS_FLAME_TIP * max(0.0, flicker - 0.55) * 2 * level
            # Leaping flames: now and then a tongue reaches a second row up.
            fire[y - 2, x] += VESUVIUS_FLAME_TIP * max(0.0, flicker - 0.85) * 3 * level
    vx, vy = VESUVIUS_VENT
    glow = eruption.column if eruption.age >= 0 else 0.25 * smoothstep(-3600, 0, eruption.age)
    if glow > 0:
        pulse = 0.8 + 0.12 * math.sin(elapsed * 5.3) + 0.08 * math.sin(elapsed * 11.7 + 0.7)
        light += (np.exp(-((FIREWORK_X - vx) ** 2 + ((FIREWORK_Y - vy - 0.5) * 1.6) ** 2) / 2.2) * glow * pulse * 1.3)[..., None] * VESUVIUS_VENT_GLOW
    if eruption.age >= 0:
        # Jupiter's hush clears the spatter and bombs out of the sky with the ash.
        spray = np.zeros_like(light)
        vesuvius_fountain(spray, glow, elapsed)
        vesuvius_bombs(spray, eruption, elapsed, seed)
        light += spray * (1 - eruption.hush)
    bolt = vesuvius_bolt(eruption, elapsed, seed)
    if bolt is not None and plume is not None:
        draw_volcanic_bolt(light, *bolt, plume, eruption)
    if 0 <= eruption.age < VESUVIUS_RING_SECONDS:
        radius = VESUVIUS_RING_SPEED * eruption.age**0.8
        ring = np.exp(-((np.hypot(FIREWORK_X - vx, FIREWORK_Y - vy) - radius) ** 2) / 1.2) * 0.6 * (1 - eruption.age / VESUVIUS_RING_SECONDS) ** 1.5
        light += (ring * VESUVIUS_SKY)[..., None] * VESUVIUS_RING
    light = light * VESUVIUS_BACKDROP[..., None] + fire * VESUVIUS_FIRE_GROUND[..., None]
    if not light.any():
        return image
    return composite_light(image, light)


def draw_volcanic_bolt(light: np.ndarray, bolt: VolcanicBolt, age: float, plume, eruption: Eruption):
    """A volcanic lightning bolt as light: a white-hot forked channel with a violet halo that flickers through its strokes,
    lighting the ash around it and the whole cloud with each stroke; a ground strike flares where it hits the mountain."""
    density, _, top, ux, (left, right) = plume
    vy = VESUVIUS_VENT[1]
    rows = VESUVIUS_PLUME_ROWS
    if bolt.kind == "column":
        start = (round(ux), round(vy - 1 - bolt.anchor * 2))
    elif bolt.kind == "ground":
        start = (round(ux + (bolt.anchor - 0.5) * 16), round(top + 3))
    else:
        first, last = max(2.0, min(ux - 8, left + 4)), min(WIDTH - 3.0, max(ux + 24, right - 4))
        start = (round(first + bolt.anchor * (last - first)), round(top + 1.5 + 4 * eruption.deck * bolt.anchor))
    points = [(start[0] + dx, start[1] + dy) for dx, dy in bolt.steps]
    if bolt.kind == "ground":
        # It runs down through the clear air until it meets the mountain (or the hills beyond it).
        end = next((index for index, (x, y) in enumerate(points) if y >= vesuvius_ground(x)), len(points) - 1)
        points = points[: end + 1]
        if points[-1][1] < vesuvius_ground(points[-1][0]):
            return
        channel = trace(points)
    else:
        channel = [(x, y) for x, y in trace(points) if y < rows and density[y, x] > 0.25]
    if not channel:
        return
    fx, fy = points[min(bolt.fork, len(points) - 1)]
    branch = [(x, y) for x, y in trace([(fx + dx, fy + dy) for dx, dy in bolt.branch]) if bolt.kind == "ground" or (y < rows and density[y, x] > 0.25)]
    stroke = 1.0 if any(first <= age < last for first, last in bolt.strokes) else 0.2
    glow, core, fork = (np.array(color, dtype=np.float32) / 255 for color in (LIGHTNING_GLOW, LIGHTNING_CORE, LIGHTNING_BRANCH))
    # Each stroke lights the ash around the channel brightly and the whole cloud faintly.
    ax, ay = channel[len(channel) // 2]
    light[:rows] += (stroke * density * (0.12 + 0.55 * np.exp(-np.hypot(FIREWORK_X[:rows] - ax, FIREWORK_Y[:rows] - ay) / 5)))[..., None] * glow
    on_channel = set(channel)
    for x, y in {(x + dx, y + dy) for x, y in channel for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1))} - on_channel:
        if 0 <= x < WIDTH and 0 <= y < HEIGHT:
            light[y, x] += glow * 0.5 * stroke
    for x, y in branch:
        light[y, x] += fork * 0.8 * stroke
    for x, y in channel:
        light[y, x] += core * stroke
    if bolt.kind == "ground" and stroke == 1.0:
        sx, sy = channel[-1]
        light += (np.exp(-((FIREWORK_X - sx) ** 2 + (FIREWORK_Y - sy) ** 2) / 3) * 0.8)[..., None] * fork


def draw_vesuvius_ashfall(image: Image.Image, palette: Palette, eruption: Eruption, wind: float, elapsed: float):
    """Pumice and ash rain down downwind of the column, white at first and gray once the column starts to collapse."""
    count = round(len(VESUVIUS_ASHFALL) * eruption.ash * (1 - eruption.hush))
    if count == 0:
        return
    d = ImageDraw.Draw(image)
    illumination = min(1.0, max(palette.leaf_light) / max(DAY.leaf_light))
    color = mix(*VESUVIUS_PUMICE, smoothstep(*VESUVIUS_GRAY_PUMICE, eruption.age))
    color = tuple(round(value * (0.3 + 0.7 * illumination)) for value in color)
    left = VESUVIUS_ASHFALL_LEFT - VESUVIUS_DECK_REACH[0] * 0.7 * eruption.deck
    span = WIDTH + 6 - left
    for x0, y0, pace, phase in VESUVIUS_ASHFALL[:count]:
        y = int((y0 + elapsed * 2.2 * pace) % 36) - 2
        x = left + (x0 + elapsed * (1.2 + min(wind, 30) * 0.04) + math.sin(elapsed * 0.9 + phase) * 1.0) % span
        if 0 <= y < HEIGHT and 0 <= x < WIDTH:
            # Flakes fade in at the fall's upwind edge, so wrapping around never pops one into view.
            d.point((int(x), y), fill=mix(image.getpixel((int(x), y)), color, 0.7 * smoothstep(left, left + 10, x)))


def vesuvius_shake(eruption: Eruption | None, burst: float | None) -> float:
    """How far (pixels) the ground shakes: through the rumble, the blast and the start of each morning burst."""
    if eruption is None:
        return 0.0
    if -VESUVIUS_RUMBLE_SECONDS <= eruption.age < 0:
        return VESUVIUS_SHAKE["rumble"] * smoothstep(-VESUVIUS_RUMBLE_SECONDS, -3, eruption.age)
    if 0 <= eruption.age < VESUVIUS_BLAST_SHAKE_SECONDS:
        return VESUVIUS_SHAKE["blast"] * (1 - eruption.age / VESUVIUS_BLAST_SHAKE_SECONDS) ** 1.5
    if burst is not None and burst < VESUVIUS_BURST_SHAKE_SECONDS:
        return VESUVIUS_SHAKE["burst"]
    return 0.0


def vesuvius_finish(image: Image.Image, eruption: Eruption, burst: float | None, elapsed: float, ruin: "HutRuin | None" = None) -> Image.Image:
    """The noon flash over the whole scene, then the shaking ground, which moves everything but the corner labels."""
    if 0 <= eruption.age < VESUVIUS_FLASH_SECONDS:
        vx, vy = VESUVIUS_VENT
        peak = math.exp(-eruption.age / 0.35)
        image = composite_light(image, (peak * (0.9 * np.exp(-np.hypot(FIREWORK_X - vx, FIREWORK_Y - vy) / 10) + 0.25))[..., None] * VESUVIUS_FLASH)
    amplitude = max(vesuvius_shake(eruption, burst), ruin_shake(ruin))
    if amplitude <= 0:
        return image
    dx = round(amplitude * math.sin(elapsed * 41.0) * (0.6 + 0.4 * math.sin(elapsed * 13.7)))
    dy = round(amplitude * 0.6 * math.sin(elapsed * 33.0 + 1.3))
    if dx == 0 and dy == 0:
        return image
    pixels = np.asarray(image)
    padded = np.pad(pixels, ((abs(dy), abs(dy)), (abs(dx), abs(dx)), (0, 0)), mode="edge")
    return Image.fromarray(np.ascontiguousarray(padded[abs(dy) - dy : abs(dy) - dy + HEIGHT, abs(dx) - dx : abs(dx) - dx + WIDTH]), "RGB")


def ash_burst_allowed(environment: "OutsideEnvironment") -> bool:
    eruption = vesuvius_state(environment)
    return eruption is not None and eruption.smoke > 0 and eruption.age < -VESUVIUS_RUMBLE_SECONDS - VESUVIUS_BURST_SECONDS


def pyroclastic_flow_allowed(environment: "OutsideEnvironment") -> bool:
    eruption = vesuvius_state(environment)
    return eruption is not None and eruption.flows > 0


def volcanic_lightning_allowed(environment: "OutsideEnvironment") -> bool:
    eruption = vesuvius_state(environment)
    return eruption is not None and eruption.age >= VESUVIUS_BOLT_AFTER and eruption.column >= 0.3


# Vesuvius day's fictional epilogue: the eruption wrecks the hut, and that afternoon Jupiter, furious at the damage,
# sends a crew of Romans to set it right. Big rocks thrown out at noon come down about 12 s later, the first one smashing
# the hut into a heap of splintered wood that smolders and gathers ash. At JUPITER_HOUR Jupiter takes the whole sky for
# JUPITER_SECONDS: the ash and the eruption's sky effects clear away (Eruption.hush), his scowling face and hands fill a
# storm-dark sky, and he hurls down the thunderbolts in his fist one by one, each leaving a Roman on the meadow. The
# crew carries off the rocks and the wreck, sweeps away the ash and rebuilds the hut, then lines up in front of it until
# bolts from the sky call them home RESTORE_RECALL_BEFORE_MIDNIGHT seconds before midnight, so the scene is whole again
# when the holiday ends. Like the eruption, every step is read from the displayed clock (`hut_ruin`); only small cycles (strides,
# hammer swings, flicker) run on `elapsed`.
#
# Big rocks lobbed at noon: (launch seconds after noon, flight seconds, landing column, landing row, size). They fly
# toward the viewer, so their arc is foreshortened: VESUVIUS_ROCK_GRAVITY is far below the flank bombs' screen gravity,
# which keeps most of a 12 s flight on screen. The first one lands on the hut.
VESUVIUS_ROCK_GRAVITY = 1.2
VESUVIUS_ROCKS = ((0.4, 11.6, 27, 22, 2), (0.9, 11.8, 33, 24, 2), (1.3, 11.9, 21, 25, 2), (1.8, 12.1, 45, 27, 2), (2.2, 12.2, 11, 27, 2), (2.7, 12.0, 90, 28, 2), (3.1, 11.8, 62, 30, 1))
HUT_IMPACT = VESUVIUS_ROCKS[0][0] + VESUVIUS_ROCKS[0][1]
# Burning cinders fall with the rocks and go out where they land: (launch, flight, column, row).
VESUVIUS_CINDERS = tuple((0.2 + grain(i, 1, 91) / 97 * 3.4, 11.0 + grain(i, 2, 91) / 97 * 2.2, 2 + grain(i, 3, 91) / 97 * 70, 25 + grain(i, 4, 91) / 97 * 6) for i in range(14))
# A landed rock cools from white-hot over VESUVIUS_ROCK_COOL seconds; a dull ember lingers for VESUVIUS_ROCK_EMBER.
VESUVIUS_ROCK_COOL, VESUVIUS_ROCK_EMBER = 40.0, 900.0
VESUVIUS_ROCK_DARK = (58, 48, 44)
VESUVIUS_ROCK_HOT = np.array((1.0, 0.55, 0.16), dtype=np.float32)
VESUVIUS_ROCK_CORE = np.array((1.0, 0.92, 0.66), dtype=np.float32)
# The pixels of a landed rock around its landing point, by size.
VESUVIUS_ROCK_SHAPES = {1: ((0, 0), (1, 0)), 2: ((0, -1), (1, -1), (-1, 0), (0, 0), (1, 0))}
# The smash throws boards and shingles out of the hut under screen gravity (px/s²) and raises a dust cloud; embers
# smolder in the heap for a while after.
HUT_SPLINTER_GRAVITY = 16.0
HUT_SPLINTER_SECONDS = 2.5
HUT_DUST = ((0, -2, 0.0), (-5, 0, 0.1), (5, 0, 0.15), (-2, -5, 0.25), (3, -4, 0.3), (0, 2, 0.4))
HUT_DUST_SECONDS = 9.0
HUT_DUST_COLOR = (150, 138, 124)
HUT_EMBERS, HUT_EMBER_SECONDS = 9, 1500.0
HUT_FIRE = np.array((1.0, 0.42, 0.1), dtype=np.float32)
# The heap's outline: rows of rubble above the ground at its middle, spread over HUT_HEAP_SPAN columns either side.
HUT_HEAP_HEIGHT, HUT_HEAP_SPAN = 3.6, 10.5
HUT_HEAP_BOARDS = 18

# Jupiter's visit, in seconds after he arrives: (rise, fade) of the hush that clears the ash from the sky (and of the
# storm-dark sky he brings), of his face and of his eyes. His hands reach down into place over the first
# JUPITER_REACH pair and draw back over the second.
JUPITER_SECONDS = 30.0
JUPITER_HOUR = 15
JUPITER_HUSH = ((0.0, 2.0), (JUPITER_SECONDS - 3.0, JUPITER_SECONDS))
JUPITER_FACE = ((1.5, 4.0), (JUPITER_SECONDS - 5.0, JUPITER_SECONDS - 1.5))
JUPITER_EYES = ((3.5, 4.5), (JUPITER_SECONDS - 3.5, JUPITER_SECONDS - 1.0))
JUPITER_REACH = ((3.5, 5.5), (JUPITER_SECONDS - 7.0, JUPITER_SECONDS - 4.0))
# The storm-dark sky behind him, between its dark and light cloud tones, and how much of the sky it covers.
JUPITER_STORM = ((12, 9, 30), (50, 40, 84))
JUPITER_VEIL = 0.92
# His face (left half; the right mirrors it), by row from the top of his hair. W w v cloud-white hair and beard, light
# to shadow; L l the gold laurel; S K s skin, mid, light and shade; B his scowling brows; d the shadowed sockets; E his
# glowing eyes; n nostrils; M his snarling mouth and T its clenched teeth.
JUPITER_FACE_HALF = (
    "..........vwwWWWwwWWWWW",
    "........vwWWWWWWWWWwWWW",
    ".......vwWWwWWWlWWWlWWl",
    "......vwWWWwlLlLlLlLlLl",
    ".....vwWWWwvsSSSSSSSSSS",
    ".....vWWWwvsSsSSSSSSSsS",
    "....vwWWwvsBBSSSSSSSSsS",
    "....vwWWwvsdBBBBSSSSsSS",
    "....vWWwvssddddBBBBsSSS",
    "....vWWwvsSdEEEEdBBsSSS",
    "....vWWwvsSSddddssSSSKS",
    "....vWwWvsSSSSSSSSSSsKS",
    "....vWWwvssSSSSSSSSsnSS",
    "...vwWWwvsSSSWWWWWWWWWW",
    "...vwWWwWvWWWWwWWWWMMMM",
    "...vwWWwWWWWWWWWWMTTTTT",
    "...vwWWWwWWWWWWWMWWWWWW",
    "....vwWWWwWWWWWWWWwWWWW",
    "....vwWWWWwWWWWWWWWWwWW",
    ".....vwWWWWwWWWWwWWWWWW",
    "......vwWWWWWwWWWWWWwWW",
    ".......vwwWWWWWwWWWWWWW",
    ".........vvwWWWWWwWWWWW",
    "...........vvwwWWWWwWWW",
)
JUPITER_FACE_ROWS = tuple(row + row[::-1] for row in JUPITER_FACE_HALF)
# His right hand (on the viewer's right) reaches down out of a cloud-white sleeve with a gold cuff: open, all five
# fingers splayed as if reaching out of the screen, until it catches a thunderbolt, and closed around it
# (JUPITER_FIST) while he winds up and hurls it. His left arm reaches in from the edge below the clock label, its fist
# (JUPITER_HOLDER) grasping a thunderbolt for every Roman still to come. F marks the fingertips, f the rest of a
# foreshortened tip.
JUPITER_HAND = (
    "...vwWWWwv...",
    "...vWWWWWv...",
    "...lLLLLLl...",
    "....sSSSs....",
    "...sSSKSSs...",
    "..sSSKKKSSs..",
    ".sSSSSKSSSSs.",
    "sSsSSSSSSSsSs",
    "SS.sS.S.Ss.SS",
    "Ff.SS.S.SS.fF",
    "...S..S..S...",
    "..fF..S..Ff..",
    "......F......",
)
JUPITER_FIST = (
    "...vwWWWwv...",
    "...vWWWWWv...",
    "...lLLLLLl...",
    "....sSSSs....",
    "...sSKSSSs...",
    "...sSSSSSs...",
    "...sSsSsSs...",
    "....sSSSs....",
)
JUPITER_HOLDER = (
    "vwWWWwv......",
    "wWWWWWWlsSSs.",
    "wWWwWWWlSKSSs",
    "wWWWWWWlsSSSs",
    "vwWWWwv..sss.",
)
JUPITER_COLORS = {
    "W": (226, 228, 242),
    "w": (164, 168, 196),
    "v": (92, 94, 128),
    "L": (232, 200, 92),
    "l": (110, 128, 54),
    "S": (212, 178, 148),
    "K": (240, 220, 196),
    "s": (146, 108, 88),
    "B": (58, 58, 82),
    "d": (66, 42, 48),
    "E": (255, 250, 214),
    "n": (96, 60, 50),
    "M": (36, 16, 22),
    "T": (236, 232, 220),
    "F": (255, 240, 214),
    "f": (246, 218, 184),
}
JUPITER_EYE_GLOW = np.array((1.0, 0.78, 0.3), dtype=np.float32)
# The face's left column and top row, and where the right hand (open or closed) and the holding left arm sit once they
# have reached in (left column, top row). The right hand drops into place by
# JUPITER_HAND_DROP rows and the left arm slides in by as many columns, so neither crosses the corner labels.
JUPITER_FACE_AT = (26, 0)
JUPITER_THROWER_AT = (72, 0)
JUPITER_HOLDER_AT = (0, 12)
JUPITER_HAND_DROP = 5
# Where each hand grips its thunderbolts, and where a thrown bolt leaves the right hand.
JUPITER_HOLDER_GRIP = (10, 14)
JUPITER_THROWER_GRIP = (78, 6)
JUPITER_RELEASE = (78, 9)

# The crew, in the order Jupiter's bolts set them down: (role, the color of the sash over his white toga).
ROMAN_CREW = (("centurion", (176, 30, 36)), ("hauler", (126, 48, 136)), ("builder", (60, 92, 166)), ("hauler", (176, 134, 40)), ("sweeper", (36, 132, 110)))
# Seconds after Jupiter arrives that each thrown thunderbolt strikes.
JUPITER_BOLT_TIMES = (8.0, 11.0, 14.0, 17.0, 20.0)
# Each throw, in seconds before its strike: the left hand tosses a bolt up over his head (JUPITER_TOSS: leaves, caught),
# the right hand catches it and winds up (JUPITER_WINDUP: raised by JUPITER_WINDUP_RISE rows from the catch to the
# first time), then thrusts down JUPITER_THRUST rows as it lets go JUPITER_THROW_FLIGHT before the strike, and settles
# back over JUPITER_SETTLE seconds after it. The tossed bolt peaks JUPITER_TOSS_HEIGHT rows above a straight line.
JUPITER_TOSS = (2.0, 1.2)
JUPITER_TOSS_HEIGHT = 10.0
JUPITER_WINDUP = 0.6
JUPITER_WINDUP_RISE, JUPITER_THRUST = 2, 3
JUPITER_THROW_FLIGHT = 0.2
JUPITER_SETTLE = 0.8
# A thunderbolt: a zigzag JUPITER_BOLT_LENGTH pixels either side of its middle, the held ones fanned JUPITER_BUNDLE_FAN
# radians apart in his left fist.
JUPITER_BOLT_LENGTH = 6
JUPITER_BUNDLE_FAN = 0.45
JUPITER_BOLT_CORE = np.array((1.0, 0.98, 0.84), dtype=np.float32)
JUPITER_BOLT_GOLD = np.array((1.0, 0.74, 0.22), dtype=np.float32)
# A thrown bolt bursts into this many strands where it lands. Each stroke (start, end, seconds after it strikes) cracks
# along fresh channels; they glow for JUPITER_BOLT_AFTERGLOW after the last, and sparks crackle about the bolt in his
# fist for JUPITER_BOLT_CHARGE before it strikes.
JUPITER_STRANDS = 4
JUPITER_BOLT_STROKES = ((0.0, 0.07), (0.11, 0.17), (0.22, 0.3), (0.36, 0.42), (0.5, 0.6))
JUPITER_BOLT_AFTERGLOW = 0.35
JUPITER_BOLT_CHARGE = 0.6
# The whole frame flashes with each stroke: (first stroke, later strokes, between strokes); the channels light the air
# around them over JUPITER_BOLT_REACH pixels, and the ground jolts by JUPITER_BOLT_SHAKE pixels as each storm lands.
JUPITER_FLASH = np.array((0.75, 0.78, 1.0), dtype=np.float32)
JUPITER_FLASH_LEVELS = (0.72, 0.5, 0.08)
JUPITER_BOLT_REACH = 3.5
# How far (pixels) each strand of a storm strays from the straight line between his hand and its target.
JUPITER_BOLT_WANDER = 6.0
JUPITER_BOLT_SHAKE, JUPITER_BOLT_SHAKE_SECONDS = 2.0, 0.5
# The shockwave races out along the ground from each strike: (seconds, reach in columns).
JUPITER_SHOCKWAVE = (0.7, 22.0)
# Facing right, by row from the top: g laurel wreath, H hair, S skin, E eye, W w the white toga and its folds, X its
# sash (its color per Roman), L sandals; the centurion's C crest, M bronze helmet and R cloak. Tools: P plank, D rubble,
# G hammer head, t handle, y broom.
ROMAN_LEGS = {"stand": ("...S.S...", "...L.L..."), "stride": ("..S...S..", "..L...L..")}
ROMAN_WORKER = {
    "stand": ("...gHg...", "...HSES..", "...XWW...", "...WXW...", "...wWXS..", "...WWW...", "...wWw..."),
    "salute": ("......S..", "...gHgS..", "...HSES..", "...XWW...", "...WXW...", "...wWX...", "...WWW...", "...wWw..."),
    "lift": (".........", "...gHg...", "...HSES..", "...XWWW..", "...WXWS..", "...WWW...", "...wWw..."),
    "load": ("...gHg...", "...HSES..", "...XWWDD.", "...WXSDD.", "...wWX...", "...WWW...", "...wWw..."),
    "plank": ("...gHg...", "...HSES..", "PPPPPPPPP", "...WXWS..", "...wWX...", "...WWW...", "...wWw..."),
    "hammer_up": ("......G..", "...gHgGt.", "...HSESt.", "...XWWS..", "...WXW...", "...wWX...", "...WWW...", "...wWw..."),
    "hammer_down": ("...gHg...", "...HSES..", "...XWW...", "...WXSttG", "...wWX..G", "...WWW...", "...wWw..."),
    "sweep_a": ("...gHg...", "...HSES..", "...XWWS..", "...WXWt..", "...wWX.t.", "...WWW..t", "...wWw..t"),
    "sweep_b": ("...gHg...", "...HSES..", "...XWSt..", "...WXWt..", "...wWXt..", "...WWWt..", "...wWwt.."),
}
# The broom's handle on the legs' top row and the first of its two bristle columns on the bottom row.
ROMAN_BROOM = {"sweep_a": (8, 7), "sweep_b": (6, 6)}
ROMAN_CENTURION = {
    "stand": ("...CCC...", "...MMM...", "...MSES..", "..RXWW...", "..RWXW...", "..RwWXS..", "..RWWW...", "...wWw..."),
    "salute": ("......S..", "...CCCS..", "...MMMW..", "...MSES..", "..RXWW...", "..RWXW...", "..RwWX...", "..RWWW...", "...wWw..."),
    "point": ("...CCC...", "...MMM...", "...MSES..", "..RXWWWSS", "..RWXW...", "..RwWX...", "..RWWW...", "...wWw..."),
}
ROMAN_COLORS = {
    "g": (92, 150, 58),
    "H": (64, 42, 28),
    "S": (214, 164, 124),
    "E": (40, 28, 24),
    "W": (238, 236, 226),
    "w": (176, 174, 168),
    "L": (92, 62, 38),
    "C": (220, 36, 36),
    "M": (210, 168, 84),
    "R": (178, 32, 36),
    "P": (200, 152, 92),
    "D": (122, 98, 80),
    "G": (128, 128, 136),
    "t": (156, 112, 70),
    "y": (212, 182, 100),
}
ROMAN_ARRIVAL_GLOW = (255, 244, 214)
ROMAN_FEET_ROW, ROMAN_SWEEPER_FEET_ROW = 27, 30
ROMAN_SPEED = 5.0
ROMAN_STEP_SECONDS = 0.25
# Haulers carry the wreck off to the left, out of frame, and bring new boards back: the spot each loads at, its phase
# in the round trip, and the seconds spent loading and out of frame.
ROMAN_HAULER_SPOTS = (31.0, 24.0)
ROMAN_HAULER_PHASES = (0.0, 0.5)
ROMAN_HAULER_LOAD, ROMAN_HAULER_AWAY = 2.5, 3.0
ROMAN_OFFSCREEN = -6.0
# The builder works his way along the heap (center, reach, seconds per pass), then stands at each piece he fits.
ROMAN_BUILDER_HEAP = (27.5, 6.0, 50.0)
ROMAN_BUILDER_RANGE = (19.0, 36.0)
ROMAN_HAMMER_SECONDS = 0.22
# The sweeper works the front of the meadow between these columns.
ROMAN_SWEEP_RANGE, ROMAN_SWEEP_SPEED, ROMAN_SWEEP_SECONDS = (4.0, 50.0), 1.6, 0.35
ROMAN_CENTURION_X = 46.0
ROMAN_POINT_SLOT, ROMAN_POINT_SECONDS = 7.0, 2.0
# Where each Roman stands for the lineup in front of the finished hut.
ROMAN_LINEUP = (45.0, 38.0, 30.0, 22.0, 15.0)
# The work: the crew starts as Jupiter leaves and works until RESTORE_BUILD ends, then lines up for
# RESTORE_LINEUP_SECONDS before the recall. Progress (0-1) through the work: the landed rocks are carried off one by one
# over RESTORE_ROCKS, the wreck over RESTORE_CLEAR, the hut is rebuilt over RESTORE_BUILD and the ash swept over
# RESTORE_SWEEP.
RESTORE_RECALL_BEFORE_MIDNIGHT = 600.0
RESTORE_LINEUP_SECONDS = 120.0
RESTORE_RECALL_GAP = 2.5
RESTORE_ROCKS = (0.01, 0.3)
RESTORE_CLEAR = (0.03, 0.4)
RESTORE_BUILD = (0.42, 0.97)
RESTORE_SWEEP = (0.0, 0.9)


def ramp(value: float, start: float, end: float) -> float:
    return max(0.0, min(1.0, (value - start) / (end - start)))


@lru_cache(maxsize=1)
def hut_wreck() -> tuple[tuple[int, int, int], ...]:
    """The heap of splintered boards, shingles and the chimney's stump left where the hut stood: (x, y, material index),
    in the order the crew clears it, top first."""
    rng = random.Random(79)
    left, _, right, ground = HUT_WALLS
    center = (left + right) / 2

    def height(x: float) -> float:
        return max(0.0, HUT_HEAP_HEIGHT * (1 - ((x - center) / HUT_HEAP_SPAN) ** 2))

    cells: dict[tuple[int, int], str] = {}
    # A bed of broken boards along the ground.
    for x in range(left - 2, right + 3):
        for y in range(ground - round(height(x) * 0.5), ground + 1):
            cells[x, y] = "trunk" if grain(x, y, 61) < 40 else "hut"
    # Boards and roof pieces thrown across the heap at every angle, some with a pale splintered end.
    for _ in range(HUT_HEAP_BOARDS):
        length = rng.randint(3, 7)
        x = rng.uniform(left - 1, right + 1)
        top = ground - height(x) - rng.uniform(0, 1.2)
        slope = rng.choice((-0.8, -0.45, -0.2, 0.2, 0.45, 0.8))
        material = rng.choices(("hut", "trunk", "shingle"), (5, 3, 2))[0]
        board = [(round(x + step - length / 2), round(top + slope * (step - length / 2))) for step in range(length)]
        for column, row in board:
            if ground - 6 <= row <= ground:
                cells[column, row] = material
        if rng.random() < 0.6 and ground - 6 <= board[-1][1] <= ground:
            cells[board[-1]] = "trim"
    # The corner posts, snapped off, and the chimney's stump.
    for y in range(ground - 4, ground + 1):
        cells[left, y] = "trunk"
    cells[left, ground - 5] = "trim"
    for y in range(ground - 2, ground + 1):
        cells[right, y] = "trunk"
    cells[right + 1, ground - 3] = "trim"
    for x in range(CHIMNEY[0], CHIMNEY[2] + 1):
        for y in range(ground - 2, ground + 1):
            cells[x, y] = "chimney"
    cells[CHIMNEY[0], ground - 3] = "chimney"
    order = sorted(cells, key=lambda cell: (cell[1] + grain(*cell, 67) / 97 * 1.5, cell[0]))
    return tuple((x, y, INDEX[cells[x, y]]) for x, y in order)


def wreck_land() -> Image.Image:
    land = LAND_BARE.copy()
    for x, y, material in hut_wreck():
        land.putpixel((x, y), material)
    return land


def hut_erase_mask() -> np.ndarray:
    """The pixels the wreck replaces: the hut's own, and the snow line along its roof and chimney cap."""
    snow = Image.new("L", (WIDTH, HEIGHT), 0)
    d = ImageDraw.Draw(snow)
    d.line(HUT_SNOW, fill=255)
    d.line((CHIMNEY_CAP[0], CHIMNEY_CAP[1] - 1, CHIMNEY_CAP[2], CHIMNEY_CAP[1] - 1), fill=255)
    return HUT_PIXELS | (np.asarray(snow) > 0)


LAND_BARE = geometry(hut=False)[0]
LAND_WRECK = wreck_land()
# The hut's own pixels: where the land differs without it.
HUT_PIXELS = np.asarray(LAND) != np.asarray(LAND_BARE)
HUT_ERASE = hut_erase_mask()


@lru_cache(maxsize=1)
def hut_build_order() -> tuple[tuple[int, int], ...]:
    """The hut's pixels in the order the crew puts them back: the walls course by course from the ground up (each course
    running the other way from the one below), then the roof from the eaves to the ridge, and the chimney last."""
    chimney = np.asarray(CHIMNEY_MASK) > 0
    eave = HUT_ROOF[0][1]

    def key(cell: tuple[int, int]) -> tuple[int, int, int]:
        x, y = cell
        return (2 if chimney[y, x] else 1 if y <= eave else 0, -y, x if y % 2 else -x)

    ys, xs = np.nonzero(HUT_PIXELS)
    return tuple(sorted(zip(xs.tolist(), ys.tolist()), key=key))


@dataclass(frozen=True)
class HutRuin:
    """Where Vesuvius day's wreck and restoration stand, in seconds since noon, since Jupiter arrived, since the crew
    started work and since the recall began (each negative before it), and the seconds of work before the lineup."""

    age: float
    arrival: float
    work: float
    span: float
    recall: float

    @property
    def progress(self) -> float:
        return max(0.0, min(1.0, self.work / self.span))

    @property
    def hush(self) -> float:
        return trapezoid(self.arrival, *JUPITER_HUSH)

    @property
    def cleared(self) -> int:
        return round(len(hut_wreck()) * ramp(self.progress, *RESTORE_CLEAR))

    @property
    def built(self) -> int:
        return round(len(hut_build_order()) * ramp(self.progress, *RESTORE_BUILD))

    @property
    def swept(self) -> float:
        return ramp(self.progress, *RESTORE_SWEEP)

    @property
    def wrecked(self) -> bool:
        """The hut is down: smashed and not yet fully rebuilt."""
        return self.age >= HUT_IMPACT and self.built < len(hut_build_order())

    def rock_left(self, index: int) -> bool:
        """Whether landed rock `index` still lies where it fell."""
        launch, flight, *_ = VESUVIUS_ROCKS[index]
        first, last = RESTORE_ROCKS
        return self.age >= launch + flight and self.progress < first + (last - first) * index / (len(VESUVIUS_ROCKS) - 1)


def hut_ruin(environment: "OutsideEnvironment") -> HutRuin | None:
    """The wreck and its restoration from noon until midnight on Vesuvius day, or None."""
    moment = environment.moment
    if moment is None or environment.until_midnight is None or VESUVIUS not in holiday_features(environment):
        return None
    now = moment.timestamp()
    noon = datetime(moment.year, moment.month, moment.day, 12, tzinfo=moment.tzinfo).timestamp()
    if now < noon:
        return None
    recall = now + environment.until_midnight - RESTORE_RECALL_BEFORE_MIDNIGHT
    # As absolute times, like noon, so the schedule stays exact on any day.
    arrival = datetime(moment.year, moment.month, moment.day, JUPITER_HOUR, tzinfo=moment.tzinfo).timestamp()
    start = arrival + JUPITER_SECONDS
    return HutRuin(now - noon, now - arrival, now - start, recall - RESTORE_LINEUP_SECONDS - start, now - recall)


@lru_cache(maxsize=8)
def hut_site_land(palette: Palette, snow: bool, snowcap: bool, faces: MountainFaces, lit: float, cleared: int, built: int) -> Image.Image:
    """The land with the hut wrecked: the heap left after the crew has cleared `cleared` pieces of it, and the first
    `built` pixels of the hut they rebuild, its windows dark until it is finished."""
    land, _ = landscape(palette, snow, snowcap, faces, lit)
    table = land_table(palette, faces, lit)
    pixels = np.array(land)
    pixels[HUT_ERASE] = np.asarray(colorize_mask(LAND_BARE, table))[HUT_ERASE]
    colors = np.array(table, dtype=np.uint8).reshape(-1, 3)
    for x, y, material in hut_wreck()[cleared:]:
        pixels[y, x] = (*colors[material], 255)
    if built:
        xs, ys = (np.array(values) for values in zip(*hut_build_order()[:built]))
        pixels[ys, xs] = np.asarray(landscape(palette, snow, snowcap, faces, 0.0)[0])[ys, xs]
    return Image.fromarray(pixels, "RGBA")


@lru_cache(maxsize=8)
def wreck_blanket_overlay(level: int, brightness: int, cleared: int, built: int) -> Image.Image | None:
    """The settled ash on the wrecked hut's land, without the pieces the crew has cleared or the hut they rebuild."""
    overlay = vesuvius_blanket_overlay(level, brightness, "wreck")
    if overlay is None or (cleared == 0 and built == 0):
        return overlay
    pixels = np.array(overlay)
    for x, y, _ in hut_wreck()[:cleared]:
        pixels[y, x, 3] = 0
    for x, y in hut_build_order()[:built]:
        pixels[y, x, 3] = 0
    return Image.fromarray(pixels, "RGBA")


def rock_position(launch: float, flight: float, x: float, y: float, age: float) -> tuple[float, float]:
    """Where a rock lobbed from the vent at `launch` (seconds after noon) to land on (x, y) is at `age`."""
    x0, y0 = VESUVIUS_VENT
    t = age - launch
    vx, vy = (x - x0) / flight, (y - y0 - VESUVIUS_ROCK_GRAVITY * flight * flight / 2) / flight
    return x0 + vx * t, y0 + vy * t + VESUVIUS_ROCK_GRAVITY * t * t / 2


@lru_cache(maxsize=1)
def hut_splinters() -> tuple[tuple[float, float, float, float, str], ...]:
    """(x, y, vx, vy, material) of each piece the smash throws out of the hut."""
    rng = random.Random(24079)
    left, _, right, bottom = HUT_WALLS
    center = (left + right) / 2
    pieces = []
    for _ in range(30):
        x, y = rng.uniform(left - 1, right + 1), rng.uniform(HUT_ROOF[1][1], bottom - 1)
        pieces.append((x, y, (x - center) * rng.uniform(0.5, 1.4) + rng.uniform(-3, 3), -rng.uniform(5, 15), rng.choice(("hut", "hut", "trunk", "shingle", "shingle", "trim"))))
    return tuple(pieces)


@lru_cache(maxsize=1)
def hut_ember_spots() -> tuple[tuple[int, int, int], ...]:
    """(x, y, heap index) of the embers left smoldering among the top pieces of the heap."""
    wreck = hut_wreck()
    tops = [(x, y, index) for index, (x, y, material) in enumerate(wreck) if material != INDEX["chimney"] and LAND_WRECK.getpixel((x, y - 1)) in (0, INDEX["hill"], INDEX["ridge"], INDEX["field"])]
    return tuple(sorted(tops, key=lambda spot: grain(spot[0], spot[1], 97))[:HUT_EMBERS])


def draw_hut_ruin(image: Image.Image, palette: Palette, environment: "OutsideEnvironment", ruin: HutRuin, elapsed: float) -> Image.Image:
    """The rocks and cinders in flight and where they land, the hut's smash (flying pieces and dust) and the heap's
    embers."""
    age = ruin.age
    if age > HUT_IMPACT + HUT_EMBER_SECONDS * 3 and not any(ruin.rock_left(index) for index in range(len(VESUVIUS_ROCKS))):
        return image
    night = holiday_darkness(environment)
    light = np.zeros((HEIGHT, WIDTH, 3), dtype=np.float32)
    d = ImageDraw.Draw(image)
    for index, (launch, flight, x, y, size) in enumerate(VESUVIUS_ROCKS):
        landed = age - launch - flight
        if age < launch:
            continue
        if landed < 0:
            # A white-hot head with a trail of sparks, growing as it comes toward the viewer.
            near = smoothstep(0.55, 1.0, (age - launch) / flight)
            for lag, color, weight in ((0.0, VESUVIUS_ROCK_CORE, 1.0), (0.08, VESUVIUS_ROCK_HOT, 0.7), (0.16, VESUVIUS_ROCK_HOT, 0.45), (0.24, VESUVIUS_ROCK_HOT, 0.25), (0.32, VESUVIUS_ROCK_HOT, 0.12)):
                px, py = rock_position(launch, flight, x, y, max(launch, age - lag))
                splat(light, np.array([px]), np.array([py]), color[None, :], np.array([weight]))
                if size > 1 and lag == 0.0 and near > 0:
                    splat(light, np.array([px + 1, px, px + 1]), np.array([py, py + 1, py + 1]), np.tile(VESUVIUS_ROCK_HOT, (3, 1)), np.full(3, near, dtype=np.float32))
            continue
        if landed < 0.8:
            reach = 4.5 if index == 0 else 2.2
            light += (np.exp(-((FIREWORK_X - x) ** 2 + (FIREWORK_Y - y) ** 2) / (2 * reach**2)) * math.exp(-landed / 0.25) * (1.2 if index == 0 else 0.8))[..., None] * VESUVIUS_ROCK_CORE
        if not ruin.rock_left(index):
            continue
        heat = math.exp(-landed / VESUVIUS_ROCK_COOL)
        ember = 0.35 * math.exp(-landed / VESUVIUS_ROCK_EMBER)
        for dx, dy in VESUVIUS_ROCK_SHAPES[size]:
            px, py = x + dx, y + dy
            if 0 <= px < WIDTH and 0 <= py < HEIGHT:
                d.point((px, py), fill=mix(mix(VESUVIUS_ROCK_DARK, palette.trunk, 0.3), (255, 140, 50), heat))
                glow = heat + ember * (0.6 + 0.4 * math.sin(elapsed * 2.3 + px * 1.7 + index))
                if glow > 0.02:
                    light[py, px] += VESUVIUS_ROCK_HOT * glow * (0.5 + 0.5 * night)
        if heat > 0.02:
            light += (np.exp(-((FIREWORK_X - x) ** 2 + (FIREWORK_Y - y + 0.5) ** 2) / 4.5) * heat * 0.5 * (0.3 + 0.7 * night))[..., None] * VESUVIUS_ROCK_HOT
    for launch, flight, x, y in VESUVIUS_CINDERS:
        if not launch <= age < launch + flight + 0.4:
            continue
        if age < launch + flight:
            for lag, weight in ((0.0, 0.8), (0.1, 0.35)):
                px, py = rock_position(launch, flight, x, y, max(launch, age - lag))
                splat(light, np.array([px]), np.array([py]), VESUVIUS_ROCK_HOT[None, :], np.array([weight]))
        else:
            splat(light, np.array([x]), np.array([y]), VESUVIUS_ROCK_HOT[None, :], np.array([0.8 * (1 - (age - launch - flight) / 0.4)]))
    since = age - HUT_IMPACT
    if 0 <= since < HUT_SPLINTER_SECONDS:
        for x0, y0, vx, vy, material in hut_splinters():
            px, py = x0 + vx * since, y0 + vy * since + HUT_SPLINTER_GRAVITY * since * since / 2
            if 0 <= px < WIDTH and 0 <= py < min(HEIGHT, HUT_WALLS[3] + 3):
                d.point((round(px), round(py)), fill=getattr(palette, material))
    if 0 <= since < HUT_DUST_SECONDS:
        illumination = min(1.0, max(palette.leaf_light) / max(DAY.leaf_light))
        color = np.array(mix(palette.far, HUT_DUST_COLOR, 0.4 + 0.4 * illumination), dtype=np.float32) * (0.4 + 0.6 * illumination)
        pixels = np.asarray(image, dtype=np.float32).copy()
        center = (HUT_WALLS[0] + HUT_WALLS[2]) / 2
        for dx, dy, delay in HUT_DUST:
            t = since - delay
            if t < 0:
                continue
            radius = 1.5 + 4.5 * (1 - math.exp(-t / 1.5))
            cx, cy = center + dx * (1 + t * 0.2) + t * 0.4, 22 + dy - 3 * (1 - math.exp(-t / 2.5))
            cover = np.clip(radius + 0.5 - np.hypot(FIREWORK_X - cx, FIREWORK_Y - cy), 0, 1) * 0.75 * math.exp(-t / 3)
            pixels += (color - pixels) * cover[..., None]
        image = Image.fromarray(np.round(pixels).astype(np.uint8), "RGB")
    if since >= 0:
        smolder = math.exp(-since / HUT_EMBER_SECONDS)
        cleared = ruin.cleared
        for x, y, index in hut_ember_spots():
            if index < cleared:
                continue
            flicker = 0.5 + 0.3 * math.sin(elapsed * (3.1 + index % 5 * 0.7) + index) + 0.2 * math.sin(elapsed * 8.3 + index * 2.1)
            level = smolder * flicker * (0.6 + 0.4 * night)
            if level > 0.02:
                light[y, x] += HUT_FIRE * level
                if y > 0:
                    light[y - 1, x] += HUT_FIRE * level * max(0.0, flicker - 0.7) * 2
    if not light.any():
        return image
    return composite_light(image, light)


def stamp_sprite(colors: np.ndarray, cover: np.ndarray, rows: tuple[str, ...], left: int, top: int):
    """Paint one of Jupiter's sprites into (colors, coverage) arrays over the whole frame."""
    for row, line in enumerate(rows):
        y = top + row
        if 0 <= y < HEIGHT:
            for column, char in enumerate(line):
                x = left + column
                if char != "." and 0 <= x < WIDTH:
                    colors[y, x] = JUPITER_COLORS[char]
                    cover[y, x] = 1.0


@lru_cache(maxsize=1)
def jupiter_face_layer() -> tuple[np.ndarray, np.ndarray]:
    colors = np.zeros((HEIGHT, WIDTH, 3), dtype=np.float32)
    cover = np.zeros((HEIGHT, WIDTH), dtype=np.float32)
    stamp_sprite(colors, cover, JUPITER_FACE_ROWS, *JUPITER_FACE_AT)
    return colors, cover


@lru_cache(maxsize=32)
def skin_mask(rows: tuple[str, ...], left: int, top: int) -> np.ndarray:
    """1 where a hand sprite's skin is: a bolt held in the fist passes behind its fingers."""
    mask = np.zeros((HEIGHT, WIDTH), dtype=np.float32)
    for row, line in enumerate(rows):
        for column, char in enumerate(line):
            if char in "sSK" and 0 <= left + column < WIDTH and 0 <= top + row < HEIGHT:
                mask[top + row, left + column] = 1.0
    return mask


@lru_cache(maxsize=1)
def jupiter_eyes() -> tuple[tuple[int, int], ...]:
    left, top = JUPITER_FACE_AT
    return tuple((left + column, top + row) for row, line in enumerate(JUPITER_FACE_ROWS) for column, char in enumerate(line) if char == "E")


def jupiter_eye_level(arrival: float) -> float:
    """His eyes' glow, flaring with each bolt he throws."""
    flare = sum(math.exp(-(arrival - at) / 0.35) for at in JUPITER_BOLT_TIMES if arrival >= at)
    return trapezoid(arrival, *JUPITER_EYES) * (1 + 0.6 * min(1.0, flare))


def jupiter_throw(arrival: float) -> tuple[int | None, float]:
    """(the throw under way, seconds from its strike), from the toss until the right hand has settled; (None, 0)."""
    for index, at in enumerate(JUPITER_BOLT_TIMES):
        since = arrival - at
        if -JUPITER_TOSS[0] <= since < JUPITER_SETTLE:
            return index, since
    return None, 0.0


def jupiter_thrower(arrival: float) -> tuple[bool, int]:
    """(whether the right hand is closed around a bolt, how many rows it is thrust down; negative while raised)."""
    index, since = jupiter_throw(arrival)
    catch, release = -JUPITER_TOSS[1], -JUPITER_THROW_FLIGHT
    if index is None or since < catch:
        return False, 0
    thrust = release - 0.15
    if since < thrust:
        return True, -round(JUPITER_WINDUP_RISE * smoothstep(catch, catch + JUPITER_WINDUP, since))
    if since < release:
        return True, round(-JUPITER_WINDUP_RISE + (JUPITER_WINDUP_RISE + JUPITER_THRUST) * smoothstep(thrust, release, since))
    return False, round(JUPITER_THRUST * (1 - smoothstep(release, JUPITER_SETTLE, since)))


def tossed_bolt(arrival: float) -> tuple[float, float, float] | None:
    """(x, y, tilt) of the bolt tumbling over his head from his left hand to his right, or None."""
    index, since = jupiter_throw(arrival)
    if index is None or since >= -JUPITER_TOSS[1]:
        return None
    flight = (since + JUPITER_TOSS[0]) / (JUPITER_TOSS[0] - JUPITER_TOSS[1])
    (x0, y0), (x1, y1) = JUPITER_HOLDER_GRIP, JUPITER_THROWER_GRIP
    return x0 + (x1 - x0) * flight, y0 + (y1 - y0) * flight - JUPITER_TOSS_HEIGHT * 4 * flight * (1 - flight), flight * 3 * math.pi


def thunderbolt_light(light: np.ndarray, x: float, y: float, tilt: float, length: int, level: float):
    """A golden zigzag thunderbolt centered on (x, y) and tilted `tilt` radians from upright, as light."""
    t = np.arange(-length, length + 1, dtype=np.float32)
    zig = np.where(np.floor(t / 2) % 2 == 0, 0.8, -0.8)
    xs, ys = x + t * math.sin(tilt) + zig * math.cos(tilt), y + t * math.cos(tilt) - zig * math.sin(tilt)
    splat(light, xs, ys, np.tile(JUPITER_BOLT_CORE, (len(t), 1)), np.full(len(t), level, dtype=np.float32))
    light += (np.exp(-((FIREWORK_X - x) ** 2 + (FIREWORK_Y - y) ** 2) / (2 * (length * 0.5) ** 2)) * 0.07 * level)[..., None] * JUPITER_BOLT_GOLD


def draw_jupiter(image: Image.Image, ruin: HutRuin, elapsed: float) -> Image.Image:
    """Jupiter fills the sky behind the land: a storm-dark sky, his scowling face with its glowing eyes, his left fist
    grasping a thunderbolt for every Roman still to come, and his right hand catching each one he tosses it over his
    head and winding up to hurl it."""
    arrival = ruin.arrival
    if not 0 <= arrival < JUPITER_SECONDS:
        return image
    pixels = np.asarray(image, dtype=np.float32)
    storm = sample_noise(VESUVIUS_NOISE[1], FIREWORK_X * 0.6 + elapsed * 1.2, FIREWORK_Y * 0.9 + elapsed * 0.3) * 0.7 + 0.3 * sample_noise(VESUVIUS_NOISE[2], FIREWORK_X * 0.4 - elapsed * 0.5, FIREWORK_Y * 0.6)
    dark, light = (np.array(color, dtype=np.float32) for color in JUPITER_STORM)
    sky = dark + (light - dark) * np.clip(storm * 1.3 - 0.25, 0, 1)[..., None] * np.clip(1 - FIREWORK_Y / 26, 0.3, 1)[..., None]
    pixels = pixels + (sky - pixels) * (ruin.hush * JUPITER_VEIL)
    face_colors, face_cover = jupiter_face_layer()
    face = trapezoid(arrival, *JUPITER_FACE)
    if face > 0:
        # He breathes: his face swells a touch brighter and darker, and the scowl never settles.
        pulse = 0.92 + 0.08 * math.sin(elapsed * 2.6)
        pixels = pixels + (face_colors * pulse - pixels) * (face_cover * face)[..., None]
    glow = np.zeros((HEIGHT, WIDTH, 3), dtype=np.float32)
    reach = smoothstep(*JUPITER_REACH[0], arrival) * (1 - smoothstep(*JUPITER_REACH[1], arrival))
    if reach > 0:
        drop = round((1 - reach) * JUPITER_HAND_DROP)
        closed, thrust = jupiter_thrower(arrival)
        hand = JUPITER_FIST if closed else JUPITER_HAND
        (right_x, right_y), (left_x, left_y) = JUPITER_THROWER_AT, JUPITER_HOLDER_AT
        right_y, left_x = right_y - drop + thrust, left_x - drop
        colors = np.zeros((HEIGHT, WIDTH, 3), dtype=np.float32)
        cover = np.zeros((HEIGHT, WIDTH), dtype=np.float32)
        stamp_sprite(colors, cover, hand, right_x, right_y)
        stamp_sprite(colors, cover, JUPITER_HOLDER, left_x, left_y)
        alpha = reach * min(1.0, face * 1.5)
        pixels = pixels + (colors - pixels) * (cover * alpha)[..., None]
        flicker = 0.85 + 0.15 * math.sin(elapsed * 23)
        bolts = np.zeros_like(glow)
        held = sum(arrival < at - JUPITER_TOSS[0] for at in JUPITER_BOLT_TIMES)
        grip_x, grip_y = JUPITER_HOLDER_GRIP
        for index in range(held):
            thunderbolt_light(bolts, grip_x - drop, grip_y, (index - (held - 1) / 2) * JUPITER_BUNDLE_FAN, JUPITER_BOLT_LENGTH, alpha * flicker)
        mask = skin_mask(JUPITER_HOLDER, left_x, left_y)
        if closed:
            # The caught bolt points where he means to throw it.
            target_x, target_y = roman_spot(jupiter_throw(arrival)[0])
            grip_x, grip_y = JUPITER_THROWER_GRIP
            aim = math.atan2(target_x - grip_x, target_y - grip_y)
            ahead = JUPITER_BOLT_LENGTH / 2
            thunderbolt_light(bolts, grip_x + ahead * math.sin(aim), grip_y + thrust + ahead * math.cos(aim), aim, JUPITER_BOLT_LENGTH, alpha * flicker)
            mask = np.maximum(mask, skin_mask(hand, right_x, right_y))
        glow += bolts * (1 - mask * 0.85)[..., None]
        tossed = tossed_bolt(arrival)
        if tossed is not None:
            thunderbolt_light(glow, *tossed, JUPITER_BOLT_LENGTH - 1, alpha)
    image = Image.fromarray(np.round(np.clip(pixels, 0, 255)).astype(np.uint8), "RGB")
    eyes = jupiter_eye_level(arrival)
    if eyes > 0:
        flicker = 0.9 + 0.1 * math.sin(elapsed * 9.0)
        for x, y in jupiter_eyes():
            glow += (np.exp(-((FIREWORK_X - x) ** 2 + ((FIREWORK_Y - y) * 1.5) ** 2) / 3.0) * 0.28 * eyes * flicker)[..., None] * JUPITER_EYE_GLOW
            glow[y, x] += np.array((1.0, 0.97, 0.85), dtype=np.float32) * min(1.0, eyes)
    return composite_light(image, glow) if glow.any() else image


@lru_cache(maxsize=256)
def bolt_channel(start: tuple[int, int], end: tuple[int, int], salt: int, wander: float = 2.5) -> tuple[tuple[tuple[int, int], ...], tuple[tuple[int, int], ...]]:
    """A jagged bolt from `start` to `end`, straying up to `wander` pixels off the straight line, and a short fork off it."""
    rng = random.Random(salt * 7919 + 13)
    (x0, y0), (x1, y1) = start, end
    steps = max(3, round(math.hypot(x1 - x0, y1 - y0) / 3))
    points = [start]
    for step in range(1, steps):
        fraction = step / steps
        jitter = wander * math.sin(math.pi * fraction)
        points.append((round(x0 + (x1 - x0) * fraction + rng.uniform(-jitter, jitter)), round(y0 + (y1 - y0) * fraction + rng.uniform(-jitter, jitter) * 0.6)))
    points.append(end)
    channel = trace(points)
    fx, fy = channel[len(channel) // 3]
    side = rng.choice((-1, 1))
    fork = trace([(fx, fy), (fx + side * 2, fy + 2), (fx + side * 3, fy + 4)])
    return tuple(channel), tuple(fork[1:])


def bolt_storm(light: np.ndarray, starts: tuple[tuple[int, int], ...], end: tuple[int, int], salt: int, age: float) -> float:
    """Light a storm of bolts from each of `starts` onto `end`, `age` seconds after it struck: each stroke cracks along
    fresh channels that light the air around them, sparks crackle at the starts before it, and the strike flares where
    they meet. Return how hard the whole frame flashes (0 once it has faded)."""
    strokes = JUPITER_BOLT_STROKES
    glow, core, branch = (np.array(color, dtype=np.float32) / 255 for color in (LIGHTNING_GLOW, LIGHTNING_CORE, LIGHTNING_BRANCH))
    if -JUPITER_BOLT_CHARGE <= age < 0:
        # Sparks jump about the starts (the bolt in his fist), faster and brighter as the strike nears.
        build = 1 + age / JUPITER_BOLT_CHARGE
        beat = math.floor(age * 25)
        for index, (x, y) in enumerate(starts):
            for spark in range(3):
                angle = unit_hash(salt, index, spark, beat) * math.tau
                reach = 1 + 2 * unit_hash(salt, index, spark, beat, 1) * build
                splat(light, np.array([x, x + math.cos(angle) * reach]), np.array([y, y + math.sin(angle) * reach]), np.stack([core, glow]), np.array([0.6 * build, 0.9 * build], dtype=np.float32))
        return 0.0
    if not 0 <= age < strokes[-1][1] + JUPITER_BOLT_AFTERGLOW:
        return 0.0
    struck = next((index for index, (first, last) in enumerate(strokes) if first <= age < last), None)
    if struck is None:
        latest = max(index for index, (first, _) in enumerate(strokes) if first <= age)
        level = 0.3 * (1 - max(0.0, age - strokes[-1][1]) / JUPITER_BOLT_AFTERGLOW) if latest == len(strokes) - 1 else 0.3
    else:
        latest, level = struck, 1.0
    # Several bolts wander wide of one another, so each crackles on its own before they meet.
    wander = JUPITER_BOLT_WANDER if len(starts) > 1 else 2.5
    channels = [bolt_channel(start, end, salt * 31 + latest * 7 + index, wander) for index, start in enumerate(starts)]
    on_channels = {pixel for channel, _ in channels for pixel in channel}
    halo = {(x + dx, y) for x, y in on_channels for dx in (1, -1)} - on_channels
    for x, y in halo:
        if 0 <= x < WIDTH and 0 <= y < HEIGHT:
            light[y, x] += glow * 0.7 * level
    for _, fork in channels:
        for x, y in fork:
            if 0 <= x < WIDTH and 0 <= y < HEIGHT:
                light[y, x] += branch * 0.8 * level
    for x, y in on_channels:
        light[y, x] += core * level
    if struck is None:
        return JUPITER_FLASH_LEVELS[2] * level / 0.3
    # The channels light the air around them, and the strike flares where they meet.
    xs, ys = (np.array(values, dtype=np.float32) for values in zip(*sorted(on_channels)[::3]))
    air = np.exp(-((FIREWORK_X[..., None] - xs) ** 2 + (FIREWORK_Y[..., None] - ys) ** 2) / (2 * JUPITER_BOLT_REACH**2)).sum(axis=-1)
    light += np.clip(air * 0.04, 0, 0.3)[..., None] * glow
    sx, sy = end
    light += (np.exp(-((FIREWORK_X - sx) ** 2 + (FIREWORK_Y - sy) ** 2) / 12) * 1.1)[..., None] * branch
    return JUPITER_FLASH_LEVELS[0 if struck == 0 else 1]


def draw_jupiter_bolts(image: Image.Image, ruin: HutRuin, elapsed: float) -> Image.Image:
    """Jupiter's thunderbolts, in front of everything: each one he hurls streaks down onto a Roman's spot and bursts into
    a storm of strands that floods the frame with light and sends a shockwave along the ground; at the recall, a bolt
    from the sky onto each Roman."""
    light = np.zeros((HEIGHT, WIDTH, 3), dtype=np.float32)
    flash = 0.0
    if 0 <= ruin.arrival < JUPITER_SECONDS:
        release_x, release_y = JUPITER_RELEASE
        for index, at in enumerate(JUPITER_BOLT_TIMES):
            x, feet = roman_spot(index)
            target = (round(x), feet)
            since = ruin.arrival - at
            if -JUPITER_THROW_FLIGHT <= since < 0:
                # The hurled bolt streaks down, white-hot, trailing a long golden tail.
                done = 1 + since / JUPITER_THROW_FLIGHT
                dx, dy = target[0] - release_x, target[1] - release_y
                thunderbolt_light(light, release_x + dx * done, release_y + dy * done, math.atan2(dx, dy), JUPITER_BOLT_LENGTH, 1.0)
                trail = np.linspace(max(0.0, done - 0.6), done, 14)
                splat(light, release_x + dx * trail, release_y + dy * trail, np.tile(JUPITER_BOLT_GOLD, (len(trail), 1)), np.linspace(0.1, 0.9, len(trail), dtype=np.float32))
            flash = max(flash, bolt_storm(light, (JUPITER_RELEASE,) * JUPITER_STRANDS, target, index, since))
            seconds, reach = JUPITER_SHOCKWAVE
            if 0 <= since < seconds:
                done = since / seconds
                radius = reach * (1 - (1 - done) ** 2)
                ring = np.exp(-((np.abs(FIREWORK_X - target[0]) - radius) ** 2) / 2.0) * np.exp(-((FIREWORK_Y - target[1]) ** 2) / 1.5) * (1 - done)
                light += ring[..., None] * JUPITER_BOLT_CORE
    if 0 <= ruin.recall < RESTORE_RECALL_GAP * len(ROMAN_CREW) + 1:
        for index in range(len(ROMAN_CREW)):
            x, feet, *_ = roman_pose(index, replace(ruin, recall=-1.0), elapsed)
            # The recall is quieter: a single bolt, and only half the flash.
            flash = max(flash, 0.5 * bolt_storm(light, ((round(x) + 3, 0),), (round(x), feet - 8), 40 + index, ruin.recall - index * RESTORE_RECALL_GAP))
    if flash > 0:
        light += JUPITER_FLASH * flash
    if not light.any():
        return image
    return composite_light(image, light)


def hauler_trip(spot: float, t: float) -> tuple[float, int, str]:
    """(x, facing, stage) of a hauler `t` seconds into his round trips between the hut and beyond the left edge."""
    walk = (spot - ROMAN_OFFSCREEN) / ROMAN_SPEED
    period = 2 * walk + ROMAN_HAULER_LOAD + ROMAN_HAULER_AWAY
    t %= period
    if t < ROMAN_HAULER_LOAD:
        return spot, -1, "load"
    t -= ROMAN_HAULER_LOAD
    if t < walk:
        return spot - ROMAN_SPEED * t, -1, "out"
    t -= walk
    if t < ROMAN_HAULER_AWAY:
        return ROMAN_OFFSCREEN, -1, "away"
    return ROMAN_OFFSCREEN + ROMAN_SPEED * (t - ROMAN_HAULER_AWAY), 1, "back"


def hauler_period(spot: float) -> float:
    return 2 * (spot - ROMAN_OFFSCREEN) / ROMAN_SPEED + ROMAN_HAULER_LOAD + ROMAN_HAULER_AWAY


def sweeper_x(t: float) -> tuple[float, int]:
    """(x, facing) of the sweeper `t` seconds into his work, sweeping back and forth along the front of the meadow."""
    low, high = ROMAN_SWEEP_RANGE
    span = high - low
    # He starts a little in from the left end, heading right.
    travel = (t * ROMAN_SWEEP_SPEED + 2) % (2 * span)
    return (low + travel, 1) if travel < span else (high - (travel - span), -1)


def builder_heap_x(t: float) -> tuple[float, int]:
    center, reach, seconds = ROMAN_BUILDER_HEAP
    phase = t / seconds * math.tau - 0.62
    return center + reach * math.sin(phase), 1 if math.cos(phase) >= 0 else -1


def roman_work(index: int, ruin: HutRuin, elapsed: float) -> tuple[float, int, str]:
    """(x, facing, pose) of Roman `index` at work, `ruin.work` seconds after starting (never in the lineup)."""
    role = ROMAN_CREW[index][0]
    t = max(0.0, ruin.work)
    progress = ruin.progress
    step = math.floor(elapsed / ROMAN_STEP_SECONDS) % 2
    walking = ("stand", "stride")[step]
    if role == "centurion":
        slot = math.floor(elapsed / ROMAN_POINT_SLOT)
        pointing = unit_hash(slot, index, 61) < 0.6 and elapsed - slot * ROMAN_POINT_SLOT < ROMAN_POINT_SECONDS
        return ROMAN_CENTURION_X, -1, "point" if pointing else "stand"
    if role == "hauler":
        haul = [i for i, crew in enumerate(ROMAN_CREW) if crew[0] == "hauler"].index(index)
        spot = ROMAN_HAULER_SPOTS[haul]
        x, facing, stage = hauler_trip(spot, t + ROMAN_HAULER_PHASES[haul] * hauler_period(spot))
        building = progress >= RESTORE_BUILD[0]
        if stage == "load":
            return x, 1, "lift" if math.floor(elapsed / 0.6) % 2 else "stand"
        carrying = (stage == "out") != building
        item = "plank" if building else "load"
        return x, facing, f"{item}:{walking}" if carrying else walking
    if role == "builder":
        if progress < RESTORE_BUILD[0]:
            x, facing = builder_heap_x(t)
            return x, facing, "lift" if math.floor(elapsed / 0.9) % 2 else "stand"
        order = hut_build_order()
        x, y = order[min(ruin.built, len(order) - 1)]
        facing = 1 if y % 2 else -1
        return max(ROMAN_BUILDER_RANGE[0], min(ROMAN_BUILDER_RANGE[1], x - facing * 2)), facing, ("hammer_up", "hammer_down")[math.floor(elapsed / ROMAN_HAMMER_SECONDS) % 2]
    # The sweeper rests on his broom once the ash is gone.
    if progress >= RESTORE_SWEEP[1]:
        x, facing = sweeper_x(ruin.span * RESTORE_SWEEP[1])
        return x, facing, "stand"
    x, facing = sweeper_x(t)
    return x, facing, ("sweep_a", "sweep_b")[math.floor(elapsed / ROMAN_SWEEP_SECONDS) % 2]


def roman_spot(index: int) -> tuple[float, int]:
    """Where Jupiter's bolt sets Roman `index` down: where his work begins."""
    x, _, _ = roman_work(index, HutRuin(0, JUPITER_SECONDS, 0, 1, -1), 0.0)
    return x, ROMAN_SWEEPER_FEET_ROW if ROMAN_CREW[index][0] == "sweeper" else ROMAN_FEET_ROW


def roman_pose(index: int, ruin: HutRuin, elapsed: float) -> tuple[float, int, int, str, float] | None:
    """(x, feet row, facing, pose, arrival glow) of Roman `index`, or None while he is not on the meadow."""
    arrived = ruin.arrival - JUPITER_BOLT_TIMES[index] - 0.04
    if arrived < 0 or ruin.recall >= index * RESTORE_RECALL_GAP + 0.1:
        return None
    x, feet = roman_spot(index)
    glow = math.exp(-arrived / 0.5)
    if ruin.work < 0:
        # Fresh from the bolt, he looks up at Jupiter and salutes.
        facing = 1 if x < JUPITER_FACE_AT[0] + len(JUPITER_FACE_ROWS[0]) / 2 else -1
        return x, feet, facing, "salute" if arrived > 1.0 else "stand", glow
    lineup = ruin.span * RESTORE_BUILD[1]
    if ruin.work < lineup:
        x, facing, pose = roman_work(index, ruin, elapsed)
        return x, feet, facing, pose, 0.0
    start, _, _ = roman_work(index, replace(ruin, work=lineup), elapsed)
    target = ROMAN_LINEUP[index]
    distance = (ruin.work - lineup) * ROMAN_SPEED
    if distance >= abs(target - start):
        return target, feet, 1, "stand", 0.0
    heading = 1 if target > start else -1
    return start + heading * distance, feet, heading, ("stand", "stride")[math.floor(elapsed / ROMAN_STEP_SECONDS) % 2], 0.0


@lru_cache(maxsize=64)
def roman_sprite(role: str, pose: str) -> tuple[str, ...]:
    """A Roman's sprite facing right; `pose` is "item:legs" while carrying, or a pose name (legs "stride" walks empty)."""
    item, _, legs = pose.partition(":")
    if pose in ("stand", "stride"):
        item, legs = "stand", pose
    legs = legs or "stand"
    bodies = ROMAN_CENTURION if role == "centurion" else ROMAN_WORKER
    body = bodies.get(item, bodies["stand"])
    rows = [*body, *ROMAN_LEGS[legs]]
    if item in ROMAN_BROOM:
        handle, bristles = ROMAN_BROOM[item]
        rows[-2] = rows[-2][:handle] + "t" + rows[-2][handle + 1 :]
        rows[-1] = rows[-1][:bristles] + "yy" + rows[-1][bristles + 2 :]
    return tuple(rows)


def draw_roman_crew(image: Image.Image, palette: Palette, ruin: HutRuin, elapsed: float):
    """The Romans at work, front to back by the row each stands on."""
    if ruin.arrival < JUPITER_BOLT_TIMES[0] or ruin.recall >= RESTORE_RECALL_GAP * len(ROMAN_CREW) + 1:
        return
    illumination = min(1.0, max(palette.leaf_light) / max(DAY.leaf_light))
    shade = 0.45 + 0.55 * illumination
    d = ImageDraw.Draw(image)
    poses = [(index, pose) for index in range(len(ROMAN_CREW)) if (pose := roman_pose(index, ruin, elapsed)) is not None]
    for index, (x, feet, facing, pose, glow) in sorted(poses, key=lambda item: item[1][1]):
        role, sash = ROMAN_CREW[index]
        colors = {char: tuple(round(value * shade) for value in color) for char, color in {**ROMAN_COLORS, "X": sash}.items()}
        if glow > 0.01:
            colors = {char: mix(color, ROMAN_ARRIVAL_GLOW, min(1.0, glow)) for char, color in colors.items()}
        sprite = roman_sprite(role, pose)
        draw_standing_sprite(d, sprite, x, feet, facing, colors)
        if pose.startswith("sweep") and math.floor(elapsed / ROMAN_SWEEP_SECONDS) % 2 == 0:
            # A puff of swept ash behind the broom.
            for dx, dy, amount in ((4, 0, 0.5), (5, -1, 0.3)):
                px, py = round(x) + dx * facing, feet + dy
                if 0 <= px < WIDTH and 0 <= py < HEIGHT:
                    d.point((px, py), fill=mix(image.getpixel((px, py)), tuple(round(value * shade) for value in VESUVIUS_SETTLED), amount))


def ruin_shake(ruin: HutRuin | None) -> float:
    """How far (pixels) the ground shakes as each big rock lands, hardest as the hut goes, and as each of Jupiter's
    thunderbolts strikes."""
    if ruin is None:
        return 0.0
    for at in JUPITER_BOLT_TIMES:
        since = ruin.arrival - at
        if 0 <= since < JUPITER_BOLT_SHAKE_SECONDS:
            return JUPITER_BOLT_SHAKE * (1 - since / JUPITER_BOLT_SHAKE_SECONDS) ** 0.5
    for index, (launch, flight, *_) in enumerate(VESUVIUS_ROCKS):
        since = ruin.age - launch - flight
        if 0 <= since < (0.8 if index == 0 else 0.4):
            return 2.0 if index == 0 else 1.0
    return 0.0


@dataclass(frozen=True)
class Summon:
    """An occasional event the lab can call up: it jumps the animation clock to the event's next natural start."""

    label: str
    # Shown when the current conditions rule the event out.
    requirement: str
    allowed: Callable[["OutsideEnvironment"], bool]
    active: Callable[["OutsideEnvironment", float, int], bool]
    # Seconds of build-up to show before the event starts.
    lead: float
    # Search resolution; shorter than the event's briefest appearance.
    step: float
    # For events keyed to the displayed clock instead of the animation clock: the clock times, soonest first, at which
    # the event could start after a given moment. The lab moves its clock to the first one the conditions allow.
    clock_starts: Callable[[datetime], list[datetime]] | None = None


def halloween_only(environment: "OutsideEnvironment") -> bool:
    return HALLOWEEN in holiday_features(environment)


# Every scheduled visitor and sky event the lab can summon. Add new occasional events here so they stay testable.
SUMMONS = {
    "owl": Summon("Owl", "Owls come out after dark in dry, calm weather, but not on Halloween, July 4 or Vesuvius day or while ornaments hang on the tree.", owl_allowed, lambda e, t, s: owl_state(e, t, s) is not None, 1.0, 0.5),
    "eagle": Summon("Eagle", "The eagle hunts by day in fair, dry, calm weather above freezing, with good visibility and not on Halloween, July 4 or Vesuvius day or after 4 PM on Thanksgiving.", eagle_allowed, lambda e, t, s: eagle_state(e, t, s) is not None, 1.0, 0.5),
    "dog": Summon("Dog", "The dog goes out in dry daylight, but not on Halloween or Vesuvius day.", dog_allowed, lambda e, t, s: dog_state(e, t, s)[0] > 0, 0.5, 0.25),
    "wildlife": Summon("Deer, fox or rabbit", "Deer, foxes and rabbits stay away on Halloween, Thanksgiving, July 4 and Vesuvius day, while the campfire burns, and in heavy rain or snow.", wildlife_allowed, lambda e, t, s: wildlife_state(e, t, s) is not None, 0.5, 0.5),
    "rabbit": Summon("Frost Hare", "Rabbits need an open meadow without heavy rain, snow, a campfire or a competing holiday visitor.", wildlife_allowed, lambda e, t, s: bool((visit := wildlife_state(e, t, s)) and visit[0] == "rabbit"), 0.5, 1.0),
    "fox": Summon("Brushfire Trot", "Foxes need an open meadow without heavy rain, snow, a campfire or a competing holiday visitor.", wildlife_allowed, lambda e, t, s: bool((visit := wildlife_state(e, t, s)) and visit[0] == "fox"), 0.5, 1.0),
    "deer": Summon("Meadow Doe", "Deer need an open meadow without heavy rain, snow, a campfire or a competing holiday visitor.", wildlife_allowed, lambda e, t, s: bool((visit := wildlife_state(e, t, s)) and visit[0] == "deer"), 0.5, 1.0),
    "shooting_star": Summon("Shooting star", "Shooting stars need a dark night with stars showing through the clouds.", lambda e: starlight(e) >= 0.15, lambda e, t, s: shooting_star_state(t, s) is not None, 1.0, 0.1),
    "lightning": Summon("Lightning", "Lightning only strikes in a thunderstorm.", lambda e: e.weather.code is not None and 200 <= e.weather.code < 300, lambda e, t, s: lightning_at(e, t, s) is not None, 0.3, 0.05),
    "skywriter": Summon("Skywriting plane or witch", "The skywriting plane flies in sunny daylight with a light wind, but not on Christmas Eve, fireworks days, Vesuvius day or St. Patrick's Day. In October a witch flies instead, in any weather but only by day.", skywriter_allowed, lambda e, t, s: skywriter_state(e, t, s) is not None, 1.0, 0.5),
    "abduction": Summon(
        "Alien abduction",
        "A saucer beams up a deer at 11:11 PM, 12:12, 1:11, 2:22, 3:33, 4:44 and 5:55 AM while the sun is down, in fair weather without fog or a gale, but not on Halloween, Thanksgiving, July 4 or Vesuvius day or while the campfire burns. Summoning moves the lab clock to the next one.",
        abduction_allowed,
        lambda e, t, s: abduction_state(e) is not None,
        -ABDUCTION_DEER_ARRIVE + 1,
        0.5,
        abduction_starts,
    ),
    "santa": Summon("Santa", "Santa only flies on Christmas Eve.", lambda e: "santa" in holiday_features(e), lambda e, t, s: santa_state(t, s) is not None, 0.5, 0.25),
    "hens": Summon("Turkey hens", "Hens visit by day on Thanksgiving, in any weather, until the 4 PM dinner.", turkeys_allowed, lambda e, t, s: turkey_state(e, t, s) is not None, 0.5, 0.5),
    "geese": Summon("Geese", "Geese fly over by day on Thanksgiving in any weather, and during the spring and fall migrations, but then not in rain, snow or a thunderstorm or on Vesuvius day.", lambda e: geese_chance(e) > 0, lambda e, t, s: geese_state(e, t, s) is not None, 0.5, 0.5),
    "ghost": Summon("Ghost", "The ghost only haunts on Halloween.", halloween_only, lambda e, t, s: ghost_state(e, t, s) is not None, 0.5, 0.25),
    "shadow": Summon("Shadow figure", "The shadow figure only lurks on Halloween.", halloween_only, lambda e, t, s: shadow_state(t, s) is not None, 0.5, 0.25),
    "spider": Summon("Spider", "The spider only drops on Halloween.", halloween_only, lambda e, t, s: spider_state(e, t, s) is not None, 0.5, 0.25),
    "hotdog": Summon("Hotdog mascot", "The hotdog mascot only dances on July 4.", hotdog_allowed, lambda e, t, s: hotdog_state(e, t, s) is not None, 0.5, 0.5),
    "fife_drum": Summon("Fife and drum trio", "The fife and drum trio only marches on July 4.", fife_drum_allowed, lambda e, t, s: fife_drum_state(e, t, s) is not None, 0.5, 0.5),
    "jet": Summon("Fighter jets", "The fighter jets only fly over on July 4.", jet_allowed, lambda e, t, s: jet_state(e, t, s) is not None, 0.3, 0.25),
    "skeleton": Summon("Skeleton", "The skeleton only dances in October.", skeleton_allowed, lambda e, t, s: skeleton_state(e, t, s) is not None, 0.5, 0.5),
    "leprechaun": Summon("Leprechaun", "The leprechaun only visits his pot of gold on St. Patrick's Day.", leprechaun_allowed, lambda e, t, s: leprechaun_state(e, t, s) is not None, 0.5, 0.25),
    "conga": Summon("Leprechaun conga line", "The leprechauns only dance a conga line on St. Patrick's Day.", conga_allowed, lambda e, t, s: conga_state(e, t, s) is not None, 0.5, 0.5),
    "clovers": Summon("Rolling four-leaf clovers", "Four-leaf clovers only roll by on St. Patrick's Day.", clovers_allowed, lambda e, t, s: bool(clover_state(e, t, s)), 0.3, 0.25),
    "cannon": Summon("Cannon shot", "The cannon only fires on July 4.", lambda e: "cannon" in holiday_features(e), lambda e, t, s: cannon_state(t, s) is not None, 0.5, 0.25),
    "ash_burst": Summon("Vesuvius ash burst", "Vesuvius puffs out ash bursts on the morning of August 24, before the rumble ahead of the noon eruption.", ash_burst_allowed, lambda e, t, s: vesuvius_burst(vesuvius_state(e), t, s) is not None, 1.0, 1.0),
    "pyroclastic_flow": Summon("Pyroclastic flow", "Vesuvius's column collapses into pyroclastic flows on the evening of August 24, from about 5 to 10:30 PM.", pyroclastic_flow_allowed, lambda e, t, s: bool(vesuvius_flows(vesuvius_state(e), t, s)), 0.5, 0.5),
    "volcanic_lightning": Summon("Volcanic lightning", "Lightning flickers in Vesuvius's ash column on August 24, from just after noon until it dies down late in the evening.", volcanic_lightning_allowed, lambda e, t, s: vesuvius_bolt(vesuvius_state(e), t, s) is not None, 0.3, 0.05),
    "leaves": Summon("Falling leaves", "Leaves fall from late September until the maple is bare and blossom petals in spring, in dry weather with a known wind, but not on Halloween.", leaves_allowed, lambda e, t, s: bool(leaf_particles(e, t, s)), 0.5, 0.5),
}
SUMMON_HORIZON_SECONDS = 3600


class SummonUnavailable(ValueError):
    pass


def summon_start(name: str, environment: "OutsideEnvironment", elapsed: float, seed: int) -> float:
    """The `elapsed` at which the next occurrence of event `name` begins after now, under the current conditions."""
    summon = SUMMONS[name]
    if not summon.allowed(environment):
        raise SummonUnavailable(summon.requirement)
    before, t = elapsed, elapsed + summon.step
    was_active = summon.active(environment, before, seed)
    while t < elapsed + SUMMON_HORIZON_SECONDS:
        active = summon.active(environment, t, seed)
        if active and not was_active:
            # Narrow the start down between the last two probes.
            low, high = before, t
            for _ in range(8):
                middle = (low + high) / 2
                low, high = (low, middle) if summon.active(environment, middle, seed) else (middle, high)
            return high
        before, was_active, t = t, active, t + summon.step
    raise SummonUnavailable(f"No {summon.label.lower()} is due within the next {SUMMON_HORIZON_SECONDS // 60} minutes under these conditions.")


def render_outside_frame(environment: "OutsideEnvironment", elapsed: float, seed: int = 0, star_clearings: tuple[Box, ...] = ()) -> Image.Image:
    palette = scene_palette(environment)
    image = Image.new("RGB", (WIDTH, HEIGHT))
    d = ImageDraw.Draw(image)
    for y in range(HEIGHT):
        t = min(1, y / 21)
        color = mix(palette.top, palette.middle, t / 0.55) if t < 0.55 else mix(palette.middle, palette.horizon, (t - 0.55) / 0.45)
        d.line((0, y, 127, y), fill=color)
    lightning = lightning_at(environment, elapsed, seed)
    clouds = draw_sky(image, environment, palette, elapsed, lightning, seed, star_clearings)
    holidays = holiday_features(environment)
    # Fireworks and Santa fly in the distance, in front of the clouds but behind the land.
    night = holiday_darkness(environment)
    fireworks = firework_light(elapsed, seed, "flag" in holidays, night) if "fireworks" in holidays else None
    if fireworks is not None:
        image = composite_light(image, fireworks)
    if "santa" in holidays:
        draw_santa(image, environment, elapsed, seed)
    # The skywriter flies high, in front of the clouds but behind the land.
    image = draw_skywriter(image, palette, environment, elapsed, seed)
    # Vesuvius's smoke and ash column rise from behind the summit; the land hides their base.
    eruption = vesuvius_state(environment)
    ruin = hut_ruin(environment)
    burst = vesuvius_burst(eruption, elapsed, seed)
    plume = vesuvius_plume(eruption, environment.weather.wind or 0, elapsed, burst) if eruption is not None else None
    if plume is not None:
        image = draw_vesuvius_plume(image, palette, environment, eruption, plume, elapsed)
    # At JUPITER_HOUR Jupiter takes the whole sky, behind the land.
    if ruin is not None:
        image = draw_jupiter(image, ruin, elapsed)
    rain, snow = precipitation(environment)
    winter = environment.season == "winter"
    # The mountain keeps its snow all winter, even between snowfalls.
    faces = mountain_faces(palette, environment)
    lit = window_light(environment, elapsed, seed)
    land, wood = landscape(palette, snow > 0, winter or snow > 0, faces, lit)
    if ruin is not None and ruin.wrecked:
        land = hut_site_land(palette, snow > 0, winter or snow > 0, faces, lit, ruin.cleared, ruin.built)
    twigs, foliage = maple_layers(palette, foliage_state(environment), round(scene_daylight(environment) * 16) / 16)
    image.paste(land, (0, 0), land)
    # Vesuvius's ash settles on the land (and on the wrecked hut), under the flows and fires; the Romans sweep it away.
    ash = 0.0 if eruption is None else eruption.blanket * (1 - (ruin.swept if ruin is not None else 0.0))
    if ruin is not None and ruin.age >= HUT_IMPACT:
        illumination = min(1.0, max(palette.leaf_light) / max(DAY.leaf_light))
        blanket = wreck_blanket_overlay(round(ash * 32), round((0.3 + 0.7 * illumination) * 16), ruin.cleared, ruin.built) if ash > 0 else None
    else:
        blanket = vesuvius_blanket(palette, ash, "land")
    if blanket is not None:
        image.paste(blanket, (0, 0), blanket)
    if eruption is not None:
        image = draw_vesuvius_mountain(image, palette, environment, eruption, plume, elapsed, seed)
    # The St. Patrick's rainbow arches over the land: its left foot sinks behind the hills and its right foot comes down
    # in front of them into the pot of gold.
    image = draw_rainbow(image, rainbow_levels(environment), elapsed, seed)
    # The July 4 jets fly in front of the mountain; the hills, the hut and everything drawn later hide them.
    image = draw_jets(image, palette, jet_state(environment, elapsed, seed))
    # Christmas candles stand in the dark windows; anything outside passes in front of them.
    candles = window_candles(environment)
    if candles is not None:
        draw_window_candles(image, candles, elapsed)
    d = ImageDraw.Draw(image)
    for x, y, width, phase in RIPPLES:
        wave = 0.5 + 0.5 * math.sin(elapsed * 0.8 + phase)
        drift = round(math.sin(elapsed * 0.35 + phase))
        color = mix(palette.water, palette.glint, 0.22 + wave * 0.25)
        for column in range(x + drift, x + width + drift + 1):
            if LAND.getpixel((column, y)) == INDEX["water"]:
                d.point((column, y), fill=color)
    # The eagle's fish swims in the pond, behind everything standing in front of it.
    eagle = eagle_state(environment, elapsed, seed)
    draw_pond_fish(image, palette, eagle, elapsed)
    # Fountains burn on the far bank, in front of the land; they and the fireworks shimmer on the pond.
    sparkle = fireworks
    if "fountains" in holidays:
        draw_fountain_tubes(image, palette)
        fountains = fountain_light(elapsed, seed, night)
        if fountains is not None:
            image = composite_light(image, fountains)
            sparkle = fountains if sparkle is None else sparkle + fountains
    if sparkle is not None:
        image = reflect_fireworks(image, sparkle, elapsed)
        d = ImageDraw.Draw(image)
    mist = environment.weather.visibility is not None and environment.weather.visibility < FOG_VISIBILITY
    if mist or environment.weather.code in (701, 711, 721, 741):
        fog = Image.new("RGBA", (WIDTH, HEIGHT))
        fd = ImageDraw.Draw(fog)
        for index in range(3):
            x = round((elapsed * 0.22 + index * 49) % 168) - 40
            fd.ellipse((x, 22 + index, x + 70, 25 + index), fill=(*palette.far, 90))
        image.paste(fog, (0, 0), fog)
    halloween = HALLOWEEN in holidays
    pumpkins = PUMPKINS in holidays
    shadow = shadow_state(elapsed, seed) if halloween else None
    roll = jack_roll_state(elapsed, seed) if halloween else None
    if halloween:
        image = draw_halloween_mist(image, night, elapsed)
        # The lurking figure stands farther back than the pumpkins, which roll in front of it.
        draw_shadow_figure(image, shadow, elapsed)
    if pumpkins:
        draw_jack_o_lanterns(image, palette, night, elapsed, roll)
    thanksgiving = THANKSGIVING in holidays
    if thanksgiving:
        draw_harvest_display(image, palette, night, elapsed)
    st_patricks = ST_PATRICKS in holidays
    if st_patricks:
        draw_shamrocks(image, palette)
        draw_pot_of_gold(image, palette, night, elapsed)
    wind = environment.weather.wind or 0
    flood = flag_flood_level(environment) if "flag" in holidays else 0.0
    if "flag" in holidays:
        draw_flag(image, palette, wind, elapsed, flood)
    cannon = cannon_state(elapsed, seed) if "cannon" in holidays else None
    if "cannon" in holidays:
        draw_cannon(image, palette, cannon)
    # The umbrella stands on the pond's right bank, behind visitors that wander under it.
    if environment.beach:
        draw_beach_umbrella(image, palette)
    campfire = campfire_state(environment)
    if campfire is not None:
        draw_campfire(image, palette)
    draw_wildlife(image, palette, environment, elapsed, seed)
    # The saucer hovers low over the meadow, so the tree and everything drawn after the wildlife stays in front of it.
    image = draw_abduction(image, palette, environment)
    if thanksgiving:
        draw_thanksgiving_figures(image, palette, environment, elapsed, seed)
    # The leprechaun slides down the rainbow in front of the land; the pot's front hides him while he sits in it.
    draw_leprechaun(image, palette, leprechaun_state(environment, elapsed, seed), night, elapsed)
    draw_eagle(image, palette, eagle, elapsed)
    draw_hut_and_dog(image, palette, *dog_state(environment, elapsed, seed), elapsed)
    # Vesuvius's rocks land in front of the hut's wreck, and Jupiter's Romans work in front of it.
    if ruin is not None:
        image = draw_hut_ruin(image, palette, environment, ruin, elapsed)
        draw_roman_crew(image, palette, ruin, elapsed)
    image = draw_smoke(image, palette, environment, elapsed, seed)
    image = draw_cannon_smoke(image, palette, cannon, wind)
    draw_fireflies(image, firefly_glows(environment, elapsed, seed))
    if twigs is not None:
        image.paste(twigs, (0, 0), twigs)
    if foliage is not None:
        # Vesuvius's ash settles on the leaves that are there and rustles with them.
        blanket = vesuvius_blanket(palette, ash, "foliage")
        if blanket is not None:
            blanket = blanket.copy()
            blanket.putalpha(ImageChops.multiply(blanket.getchannel("A"), foliage.getchannel("A")))
            foliage = Image.alpha_composite(foliage, blanket)
        foliage = rustle_canopy(foliage, elapsed, wind, scene_daylight(environment))
        image.paste(foliage, (0, 0), foliage)
    d = ImageDraw.Draw(image)
    if environment.season == "spring" and environment.sun_altitude is not None and environment.sun_altitude > -5:
        offsets = lobe_offsets(elapsed, wind)
        for dx, dy in TREE_BLOSSOMS:
            x, y = TREE_X + dx, TREE_CANOPY_Y + dy
            ox, oy = offsets[clump_at(x, y)]
            d.point((x + ox, y + oy), fill=mix(palette.leaf_light, (239, 186, 182), 0.45))
    image.paste(wood, (0, 0), wood)
    # Leaves let go from the front of the canopy, so they fall in front of the tree.
    draw_leaves(image, palette, environment, elapsed, seed)
    # The mascot walks along the front of the meadow, in front of everything that stands on it, the tree included.
    draw_hotdog(image, palette, hotdog_state(environment, elapsed, seed))
    # So does the fife and drum trio.
    draw_fife_drum(image, palette, fife_drum_state(environment, elapsed, seed))
    # So does the October skeleton.
    draw_skeleton(image, palette, skeleton_state(environment, elapsed, seed), night)
    # St. Patrick's four-leaf clovers roll along the front of the meadow.
    draw_clovers(image, palette, clover_state(environment, elapsed, seed), elapsed, seed)
    # The St. Patrick's conga line dances along the front of the meadow and around the frame's edges, in front of it all.
    draw_conga(image, palette, conga_state(environment, elapsed, seed))
    if tree_ornaments_shown(environment):
        draw_tree_ornaments(image, night, elapsed)
    # The owl perches on the fixed branch, in front of the swaying foliage.
    draw_owl(image, palette, owl_state(environment, elapsed, seed))
    if halloween:
        draw_cobweb(image, night, elapsed, seed)
        draw_spider(image, environment, night, elapsed, seed)
    if rain > 0:
        draw_rain(image, rain, wind, elapsed)
    if snow > 0:
        count = min(40, round(10 + snow * 9))
        for x0, y0, pace, phase in PARTICLES[:count]:
            y = int((y0 + elapsed * 1.6 * pace) % 36) - 2
            x = int((x0 + min(wind, 25) * elapsed * 0.035 + math.sin(elapsed * 0.7 + phase) * 2) % 128)
            if 0 <= y < HEIGHT:
                d.point((x, y), fill=mix(image.getpixel((x, y)), (234, 235, 225), 0.65 + (phase % 5) * 0.025))
    if eruption is not None:
        draw_vesuvius_ashfall(image, palette, eruption, wind, elapsed)
    lamp = halloween_lamp(night, elapsed, seed) if halloween else lamp_level(environment)
    if lamp > 0:
        image = draw_lamp_light(image, lamp)
    if flood > 0:
        image = draw_flag_flood(image, flood)
    blast = cannon_light(cannon, night, wind, seed)
    if blast is not None:
        image = composite_light(image, blast)
    draw_cannon_ball(image, palette, cannon, night)
    if pumpkins:
        image = draw_jack_o_lantern_glow(image, night, elapsed, roll)
    if halloween:
        draw_shadow_eyes(image, shadow, night, elapsed)
        draw_ghost(image, environment, night, elapsed, seed)
    if thanksgiving:
        image = draw_lantern_glow(image, night, elapsed)
    if st_patricks:
        image = draw_pot_glow(image, night, elapsed)
    # The campfire's light warms everything near it; its flames and embers are in front of the tree.
    if campfire is not None:
        image = draw_campfire_light(image, palette, campfire, holiday_darkness(environment), elapsed, seed, wind)
    # Christmas lights shine on top of the lamp's wash so they stay saturated.
    if "christmas_lights" in holidays:
        image = draw_christmas_lights(image, environment, elapsed)
    if lightning is not None:
        event, age = lightning
        if age >= 0 and event.intensity(age) > 0.01:
            image = flash_scene(image, event, event.intensity(age), clouds)
        draw_lightning(image, event, age)
    if ruin is not None:
        image = draw_jupiter_bolts(image, ruin, elapsed)
    if eruption is not None:
        image = vesuvius_finish(image, eruption, burst, elapsed, ruin)
    return grade_frame(image)


@lru_cache(maxsize=1)
def overlay_font() -> bitmap_graphics.Font:
    font = bitmap_graphics.Font()
    font.LoadFont(os.path.join(shared_config.font_dir, "5x7.bdf"))
    return font


@lru_cache(maxsize=128)
def overlay_text_mask(text: str) -> Image.Image:
    canvas = Canvas(len(text) * 5, 6)
    bitmap_graphics.DrawText(canvas, overlay_font(), 0, 6, bitmap_graphics.Color(255, 255, 255), text)
    mask = canvas._image.convert("L")
    bounds = mask.getbbox()
    if bounds is None:
        raise ValueError("Outside overlay text must contain visible glyphs")
    return mask.crop((bounds[0], 0, bounds[2], 6))


def overlay_relative_luminance(background: Image.Image, mask: Image.Image) -> float:
    channels = ImageStat.Stat(background.point(OVERLAY_LINEAR_LUT), mask).mean
    return sum(value * weight for value, weight in zip(channels, (0.2126, 0.7152, 0.0722))) / 255


def overlay_contrast_fraction(luminance: float) -> float:
    fraction = max(0, min(1, (luminance - OVERLAY_DARK_LUMINANCE) / (OVERLAY_BRIGHT_LUMINANCE - OVERLAY_DARK_LUMINANCE)))
    return fraction * fraction * (3 - 2 * fraction)


def draw_overlay(image: Image.Image, mask: Image.Image, x: int, *, previous_dark: bool | None = None, hold_style: bool = False) -> bool | None:
    if mask.getbbox() is None:
        return previous_dark
    background = image.crop((x, OVERLAY_MARGIN, x + mask.width, OVERLAY_MARGIN + mask.height))
    luminance = overlay_relative_luminance(background, mask)
    threshold = OVERLAY_POLARITY_LUMINANCE + (OVERLAY_POLARITY_HYSTERESIS if previous_dark is False else -OVERLAY_POLARITY_HYSTERESIS if previous_dark is True else 0)
    dark_text = previous_dark if hold_style and previous_dark is not None else luminance >= threshold
    if dark_text:
        lettering = Image.new("RGB", background.size)
    else:
        contrast = overlay_contrast_fraction(luminance)
        color = mix((205, 218, 231), (255, 255, 255), contrast)
        opacity = OVERLAY_NIGHT_OPACITY + (1 - OVERLAY_NIGHT_OPACITY) * contrast
        lettering = Image.blend(background, Image.new("RGB", background.size, color), opacity)
    image.paste(lettering, (x, OVERLAY_MARGIN), mask)
    return dark_text


def draw_corner_label(image: Image.Image, text: str, *, right: bool = False, previous_dark: bool | None = None, hold_style: bool = False) -> bool | None:
    mask = overlay_text_mask(text)
    return draw_overlay(image, mask, WIDTH - OVERLAY_MARGIN - mask.width if right else OVERLAY_MARGIN, previous_dark=previous_dark, hold_style=hold_style)


def outside_notice(environment: "OutsideEnvironment") -> str:
    """Forecast conditions while scrubbing ahead, otherwise data-status notices."""
    weather = environment.weather
    notices = []
    if weather.status == "OFFLINE" or environment.sky_status == "OFFLINE":
        notices.append("OFFLINE")
    if environment.offset_minutes:
        # The condition text hides too much of the scene while the lab is in use; status notices stay.
        if environment.lab and weather.status in ("FORECAST", "FORECAST_CACHED"):
            if weather.status == "FORECAST_CACHED":
                notices.append("FCST~")
        elif weather.status in ("FORECAST", "FORECAST_CACHED") and weather.code in WEATHER_DESCRIPTIONS:
            notices.append(WEATHER_DESCRIPTIONS[weather.code].upper() + ("~" if weather.status == "FORECAST_CACHED" else ""))
        elif weather.status == "PENDING":
            notices.append("FCST...")
        elif weather.status != "OFFLINE":
            notices.append("FCST?")
    elif weather.status not in ("LIVE", "OFFLINE"):
        notices.append({"CACHED": "WX~", "PENDING": "WX..."}.get(weather.status, "WX?"))
    if environment.sky_status not in ("READY", "OFFLINE"):
        notices.append("SKY..." if environment.sky_status == "LOADING" else "SKY?")
    return " ".join(notices)


@lru_cache(maxsize=64)
def notice_strip(text: str) -> Image.Image:
    mask = overlay_text_mask(text)
    strip = Image.new("L", (mask.width * 2 + NOTICE_SCROLL_SPACING, mask.height))
    strip.paste(mask, (0, 0))
    strip.paste(mask, (mask.width + NOTICE_SCROLL_SPACING, 0))
    return strip


def draw_notice(image: Image.Image, text: str, left: int, right: int, elapsed: float, *, previous_dark: bool | None = None, hold_style: bool = False) -> bool | None:
    """Center `text` between the corner labels, scrolling it when it does not fit."""
    mask = overlay_text_mask(text)
    width = right - left
    if width <= 0:
        return previous_dark
    if mask.width <= width:
        x = max(left, min(right - mask.width, WIDTH // 2 - mask.width // 2))
        return draw_overlay(image, mask, x, previous_dark=previous_dark, hold_style=hold_style)
    period = mask.width + NOTICE_SCROLL_SPACING
    moment = elapsed % (NOTICE_SCROLL_PAUSE + period / NOTICE_SCROLL_SPEED)
    offset = round(max(0, moment - NOTICE_SCROLL_PAUSE) * NOTICE_SCROLL_SPEED) % period
    return draw_overlay(image, notice_strip(text).crop((offset, 0, offset + width, mask.height)), left, previous_dark=previous_dark, hold_style=hold_style)


def draw_outside_frame(sign, environment: "OutsideEnvironment", elapsed: float, seed: int = 0, *, moment: datetime, military_time: bool, previous_text_styles: tuple[bool | None, ...] = (None, None, None)) -> tuple[bool | None, bool | None, bool | None]:
    eruption = vesuvius_state(environment)
    if eruption is not None and -VESUVIUS_RUMBLE_SECONDS <= eruption.age < VESUVIUS_LABELS_RETURN_SECONDS:
        sign.canvas.SetImage(render_outside_frame(environment, elapsed, seed))
        return None, None, None
    clock = moment.strftime("%H:%M") if military_time else moment.strftime("%-I:%M") + ("P" if moment.hour >= 12 else "A")
    temperature = environment.weather.temperature
    temperature_text = f"{round(temperature)}°F" if temperature is not None and environment.weather.status in ("LIVE", "CACHED", "FORECAST", "FORECAST_CACHED") else "--°F"
    clock_width, temperature_width = overlay_text_mask(clock).width, overlay_text_mask(temperature_text).width
    label_bottom = OVERLAY_MARGIN + overlay_text_mask(clock).height - 1 + LABEL_STAR_MARGIN
    star_clearings = ((0, 0, OVERLAY_MARGIN + clock_width - 1 + LABEL_STAR_MARGIN, label_bottom), (WIDTH - OVERLAY_MARGIN - temperature_width - LABEL_STAR_MARGIN, 0, WIDTH - 1, label_bottom))
    image = render_outside_frame(environment, elapsed, seed, star_clearings)
    previous_clock, previous_temperature, previous_notice = (*previous_text_styles, None, None, None)[:3]
    # Lightning flashes last a few frames; keep the labels' black/white style steady through them.
    flashing = lightning_at(environment, elapsed, seed) is not None
    clock_dark = draw_corner_label(image, clock, previous_dark=previous_clock, hold_style=flashing)
    temperature_dark = draw_corner_label(image, temperature_text, right=True, previous_dark=previous_temperature, hold_style=flashing)
    notice = outside_notice(environment)
    notice_dark = None
    if notice:
        left = OVERLAY_MARGIN + overlay_text_mask(clock).width + OVERLAY_GAP
        right = WIDTH - OVERLAY_MARGIN - overlay_text_mask(temperature_text).width - OVERLAY_GAP
        notice_dark = draw_notice(image, notice, left, right, elapsed, previous_dark=previous_notice, hold_style=flashing)
    sign.canvas.SetImage(image)
    return clock_dark, temperature_dark, notice_dark
