#!/bin/sh
# Runs ON the Sonic Pad as root, from the directory with the rackpanel files.
set -e
apt-get install -y --no-install-recommends python3-gi python3-gi-cairo python3-cairo gir1.2-gtk-3.0 \
    xserver-xorg-core xserver-xorg-video-fbdev xserver-xorg-input-libinput xinit x11-xserver-utils fonts-dejavu-core
install -d /opt/rackpanel
install -m 755 rackpanel.py session.sh /opt/rackpanel/
[ -f /etc/rackpanel.json ] || install -m 640 -g sonic rackpanel.json /etc/rackpanel.json
# brightness ioctl device + fb + touch for user sonic
echo 'KERNEL=="disp", MODE="0660", GROUP="video"' > /etc/udev/rules.d/60-sunxi-disp.rules
chgrp video /dev/disp && chmod 660 /dev/disp
usermod -aG video,input,tty sonic
# mDNS: announce workstation + ssh, otherwise HA's DNS (and Guacamole) can't resolve sonicpad.local
sed -i 's/^publish-workstation=no/publish-workstation=yes/' /etc/avahi/avahi-daemon.conf
printf '%s\n' '<?xml version="1.0" standalone='"'"'no'"'"'?>' '<!DOCTYPE service-group SYSTEM "avahi-service.dtd">' \
  '<service-group><name replace-wildcards="yes">%h</name>' \
  '<service><type>_ssh._tcp</type><port>22</port></service></service-group>' > /etc/avahi/services/ssh.service
systemctl restart avahi-daemon
install -m 644 rackpanel.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable rackpanel.service
