import io
import os
import shlex
import socket
import struct
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lib import dhcp_fleet as fleet  # noqa: E402
from lib import macvlan  # noqa: E402

CLI = str(ROOT / "dhcp-sim")


class FakeDhcpServer:
    """In-memory transport that answers DORA exchanges and advances a fake clock."""

    def __init__(
        self,
        answer: bool = True,
        server_ip: str = "192.0.2.1",
        bad_acks: tuple[str, ...] = (),
        answer_requests: bool = True,
    ) -> None:
        self.answer = answer
        self.server_ip = server_ip
        self.bad_acks = bad_acks
        self.answer_requests = answer_requests
        self.server_mac = bytes.fromhex("0200000000fe")
        self.time = 0.0
        self.queue: list[bytes] = []
        self.sent: list[dict] = []

    def _queue_reply(self, parsed: dict, message_type: int, yiaddr: str, server_ip: str | None = None) -> None:
        options = [
            (fleet.OPT_MESSAGE_TYPE, bytes([message_type])),
            (fleet.OPT_SERVER_ID, socket.inet_aton(server_ip or self.server_ip)),
            (fleet.OPT_LEASE_TIME, struct.pack("!I", 600)),
            (fleet.OPT_SUBNET_MASK, socket.inet_aton("255.255.255.0")),
        ]
        reply = fleet.build_frame(
            src_mac=self.server_mac,
            dst_mac=fleet.BROADCAST_MAC,
            src_ip=self.server_ip,
            dst_ip=fleet.BROADCAST_IP,
            sport=67,
            dport=68,
            op=2,
            xid=parsed["xid"],
            flags=parsed["flags"],
            chaddr=parsed["chaddr"][:6],
            options=options,
            yiaddr=yiaddr,
        )
        self.queue.append(reply)

    def clock(self) -> float:
        return self.time

    def wait(self, timeout: float) -> None:
        self.time += max(timeout, 0.001)

    def recv(self) -> bytes | None:
        return self.queue.pop(0) if self.queue else None

    def send(self, frame: bytes) -> None:
        parsed = fleet.parse_dhcp_frame(frame)
        if parsed is None:
            raise AssertionError("simulator sent an unparseable frame")
        self.sent.append(parsed)
        if not self.answer:
            return
        message_type = parsed["message_type"]
        if message_type not in (fleet.MSG_DISCOVER, fleet.MSG_REQUEST):
            return
        if message_type == fleet.MSG_REQUEST and not self.answer_requests:
            return
        client_num = parsed["chaddr"][5]
        offered = f"192.0.2.{client_num}"
        reply_type = fleet.MSG_OFFER if message_type == fleet.MSG_DISCOVER else fleet.MSG_ACK
        if message_type == fleet.MSG_REQUEST:
            for variant in self.bad_acks:
                bad_ip = "192.0.2.250" if variant == "yiaddr" else offered
                bad_server = "192.0.2.99" if variant == "server_id" else self.server_ip
                self._queue_reply(parsed, reply_type, bad_ip, bad_server)
        self._queue_reply(parsed, reply_type, offered)


class PacketTests(unittest.TestCase):
    def test_client_macs_are_unique_local_and_unicast(self) -> None:
        macs = [fleet.client_mac("02:00:00:00:00:00", index) for index in range(1, 301)]
        self.assertEqual(len(set(macs)), 300)
        for mac in macs:
            first = int(mac.split(":")[0], 16)
            self.assertEqual(first & 0x03, 0x02)
        self.assertEqual(macs[0], "02:00:00:00:00:01")
        self.assertEqual(macs[-1], "02:00:00:00:01:2c")

    def test_client_mac_rejects_non_local_base(self) -> None:
        with self.assertRaises(ValueError):
            fleet.client_mac("00:11:22:33:44:55", 1)
        with self.assertRaises(ValueError):
            fleet.client_mac("03:00:00:00:00:00", 1)

    def test_client_mac_rejects_noncanonical_hex(self) -> None:
        with self.assertRaises(ValueError):
            fleet.client_mac("02:00:00:00:00:+1", 1)
        with self.assertRaises(ValueError):
            fleet.client_mac(" 2:00:00:00:00:00", 1)

    def test_client_cap_and_mac_range(self) -> None:
        config = fleet.FleetConfig(count=1000)
        self.assertEqual(config.lease_time, 600)
        self.assertFalse(config.release)
        self.assertEqual(config.release_repeat, 1)
        self.assertEqual(config.release_rate, 0.0)
        with self.assertRaises(ValueError):
            fleet.FleetConfig(count=1001)
        with self.assertRaises(ValueError):
            fleet.FleetConfig(count=2, base_mac="02:ff:ff:ff:ff:ff")
        with self.assertRaises(ValueError):
            fleet.FleetConfig(count=1, start_index=0x1000000)
        with self.assertRaises(ValueError):
            fleet.FleetConfig(count=1, lease_time=0)
        with self.assertRaises(ValueError):
            fleet.FleetConfig(count=1, lease_time=0x100000000)
        with self.assertRaises(ValueError):
            fleet.FleetConfig(count=1, rate=5e-324)
        with self.assertRaises(ValueError):
            fleet.FleetConfig(count=1, release_repeat=0)
        with self.assertRaises(ValueError):
            fleet.FleetConfig(count=1, release_repeat=1001)
        with self.assertRaises(ValueError):
            fleet.FleetConfig(count=1, release_repeat=2)
        with self.assertRaises(ValueError):
            fleet.FleetConfig(count=1, release_rate=1.0)
        with self.assertRaises(ValueError):
            fleet.FleetConfig(count=1, release=True, release_rate=5e-324)

    def test_lease_time_request_option_default_and_custom(self) -> None:
        mac = bytes.fromhex("020000000001")
        default_discover = fleet.parse_dhcp_frame(fleet.build_discover(mac, 1))
        assert default_discover is not None
        self.assertEqual(default_discover["options"][fleet.OPT_LEASE_TIME], struct.pack("!I", 600))
        custom_discover = fleet.parse_dhcp_frame(fleet.build_discover(mac, 1, lease_time=120))
        assert custom_discover is not None
        self.assertEqual(custom_discover["options"][fleet.OPT_LEASE_TIME], struct.pack("!I", 120))
        request = fleet.parse_dhcp_frame(
            fleet.build_request(mac, 1, "192.0.2.50", "192.0.2.1", lease_time=900)
        )
        assert request is not None
        self.assertEqual(request["options"][fleet.OPT_LEASE_TIME], struct.pack("!I", 900))
        with self.assertRaises(ValueError):
            fleet.build_discover(mac, 1, lease_time=0)

    def test_discover_round_trip(self) -> None:
        mac = bytes.fromhex("02000000002a")
        frame = fleet.build_discover(mac, 0x12345678, client_id=True, broadcast=True)
        self.assertGreaterEqual(len(frame), 300)
        header = frame[14:34]
        self.assertEqual(fleet.internet_checksum(header), 0)
        parsed = fleet.parse_dhcp_frame(frame)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["eth_src"], mac)
        self.assertEqual(parsed["eth_dst"], fleet.BROADCAST_MAC)
        self.assertEqual(parsed["src_ip"], "0.0.0.0")
        self.assertEqual(parsed["dst_ip"], "255.255.255.255")
        self.assertEqual((parsed["sport"], parsed["dport"]), (68, 67))
        self.assertEqual(parsed["op"], 1)
        self.assertEqual(parsed["xid"], 0x12345678)
        self.assertEqual(parsed["flags"], 0x8000)
        self.assertEqual(parsed["chaddr"][:6], mac)
        self.assertEqual(parsed["message_type"], fleet.MSG_DISCOVER)
        self.assertEqual(parsed["options"][fleet.OPT_CLIENT_ID], b"\x01" + mac)
        self.assertEqual(parsed["options"][fleet.OPT_PARAMETER_LIST], fleet.PARAMETER_LIST)

    def test_request_round_trip_without_client_id_or_broadcast(self) -> None:
        mac = bytes.fromhex("02000000002a")
        frame = fleet.build_request(
            mac,
            0xAABBCCDD,
            "192.0.2.50",
            "192.0.2.1",
            client_id=False,
            broadcast=False,
        )
        parsed = fleet.parse_dhcp_frame(frame)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["flags"], 0)
        self.assertEqual(parsed["message_type"], fleet.MSG_REQUEST)
        self.assertNotIn(fleet.OPT_CLIENT_ID, parsed["options"])
        self.assertEqual(parsed["options"][fleet.OPT_REQUESTED_IP], socket.inet_aton("192.0.2.50"))
        self.assertEqual(parsed["options"][fleet.OPT_SERVER_ID], socket.inet_aton("192.0.2.1"))

    def test_parse_server_ack(self) -> None:
        client_mac = bytes.fromhex("020000000007")
        frame = fleet.build_frame(
            src_mac=bytes.fromhex("0200000000fe"),
            dst_mac=fleet.BROADCAST_MAC,
            src_ip="192.0.2.1",
            dst_ip="255.255.255.255",
            sport=67,
            dport=68,
            op=2,
            xid=42,
            flags=0x8000,
            chaddr=client_mac,
            yiaddr="192.0.2.77",
            options=[
                (fleet.OPT_MESSAGE_TYPE, bytes([fleet.MSG_ACK])),
                (fleet.OPT_SERVER_ID, socket.inet_aton("192.0.2.1")),
                (fleet.OPT_LEASE_TIME, struct.pack("!I", 7200)),
            ],
        )
        parsed = fleet.parse_dhcp_frame(frame)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["op"], 2)
        self.assertEqual(parsed["yiaddr"], "192.0.2.77")
        self.assertEqual(parsed["message_type"], fleet.MSG_ACK)
        self.assertEqual(parsed["options"][fleet.OPT_LEASE_TIME], struct.pack("!I", 7200))
        self.assertEqual(parsed["chaddr"][:6], client_mac)

    def test_malformed_frames_return_none(self) -> None:
        self.assertIsNone(fleet.parse_dhcp_frame(b""))
        self.assertIsNone(fleet.parse_dhcp_frame(b"\x00" * 100))
        good = bytearray(fleet.build_discover(bytes.fromhex("020000000001"), 1))
        good[12:14] = b"\x86\xdd"
        self.assertIsNone(fleet.parse_dhcp_frame(bytes(good)))
        bad_magic = bytearray(fleet.build_discover(bytes.fromhex("020000000001"), 1))
        bad_magic[14 + 20 + 8 + 236] ^= 0xFF
        self.assertIsNone(fleet.parse_dhcp_frame(bytes(bad_magic)))

    def test_truncated_options_do_not_raise(self) -> None:
        self.assertEqual(fleet.decode_options(b"\x35\x01\x01\xff"), {53: b"\x01"})
        self.assertEqual(fleet.decode_options(b"\x35\x01"), {})
        self.assertEqual(fleet.decode_options(b"\x00\x35\x01\x01"), {53: b"\x01"})


