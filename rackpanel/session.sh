#!/bin/sh
# X session: no screensaver/DPMS (backlight is handled by rackpanel itself)
xset -dpms; xset s off; xset s noblank
exec /usr/bin/python3 /opt/rackpanel/rackpanel.py
