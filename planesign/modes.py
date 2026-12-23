from enum import Enum, auto
from functools import wraps


class DisplayMode(Enum):
    SIGN_OFF = auto()  # Sign off
    TIME_ONLY = auto()  # Time only
    PLANES_ALERT = auto()  # Show planes when in alert radius
    PLANES_CLOSEST = auto()  # Show closest plane
    PLANES_HIGHEST = auto()  # Show highest plane
    PLANES_FASTEST = auto()  # Show fastest plane
    PLANES_SLOWEST = auto()  # Show slowest plane
    WEATHER = auto()  # Weather display
    WELCOME = auto()  # Welcome screen
    PONG = auto()  # Pong game
    SATELLITE = auto()  # Satellite tracking
    MANDELBROT = auto()  # Mandelbrot visualization
    LIGHTNING = auto()  # Lighting tracker
    SNOW = auto()  # Ski Resort conditions
    FINANCE = auto()  # Finance display
    SNOWFALL = auto()  # Snowfall animation
    SANTA = auto()  # Santa tracker
    COUNTDOWN = auto()  # Countdown display
    AQUARIUM = auto()  # Aquarium display
    PLANTS = auto()  # Plant display
    FIREWORKS = auto()  # Fireworks display
    TRACK_A_FLIGHT = auto()  # Track-a-flight
    CCA = auto()  # Cyclic cellular automata
    CGOL = auto()  # Conway's Game of Life
    MOON = auto()  # Moon phase display
    CUSTOM_MESSAGE = auto()  # Custom message display
    FREE_SKETCH = auto()  # Browser sketch pad
    HORSE_RACE = auto()  # Arcade horse race
    IDENTIFY = auto()  # Short "which sign is this?" flash, then reverts to the previous mode
    TIDES = auto()
    NFL = auto()  # Live NFL scoreboard and field position
    MLB = auto()  # Live MLB scoreboard and base runners
    OUTSIDE = auto()  # Animated local rural landscape
    HALLOWEEN = auto()  # Flickering Jack-o'-lantern display
    FLAGQUIZ = auto()  # Multiplayer flag quiz
    SLIME = auto()  # Physarum slime mould network
    SPACE = auto()  # Solar system tour of a brass orrery, with live facts at each stop, or its Sun-Earth-Moon tellurion
    RADIO = auto()  # FM radio from a remote rtl_tcp SDR, played on the sign's speaker
    YULE_LOG = auto()  # Wood fire


# Modes DEFAULT_MODE cannot start in: WELCOME and IDENTIFY hand off to another mode, and
# TRACK_A_FLIGHT stays blank until a flight number is entered in the web UI.
NON_STARTUP_MODES = frozenset({DisplayMode.WELCOME, DisplayMode.IDENTIFY, DisplayMode.TRACK_A_FLIGHT})


def startup_mode_names():
    """Names of the modes the sign may show after the welcome screen, in enum order."""
    return [mode.name for mode in DisplayMode if mode not in NON_STARTUP_MODES]


defined_mode_handlers = {}


def planesign_mode_handler(mode: DisplayMode):
    """Decorator to register mode handlers"""

    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            return func(*args, **kwargs)

        defined_mode_handlers[mode] = wrapper
        return wrapper

    return decorator
