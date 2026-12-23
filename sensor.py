import sys
from time import sleep, time
from math import isnan
from simulation import SIM
import PID as PID
from config import config as conf
from recorder import Recorder

import logging
logger = logging.getLogger('silvia.sensor')

def c_to_f(c):
  return c * 9.0 / 5.0 + 32.0

def f_to_c(f):
  return (f-32) * 5. / 9.

class Sensor(object):
  def __init__(self, state):
    if SIM:
      from fake_sensor import FakeSensor
      self._sensor = FakeSensor(state)
    else:
      from max31865 import max31865
      self._sensor = max31865(conf.CS, conf.MISO, conf.MOSI, conf.SCK)
    self._state = state
    self._pid = PID.PID(conf.Pc, conf.Ic, conf.Dc, conf.Sc)
    self._pid.SetPoint = self._state['settemp']
    self._pid.setSampleTime(conf.sample_time)
    self._pid.setWindup(conf.windup)

    self._nan_count = 0
    self._outlier_count = 0
    self._last_good = None   # last accepted reading, in C
    self._flat_value = None  # flatline detector: identical readings for too long
    self._flat_since = 0
    self._i=0
    self._pidhist = [0.,0.,0.,0.,0.,0.,0.,0.,0.,0.]
    self._avgpid = 0.
    self._temphist = [0.,0.,0.,0.,0.]
    self._avgtemp = 0.
    self._lastsettemp = state['settemp']
    self._lasttime = time()
    self._sleeptime = 0
    self._recorder = Recorder(state)   # writes a CSV for tuning while switched on (see recorder.py)
    self._tuning = None      # the state['tuning'] last applied, see update_tuning()
    self._recent = []        # (time, reading in C) of the last SHOT_WINDOW readings
    self._rate = 0.0         # their slope in C per second, negative when cooling
    self._falling = 0        # consecutive readings with the rate beyond SHOT_RATE
    self._shot = False       # a shot is being pulled or recovered from: full power
    self._shot_since = 0     # when it was detected
    self._recovering = False # the fall has stopped, climbing back to within the recovery gap

  def run(self, verbose=False):
    logger.info('PID loop started')
    while True:
      tempc = self._sensor.readTemp()
      if not self.validate_temp(tempc):
        if verbose:
          print('Invalid temp: {}'.format(tempc))
        continue

      if self._i == 0:
        self._temphist = [tempc for x in range(len(self._temphist))]

      temp = self.convert_if_needed(tempc)
      self.update_temp_hist_and_average(temp)
      self.update_target_temp()
      self.update_tuning()
      self.update_pid()
      self.update_shot(time(), tempc)
      self.update_state(temp)
      self._recorder.sample(lambda: dict(
        raw=float(temp), avg=float(self._avgtemp), target=float(self._lastsettemp),
        rate=float(self._rate), shot=int(self._shot),
        p=float(self._pid.PTerm), i=float(self._pid.ITerm * conf.Ic), d=float(self._pid.DTerm * conf.Dc),
        s=float(min(self._pid.STerm, 999.0)), output=float(min(self._pid.output, 999.0))))

      if verbose:
        print(self._state)
      self.sleep()

  MAX_NAN = 1000           # consecutive NaN/zero readings before giving up on the sensor
  MAX_OUTLIERS = 100       # consecutive outliers before latching a fault
  OUTLIER_DELTA = 15.0     # degC jump from the last accepted reading that cannot be real
  INVALID_BEFORE_ZERO = 5  # consecutive invalid readings before the PID output is zeroed
  FLATLINE_SECONDS = 60    # bit-identical readings for this long = stuck sensor (a live PT100 always wanders)

  # Shot detection. Brewing pulls cold water into the boiler and the reading starts
  # a steady fall that holding temperature never shows. Waiting for the PID to see
  # a large error costs seconds, so the *rate* of fall is watched instead and the
  # heater goes to full power as soon as the fall is unmistakable.
  # From a recording of a shot on this machine (README, "Recording for tuning"):
  # at rest the rate stays within +-0.04 C/s; a shot passes -0.06 about 2 s after
  # the sensor first moves (which is itself ~6 s after the pump starts) and
  # reaches -0.6 C/s. The PID alone got to full power 6.7 s later than that.
  SHOT_WINDOW = 6          # readings the rate is measured over (~1.8 s)
  SHOT_RATE = -0.06        # C/s: falling faster than this, twice in a row, is a shot
  SHOT_RELEASE = -0.02     # C/s: slower than this and the fall is over
  # Once the fall is over the PID would ask for well under half power, however
  # far below the target the boiler is, and take minutes to come back. So full
  # power is kept until the reading is within conf.shot_recovery_gap degrees C
  # of the target (a setting, see config.py), and only then does the PID take over.
  SHOT_MAX_SECONDS = 180   # full power for a shot never lasts longer than this
  SHOT_MAX_ABOVE = 0.3     # C: no shot while this far above the target (cooling down from steam)
  SHOT_GAP_SECONDS = 2.0   # readings further apart than this cannot be compared: start over

  def _fault(self, reason):
    if self._state.get('fault'):
      return
    logger.error('FAULT, heating disabled until toggled back on: %s', reason)
    self._state['fault'] = reason
    self._state['on'] = False
    self._state['pidval'] = 0
    self._state['avgpid'] = 0

  def check_flatline(self, tempc):
    now = time()
    if tempc != self._flat_value:
      self._flat_value, self._flat_since = tempc, now
    elif now - self._flat_since >= self.FLATLINE_SECONDS:
      self._fault('sensor reading frozen at %.2f for %.0f s' % (tempc, now - self._flat_since))

  def _invalid(self):
    """Called for every rejected reading: don't leave a stale PID output driving the relay."""
    if self._nan_count + self._outlier_count >= self.INVALID_BEFORE_ZERO:
      self._state['pidval'] = 0
      self._state['avgpid'] = 0

  def validate_temp(self, tempc):
    if isnan(tempc) or tempc == 0.0:
      self._nan_count += 1
      self._invalid()
      if self._nan_count > self.MAX_NAN:
        self._state['on'] = False
        logger.error('%d consecutive NaN/zero readings from sensor', self.MAX_NAN)
        raise Exception('%d consecutive NaN/zero readings from sensor' % self.MAX_NAN)
      return False

    # A real boiler cannot jump 15 degrees between two readings: reject it.
    # Compared against the last *accepted* reading, so outliers can't poison the reference.
    if self._last_good is not None and abs(tempc - self._last_good) > self.OUTLIER_DELTA:
      self._outlier_count += 1
      self._invalid()
      logger.info('Outlier rejected: %.2f (last good %.2f)', tempc, self._last_good)
      if self._outlier_count > self.MAX_OUTLIERS:
        self._fault('%d consecutive outliers from sensor' % self.MAX_OUTLIERS)
      return False

    self._outlier_count = 0
    self._nan_count = 0
    self._last_good = tempc
    self.check_flatline(tempc)
    return True

  def convert_if_needed(self, tempc):
    if conf.celsius:
      temp = tempc
    else:
      temp = c_to_f(tempc)
    return temp

  def update_temp_hist_and_average(self, temp):
    self._temphist[self._i % len(self._temphist)] = temp
    self._avgtemp = sum(self._temphist)/float(len(self._temphist))

  def update_target_temp(self):
    if self._state['settemp'] != self._lastsettemp:
      self._pid.SetPoint = self._state['settemp']
      self._lastsettemp = self._state['settemp']

  def update_tuning(self):
    """Follow the tuning menu (buttons.py): it runs in another process and publishes
    the gains and full-power limits in state['tuning'], replaced on every change."""
    tuning = self._state.get('tuning')
    if not tuning or tuning == self._tuning:
      return
    for key, value in tuning.items():
      setattr(conf, key, value)
    self._pid.setKp(conf.Pc)
    self._pid.setKi(conf.Ic)
    self._pid.setKd(conf.Dc)
    self._pid.setKs(conf.Sc)
    self._pid.setWindup(conf.windup)
    if self._tuning is not None:
      logger.info('Tuning now P=%g I=%g D=%g S=%g windup=%g, shot gap %g, start gap %g', conf.Pc, conf.Ic,
                  conf.Dc, conf.Sc, conf.windup, conf.shot_recovery_gap, conf.startup_boost_gap)
    self._tuning = dict(tuning)

  def update_pid(self):
    integral = self._pid.ITerm
    self._pid.update(self._avgtemp)
    if self._shot:
      # The PID is not in charge during a shot, and the large error would only
      # wind its integral up and push the temperature past the target afterwards.
      self._pid.output -= self._pid.Ki * (self._pid.ITerm - integral)
      self._pid.ITerm = integral
    hist_length = len(self._pidhist)
    self._pidhist[self._i % hist_length] = self._pid.output
    self._avgpid = sum(self._pidhist) / hist_length

  def update_shot(self, now, tempc):
    """Track the rate of fall and decide whether a shot is being pulled (see SHOT_* above)."""
    if self._recent and now - self._recent[-1][0] > self.SHOT_GAP_SECONDS:
      self._recent = []
    self._recent.append((now, tempc))
    del self._recent[:-self.SHOT_WINDOW]
    if len(self._recent) < self.SHOT_WINDOW:
      self._rate, self._falling = 0.0, 0
    else:
      # least-squares slope through the window: steadier than a two-point difference
      n = float(len(self._recent))
      mt = sum(t for t, _ in self._recent) / n
      mv = sum(v for _, v in self._recent) / n
      spread = sum((t - mt) ** 2 for t, _ in self._recent)
      self._rate = sum((t - mt) * (v - mv) for t, v in self._recent) / spread if spread > 0 else 0.0
      self._falling = self._falling + 1 if self._rate < self.SHOT_RATE else 0

    target = self._lastsettemp if conf.celsius else f_to_c(self._lastsettemp)
    above = tempc - target
    try:
      gap = max(0.0, float(getattr(conf, 'shot_recovery_gap', 10.0)))
    except (TypeError, ValueError):
      gap = 10.0
    if self._shot:
      fall_over = self._rate > self.SHOT_RELEASE
      if fall_over and not self._recovering and above < -gap:
        self._recovering = True
        logger.info('Fall stopped at %.1f C: full power until %.1f C', tempc, target - gap)
      timed_out = now - self._shot_since > self.SHOT_MAX_SECONDS
      if (fall_over and above >= -gap) or above > self.SHOT_MAX_ABOVE or timed_out:
        self._shot = False
        self._recovering = False
        self._state['shot'] = False
        logger.info('Shot over at %.1f C (rate %.2f C/s)%s, back to the PID', tempc, self._rate,
                    ' after the time limit' if timed_out else '')
    elif self._falling >= 2 and above <= self.SHOT_MAX_ABOVE:
      self._shot = True
      self._shot_since = now
      self._recovering = False
      self._state['shot'] = True
      logger.info('Shot detected at %.1f C (falling %.2f C/s): full power', tempc, -self._rate)

  def update_state(self, temp):
    self._state['i'] = self._i
    self._state['temp'] = round(temp, 2)
    self._state['avgtemp'] = round(self._avgtemp, 2)
    self._state['last_update'] = time()   # heat.py withholds heat if this goes stale
    diff = self._lastsettemp - self._avgtemp

    # Be aggressive on machine startup, and while a shot is being pulled
    if diff > float(getattr(conf, 'startup_boost_gap', 15.0)) or self._shot:
      self._state['boost'] = time() + 1

    # And no need for a PID to tell me whether or not to heat up 1 degree passed our target
    if temp == 0.0:  # sensor dead
      self._state['pidval'] = 0
      self._state['avgpid'] = 0
    elif diff <= -1:
      self._state['pidval'] = 0
      self._state['avgpid'] = 0
    else:
      self._state['pidval'] = min(round(self._pid.output, 2), 999.0)  #formatting matters
      self._state['avgpid'] = round(self._avgpid, 2)

    self._state['pterm'] = round(self._pid.PTerm, 2)
    self._state['iterm'] = round(self._pid.ITerm * conf.Ic, 2)
    self._state['dterm'] = round(self._pid.DTerm * conf.Dc, 2)
    self._state['sterm'] = min(round(self._pid.STerm, 2), 999.0)  # Also a question of formatting

  def sleep(self):
    sleeptime = max(self._lasttime+conf.sample_time-time(), 0)
    sleep(sleeptime)
    self._i += 1
    self._lasttime = time()

  def cleanup(self):
    self._pid.clear()
    # Make sure heating stops if there was a problem
    self._state['pidval'] = 0
    self._state['avgpid'] = 0


if __name__ == "__main__":
  pid = Sensor({ 'settemp': conf.set_temp })
  pid.run(verbose=True)
