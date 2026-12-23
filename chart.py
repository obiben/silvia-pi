#!/usr/bin/python
"""Seismograph-style temperature chart for the PiTFT.

Everything is drawn procedurally with pygame, light on dark so the screen is
not glaring: a black background with a few fixed, dark grey horizontal lines,
over which the tip of a long needle (hinged somewhere off-screen) traces the
boiler temperature in white. The target is a red ruled line and the four PiTFT
buttons are labelled by hand down the right-hand margin.
"""

import math
from datetime import datetime
import os
import sys
import time

# "import pygame" loads every optional part of pygame, each of which it can do
# without. The chart uses none of the ones below, and on a Pi Zero they cost
# more than half of pygame's 6 s import (numpy alone, wanted by surfarray, is
# 3 s). A None entry in sys.modules makes the import fail at once, which pygame
# takes as "not available". The entries are removed again afterwards so that
# nothing else in this process is affected.
_SKIPPED = [name for name in ('numpy', 'pkg_resources', 'pygame.mixer', 'pygame.mixer_music',
                              'pygame.sndarray', 'pygame.surfarray')
            if name not in sys.modules]
for _name in _SKIPPED:
  sys.modules[_name] = None
try:
  import pygame
finally:
  for _name in _SKIPPED:
    if sys.modules.get(_name, False) is None:
      del sys.modules[_name]

from simulation import SIM, BASE_DIR
import buttons

import logging
logger = logging.getLogger('silvia.gui')

LCD_WIDTH = 320
LCD_HEIGHT = 240
LCD_SIZE = (LCD_WIDTH, LCD_HEIGHT)

# Vertical centre of each physical PiTFT button, top to bottom (GPIO 17, 22, 23, 27).
# Tweak these if the labels don't line up with the buttons on your screen.
BUTTON_Y = [48, 106, 164, 222]
BUTTON_LABELS = ['t+', 't-', 'boost', None]   # last one reads 'off' while on and 'on' while off
MENU_LABELS = ['+15', '-15', 'next', 'save']  # the same buttons while the timer menu is open
TUNING_LABELS = ['+', '-', 'next', 'save']    # and while the tuning menu is
RECORDING_LABEL = 'mark'                      # replaces 'boost' while recorder.py is recording
MENU_ROWS = [('on at', 'timer_on'), ('off at', 'timer_off'), ('timer', 'timer_enabled'),
             ('tuning', 'tuning'), ('wifi', 'wifi'), ('update', 'update')]   # same order as buttons.MENU_FIELDS
WIFI_LABELS = [None, None, None, 'cancel']    # during wifi setup only the bottom button does anything

