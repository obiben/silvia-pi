"""Lets the owner put the machine on their own wifi, without a keyboard or SSH.

Two ways in, both ending in a NetworkManager profile for the new network:

  * Setup mode, from the wifi row of the menu. The machine stops being a wifi
    client and becomes a small open network of its own (HOTSPOT_SSID, no
    password: a protected one could not be joined on the Pi Zero W). A phone joins it, opens the address on the
    screen and gets a one-page form: pick a network, type its password. The
    machine then leaves hotspot mode and tries it. If that fails the hotspot
    comes back with the reason, for another try; the bottom button, or
    SETUP_SECONDS without success, ends setup and reconnects as before.

  * A file on the SD card. wifi.txt on the boot partition (the one a PC can
    read) is applied when the service starts and then deleted, as it holds a
    password. The outcome is written next to it in wifi-result.txt.

        ssid=My Network
        password=its password

Everything here runs in threads of the main process (silvia-pi.py), which is
root. The boiler is controlled by other processes and is not affected. The
screen follows state['wifi'], a dict with a 'stage' while setup is running.

Passwords are written to the profile file only (root, mode 600), never to the
log or to a command line that other users of the machine could list. As the
setup network is open, the password typed into the form does cross the air
unencrypted, once, from the phone to the machine a few metres away.

Off the Pi (simulation) NetworkManager is replaced by a stand-in that knows a
few made-up networks and accepts any password not starting with "wrong", and the form is
served on http://127.0.0.1:8088.
"""
import html
import logging
import os
import re
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

from simulation import SIM
from paths import DATA_DIR

logger = logging.getLogger('silvia.wifi')

HOTSPOT_SSID = 'silvia-setup'
HOTSPOT_PROFILE = 'silvia-setup'         # NetworkManager profile of the hotspot; deleted afterwards
PROFILE_PREFIX = 'silvia-'               # profiles made here are named silvia-<network>
PROFILE_DIR = '/etc/NetworkManager/system-connections'
PROFILE_PRIORITY = 20                    # preferred over profiles made elsewhere (default 0)
SETUP_SECONDS = 600                      # setup mode gives up after this long
JOIN_SECONDS = 45                        # time allowed for joining the chosen network
PORT = 8088 if SIM else 80
# While the hotspot is up, every name a phone looks up is answered with the
# machine's own address (NetworkManager's dnsmasq reads this directory). The
# phone's "is this the internet?" test then lands on the form, so the phone shows
# its "sign in to network" page by itself and keeps using the wifi for it,
# instead of sending the browser out over mobile data.
DNS_CATCH_ALL = '/etc/NetworkManager/dnsmasq-shared.d/silvia-setup.conf'
CARD_FILES = ['/boot/firmware/wifi.txt', '/boot/wifi.txt']
if SIM:
  CARD_FILES = [os.path.join(DATA_DIR, 'wifi.txt')]
if os.environ.get('SILVIA_WIFI_FILE'):
  CARD_FILES = [os.environ['SILVIA_WIFI_FILE']]

_lock = threading.Lock()                 # one thing at a time talks to NetworkManager


# ------------------------------------------------------------ NetworkManager

