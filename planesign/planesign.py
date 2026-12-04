import logging
import os
import time

import network
import shared_config
import utilities
import wifi_setup
from modes import DisplayMode
from rgbmatrix import RGBMatrix, RGBMatrixOptions, graphics


class PlaneSign:
    # Brightness has no change notification so it still has to be polled; forced updates
    # interrupt the wait immediately and are unaffected by this cadence.
    BRIGHTNESS_POLL_INTERVAL = 0.05

    def __init__(self, defined_mode_handlers):
        options = RGBMatrixOptions()
        options.cols = 64
        options.gpio_slowdown = int(shared_config.CONF["GPIO_SLOWDOWN"])
        options.chain_length = 2
        # Time-dithers the lowest PWM bit, which shortens every frame and nearly doubles the refresh rate
        # with no visible change. Shorter pwm_lsb_nanoseconds was faster still but visibly degraded the panel.
        options.pwm_dither_bits = 1
        # Pads every frame to a fixed length so peripheral-bus stalls, which stretch a frame by up to ~2 ms,
        # no longer dim the whole panel. Keep it a little below the uncapped rate (~286 Hz on adafruit-hat).
        options.limit_refresh_rate_hz = 250
        options.hardware_mapping = shared_config.CONF["PINOUT_HARDWARE_MAPPING"]
        options.led_rgb_sequence = shared_config.CONF["RGB_SEQUENCE"]
        # Forks before dcd7ef1 drop to the "daemon" user after init unless told not to; later ones never do.
        if hasattr(options, "drop_privileges"):
            options.drop_privileges = False

        self.matrix = RGBMatrix(options=options)
        self.canvas = self.matrix.CreateFrameCanvas()

        self.defined_mode_handlers = defined_mode_handlers
        self.current_mode = None
        self.setup_display = wifi_setup.SetupDisplay()
        self.showing_setup = False

        self.font57 = graphics.Font()
        self.font46 = graphics.Font()
        self.fontbig = graphics.Font()
        self.fontreallybig = graphics.Font()
        self.fontplanesign = graphics.Font()
        self.font57.LoadFont(os.path.join(shared_config.font_dir, "5x7.bdf"))
        self.font46.LoadFont(os.path.join(shared_config.font_dir, "4x6.bdf"))
        self.fontbig.LoadFont(os.path.join(shared_config.font_dir, "6x13.bdf"))
        self.fontreallybig.LoadFont(os.path.join(shared_config.font_dir, "9x18B.bdf"))
        self.fontplanesign.LoadFont(os.path.join(shared_config.font_dir, "helvR12.bdf"))

        # Set at startup from DEFAULT_BRIGHTNESS or the state resumed after a restart.
        self.canvas.brightness = shared_config.shared_current_brightness.value

        self.matrix.brightness = shared_config.shared_current_brightness.value

        self.last_brightness = shared_config.shared_current_brightness.value

    def show_wifi_setup(self):
        state = self.setup_display.read()
        if not state:
            return False
        self.showing_setup = True
        try:
            while state and not shared_config.shutdown_requested.value:
                wifi_setup.draw(self, state)
                self.wait_loop(0.5)
                state = self.setup_display.read()
        finally:
            self.showing_setup = False
            self.last_brightness = shared_config.shared_current_brightness.value
            self.matrix.brightness = self.last_brightness
        return True

    # Call this with a positive value to stay within the loop for that specificed amount of time
    # Call this with -1 to stay in the loop forever or until shared_forced_sign_update is set
    def wait_loop(self, seconds):
        exit_loop_time = time.perf_counter() + seconds

        forced_breakout = False

        while True:
            if shared_config.shutdown_requested.value:
                # Some handlers only watch shared_mode and ignore the breakout return, so flip the
                # mode here; the signal handler itself cannot, because Value.value takes a lock.
                shared_config.shared_mode.value = DisplayMode.SIGN_OFF.value
                forced_breakout = True
                break

            if self.current_mode is not None and not self.showing_setup and self.show_wifi_setup():
                forced_breakout = True
                break
            brightness = shared_config.shared_current_brightness.value
            if self.showing_setup:
                brightness = min(45, max(20, brightness))
            if brightness != self.last_brightness:
                self.matrix.brightness = brightness
                self.last_brightness = brightness

            timeout = self.BRIGHTNESS_POLL_INTERVAL
            if seconds != -1:
                timeout = min(exit_loop_time - time.perf_counter(), timeout)

            # Returns True immediately if already set, so a forced update never waits out the poll interval.
            if shared_config.shared_forced_sign_update.wait(max(timeout, 0)):
                logging.debug("Forcing breakout")
                forced_breakout = True
                break

            if timeout <= 0:
                break

        shared_config.shared_forced_sign_update.clear()
        return forced_breakout

    def sign_loop(self):

        while not shared_config.shutdown_in_progress():
            try:
                display_mode = DisplayMode(shared_config.shared_mode.value)  # Convert int to enum
                if display_mode in self.defined_mode_handlers:
                    self.current_mode = display_mode
                    if self.show_wifi_setup():
                        continue
                    logging.info(f"Setting mode to {display_mode.name}")
                    self.defined_mode_handlers[display_mode](self)
                else:
                    logging.error(f"Mode {display_mode.name} has no handler defined...")
                    shared_config.shared_mode.value = DisplayMode.PLANES_ALERT.value

            except KeyboardInterrupt:
                logging.info("KeyboardInterrupt received, shutting down sign loop...")
                shared_config.shutdown_requested.value = 1
                break
            except Exception as error:
                if network.is_offline_error(error):
                    # Retry the same mode later (or on a config/mode change) instead of falling back to planes.
                    network.log_unreachable(display_mode.name, error)
                    utilities.show_offline(self, display_mode.name.replace("_", " "))
                    continue
                logging.exception("General error in main loop, waiting...")
                time.sleep(3)
                shared_config.shared_mode.value = DisplayMode.PLANES_ALERT.value  # Reset to default mode

        self.canvas.Clear()
        self.canvas = self.matrix.SwapOnVSync(self.canvas)
        logging.info("--- END OF SIGN LOOP ---")
