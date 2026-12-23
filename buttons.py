"""The four button actions, shared by the GPIO buttons (silvia-pi.py) and the
keyboard shortcuts of the simulated GUI (chart.py).

Normally: up/down nudge the target, boost heats for 5 s, power toggles the machine.
Holding the power button for HOLD_SECONDS opens the timer menu, where the same
buttons become +15 min / -15 min / next field / save and exit. The menu's last
row, update, pulls new code and restarts the service when the + button is pressed.

The tuning row opens a second menu (+ again) listing the PID gains and the two
full-power limits: + and - change the chosen one, next moves on, save writes
them to conf.json and returns to the chart. A change applies at once (the PID
loop follows state['tuning']), so its effect can be watched before saving. The
last row puts everything back to the defaults of config.py.

The wifi row starts wifi setup (+ again, see wifi.py). While that runs the
screen shows how to join, and only the bottom button does anything: it cancels.
"""
import os
from time import time
import logging

from simulation import SIM
from config import config

logger = logging.getLogger('silvia.buttons')

BACKLIGHT_ON = 800
BACKLIGHT_DIM = 100

HOLD_SECONDS = 1.0                      # power button held this long opens the timer menu
STEP_MINUTES = 15
MENU_FIELDS = ['timer_on', 'timer_off', 'timer_enabled', 'tuning', 'wifi', 'update']   # state['menu'] indexes this

# The tuning menu: (setting in config.py, name on screen, step, lowest, highest, unit, what it does).
# state['tuning_menu'] indexes this; one past the end is the "defaults" row.
TUNING_FIELDS = [
  ('Pc', 'P', 0.5, 0.0, 50.0, '', 'power per degree under the target'),
  ('Ic', 'I', 0.05, 0.0, 5.0, '', 'power for an error that lasts'),
  ('Dc', 'D', 5.0, 0.0, 300.0, '', 'damping: works against fast changes'),
  ('Sc', 'S', 0.1, 0.0, 5.0, '', 'spring: kicks in while the error keeps growing'),
  ('windup', 'windup', 5.0, 0.0, 300.0, '', 'limit on what I can build up'),
  ('shot_recovery_gap', 'shot gap', 1.0, 0.0, 30.0, u'\N{DEGREE SIGN}', 'after a shot: full power until this far under the target'),
  ('startup_boost_gap', 'start gap', 1.0, 3.0, 60.0, u'\N{DEGREE SIGN}', 'warming up: full power until this far under the target'),
]


def tuning_defaults():
  """The tuning values as config.py ships them."""
  from config import Config
  fresh = Config()
  fresh.set_defaults()
  return dict((key, float(getattr(fresh, key))) for key, _, _, _, _, _, _ in TUNING_FIELDS)


def tuning_from_config():
  """The tuning values in use: the saved ones, else the defaults (older conf.json files lack some)."""
  values = tuning_defaults()
  for key in values:
    try:
      values[key] = float(getattr(config, key, values[key]))
    except (TypeError, ValueError):
      pass
  return values


def in_tuning(state):
  return state.get('tuning_menu') is not None


def _tuning_adjust(state, direction):
  row = state['tuning_menu']
  if row >= len(TUNING_FIELDS):            # the "defaults" row
    if direction > 0:
      state['tuning'] = tuning_defaults()
      state['tuning_status'] = 'done'
      logger.info('Tuning menu: everything back to defaults')
    return
  key, _, step, lowest, highest, _, _ = TUNING_FIELDS[row]
  values = dict(state['tuning'])
  values[key] = round(max(lowest, min(highest, values[key] + direction * step)), 3)
  state['tuning'] = values                 # replaced whole: the PID loop sees the change at once
  logger.info('Tuning menu: %s = %g', key, values[key])


def tuning_save(state):
  values = state['tuning']
  for key, value in values.items():
    setattr(config, key, value)
  config.save()
  state['tuning_menu'] = None
  logger.info('Tuning saved: %s', ', '.join('%s=%g' % (key, values[key]) for key, _, _, _, _, _, _ in TUNING_FIELDS))


def _backlight(level):
  if not SIM:
    os.system('gpio -g pwm 18 %d' % level)


def init_backlight():
  if not SIM:
    os.system('gpio -g mode 18 pwm | gpio pwmc 1000 | gpio -g pwm 18 %d' % BACKLIGHT_ON)


def in_menu(state):
  return state.get('menu') is not None


