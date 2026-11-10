"""Capture the board's serial log non-interactively.

Usage: python tools/serial_log.py [--port COM4] [--seconds 20] [--reset]
--reset pulses EN via RTS (with IO0 held high) so the log starts from boot.
"""
import argparse
import sys
import time

import serial


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", default="COM4")
    ap.add_argument("--baud", type=int, default=115200)
    ap.add_argument("--seconds", type=float, default=20)
    ap.add_argument("--reset", action="store_true")
    args = ap.parse_args()

    with serial.Serial(args.port, args.baud, timeout=0.2) as ser:
        if args.reset:
            ser.dtr = False      # IO0 high: normal boot, not download mode
            ser.rts = True       # EN low
            time.sleep(0.1)
            ser.rts = False
        end = time.time() + args.seconds
        while time.time() < end:
            data = ser.read(4096)
            if data:
                sys.stdout.write(data.decode("utf-8", errors="replace"))
                sys.stdout.flush()


if __name__ == "__main__":
    main()
