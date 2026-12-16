#!/usr/bin/env python3
"""DHCPv4 fleet simulator using raw Ethernet frames and only the Python stdlib."""

from __future__ import annotations

import argparse
import json
import math
import random
import re
import select
import socket
import struct
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable, Protocol

ETH_P_ALL = 0x0003
ETH_P_IP = 0x0800
DHCP_MAGIC = b"\x63\x82\x53\x63"
BROADCAST_MAC = b"\xff" * 6
BROADCAST_IP = "255.255.255.255"
ZERO_IP = "0.0.0.0"
MAX_CLIENTS = 1000
MAX_CLIENT_INDEX = 0xFFFFFF

MSG_DISCOVER = 1
MSG_OFFER = 2
MSG_REQUEST = 3
MSG_ACK = 5
MSG_NAK = 6

OPT_SUBNET_MASK = 1
OPT_ROUTER = 3
OPT_REQUESTED_IP = 50
OPT_LEASE_TIME = 51
OPT_MESSAGE_TYPE = 53
OPT_SERVER_ID = 54
OPT_PARAMETER_LIST = 55
OPT_CLIENT_ID = 61

PARAMETER_LIST = bytes([OPT_SUBNET_MASK, OPT_ROUTER, 6, OPT_LEASE_TIME])


def mac_to_int(text: str) -> int:
    parts = text.split(":")
    if len(parts) != 6 or any(re.fullmatch(r"[0-9A-Fa-f]{2}", part) is None for part in parts):
        raise ValueError(f"invalid MAC address: {text!r}")
    value = 0
    for part in parts:
        value = (value << 8) | int(part, 16)
    return value


def int_to_mac(value: int) -> str:
    return ":".join(f"{(value >> shift) & 0xFF:02x}" for shift in (40, 32, 24, 16, 8, 0))


def client_mac(base_mac: str, index: int) -> str:
    if not 1 <= index <= MAX_CLIENT_INDEX:
        raise ValueError("client index must be between 1 and 16777215")
    base = mac_to_int(base_mac)
    first = (base >> 40) & 0xFF
    if first & 0x01:
        raise ValueError("base MAC must be unicast")
    if not first & 0x02:
        raise ValueError("base MAC must be locally administered (for example 02:00:00:00:00:00)")
    value = base + index
    if value >= 1 << 48:
        raise ValueError("MAC range overflows 48 bits")
    result_first = (value >> 40) & 0xFF
    if result_first & 0x03 != 0x02:
        raise ValueError("generated MAC left the locally administered unicast range")
    return int_to_mac(value)


def internet_checksum(data: bytes) -> int:
    if len(data) % 2:
        data += b"\x00"
    total = sum(struct.unpack(f"!{len(data) // 2}H", data))
    while total >> 16:
        total = (total & 0xFFFF) + (total >> 16)
    return (~total) & 0xFFFF


def build_udp(src_ip: str, dst_ip: str, sport: int, dport: int, payload: bytes) -> bytes:
    udp_len = 8 + len(payload)
    pseudo = (
        socket.inet_aton(src_ip)
        + socket.inet_aton(dst_ip)
        + struct.pack("!BBH", 0, socket.IPPROTO_UDP, udp_len)
    )
    header = struct.pack("!HHHH", sport, dport, udp_len, 0)
    checksum = internet_checksum(pseudo + header + payload)
    if checksum == 0:
        checksum = 0xFFFF
    header = struct.pack("!HHHH", sport, dport, udp_len, checksum)
    return header + payload


def build_ipv4(src_ip: str, dst_ip: str, payload: bytes, ident: int = 0, ttl: int = 64) -> bytes:
    total_len = 20 + len(payload)
    source = socket.inet_aton(src_ip)
    dest = socket.inet_aton(dst_ip)
    header = struct.pack("!BBHHHBBH4s4s", 0x45, 0, total_len, ident & 0xFFFF, 0, ttl, socket.IPPROTO_UDP, 0, source, dest)
    checksum = internet_checksum(header)
    header = struct.pack("!BBHHHBBH4s4s", 0x45, 0, total_len, ident & 0xFFFF, 0, ttl, socket.IPPROTO_UDP, checksum, source, dest)
    return header + payload


