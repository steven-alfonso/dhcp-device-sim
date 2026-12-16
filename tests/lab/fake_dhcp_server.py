#!/usr/bin/env python3
"""Tiny DHCPv4 server used by the isolated fake-network lab in TESTING.md."""

from __future__ import annotations

import argparse
import select
import socket
import struct
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lib.dhcp_fleet import (  # noqa: E402
    BROADCAST_IP,
    BROADCAST_MAC,
    MSG_ACK,
    MSG_DISCOVER,
    MSG_NAK,
    MSG_OFFER,
    MSG_RELEASE,
    MSG_REQUEST,
    OPT_LEASE_TIME,
    OPT_MESSAGE_TYPE,
    OPT_REQUESTED_IP,
    OPT_ROUTER,
    OPT_SERVER_ID,
    OPT_SUBNET_MASK,
    build_frame,
    parse_dhcp_frame,
)


def ip_to_int(text: str) -> int:
    return struct.unpack("!I", socket.inet_aton(text))[0]


def int_to_ip(value: int) -> str:
    return socket.inet_ntoa(struct.pack("!I", value))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--iface", required=True, help="interface to listen on and reply from")
    parser.add_argument("--server-ip", required=True)
    parser.add_argument("--pool-start", required=True)
    parser.add_argument(
        "--pool-end",
        required=True,
        help="last IPv4 address handed out by this server",
    )
    parser.add_argument("--lease", type=int, default=600, help="lease time in seconds (default: 600, 10 minutes)")
    parser.add_argument("--server-mac", default="02:00:00:00:77:01")
    parser.add_argument(
        "--perfdhcp-delay",
        type=float,
        default=0.0,
        help="seconds to wait before replying to perfdhcp-style packets",
    )
    args = parser.parse_args()

    if not 1 <= args.lease <= 0xFFFFFFFF:
        parser.error("--lease must be between 1 and 4294967295 seconds")
    mac_parts = args.server_mac.split(":")
    if len(mac_parts) != 6 or any(
        len(part) != 2 or any(char not in "0123456789abcdefABCDEF" for char in part)
        for part in mac_parts
    ):
        parser.error("--server-mac must be six colon-separated two-digit hex octets")
    server_mac = bytes.fromhex(args.server_mac.replace(":", ""))
    server_ip_bytes = socket.inet_aton(args.server_ip)
    pool_start = ip_to_int(args.pool_start)
    pool_end = ip_to_int(args.pool_end)
    if pool_start > pool_end:
        parser.error("--pool-start must not be greater than --pool-end")
    next_ip = pool_start
    free_ips: list[int] = []
    ip_by_mac: dict[bytes, int] = {}

    def allocate_ip() -> int | None:
        nonlocal next_ip
        used = set(ip_by_mac.values())
        while free_ips:
            candidate = free_ips.pop()
            if pool_start <= candidate <= pool_end and candidate not in used:
                return candidate
        while next_ip <= pool_end:
            candidate = next_ip
            next_ip += 1
            if candidate not in used:
                return candidate
        return None

    sock = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(0x0003))
    sock.bind((args.iface, 0))
    print(f"listening on {args.iface} server={args.server_ip} pool={args.pool_start}-{args.pool_end}", flush=True)

    while True:
        ready, _, _ = select.select([sock], [], [], 0.5)
        if not ready:
            continue
        frame = sock.recv(65535)
        parsed = parse_dhcp_frame(frame)
        if parsed is None or parsed["op"] != 1 or parsed["dport"] != 67:
            continue
        if parsed["sport"] not in (67, 68):
            continue
        perfdhcp_style = parsed["sport"] == 67
        message_type = parsed["message_type"]
        client_mac = parsed["chaddr"][:6]
        if message_type == MSG_RELEASE:
            server_id = parsed["options"].get(OPT_SERVER_ID)
            if len(server_id or b"") == 4 and server_id != server_ip_bytes:
                continue
            held_ip = ip_by_mac.get(client_mac)
            ciaddr = parsed["ciaddr"]
            released_ip = None
            if ciaddr != "0.0.0.0":
                try:
                    released_ip = ip_to_int(ciaddr)
                except OSError:
                    released_ip = None
            if held_ip is not None and released_ip == held_ip:
                ip_by_mac.pop(client_mac, None)
                free_ips.append(held_ip)
                action = "released"
            else:
                action = "ignored"
            print(
                f"{time.time():.3f} {args.iface} style={parsed['sport']} "
                f"mac={client_mac.hex(':')} type=7->{action} ciaddr={ciaddr}",
                flush=True,
            )
            continue
        if message_type not in (MSG_DISCOVER, MSG_REQUEST):
            continue

        if message_type == MSG_DISCOVER:
            ip_int = ip_by_mac.get(client_mac)
            if ip_int is None:
                ip_int = allocate_ip()
                if ip_int is None:
                    print("pool exhausted", flush=True)
                    continue
                ip_by_mac[client_mac] = ip_int
            reply_type = MSG_OFFER
        else:
            server_id = parsed["options"].get(OPT_SERVER_ID)
            if len(server_id or b"") == 4 and server_id != server_ip_bytes:
                continue
            requested = parsed["options"].get(OPT_REQUESTED_IP)
            requested_int = struct.unpack("!I", requested)[0] if requested and len(requested) == 4 else None
            ip_int = ip_by_mac.get(client_mac)
            if ip_int is None and requested_int is not None:
                used_ips = set(ip_by_mac.values())
                if pool_start <= requested_int <= pool_end and requested_int not in used_ips:
                    ip_int = requested_int
                    ip_by_mac[client_mac] = ip_int
            if ip_int is None or (requested_int is not None and requested_int != ip_int):
                reply_type = MSG_NAK
            else:
                reply_type = MSG_ACK

        yiaddr = int_to_ip(ip_int) if reply_type != MSG_NAK and ip_int is not None else "0.0.0.0"
        options = [
            (OPT_MESSAGE_TYPE, bytes([reply_type])),
            (OPT_SERVER_ID, server_ip_bytes),
            (OPT_SUBNET_MASK, socket.inet_aton("255.255.255.0")),
            (OPT_ROUTER, server_ip_bytes),
            (OPT_LEASE_TIME, struct.pack("!I", args.lease)),
        ]
        if perfdhcp_style:
            reply_dst_mac = parsed["eth_src"]
            reply_dst_ip = parsed["src_ip"] if parsed["src_ip"] != "0.0.0.0" else BROADCAST_IP
            reply_dport = 67
        else:
            reply_dst_mac = BROADCAST_MAC
            reply_dst_ip = BROADCAST_IP
            reply_dport = 68
        reply = build_frame(
            src_mac=server_mac,
            dst_mac=reply_dst_mac,
            src_ip=args.server_ip,
            dst_ip=reply_dst_ip,
            sport=67,
            dport=reply_dport,
            op=2,
            xid=parsed["xid"],
            flags=parsed["flags"],
            chaddr=client_mac,
            options=options,
            yiaddr=yiaddr,
        )
        if perfdhcp_style and args.perfdhcp_delay > 0:
            time.sleep(args.perfdhcp_delay)
        sock.send(reply)
        print(
            f"{time.time():.3f} {args.iface} style={parsed['sport']} "
            f"eth_src={parsed['eth_src'].hex(':')} mac={client_mac.hex(':')} "
            f"type={message_type}->{reply_type} ip={yiaddr}",
            flush=True,
        )


if __name__ == "__main__":
    raise SystemExit(main())
