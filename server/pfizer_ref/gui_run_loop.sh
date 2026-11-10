#!/bin/bash

# Spawn gui.py ONLY if gui.py is not running (meaning that it crashed)
while true; do
    # Launch new instance if gui.py is not running
    if ! pgrep -f gui.py > /dev/null; then
        sleep 5
        echo "gui.py is not running, launching new instance"
        python3 /home/$USERNAME/pfizer-server/gui.py
    fi
    sleep 10
done