class NetworkManager(object):
  """The handful of nmcli calls needed, each returning (worked, output)."""

  def _run(self, args, timeout=60):
    try:
      p = subprocess.run(['nmcli'] + args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout)
    except subprocess.TimeoutExpired:
      return False, 'nmcli did not answer in %d s' % timeout
    except OSError as e:
      return False, 'could not run nmcli: %s' % e
    return p.returncode == 0, p.stdout.decode('utf-8', 'replace').strip()

  def device(self):
    """Name of the wifi interface."""
    ok, out = self._run(['-t', '-f', 'DEVICE,TYPE', 'device'])
    for line in out.splitlines() if ok else []:
      name, _, kind = line.partition(':')
      if kind == 'wifi':
        return name
    return 'wlan0'

  def scan(self):
    """Networks in range, strongest first: [(ssid, signal 0-100, secured)]."""
    ok, out = self._run(['-t', '-f', 'SSID,SIGNAL,SECURITY', 'device', 'wifi', 'list', '--rescan', 'yes'])
    best = {}
    for line in out.splitlines() if ok else []:
      # -t escapes colons inside values with a backslash
      parts = [p.replace('\\:', ':').replace('\\\\', '\\') for p in re.split(r'(?<!\\):', line)]
      if len(parts) < 3 or not parts[0] or parts[0] == HOTSPOT_SSID:
        continue
      try:
        signal = int(parts[1])
      except ValueError:
        signal = 0
      if parts[0] not in best or signal > best[parts[0]][0]:
        best[parts[0]] = (signal, parts[2] not in ('', '--'))
    return sorted(((s, v[0], v[1]) for s, v in best.items()), key=lambda n: -n[1])

  def _catch_all(self, on):
    try:
      if on:
        os.makedirs(os.path.dirname(DNS_CATCH_ALL), exist_ok=True)
        with open(DNS_CATCH_ALL, 'w') as f:
          f.write('# written by silvia-pi (wifi.py) while wifi setup runs\naddress=/#/10.42.0.1\n')
      elif os.path.exists(DNS_CATCH_ALL):
        os.remove(DNS_CATCH_ALL)
    except (IOError, OSError):
      logger.warning('Could not %s %s', 'write' if on else 'remove', DNS_CATCH_ALL)

  def hotspot_up(self, device):
    """An open access point; "shared" makes NetworkManager hand out addresses on it."""
    self._run(['connection', 'delete', 'id', HOTSPOT_PROFILE])   # a leftover would clash
    self._catch_all(True)
    ok, out = self._run(['connection', 'add', 'type', 'wifi', 'ifname', device, 'con-name', HOTSPOT_PROFILE,
                         'autoconnect', 'no', 'ssid', HOTSPOT_SSID, '802-11-wireless.mode', 'ap',
                         '802-11-wireless.band', 'bg', 'ipv4.method', 'shared',
                         'ipv4.addresses', '10.42.0.1/24', 'ipv6.method', 'disabled'])
    if not ok:
      return ok, out
    return self._run(['connection', 'up', 'id', HOTSPOT_PROFILE])

  def hotspot_again(self):
    return self._run(['connection', 'up', 'id', HOTSPOT_PROFILE])

  def hotspot_down(self, forget=False):
    self._run(['connection', 'down', 'id', HOTSPOT_PROFILE])
    if forget:
      self._run(['connection', 'delete', 'id', HOTSPOT_PROFILE])
      self._catch_all(False)

  def address(self, device):
    ok, out = self._run(['-g', 'IP4.ADDRESS', 'device', 'show', device])
    first = out.splitlines()[0] if ok and out else ''
    return first.split('/')[0] or '10.42.0.1'

  def current(self, device):
    """SSID the machine is connected to, or ''."""
    ok, out = self._run(['-t', '-f', 'GENERAL.CONNECTION', 'device', 'show', device])
    name = out.partition(':')[2].strip() if ok else ''
    return '' if name in ('', '--', HOTSPOT_PROFILE) else name

  def reconnect(self, device):
    """Back to whichever known network is in range."""
    return self._run(['device', 'connect', device], timeout=JOIN_SECONDS + 15)

  def save_profile(self, ssid, password):
    """Write the profile for a network. Returns (profile name, what to do to undo it)."""
    name = profile_name(ssid)
    path = os.path.join(PROFILE_DIR, name + '.nmconnection')
    previous = None
    if os.path.exists(path):
      with open(path, 'rb') as f:
        previous = f.read()
    _write_private(path, profile_text(name, ssid, password).encode('utf-8'))
    self._run(['connection', 'reload'])

    def undo():
      try:
        if previous is None:
          os.remove(path)
        else:
          _write_private(path, previous)
      except OSError:
        logger.exception('Could not put %s back', path)
      self._run(['connection', 'reload'])
    return name, undo

  def join(self, name, device):
    self._run(['device', 'wifi', 'rescan', 'ifname', device])
    time.sleep(4)     # the radio has just left hotspot mode; give the scan a moment
    return self._run(['--wait', str(JOIN_SECONDS), 'connection', 'up', 'id', name, 'ifname', device],
                     timeout=JOIN_SECONDS + 15)


class FakeNetworkManager(object):
  """Simulation: a few made-up networks; any password works unless it starts with 'wrong'."""
  _connected = 'Home'
  _profiles = {}

  def device(self): return 'wlan0'
  def scan(self): return [('Home', 82, True), ('Caf\u00e9 du coin', 61, True), ('Neighbour & Co', 40, True), ('Open Guest', 33, False)]
  def hotspot_up(self, device): FakeNetworkManager._connected = ''; return True, ''
  def hotspot_again(self): return True, ''
  def hotspot_down(self, forget=False): pass
  def address(self, device): return '127.0.0.1:%d' % PORT
  def current(self, device): return FakeNetworkManager._connected
  def reconnect(self, device): FakeNetworkManager._connected = 'Home'; return True, ''

  def save_profile(self, ssid, password):
    name = profile_name(ssid)
    FakeNetworkManager._profiles[name] = (ssid, password)
    return name, lambda: FakeNetworkManager._profiles.pop(name, None)

  def join(self, name, device):
    ssid, password = FakeNetworkManager._profiles[name]
    time.sleep(2)
    if password.startswith('wrong'):
      return False, 'Error: Connection activation failed: Secrets were required, but not provided.'
    FakeNetworkManager._connected = ssid
    return True, ''


