"""A wood fire, seen from down at hearth level."""

import math
import time
from functools import cache

import numpy as np
import shared_config
from modes import DisplayMode, planesign_mode_handler
from PIL import Image, ImageFilter

WIDTH, HEIGHT = 128, 32
FRAME_INTERVAL = 1 / 30
Y, X = np.indices((HEIGHT, WIDTH), dtype=np.float32)

# Leave room above the golds for just the hottest folds of flame.
COLORS = [(0, 0, 0), (40, 5, 3), (99, 17, 6), (168, 33, 6), (229, 53, 6), (255, 87, 8), (255, 135, 17), (255, 173, 37), (255, 205, 78), (255, 226, 128), (255, 239, 179)]
PALETTE = np.array([np.interp(np.linspace(0, 1, 256), np.linspace(0, 1, len(COLORS)), channel) for channel in zip(*COLORS)], dtype=np.uint8).T


@cache
def _hearth():
    """Fixed surface detail, separate from the light playing over it."""
    rng = np.random.default_rng(24)
    grain = rng.random(X.shape, dtype=np.float32)
    row = (Y + 2) // 6
    joint = (X + row * 9) % 19
    wall = np.where(((Y + 2) % 6 == 0) | (joint == 0), 0.28, 0.85 + grain * 0.3)
    wall *= np.exp(-(((X - 64) / 60) ** 6) - ((Y - 20) / 15) ** 2)

    coals = (Y >= 24 + grain * 2) * (0.18 + 0.68 * grain**1.6)
    coals *= np.clip((31.5 - Y) / 2.6, 0, 1) * np.exp(-(((X - 64) / 54) ** 4))
    wood = np.zeros_like(X)
    cracks = np.zeros_like(X)
    oak = np.zeros_like(X)
    for x, y, length, rise, radius in ((109, 24, -57, 8, 4.8), (18, 21, 57, -5, 5.5)):
        along = (X - x) / length
        across = Y - y + rise * along
        width = radius - along * 1.4
        bark = (along >= 0) & (along <= 1) & (abs(across) < width + grain - 0.5)
        ridge = np.cos(3.5 * across + np.sin(X * 0.36) + grain * 1.4)
        rim = np.clip(-across / width, 0, 1) ** 4
        wood[bark] = (0.07 + 0.05 * ridge + grain * 0.05 + 0.25 * rim)[bark]
        oak[bark] = (0.6 + 0.35 * ridge)[bark]
        split = (ridge > 0.68) | ((X + np.floor(across * 0.6) + grain * 2) % 9 < 1)
        cracks[bark] = (split * grain**2 * 0.46 + rim * 0.29 + 0.21 * grain * np.clip(across / width, 0, 1) ** 4)[bark]

        distance = np.hypot((X - x) * 1.1, Y - y) + 0.32 * grain
        end = distance <= radius + 0.45
        rings = 0.12 * np.sin(distance * 2.8)
        fissure = (Y >= y) & (abs(X - x - 0.6 * (Y - y)) < 0.6)
        wood[end] = np.where((distance < radius - 0.7) & ~fissure, 0.36 + rings - 0.029 * (Y - y), 0.065)[end]
        oak[end] = 1
        cracks[end] = (0.5 * (Y - y < -radius + 1) * grain)[end]
    return wall, coals, wood, cracks, wood * oak


