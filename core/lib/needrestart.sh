#!/bin/sh
# needrestart selects an executable by exact systemd unit name.
exec /usr/bin/python3 -I /etc/lsctl/lib/package_drain.py needrestart "${0##*/}"
