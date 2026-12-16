"""perfdhcp wrapper subcommand for dhcp-sim."""

from __future__ import annotations

import argparse
import os
import re
import shlex
import shutil
import sys
from pathlib import Path

from .common import MAX_CLIENTS, format_table

IFACE_RE = re.compile(r"^[A-Za-z0-9_.:-]+$")
SERVER_RE = re.compile(r"^[A-Za-z0-9_.:][A-Za-z0-9_.:-]*$")


def _int_in_range(option: str, minimum: int, maximum: int | None = None):
    def parse(value: str) -> int:
        try:
            number = int(value, 10)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"{option} must be a positive integer") from exc
        if number < minimum or (maximum is not None and number > maximum):
            if maximum is None:
                raise argparse.ArgumentTypeError(f"{option} must be a positive integer")
            raise argparse.ArgumentTypeError(f"{option} must be between {minimum} and {maximum}")
        return number

    return parse


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dhcp-sim perfdhcp",
        description=(
            "Wrap perfdhcp to send DHCPv4 DORA exchanges from many simulated clients.\n"
            "Prints a configuration/preflight table before running perfdhcp."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--server", metavar="ADDR", default=None, help="DHCP server address (required)")
    parser.add_argument("--iface", default="eth0", help="outbound interface (default: eth0)")
    parser.add_argument(
        "--clients",
        type=_int_in_range("--clients", 1, MAX_CLIENTS),
        default=300,
        metavar="N",
        help=f"simulated clients, 1-{MAX_CLIENTS}, passed as -R (default: 300)",
    )
    parser.add_argument("--exchanges", type=_int_in_range("--exchanges", 1), default=None, metavar="N", help="total exchanges, passed as -n (default: clients)")
    parser.add_argument("--rate", type=_int_in_range("--rate", 1), default=50, metavar="N", help="exchanges per second, passed as -r (default: 50)")
    parser.add_argument("--interval", type=_int_in_range("--interval", 1), default=5, metavar="N", help="report interval seconds, passed as -t (default: 5)")
    parser.add_argument("--mac-list", default=None, metavar="FILE", help="MAC list file, passed as -M")
    parser.add_argument("--initial-only", action="store_true", help="Discover/Offer only, passed as -i")
    parser.add_argument("--scenario", choices=("basic", "avalanche"), default=None, help="perfdhcp scenario")
    parser.add_argument("--dry-run", action="store_true", help="print configuration and perfdhcp command without running it")
    return parser


def build_command(args: argparse.Namespace) -> list[str]:
    exchanges = args.exchanges if args.exchanges is not None else args.clients
    command = [
        "perfdhcp",
        "-4",
        "-l",
        args.iface,
        "-R",
        str(args.clients),
        "-r",
        str(args.rate),
        "-n",
        str(exchanges),
        "-t",
        str(args.interval),
    ]
    if args.initial_only:
        command.append("-i")
    if args.mac_list:
        command.extend(["-M", args.mac_list])
    if args.scenario:
        command.extend(["--scenario", args.scenario])
    command.append(args.server)
    return command


def format_config(args: argparse.Namespace) -> str:
    exchanges = args.exchanges if args.exchanges is not None else args.clients
    rows: list[list[object]] = [
        ["target", args.server],
        ["interface", args.iface],
        ["clients", args.clients],
        ["exchanges", exchanges],
        ["rate_per_s", args.rate],
        ["estimated_duration", f"{exchanges / args.rate:.1f}s"],
        ["initial_only", "yes" if args.initial_only else "no"],
    ]
    if args.scenario:
        rows.append(["scenario", args.scenario])
    if args.mac_list:
        rows.append(["mac_list", args.mac_list])
    if args.dry_run:
        rows.append(["dry_run", "yes"])
    return "perfdhcp configuration\n" + "\n".join(format_table(["setting", "value"], rows, "<>"))


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.server is None:
        parser.error("perfdhcp requires --server ADDR")
    if not SERVER_RE.fullmatch(args.server):
        parser.error(f"invalid --server value: {args.server}")
    if not IFACE_RE.fullmatch(args.iface):
        parser.error(f"invalid interface name: {args.iface}")
    if args.exchanges is None:
        args.exchanges = args.clients
    if args.mac_list and not args.dry_run:
        try:
            with Path(args.mac_list).open("rb"):
                pass
        except OSError:
            parser.error(f"cannot read MAC list file: {args.mac_list}")

    command = build_command(args)
    print(format_config(args))
    print()

    if args.dry_run:
        print("dry-run: perfdhcp command")
        print("+ " + shlex.join(command))
        return 0

    if shutil.which("perfdhcp") is None:
        print("error: perfdhcp not found in PATH", file=sys.stderr)
        return 2
    print("running perfdhcp")
    sys.stdout.flush()
    os.execvp(command[0], command)


if __name__ == "__main__":
    raise SystemExit(main())