class SimulationTests(unittest.TestCase):
    def test_successful_dora_for_all_clients(self) -> None:
        server = FakeDhcpServer()
        config = fleet.FleetConfig(count=3, rate=10.0, timeout=0.5, retries=1, seed=7)
        report = fleet.simulate(config, transport=server, clock=server.clock)
        summary = report.summary()
        self.assertEqual(summary["total"], 3)
        self.assertEqual(summary["ok"], 3)
        self.assertEqual(summary["failed"], 0)
        self.assertEqual([c.status for c in report.clients], ["ok", "ok", "ok"])
        self.assertEqual([c.ip for c in report.clients], ["192.0.2.1", "192.0.2.2", "192.0.2.3"])
        self.assertTrue(all(c.lease_time == 600 for c in report.clients))
        self.assertTrue(all(c.server_id == "192.0.2.1" for c in report.clients))
        self.assertTrue(all(c.attempts == 2 for c in report.clients))
        types = [packet["message_type"] for packet in server.sent]
        self.assertEqual(types, [1, 3, 1, 3, 1, 3])
        self.assertNotIn(fleet.MSG_RELEASE, types)
        self.assertEqual(len({packet["xid"] for packet in server.sent}), 3)
        requests = [packet for packet in server.sent if packet["message_type"] == 3]
        for packet in requests:
            self.assertIn(fleet.OPT_REQUESTED_IP, packet["options"])
            self.assertIn(fleet.OPT_SERVER_ID, packet["options"])

    def test_timeout_retries_and_reports(self) -> None:
        server = FakeDhcpServer(answer=False)
        config = fleet.FleetConfig(count=1, rate=0.0, timeout=1.0, retries=2, seed=1)
        report = fleet.simulate(config, transport=server, clock=server.clock)
        summary = report.summary()
        self.assertEqual(summary["ok"], 0)
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(summary["failures_by_status"], {"timeout": 1})
        result = report.clients[0]
        self.assertEqual(result.status, "timeout")
        self.assertEqual(result.attempts, 3)
        self.assertIn("no offer after 3 attempts", result.error or "")
        self.assertEqual(len(server.sent), 3)
        self.assertTrue(all(packet["message_type"] == 1 for packet in server.sent))
        self.assertAlmostEqual(report.duration_s, 3.0, places=3)

    def test_json_report_shape(self) -> None:
        server = FakeDhcpServer()
        config = fleet.FleetConfig(count=1, rate=0.0, timeout=0.5, retries=0, seed=2)
        report = fleet.simulate(config, transport=server, clock=server.clock)
        data = report.to_dict()
        self.assertEqual(set(data), {"summary", "clients"})
        self.assertEqual(data["summary"]["ok"], 1)
        self.assertNotIn("release", data["summary"])
        self.assertEqual(data["clients"][0]["index"], 1)
        self.assertEqual(data["clients"][0]["status"], "ok")
        self.assertEqual(data["clients"][0]["ip"], "192.0.2.1")

    def test_initial_send_error_is_per_client_and_continues(self) -> None:
        class FailingFirstSend(FakeDhcpServer):
            def __init__(self) -> None:
                super().__init__()
                self.failed = False

            def send(self, frame: bytes) -> None:
                parsed = fleet.parse_dhcp_frame(frame)
                if parsed is not None and not self.failed and parsed["chaddr"][5] == 1:
                    self.failed = True
                    raise OSError("ENOBUFS")
                super().send(frame)

        server = FailingFirstSend()
        config = fleet.FleetConfig(count=2, rate=0.0, timeout=0.5, retries=0, seed=3)
        report = fleet.simulate(config, transport=server, clock=server.clock)
        self.assertEqual([client.status for client in report.clients], ["send_error", "ok"])
        self.assertEqual(report.clients[0].error, "ENOBUFS")
        self.assertEqual(report.clients[1].ip, "192.0.2.2")
        self.assertEqual(report.summary()["ok"], 1)
        self.assertEqual(report.summary()["failed"], 1)

    def test_bad_acks_are_ignored_until_matching_ack(self) -> None:
        server = FakeDhcpServer(bad_acks=("server_id", "yiaddr"))
        config = fleet.FleetConfig(count=1, rate=0.0, timeout=0.5, retries=0, seed=4)
        report = fleet.simulate(config, transport=server, clock=server.clock)
        result = report.clients[0]
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.ip, "192.0.2.1")
        self.assertEqual(result.server_id, "192.0.2.1")
        self.assertEqual(result.attempts, 2)

    def test_request_timeout_reports_ack_phase(self) -> None:
        server = FakeDhcpServer(answer_requests=False)
        config = fleet.FleetConfig(count=1, rate=0.0, timeout=1.0, retries=1, seed=5)
        report = fleet.simulate(config, transport=server, clock=server.clock)
        result = report.clients[0]
        self.assertEqual(result.status, "timeout")
        self.assertEqual(result.attempts, 3)
        self.assertIn("no ack after 2 attempts", result.error or "")
        self.assertAlmostEqual(report.duration_s, 2.0, places=3)

    def test_release_sends_dhcp_release_after_success(self) -> None:
        server = FakeDhcpServer()
        config = fleet.FleetConfig(count=2, rate=0.0, timeout=0.5, retries=0, seed=6, release=True)
        report = fleet.simulate(config, transport=server, clock=server.clock)
        summary = report.summary()
        self.assertEqual(summary["ok"], 2)
        self.assertEqual(summary["release"], {"attempted": 2, "sent": 2, "failed": 0})
        self.assertEqual(report.to_dict()["summary"]["release"], {"attempted": 2, "sent": 2, "failed": 0})
        releases = [packet for packet in server.sent if packet["message_type"] == fleet.MSG_RELEASE]
        self.assertEqual(len(releases), 2)
        self.assertEqual(sorted(packet["ciaddr"] for packet in releases), ["192.0.2.1", "192.0.2.2"])
        for packet in releases:
            self.assertEqual(packet["src_ip"], packet["ciaddr"])
            self.assertEqual(packet["dst_ip"], "192.0.2.1")
            self.assertEqual(packet["eth_dst"], bytes.fromhex("0200000000fe"))
            self.assertEqual(packet["options"][fleet.OPT_SERVER_ID], socket.inet_aton("192.0.2.1"))
            self.assertIn(fleet.OPT_CLIENT_ID, packet["options"])
            self.assertNotIn(fleet.OPT_REQUESTED_IP, packet["options"])
        text = fleet.format_summary_report(report)
        self.assertIn("DHCP release", text)
        self.assertIn("attempted", text)
        types = [packet["message_type"] for packet in server.sent]
        first_release = types.index(fleet.MSG_RELEASE)
        self.assertTrue(all(message_type != fleet.MSG_RELEASE for message_type in types[:first_release]))
        self.assertEqual(types[first_release:], [fleet.MSG_RELEASE, fleet.MSG_RELEASE])

    def test_release_repeat_and_rate_burst(self) -> None:
        class WaitingServer(FakeDhcpServer):
            def __init__(self) -> None:
                super().__init__()
                self.waits: list[float] = []

            def wait(self, timeout: float) -> None:
                self.waits.append(timeout)
                super().wait(timeout)

        server = WaitingServer()
        config = fleet.FleetConfig(
            count=2,
            rate=0.0,
            timeout=0.5,
            retries=0,
            seed=11,
            release=True,
            release_repeat=3,
            release_rate=10.0,
        )
        report = fleet.simulate(config, transport=server, clock=server.clock)
        self.assertEqual(report.summary()["release"], {"attempted": 6, "sent": 6, "failed": 0})
        releases = [packet for packet in server.sent if packet["message_type"] == fleet.MSG_RELEASE]
        self.assertEqual(len(releases), 6)
        self.assertEqual([packet["ciaddr"] for packet in releases].count("192.0.2.1"), 3)
        self.assertEqual([packet["ciaddr"] for packet in releases].count("192.0.2.2"), 3)
        self.assertEqual(len(server.waits), 5)
        for wait in server.waits:
            self.assertAlmostEqual(wait, 0.1, places=3)

    def test_release_repeat_default_burst_sends_all_copies(self) -> None:
        server = FakeDhcpServer()
        config = fleet.FleetConfig(
            count=1,
            rate=0.0,
            timeout=0.5,
            retries=0,
            seed=12,
            release=True,
            release_repeat=5,
        )
        report = fleet.simulate(config, transport=server, clock=server.clock)
        self.assertEqual(report.summary()["release"], {"attempted": 5, "sent": 5, "failed": 0})
        releases = [packet for packet in server.sent if packet["message_type"] == fleet.MSG_RELEASE]
        self.assertEqual(len(releases), 5)
        self.assertTrue(all(packet["ciaddr"] == "192.0.2.1" for packet in releases))

    def test_release_skips_failed_clients(self) -> None:
        class DropSecondClient(FakeDhcpServer):
            def send(self, frame: bytes) -> None:
                parsed = fleet.parse_dhcp_frame(frame)
                if parsed is not None and parsed["chaddr"][5] == 2:
                    self.sent.append(parsed)
                    return
                super().send(frame)

        server = DropSecondClient()
        config = fleet.FleetConfig(count=2, rate=0.0, timeout=0.1, retries=0, seed=8, release=True)
        report = fleet.simulate(config, transport=server, clock=server.clock)
        summary = report.summary()
        self.assertEqual(summary["ok"], 1)
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(summary["release"], {"attempted": 1, "sent": 1, "failed": 0})
        releases = [packet for packet in server.sent if packet["message_type"] == fleet.MSG_RELEASE]
        self.assertEqual([packet["ciaddr"] for packet in releases], ["192.0.2.1"])

    def test_lease_time_propagates_through_simulation(self) -> None:
        server = FakeDhcpServer()
        config = fleet.FleetConfig(count=1, rate=0.0, timeout=0.5, retries=0, seed=9, lease_time=120)
        report = fleet.simulate(config, transport=server, clock=server.clock)
        self.assertEqual(report.summary()["ok"], 1)
        self.assertEqual(
            [packet["message_type"] for packet in server.sent],
            [fleet.MSG_DISCOVER, fleet.MSG_REQUEST],
        )
        for packet in server.sent:
            self.assertEqual(packet["options"][fleet.OPT_LEASE_TIME], struct.pack("!I", 120))

    def test_tiny_rate_wait_is_bounded(self) -> None:
        class JumpingTransport(FakeDhcpServer):
            def __init__(self) -> None:
                super().__init__(answer=False)
                self.waits: list[float] = []

            def wait(self, timeout: float) -> None:
                self.waits.append(timeout)
                if timeout > 1000:
                    raise OverflowError("unbounded wait")
                self.time += 1e20

        transport = JumpingTransport()
        config = fleet.FleetConfig(count=2, rate=1e-20, timeout=0.5, retries=0, seed=10)
        report = fleet.simulate(config, transport=transport, clock=transport.clock)
        self.assertEqual(report.summary()["failed"], 2)
        self.assertTrue(transport.waits)
        self.assertTrue(all(wait <= 1.0 for wait in transport.waits))

    def test_main_returns_one_on_release_failure(self) -> None:
        report = fleet.FleetReport(
            clients=[
                fleet.ClientResult(
                    index=1,
                    mac="02:00:00:00:00:01",
                    status="ok",
                    ip="192.0.2.1",
                    server_id="192.0.2.100",
                    attempts=2,
                    latency_ms=1.0,
                )
            ],
            duration_s=0.1,
            release_requested=True,
            release_attempted=1,
            release_sent=0,
            release_failed=1,
        )
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            mock.patch.object(fleet, "simulate", return_value=report),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            self.assertEqual(fleet.main(["--iface", "lo", "--count", "1"]), 1)
        self.assertIn("DHCP release", stdout.getvalue())
        self.assertIn("DHCPRELEASE send(s) failed", stderr.getvalue())

    def test_release_failure_is_reported(self) -> None:
        class ReleaseFailingServer(FakeDhcpServer):
            def send(self, frame: bytes) -> None:
                parsed = fleet.parse_dhcp_frame(frame)
                if parsed is not None and parsed["message_type"] == fleet.MSG_RELEASE:
                    self.sent.append(parsed)
                    raise OSError("release send failed")
                super().send(frame)

        server = ReleaseFailingServer()
        config = fleet.FleetConfig(count=1, rate=0.0, timeout=0.5, retries=0, seed=7, release=True)
        report = fleet.simulate(config, transport=server, clock=server.clock)
        self.assertEqual(report.clients[0].status, "ok")
        self.assertEqual(report.summary()["release"], {"attempted": 1, "sent": 0, "failed": 1})
        self.assertIn("DHCP release", fleet.format_summary_report(report))


