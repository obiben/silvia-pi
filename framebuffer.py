"""Push pygame frames straight to a Linux framebuffer such as the PiTFT's.

pygame 1.9 could open /dev/fb1 itself through SDL's fbcon driver (SDL_FBDEV).
SDL 2, which pygame 2 is built on, has no such driver, so on the Pi the GUI
renders into an off-screen surface (SDL_VIDEODRIVER=dummy) and every finished
frame is converted to the panel's pixel format and written to the device here.

The device is picked by SILVIA_FBDEV if set, otherwise the framebuffer whose
resolution matches the LCD, otherwise /dev/fb1 (where the PiTFT usually lands
next to HDMI's fb0).
"""
import glob
import os
import logging

import pygame

logger = logging.getLogger('silvia.fb')

SYSFS_GLOB = '/sys/class/graphics/fb[0-9]*'

# Channel masks per depth: RGB565 (what the PiTFT's fbtft driver uses) and XRGB8888.
MASKS = {
  16: (0xF800, 0x07E0, 0x001F, 0),
  32: (0xFF0000, 0x00FF00, 0x0000FF, 0),
}


def _read(path):
  with open(path) as f:
    return f.read().strip()


def _describe(sysdir):
  """(device path, (width, height), bits per pixel, bytes per line, driver name) of one fb."""
  w, h = [int(x) for x in _read(os.path.join(sysdir, 'virtual_size')).split(',')]
  bpp = int(_read(os.path.join(sysdir, 'bits_per_pixel')))
  try:
    stride = int(_read(os.path.join(sysdir, 'stride')))
  except (IOError, OSError, ValueError):
    stride = w * bpp // 8
  try:
    name = _read(os.path.join(sysdir, 'name'))
  except (IOError, OSError):
    name = '?'
  return '/dev/' + os.path.basename(sysdir), (w, h), bpp, stride, name


class Framebuffer(object):
  def __init__(self, path, size, bpp=16, stride=None):
    if bpp not in MASKS:
      raise RuntimeError('%s is %d bits per pixel; only 16 and 32 are supported' % (path, bpp))
    self.path = path
    self.size = size
    self.bpp = bpp
    self._row = size[0] * bpp // 8             # bytes of pixels per line
    self._stride = stride or self._row         # bytes per line in the device, padding included
    if self._stride < self._row:
      raise RuntimeError('%s: stride %d is shorter than a %d byte row' % (path, self._stride, self._row))
    self._surface = pygame.Surface(size, 0, bpp, MASKS[bpp])
    self._file = open(path, 'r+b', buffering=0)

  @classmethod
  def detect(cls, want_size):
    """Open the framebuffer the LCD is on (see the module docstring for the order)."""
    forced = os.environ.get('SILVIA_FBDEV')
    found = []
    for sysdir in sorted(glob.glob(SYSFS_GLOB)):
      try:
        found.append(_describe(sysdir))
      except (IOError, OSError, ValueError):
        logger.warning('Could not read %s, skipping it', sysdir)
    for fb in found:
      logger.info('Framebuffer %s: %dx%d, %d bpp, stride %d, %s', fb[0], fb[1][0], fb[1][1], fb[2], fb[3], fb[4])

    if forced:
      pick = [fb for fb in found if fb[0] == forced]
    else:
      pick = [fb for fb in found if fb[1] == tuple(want_size)] or [fb for fb in found if fb[0] == '/dev/fb1']
    if not pick:
      raise RuntimeError('No framebuffer for the LCD (%s). Found: %s' % (
        'SILVIA_FBDEV=%s' % forced if forced else 'none is %dx%d and there is no /dev/fb1' % tuple(want_size),
        ', '.join('%s %dx%d' % (fb[0], fb[1][0], fb[1][1]) for fb in found) or 'none'))
    path, size, bpp, stride, name = pick[0]
    if size != tuple(want_size):
      logger.warning('%s is %dx%d, not %dx%d: frames will be scaled (check the rotate= setting of the display overlay)',
                     path, size[0], size[1], want_size[0], want_size[1])
    logger.info('Drawing to %s (%s)', path, name)
    return cls(path, size, bpp, stride)

  def to_bytes(self, surface):
    """The frame in the device's pixel format, one stride-long line after another."""
    if surface.get_size() != self.size:
      surface = pygame.transform.scale(surface, self.size)
    self._surface.blit(surface, (0, 0))
    raw = self._surface.get_buffer().raw
    pitch = self._surface.get_pitch()
    if pitch == self._row == self._stride:
      return raw
    pad = b'\x00' * (self._stride - self._row)
    return b''.join(raw[y * pitch:y * pitch + self._row] + pad for y in range(self.size[1]))

  def show(self, surface):
    self._file.seek(0)
    self._file.write(self.to_bytes(surface))

  def close(self):
    try:
      self._file.close()
    except (IOError, OSError):
      pass
