#!/bin/sh
pgrep -u "$(id -u)" -f "^/usr/bin/python3 /home/yang/log-relay/relay.py$" >/dev/null && exit 0
exec nohup /usr/bin/python3 /home/yang/log-relay/relay.py >>/home/yang/log-relay/relay.log 2>&1 &