class RenderingTests(unittest.TestCase):
    def test_progress_snapshot_table_is_aligned(self) -> None:
        snapshot = fleet.ProgressSnapshot(
            elapsed_s=1.25,
            started=12,
            leased=9,
            failed=1,
            pending=2,
            total=300,
            rows=(
                fleet.ProgressRow(1, "02:00:00:00:00:01", "ok", "192.0.2.1", 12.34),
                fleet.ProgressRow(12, "02:00:00:00:00:0c", "request", "192.0.2.12", None),
                fleet.ProgressRow(13, "02:00:00:00:00:0d", "timeout", "-", 2000.0),
            ),
        )
        text = fleet.format_progress_snapshot(snapshot)
        self.assertIn("dhcp-sim raw progress", text)
        lines = text.splitlines()
        header_index = next(i for i, line in enumerate(lines) if line.startswith("index"))
        self.assertEqual(lines[header_index].split(), ["index", "mac", "state", "ip", "latency"])
        separator_parts = lines[header_index + 1].split()
        self.assertEqual(len(separator_parts), 5)
        self.assertTrue(all(set(part) == {"-"} for part in separator_parts))
        self.assertEqual(
            lines[header_index + 2].split(),
            ["1", "02:00:00:00:00:01", "ok", "192.0.2.1", "12.3ms"],
        )
        self.assertEqual(
            lines[header_index + 3].split(),
            ["12", "02:00:00:00:00:0c", "request", "192.0.2.12", "-"],
        )
        self.assertEqual(
            lines[header_index + 4].split(),
            ["13", "02:00:00:00:00:0d", "timeout", "-", "2000.0ms"],
        )
        count_header = next(i for i, line in enumerate(lines) if line.startswith("elapsed"))
        self.assertEqual(lines[count_header + 2].split(), ["1.2s", "12", "9", "1", "2", "300"])

    def test_summary_report_includes_counts_and_first_failure(self) -> None:
        report = fleet.FleetReport(
            clients=[
                fleet.ClientResult(
                    index=1,
                    mac="02:00:00:00:00:01",
                    status="ok",
                    ip="192.0.2.1",
                    attempts=2,
                    latency_ms=10.5,
                ),
                fleet.ClientResult(
                    index=2,
                    mac="02:00:00:00:00:02",
                    status="timeout",
                    attempts=3,
                    latency_ms=3000.0,
                    error="no offer after 3 attempts",
                ),
            ],
            duration_s=3.0,
        )
        text = fleet.format_summary_report(report)
        self.assertIn("dhcp-sim raw summary", text)
        self.assertIn("3.000", text)
        self.assertIn("Failures by status", text)
        self.assertIn("First failure", text)
        self.assertIn("02:00:00:00:00:02", text)
        self.assertIn("no offer after 3 attempts", text)
        self.assertNotIn("02:00:00:00:00:01", text)

    def test_simulate_emits_bounded_progress_snapshots(self) -> None:
        server = FakeDhcpServer()
        snapshots: list[fleet.ProgressSnapshot] = []
        config = fleet.FleetConfig(count=6, rate=20.0, timeout=0.5, retries=0, seed=3)
        report = fleet.simulate(
            config,
            transport=server,
            clock=server.clock,
            on_progress=snapshots.append,
            progress_interval=0.05,
        )
        self.assertEqual(report.summary()["ok"], 6)
        self.assertGreaterEqual(len(snapshots), 2)
        self.assertTrue(all(snapshot.total == 6 for snapshot in snapshots))
        self.assertTrue(all(len(snapshot.rows) <= 8 for snapshot in snapshots))
        self.assertTrue(any(snapshot.leased > 0 for snapshot in snapshots))
        self.assertTrue(all(row.mac.startswith("02:00:00:00:00:") for s in snapshots for row in s.rows))

    def test_non_tty_progress_renderer_has_no_ansi_and_separates_blocks(self) -> None:
        stream = io.StringIO()
        renderer = fleet.LiveProgressRenderer(stream=stream, interactive=False)
        snapshot = fleet.ProgressSnapshot(
            elapsed_s=0.5,
            started=1,
            leased=0,
            failed=0,
            pending=1,
            total=1,
            rows=(fleet.ProgressRow(1, "02:00:00:00:00:01", "discover"),),
        )
        renderer(snapshot)
        renderer(snapshot)
        renderer.finish()
        output = stream.getvalue()
        self.assertNotIn("\x1b", output)
        self.assertEqual(output.count("dhcp-sim raw progress"), 2)
        self.assertIn("discover", output)

    def test_macvlan_ipv4_address_parser(self) -> None:
        output = (
            "3: mv1    inet 192.0.2.11/24 scope global mv1\\       valid_lft forever preferred_lft forever\n"
            "3: mv1    inet 192.0.2.12/24 scope global secondary mv1\\       valid_lft forever preferred_lft forever\n"
        )
        self.assertEqual(macvlan.parse_ipv4_addresses(output), "192.0.2.11,192.0.2.12")
        self.assertEqual(macvlan.parse_ipv4_addresses(""), "")


