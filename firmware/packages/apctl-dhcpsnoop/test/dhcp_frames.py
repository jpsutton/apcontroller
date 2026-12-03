#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Send one side of a DHCP exchange as raw Ethernet frames (bridge-test.sh).

  dhcp_frames.py client IFACE NAME      broadcast REQUEST with host name NAME
  dhcp_frames.py server IFACE IP        unicast ACK for IP to the client MAC
"""
import socket
import struct
import sys

CLIENT = bytes.fromhex("52d1904985bf")
ROUTER = bytes.fromhex("f09fc2000001")


def csum(b: bytes) -> int:
    if len(b) % 2:
        b += b"\0"
    s = sum(struct.unpack("!%dH" % (len(b) // 2), b))
    s = (s >> 16) + (s & 0xFFFF)
    s += s >> 16
    return ~s & 0xFFFF


def dhcp(op: int, yiaddr: str, opts: bytes) -> bytes:
    b = bytearray(236)
    b[0], b[1], b[2] = op, 1, 6
    b[16:20] = socket.inet_aton(yiaddr)
    b[28:34] = CLIENT
    return bytes(b) + b"\x63\x82\x53\x63" + opts + b"\xff"


def frame(dst: bytes, src: bytes, payload: bytes, sport: int, dport: int, src_ip: str, dst_ip: str) -> bytes:
    udp = struct.pack("!HHHH", sport, dport, 8 + len(payload), 0) + payload
    ip = struct.pack(
        "!BBHHHBBH4s4s", 0x45, 0, 20 + len(udp), 1, 0, 64, 17, 0,
        socket.inet_aton(src_ip), socket.inet_aton(dst_ip),
    )
    ip = ip[:10] + struct.pack("!H", csum(ip)) + ip[12:]
    return dst + src + b"\x08\x00" + ip + udp


def main() -> None:
    role, iface, arg = sys.argv[1:4]
    s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW)
    s.bind((iface, 0))
    if role == "client":
        name = arg.encode()
        opts = b"\x35\x01\x03" + bytes([12, len(name)]) + name
        s.send(frame(b"\xff" * 6, CLIENT, dhcp(1, "0.0.0.0", opts), 68, 67, "0.0.0.0", "255.255.255.255"))
    else:
        opts = b"\x35\x01\x05\x33\x04\x00\x01\x51\x80"  # ACK, lease 86400 s
        s.send(frame(CLIENT, ROUTER, dhcp(2, arg, opts), 67, 68, "192.168.0.1", arg))


if __name__ == "__main__":
    main()