def encode_options(options: list[tuple[int, bytes]]) -> bytes:
    out = bytearray()
    for code, value in options:
        if code in (0, 255) or not 0 < code < 255:
            raise ValueError(f"option code {code} is reserved")
        if len(value) > 255:
            raise ValueError(f"option {code} value is too long")
        out += bytes([code, len(value)]) + value
    out += b"\xff"
    return bytes(out)


def decode_options(data: bytes) -> dict[int, bytes]:
    options: dict[int, bytes] = {}
    offset = 0
    while offset < len(data):
        code = data[offset]
        offset += 1
        if code == 0:
            continue
        if code == 255:
            break
        if offset >= len(data):
            break
        length = data[offset]
        offset += 1
        if offset + length > len(data):
            break
        options[code] = data[offset : offset + length]
        offset += length
    return options


def build_frame(
    *,
    src_mac: bytes,
    dst_mac: bytes,
    src_ip: str,
    dst_ip: str,
    sport: int,
    dport: int,
    op: int,
    xid: int,
    flags: int,
    chaddr: bytes,
    options: list[tuple[int, bytes]],
    yiaddr: str = ZERO_IP,
) -> bytes:
    if len(src_mac) != 6 or len(dst_mac) != 6:
        raise ValueError("MAC addresses must be 6 bytes")
    if len(chaddr) > 16:
        raise ValueError("chaddr cannot exceed 16 bytes")
    bootp = (
        struct.pack(
            "!BBBBIHH4s4s4s4s",
            op,
            1,
            6,
            0,
            xid & 0xFFFFFFFF,
            0,
            flags & 0xFFFF,
            socket.inet_aton(ZERO_IP),
            socket.inet_aton(yiaddr),
            socket.inet_aton(ZERO_IP),
            socket.inet_aton(ZERO_IP),
        )
        + chaddr
        + b"\x00" * (16 - len(chaddr))
        + b"\x00" * 64
        + b"\x00" * 128
    )
    dhcp = DHCP_MAGIC + encode_options(options)
    if len(dhcp) < 64:
        dhcp += b"\x00" * (64 - len(dhcp))
    udp = build_udp(src_ip, dst_ip, sport, dport, bootp + dhcp)
    ip = build_ipv4(src_ip, dst_ip, udp)
    return dst_mac + src_mac + struct.pack("!H", ETH_P_IP) + ip


def build_discover(mac: bytes, xid: int, client_id: bool = True, broadcast: bool = True) -> bytes:
    options: list[tuple[int, bytes]] = [(OPT_MESSAGE_TYPE, bytes([MSG_DISCOVER]))]
    if client_id:
        options.append((OPT_CLIENT_ID, b"\x01" + mac))
    options.append((OPT_PARAMETER_LIST, PARAMETER_LIST))
    return build_frame(
        src_mac=mac,
        dst_mac=BROADCAST_MAC,
        src_ip=ZERO_IP,
        dst_ip=BROADCAST_IP,
        sport=68,
        dport=67,
        op=1,
        xid=xid,
        flags=0x8000 if broadcast else 0,
        chaddr=mac,
        options=options,
    )


def build_request(
    mac: bytes,
    xid: int,
    requested_ip: str,
    server_id: str,
    client_id: bool = True,
    broadcast: bool = True,
) -> bytes:
    options: list[tuple[int, bytes]] = [(OPT_MESSAGE_TYPE, bytes([MSG_REQUEST]))]
    if client_id:
        options.append((OPT_CLIENT_ID, b"\x01" + mac))
    options.append((OPT_REQUESTED_IP, socket.inet_aton(requested_ip)))
    options.append((OPT_SERVER_ID, socket.inet_aton(server_id)))
    options.append((OPT_PARAMETER_LIST, PARAMETER_LIST))
    return build_frame(
        src_mac=mac,
        dst_mac=BROADCAST_MAC,
        src_ip=ZERO_IP,
        dst_ip=BROADCAST_IP,
        sport=68,
        dport=67,
        op=1,
        xid=xid,
        flags=0x8000 if broadcast else 0,
        chaddr=mac,
        options=options,
    )


