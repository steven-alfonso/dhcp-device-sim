"""macvlan and network-namespace subcommand for dhcp-sim."""

from __future__ import annotations

import argparse
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

from .common import (
    MAX_CLIENTS,
    MAX_CLIENT_INDEX,
    client_mac,
    format_table,
    mac_to_int,
)

PREFIX_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*$")
IFACE_RE = re.compile(r"^[A-Za-z0-9_.:-]+$")
MAC_RE = re.compile(r"^(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}$")
DRY_RUN_DETAIL = 5


def _int_in_range(option: str, minimum: int, maximum: int):
    def parse(value: str) -> int:
        try:
            number = int(value, 10)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"{option} must be a positive integer") from exc
        if not minimum <= number <= maximum:
            raise argparse.ArgumentTypeError(f"{option} must be between {minimum} and {maximum}")
        return number

    return parse


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dhcp-sim macvlan",
        description=(
            "Manage one network namespace and macvlan interface per simulated DHCP client.\n"
            "Requires root and a wired parent interface. Prints configuration, progress, status,\n"
            "and cleanup tables; --dry-run prints plan tables and commands without running them."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("action", choices=("up", "down", "status"), help="macvlan action")
    parser.add_argument(
        "--count",
        type=_int_in_range("--count", 1, MAX_CLIENTS),
        default=300,
        metavar="N",
        help=f"number of clients, 1-{MAX_CLIENTS} (default: 300)",
    )
    parser.add_argument("--parent", default="eth0", metavar="IFACE", help="physical parent interface (default: eth0)")
    parser.add_argument("--prefix", default="dhcpsim", metavar="PREFIX", help="namespace name prefix (default: dhcpsim)")
    parser.add_argument(
        "--start-index",
        type=_int_in_range("--start-index", 1, MAX_CLIENT_INDEX),
        default=1,
        metavar="N",
        help="first client index (default: 1)",
    )
    parser.add_argument(
        "--base-mac",
        default="02:00:00:00:00:00",
        metavar="MAC",
        help="locally administered base MAC (default: 02:00:00:00:00:00)",
    )
    parser.add_argument(
        "--client",
        choices=("dhclient", "udhcpc", "none", "auto"),
        default="auto",
        metavar="NAME",
        help="dhclient, udhcpc, none, or auto (default: auto)",
    )
    parser.add_argument(
        "--release",
        action="store_true",
        help="for down: best-effort DHCPRELEASE from running dhclient clients before teardown",
    )
    parser.add_argument("--dry-run", action="store_true", help="print plan tables and commands without running them")
    return parser


def validate_config(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    if args.start_index + args.count - 1 > MAX_CLIENT_INDEX:
        parser.error(f"client index range exceeds {MAX_CLIENT_INDEX}")
    if not PREFIX_RE.fullmatch(args.prefix):
        parser.error(
            "--prefix must start with a letter, digit, or underscore and contain only "
            "letters, digits, dot, dash, underscore"
        )
    if not IFACE_RE.fullmatch(args.parent):
        parser.error(f"invalid parent interface: {args.parent}")
    if not MAC_RE.fullmatch(args.base_mac):
        parser.error(f"invalid --base-mac: {args.base_mac}")
    base_int = mac_to_int(args.base_mac)
    first = (base_int >> 40) & 0xFF
    if (first & 0x03) != 0x02:
        parser.error("--base-mac must be locally administered unicast (for example 02:00:00:00:00:00)")
    last_int = base_int + args.start_index + args.count - 1
    if last_int >= 1 << 48:
        parser.error("MAC range overflows 48 bits")
    if ((last_int >> 40) & 0xFF) != first:
        parser.error(
            "--base-mac and client range would change the first MAC octet; "
            "use a lower base MAC or smaller range"
        )
    return base_int


def resolve_client(parser: argparse.ArgumentParser, args: argparse.Namespace) -> str:
    client = args.client
    if client == "auto":
        if shutil.which("dhclient"):
            client = "dhclient"
        elif shutil.which("udhcpc"):
            client = "udhcpc"
        else:
            if args.action == "up" and not args.dry_run:
                parser.error("neither dhclient nor udhcpc found; use --client none to create namespaces without DHCP")
            client = "none"

    if not args.dry_run:
        if os.geteuid() != 0:
            parser.error("macvlan commands require root (try sudo)")
        if shutil.which("ip") is None:
            parser.error("ip command not found")
        if args.action == "up":
            if not _command_ok(["ip", "link", "show", "dev", args.parent]):
                parser.error(f"parent interface not found: {args.parent}")
            if client != "none":
                if shutil.which(client) is None:
                    parser.error(f"{client} not found in PATH; install it or use --client none")
                if shutil.which("timeout") is None:
                    parser.error("timeout command not found")
    return client


def _command_ok(command: list[str]) -> bool:
    result = subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, text=True)
    return result.returncode == 0


def _run_capture(command: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, capture_output=True, text=True)


def _run_checked(command: list[str]) -> None:
    result = subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    if result.returncode != 0:
        detail = result.stderr.strip() or f"exit status {result.returncode}"
        raise RuntimeError(f"{shlex.join(command)}: {detail}")


def _netns_names() -> set[str]:
    result = _run_capture(["ip", "netns", "list"])
    if result.returncode != 0:
        return set()
    return {line.split()[0] for line in result.stdout.splitlines() if line.split()}


def _host_link_names() -> set[str]:
    result = _run_capture(["ip", "-o", "link", "show"])
    if result.returncode != 0:
        return set()
    names: set[str] = set()
    for line in result.stdout.splitlines():
        parts = line.split(":", 2)
        if len(parts) < 2:
            continue
        name = parts[1].strip().split("@", 1)[0]
        if name:
            names.add(name)
    return names


def _host_link_is_tool_macvlan(ifname: str, expected_mac: str) -> bool:
    result = _run_capture(["ip", "-d", "-o", "link", "show", "dev", ifname])
    if result.returncode != 0:
        return False
    text = result.stdout.lower()
    return "macvlan" in text and f"link/ether {expected_mac.lower()}" in text


def _netns_pids(namespace: str) -> list[int]:
    result = _run_capture(["ip", "netns", "pids", namespace])
    if result.returncode != 0:
        return []
    pids: list[int] = []
    for token in result.stdout.split():
        try:
            pids.append(int(token))
        except ValueError:
            pass
    return pids


def _process_comm(pid: int) -> str:
    try:
        return Path(f"/proc/{pid}/comm").read_text().strip()
    except OSError:
        return ""


def _terminate_pids(pids: list[int]) -> None:
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
    remaining = set(pids)
    deadline = time.monotonic() + 1.0
    while remaining and time.monotonic() < deadline:
        for pid in list(remaining):
            try:
                os.kill(pid, 0)
            except (ProcessLookupError, PermissionError):
                remaining.discard(pid)
        if remaining:
            time.sleep(0.05)
    for pid in remaining:
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    deadline = time.monotonic() + 0.5
    while remaining and time.monotonic() < deadline:
        for pid in list(remaining):
            try:
                os.kill(pid, 0)
            except (ProcessLookupError, PermissionError):
                remaining.discard(pid)
        if remaining:
            time.sleep(0.05)


def _terminate_processes(processes: list[subprocess.Popen]) -> None:
    for process in processes:
        if process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass
    deadline = time.monotonic() + 1.0
    for process in processes:
        if process.poll() is not None:
            continue
        try:
            process.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            pass
    for process in processes:
        if process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            try:
                process.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                pass


def _dhclient_files(namespace: str) -> tuple[str, str]:
    base = f"/run/dhcp-sim-{namespace}"
    return f"{base}.pid", f"{base}.leases"


def _remove_dhclient_files(namespace: str) -> None:
    for path in (Path(p) for p in _dhclient_files(namespace)):
        try:
            path.unlink()
        except OSError:
            pass


def _sample_indices(start_index: int, count: int, limit: int = 5) -> list[int]:
    if count <= 0:
        return []
    if count <= limit:
        return list(range(start_index, start_index + count))
    return [
        start_index,
        start_index + 1,
        start_index + count - 3,
        start_index + count - 2,
        start_index + count - 1,
    ]


def _sample_values(values: list[int], limit: int = 5) -> list[int]:
    if len(values) <= limit:
        return list(values)
    return [values[0], values[1], values[-3], values[-2], values[-1]]


def _identity(args: argparse.Namespace, index: int) -> tuple[str, str, str]:
    return f"{args.prefix}{index}", f"mv{index}", client_mac(args.base_mac, index)


def format_config(args: argparse.Namespace, client: str, first_mac: str, last_mac: str) -> str:
    rows: list[list[object]] = [
        ["action", args.action],
        ["parent", args.parent],
        ["count", args.count],
        ["start_index", args.start_index],
        ["prefix", args.prefix],
        ["base_mac", args.base_mac],
        ["first_mac", first_mac],
        ["last_mac", last_mac],
    ]
    if args.action == "up":
        rows.append(["client", client])
    if args.release:
        rows.append(["release", "yes"])
    if args.dry_run:
        rows.append(["dry_run", "yes"])
    return f"macvlan {args.action} configuration\n" + "\n".join(format_table(["setting", "value"], rows, "<>"))


def _print_command(command: list[str], background: bool = False) -> None:
    print("+ " + shlex.join(command) + (" &" if background else ""))


def _print_table(title: str, headers: list[str], rows: list[list[object]], align: str | None = None) -> None:
    print(title)
    print("\n".join(format_table(headers, rows, align)))


def run_dry_run(args: argparse.Namespace, client: str) -> int:
    first_mac = client_mac(args.base_mac, args.start_index)
    last_mac = client_mac(args.base_mac, args.start_index + args.count - 1)
    print(format_config(args, client, first_mac, last_mac))
    print()

    sample = _sample_indices(args.start_index, args.count)
    if args.action == "up":
        rows: list[list[object]] = []
        for index in sample:
            ns, ifname, mac = _identity(args, index)
            rows.append([index, ns, ifname, mac, "planned"])
        _print_table(
            "dry-run planned clients (sample)",
            ["index", "namespace", "interface", "mac", "state"],
            rows,
            "><<<<",
        )
    elif args.action == "down":
        rows = []
        for index in sample:
            ns, ifname, mac = _identity(args, index)
            rows.append([index, ns, ifname, mac, "would-remove"])
        _print_table(
            "dry-run removal plan (sample)",
            ["index", "namespace", "interface", "mac", "state"],
            rows,
            "><<<<",
        )
    else:
        rows = []
        for index in sample:
            ns, ifname, mac = _identity(args, index)
            rows.append([ns, ifname, mac, "-", "dry-run"])
        _print_table(
            "dry-run status plan (sample)",
            ["namespace", "interface", "mac", "ipv4", "state"],
            rows,
            "<<<<<",
        )
    print()

    for offset in range(min(args.count, DRY_RUN_DETAIL)):
        index = args.start_index + offset
        ns, ifname, mac = _identity(args, index)
        if args.action == "up":
            _print_command(["ip", "netns", "add", ns])
            _print_command(["ip", "link", "add", ifname, "link", args.parent, "type", "macvlan", "mode", "bridge"])
            _print_command(["ip", "link", "set", ifname, "address", mac])
            _print_command(["ip", "link", "set", ifname, "netns", ns])
            _print_command(["ip", "netns", "exec", ns, "ip", "link", "set", "lo", "up"])
            _print_command(["ip", "netns", "exec", ns, "ip", "link", "set", ifname, "up"])
            if client == "dhclient":
                pid_file, lease_file = _dhclient_files(ns)
                _print_command(
                    [
                        "ip", "netns", "exec", ns, "timeout", "60", "dhclient", "-1",
                        "-pf", pid_file, "-lf", lease_file, ifname,
                    ],
                    background=True,
                )
            elif client == "udhcpc":
                _print_command(
                    ["ip", "netns", "exec", ns, "timeout", "60", "udhcpc", "-n", "-q", "-i", ifname],
                    background=True,
                )
        elif args.action == "down":
            if args.release:
                print(f"# release only if a running dhclient exists in {ns}")
                pid_file, lease_file = _dhclient_files(ns)
                _print_command(
                    [
                        "ip", "netns", "exec", ns, "timeout", "2", "dhclient", "-r",
                        "-pf", pid_file, "-lf", lease_file, ifname,
                    ]
                )
            print(f"+ ip netns pids {shlex.quote(ns)} | xargs -r kill")
            _print_command(["ip", "netns", "del", ns])
            print(f"# delete only if it is a dhcp-sim macvlan with MAC {mac}")
            _print_command(["ip", "link", "del", ifname])
        else:
            _print_command(["ip", "netns", "exec", ns, "ip", "-4", "-o", "addr", "show", "dev", ifname])

    if args.count > DRY_RUN_DETAIL:
        print(f"dry-run: omitted command output for {args.count - DRY_RUN_DETAIL} remaining client(s) out of {args.count}")
    print()

    shown = min(args.count, DRY_RUN_DETAIL)
    if args.action == "up":
        summary_rows: list[list[object]] = [
            ["planned_clients", args.count],
            ["shown_commands", shown],
            ["dry_run", "yes"],
        ]
        _print_table("macvlan up dry-run summary", ["metric", "value"], summary_rows, "<>")
    elif args.action == "down":
        summary_rows = [
            ["planned_removals", args.count],
            ["shown_commands", shown],
            ["dry_run", "yes"],
        ]
        _print_table("macvlan down dry-run summary", ["metric", "value"], summary_rows, "<>")
    else:
        summary_rows = [
            ["planned_inspections", args.count],
            ["shown_commands", shown],
            ["dry_run", "yes"],
        ]
        _print_table("macvlan status dry-run summary", ["metric", "value"], summary_rows, "<>")
    return 0


def check_up_conflicts(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    existing_namespaces = _netns_names()
    existing_links = _host_link_names()
    for offset in range(args.count):
        index = args.start_index + offset
        ns, ifname, _mac = _identity(args, index)
        if ns in existing_namespaces:
            parser.error(f"namespace already exists: {ns} (run 'dhcp-sim macvlan down' first)")
        if ifname in existing_links:
            parser.error(f"host interface already exists: {ifname} (run 'dhcp-sim macvlan down' first)")


def _progress(args: argparse.Namespace, created: int, started_at: float) -> None:
    elapsed = time.monotonic() - started_at
    _print_table(
        "macvlan up progress",
        ["elapsed", "created", "failed", "pending", "total"],
        [[f"{int(elapsed)}s", created, 0, args.count - created, args.count]],
        ">>>>>>",
    )
    rows: list[list[object]] = []
    for index in _sample_indices(args.start_index, created):
        ns, ifname, mac = _identity(args, index)
        rows.append([index, ns, ifname, mac, "created"])
    _print_table(
        "macvlan up progress sample clients",
        ["index", "namespace", "interface", "mac", "state"],
        rows,
        "><<<<",
    )
    print()


def _rollback(created_namespaces: list[str], created_links: list[str], processes: list[subprocess.Popen]) -> None:
    _terminate_processes(processes)
    for namespace in reversed(created_namespaces):
        _terminate_pids(_netns_pids(namespace))
    for ifname in reversed(created_links):
        subprocess.run(["ip", "link", "del", ifname], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for namespace in reversed(created_namespaces):
        result = subprocess.run(
            ["ip", "netns", "del", namespace],
            text=True,
            capture_output=True,
        )
        if result.returncode == 0:
            _remove_dhclient_files(namespace)
        else:
            detail = result.stderr.strip() or f"exit status {result.returncode}"
            print(f"warning: rollback could not delete namespace {namespace}: {detail}", file=sys.stderr)


def run_up(args: argparse.Namespace, client: str) -> int:
    started_at = time.monotonic()
    created_namespaces: list[str] = []
    created_links: list[str] = []
    processes: list[subprocess.Popen] = []
    created = 0
    progress_step = max(1, args.count // 10)

    try:
        for offset in range(args.count):
            index = args.start_index + offset
            ns, ifname, mac = _identity(args, index)
            _run_checked(["ip", "netns", "add", ns])
            created_namespaces.append(ns)
            _run_checked(["ip", "link", "add", ifname, "link", args.parent, "type", "macvlan", "mode", "bridge"])
            created_links.append(ifname)
            _run_checked(["ip", "link", "set", ifname, "address", mac])
            _run_checked(["ip", "link", "set", ifname, "netns", ns])
            _run_checked(["ip", "netns", "exec", ns, "ip", "link", "set", "lo", "up"])
            _run_checked(["ip", "netns", "exec", ns, "ip", "link", "set", ifname, "up"])

            command: list[str] | None = None
            if client == "dhclient":
                _remove_dhclient_files(ns)
                pid_file, lease_file = _dhclient_files(ns)
                command = [
                    "ip", "netns", "exec", ns, "timeout", "60", "dhclient", "-1",
                    "-pf", pid_file, "-lf", lease_file, ifname,
                ]
            elif client == "udhcpc":
                command = ["ip", "netns", "exec", ns, "timeout", "60", "udhcpc", "-n", "-q", "-i", ifname]
            if command is not None:
                processes.append(
                    subprocess.Popen(
                        command,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        start_new_session=True,
                    )
                )

            created += 1
            if offset == 0 or created % progress_step == 0 or created == args.count:
                _progress(args, created, started_at)
    except KeyboardInterrupt:
        _rollback(created_namespaces, created_links, processes)
        print("error: interrupted; rolled back created namespaces", file=sys.stderr)
        return 130
    except (RuntimeError, OSError) as exc:
        _rollback(created_namespaces, created_links, processes)
        print(f"error: {exc}", file=sys.stderr)
        return 1

    failures = 0
    if client != "none":
        print(f"waiting for {len(processes)} background DHCP client process(es) ({client}); max 60s...")
        try:
            for process in processes:
                if process.wait() != 0:
                    failures += 1
        except KeyboardInterrupt:
            _rollback(created_namespaces, created_links, processes)
            print("error: interrupted while waiting; rolled back created namespaces", file=sys.stderr)
            return 130
        print()

    elapsed = time.monotonic() - started_at
    leased = len(processes) - failures if client != "none" else 0
    summary_rows: list[list[object]] = [
        ["created_namespaces", created],
        ["dhcp_client", client],
        ["leased", leased],
        ["failed", failures],
        ["total", args.count],
        ["elapsed_s", f"{elapsed:.1f}s"],
    ]
    _print_table("macvlan up summary", ["metric", "value"], summary_rows, "<>")
    if client != "none":
        print(
            f"started {len(processes)} background DHCP client process(es) ({client}); "
            'use "dhcp-sim macvlan status" to inspect leases'
        )
    return 0 if failures == 0 else 1


def run_down(args: argparse.Namespace) -> int:
    existing_namespaces = _netns_names()
    host_links = _host_link_names()
    removed_indices: list[int] = []
    removed = 0
    missing = 0
    errors = 0
    release_attempted = 0
    release_sent = 0
    release_failed = 0

    for offset in range(args.count):
        index = args.start_index + offset
        ns, ifname, mac = _identity(args, index)
        if ns in existing_namespaces:
            pids = _netns_pids(ns)
            if args.release and any(_process_comm(pid) == "dhclient" for pid in pids):
                pid_file, lease_file = _dhclient_files(ns)
                release_result = _run_capture(
                    [
                        "ip", "netns", "exec", ns, "timeout", "2", "dhclient", "-r",
                        "-pf", pid_file, "-lf", lease_file, ifname,
                    ]
                )
                release_attempted += 1
                if release_result.returncode == 0:
                    release_sent += 1
                else:
                    release_failed += 1
                    detail = release_result.stderr.strip() or f"exit status {release_result.returncode}"
                    print(f"error: dhclient -r {ns}/{ifname}: {detail}", file=sys.stderr)
            _terminate_pids(pids)
            result = _run_capture(["ip", "netns", "del", ns])
            if result.returncode == 0:
                removed += 1
                removed_indices.append(index)
                _remove_dhclient_files(ns)
            else:
                errors += 1
                detail = result.stderr.strip() or f"exit status {result.returncode}"
                print(f"error: ip netns del {ns}: {detail}", file=sys.stderr)
        else:
            missing += 1
            _remove_dhclient_files(ns)

        if ifname in host_links:
            if not _host_link_is_tool_macvlan(ifname, mac):
                print(
                    f"warning: skipping host interface {ifname}: "
                    f"not a dhcp-sim macvlan with MAC {mac}",
                    file=sys.stderr,
                )
            else:
                result = _run_capture(["ip", "link", "del", ifname])
                if result.returncode != 0:
                    errors += 1
                    detail = result.stderr.strip() or f"exit status {result.returncode}"
                    print(f"error: ip link del {ifname}: {detail}", file=sys.stderr)

    _print_table(
        "macvlan down summary",
        ["removed", "not_found", "total"],
        [[removed, missing, args.count]],
        ">>>",
    )
    if args.release:
        _print_table(
            "macvlan down DHCP release",
            ["attempted", "sent", "failed"],
            [[release_attempted, release_sent, release_failed]],
            ">>>",
        )
    if removed_indices:
        print()
        sample = _sample_values(removed_indices)
        rows: list[list[object]] = []
        for index in sample:
            ns, ifname, mac = _identity(args, index)
            rows.append([index, ns, ifname, mac, "removed"])
        _print_table(
            "macvlan down removed clients (sample)",
            ["index", "namespace", "interface", "mac", "state"],
            rows,
            "><<<<",
        )
        if len(removed_indices) > len(sample):
            print(f"showing {len(sample)} of {len(removed_indices)} removed clients (first 2, last 3)")
    else:
        print("no matching client namespaces were found to remove")

    if errors or release_failed:
        return 1
    return 0


def parse_ipv4_addresses(output: str) -> str:
    addresses: list[str] = []
    for line in output.splitlines():
        parts = line.split()
        for position, token in enumerate(parts):
            if token == "inet" and position + 1 < len(parts):
                addresses.append(parts[position + 1].split("/", 1)[0])
    return ",".join(addresses)


def run_status(args: argparse.Namespace) -> int:
    existing_namespaces = _netns_names()
    rows: list[list[object]] = []
    namespaces = 0
    leased = 0
    no_lease = 0
    missing_iface = 0
    missing_ns = 0

    for offset in range(args.count):
        index = args.start_index + offset
        ns, ifname, mac = _identity(args, index)
        if ns not in existing_namespaces:
            missing_ns += 1
            continue
        namespaces += 1
        result = _run_capture(["ip", "netns", "exec", ns, "ip", "-4", "-o", "addr", "show", "dev", ifname])
        if result.returncode != 0:
            addresses = "-"
            state = "missing-iface"
            missing_iface += 1
        else:
            parsed = parse_ipv4_addresses(result.stdout)
            if parsed:
                addresses = parsed
                state = "leased"
                leased += 1
            else:
                addresses = "-"
                state = "no-lease"
                no_lease += 1
        rows.append([ns, ifname, mac, addresses, state])

    if rows:
        _print_table("macvlan status", ["namespace", "interface", "mac", "ipv4", "state"], rows, "<<<<<")
        print()
    else:
        print(
            f"macvlan status: no matching client namespaces found "
            f"(prefix {args.prefix}, indices {args.start_index}-{args.start_index + args.count - 1})"
        )
        print()
    _print_table(
        "macvlan status summary",
        ["namespaces", "leased", "no_lease", "missing_iface", "missing_ns"],
        [[namespaces, leased, no_lease, missing_iface, missing_ns]],
        ">>>>>",
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    validate_config(parser, args)
    if args.release and args.action != "down":
        parser.error("--release is only valid with macvlan down")
    client = resolve_client(parser, args)

    if args.dry_run:
        return run_dry_run(args, client)

    if args.action == "up":
        check_up_conflicts(parser, args)

    if args.action == "up":
        return run_up(args, client)
    if args.action == "down":
        return run_down(args)
    return run_status(args)


if __name__ == "__main__":
    raise SystemExit(main())
