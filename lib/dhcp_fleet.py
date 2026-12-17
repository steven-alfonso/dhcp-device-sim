#!/usr/bin/env python3
"""DHCPv4 fleet simulator using raw Ethernet frames and only the Python stdlib."""

from __future__ import annotations

import argparse
import json
import math
import random
import select
import socket
import struct
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable, Protocol, Sequence, TextIO

from .common import (
    MAX_CLIENTS,
    MAX_CLIENT_INDEX,
    MAX_RELEASE_REPEAT,
    client_mac,
    format_table,
)

ETH_P_ALL = 0x0003
ETH_P_IP = 0x0800
DHCP_MAGIC = b"\x63\x82\x53\x63"
BROADCAST_MAC = b"\xff" * 6
BROADCAST_IP = "255.255.255.255"
ZERO_IP = "0.0.0.0"

MSG_DISCOVER = 1
MSG_OFFER = 2
MSG_REQUEST = 3
MSG_ACK = 5
MSG_NAK = 6
MSG_RELEASE = 7

OPT_SUBNET_MASK = 1
OPT_ROUTER = 3
OPT_REQUESTED_IP = 50
OPT_LEASE_TIME = 51
OPT_MESSAGE_TYPE = 53
OPT_SERVER_ID = 54
OPT_PARAMETER_LIST = 55
OPT_CLIENT_ID = 61

PARAMETER_LIST = bytes([OPT_SUBNET_MASK, OPT_ROUTER, 6, OPT_LEASE_TIME])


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
    ciaddr: str = ZERO_IP,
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
            socket.inet_aton(ciaddr),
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


def _lease_time_option(lease_time: int) -> tuple[int, bytes]:
    if not 1 <= lease_time <= 0xFFFFFFFF:
        raise ValueError("lease time must be between 1 and 4294967295 seconds")
    return (OPT_LEASE_TIME, struct.pack("!I", lease_time))


def build_discover(
    mac: bytes,
    xid: int,
    client_id: bool = True,
    broadcast: bool = True,
    lease_time: int = 600,
) -> bytes:
    options: list[tuple[int, bytes]] = [(OPT_MESSAGE_TYPE, bytes([MSG_DISCOVER]))]
    if client_id:
        options.append((OPT_CLIENT_ID, b"\x01" + mac))
    options.append(_lease_time_option(lease_time))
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
    lease_time: int = 600,
) -> bytes:
    options: list[tuple[int, bytes]] = [(OPT_MESSAGE_TYPE, bytes([MSG_REQUEST]))]
    if client_id:
        options.append((OPT_CLIENT_ID, b"\x01" + mac))
    options.append((OPT_REQUESTED_IP, socket.inet_aton(requested_ip)))
    options.append((OPT_SERVER_ID, socket.inet_aton(server_id)))
    options.append(_lease_time_option(lease_time))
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


