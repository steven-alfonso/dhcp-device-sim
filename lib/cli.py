"""Top-level CLI dispatch for dhcp-sim."""

from __future__ import annotations

import sys

USAGE = """dhcp-sim: simulate many DHCP clients from one Linux host for lab testing

Usage:
  dhcp-sim raw [options]                      Python raw-socket DHCPv4 client simulator
  dhcp-sim perfdhcp --server ADDR [options]   Wrapper around ISC Kea perfdhcp
  dhcp-sim macvlan <up|down|status> [options] Network-namespace clients with macvlan interfaces
  dhcp-sim help

Run 'dhcp-sim <command> --help' for command options.
Output defaults to aligned human-readable tables; raw also supports --json-out.
Use only on an isolated test VLAN and DHCP scope you control."""
# Keep the exact output above free of trailing whitespace.
USAGE = "\n".join(line.rstrip() for line in USAGE.splitlines())


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        print(USAGE, file=sys.stderr)
        return 2
    command, rest = args[0], args[1:]

    if command == "raw":
        from . import dhcp_fleet

        return dhcp_fleet.main(rest)
    if command == "perfdhcp":
        from . import perfdhcp

        return perfdhcp.main(rest)
    if command == "macvlan":
        from . import macvlan

        return macvlan.main(rest)
    if command in ("help", "-h", "--help"):
        print(USAGE)
        return 0
    print(f"error: unknown command: {command} (try 'dhcp-sim help')", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