def _nm():
  return FakeNetworkManager() if SIM else NetworkManager()


# ------------------------------------------------------------------ profiles

def profile_name(ssid):
  return PROFILE_PREFIX + re.sub(r'[^A-Za-z0-9_.-]', '_', ssid)[:40]


def _keyfile_value(text):
  """Escape a value for a NetworkManager keyfile (GKeyFile rules)."""
  text = text.replace('\\', '\\\\').replace('\n', '\\n').replace('\r', '\\r').replace('\t', '\\t')
  if text.startswith(' '):
    text = '\\s' + text[1:]
  if text.endswith(' '):
    text = text[:-1] + '\\s'
  return text


def profile_text(name, ssid, password):
  lines = ['[connection]', 'id=' + _keyfile_value(name), 'type=wifi', 'autoconnect=true',
           'autoconnect-priority=%d' % PROFILE_PRIORITY, '',
           '[wifi]', 'mode=infrastructure', 'ssid=' + _keyfile_value(ssid), '']
  if password:
    lines += ['[wifi-security]', 'key-mgmt=wpa-psk', 'psk=' + _keyfile_value(password), '']
  lines += ['[ipv4]', 'method=auto', '', '[ipv6]', 'method=auto', '']
  return '\n'.join(lines)


def _write_private(path, data):
  """Write a file only root can read, complete or not at all."""
  tmp = path + '.tmp'
  fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
  try:
    os.write(fd, data)
    os.fsync(fd)
  finally:
    os.close(fd)
  os.replace(tmp, path)


def check(ssid, password):
  """None when the name and password can be used, else what is wrong with them."""
  if not ssid:
    return 'Choose a network or type its name.'
  if len(ssid.encode('utf-8')) > 32 or any(ord(c) < 32 for c in ssid):
    return 'That network name is not valid.'
  if password and not 8 <= len(password) <= 63 and not re.match(r'^[0-9A-Fa-f]{64}$', password):
    return 'A wifi password has 8 to 63 characters.'
  if any(ord(c) < 32 for c in password):
    return 'That password is not valid.'
  return None


def _reason(output):
  """A short reason from nmcli's error text, for the screen and the form."""
  text = output.strip().splitlines()[-1] if output.strip() else 'no answer'
  if 'Secrets were required' in text or 'secrets' in text.lower():
    return 'wrong password?'
  if 'not found' in text.lower() or 'No network with SSID' in text:
    return 'network not found'
  text = re.sub(r'^Error:\s*', '', text)
  return text[:70]


# ---------------------------------------------------------------- setup mode