class MacvlanActionTests(unittest.TestCase):
    def parse_macvlan(self, *args: str):
        return macvlan.build_parser().parse_args(list(args))

    def test_status_renders_table_and_counts(self) -> None:
        args = self.parse_macvlan("status", "--count", "2", "--prefix", "lab")
        responses = [
            subprocess.CompletedProcess(
                ["ip"],
                0,
                "2: mv1    inet 192.0.2.11/24 scope global mv1\\       valid_lft forever\n",
                "",
            ),
            subprocess.CompletedProcess(["ip"], 0, "", ""),
        ]
        stdout = io.StringIO()
        with (
            mock.patch.object(macvlan, "_netns_names", return_value={"lab1", "lab2"}),
            mock.patch.object(macvlan, "_run_capture", side_effect=responses),
            redirect_stdout(stdout),
        ):
            self.assertEqual(macvlan.run_status(args), 0)
        output = stdout.getvalue()
        self.assertIn("macvlan status", output)
        self.assertIn("192.0.2.11", output)
        self.assertIn("leased", output)
        self.assertIn("no-lease", output)
        self.assertEqual(output.splitlines()[-1].split(), ["2", "1", "1", "0", "0"])

    def test_down_removes_namespaces_and_leftover_host_links(self) -> None:
        args = self.parse_macvlan("down", "--count", "2", "--prefix", "lab")
        calls: list[list[str]] = []

        def fake_capture(command: list[str]) -> subprocess.CompletedProcess:
            calls.append(command)
            return subprocess.CompletedProcess(command, 0, "", "")

        stdout = io.StringIO()
        with (
            mock.patch.object(macvlan, "_netns_names", return_value={"lab1"}),
            mock.patch.object(macvlan, "_host_link_names", return_value={"mv2"}),
            mock.patch.object(macvlan, "_host_link_is_tool_macvlan", return_value=True),
            mock.patch.object(macvlan, "_netns_pids", return_value=[1234]),
            mock.patch.object(macvlan, "_terminate_pids") as terminate,
            mock.patch.object(macvlan, "_run_capture", side_effect=fake_capture),
            redirect_stdout(stdout),
        ):
            self.assertEqual(macvlan.run_down(args), 0)
        terminate.assert_called_once_with([1234])
        self.assertIn(["ip", "netns", "del", "lab1"], calls)
        self.assertIn(["ip", "link", "del", "mv2"], calls)
        self.assertIn("macvlan down summary", stdout.getvalue())
        self.assertIn("macvlan down removed clients (sample)", stdout.getvalue())

    def test_down_skips_host_link_it_does_not_own(self) -> None:
        args = self.parse_macvlan("down", "--count", "1", "--prefix", "lab")
        calls: list[list[str]] = []
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            mock.patch.object(macvlan, "_netns_names", return_value=set()),
            mock.patch.object(macvlan, "_host_link_names", return_value={"mv1"}),
            mock.patch.object(macvlan, "_host_link_is_tool_macvlan", return_value=False),
            mock.patch.object(macvlan, "_remove_dhclient_files"),
            mock.patch.object(macvlan, "_run_capture", side_effect=lambda command: calls.append(command)),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            self.assertEqual(macvlan.run_down(args), 0)
        self.assertEqual(calls, [])
        self.assertIn("skipping host interface mv1", stderr.getvalue())

    def test_down_cleans_stale_files_for_missing_namespace(self) -> None:
        args = self.parse_macvlan("down", "--count", "1", "--prefix", "lab")
        with (
            mock.patch.object(macvlan, "_netns_names", return_value=set()),
            mock.patch.object(macvlan, "_host_link_names", return_value=set()),
            mock.patch.object(macvlan, "_remove_dhclient_files") as remove,
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(macvlan.run_down(args), 0)
        remove.assert_called_once_with("lab1")

    def test_down_retains_files_when_namespace_delete_fails(self) -> None:
        args = self.parse_macvlan("down", "--count", "1", "--prefix", "lab")
        stderr = io.StringIO()
        with (
            mock.patch.object(macvlan, "_netns_names", return_value={"lab1"}),
            mock.patch.object(macvlan, "_host_link_names", return_value=set()),
            mock.patch.object(macvlan, "_netns_pids", return_value=[]),
            mock.patch.object(macvlan, "_terminate_pids"),
            mock.patch.object(macvlan, "_remove_dhclient_files") as remove,
            mock.patch.object(
                macvlan,
                "_run_capture",
                return_value=subprocess.CompletedProcess(["ip"], 1, "", "busy"),
            ),
            redirect_stdout(io.StringIO()),
            redirect_stderr(stderr),
        ):
            self.assertEqual(macvlan.run_down(args), 1)
        remove.assert_not_called()
        self.assertIn("ip netns del lab1", stderr.getvalue())

    def test_down_release_skipped_for_non_dhclient(self) -> None:
        args = self.parse_macvlan("down", "--count", "1", "--prefix", "lab", "--release")
        calls: list[list[str]] = []
        stdout = io.StringIO()
        with (
            mock.patch.object(macvlan, "_netns_names", return_value={"lab1"}),
            mock.patch.object(macvlan, "_host_link_names", return_value=set()),
            mock.patch.object(macvlan, "_netns_pids", return_value=[1234]),
            mock.patch.object(macvlan, "_process_comm", return_value="udhcpc"),
            mock.patch.object(macvlan, "_terminate_pids"),
            mock.patch.object(macvlan, "_remove_dhclient_files"),
            mock.patch.object(
                macvlan,
                "_run_capture",
                side_effect=lambda command: (calls.append(command), subprocess.CompletedProcess(command, 0, "", ""))[1],
            ),
            redirect_stdout(stdout),
        ):
            self.assertEqual(macvlan.run_down(args), 0)
        self.assertEqual(calls, [["ip", "netns", "del", "lab1"]])
        self.assertIn("macvlan down DHCP release", stdout.getvalue())

    def test_down_release_failure_returns_one(self) -> None:
        args = self.parse_macvlan("down", "--count", "1", "--prefix", "lab", "--release")
        stderr = io.StringIO()
        stdout = io.StringIO()

        def fake_capture(command: list[str]) -> subprocess.CompletedProcess:
            if "dhclient" in command:
                return subprocess.CompletedProcess(command, 1, "", "release failed")
            return subprocess.CompletedProcess(command, 0, "", "")

        with (
            mock.patch.object(macvlan, "_netns_names", return_value={"lab1"}),
            mock.patch.object(macvlan, "_host_link_names", return_value=set()),
            mock.patch.object(macvlan, "_netns_pids", return_value=[1234]),
            mock.patch.object(macvlan, "_process_comm", return_value="dhclient"),
            mock.patch.object(macvlan, "_terminate_pids"),
            mock.patch.object(macvlan, "_remove_dhclient_files"),
            mock.patch.object(macvlan, "_run_capture", side_effect=fake_capture),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            self.assertEqual(macvlan.run_down(args), 1)
        self.assertIn("dhclient -r lab1/mv1", stderr.getvalue())
        self.assertIn("macvlan down DHCP release", stdout.getvalue())

    def test_rollback_terminates_namespace_processes_and_warns_on_delete_failure(self) -> None:
        calls: list[list[str]] = []

        def fake_run(command, **kwargs):
            calls.append(command)
            if command[:3] == ["ip", "netns", "del"]:
                return subprocess.CompletedProcess(command, 1, "", "busy")
            return subprocess.CompletedProcess(command, 0, "", "")

        stderr = io.StringIO()
        with (
            mock.patch.object(macvlan, "_terminate_processes"),
            mock.patch.object(macvlan, "_netns_pids", return_value=[42]),
            mock.patch.object(macvlan, "_terminate_pids") as terminate_pids,
            mock.patch.object(macvlan, "_remove_dhclient_files") as remove,
            mock.patch.object(macvlan.subprocess, "run", side_effect=fake_run),
            redirect_stderr(stderr),
        ):
            macvlan._rollback(["lab1"], ["mv1"], [])
        terminate_pids.assert_called_once_with([42])
        self.assertIn(["ip", "link", "del", "mv1"], calls)
        self.assertIn(["ip", "netns", "del", "lab1"], calls)
        remove.assert_not_called()
        self.assertIn("rollback could not delete namespace lab1", stderr.getvalue())

    def test_up_rolls_back_on_partial_failure(self) -> None:
        args = self.parse_macvlan("up", "--count", "2", "--prefix", "lab", "--client", "none")
        calls: list[list[str]] = []

        def fail_third(command: list[str]) -> None:
            calls.append(command)
            if len(calls) == 3:
                raise RuntimeError("boom")

        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            mock.patch.object(macvlan, "_run_checked", side_effect=fail_third),
            mock.patch.object(macvlan, "_rollback") as rollback,
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            self.assertEqual(macvlan.run_up(args, "none"), 1)
        rollback.assert_called_once()
        namespaces, links, processes = rollback.call_args.args
        self.assertEqual(namespaces, ["lab1"])
        self.assertEqual(links, ["mv1"])
        self.assertEqual(processes, [])
        self.assertIn("error: boom", stderr.getvalue())

    def test_down_releases_dhclient_before_teardown(self) -> None:
        args = self.parse_macvlan("down", "--count", "1", "--prefix", "lab", "--release")
        calls: list[list[str]] = []

        def fake_capture(command: list[str]) -> subprocess.CompletedProcess:
            calls.append(command)
            return subprocess.CompletedProcess(command, 0, "", "")

        stdout = io.StringIO()
        with (
            mock.patch.object(macvlan, "_netns_names", return_value={"lab1"}),
            mock.patch.object(macvlan, "_host_link_names", return_value=set()),
            mock.patch.object(macvlan, "_netns_pids", return_value=[1234]),
            mock.patch.object(macvlan, "_process_comm", return_value="dhclient"),
            mock.patch.object(macvlan, "_terminate_pids") as terminate,
            mock.patch.object(macvlan, "_run_capture", side_effect=fake_capture),
            redirect_stdout(stdout),
        ):
            self.assertEqual(macvlan.run_down(args), 0)
        terminate.assert_called_once_with([1234])
        self.assertEqual(
            calls[0],
            [
                "ip", "netns", "exec", "lab1", "timeout", "2", "dhclient", "-r",
                "-pf", "/run/dhcp-sim-lab1.pid", "-lf", "/run/dhcp-sim-lab1.leases", "mv1",
            ],
        )
        self.assertIn(["ip", "netns", "del", "lab1"], calls)
        self.assertIn("macvlan down DHCP release", stdout.getvalue())

    def test_macvlan_release_requires_down(self) -> None:
        result = CliTests.run_cli(self, "macvlan", "up", "--dry-run", "--release", "--client", "none")
        self.assertEqual(result.returncode, 2)
        self.assertIn("--release is only valid with macvlan down", result.stderr)
        down = CliTests.run_cli(self, "macvlan", "down", "--dry-run", "--release", "--count", "1")
        self.assertEqual(down.returncode, 0, down.stderr)
        self.assertRegex(down.stdout, r"release\s+yes")
        release_line = next(line for line in down.stdout.splitlines() if "dhclient -r" in line)
        kill_line = next(line for line in down.stdout.splitlines() if "ip netns pids" in line)
        del_line = next(line for line in down.stdout.splitlines() if "ip netns del" in line)
        self.assertLess(down.stdout.index(release_line), down.stdout.index(kill_line))
        self.assertLess(down.stdout.index(kill_line), down.stdout.index(del_line))
        self.assertIn("# release only if a running dhclient exists", down.stdout)
        self.assertIn("# delete only if it is a dhcp-sim macvlan", down.stdout)

    def test_up_interrupt_during_wait_rolls_back(self) -> None:
        args = self.parse_macvlan("up", "--count", "1", "--prefix", "lab", "--client", "dhclient")
        fake_process = mock.Mock()
        fake_process.wait.side_effect = KeyboardInterrupt
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            mock.patch.object(macvlan, "_run_checked"),
            mock.patch.object(macvlan, "_remove_dhclient_files"),
            mock.patch.object(macvlan.subprocess, "Popen", return_value=fake_process),
            mock.patch.object(macvlan, "_rollback") as rollback,
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            self.assertEqual(macvlan.run_up(args, "dhclient"), 130)
        rollback.assert_called_once()
        self.assertIn("interrupted while waiting", stderr.getvalue())

    def test_up_counts_failed_dhcp_clients(self) -> None:
        args = self.parse_macvlan("up", "--count", "1", "--prefix", "lab", "--client", "dhclient")
        fake_process = mock.Mock()
        fake_process.wait.return_value = 1
        stdout = io.StringIO()
        with (
            mock.patch.object(macvlan, "_run_checked"),
            mock.patch.object(macvlan.subprocess, "Popen", return_value=fake_process) as popen,
            redirect_stdout(stdout),
        ):
            self.assertEqual(macvlan.run_up(args, "dhclient"), 1)
        popen.assert_called_once()
        command = popen.call_args.args[0]
        self.assertIn("dhclient", command)
        self.assertEqual(
            command[-7:],
            [
                "dhclient", "-1",
                "-pf", "/run/dhcp-sim-lab1.pid",
                "-lf", "/run/dhcp-sim-lab1.leases",
                "mv1",
            ],
        )
        self.assertTrue(popen.call_args.kwargs["start_new_session"])
        self.assertIn("macvlan up summary", stdout.getvalue())
        self.assertIn("failed", stdout.getvalue())


class CliTests(unittest.TestCase):
    def run_cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([CLI, *args], text=True, capture_output=True, check=False)

    def test_help_and_unknown_command(self) -> None:
        help_result = self.run_cli("help")
        self.assertEqual(help_result.returncode, 0)
        self.assertIn("dhcp-sim raw", help_result.stdout)
        self.assertIn("dhcp-sim perfdhcp", help_result.stdout)
        self.assertIn("dhcp-sim macvlan", help_result.stdout)
        unknown = self.run_cli("does-not-exist")
        self.assertEqual(unknown.returncode, 2)
        self.assertIn("unknown command", unknown.stderr)

    def test_raw_dry_run(self) -> None:
        result = self.run_cli(
            "raw", "--dry-run", "--count", "2", "--seed", "1", "--rate", "0", "--iface", "eth0"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("dhcp-sim raw dry-run", result.stdout)
        self.assertIn("Sample clients", result.stdout)
        lines = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
        self.assertEqual(lines["first_mac"], "02:00:00:00:00:01")
        self.assertEqual(lines["last_mac"], "02:00:00:00:00:02")
        frame = bytes.fromhex(lines["discover_frame"])
        parsed = fleet.parse_dhcp_frame(frame)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["message_type"], fleet.MSG_DISCOVER)

    def test_raw_dry_run_sample_table_is_bounded(self) -> None:
        result = self.run_cli("raw", "--dry-run", "--count", "300", "--seed", "1")
        self.assertEqual(result.returncode, 0, result.stderr)
        sample = result.stdout.split("Sample clients\n", 1)[1].split("\n\n", 1)[0]
        self.assertEqual(len(sample.splitlines()), 7)
        self.assertIn("02:00:00:00:01:2c", sample)

    def test_raw_progress_flags_and_validation(self) -> None:
        help_result = self.run_cli("raw", "--help")
        self.assertEqual(help_result.returncode, 0)
        for flag in ("--progress-interval", "--quiet", "--lease-time", "--release", "--release-repeat", "--release-rate"):
            self.assertIn(flag, help_result.stdout)
        quiet = self.run_cli("raw", "--dry-run", "--quiet", "--count", "1")
        self.assertEqual(quiet.returncode, 0, quiet.stderr)
        invalid = self.run_cli("raw", "--dry-run", "--progress-interval", "-1")
        self.assertEqual(invalid.returncode, 2)
        self.assertIn("progress-interval", invalid.stderr)
        release = self.run_cli(
            "raw", "--dry-run", "--count", "2", "--lease-time", "120", "--release",
            "--release-repeat", "5", "--release-rate", "100",
        )
        self.assertEqual(release.returncode, 0, release.stderr)
        self.assertRegex(release.stdout, r"lease_time_s\s+120")
        self.assertRegex(release.stdout, r"release\s+yes")
        self.assertRegex(release.stdout, r"release_repeat\s+5")
        self.assertRegex(release.stdout, r"release_rate\s+100")
        bad_lease = self.run_cli("raw", "--dry-run", "--count", "1", "--lease-time", "0")
        self.assertEqual(bad_lease.returncode, 2)
        self.assertIn("lease time must be between", bad_lease.stderr)
        repeat_without_release = self.run_cli("raw", "--dry-run", "--count", "1", "--release-repeat", "2")
        self.assertEqual(repeat_without_release.returncode, 2)
        self.assertIn("require --release", repeat_without_release.stderr)
        rate_without_release = self.run_cli("raw", "--dry-run", "--count", "1", "--release-rate", "10")
        self.assertEqual(rate_without_release.returncode, 2)
        self.assertIn("require --release", rate_without_release.stderr)
        bad_repeat = self.run_cli(
            "raw", "--dry-run", "--count", "1", "--release", "--release-repeat", "1001"
        )
        self.assertEqual(bad_repeat.returncode, 2)
        self.assertIn("release repeat must be between", bad_repeat.stderr)
        bad_release_rate = self.run_cli(
            "raw", "--dry-run", "--count", "1", "--release", "--release-rate", "5e-324"
        )
        self.assertEqual(bad_release_rate.returncode, 2)
        self.assertIn("release rate is too small", bad_release_rate.stderr)

    def test_raw_rejects_bad_config(self) -> None:
        result = self.run_cli("raw", "--dry-run", "--count", "0")
        self.assertEqual(result.returncode, 2)
        self.assertIn("count must be at least 1", result.stderr)
        too_many = self.run_cli("raw", "--dry-run", "--count", "1001")
        self.assertEqual(too_many.returncode, 2)
        self.assertIn("count must be at most 1000", too_many.stderr)
        allowed = self.run_cli("raw", "--dry-run", "--count", "1000")
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        self.assertIn("dry-run: 1000 clients", allowed.stdout)

    def test_raw_rejects_unwritable_json_out(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = self.run_cli("raw", "--iface", "lo", "--count", "1", "--json-out", tmp)
        self.assertEqual(result.returncode, 2)
        self.assertIn("cannot write JSON report", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_perfdhcp_dry_run(self) -> None:
        result = self.run_cli(
            "perfdhcp",
            "--dry-run",
            "--server",
            "192.0.2.10",
            "--iface",
            "eth0",
            "--clients",
            "300",
            "--rate",
            "50",
            "--initial-only",
            "--scenario",
            "avalanche",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("perfdhcp configuration", result.stdout)
        for expected in (
            "target",
            "192.0.2.10",
            "interface",
            "eth0",
            "clients",
            "exchanges",
            "rate_per_s",
            "estimated_duration",
            "6.0s",
            "initial_only",
            "yes",
            "scenario",
            "avalanche",
        ):
            self.assertIn(expected, result.stdout)
        self.assertIn("dry-run: perfdhcp command", result.stdout)
        command_line = next(line for line in result.stdout.splitlines() if line.startswith("+ "))
        argv = shlex.split(command_line[2:])
        self.assertEqual(
            argv,
            [
                "perfdhcp",
                "-4",
                "-l",
                "eth0",
                "-R",
                "300",
                "-r",
                "50",
                "-n",
                "300",
                "-t",
                "5",
                "-i",
                "--scenario",
                "avalanche",
                "192.0.2.10",
            ],
        )

    def test_perfdhcp_requires_server_and_valid_numbers(self) -> None:
        missing = self.run_cli("perfdhcp", "--dry-run")
        self.assertEqual(missing.returncode, 2)
        self.assertIn("requires --server", missing.stderr)
        bad_rate = self.run_cli("perfdhcp", "--dry-run", "--server", "192.0.2.10", "--rate", "0")
        self.assertEqual(bad_rate.returncode, 2)
        self.assertIn("--rate", bad_rate.stderr)
        too_many = self.run_cli("perfdhcp", "--dry-run", "--server", "192.0.2.10", "--clients", "1001")
        self.assertEqual(too_many.returncode, 2)
        self.assertIn("--clients must be between 1 and 1000", too_many.stderr)
        option_like = self.run_cli("perfdhcp", "--dry-run", "--server", "-h")
        self.assertEqual(option_like.returncode, 2)
        invalid_equals = self.run_cli("perfdhcp", "--dry-run", "--server=-h")
        self.assertEqual(invalid_equals.returncode, 2)
        self.assertIn("invalid --server", invalid_equals.stderr)
        at_limit = self.run_cli("perfdhcp", "--dry-run", "--server", "192.0.2.10", "--clients", "1000")
        self.assertEqual(at_limit.returncode, 0, at_limit.stderr)

    def test_perfdhcp_flushes_table_before_exec(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "perfdhcp"
            fake.write_text("#!/bin/sh\nexit 0\n")
            fake.chmod(0o755)
            env = os.environ.copy()
            env["PATH"] = tmp + os.pathsep + env.get("PATH", "")
            result = subprocess.run(
                [CLI, "perfdhcp", "--server", "192.0.2.10", "--clients", "2", "--rate", "1", "--interval", "2"],
                text=True,
                capture_output=True,
                env=env,
                check=False,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("perfdhcp configuration", result.stdout)
        self.assertIn("running perfdhcp", result.stdout)

    def test_lab_server_rejects_invalid_arguments(self) -> None:
        server = str(ROOT / "tests" / "lab" / "fake_dhcp_server.py")
        base = [
            sys.executable,
            server,
            "--iface", "lo",
            "--server-ip", "192.0.2.1",
            "--pool-start", "192.0.2.100",
            "--pool-end", "192.0.2.110",
        ]
        bad_lease = subprocess.run(base + ["--lease", "0"], text=True, capture_output=True, check=False)
        self.assertEqual(bad_lease.returncode, 2)
        self.assertIn("--lease must be between", bad_lease.stderr)
        bad_mac = subprocess.run(base + ["--server-mac", "bad"], text=True, capture_output=True, check=False)
        self.assertEqual(bad_mac.returncode, 2)
        self.assertIn("--server-mac must be", bad_mac.stderr)
        bad_pool = subprocess.run(
            [*base[:6], "--pool-start", "192.0.2.200", "--pool-end", "192.0.2.100"],
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(bad_pool.returncode, 2)
        self.assertIn("--pool-start must not be greater than --pool-end", bad_pool.stderr)

    def test_macvlan_up_down_status_dry_run(self) -> None:
        up = self.run_cli(
            "macvlan",
            "up",
            "--dry-run",
            "--count",
            "2",
            "--parent",
            "eth0",
            "--prefix",
            "lab",
            "--client",
            "dhclient",
        )
        self.assertEqual(up.returncode, 0, up.stderr)
        self.assertIn("macvlan up configuration", up.stdout)
        self.assertIn("dry-run planned clients (sample)", up.stdout)
        self.assertIn("planned", up.stdout)
        self.assertIn("+ ip netns add lab1", up.stdout)
        self.assertIn("+ ip netns add lab2", up.stdout)
        self.assertIn("+ ip link add mv1 link eth0 type macvlan mode bridge", up.stdout)
        self.assertIn("ip link set mv1 address 02:00:00:00:00:01", up.stdout)
        self.assertIn("ip netns exec lab2 ip link set mv2 up", up.stdout)
        self.assertIn(
            "ip netns exec lab2 timeout 60 dhclient -1 "
            "-pf /run/dhcp-sim-lab2.pid -lf /run/dhcp-sim-lab2.leases mv2 &",
            up.stdout,
        )
        self.assertIn("macvlan up dry-run summary", up.stdout)

        down = self.run_cli("macvlan", "down", "--dry-run", "--count", "2", "--prefix", "lab")
        self.assertEqual(down.returncode, 0, down.stderr)
        self.assertIn("macvlan down configuration", down.stdout)
        self.assertIn("dry-run removal plan (sample)", down.stdout)
        self.assertIn("would-remove", down.stdout)
        self.assertIn("02:00:00:00:00:02", down.stdout)
        self.assertIn("ip netns pids lab1 | xargs -r kill", down.stdout)
        self.assertIn("+ ip netns del lab1", down.stdout)
        self.assertIn("+ ip netns del lab2", down.stdout)
        self.assertIn("macvlan down dry-run summary", down.stdout)

        status = self.run_cli("macvlan", "status", "--dry-run", "--count", "1", "--prefix", "lab")
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertIn("macvlan status configuration", status.stdout)
        self.assertIn("dry-run status plan (sample)", status.stdout)
        self.assertIn("namespace", status.stdout)
        self.assertIn("interface", status.stdout)
        self.assertIn("02:00:00:00:00:01", status.stdout)
        self.assertIn("+ ip netns exec lab1 ip -4 -o addr show", status.stdout)
        self.assertIn("macvlan status dry-run summary", status.stdout)

    def test_macvlan_dry_run_is_bounded_for_large_counts(self) -> None:
        up = self.run_cli(
            "macvlan", "up", "--dry-run", "--count", "300", "--prefix", "lab", "--client", "dhclient"
        )
        self.assertEqual(up.returncode, 0, up.stderr)
        self.assertIn("02:00:00:00:00:01", up.stdout)
        self.assertIn("02:00:00:00:01:2c", up.stdout)
        self.assertIn("omitted command output for 295", up.stdout)
        self.assertLess(len(up.stdout.splitlines()), 100)

        status = self.run_cli("macvlan", "status", "--dry-run", "--count", "300", "--prefix", "lab")
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertIn("dry-run status plan (sample)", status.stdout)
        self.assertIn("02:00:00:00:01:2c", status.stdout)
        self.assertLess(len(status.stdout.splitlines()), 50)

        down = self.run_cli("macvlan", "down", "--dry-run", "--count", "300", "--prefix", "lab")
        self.assertEqual(down.returncode, 0, down.stderr)
        self.assertIn("dry-run removal plan (sample)", down.stdout)
        self.assertIn("02:00:00:00:01:2c", down.stdout)
        self.assertIn("omitted command output for 295", down.stdout)
        self.assertLess(len(down.stdout.splitlines()), 80)

    def test_macvlan_rejects_bad_base_mac(self) -> None:
        result = self.run_cli(
            "macvlan", "up", "--dry-run", "--count", "1", "--client", "dhclient", "--base-mac", "00:11:22:33:44:55"
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("locally administered", result.stderr)

    def test_macvlan_rejects_overflow_and_excess_counts(self) -> None:
        overflow = self.run_cli(
            "macvlan", "up", "--dry-run", "--count", "2", "--client", "none", "--base-mac", "02:ff:ff:ff:ff:ff"
        )
        self.assertEqual(overflow.returncode, 2)
        self.assertIn("first MAC octet", overflow.stderr)
        for args in (
            ["--count", "18446744073709551616"],
            ["--count", "1", "--start-index", "18446744073709551616"],
            ["--count", "1001"],
        ):
            result = self.run_cli("macvlan", "up", "--dry-run", "--client", "none", *args)
            self.assertEqual(result.returncode, 2, args)
        start_overflow = self.run_cli(
            "macvlan", "up", "--dry-run", "--client", "none", "--count", "2", "--start-index", "16777215"
        )
        self.assertEqual(start_overflow.returncode, 2)
        self.assertIn("client index range exceeds", start_overflow.stderr)
        at_limit = self.run_cli("macvlan", "up", "--dry-run", "--client", "none", "--count", "1000")
        self.assertEqual(at_limit.returncode, 0, at_limit.stderr)

    def test_macvlan_rejects_dash_prefix(self) -> None:
        option_like = self.run_cli("macvlan", "status", "--dry-run", "--count", "1", "--prefix", "-bad")
        self.assertEqual(option_like.returncode, 2)
        result = self.run_cli("macvlan", "status", "--dry-run", "--count", "1", "--prefix=-bad")
        self.assertEqual(result.returncode, 2)
        self.assertIn("--prefix must start", result.stderr)

    def test_cli_and_python_mac_generation_match(self) -> None:
        base = "06:11:22:00:00:00"
        start = 250
        result = self.run_cli(
            "macvlan", "up", "--dry-run", "--count", "2", "--client", "none",
            "--base-mac", base, "--start-index", str(start),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        for offset in range(2):
            expected = fleet.client_mac(base, start + offset)
            self.assertIn(f"ip link set mv{start + offset} address {expected}", result.stdout)

    def test_python_sources_compile(self) -> None:
        paths = [
            ROOT / "dhcp-sim",
            *sorted((ROOT / "lib").glob("*.py")),
            ROOT / "tests" / "lab" / "fake_dhcp_server.py",
        ]
        for path in paths:
            source = path.read_text()
            compile(source, str(path), "exec")
            self.assertTrue(source.strip(), path)

    def test_e2e_script_syntax(self) -> None:
        result = subprocess.run(
            ["bash", "-n", str(ROOT / "tests" / "e2e" / "run-e2e.sh")],
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
