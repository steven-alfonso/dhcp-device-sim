# dhcp-device-sim

Simulate up to 1000 DHCP clients from one Linux host to validate DHCP changes and see how far a lab network or server can scale. One CLI, `dhcp-sim`, wraps three approaches: a Python raw-frame DORA simulator, ISC Kea `perfdhcp`, and full network-namespace clients on macvlan interfaces. Every subcommand rejects more than 1000 clients per run with exit code `2`.

Everything is implemented in Python using only the standard library. There are no third-party Python packages to install. External system commands (`perfdhcp`, `ip`, `dhclient`/`udhcpc`, `timeout`) are invoked as subprocesses when their mode is used.

Use this only on an isolated test VLAN and a DHCP scope you control. Hundreds of simulated clients can exhaust a real pool, trip DHCP snooping or port security, and look like an attack to monitoring.

## Requirements

- Linux with Python 3.10 or newer. Only the Python standard library is required; no `pip install` step.
- Root or `CAP_NET_RAW` for `dhcp-sim raw` and `dhcp-sim perfdhcp`.
- Root for `dhcp-sim macvlan`.
- `perfdhcp` on `PATH` for `dhcp-sim perfdhcp` (from the ISC Kea tools; package name varies by distro).
- `ip` from iproute2, plus `dhclient` or `udhcpc` and `timeout` for `dhcp-sim macvlan up`.

## Quick start

Every subcommand supports `--help` and a safe `--dry-run`. Run the repo-local executable directly:

```bash
./dhcp-sim help
./dhcp-sim raw --help
./dhcp-sim perfdhcp --help
./dhcp-sim macvlan --help
```

Output defaults to aligned ASCII tables. Machine-readable per-client results are written separately with `--json-out`.

### Raw Python simulator

Sends DHCPv4 Discover/Offer/Request/Ack directly on an interface with unique MACs and optional Client IDs. Good for controlling client identity, options, timeouts, and getting per-client JSON results.

Live runs print aligned progress tables with elapsed/started/leased/failed/pending/total counts and a bounded sample of up to 8 client rows showing index, MAC, state, IP, and latency, then an aligned final summary with failure counts and first-failure details. On a TTY the progress block updates in place; redirected output prints separate blocks without ANSI escapes.

```bash
# Inspect configuration, sample clients, and the first packet without touching the network
./dhcp-sim raw --dry-run --count 300 --iface eth0

# Acquire 300 leases at 50 clients per second on a lab VLAN
sudo ./dhcp-sim raw --iface eth0 --count 300 --rate 50 --json-out results/run.json

# Reduce live progress noise, or suppress live progress and keep the final summary
sudo ./dhcp-sim raw --iface eth0 --count 300 --rate 10 --progress-interval 5
sudo ./dhcp-sim raw --iface eth0 --count 300 --quiet

# Test servers that key leases by MAC only, with no option 61
sudo ./dhcp-sim raw --iface eth0 --count 100 --no-client-id
```

Useful options: `--base-mac`, `--start-index`, `--timeout`, `--retries`, `--seed`, `--no-broadcast`, `--rate 0` (unlimited), `--progress-interval SECONDS` (default `1.0`; `0` disables live progress), `--quiet`. `--count` accepts 1 through 1000. `--dry-run` prints a configuration table, a bounded sample-client table, and the `first_mac=`/`last_mac=`/`discover_frame=` lines.

Exit codes: `0` when every client gets a lease, `1` when any client fails, `2` for invalid arguments, an unwritable `--json-out` path, or a socket setup error.

Result statuses in JSON: `ok`, `timeout`, `nak`, `bad_offer`, `send_error`. The JSON file has a `summary` object and a `clients` array with index, MAC, IP, server ID, lease time, attempts, latency, and error text. ACKs that do not match the offered IP and selected server ID are ignored, and a failed initial send is recorded as a per-client `send_error`. Human-readable tables do not change the JSON shape.

### perfdhcp wrapper

Thin wrapper around ISC Kea `perfdhcp` for fast server load and DHCP option/template testing. It prints an aligned configuration/preflight table first (target, interface, clients, exchanges, rate, estimated duration, plus initial-only/scenario/mac-list when relevant) and then runs `perfdhcp`.

```bash
# 300 simulated clients, 300 exchanges, 50 per second
sudo ./dhcp-sim perfdhcp --server 192.0.2.10 --iface eth0 --clients 300 --rate 50

# Print the configuration table and exact perfdhcp command without running it
./dhcp-sim perfdhcp --dry-run --server 192.0.2.10 --iface eth0 \
  --initial-only --mac-list macs.txt --scenario avalanche
```

The wrapper passes `--clients` (1-1000), `--exchanges`, `--rate`, `--interval`, `--mac-list`, `--initial-only`, and `--scenario` to the matching `perfdhcp` flags; the generated argv matches the requested values. For templates or other `perfdhcp` features not exposed here, use `perfdhcp` directly and follow its documentation; verify flag behavior against the `perfdhcp` version installed on the test host.

### macvlan and network namespaces

