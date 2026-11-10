#!/usr/bin/env python3
"""
DHCP probe — detect rogue DHCP server on an interface.

Sends a DHCPDISCOVER broadcast, listens for DHCPOFFER.
Any offer received means another DHCP server is present on the interface
— exits 1 (rogue detected). Timeout with no offer exits 0 (safe).

Uses AF_PACKET raw sockets so DHCPOFFER packets are received at the
Ethernet frame level, bypassing kernel IP filtering. This ensures
detection works even when the rogue router shares the same IP as the
local LAN interface.

Usage: check_dhcp_probe.py <interface>
   eg: check_dhcp_probe.py eth0
"""

import os
import socket
import struct
import random
import sys
import time

DHCP_SERVER_PORT = 67
DHCP_CLIENT_PORT = 68

OPT_DHCP_MSG_TYPE = 53
OPT_END = 255
OPT_PAD = 0

MSG_DISCOVER = 1
MSG_OFFER = 2

ETH_P_IP = 0x0800


def read_mac(iface: str) -> bytes:
    path = f"/sys/class/net/{iface}/address"
    try:
        raw = open(path).read().strip()
        return bytes.fromhex(raw.replace(":", ""))
    except Exception:
        return b"\x00" * 6


def build_dhcp_discover(xid: int, mac: bytes) -> bytes:
    bootp = struct.pack("!BBBB", 1, 1, 6, 0)
    bootp += struct.pack("!I", xid)
    bootp += struct.pack("!HH", 0, 0x8000)
    bootp += struct.pack("!IIII", 0, 0, 0, 0)
    bootp += mac + b"\x00" * 10
    bootp += b"\x00" * 64
    bootp += b"\x00" * 128

    magic = b"\x63\x82\x53\x63"
    opts = magic
    opts += bytes([OPT_DHCP_MSG_TYPE, 1, MSG_DISCOVER])
    opts += bytes([OPT_END, 0])

    return bootp + opts


def is_dhcp_offer(pkt: bytes, xid: int) -> tuple[bool, str]:
    if len(pkt) < 240:
        return False, ""
    if pkt[0] != 2:
        return False, ""
    reply_xid = struct.unpack("!I", pkt[4:8])[0]
    if reply_xid != xid:
        return False, ""

    yiaddr = socket.inet_ntoa(pkt[16:20])
    msg_type = None

    offset = 240
    while offset < len(pkt):
        tag = pkt[offset]
        if tag == OPT_END:
            break
        if tag == OPT_PAD:
            offset += 1
            continue
        if offset + 1 >= len(pkt):
            break
        length = pkt[offset + 1]
        if offset + 2 + length > len(pkt):
            break
        value = pkt[offset + 2 : offset + 2 + length]
        if tag == OPT_DHCP_MSG_TYPE and length == 1:
            msg_type = value[0]
        offset += 2 + length

    return msg_type == MSG_OFFER, yiaddr


def ip_checksum(data: bytes) -> int:
    s = sum(struct.unpack("!%dH" % (len(data) // 2), data))
    while s >> 16:
        s = (s & 0xFFFF) + (s >> 16)
    return ~s & 0xFFFF


def build_ip_header(payload_len: int) -> bytes:
    total = 20 + 8 + payload_len
    hdr = struct.pack("!BBHHHBBH4s4s",
        0x45, 0, total, 0, 0, 128, 17, 0,
        socket.inet_aton("0.0.0.0"),
        socket.inet_aton("255.255.255.255"),
    )
    return hdr[:10] + struct.pack("!H", ip_checksum(hdr)) + hdr[12:]


def build_udp_header(payload_len: int) -> bytes:
    return struct.pack("!HHHH", DHCP_CLIENT_PORT, DHCP_SERVER_PORT, 8 + payload_len, 0)


def build_eth_header(src_mac: bytes) -> bytes:
    return b"\xff\xff\xff\xff\xff\xff" + src_mac + struct.pack("!H", ETH_P_IP)


def parse_dhcp_from_frame(data: bytes, xid: int) -> tuple[bool, str]:
    if len(data) < 14 + 20 + 8 + 240:
        return False, ""
    if struct.unpack("!H", data[12:14])[0] != ETH_P_IP:
        return False, ""
    ip_ihl = (data[14] & 0x0F) * 4
    if data[14 + 9] != 17:
        return False, ""
    udp = 14 + ip_ihl
    if len(data) < udp + 8:
        return False, ""
    if struct.unpack("!HH", data[udp:udp + 4]) != (DHCP_SERVER_PORT, DHCP_CLIENT_PORT):
        return False, ""
    return is_dhcp_offer(data[udp + 8:], xid)


def probe(iface: str, timeout_sec: int = 3) -> int:
    mac = read_mac(iface)
    xid = random.randint(0, 0xFFFFFFFF)
    dhcp = build_dhcp_discover(xid, mac)
    frame = build_eth_header(mac) + build_ip_header(len(dhcp)) + build_udp_header(len(dhcp)) + dhcp

    sock = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(ETH_P_IP))
    sock.bind((iface, 0))
    sock.settimeout(timeout_sec)

    print(f"  Probe: sending DHCPDISCOVER on {iface} (MAC {mac.hex(':')})", file=sys.stderr)

    try:
        sock.send(frame)
        deadline = time.monotonic() + timeout_sec

        while time.monotonic() < deadline:
            try:
                data, _ = sock.recvfrom(4096)
                is_offer, ip = parse_dhcp_from_frame(data, xid)
                if is_offer:
                    print(
                        f"ROGUE DHCP: interface {iface} received offer {ip}"
                        f" — another DHCP server present, refusing to start.",
                        file=sys.stderr,
                    )
                    return 1
            except socket.timeout:
                break

        print(f"  Probe: no DHCPOFFER received within {timeout_sec}s — safe", file=sys.stderr)
    except OSError as exc:
        print(f"DHCP probe error on {iface}: {exc}", file=sys.stderr)
        return 1
    finally:
        sock.close()

    return 0


def main() -> None:
    if os.geteuid() != 0:
        print("This script must be run as root.", file=sys.stderr)
        sys.exit(1)

    if len(sys.argv) < 2:
        print(f"Usage: {sys.argv[0]} <interface>", file=sys.stderr)
        sys.exit(1)

    iface = sys.argv[1]

    sys.exit(probe(iface))


if __name__ == "__main__":
    main()