PAGE = u"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Silvia wifi</title>
<style>
body{font-family:sans-serif;background:#111;color:#eee;margin:0;padding:1.2em;max-width:30em}
h1{font-size:1.4em} label{display:block;margin-top:1em}
select,input{font-size:1.1em;width:100%%;box-sizing:border-box;padding:.5em;margin-top:.3em}
button{font-size:1.1em;margin-top:1.4em;padding:.7em 1.4em}
.msg{background:#5a1d17;padding:.7em;border-radius:.3em} .note{color:#aaa;font-size:.9em}
</style></head><body><h1>Silvia wifi setup</h1>%s</body></html>"""

FORM = u"""%(message)s
<form method="post" action="/">
<label>Network
<select name="ssid">%(options)s<option value="">other (type it below)</option></select></label>
<label>Network name, if not in the list
<input name="other" autocapitalize="none" autocorrect="off" maxlength="32"></label>
<label>Password
<input name="password" type="password" autocapitalize="none" autocorrect="off" maxlength="64"></label>
<label class="note"><input type="checkbox" style="width:auto" onclick="this.form.password.type=this.checked?'text':'password'"> show the password</label>
<button type="submit">Connect</button>
</form>
<p class="note">Only 2.4 GHz networks can be used. Leave the password empty for an open network.</p>"""

SENT = u"""<p>Trying to join <b>%s</b>.</p>
<p>This setup network disappears now: watch the machine's screen. If joining fails, the setup
network comes back and you can try again.</p>"""


class _Handler(BaseHTTPRequestHandler):
  # Phones open connections they then leave idle (and several at once): each is
  # handled in its own thread and dropped after this long without a request.
  timeout = 10

  def log_message(self, *args):       # nothing a request carries belongs in the log
    pass

  def _page(self, body, status=200):
    data = (PAGE % body).encode('utf-8')
    self.send_response(status)
    self.send_header('Content-Type', 'text/html; charset=utf-8')
    self.send_header('Content-Length', str(len(data)))
    self.send_header('Cache-Control', 'no-store')
    self.end_headers()
    self.wfile.write(data)

  def _form(self, message=''):
    options = u''.join(u'<option value="%s">%s%s</option>' % (
      html.escape(ssid, quote=True), html.escape(ssid), u'' if secured else u' (open)')
      for ssid, _, secured in self.server.networks)
    note = u'<p class="msg">%s</p>' % html.escape(message) if message else u''
    self._page(FORM % dict(message=note, options=options))

  def do_GET(self):
    # A phone that has just joined asks for some well-known internet page to see
    # whether it is online. Sending it to the form instead is what makes it offer
    # its "sign in to network" page.
    host = (self.headers.get('Host') or '').strip()
    if host and host != self.server.address:
      self.server.seen.add(self.client_address[0])
      self.send_response(302)
      self.send_header('Location', 'http://%s/' % self.server.address)
      self.send_header('Content-Length', '0')
      self.send_header('Cache-Control', 'no-store')
      self.end_headers()
      return
    self.server.seen.add(self.client_address[0])
    self._form(self.server.message)

  def do_POST(self):
    try:
      length = int(self.headers.get('Content-Length') or 0)
    except ValueError:
      length = 0
    if not 0 < length <= 4096:
      return self._form('That did not arrive properly, please try again.')
    fields = parse_qs(self.rfile.read(length).decode('utf-8', 'replace'), keep_blank_values=True)
    ssid = (fields.get('other', [''])[0].strip() or fields.get('ssid', [''])[0])
    password = fields.get('password', [''])[0]
    problem = check(ssid, password)
    if problem:
      return self._form(problem)
    self.server.submitted = (ssid, password)
    self._page(SENT % html.escape(ssid))


def _show(state, stage, **details):
  state['wifi'] = dict(details, stage=stage)


def _cancelled(state):
  return bool(state.get('wifi_cancel'))


def _serve(state, address, networks, message, deadline):
  """Serve the form until a network is submitted. None on cancel or timeout."""
  try:
    server = ThreadingHTTPServer(('', PORT), _Handler)
  except OSError as e:
    logger.error('Could not serve the wifi form on port %d: %s', PORT, e)
    return None
  server.daemon_threads = True
  server.block_on_close = False       # never wait for a phone's idle connection
  server.networks, server.message, server.submitted = networks, message, None
  server.address = address if SIM or PORT != 80 else address.split(':')[0]
  server.seen = set()
  seen = 0
  thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.2}, name='wifi-form')
  thread.daemon = True
  thread.start()
  try:
    while server.submitted is None:
      if _cancelled(state) or time.time() > deadline:
        return None
      if len(server.seen) != seen:
        seen = len(server.seen)
        logger.info('Wifi setup: the form was asked for by %d device(s)', seen)
      time.sleep(0.2)
    time.sleep(1)       # let the answer reach the phone before the hotspot goes
    return server.submitted
  finally:
    server.shutdown()
    server.server_close()


def _setup(state):
  nm = _nm()
  device = nm.device()
  before = nm.current(device)
  deadline = time.time() + SETUP_SECONDS
  logger.info('Wifi setup started (connected to %s)', before or 'nothing')
  _show(state, 'starting')
  networks = nm.scan()                            # now: the radio cannot scan while it is a hotspot
  ok, out = nm.hotspot_up(device)
  if not ok:
    logger.error('Could not start the setup network: %s', out)
    _show(state, 'failed', message='could not start the setup network')
    nm.hotspot_down(forget=True)
    nm.reconnect(device)
    time.sleep(8)
    return
  address = nm.address(device)
  logger.info('Wifi setup: network "%s" is up, form at http://%s', HOTSPOT_SSID, address)
  message = ''
  try:
    while True:
      _show(state, 'hotspot', ssid=HOTSPOT_SSID, address=address, message=message)
      submitted = _serve(state, address, networks, message and 'Could not join: ' + message, deadline)
      if submitted is None:
        logger.info('Wifi setup %s, reconnecting as before', 'cancelled' if _cancelled(state) else 'timed out')
        _show(state, 'ending')
        nm.hotspot_down(forget=True)
        nm.reconnect(device)
        return
      ssid, wifi_password = submitted
      logger.info('Wifi setup: trying to join "%s"', ssid)
      _show(state, 'joining', ssid=ssid)
      nm.hotspot_down()
      name, undo = nm.save_profile(ssid, wifi_password)
      ok, out = nm.join(name, device)
      if ok:
        logger.info('Wifi setup: connected to "%s"', ssid)
        nm.hotspot_down(forget=True)
        _show(state, 'done', ssid=ssid)
        time.sleep(6)
        return
      undo()
      message = '%s: %s' % (ssid, _reason(out))
      logger.warning('Wifi setup: could not join "%s": %s', ssid, out.replace('\n', ' | '))
      networks = nm.scan() or networks
      ok, out = nm.hotspot_again()
      if not ok:
        logger.error('Could not bring the setup network back: %s', out)
        _show(state, 'failed', message=message)
        nm.hotspot_down(forget=True)
        nm.reconnect(device)
        time.sleep(8)
        return
  except Exception:
    logger.exception('Wifi setup crashed, reconnecting as before')
    nm.hotspot_down(forget=True)
    nm.reconnect(device)


def start_setup(state):
  """Run setup mode in a thread of this process. Does nothing if one is running."""
  def run():
    if not _lock.acquire(False):
      return
    try:
      state['wifi_cancel'] = False
      _setup(state)
    finally:
      state['wifi'] = None
      state['wifi_cancel'] = False
      _lock.release()
  thread = threading.Thread(target=run, name='wifi-setup')
  thread.daemon = True
  thread.start()
  return thread


# ----------------------------------------------------------------- card file

def read_card_file(path):
  """(ssid, password) from a wifi.txt, forgiving about how a PC editor saved it."""
  with open(path, 'rb') as f:
    text = f.read(4096).decode('utf-8-sig', 'replace')
  values = {}
  for line in text.splitlines():
    key, sep, value = line.partition('=')
    if sep and not line.lstrip().startswith('#'):
      values[key.strip().lower()] = value.strip('\r\n')
  ssid = values.get('ssid', '').strip()
  password = values.get('password', values.get('psk', ''))
  return ssid, password


def _result(path, text):
  """Leave the outcome beside wifi.txt, where it can be read on a PC."""
  try:
    with open(os.path.join(os.path.dirname(path), 'wifi-result.txt'), 'w') as f:
      f.write(text + '\r\n')
  except (IOError, OSError):
    logger.warning('Could not write wifi-result.txt')


def apply_card_file():
  """Apply wifi.txt from the boot partition, if there is one. Returns the network name or None."""
  path = next((p for p in CARD_FILES if os.path.isfile(p)), None)
  if path is None:
    return None
  logger.info('Found %s', path)
  try:
    ssid, password = read_card_file(path)
  except (IOError, OSError):
    logger.exception('Could not read %s', path)
    return None
  try:
    os.remove(path)                       # it holds a password: never leave it on the card
  except OSError:
    logger.error('Could not delete %s: delete it by hand, it holds the wifi password', path)
  problem = check(ssid, password)
  if problem:
    logger.error('wifi.txt not used: %s', problem)
    _result(path, 'Not used: %s Expected two lines, ssid=... and password=...' % problem)
    return None
  nm = _nm()
  with _lock:
    device = nm.device()
    name, _ = nm.save_profile(ssid, password)
    ok, out = nm.join(name, device)
  if ok:
    logger.info('wifi.txt: connected to "%s"', ssid)
    _result(path, 'Connected to "%s".' % ssid)
  else:
    # Kept all the same: the network may simply not be in range yet.
    logger.warning('wifi.txt: "%s" saved but not joined: %s', ssid, out.replace('\n', ' | '))
    _result(path, 'Saved "%s" but could not join it now (%s). It will be joined when in range.' % (ssid, _reason(out)))
  return ssid


def start_boot_tasks():
  """At service start, in the background: clear a hotspot left by a power cut, then wifi.txt."""
  def run():
    try:
      if not SIM:
        with _lock:
          NetworkManager().hotspot_down(forget=True)
      apply_card_file()
    except Exception:
      logger.exception('Wifi start-up tasks failed')
  thread = threading.Thread(target=run, name='wifi-boot')
  thread.daemon = True
  thread.start()
  return thread