def parse_dhcp_frame(frame: bytes) -> dict | None:
    if len(frame) < 14 + 20 + 8 + 236 + 4:
        return None
    if struct.unpack("!H", frame[12:14])[0] != ETH_P_IP:
        return None
    ip = frame[14:]
    if ip[0] >> 4 != 4:
        return None
    ihl = (ip[0] & 0x0F) * 4
    if ihl < 20 or len(ip) < ihl:
        return None
    total_len = struct.unpack("!H", ip[2:4])[0]
    if total_len < ihl or total_len > len(ip):
        return None
    if ip[9] != socket.IPPROTO_UDP:
        return None
    udp = ip[ihl:total_len]
    if len(udp) < 8:
        return None
    sport, dport, udp_len = struct.unpack("!HHH", udp[:6])
    if udp_len < 8 or udp_len > len(udp):
        return None
    payload = udp[8:udp_len]
    if len(payload) < 240 or payload[236:240] != DHCP_MAGIC:
        return None
    op, _htype, hlen, _hops, xid, _secs, flags, _ciaddr, yiaddr, _siaddr, _giaddr = struct.unpack(
        "!BBBBIHH4s4s4s4s", payload[:28]
    )
    chaddr = payload[28:44]
    options = decode_options(payload[240:])
    message = options.get(OPT_MESSAGE_TYPE)
    message_type = message[0] if message is not None and len(message) == 1 else None
    return {
        "eth_src": frame[6:12],
        "eth_dst": frame[0:6],
        "src_ip": socket.inet_ntoa(ip[12:16]),
        "dst_ip": socket.inet_ntoa(ip[16:20]),
        "sport": sport,
        "dport": dport,
        "op": op,
        "hlen": hlen,
        "xid": xid,
        "flags": flags,
        "yiaddr": socket.inet_ntoa(yiaddr),
        "chaddr": chaddr,
        "message_type": message_type,
        "options": options,
    }


def _ipv4(value: bytes | None) -> str | None:
    if value is None or len(value) != 4:
        return None
    return socket.inet_ntoa(value)


def make_plans(config: "FleetConfig") -> list["ClientPlan"]:
    rng = random.Random(config.seed) if config.seed is not None else random.SystemRandom()
    used_xids: set[int] = set()
    plans: list[ClientPlan] = []
    for offset in range(config.count):
        index = config.start_index + offset
        mac_str = client_mac(config.base_mac, index)
        while True:
            xid = rng.getrandbits(32) or 1
            if xid not in used_xids:
                used_xids.add(xid)
                break
        plans.append(ClientPlan(index=index, mac=mac_str, mac_bytes=bytes.fromhex(mac_str.replace(":", "")), xid=xid))
    return plans


@dataclass(frozen=True)
class ClientPlan:
    index: int
    mac: str
    mac_bytes: bytes
    xid: int


@dataclass(frozen=True)
class FleetConfig:
    iface: str = "eth0"
    count: int = 300
    base_mac: str = "02:00:00:00:00:00"
    start_index: int = 1
    client_id: bool = True
    broadcast: bool = True
    rate: float = 50.0
    timeout: float = 2.0
    retries: int = 2
    seed: int | None = None

    def __post_init__(self) -> None:
        if not self.iface:
            raise ValueError("interface must not be empty")
        if self.count < 1:
            raise ValueError("count must be at least 1")
        if self.count > MAX_CLIENTS:
            raise ValueError(f"count must be at most {MAX_CLIENTS}")
        if self.start_index < 1 or self.start_index > MAX_CLIENT_INDEX:
            raise ValueError("start index must be between 1 and 16777215")
        if self.start_index + self.count - 1 > MAX_CLIENT_INDEX:
            raise ValueError("client index range exceeds 16777215")
        if not math.isfinite(self.rate) or self.rate < 0:
            raise ValueError("rate must be zero or a positive number")
        if not math.isfinite(self.timeout) or self.timeout <= 0:
            raise ValueError("timeout must be a positive number")
        if self.retries < 0:
            raise ValueError("retries must be zero or positive")
        if self.seed is not None and self.seed < 0:
            raise ValueError("seed must be zero or positive")
        client_mac(self.base_mac, self.start_index)
        client_mac(self.base_mac, self.start_index + self.count - 1)


