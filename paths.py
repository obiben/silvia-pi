"""Where things live.

BASE_DIR is the checkout: code, fonts, artwork and the conf.json holding the
shipped defaults. DATA_DIR is the only place the program writes to: the saved
settings (conf.json) and logs/. It defaults to the checkout, which is what a
desktop run wants; the systemd unit points it at /var/lib/silvia-pi with
SILVIA_DATA_DIR, so the code can sit on a read-only filesystem and the checkout
stays clean for git pull.

No side effects here: nothing is created or imported.
"""
import os

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.abspath(os.environ.get('SILVIA_DATA_DIR') or BASE_DIR)