def build_release(
    mac: bytes,
    xid: int,
    leased_ip: str,
    server_id: str,
    server_mac: bytes,
    client_id: bool = True,
) -> bytes:
    options: list[tuple[int, bytes]] = [(OPT_MESSAGE_TYPE, bytes([MSG_RELEASE]))]
    if client_id:
        options.append((OPT_CLIENT_ID, b"\x01" + mac))
    options.append((OPT_SERVER_ID, socket.inet_aton(server_id)))
    return build_frame(
        src_mac=mac,
        dst_mac=server_mac if len(server_mac) == 6 else BROADCAST_MAC,
        src_ip=leased_ip,
        dst_ip=server_id,
        sport=68,
        dport=67,
        op=1,
        xid=xid,
        flags=0,
        chaddr=mac,
        options=options,
        ciaddr=leased_ip,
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
    op, _htype, hlen, _hops, xid, _secs, flags, ciaddr, yiaddr, _siaddr, _giaddr = struct.unpack(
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
        "ciaddr": socket.inet_ntoa(ciaddr),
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
    release: bool = False
    lease_time: int = 600
    release_repeat: int = 1
    release_rate: float = 0.0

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
        if self.rate > 0:
            try:
                interval = 1.0 / self.rate
            except OverflowError as exc:
                raise ValueError("rate is too small") from exc
            if not math.isfinite(interval):
                raise ValueError("rate is too small")
        if not math.isfinite(self.timeout) or self.timeout <= 0:
            raise ValueError("timeout must be a positive number")
        if self.retries < 0:
            raise ValueError("retries must be zero or positive")
        if self.seed is not None and self.seed < 0:
            raise ValueError("seed must be zero or positive")
        if not 1 <= self.lease_time <= 0xFFFFFFFF:
            raise ValueError("lease time must be between 1 and 4294967295 seconds")
        if not 1 <= self.release_repeat <= MAX_RELEASE_REPEAT:
            raise ValueError(f"release repeat must be between 1 and {MAX_RELEASE_REPEAT}")
        if not math.isfinite(self.release_rate) or self.release_rate < 0:
            raise ValueError("release rate must be zero or a positive number")
        if self.release_rate > 0:
            try:
                release_interval = 1.0 / self.release_rate
            except OverflowError as exc:
                raise ValueError("release rate is too small") from exc
            if not math.isfinite(release_interval):
                raise ValueError("release rate is too small")
        if not self.release and (self.release_repeat != 1 or self.release_rate != 0):
            raise ValueError("--release-repeat and --release-rate require --release")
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
    release_requested: bool = False
    release_attempted: int = 0
    release_sent: int = 0
    release_failed: int = 0

    def summary(self) -> dict:
        failures: dict[str, int] = {}
        ok = 0
        for client in self.clients:
            if client.status == "ok":
                ok += 1
            else:
                failures[client.status] = failures.get(client.status, 0) + 1
        summary = {
            "total": len(self.clients),
            "ok": ok,
            "failed": len(self.clients) - ok,
            "duration_s": round(self.duration_s, 3),
            "failures_by_status": failures,
        }
        if self.release_requested:
            summary["release"] = {
                "attempted": self.release_attempted,
                "sent": self.release_sent,
                "failed": self.release_failed,
            }
        return summary

    def to_dict(self) -> dict:
        return {
            "summary": self.summary(),
            "clients": [asdict(client) for client in self.clients],
        }


@dataclass(frozen=True)
class ProgressRow:
    index: int
    mac: str
    state: str
    ip: str = "-"
    latency_ms: float | None = None


@dataclass(frozen=True)
class ProgressSnapshot:
    elapsed_s: float
    started: int
    leased: int
    failed: int
    pending: int
    total: int
    rows: tuple[ProgressRow, ...]


def format_latency(value: float | None) -> str:
    return "-" if value is None else f"{value:.1f}ms"


def format_progress_snapshot(snapshot: ProgressSnapshot) -> str:
    """Render one live progress view: aggregate counts plus bounded client rows."""
    lines = ["dhcp-sim raw progress"]
    lines.extend(
        format_table(
            ["elapsed", "started", "leased", "failed", "pending", "total"],
            [
                [
                    f"{snapshot.elapsed_s:.1f}s",
                    snapshot.started,
                    snapshot.leased,
                    snapshot.failed,
                    snapshot.pending,
                    snapshot.total,
                ]
            ],
            ">>>>>>",
        )
    )
    lines.append("")
    lines.append("Sample clients")
    client_rows: list[list[object]] = [
        [row.index, row.mac, row.state, row.ip or "-", format_latency(row.latency_ms)]
        for row in snapshot.rows
    ]
    if not client_rows:
        client_rows = [["-", "-", "-", "-", "-"]]
    lines.extend(format_table(["index", "mac", "state", "ip", "latency"], client_rows, "><<<<"))
    return "\n".join(lines)


def format_summary_report(report: FleetReport) -> str:
    """Render the final raw-run summary with failure details."""
    summary = report.summary()
    lines = ["dhcp-sim raw summary"]
    lines.extend(
        format_table(
            ["metric", "value"],
            [
                ["total", summary["total"]],
                ["ok", summary["ok"]],
                ["failed", summary["failed"]],
                ["duration_s", f"{summary['duration_s']:.3f}"],
            ],
            "<>",
        )
    )
    lines.append("")
    lines.append("Failures by status")
    failure_rows: list[list[object]] = [
        [status, count] for status, count in sorted(summary["failures_by_status"].items())
    ]
    if not failure_rows:
        failure_rows = [["none", 0]]
    lines.extend(format_table(["status", "count"], failure_rows, "<>"))
    lines.append("")
    lines.append("First failure")
    first = next((client for client in report.clients if client.status != "ok"), None)
    if first is None:
        lines.append("none")
    else:
        lines.extend(
            format_table(
                ["field", "value"],
                [
                    ["index", first.index],
                    ["mac", first.mac],
                    ["status", first.status],
                    ["attempts", first.attempts],
                    ["ip", first.ip or "-"],
                    ["latency_ms", "-" if first.latency_ms is None else f"{first.latency_ms:.3f}"],
                    ["error", first.error or "-"],
                ],
                "<>",
            )
        )
    if report.release_requested:
        lines.append("")
        lines.append("DHCP release")
        lines.extend(
            format_table(
                ["attempted", "sent", "failed"],
                [[report.release_attempted, report.release_sent, report.release_failed]],
                ">>>",
            )
        )
    return "\n".join(lines)


class LiveProgressRenderer:
    """Print progress snapshots without interleaving them with the final summary."""

    def __init__(
        self,
        stream: TextIO | None = None,
        interactive: bool | None = None,
    ) -> None:
        self.stream = stream if stream is not None else sys.stdout
        self.interactive = self.stream.isatty() if interactive is None else interactive
        self.previous_lines = 0
        self.emitted = False

    def __call__(self, snapshot: ProgressSnapshot) -> None:
        text = format_progress_snapshot(snapshot)
        if self.interactive and self.previous_lines:
            self.stream.write(f"\x1b[{self.previous_lines}A\x1b[J")
        elif not self.interactive and self.emitted:
            self.stream.write("\n")
        self.stream.write(text + "\n")
        self.stream.flush()
        self.previous_lines = text.count("\n") + 1
        self.emitted = True

    def finish(self) -> None:
        if self.emitted:
            self.stream.write("\n")
            self.stream.flush()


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


def build_progress_snapshot(
    plans: Sequence[ClientPlan],
    results: dict[int, ClientResult],
    pending: dict[int, _Pending],
    launched: int,
    elapsed_s: float,
    detail_limit: int = 8,
) -> ProgressSnapshot:
    """Build a bounded progress snapshot: key clients (first, active, failures, recent)."""
    active: dict[int, _Pending] = {item.plan.index: item for item in pending.values()}
    by_index = {plan.index: plan for plan in plans}
    selected: list[int] = []

    def add(index: int) -> None:
        if index in by_index and index not in selected and len(selected) < detail_limit:
            selected.append(index)

    started = list(plans[: max(0, min(launched, len(plans)))])
    for plan in started[:2]:
        add(plan.index)
    for index, result in results.items():
        if result.status != "ok":
            add(index)
            if len(selected) >= detail_limit:
                break
    for index in sorted(active)[:2]:
        add(index)
    for index in list(results.keys())[-2:]:
        add(index)
    for plan in started[-2:]:
        add(plan.index)

    rows: list[ProgressRow] = []
    for index in sorted(selected):
        plan = by_index[index]
        result = results.get(index)
        if result is not None:
            rows.append(
                ProgressRow(
                    index=index,
                    mac=plan.mac,
                    state=result.status,
                    ip=result.ip or "-",
                    latency_ms=result.latency_ms,
                )
            )
        elif index in active:
            item = active[index]
            rows.append(
                ProgressRow(
                    index=index,
                    mac=plan.mac,
                    state=item.state,
                    ip=item.offered_ip or "-",
                    latency_ms=None,
                )
            )
        else:
            rows.append(ProgressRow(index=index, mac=plan.mac, state="queued"))

    leased = sum(1 for result in results.values() if result.status == "ok")
    failed = len(results) - leased
    return ProgressSnapshot(
        elapsed_s=elapsed_s,
        started=launched,
        leased=leased,
        failed=failed,
        pending=len(pending),
        total=len(plans),
        rows=tuple(rows),
    )


def simulate(
    config: FleetConfig,
    transport: Transport | None = None,
    clock: Callable[[], float] = time.monotonic,
    on_progress: Callable[[ProgressSnapshot], None] | None = None,
    progress_interval: float = 0.0,
) -> FleetReport:
    plans = make_plans(config)
    own_transport = transport is None
    if transport is None:
        transport = PacketSocket(config.iface)
    if progress_interval < 0 or not math.isfinite(progress_interval):
        raise ValueError("progress interval must be zero or a positive number")

    pending: dict[int, _Pending] = {}
    results: dict[int, ClientResult] = {}
    total = len(plans)
    launched = 0
    start_time = clock()
    next_spawn = start_time
    interval = (1.0 / config.rate) if config.rate > 0 else 0.0
    last_progress = start_time - progress_interval if progress_interval > 0 else start_time
    lease_server_macs: dict[int, bytes] = {}
    release_attempted = 0
    release_sent = 0
    release_failed = 0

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
                lease_time=config.lease_time,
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
            lease_server_macs[item.plan.index] = parsed["eth_src"]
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
                    lease_time=config.lease_time,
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

            if (
                on_progress is not None
                and progress_interval > 0
                and now - last_progress >= progress_interval
            ):
                on_progress(
                    build_progress_snapshot(
                        plans,
                        results,
                        pending,
                        launched,
                        max(0.0, now - start_time),
                    )
                )
                last_progress = now

            if launched >= total and not pending:
                break

            deadlines = [item.deadline for item in pending.values()]
            if launched < total and config.rate > 0:
                deadlines.append(next_spawn)
            wait = max(0.0, min(deadlines) - clock()) if deadlines else 0.0
            transport.wait(min(wait, 1.0))

        if config.release:
            release_interval = (1.0 / config.release_rate) if config.release_rate > 0 else 0.0
            next_release = clock()
            for plan in plans:
                result = results.get(plan.index)
                if result is None or result.status != "ok" or not result.ip or not result.server_id:
                    continue
                for _attempt in range(config.release_repeat):
                    if release_interval > 0:
                        while clock() < next_release:
                            transport.wait(min(next_release - clock(), 1.0))
                        next_release = clock() + release_interval
                    release_attempted += 1
                    frame = build_release(
                        plan.mac_bytes,
                        plan.xid,
                        result.ip,
                        result.server_id,
                        lease_server_macs.get(plan.index, BROADCAST_MAC),
                        client_id=config.client_id,
                    )
                    try:
                        transport.send(frame)
                        release_sent += 1
                    except OSError:
                        release_failed += 1
    finally:
        if own_transport:
            transport.close()

    ordered = [results[plan.index] for plan in plans if plan.index in results]
    return FleetReport(
        clients=ordered,
        duration_s=max(0.0, clock() - start_time),
        release_requested=config.release,
        release_attempted=release_attempted,
        release_sent=release_sent,
        release_failed=release_failed,
    )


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
    parser.add_argument(
        "--lease-time",
        type=int,
        default=600,
        metavar="SECONDS",
        help="requested lease time in option 51, 1-4294967295 (default: 600, 10 minutes)",
    )
    parser.add_argument(
        "--release",
        action="store_true",
        help="send DHCPRELEASE for successful leases after the run completes",
    )
    parser.add_argument(
        "--release-repeat",
        type=int,
        default=1,
        metavar="N",
        help=f"copies of each DHCPRELEASE to send for release-load testing, 1-{MAX_RELEASE_REPEAT} (default: 1; requires --release)",
    )
    parser.add_argument(
        "--release-rate",
        type=float,
        default=0.0,
        metavar="RATE",
        help="DHCPRELEASE frames per second; 0 sends a burst (default: 0; requires --release)",
    )
    parser.add_argument("--json-out", type=Path, default=None, help="write per-client results as JSON")
    parser.add_argument(
        "--progress-interval",
        type=float,
        default=1.0,
        metavar="SECONDS",
        help="seconds between live progress tables; 0 disables live progress (default: 1.0)",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="suppress live progress tables; the final summary is still printed",
    )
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
            release=args.release,
            lease_time=args.lease_time,
            release_repeat=args.release_repeat,
            release_rate=args.release_rate,
        )
        plans = make_plans(config)
        if not math.isfinite(args.progress_interval) or args.progress_interval < 0:
            raise ValueError("--progress-interval must be zero or a positive number")
    except ValueError as exc:
        parser.error(str(exc))

    if args.dry_run:
        first = plans[0]
        last = plans[-1]
        frame = build_discover(
            first.mac_bytes,
            first.xid,
            client_id=config.client_id,
            broadcast=config.broadcast,
            lease_time=config.lease_time,
        )
        print("dhcp-sim raw dry-run")
        print(
            "\n".join(
                format_table(
                    ["setting", "value"],
                    [
                        ["interface", config.iface],
                        ["clients", config.count],
                        ["start_index", config.start_index],
                        ["base_mac", config.base_mac],
                        ["first_mac", first.mac],
                        ["last_mac", last.mac],
                        ["rate", config.rate],
                        ["timeout_s", config.timeout],
                        ["retries", config.retries],
                        ["lease_time_s", config.lease_time],
                        ["release", "yes" if config.release else "no"],
                        ["release_repeat", config.release_repeat],
                        ["release_rate", config.release_rate],
                        ["client_id", "yes" if config.client_id else "no"],
                        ["broadcast", "yes" if config.broadcast else "no"],
                    ],
                    "<>",
                )
            )
        )
        print()
        print("Sample clients")
        sample_plans = plans if len(plans) <= 5 else [*plans[:2], *plans[-3:]]
        print(
            "\n".join(
                format_table(
                    ["index", "mac"],
                    [[plan.index, plan.mac] for plan in sample_plans],
                    "><",
                )
            )
        )
        print()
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

    progress_interval = 0.0 if args.quiet else args.progress_interval
    renderer = LiveProgressRenderer() if progress_interval > 0 else None
    try:
        report = simulate(
            config,
            on_progress=renderer,
            progress_interval=progress_interval,
        )
    except OSError as exc:
        print(f"error: cannot use raw socket on {config.iface}: {exc}", file=sys.stderr)
        return 2

    if renderer is not None:
        renderer.finish()
    print(format_summary_report(report))
    summary = report.summary()
    if args.json_out is not None:
        try:
            args.json_out.write_text(json.dumps(report.to_dict(), indent=2) + "\n")
        except OSError as exc:
            print(f"error: cannot write JSON report {args.json_out}: {exc}", file=sys.stderr)
            return 2
    if report.release_failed:
        print(f"error: {report.release_failed} DHCPRELEASE send(s) failed", file=sys.stderr)
    return 0 if summary["failed"] == 0 and report.release_failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
