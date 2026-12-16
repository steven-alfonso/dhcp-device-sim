# dhcp-device-sim

Simulate up to 1000 DHCP clients from one Linux host to validate DHCP changes and see how far a lab network or server can scale. One CLI, `dhcp-sim`, wraps three approaches: a Python raw-frame DORA simulator, ISC Kea `perfdhcp`, and full network-namespace clients on macvlan interfaces. Every subcommand rejects more than 1000 clients per run with exit code `2`.

Use this only on an isolated test VLAN and a DHCP scope you control. Hundreds of simulated clients can exhaust a real pool, trip DHCP snooping or port security, and look like an attack to monitoring.

## Requirements

- Linux with Bash and Python 3.10 or newer. `dhcp-sim raw` uses only the Python standard library.
- Root or `CAP_NET_RAW` for `dhcp-sim raw` and `dhcp-sim perfdhcp`.
- Root for `dhcp-sim macvlan`.
- `perfdhcp` on `PATH` for `dhcp-sim perfdhcp` (from the ISC Kea tools; package name varies by distro).
- `dhclient` or `udhcpc` for `dhcp-sim macvlan up --client auto`.

## Quick start

Every subcommand supports `--help` and `--dry-run` where it matters. Run the repo-local executable directly:

```bash
./dhcp-sim help
./dhcp-sim raw --help
./dhcp-sim perfdhcp --help
./dhcp-sim macvlan --help
```

### Raw Python simulator

Sends DHCPv4 Discover/Offer/Request/Ack directly on an interface with unique MACs and optional Client IDs. Good for controlling client identity, options, timeouts, and getting per-client JSON results.

```bash
# Inspect identities and the first packet without touching the network
./dhcp-sim raw --dry-run --count 300 --iface eth0

# Acquire 300 leases at 50 clients per second on a lab VLAN
sudo ./dhcp-sim raw --iface eth0 --count 300 --rate 50 --json-out results/run.json

# Test servers that key leases by MAC only, with no option 61
sudo ./dhcp-sim raw --iface eth0 --count 100 --no-client-id
```

Useful options: `--base-mac`, `--start-index`, `--timeout`, `--retries`, `--seed`, `--no-broadcast`, `--rate 0` (unlimited). `--count` accepts 1 through 1000.

Exit codes: `0` when every client gets a lease, `1` when any client fails, `2` for invalid arguments, an unwritable `--json-out` path, or an interface/socket error.

Result statuses in JSON: `ok`, `timeout`, `nak`, `bad_offer`, `send_error`. The JSON file has a `summary` object and a `clients` array with index, MAC, IP, server ID, lease time, attempts, latency, and error text. ACKs that do not match the offered IP and selected server ID are ignored, and a failed initial send is recorded as a per-client `send_error`.

### perfdhcp wrapper

Thin wrapper around ISC Kea `perfdhcp` for fast server load and DHCP option/template testing. It builds and runs the `perfdhcp` command for you.

```bash
# 300 simulated clients, 300 exchanges, 50 per second
sudo ./dhcp-sim perfdhcp --server 192.0.2.10 --iface eth0 --clients 300 --rate 50

# Discover/Offer only, using a fixed MAC list and avalanche mode
./dhcp-sim perfdhcp --dry-run --server 192.0.2.10 --iface eth0 \
  --initial-only --mac-list macs.txt --scenario avalanche
```

The wrapper passes `--clients` (1-1000), `--exchanges`, `--rate`, `--interval`, `--mac-list`, `--initial-only`, and `--scenario` to the matching `perfdhcp` flags. For templates or other `perfdhcp` features not exposed here, use `perfdhcp` directly and follow `perfdhcp` documentation; verify flag behavior against the `perfdhcp` version installed on the test host.

### macvlan and network namespaces

Creates one network namespace and one macvlan interface per client, each with its own MAC and full IP stack. Use this when clients must actually hold addresses, answer ARP, and generate traffic, not just complete DHCP.

```bash
# Create 300 clients on a wired lab VLAN
sudo ./dhcp-sim macvlan up --parent eth0 --count 300 --prefix lab --client dhclient

# Show IPv4 addresses in each client namespace
sudo ./dhcp-sim macvlan status --count 300 --prefix lab

# Kill namespace processes and delete the namespaces and macvlan interfaces
sudo ./dhcp-sim macvlan down --count 300 --prefix lab
```

`up` checks for existing namespaces and leftover host interfaces before creating anything, validates the selected DHCP client binary, starts clients in the background (bounded by a 60 second timeout), waits for them, and exits `1` if any client fails to acquire a lease. Partial `up` failures roll back namespaces, links, and client processes created by that run. `--client none` creates namespaces without running a DHCP client. `--client auto` requires `dhclient` or `udhcpc`; use `--client none` explicitly for namespaces only. `down` sends SIGTERM, escalates to SIGKILL after a short wait, deletes the namespaces, and removes any leftover host-side `mv<N>` interfaces. `--dry-run` prints the commands without executing them.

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

Run the tests from the repository root. They do not require root, a live network, or external packages.

```bash
python3 -m unittest discover -s tests -v
bash -n dhcp-sim
python3 -m py_compile lib/dhcp_fleet.py
```

The tests cover MAC generation, DHCP frame encoding/decoding including malformed packets, an in-memory DORA handshake and timeout path, JSON report shape, and all CLI dry-run paths. The live raw-socket and macvlan paths require a privileged lab interface, so verify them there after any change to packet handling or command construction.

## Layout

- `dhcp-sim`: single executable CLI. Dispatches `raw`, builds and runs `perfdhcp`, and implements `macvlan` namespace actions in Bash.
- `lib/dhcp_fleet.py`: Python standard-library DHCPv4 wire format, client plans, transaction state machine, and JSON reporting.
- `tests/test_cli.py`: unit tests and a fake DHCP transport used for handshake and timeout tests.
- `AGENTS.md`: repo instructions for coding agents.
