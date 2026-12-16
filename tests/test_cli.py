import shlex
import socket
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

import dhcp_fleet as fleet  # noqa: E402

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
            (fleet.OPT_LEASE_TIME, struct.pack("!I", 3600)),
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
        fleet.FleetConfig(count=1000)
        with self.assertRaises(ValueError):
            fleet.FleetConfig(count=1001)
        with self.assertRaises(ValueError):
            fleet.FleetConfig(count=2, base_mac="02:ff:ff:ff:ff:ff")
        with self.assertRaises(ValueError):
            fleet.FleetConfig(count=1, start_index=0x1000000)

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
        self.assertTrue(all(c.lease_time == 3600 for c in report.clients))
        self.assertTrue(all(c.server_id == "192.0.2.1" for c in report.clients))
        self.assertTrue(all(c.attempts == 2 for c in report.clients))
        types = [packet["message_type"] for packet in server.sent]
        self.assertEqual(types, [1, 3, 1, 3, 1, 3])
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
        lines = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
        self.assertEqual(lines["first_mac"], "02:00:00:00:00:01")
        self.assertEqual(lines["last_mac"], "02:00:00:00:00:02")
        frame = bytes.fromhex(lines["discover_frame"])
        parsed = fleet.parse_dhcp_frame(frame)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["message_type"], fleet.MSG_DISCOVER)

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
        self.assertTrue(result.stdout.startswith("+ "))
        argv = shlex.split(result.stdout[2:])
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
        self.assertIn("invalid --server", option_like.stderr)
        at_limit = self.run_cli("perfdhcp", "--dry-run", "--server", "192.0.2.10", "--clients", "1000")
        self.assertEqual(at_limit.returncode, 0, at_limit.stderr)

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
        self.assertIn("+ ip netns add lab1", up.stdout)
        self.assertIn("+ ip netns add lab2", up.stdout)
        self.assertIn("+ ip link add mv1 link eth0 type macvlan mode bridge", up.stdout)
        self.assertIn("ip link set mv1 address 02:00:00:00:00:01", up.stdout)
        self.assertIn("ip netns exec lab2 ip link set mv2 up", up.stdout)
        self.assertIn("ip netns exec lab2 timeout 60 dhclient -1 mv2 &", up.stdout)

        down = self.run_cli("macvlan", "down", "--dry-run", "--count", "2", "--prefix", "lab")
        self.assertEqual(down.returncode, 0, down.stderr)
        self.assertIn("ip netns pids lab1 | xargs -r kill", down.stdout)
        self.assertIn("+ ip netns del lab1", down.stdout)
        self.assertIn("+ ip netns del lab2", down.stdout)

        status = self.run_cli("macvlan", "status", "--dry-run", "--count", "1", "--prefix", "lab")
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertIn("+ ip netns exec lab1 ip -4 -o addr show", status.stdout)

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
        result = self.run_cli("macvlan", "status", "--dry-run", "--count", "1", "--prefix", "-bad")
        self.assertEqual(result.returncode, 2)
        self.assertIn("--prefix must start", result.stderr)

    def test_bash_and_python_mac_generation_match(self) -> None:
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

    def test_bash_syntax(self) -> None:
        result = subprocess.run(["bash", "-n", CLI], text=True, capture_output=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