@cache
def _noise(dx, dy):
    """A strip of smooth noise that wraps vertically as it rises through the fire."""
    rng = np.random.default_rng(dx * 100 + dy)
    grid = rng.standard_normal((64, WIDTH // dx), dtype=np.float32)
    padded = Image.fromarray(np.pad(grid, ((2, 2), (0, 0)), mode="wrap"))
    return np.asarray(padded.resize((WIDTH, 68 * dy), Image.Resampling.BICUBIC))[2 * dy : -2 * dy]


def _rise(strip, offset):
    row = math.floor(offset)
    rows = (row + np.arange(HEIGHT + 1)) % len(strip)
    patch = strip[rows]
    return patch[:-1] + (offset - row) * (patch[1:] - patch[:-1])


def _flames(t):
    # Bend the roots less than the tips. Different rise speeds let the tongues
    # stretch, fork and break away instead of scrolling a fixed pattern.
    draft = _rise(_noise(8, 5), t * 10)
    wisps = _rise(_noise(3, 3), t * 17)
    lift = _rise(_noise(4, 14), t * 14)
    height = 22 - Y
    bend = (2.8 * draft + 0.48 * wisps + 2 * math.sin(t * 1.3)) * np.clip(height / 13, 0.25, 1)
    u = X + bend
    fuel = np.exp(-(((u - 63) / 47) ** 4))
    folds = np.sin(0.45 * u + 1.6 * lift + np.sin(t * 2.3 + u * 0.2)) + 0.63 * np.sin(1.1 * u - draft)
    swell = 0.05 * math.sin(t * 0.53) + 0.04 * np.sin(u * 0.09 + t * 0.84)
    heat = 0.65 + swell + 0.17 * folds + 0.14 * lift + 0.075 * wisps + 0.08 * np.sin(u * 0.23 - t * 1.8)
    edge = heat * fuel - 0.043 * height - 0.24 * np.maximum(-height, 0)
    # A thin orange edge around a softer, gradually brightening core.
    fire = np.clip(2.9 * edge, 0, 0.43) + np.clip(0.97 * edge, 0, 0.57)
    fire *= np.clip(fuel * 2.4, 0, 1)
    fire *= np.clip(Y / 4, 0, 1)

    # Narrow jets from gaps in the embers curl in front of the logs.
    pockets = np.exp(-(((u - 36) / 7) ** 2)) + np.exp(-(((u - 76) / 10) ** 2)) + 0.6 * np.exp(-(((u - 94) / 4) ** 2))
    front = np.maximum(0, (1.2 * heat - 0.13) * pockets - 0.071 * (26 - Y) - 0.56 * np.maximum(Y - 25, 0) - 0.23)
    return fire, front


def _sparks(heat, t):
    for i in range(15):
        period = 3.7 + 0.31 * i
        age = (t + i * 1.71) % period
        if age > 1.7:
            continue
        phase = math.floor((t + i * 1.71) / period) * 13 + i * 7
        x = 64 + 48 * math.sin(phase) + age * 4 * math.sin(phase + age * 2)
        y = 20 - age * (14 + 3 * math.cos(phase))
        if y < 0:
            continue
        intensity = min(1, age * 6, y) * (1 - (age / 1.7) ** 4) * (1.34 + 0.33 * math.sin(phase + age * 16))
        px, py = int(x), int(y)
        weights = np.outer([1 - (y - py), y - py], [1 - (x - px), x - px])
        heat[py : py + 2, px : px + 2] += intensity * weights


def draw_yule_log_frame(elapsed: float) -> Image.Image:
    wall, coals, wood, cracks, oak = _hearth()
    fire, front = _flames(elapsed)
    bloom = Image.fromarray((fire * 255).astype(np.uint8)).filter(ImageFilter.GaussianBlur(4))
    light = np.asarray(bloom, dtype=np.float32) / 255
    bounce = 0.76 + 0.48 * fire.mean(axis=0) + 0.65 * light
    glow = 0.91 + 0.23 * np.sin(0.31 * X + elapsed * 2.1 + Y) + 0.16 * np.sin(0.67 * X - elapsed * 3.5)
    scene = fire * 0.84 + light * 0.19 + wall * (0.21 * bounce) * (1 - fire)
    scene = np.where(coals > 0, coals * glow, scene)
    scene = np.where(wood > 0, wood * bounce + cracks * glow, scene)
    scene += front
    _sparks(scene, elapsed)
    rgb = PALETTE[(scene.clip(0, 1) * 255).astype(np.uint8)]
    rgb[:, :, 1] = np.minimum(255, rgb[:, :, 1] + oak * 115)
    rgb[:, :, 2] = np.minimum(255, rgb[:, :, 2] + oak * 32)
    return Image.fromarray(rgb)


@planesign_mode_handler(DisplayMode.YULE_LOG)
def yule_log(sign):
    start = next_frame = time.perf_counter()
    while shared_config.shared_mode.value == DisplayMode.YULE_LOG.value:
        sign.canvas.SetImage(draw_yule_log_frame(time.perf_counter() - start), 0, 0)
        sign.canvas = sign.matrix.SwapOnVSync(sign.canvas)
        next_frame = max(next_frame + FRAME_INTERVAL, time.perf_counter())
        if sign.wait_loop(max(0, next_frame - time.perf_counter())):
            return