@dataclass
class ClientResult:
    index: int
    mac: str
    status: str
    ip: str | None = None
    server_id: str | None = None
    lease_time: int | None = None
    attempts: int = 0
    latency_ms: float | None = None
    error: str | None = None


@dataclass
class FleetReport:
    clients: list[ClientResult]
    duration_s: float

    def summary(self) -> dict:
        failures: dict[str, int] = {}
        ok = 0
        for client in self.clients:
            if client.status == "ok":
                ok += 1
            else:
                failures[client.status] = failures.get(client.status, 0) + 1
        return {
            "total": len(self.clients),
            "ok": ok,
            "failed": len(self.clients) - ok,
            "duration_s": round(self.duration_s, 3),
            "failures_by_status": failures,
        }

    def to_dict(self) -> dict:
        return {
            "summary": self.summary(),
            "clients": [asdict(client) for client in self.clients],
        }


@dataclass
class _Pending:
    plan: ClientPlan
    state: str
    phase_attempts: int
    total_attempts: int
    last_frame: bytes
    deadline: float
    started_at: float
    offered_ip: str | None = None
    server_id: str | None = None


class Transport(Protocol):
    def send(self, frame: bytes) -> None: ...

    def recv(self) -> bytes | None: ...

    def wait(self, timeout: float) -> None: ...


class PacketSocket:
    def __init__(self, iface: str) -> None:
        sock = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(ETH_P_ALL))
        try:
            sock.bind((iface, 0))
            sock.setblocking(False)
        except OSError:
            sock.close()
            raise
        self.sock = sock

    def send(self, frame: bytes) -> None:
        self.sock.send(frame)

    def recv(self) -> bytes | None:
        try:
            return self.sock.recv(65535)
        except BlockingIOError:
            return None

    def wait(self, timeout: float) -> None:
        select.select([self.sock], [], [], max(0.0, timeout))

    def close(self) -> None:
        self.sock.close()


