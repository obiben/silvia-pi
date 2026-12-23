#!/usr/bin/python3
import json
import logging
import os
import threading

from paths import BASE_DIR, DATA_DIR

logger = logging.getLogger('silvia.config')

# Settings are saved to DATA_DIR; the conf.json in the checkout is only read,
# as the starting point when nothing has been saved yet (see paths.py).
filename = os.path.join(DATA_DIR, 'conf.json')
defaults_filename = os.path.join(BASE_DIR, 'conf.json')

_save_lock = threading.Lock()   # button callbacks run on separate threads


# conf.json is a flat JSON object of the settings. It used to be written with
# jsonpickle, whose only addition was this marker; it is still written so that
# an older version of the program can read the file, and ignored when reading.
# (Plain json because importing jsonpickle takes almost 5 s on a Pi Zero.)
_MARKER = {'py/object': 'config.Config'}


class Config:
    def __init__(self):
        pass

    def set_defaults(self):
        # Sensor pins. Not using SPI because spi1 bus is busted and spi0 is used by PiTFT
        self.SCK = 21
        self.MISO = 19
        self.MOSI = 20
        self.CS = 5

        # Pin # for relay connected to heating element
        self.he_pins = [12, 16]

        # Default goal temperature
        self.celsius = True
        self.set_temp = 96.

        # Automatic on / off times (set from the timer menu: hold the power button)
        self.timer_on = '06:30'
        self.timer_off = '09:00'
        self.timer_enabled = False

        # Main loop sample rate in seconds
        self.sample_time = 0.3

        # PID Proportional, Integral, and Derivative values
        self.Pc = 4
        self.Ic = 0.3
        self.Dc = 60.0
        self.Sc = 1.0
        self.windup = 60.0

        # After a shot, stay at full power until the boiler is back within this
        # many degrees C of the target, then let the PID finish the climb.
        # Smaller = faster recovery but more risk of overshooting (0 = full
        # power all the way to the target); a large value such as 100 hands
        # back to the PID as soon as the temperature stops falling.
        self.shot_recovery_gap = 10.0

        # Warming up: full power while further than this many degrees under
        # the target, the PID from there on.
        self.startup_boost_gap = 15.0

        #Web/REST Server Options
        self.port = 8080

        #kivy options
        self.refresh_rate = 1./5.
        self.fps = 1./self.refresh_rate
        self.seconds_to_display = 10

    def save(self):
        """Write the settings so that a power cut leaves either the old file or the new one.

        The new contents go to a temporary file that is flushed to the card and
        then renamed over conf.json, so the file is never seen half written.
        Returns False (and logs) when the write fails, e.g. on a read-only
        filesystem: the settings then still apply until the next restart.
        """
        tmp = filename + '.tmp'
        with _save_lock:
            try:
                directory = os.path.dirname(filename)
                if not os.path.isdir(directory):
                    os.makedirs(directory)
                with open(tmp, 'w') as f:
                    f.write(json.dumps(dict(_MARKER, **self.__dict__)))
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, filename)
                _sync_directory(directory)
                return True
            except (IOError, OSError):
                logger.exception('Could not save settings to %s', filename)
                return False


def _sync_directory(directory):
    """Make the rename itself durable. Not possible (or needed) on Windows."""
    try:
        fd = os.open(directory, os.O_RDONLY)
    except (IOError, OSError):
        return
    try:
        os.fsync(fd)
    except (IOError, OSError):
        pass
    finally:
        os.close(fd)


def _read(path):
    """The settings in the file, as a dict."""
    with open(path, 'r') as f:
        loaded = json.load(f)
    if not isinstance(loaded, dict):
        raise ValueError('%s does not hold a settings object' % path)
    return dict((key, value) for key, value in loaded.items() if not key.startswith('py/'))


def _load():
    """Defaults, overlaid with the saved settings, else with the checkout's conf.json.

    Starting from the defaults means a file written by an older version, which
    lacks the newer settings, still gives a complete Config. An empty or damaged
    file is skipped rather than fatal.
    """
    conf = Config()
    conf.set_defaults()
    candidates = [filename]
    if defaults_filename != filename:
        candidates.append(defaults_filename)
    for path in candidates:
        if not os.path.exists(path):
            continue
        try:
            conf.__dict__.update(_read(path))
            logger.info('Settings loaded from %s', path)
            return conf
        except Exception:
            logger.exception('Could not read settings from %s, ignoring that file', path)
    logger.warning('No usable settings file, using the built-in defaults')
    return conf


config = _load()