PEN_X = 250                                   # where the nib sits on the paper
PEN_PIVOT = (LCD_WIDTH + 260, LCD_HEIGHT // 2)  # hinge is well off-screen to the right, mid-height

# Handwritten face: Daniel by Daniel Midgley (see fonts/Daniel Midgley.txt).
# FONT_PATH is the fallback weight; Bold is used for everything on screen.
FONT_PATH = os.path.join(BASE_DIR, 'fonts', 'Daniel-Regular.otf')
FONT_BOLD_PATH = os.path.join(BASE_DIR, 'fonts', 'Daniel-Bold.otf')

# Palette: light on black
BACKGROUND  = (0, 0, 0)
GRID        = (48, 48, 48)     # the fixed horizontal lines
GRID_LINES  = 10
INK         = (255, 255, 255)  # default text, and the temperature trace
INK_SOFT    = (150, 150, 150)  # secondary text: axis numbers, timer, clock
TRACE_GLOW  = (110, 110, 110)  # wider stroke under the trace, softens its edges
RED_INK     = (225, 70, 58)
HEAT_RED    = (112, 22, 16)    # heater duty bar along the bottom edge: dark, so it stays in the background
HEAT_ORANGE = (150, 76, 6)     # the same bar while shot detection holds full power
HEAT_BAR_PX = 10               # its height at 100% duty; 0% draws nothing
HEAT_AVG_SECONDS = 2.0         # the duty shown at each point is the average over this long
RED_FAINT   = (110, 48, 42)    # target line while the machine is off
# PID terms: pale washes under the main trace, each with its own tiny label.
PID_TERMS = [
  ('P',   'pterm',  (60, 100, 200)),
  ('I',   'iterm',  (40, 150, 90)),
  ('D',   'dterm',  (150, 70, 180)),
  ('S',   'sterm',  (200, 190, 60)),
  ('out', 'pidval', (210, 120, 30)),
]
PID_ALPHA = 95     # how strongly they show, out of 255
PID_CLIP = 100.0   # terms beyond this run along the edge; keeps start-up spikes from flattening the view

STEEL       = (72, 74, 80)     # gunmetal needle
STEEL_DARK  = (40, 42, 48)
STEEL_LIGHT = (160, 166, 176)


def _font(size, path=FONT_PATH):
  if os.path.exists(path):
    try:
      return pygame.font.Font(path, size)
    except Exception:
      logger.exception('Could not load font %s, using the default', path)
  return pygame.font.Font(None, size)


def _nice_step(span, max_lines=7):
  """Grid spacing in degrees so that at most max_lines major lines show."""
  for step in (1, 2, 5, 10, 20, 50):
    if span / float(step) <= max_lines:
      return step
  return 100


class Chart(object):
  def __init__(self, refresh_rate, span, state):
    self._last_on_state = None
    logger.info('GUI constructor')
    # `state` is shared with the other processes and every read of it is a
    # round trip to the manager process. Each frame therefore works from one
    # snapshot (self._state, a plain dict) taken at its start; only the button
    # handlers of the simulation are given the shared one, as they write to it.
    self._shared = state
    self._state = state.copy()
    self._texts = {}                       # rendered text, see _text()
    self._len = int(span / refresh_rate)
    self._data = [self._state['temp'] for x in range(self._len)]
    self._target = [self._state['settemp'] for x in range(self._len)]
    self._refresh_rate = refresh_rate
    self._samples = 0                      # total samples seen
    self._px_per_sample = PEN_X / float(self._len - 1)
    self._lo, self._hi = None, None        # current y range, smoothed
    self._terms = dict((key, [0.0] * self._len) for _, key, _ in PID_TERMS)
    self._duty = [0.0] * self._len         # heater duty (percent) per sample
    self._shots = [False] * self._len      # shot detection was holding full power at that sample
    self._duty_window = max(1, int(round(HEAT_AVG_SECONDS / refresh_rate)))   # samples averaged per point
    self._tlo, self._thi = None, None      # PID terms share a separate, smoothed range
    # Pre-mixed with the background, so the lines need no transparent layer.
    self._term_colors = dict(
      (key, tuple(int(b + (c - b) * PID_ALPHA / 255.0) for c, b in zip(color, BACKGROUND)))
      for _, key, color in PID_TERMS)

    # Bold throughout: the Regular weight is too fine to read at 320x240.
    self._font_small = _font(15, FONT_BOLD_PATH)
    self._font_label = _font(19, FONT_BOLD_PATH)
    self._font_stamp = _font(30, FONT_BOLD_PATH)

    self._background = self._make_background()
    # Two pre-rendered sheets: the power button is labelled with what pressing it will do.
    # Keyed by (machine on, recording): while recording, boost becomes mark.
    self._labels = {}
    for on in (True, False):
      for recording in (True, False):
        texts = [RECORDING_LABEL if (recording and t == 'boost') else t for t in BUTTON_LABELS]
        self._labels[(on, recording)] = self._make_labels([t or ('off' if on else 'on') for t in texts])
    self._labels_menu = self._make_labels(MENU_LABELS)
    self._labels_tuning = self._make_labels(TUNING_LABELS)
    self._labels_wifi = self._make_labels(WIFI_LABELS)
    self._power_down = None                # SIM: when the space bar went down, to tell a hold from a press
    logger.info('Constructor done')
    state['gui_on'] = True

  # ----------------------------------------------------------------- textures

  def _make_background(self):
    """Black, with GRID_LINES evenly spaced horizontal lines that stay put."""
    background = pygame.Surface(LCD_SIZE)
    background.fill(BACKGROUND)
    spacing = LCD_HEIGHT / float(GRID_LINES)
    for k in range(GRID_LINES):
      y = int(round((k + 0.5) * spacing))
      pygame.draw.line(background, GRID, (0, y), (LCD_WIDTH, y))
    return background

  def _text(self, font, text, color):
    """font.render(), remembered: most text is the same from one frame to the next."""
    key = (id(font), text, color)
    surface = self._texts.get(key)
    if surface is None:
      if len(self._texts) > 300:           # changing text (temperatures) would pile up
        self._texts.clear()
      surface = self._texts[key] = font.render(text, True, color)
    return surface

  def _make_labels(self, texts):
    """Handwritten button labels, pre-rendered once per screen."""
    labels = pygame.Surface(LCD_SIZE, pygame.SRCALPHA)
    for text, y in zip(texts, BUTTON_Y):
      if not text:
        continue
      txt = self._text(self._font_label, text, INK)
      rect = txt.get_rect(midright=(LCD_WIDTH - 6, y))
      labels.blit(txt, rect)
      # a little hand-drawn arrow pointing at the button
      ax = LCD_WIDTH - 3
      pygame.draw.line(labels, INK, (ax - 2, y - 3), (ax, y))
      pygame.draw.line(labels, INK, (ax - 2, y + 3), (ax, y))
    return labels

  # ------------------------------------------------------------------- pygame

  _fb = None   # the PiTFT framebuffer; stays None in the simulation, which has a window

  @staticmethod
  def start_pygame():
    if not SIM:
      # SDL 2 cannot open a framebuffer itself: draw off-screen and let
      # framebuffer.py copy each finished frame to the PiTFT (see present()).
      os.environ['SDL_VIDEODRIVER'] = 'dummy'
    # Only what the GUI uses: pygame.init() would also bring up audio and joysticks.
    pygame.display.init()
    pygame.font.init()
    pygame.display.set_mode(LCD_SIZE)
    if SIM:
      pygame.display.set_caption('silvia-pi SIM  [Up/Down: temp  B: boost  Space: on/off (hold: timer menu)  S: screenshot]')
    else:
      from framebuffer import Framebuffer
      Chart._fb = Framebuffer.detect(LCD_SIZE)

  @staticmethod
  def stop_pygame():
    if Chart._fb is not None:
      Chart._fb.close()
      Chart._fb = None
    pygame.quit()

  @staticmethod
  def present(screen):
    """Show the finished frame: on the PiTFT, or in the simulation window."""
    if Chart._fb is not None:
      Chart._fb.show(screen)
    else:
      pygame.display.flip()

  # --------------------------------------------------------------------- data

  def set_data(self, data):
    self._data = data

  def add_temp(self, temp=None):
    """Take one sample of the shared state (temp overrides its temperature) and draw a frame."""
    self._state = self._shared.copy()
    if temp is None:
      temp = self._state['temp']
    else:
      self._state['temp'] = temp
    self._data.append(temp)
    self._target.append(self._state['settemp'])
    self._duty.append(max(0.0, min(100.0, float(self._state.get('duty') or 0.0))))
    self._shots.append(bool(self._state.get('shot')))
    if len(self._duty) > self._len:
      del self._duty[0]
      del self._shots[0]
    for _, key, _ in PID_TERMS:
      hist = self._terms[key]
      hist.append(max(-PID_CLIP, min(PID_CLIP, float(self._state.get(key) or 0.0))))
      if len(hist) > self._len:
        del hist[0]
    if len(self._data) > self._len:
      del self._data[0]
      del self._target[0]
    self._samples += 1
    self.plot()

  def _update_range(self):
    lo = min(self._data + self._target) - 3
    hi = max(self._data + self._target) + 3
    step = _nice_step(hi - lo)
    lo = math.floor(lo / step) * step
    hi = math.ceil(hi / step) * step
    if self._lo is None:
      self._lo, self._hi = lo, hi
    else:
      # Ease towards the new range so the chart doesn't jump.
      self._lo += (lo - self._lo) * 0.25
      self._hi += (hi - self._hi) * 0.25
    return _nice_step(self._hi - self._lo)

  def _y(self, temp):
    span = max(self._hi - self._lo, 0.1)
    return int(round((LCD_HEIGHT - 1) * (1 - (temp - self._lo) / span)))

  # ------------------------------------------------------------------ drawing

  def plot(self):
    screen = pygame.display.get_surface()
    if self._state.get('wifi'):
      self._draw_wifi(screen)
      self.present(screen)
      return
    if self._state.get('menu') is not None:
      if self._state.get('tuning_menu') is not None:
        self._draw_tuning(screen)
      else:
        self._draw_menu(screen)
      self.present(screen)
      return
    step = self._update_range()

    screen.blit(self._background, (0, 0))
    self._draw_grid(screen, step)
    self._draw_heat(screen)      # first, so everything else is drawn over it
    self._draw_terms(screen)
    self._draw_target(screen)
    self._draw_trace(screen)
    self._draw_stamp(screen)
    self._draw_steam(screen)
    self._draw_legend(screen)
    self._draw_fault(screen)
    recording = bool(self._state.get('recording'))
    screen.blit(self._labels[(bool(self._state['on']), recording)], (0, 0))
    if recording:
      rec = self._text(self._font_small, 'rec', RED_INK)
      screen.blit(rec, rec.get_rect(bottomright=(PEN_X - 6, LCD_HEIGHT - 4)))
    self._draw_pen(screen)
    self.present(screen)

  def _draw_grid(self, screen, step):
    """The temperature scale: a number and a short tick every `step` degrees.

    The background's lines are fixed and so not tied to the scale; the ticks
    are what the numbers refer to.
    """
    v = math.ceil(self._lo / float(step)) * step
    while v <= self._hi:
      y = self._y(v)
      pygame.draw.line(screen, INK_SOFT, (0, y), (3, y))
      txt = self._text(self._font_small, '%g' % v, INK_SOFT)
      screen.blit(txt, (6, y - txt.get_height() + 2))
      v += step

  def _draw_terms(self, screen):
    """P, I, D and output as pale lines on their own shared scale (zero always in range)."""
    values = [v for hist in self._terms.values() for v in hist]
    lo, hi = min(0.0, min(values)), max(0.0, max(values))
    pad = max((hi - lo) * 0.1, 1.0)
    lo, hi = lo - pad, hi + pad
    if self._tlo is None:
      self._tlo, self._thi = lo, hi
    else:
      self._tlo += (lo - self._tlo) * 0.25
      self._thi += (hi - self._thi) * 0.25
    span = max(self._thi - self._tlo, 1e-6)
    top, bottom = 12, LCD_HEIGHT - 12

    def y_of(v):
      return int(round(bottom - (bottom - top) * (v - self._tlo) / span))

    for _, key, _ in PID_TERMS:
      hist = self._terms[key]
      pts = [(int(i * self._px_per_sample), y_of(v)) for i, v in enumerate(hist)]
      if len(pts) >= 2:
        pygame.draw.lines(screen, self._term_colors[key], False, pts, 2)

  def _recent_duty(self, i):
    """Average duty (percent) over the HEAT_AVG_SECONDS up to and including sample i."""
    window = self._duty[max(0, i + 1 - self._duty_window):i + 1]
    return sum(window) / len(window)

  def _draw_heat(self, screen):
    """Heater power as a dark red band along the bottom edge, dark orange
    where shot detection was holding full power.

    Its height at each point in time is the average duty over the preceding
    HEAT_AVG_SECONDS: HEAT_BAR_PX at full power, nothing when off, and at
    least one pixel for any power at all so that a low holding duty still shows.
    """
    for i in range(len(self._duty)):
      duty = self._recent_duty(i)
      if duty <= 0.0:
        continue
      height = max(1, int(round(HEAT_BAR_PX * duty / 100.0)))
      x0 = int(i * self._px_per_sample)
      x1 = min(PEN_X, int((i + 1) * self._px_per_sample))
      color = HEAT_ORANGE if self._shots[i] else HEAT_RED
      screen.fill(color, (x0, LCD_HEIGHT - height, max(1, x1 - x0), height))

  def _draw_legend(self, screen):
    """Coloured term names in a row, bottom left, clear of the axis numbers."""
    x = 30
    y = LCD_HEIGHT - 4
    for name, _, color in PID_TERMS:
      pale = tuple(int(c * 0.7 + b * 0.3) for c, b in zip(color, BACKGROUND))
      tag = self._text(self._font_small, name, pale)
      screen.blit(tag, (x, y - tag.get_height()))
      x += tag.get_width() + 10

  def _draw_target(self, screen):
    on = self._state['on']
    color = RED_INK if on else RED_FAINT
    y = self._y(self._target[-1])
    # Ruled by hand: a dashed line with a slight waver.
    x = 0
    while x < PEN_X:
      yy = y + (1 if (x // 24) % 3 == 1 else 0)
      pygame.draw.line(screen, color, (x, yy), (min(x + 9, PEN_X), yy))
      x += 13
    # If the target moved during the visible window, show the old level too.
    for i in range(1, len(self._target)):
      if self._target[i] != self._target[i - 1]:
        x0 = int(i * self._px_per_sample)
        pygame.draw.line(screen, color, (x0, self._y(self._target[i - 1])), (x0, self._y(self._target[i])))

  def _draw_trace(self, screen):
    pts = [(int(i * self._px_per_sample), self._y(t)) for i, t in enumerate(self._data)]
    if len(pts) < 2:
      return
    # A wider grey stroke under a crisp white one softens the stair-steps.
    pygame.draw.lines(screen, TRACE_GLOW, False, pts, 3)
    pygame.draw.lines(screen, INK, False, pts, 1)

  def _draw_stamp(self, screen):
    temp = self._state['temp']
    txt = self._text(self._font_stamp, u'%.1f°' % temp, INK)
    screen.blit(txt, (34, 2))
    # Target in the top right corner, above the button labels.
    sub = self._text(self._font_small, u'cible %.1f°' % self._state['settemp'], RED_INK)
    screen.blit(sub, sub.get_rect(topright=(LCD_WIDTH - 6, 2)))
    if self._state.get('timer_enabled'):
      tmr = self._text(self._font_small, '%s - %s' % (self._state['timer_on'], self._state['timer_off']), INK_SOFT)
      screen.blit(tmr, tmr.get_rect(topright=(LCD_WIDTH - 6, 2 + sub.get_height() - 2)))
    if not self._state['on'] and not self._state.get('fault'):   # the fault notice says it instead
      off = self._text(self._font_label, 'machine off', RED_INK)
      screen.blit(off, (36, txt.get_height() - 2))

  def _draw_menu(self, screen):
    """The timer menu: on time, off time, enabled, with the chosen row marked in red."""
    screen.blit(self._background, (0, 0))
    title = self._text(self._font_stamp, 'timer', INK)
    screen.blit(title, (34, 2))
    clock = self._text(self._font_small, 'now %s' % datetime.now().strftime('%H:%M'), INK_SOFT)
    screen.blit(clock, clock.get_rect(topright=(LCD_WIDTH - 6, 2)))
    chosen = self._state['menu']
    for i, (name, key) in enumerate(MENU_ROWS):
      y = 38 + i * 33
      color = RED_INK if i == chosen else INK
      font = self._font_stamp
      if key == 'wifi':
        value = 'press +'
        font = self._font_label
      elif key == 'update':
        value = self._state.get('update_status') or 'press + to run'
        font = self._font_label
      elif key == 'tuning':
        value = 'press +'
        font = self._font_label
      elif key == 'timer_enabled':
        value = 'enabled' if self._state[key] else 'disabled'
      else:
        value = self._state[key]
      screen.blit(self._text(self._font_label, name, INK), (40, y + 8))
      txt = self._text(font, value, color)
      screen.blit(txt, (118, y + (self._font_stamp.get_height() - txt.get_height()) // 2))
      if i == chosen:
        # a hand-drawn arrow at the chosen row
        ay = y + 20
        pygame.draw.line(screen, RED_INK, (12, ay), (30, ay), 2)
        pygame.draw.line(screen, RED_INK, (24, ay - 5), (30, ay), 2)
        pygame.draw.line(screen, RED_INK, (24, ay + 5), (30, ay), 2)
    screen.blit(self._labels_menu, (0, 0))

  def _draw_wifi(self, screen):
    """Wifi setup (wifi.py): how to join the setup network, then how joining the chosen one went."""
    wifi = self._state['wifi']
    stage = wifi.get('stage')
    screen.blit(self._background, (0, 0))
    screen.blit(self._text(self._font_stamp, 'wifi setup', INK), (10, 2))
    label, small = self._font_label, self._font_small

    def line(text, y, font=label, color=INK, x=10):
      screen.blit(self._text(font, text, color), (x, y))

    if stage == 'hotspot':
      line('1. on a phone, join the wifi', 42, small, INK_SOFT)
      line(wifi.get('ssid', ''), 60)
      line('(no password)', 84, small, INK_SOFT)
      line('2. the page should open by itself.', 116, small, INK_SOFT)
      line('if not, open in a browser:', 132, small, INK_SOFT)
      line('http://%s' % wifi.get('address', ''), 150)
      if wifi.get('message'):
        for k, text in enumerate(self._wrap('could not join ' + wifi['message'], small, 240)[:2]):
          line(text, 180 + k * 16, small, RED_INK)
    elif stage == 'joining':
      line('joining', 70, small, INK_SOFT)
      line(wifi.get('ssid', ''), 88)
      line('this takes up to a minute', 130, small, INK_SOFT)
    elif stage == 'done':
      line('connected to', 70, small, INK_SOFT)
      line(wifi.get('ssid', ''), 88)
    elif stage == 'failed':
      for k, text in enumerate(self._wrap(wifi.get('message', 'failed'), label, 290)[:3]):
        line(text, 70 + k * 26, label, RED_INK)
      line('reconnecting as before', 160, small, INK_SOFT)
    elif stage == 'ending':
      line('reconnecting as before...', 88)
    else:
      line('starting the setup network...', 88)
    if stage in ('hotspot', 'starting'):
      screen.blit(self._labels_wifi, (0, 0))

  def _draw_tuning(self, screen):
    """The tuning menu: PID gains and full-power limits, then the reset row (buttons.py)."""
    screen.blit(self._background, (0, 0))
    screen.blit(self._text(self._font_stamp, 'tuning', INK), (34, 2))
    chosen = self._state['tuning_menu']
    values = self._state.get('tuning') or {}
    rows = [(name, u'%g%s' % (values.get(key, 0.0), unit), hint)
            for key, name, _, _, _, unit, hint in buttons.TUNING_FIELDS]
    rows.append(('defaults', self._state.get('tuning_status') or 'press + to reset',
                 'everything above back to its default'))
    for i, (name, value, hint) in enumerate(rows):
      y = 38 + i * 21
      color = RED_INK if i == chosen else INK
      screen.blit(self._text(self._font_label, name, INK if i != chosen else RED_INK), (34, y))
      screen.blit(self._text(self._font_label, value, color), (140, y))
      if i == chosen:
        ay = y + 10
        pygame.draw.line(screen, RED_INK, (10, ay), (26, ay), 2)
        pygame.draw.line(screen, RED_INK, (21, ay - 4), (26, ay), 2)
        pygame.draw.line(screen, RED_INK, (21, ay + 4), (26, ay), 2)
        for k, line in enumerate(self._wrap(hint, self._font_small, 250)[:2]):
          screen.blit(self._text(self._font_small, line, INK_SOFT), (10, 207 + k * 16))
    screen.blit(self._labels_tuning, (0, 0))

  def _draw_steam(self, screen):
    """Boiler above the steam threshold: a jet of steam, beside the temperature."""
    if not self._state.get('steam'):
      return
    cx, y0 = 192, 6          # centre line and top of the icon, between the stamp and the target
    # billowing puffs, back to front: each is a cluster of circles outlined then
    # refilled a little smaller so only the cloud's outer edge is left inked
    puffs = [
      [(cx - 12, y0 + 18, 8), (cx - 6, y0 + 11, 9), (cx + 1, y0 + 17, 7)],
      [(cx + 10, y0 + 10, 8), (cx + 16, y0 + 17, 7)],
      [(cx - 3, y0 + 26, 7), (cx + 5, y0 + 23, 9), (cx + 13, y0 + 27, 7)],
    ]
    for puff in puffs:
      for x, y, r in puff:
        pygame.draw.circle(screen, RED_INK, (x, y), r)
      for x, y, r in puff:
        pygame.draw.circle(screen, BACKGROUND, (x, y), r - 2)
    # the wand's nozzle: three short jets fanning up into the cloud
    base = y0 + 46
    for dx in (-5, 0, 5):
      pygame.draw.line(screen, INK, (cx + 4 + dx, base), (cx + 4 + dx * 2, base - 12), 2)

  def _wrap(self, text, font, width):
    """Greedy word wrap for a pygame font."""
    lines, line = [], ''
    for word in text.split():
      trial = (line + ' ' + word).strip()
      if line and font.size(trial)[0] > width:
        lines.append(line)
        line = word
      else:
        line = trial
    if line:
      lines.append(line)
    return lines

  def _draw_fault(self, screen):
    """Safety latch tripped: a notice across the chart saying why and how to reset."""
    fault = self._state.get('fault')
    if not fault:
      return
    pad = 8
    left, right = 10, PEN_X - 10
    width = right - left
    head = self._text(self._font_label, 'FAULT - heating disabled', RED_INK)
    reason = [self._text(self._font_small, l, INK) for l in self._wrap(fault, self._font_small, width - 2 * pad)]
    reset = [self._text(self._font_small, l, RED_INK)
             for l in self._wrap('press on to reset and start heating again', self._font_small, width - 2 * pad)]
    gap = 3
    height = 2 * pad + head.get_height() + gap + sum(r.get_height() for r in reason) + gap + sum(r.get_height() for r in reset)
    top = (LCD_HEIGHT - height) // 2 + 6   # a touch below centre: the stamp owns the top left

    # A nearly opaque panel behind the text so the notice reads over the traces.
    box = pygame.Surface((width, height), pygame.SRCALPHA)
    box.fill(BACKGROUND + (225,))
    screen.blit(box, (left, top))
    pygame.draw.rect(screen, RED_INK, (left, top, width, height), 2)
    pygame.draw.rect(screen, RED_INK, (left + 3, top + 3, width - 6, height - 6), 1)

    y = top + pad
    screen.blit(head, (left + pad, y))
    y += head.get_height() + gap
    for r in reason:
      screen.blit(r, (left + pad, y))
      y += r.get_height()
    y += gap
    for r in reset:
      screen.blit(r, (left + pad, y))
      y += r.get_height()

  def _draw_pen(self, screen):
    """Only the last stretch of a long needle is on screen; it tapers to the nib."""
    tip = (PEN_X, self._y(self._data[-1]))
    px, py = PEN_PIVOT
    dx, dy = tip[0] - px, tip[1] - py
    length = math.hypot(dx, dy)
    ux, uy = dx / length, dy / length          # unit vector pivot -> tip
    nx, ny = -uy, ux                            # perpendicular
    w_far, w_tip = 7.0, 1.2                     # half-widths at the (off-screen) hinge and nib

    def quad(shift_x=0, shift_y=0):
      return [(int(px + nx * w_far + shift_x), int(py + ny * w_far + shift_y)),
              (int(tip[0] + nx * w_tip + shift_x), int(tip[1] + ny * w_tip + shift_y)),
              (int(tip[0] - nx * w_tip + shift_x), int(tip[1] - ny * w_tip + shift_y)),
              (int(px - nx * w_far + shift_x), int(py - ny * w_far + shift_y))]

    pygame.draw.polygon(screen, STEEL_DARK, quad())
    # highlight along one edge of the body
    inner = [(int(px + nx * (w_far - 2)), int(py + ny * (w_far - 2))),
             (int(tip[0] + nx * 0.4), int(tip[1] + ny * 0.4)),
             (int(tip[0] - nx * 0.4), int(tip[1] - ny * 0.4)),
             (int(px - nx * (w_far - 4)), int(py - ny * (w_far - 4)))]
    pygame.draw.polygon(screen, STEEL, inner)
    pygame.draw.line(screen, STEEL_LIGHT,
                     (int(px + nx * (w_far - 3)), int(py + ny * (w_far - 3))),
                     (int(tip[0] + nx * 0.5), int(tip[1] + ny * 0.5)), 1)
    # Nib: a white point where the trace is being drawn.
    pygame.draw.circle(screen, INK, tip, 2)
    if self._recent_duty(len(self._duty) - 1) > 0.0:   # heating: a red bead beside the nib
      pygame.draw.circle(screen, RED_INK, (tip[0] + 3, tip[1] - 3), 1)

  # ------------------------------------------------------------------- loop

  def handle_sim_key(self, key):
    """Keyboard stand-ins for the 4 PiTFT buttons when running off the Pi."""
    actions = {
      pygame.K_UP: buttons.increase,
      pygame.K_DOWN: buttons.decrease,
      pygame.K_b: buttons.boost,
    }
    if key in actions:
      actions[key](self._shared)
    elif key == pygame.K_s:
      self.screenshot('sim-screenshot.png')

  def screenshot(self, path):
    pygame.image.save(pygame.display.get_surface(), path)
    logger.info('Screenshot saved to %s', path)

  def run(self):
    crashed = False
    # SIM only: SILVIA_SIM_SCREENSHOT=<file> saves the screen after
    # SILVIA_SIM_SCREENSHOT_DELAY seconds (default 20).
    auto_shot = os.environ.get('SILVIA_SIM_SCREENSHOT') if SIM else None
    auto_shot_at = time.time() + float(os.environ.get('SILVIA_SIM_SCREENSHOT_DELAY', 20))
    period = self._refresh_rate
    frames, busy, worst, report_at = 0, 0.0, 0.0, 100   # how long frames take, for the log
    try:
      while not crashed:
        started = time.time()
        if auto_shot and time.time() > auto_shot_at:
          self.screenshot(auto_shot)
          auto_shot = None
        self.add_temp()
        for event in pygame.event.get():
          if event.type == pygame.QUIT:
            crashed = True
          elif SIM and event.type == pygame.KEYDOWN:
            if event.key == pygame.K_SPACE:
              self._power_down = time.time()
            else:
              self.handle_sim_key(event.key)
          elif SIM and event.type == pygame.KEYUP and event.key == pygame.K_SPACE:
            self._power_down = None
            buttons.power_released(self._shared)
        # SIM: the space bar held for HOLD_SECONDS acts like holding the power button
        if self._power_down is not None and time.time() - self._power_down >= buttons.HOLD_SECONDS:
          self._power_down = None
          buttons.power_held(self._shared)
        # Keep a steady frame period whatever the drawing took, but always give
        # up a good part of it: this process shares one core with the heater's
        # timing loop on a Pi Zero and must not crowd it out.
        took = time.time() - started
        frames += 1
        busy += took
        worst = max(worst, took)
        if frames >= report_at:
          logger.info('Frames take %.0f ms on average, %.0f ms at worst (one every %.0f ms asked for)',
                      1000 * busy / frames, 1000 * worst, 1000 * period)
          frames, busy, worst = 0, 0.0, 0.0
          report_at = int(3600 / period)     # first report early, then hourly
        time.sleep(max(period - took, period * 0.3))
    except Exception:
      logger.exception('GUI loop crashed')
    except KeyboardInterrupt:
      logger.info('User interrupted process, exiting GUI')
    logger.info('GUI exiting run() loop')