def simulate(
    config: FleetConfig,
    transport: Transport | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> FleetReport:
    plans = make_plans(config)
    own_transport = transport is None
    if transport is None:
        transport = PacketSocket(config.iface)

    pending: dict[int, _Pending] = {}
    results: dict[int, ClientResult] = {}
    total = len(plans)
    launched = 0
    start_time = clock()
    next_spawn = start_time
    interval = (1.0 / config.rate) if config.rate > 0 else 0.0

    def finish(pending_item: _Pending, result: ClientResult) -> None:
        results[pending_item.plan.index] = result
        pending.pop(pending_item.plan.xid, None)

    def handle_frame(frame: bytes) -> None:
        parsed = parse_dhcp_frame(frame)
        if parsed is None or parsed["op"] != 2:
            return
        if parsed["sport"] != 67 or parsed["dport"] != 68 or parsed["hlen"] != 6:
            return
        item = pending.get(parsed["xid"])
        if item is None or parsed["chaddr"][:6] != item.plan.mac_bytes:
            return
        message_type = parsed["message_type"]
        options = parsed["options"]
        now = clock()
        if item.state == "discover" and message_type == MSG_OFFER:
            offered_ip = parsed["yiaddr"]
            server_id = _ipv4(options.get(OPT_SERVER_ID))
            if offered_ip == ZERO_IP or server_id is None:
                finish(
                    item,
                    ClientResult(
                        index=item.plan.index,
                        mac=item.plan.mac,
                        status="bad_offer",
                        attempts=item.total_attempts,
                        latency_ms=round((now - item.started_at) * 1000, 3),
                        error="offer missing yiaddr or server identifier",
                    ),
                )
                return
            request = build_request(
                item.plan.mac_bytes,
                item.plan.xid,
                offered_ip,
                server_id,
                client_id=config.client_id,
                broadcast=config.broadcast,
            )
            item.state = "request"
            item.offered_ip = offered_ip
            item.server_id = server_id
            item.last_frame = request
            item.phase_attempts = 1
            item.total_attempts += 1
            item.deadline = now + config.timeout
            try:
                transport.send(request)
            except OSError as exc:
                finish(
                    item,
                    ClientResult(
                        index=item.plan.index,
                        mac=item.plan.mac,
                        status="send_error",
                        attempts=item.total_attempts,
                        latency_ms=round((now - item.started_at) * 1000, 3),
                        error=str(exc),
                    ),
                )
        elif item.state == "request" and message_type == MSG_ACK:
            ack_server_id = _ipv4(options.get(OPT_SERVER_ID))
            if ack_server_id != item.server_id or item.offered_ip is None or parsed["yiaddr"] != item.offered_ip:
                return
            lease_raw = options.get(OPT_LEASE_TIME)
            lease_time = struct.unpack("!I", lease_raw)[0] if lease_raw is not None and len(lease_raw) == 4 else None
            finish(
                item,
                ClientResult(
                    index=item.plan.index,
                    mac=item.plan.mac,
                    status="ok",
                    ip=parsed["yiaddr"],
                    server_id=ack_server_id,
                    lease_time=lease_time,
                    attempts=item.total_attempts,
                    latency_ms=round((now - item.started_at) * 1000, 3),
                ),
            )
        elif item.state == "request" and message_type == MSG_NAK:
            finish(
                item,
                ClientResult(
                    index=item.plan.index,
                    mac=item.plan.mac,
                    status="nak",
                    attempts=item.total_attempts,
                    latency_ms=round((now - item.started_at) * 1000, 3),
                    error="server returned DHCPNAK",
                ),
            )

    try:
        while True:
            now = clock()
            while launched < total and (config.rate == 0 or now >= next_spawn):
                plan = plans[launched]
                frame = build_discover(
                    plan.mac_bytes,
                    plan.xid,
                    client_id=config.client_id,
                    broadcast=config.broadcast,
                )
                item = _Pending(
                    plan=plan,
                    state="discover",
                    phase_attempts=1,
                    total_attempts=1,
                    last_frame=frame,
                    deadline=now + config.timeout,
                    started_at=now,
                )
                try:
                    transport.send(frame)
                except OSError as exc:
                    results[plan.index] = ClientResult(
                        index=plan.index,
                        mac=plan.mac,
                        status="send_error",
                        attempts=1,
                        latency_ms=round((clock() - now) * 1000, 3),
                        error=str(exc),
                    )
                else:
                    pending[plan.xid] = item
                launched += 1
                if config.rate > 0:
                    next_spawn += interval

            while True:
                frame = transport.recv()
                if frame is None:
                    break
                handle_frame(frame)

            now = clock()
            for xid in list(pending):
                item = pending.get(xid)
                if item is None or now < item.deadline:
                    continue
                if item.phase_attempts <= config.retries:
                    item.phase_attempts += 1
                    item.total_attempts += 1
                    item.deadline = now + config.timeout
                    try:
                        transport.send(item.last_frame)
                    except OSError as exc:
                        finish(
                            item,
                            ClientResult(
                                index=item.plan.index,
                                mac=item.plan.mac,
                                status="send_error",
                                attempts=item.total_attempts,
                                latency_ms=round((now - item.started_at) * 1000, 3),
                                error=str(exc),
                            ),
                        )
                else:
                    missing = "offer" if item.state == "discover" else "ack"
                    finish(
                        item,
                        ClientResult(
                            index=item.plan.index,
                            mac=item.plan.mac,
                            status="timeout",
                            attempts=item.total_attempts,
                            latency_ms=round((now - item.started_at) * 1000, 3),
                            error=f"no {missing} after {item.phase_attempts} attempts",
                        ),
                    )

            if launched >= total and not pending:
                break

            deadlines = [item.deadline for item in pending.values()]
            if launched < total and config.rate > 0:
                deadlines.append(next_spawn)
            wait = max(0.0, min(deadlines) - clock()) if deadlines else 0.0
            transport.wait(wait)
    finally:
        if own_transport:
            transport.close()

    ordered = [results[plan.index] for plan in plans if plan.index in results]
    return FleetReport(clients=ordered, duration_s=max(0.0, clock() - start_time))


def prepare_json_output(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_dir():
        raise IsADirectoryError(f"{path} is a directory")
    with path.open("a", encoding="utf-8"):
        pass


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dhcp-sim raw",
        description="Simulate DHCPv4 clients from one interface using raw Ethernet frames.",
    )
    parser.add_argument("--iface", default="eth0", help="interface to send from (default: eth0)")
    parser.add_argument(
        "--count",
        type=int,
        default=300,
        help=f"number of simulated clients, 1-{MAX_CLIENTS} (default: 300)",
    )
    parser.add_argument("--base-mac", default="02:00:00:00:00:00", help="locally administered base MAC")
    parser.add_argument("--start-index", type=int, default=1, help="first client index (default: 1)")
    parser.add_argument("--no-client-id", dest="client_id", action="store_false", help="omit DHCP option 61")
    parser.add_argument("--no-broadcast", dest="broadcast", action="store_false", help="clear the DHCP broadcast flag")
    parser.add_argument("--rate", type=float, default=50.0, help="clients started per second; 0 is unlimited")
    parser.add_argument("--timeout", type=float, default=2.0, help="seconds to wait for each reply")
    parser.add_argument("--retries", type=int, default=2, help="retries per phase after the first attempt")
    parser.add_argument("--seed", type=int, default=None, help="seed transaction IDs for repeatable runs")
    parser.add_argument("--json-out", type=Path, default=None, help="write per-client results as JSON")
    parser.add_argument("--dry-run", action="store_true", help="print identities and sample packet without sending")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        config = FleetConfig(
            iface=args.iface,
            count=args.count,
            base_mac=args.base_mac,
            start_index=args.start_index,
            client_id=args.client_id,
            broadcast=args.broadcast,
            rate=args.rate,
            timeout=args.timeout,
            retries=args.retries,
            seed=args.seed,
        )
        plans = make_plans(config)
    except ValueError as exc:
        parser.error(str(exc))

    if args.dry_run:
        first = plans[0]
        last = plans[-1]
        frame = build_discover(first.mac_bytes, first.xid, client_id=config.client_id, broadcast=config.broadcast)
        print(f"dry-run: {len(plans)} clients on {config.iface}")
        print(f"first_mac={first.mac}")
        print(f"last_mac={last.mac}")
        print(f"discover_frame={frame.hex()}")
        return 0

    if args.json_out is not None:
        try:
            prepare_json_output(args.json_out)
        except OSError as exc:
            print(f"error: cannot write JSON report {args.json_out}: {exc}", file=sys.stderr)
            return 2

    try:
        report = simulate(config)
    except OSError as exc:
        print(f"error: cannot use raw socket on {config.iface}: {exc}", file=sys.stderr)
        return 2

    summary = report.summary()
    print(
        f"clients={summary['total']} ok={summary['ok']} failed={summary['failed']} "
        f"duration_s={summary['duration_s']}"
    )
    for status, count in sorted(summary["failures_by_status"].items()):
        print(f"  {status}: {count}")
    if args.json_out is not None:
        try:
            args.json_out.write_text(json.dumps(report.to_dict(), indent=2) + "\n")
        except OSError as exc:
            print(f"error: cannot write JSON report {args.json_out}: {exc}", file=sys.stderr)
            return 2
    return 0 if summary["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
