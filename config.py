#!/usr/bin/python3
import logging
import os
import threading

import jsonpickle

from paths import BASE_DIR, DATA_DIR

logger = logging.getLogger('silvia.config')

# Settings are saved to DATA_DIR; the conf.json in the checkout is only read,
# as the starting point when nothing has been saved yet (see paths.py).
filename = os.path.join(DATA_DIR, 'conf.json')
defaults_filename = os.path.join(BASE_DIR, 'conf.json')

_save_lock = threading.Lock()   # button callbacks run on separate threads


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
        self.Sc = 0.5
        self.windup = 20.0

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
                    f.write(jsonpickle.encode(self))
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
    with open(path, 'r') as f:
        loaded = jsonpickle.decode(f.read())
    if not isinstance(loaded, Config):
        raise ValueError('%s does not hold a Config' % path)
    return loaded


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
            conf.__dict__.update(_read(path).__dict__)
            logger.info('Settings loaded from %s', path)
            return conf
        except Exception:
            logger.exception('Could not read settings from %s, ignoring that file', path)
    logger.warning('No usable settings file, using the built-in defaults')
    return conf


config = _load()