Creates one network namespace and one macvlan interface per client, each with its own MAC and full IP stack. Use this when clients must actually hold addresses, answer ARP, and generate traffic, not just complete DHCP.

```bash
# Create 300 clients on a wired lab VLAN
sudo ./dhcp-sim macvlan up --parent eth0 --count 300 --prefix lab --client dhclient

# Show an aligned table of namespace, interface, MAC, IPv4, and lease state
sudo ./dhcp-sim macvlan status --count 300 --prefix lab

# Kill namespace processes, delete namespaces, and remove leftover host interfaces
sudo ./dhcp-sim macvlan down --count 300 --prefix lab
```

`up` checks for existing namespaces and leftover host interfaces before creating anything, validates the selected DHCP client binary, starts clients in the background (bounded by a 60 second timeout), waits for them, and exits `1` if any client fails. Partial `up` failures roll back namespaces, links, and client processes created by that run. It prints configuration and bounded creation progress tables, a waiting notice, and a summary with created/leased/failed counts. `--client none` creates namespaces without running a DHCP client. `--client auto` requires `dhclient` or `udhcpc`; use `--client none` explicitly for namespaces only.

`status` prints a table with columns `namespace`, `interface`, `mac`, `ipv4`, and `state` (`leased`, `no-lease`, or `missing-iface`) plus summary counts. Multiple IPv4 addresses are comma-separated. The MAC column is derived from `--base-mac`/`--start-index`, so pass the same values used with `up`.

`down` sends SIGTERM, escalates to SIGKILL after a short wait, deletes matching namespaces, removes leftover host-side `mv<N>` interfaces, and reports removed/not-found counts with a bounded sample table of removed clients.

`--dry-run` is safe without root or interfaces: it prints the configuration table, a bounded sample plan table, summary counts, and the commands that would run, capping detailed command output at the first 5 clients for large counts.

macvlan requires wired Ethernet. Normal Wi-Fi will not pass many MACs through one association. The switch port sees hundreds of MACs from one port, so port security, DHCP snooping, broadcast storm control, or 802.1X may block or disable it. That behavior is worth observing on a deliberately configured test port.

## Choosing an approach

| Goal | Use | What it exercises |
| --- | --- | --- |
| Validate DHCP options, pool, failover, timeouts, unique leases, per-client latency | `dhcp-sim raw` | DHCP control plane from one interface |
| Push the DHCP server hard or reuse Kea `perfdhcp` scenarios/templates | `dhcp-sim perfdhcp` | DHCP server throughput and drop rate |
| Give simulated clients real IP stacks and send ARP/IP traffic | `dhcp-sim macvlan` | DHCP plus gateway ARP/ND and data plane |

The first two send raw frames with spoofed MACs and do not configure IP addresses on the host. They test the DHCP server, relay, switch forwarding, and upstream neighbor learning. They do not test per-port switch capacity or AP association limits, because real clients would be spread across many physical ports. Use multiple client hosts or ports when those limits are part of the test.

## What to check while validating

- Every simulated client gets a distinct IP; duplicate IPs or fewer leases than clients indicate a pool or lease-keying mismatch.
- Expected client count fits the scope; test pool exhaustion deliberately and confirm the server fails cleanly.
- Failures are explained by status (`timeout`, `nak`, etc.); check server logs and packet capture on the server or relay.
- The switch CAM table and DHCP snooping binding table have room for the client count.
- The gateway's ARP/ND cache and neighbor table can hold the clients. Send traffic from `macvlan` namespaces first, because idle DHCP clients may not populate the gateway's ARP table.
- Test DHCP relay paths with relay agents in the path when validating option 82, giaddr, or routed deployments.
- Clear test leases or wait for expiry between runs so repeated runs measure the same starting state.

## Development and verification

Run the tests from the repository root. They do not require root, a live network, or external Python packages.

```bash
python3 -m unittest discover -s tests -v
python3 -m py_compile dhcp-sim lib/*.py
```

The tests cover MAC generation and caps, DHCP frame encoding/decoding including malformed packets, an in-memory DORA handshake and timeout path, JSON report shape, pure progress/summary table rendering, non-TTY progress rendering, dry-run tables/footers for all subcommands, shared validation, and mocked macvlan status/down/up/rollback behavior. The live raw-socket and macvlan paths require a privileged lab interface, so verify them there after any change to packet handling, status parsing, or command construction.

## Layout

- `dhcp-sim`: Python executable entry point. Adds the repo to `sys.path` and calls the package dispatcher.
- `lib/cli.py`: top-level command dispatch and help text.
- `lib/common.py`: shared 1000-client cap, MAC parsing/generation, and aligned ASCII table helper.
- `lib/dhcp_fleet.py`: stdlib DHCPv4 wire format, transaction state machine, progress/summary renderers, and JSON reporting.
- `lib/perfdhcp.py`: argument validation for the `perfdhcp` wrapper, configuration table, and command construction.
- `lib/macvlan.py`: macvlan namespace lifecycle, tables, rollback, process cleanup, and status parsing.
- `tests/test_cli.py`: unit tests, a fake DHCP transport, and mocked macvlan action tests.
- `AGENTS.md`: repo instructions for coding agents.
