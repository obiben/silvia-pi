#### Archived
This project is no longer in active development. This machine has passed into the hands of my brother and has been replaced by an Appartmento.

#### TODO
* Re-include web interface and make it a config whether or not to use it
* Make a F/C switch

# silvia-pi
A Raspberry Pi modification to the Rancilio Silvia Espresso Machine implementing PID temperature control.

This is based on http://github.com/brycesub/silvia-pi and adapted to graph current and target temperatures on a PiTFT28 fitted above the steam valve.
#### UI
Target temp can be controlled via buttons. Bottom button dims the led backlight and turns off heating.
Holding the bottom button for a second opens the timer menu, where the machine can be set to turn
itself on and off at fixed times: up/down move the chosen time by 15 minutes, the boost button
moves between the on time, the off time and the enabled switch, and the bottom button saves and exits.
The menu's last row, update, pulls the latest code with git and restarts the service when the up
button is pressed on it.
![Machine with LCD](media/screen_plexi_copper.jpg?raw=true "LCD Display")

#### Hardware
* Raspberry Pi 2
  * $35 - http://www.amazon.com/Raspberry-Pi-Model-Project-Board/dp/B00T2U7R7I
  * $5 - Raspberry Pi Zero should work too
* PiTFT 2.8"
  * $45 Capacitive https://www.adafruit.com/product/2423
  * $35 Resistive https://www.adafruit.com/product/2298
* Power Adapter
  * Any Micro USB 5v / 2A supply will do, the longer the cable the better
  * $9 - http://www.amazon.com/CanaKit-Raspberry-Supply-Adapter-Charger/dp/B00GF9T3I0
* Micro SD Card
  * 4GB minimum, 8GB Class 10 recommended
  * $7 - http://www.amazon.com/Samsung-Class-Adapter-MB-MP16DA-AM/dp/B00IVPU7KE
* Solid State Relay - For switching on and off the heating element
  * $10 - https://www.sparkfun.com/products/13015
* Thermocouple Amplifier - For interfacing between the Raspberry Pi and Thermocouple temperature probe
  * $15 - https://www.sparkfun.com/products/13266
* Type K Thermocouple - For accurate temperature measurement
  * $15 - http://www.auberins.com/index.php?main_page=product_info&cPath=20_3&products_id=307
* Ribbon Cable - For connecting everything together
  * $7 - http://www.amazon.com/Veewon-Flexible-Multicolored-Female-Breadboard/dp/B00N7XX4XM
    * Female to Female if using the Raspberry Pi 2
  * $5 - http://www.amazon.com/uxcell-Width-Colorful-Flexible-Ribbon/dp/B00BWFY6JI
    * Bare wire if using the Raspberry Pi Zero
* 14 gauge wire - For connecting the A/C side of the relay to the circuit
  * $5 - Hardware Store / Scrap
    * Don't skimp here.  Remember this wire will be in close proximit to a ~240*F boiler

#### Hardware Installation
[Installation Instructions / Pictures](http://imgur.com/a/3WLVt)

#### Circuit Diagram
High-level circuit diagram:

![Circuit Diagram](media/circuit.png?raw=true "Circuit Diagram")

#### Software
* OS - Raspberry Pi OS Lite (32-bit on a Pi Zero or Pi 2), written with Raspberry Pi Imager
  * https://www.raspberrypi.com/software/

Install it and configure Wi-Fi and timezone (Imager can do both before the first boot).

#### Display
The GUI needs no SDL framebuffer driver, so it runs with pygame 1.9 or 2. On the Pi it draws
off-screen and `framebuffer.py` copies each frame to the PiTFT's framebuffer. The device is the
one whose resolution is 320x240, else `/dev/fb1`; set `SILVIA_FBDEV=/dev/fbN` in the service to
force one. The log lists the framebuffers it found at start-up.

#### Power loss
The machine is usually switched off by cutting its power, so:
* Settings are saved by writing a new file and renaming it over `conf.json`: a power cut leaves
  the old settings or the new ones, never a half-written file. A missing or damaged file is
  ignored and the defaults are used.
* The service writes only to `/var/lib/silvia-pi` (`SILVIA_DATA_DIR`): the saved `conf.json`
  and `logs/`. The checkout is only read; its `conf.json` is the starting point until
  something is saved. Without `SILVIA_DATA_DIR`, as on a desktop, both stay in the checkout.
* If that directory cannot be written, the controller keeps running: it logs to the journal and
  setting changes last until the next restart.

That leaves the system free to be made read-only, with `/var/lib/silvia-pi` on a small partition
of its own, so that a power cut can at worst damage the settings and logs. Two things to know
when doing that: the update entry of the timer menu runs `git pull` in the checkout, so the
checkout has to be somewhere writable for an update to survive a reboot; and the on/off timer
needs the clock, which a Pi only has once the network is up.

#### Shots
A shot is recognised by the temperature falling steadily (about a second after the sensor first
sees the cold water) and the heater goes to full power. It stays there after the fall stops, until
the boiler is back within the shot gap (10 degrees C under the target by default), then the PID
finishes the climb: a smaller gap recovers faster but risks overshooting. The heater bar along the
bottom of the chart is dark orange, instead of dark red, while this holds full power.

#### Wifi
To put the machine on another wifi network, hold the bottom button, go down to the wifi row and
press +. The machine becomes a small network of its own and the screen shows its name
(`silvia-setup`, open, no password) and an address. Join that network on a phone: the setup page
should open by itself (as on a hotel wifi); otherwise open the address in its browser. Pick your network and type its password. The machine then joins it and says so; if
it cannot, the setup network comes back for another try. The bottom button cancels, as do 10
minutes without success, and the machine reconnects as before. Heating carries on throughout.
Needs the `dnsmasq-base` package (installed by `setup.sh`). 2.4 GHz networks only on a Pi Zero W.

Without a phone: put a file named `wifi.txt` on the SD card's boot partition (the one a PC shows)
with two lines, `ssid=Your network` and `password=its password`. It is applied at the next start
and deleted; `wifi-result.txt` beside it says how it went. The network is remembered even if it
is not in range at that moment.

Either way the network is saved as a NetworkManager profile named `silvia-<network>`, preferred
over other known networks; `nmcli connection show` lists them and `nmcli connection delete` removes one.

#### Tuning menu
In the timer menu, the tuning row (press + on it) opens a second menu with the P, I, D and S gains,
the windup limit, the shot gap and the start gap (warming up: full power until this far under the
target, 15 by default). + and - change the chosen value, which applies at once; save writes them
to `conf.json` and returns to the chart. The last row puts them all back to their defaults.

#### Recording for tuning
`sudo make record` starts writing every PID sample (raw and averaged temperature, target, the
P, I, D and S terms, the output and the duty actually applied) to a CSV file in
`/var/lib/silvia-pi/recordings/`; `sudo make record-stop` ends it. The screen shows `rec`, and
the boost button reads `mark`: it then flags that moment in the file (press it as the pump
starts) instead of boosting. A recording stops by itself after 30 minutes. See `recorder.py`.

#### silvia-pi Software Installation Instructions

With Raspberry Pi OS Lite installed, Wi-Fi configured and the PiTFT set up as a framebuffer,
execute on the pi bash shell:
````
sudo apt-get -y install git
git clone https://github.com/obiben/silvia-pi.git ~/silvia-pi
sudo ~/silvia-pi/setup.sh
````
`setup.sh` installs the Python libraries from the OS packages (see `requirements.txt` for the
list), then installs silvia-pi as a systemd service that starts on every boot, wherever the
checkout is. `make status`, `make logs` and `sudo make restart` manage it afterwards.