def in_wifi(state):
  """Wifi setup is running (wifi.py): the screen is its, and so are the buttons."""
  return state.get('wifi') is not None


def add_minutes(hhmm, delta):
  h, m = [int(x) for x in hhmm.split(':')]
  total = (h * 60 + m + delta) % (24 * 60)
  return '%02d:%02d' % (total // 60, total % 60)


def _menu_adjust(state, direction):
  field = MENU_FIELDS[state['menu']]
  if field == 'tuning':
    if direction > 0:
      state['tuning_status'] = None
      state['tuning_menu'] = 0
      logger.info('Tuning menu opened')
    return
  if field == 'wifi':
    if direction > 0:
      menu_save(state)                     # leaves the menu: the setup screen takes over
      state['wifi'] = {'stage': 'starting'}
      state['wifi_request'] = True         # the main process runs it (wifi.py)
      logger.info('Wifi setup requested from the menu')
    return
  if field == 'update':
    if direction > 0 and not state.get('update_request') and state.get('update_status') != 'updating...':
      logger.info('Update requested from the menu')
      state['update_request'] = True   # the main process does the pull (update.py)
    return
  if field == 'timer_enabled':
    state[field] = not state[field]
  else:
    state[field] = add_minutes(state[field], direction * STEP_MINUTES)
  logger.info('Timer menu: %s = %s', field, state[field])


def menu_save(state):
  config.timer_on = state['timer_on']
  config.timer_off = state['timer_off']
  config.timer_enabled = state['timer_enabled']
  config.save()
  state['menu'] = None
  logger.info('Timer saved: on at %s, off at %s, %s', state['timer_on'], state['timer_off'],
              'enabled' if state['timer_enabled'] else 'disabled')


def set_power(state, on, source='button'):
  """Turn the machine on or off, from the button or the timer."""
  if bool(on) == bool(state['on']):
    return
  if on and state.get('fault'):
    if source != 'button':
      logger.warning('%s: not turning on, a fault is latched: %s', source, state['fault'])
      return
    logger.warning('Fault cleared by toggle button: %s', state['fault'])
    state['fault'] = None
  state['on'] = bool(on)
  logger.info('Machine %s (%s)', 'on' if on else 'off', source)
  _backlight(BACKLIGHT_ON if on else BACKLIGHT_DIM)


def increase(state):
  if in_wifi(state):
    return
  if in_tuning(state):
    return _tuning_adjust(state, +1)
  if in_menu(state):
    return _menu_adjust(state, +1)
  logger.info("Increase button pressed")
  state['settemp'] += 0.2
  config.set_temp = state['settemp']
  config.save()


def decrease(state):
  if in_wifi(state):
    return
  if in_tuning(state):
    return _tuning_adjust(state, -1)
  if in_menu(state):
    return _menu_adjust(state, -1)
  logger.info("Decrease button pressed")
  state['settemp'] -= 0.2
  config.set_temp = state['settemp']
  config.save()


def toggle(state):
  logger.info("Toggle button pressed")
  set_power(state, not state['on'])


def boost(state):
  if in_wifi(state):
    return
  if in_tuning(state):
    state['tuning_status'] = None
    state['tuning_menu'] = (state['tuning_menu'] + 1) % (len(TUNING_FIELDS) + 1)
    return
  if in_menu(state):
    state['menu'] = (state['menu'] + 1) % len(MENU_FIELDS)
    return
  if state.get('recording'):
    # Recording for tuning: flag this moment (pump on) instead of boosting,
    # which would disturb the very response being measured. See recorder.py.
    logger.info("Mark button pressed")
    state['mark'] = time()
    return
  logger.info("Heating for 5 seconds")
  state['boost'] = time() + 5


# The power button acts on release so a press can be told from a hold:
# gpiozero fires when_held after HOLD_SECONDS, then when_released on letting go.
_held = False


def power_held(state):
  """Long press: open the timer menu."""
  global _held
  _held = True
  if not in_menu(state) and not in_wifi(state):
    state['menu'] = 0
    state['update_status'] = None
    logger.info('Timer menu opened')


def power_released(state):
  """Short press: toggle the machine, or save and leave the menu."""
  global _held
  if _held:
    _held = False
    return
  if in_wifi(state):
    state['wifi_cancel'] = True
    logger.info('Wifi setup: cancel pressed')
  elif in_tuning(state):
    tuning_save(state)       # and straight back to the chart, to watch the effect
    menu_save(state)
  elif in_menu(state):
    menu_save(state)
  else:
    toggle(state)
