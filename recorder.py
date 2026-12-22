"""Records what the controller sees and does, for tuning.

While the file DATA_DIR/record exists, every PID sample is appended as a row
to a CSV file in DATA_DIR/recordings/. Create the file to start, delete it to
stop (sudo make record / sudo make record-stop); each start makes a new CSV.

While recording, the boost button does not boost: it sets the "mark" column
instead, so that the moment the pump is switched on can be flagged without
disturbing what is being measured. state['recording'] tells the rest of the
program, and the chart shows "rec".

Recording stops by itself after MAX_SECONDS, in case it is forgotten, and no
failure in here may ever reach the PID loop: errors are logged and recording
is given up until the next start.
"""
import os
from time import time, strftime
import logging

from paths import DATA_DIR

logger = logging.getLogger('silvia.recorder')

FLAG = os.path.join(DATA_DIR, 'record')
OUT_DIR = os.path.join(DATA_DIR, 'recordings')
MAX_SECONDS = 30 * 60
FLUSH_SECONDS = 1.0

# t: seconds since the recording started.  raw: the sensor reading as taken;
# avg: the 5-reading average the PID works on.  p, i, d, s: each term's share
# of the output, in percent.  output: their sum, before any limit.  pidval: what
# the heat process was asked for.  duty: percent of the cycle the relay was
# closed.  boost / on / steam: the state flags.  mark: 1 on the first row
# after the boost button was pressed.  rate: the fall or rise of the reading in
# C per second; shot: 1 while shot detection holds full power, recovery included (sensor.py).
COLUMNS = ['t', 'clock', 'raw', 'avg', 'target', 'p', 'i', 'd', 's', 'output',
           'pidval', 'duty', 'boost', 'on', 'steam', 'mark', 'rate', 'shot']


class Recorder(object):
  def __init__(self, state):
    self._state = state
    self._file = None
    self._start = 0.0
    self._last_flush = 0.0
    self._last_row = 0.0
    self._gave_up = False      # after an error or the time limit, until the flag is removed
    self._set_recording(False)

  def _set_recording(self, on):
    try:
      if bool(self._state.get('recording')) != on:
        self._state['recording'] = on
    except Exception:
      pass

  def _open(self, now):
    if not os.path.isdir(OUT_DIR):
      os.makedirs(OUT_DIR)
    path = os.path.join(OUT_DIR, 'rec-%s.csv' % strftime('%Y%m%d-%H%M%S'))
    self._file = open(path, 'w')
    self._file.write(','.join(COLUMNS) + '\n')
    self._start = self._last_flush = self._last_row = now
    self._set_recording(True)
    logger.info('Recording to %s', path)

  def _close(self, why):
    if self._file is not None:
      try:
        self._file.close()
      except (IOError, OSError):
        pass
      self._file = None
      logger.info('Recording stopped (%s)', why)
    self._set_recording(False)

  def sample(self, values):
    """Call once per PID sample. `values` is a function returning the controller's
    numbers as a dict (raw, avg, target, p, i, d, s, output, rate, shot); it is only called
    while recording, as are the reads of the shared state."""
    try:
      wanted = os.path.exists(FLAG)
      if not wanted:
        self._gave_up = False
        if self._file is not None:
          self._close('flag removed')
        return
      if self._gave_up:
        return
      now = time()
      if self._file is None:
        self._open(now)
      elif now - self._start > MAX_SECONDS:
        self._gave_up = True
        self._close('%d minute limit' % (MAX_SECONDS // 60))
        return

      row = values()
      state = self._state
      mark = state.get('mark') or 0
      row.update(
        t='%.2f' % (now - self._start),
        clock=strftime('%H:%M:%S'),
        pidval=state.get('pidval'),
        duty=state.get('duty'),
        boost=int(now < (state.get('boost') or 0)),
        on=int(bool(state.get('on'))),
        steam=int(bool(state.get('steam'))),
        mark=int(self._last_row < mark <= now),
      )
      self._last_row = now
      self._file.write(','.join(_cell(row.get(name)) for name in COLUMNS) + '\n')
      if now - self._last_flush >= FLUSH_SECONDS:
        self._file.flush()
        self._last_flush = now
    except Exception:
      logger.exception('Recording failed, giving up until it is started again')
      self._gave_up = True
      self._close('error')


def _cell(value):
  if value is None:
    return ''
  if isinstance(value, float):
    return '%.3f' % value
  return str(value)
