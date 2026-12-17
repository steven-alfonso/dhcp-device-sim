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
- Optional: `just` on `PATH` for the `just test` and `just test-e2e` shortcuts. The underlying commands work without it.

## Quick start

Every subcommand supports `--help` and a safe `--dry-run`. Run the repo-local executable directly:

```bash
./dhcp-sim help
./dhcp-sim raw --help
./dhcp-sim perfdhcp --help
./dhcp-sim macvlan --help
```

Output defaults to aligned ASCII tables. Machine-readable per-client results are written separately with `--json-out`. The commands are `raw`, `perfdhcp`, and `macvlan <up|down|status>`; `help`, `-h`, and `--help` print top-level usage. An unknown command, or running with no command, exits `2`.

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

# Request the default 10-minute lease and send DHCPRELEASE after the run
sudo ./dhcp-sim raw --iface eth0 --count 100 --lease-time 600 --release

# Release-load test: 1000 leases, 100 releases each (100,000 frames), paced at 500/s
sudo ./dhcp-sim raw --iface eth0 --count 1000 --release --release-repeat 100 --release-rate 500

# Unpaced release burst for overload/smoke testing (local socket may limit huge bursts)
sudo ./dhcp-sim raw --iface eth0 --count 1000 --release --release-repeat 10
```

#### `dhcp-sim raw` arguments

| Argument | Default | Details |
| --- | --- | --- |
| `--iface IFACE` | `eth0` | Interface to send raw Ethernet frames from. Must be non-empty. |
| `--count N` | `300` | Number of simulated clients. Integer from `1` through `1000`. |
| `--base-mac MAC` | `02:00:00:00:00:00` | Six colon-separated two-digit hex octets. Must be locally administered unicast (`02:...`); the generated range from start index through start index + count − 1 must stay local/unicast and not overflow 48 bits. |
| `--start-index N` | `1` | First client index. Integer from `1` through `16777215`; the last index may not exceed `16777215`. MAC is `base MAC + index`. |
| `--no-client-id` | off | Omit DHCP option 61 from Discover and Request. By default each client sends option 61 as `0x01` followed by its MAC. |
| `--no-broadcast` | off | Clear the DHCP broadcast flag (default sets `0x8000`). Broadcast responses are easiest to capture; without the flag the interface may need promiscuous mode for unicast replies. |
| `--rate RATE` | `50.0` | Clients started per second. Non-negative finite number; `0` means unlimited. Very small positive values whose scheduling interval is not representable are rejected. |
| `--timeout TIMEOUT` | `2.0` | Seconds to wait for each Offer or Ack before retrying or timing out. Must be finite and positive. |
| `--retries N` | `2` | Retries per phase (Discover and Request) after the first attempt. Non-negative integer; total attempts per phase are at most `N + 1`. |
| `--lease-time SECONDS` | `600` | Requested lease duration, 10 minutes by default. Integer from `1` through `4294967295`; sent as DHCP option 51 in Discover and Request. The server may grant a different duration, which is reported as each client's `lease_time`. |
| `--release` | off | After all exchanges complete, send a DHCPRELEASE (message type 7, `ciaddr` set to the leased IP, option 54 set to the server ID, option 61 when Client ID is enabled) for each successful lease, unicast to that server. The summary prints an attempted/sent/failed release table, and JSON `summary` gains a `release` object when this flag is used. Counts cover all release frames sent, so they multiply with `--release-repeat`. A release send failure makes the command exit `1`. Releases can be lost, so they are cleanup best-effort, not a guarantee. |
| `--release-repeat N` | `1` | Number of copies of each successful client's DHCPRELEASE to send, from `1` through `1000`. Requires `--release`. Intended for release-load and server-overload testing; repeated releases use the same client identity and lease address. With 1000 clients and repeat 1000, this can generate up to 1,000,000 release frames. |
| `--release-rate RATE` | `0.0` | DHCPRELEASE frames per second. Must be finite and non-negative; `0` sends as fast as possible as a burst, while a positive value paces release traffic (for example `500` releases/sec). Requires `--release`. Very small positive values whose interval is not representable are rejected. Use pacing for large release storms so the client's local send buffer is not the bottleneck. |
| `--seed N` | none | Non-negative integer seed for repeatable transaction IDs. Without it, random transaction IDs are generated. |
| `--json-out PATH` | none | Write per-client JSON report. Parent directories are created; the path is validated before sending traffic. An unwritable path or directory exits `2`. |
| `--progress-interval SECONDS` | `1.0` | Seconds between live progress tables. Non-negative finite number; `0` disables live progress. |
| `--quiet` | off | Suppress live progress tables. The final summary still prints. |
| `--dry-run` | off | Do not open a socket or send traffic. Prints a configuration table, bounded sample clients (all if `count` ≤ 5, otherwise first 2 and last 3), and `first_mac=`, `last_mac=`, `discover_frame=` lines; exits `0`. |

`--dry-run` does not require root, an interface, or network access. A real run needs root or `CAP_NET_RAW`. Exit codes are `0` when every client gets a lease (and any requested releases send successfully), `1` when any client fails or a requested DHCPRELEASE send fails, and `2` for invalid arguments, an unwritable `--json-out` path, or socket setup failure.

Result statuses in JSON are `ok`, `timeout`, `nak`, `bad_offer`, and `send_error`. The JSON file has a `summary` object and a `clients` array with index, MAC, IP, server ID, lease time, attempts, latency, and error text. When `--release` is passed, `summary.release` contains `attempted`, `sent`, and `failed`; otherwise the JSON shape is unchanged. ACKs that do not match the offered IP and selected server ID are ignored; an initial send failure is recorded as a per-client `send_error` and does not abort the run. Human-readable tables do not change the JSON shape.

### perfdhcp wrapper

Thin wrapper around ISC Kea `perfdhcp` for fast server load and DHCP option/template testing. It prints an aligned configuration/preflight table first (target, interface, clients, exchanges, rate, estimated duration, plus initial-only/scenario/mac-list when relevant) and then runs `perfdhcp`.

```bash
# 300 simulated clients, 300 exchanges, 50 per second
sudo ./dhcp-sim perfdhcp --server 192.0.2.10 --iface eth0 --clients 300 --rate 50

# Print the configuration table and exact perfdhcp command without running it
./dhcp-sim perfdhcp --dry-run --server 192.0.2.10 --iface eth0 \
  --initial-only --mac-list macs.txt --scenario avalanche
```

#### `dhcp-sim perfdhcp` arguments

| Argument | Default | Details |
| --- | --- | --- |
| `--server ADDR` | required | DHCP server address. Must match `[A-Za-z0-9_.:]` followed by `[A-Za-z0-9_.:-]*`; a leading `-` or whitespace is rejected. Appended as the final positional argument to `perfdhcp`. |
| `--iface IFACE` | `eth0` | Outbound interface. Allowed characters are letters, digits, `_`, `.`, `:`, and `-`; passed as `-l IFACE`. |
| `--clients N` | `300` | Simulated clients. Integer from `1` through `1000`; passed as `-R N`. |
| `--exchanges N` | value of `--clients` | Total exchanges. Positive integer; passed as `-n N`. |
| `--rate N` | `50` | Exchanges per second. Positive integer; passed as `-r N`. |
| `--interval N` | `5` | Report interval in seconds. Positive integer; passed as `-t N`. |
| `--mac-list FILE` | none | MAC list file passed as `-M FILE`. For a real run the file must exist and be readable; dry-run skips the read check. |
| `--initial-only` | off | Send only Discover/Offer, passed as `-i`. |
| `--scenario NAME` | none | `basic` or `avalanche`; passed as `--scenario NAME` only when supplied. |
| `--dry-run` | off | Print the configuration table and exact `+ perfdhcp ...` command without checking for `perfdhcp` or executing it; exits `0`. |

The wrapper prints its configuration table before running. Missing or invalid arguments exit `2`; if `perfdhcp` is not on `PATH`, it prints an error and exits `2`. Otherwise it flushes its output and replaces itself with `perfdhcp`, so the final exit status is `perfdhcp`'s status. The wrapper passes `--clients`, `--exchanges`, `--rate`, `--interval`, `--mac-list`, `--initial-only`, and `--scenario` to the matching `perfdhcp` flags; the generated argv matches the requested values. The wrapper does not expose any `perfdhcp` release-related flags; check the installed `perfdhcp` version's options directly if you need lease release from that path, or use a short test lease/reset the test scope between runs. For templates or other `perfdhcp` features not exposed here, use `perfdhcp` directly and follow its documentation; verify flag behavior against the `perfdhcp` version installed on the test host.

### macvlan and network namespaces

Creates one network namespace and one macvlan interface per client, each with its own MAC and full IP stack. Use this when clients must actually hold addresses, answer ARP, and generate traffic, not just complete DHCP.

```bash
# Create 300 clients on a wired lab VLAN
sudo ./dhcp-sim macvlan up --parent eth0 --count 300 --prefix lab --client dhclient

# Show an aligned table of namespace, interface, MAC, IPv4, and lease state
sudo ./dhcp-sim macvlan status --count 300 --prefix lab

# Kill namespace processes, delete namespaces, and remove leftover host interfaces
sudo ./dhcp-sim macvlan down --count 300 --prefix lab

# Best-effort DHCPRELEASE from running dhclient clients before teardown
sudo ./dhcp-sim macvlan down --count 300 --prefix lab --release
```

#### `dhcp-sim macvlan` arguments

The positional action must be `up`, `down`, or `status`. Namespaces are named `<prefix><index>` and interfaces `mv<index>`.

| Argument | Default | Details |
| --- | --- | --- |
| `action` | required | `up` creates clients, `down` removes them and leftover host interfaces, `status` reports namespace/IPv4 state. |
| `--count N` | `300` | Number of clients. Integer from `1` through `1000`. |
| `--parent IFACE` | `eth0` | Physical parent interface for macvlan links. Allowed characters are letters, digits, `_`, `.`, `:`, and `-`; must exist for a real `up`. |
| `--prefix PREFIX` | `dhcpsim` | Namespace name prefix. Must start with a letter, digit, or underscore and contain only letters, digits, `.`, `_`, or `-`. |
| `--start-index N` | `1` | First client index. Integer from `1` through `16777215`; last index may not exceed `16777215`. |
| `--base-mac MAC` | `02:00:00:00:00:00` | Locally administered unicast base MAC. The entire generated range must stay local/unicast and may not carry into a different first octet or overflow 48 bits. |
| `--client NAME` | `auto` | `dhclient`, `udhcpc`, `none`, or `auto`. Applies to `up` (and its dry-run plan). `auto` picks `dhclient`, then `udhcpc`; a real `up` exits `2` if neither is found. Use `none` to create namespaces without starting DHCP clients. |
| `--release` | off | Only valid with `down`; other actions exit `2`. Before teardown, for namespaces with a running `dhclient` process, runs `ip netns exec NS timeout 2 dhclient -r -pf /run/dhcp-sim-NS.pid -lf /run/dhcp-sim-NS.leases mvN` as a best-effort DHCPRELEASE, then continues with normal process termination and cleanup. Each `dhclient` is started with those per-namespace PID and lease files so releases cannot affect other namespaces. Prints an attempted/sent/failed release table; a release command failure makes `down` exit `1`. `udhcpc`, `none`, and namespaces without a running `dhclient` are not released explicitly. |
| `--dry-run` | off | Print configuration, a bounded plan table, summary counts, and commands without root, interfaces, or tool checks; exits `0`. Detailed command lines are capped at the first 5 clients and an omitted-count note is printed for larger runs. |

`up` requires root. Before creating anything it checks for existing namespaces and leftover host interfaces, validates the parent interface, and, when a DHCP client is enabled, checks the selected client binary and `timeout`. It creates each namespace/link, starts `dhclient -1` or `udhcpc -n -q` in the background with a 60 second timeout, prints bounded creation progress, then waits and prints a summary with created/leased/failed counts. Partial setup failures roll back namespaces, links, and client processes created by that run. It exits `0` on success (including `--client none`), `1` if any client fails or a setup command fails, and `2` for invalid arguments or failed preflight checks.

`status` requires root and prints a table with columns `namespace`, `interface`, `mac`, `ipv4`, and `state` (`leased`, `no-lease`, or `missing-iface`) plus summary counts (`namespaces`, `leased`, `no_lease`, `missing_iface`, `missing_ns`). Multiple IPv4 addresses are comma-separated. The MAC column is derived from `--base-mac`/`--start-index`, so pass the same values used with `up`.

`down` requires root. It sends SIGTERM to processes in each matching namespace, waits briefly, escalates to SIGKILL, deletes matching namespaces, and removes leftover host-side `mv<N>` interfaces only when `ip -d link` identifies them as macvlan links with the expected generated MAC; unrelated interfaces with a matching name are skipped with a warning. It prints removed/not-found counts plus a bounded sample table of removed clients. Per-namespace `/run/dhcp-sim-<namespace>.pid` and `.leases` files are removed when a namespace is removed or already missing, and retained when namespace deletion fails so a retry can still release it. With `--release`, it first makes a best-effort DHCPRELEASE for each namespace that has a running `dhclient` process by running `dhclient -r` inside that namespace with a 2 second timeout; the per-namespace `-pf`/`-lf` paths keep `dhclient` instances isolated. This frees the lease before the client disappears when the server honors release. Release is best-effort because the request can be lost or the server may not process it, and only `dhclient` is handled automatically. `down` exits `1` if a deletion or requested release command fails (`0` otherwise).

The lab DHCP server in `tests/lab/fake_dhcp_server.py` defaults to a 600 second (10 minute) lease; use `--lease <seconds>` to make it shorter. For `raw`, `--lease-time` requests 600 seconds by default through DHCP option 51, but the DHCP server always decides the actual granted lease duration.

`--dry-run` is safe without root or interfaces: it prints the configuration table, a bounded sample plan table, summary counts, and the commands that would run.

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
- Use `dhcp-sim raw --release` or `dhcp-sim macvlan down --release` to free leases promptly when cleaning up; releases can be lost, so keep test-scope lease times short (10 minutes is the default requested/lab setting) and clear or reset test leases between runs.
- To validate DHCP server release handling under load, combine `raw --release` with `--release-repeat` and optionally `--release-rate`. Watch server CPU/memory/responsiveness, whether every release is logged or rate-limited cleanly, whether leased pool capacity is freed, and whether the server remains responsive to fresh Discover/Request traffic after the burst. Duplicate releases for an already-released lease should be handled gracefully by the server.
- Clear test leases or wait for expiry between runs so repeated runs measure the same starting state.

## Screenshots

Dry-run terminal screenshots are in `docs/screenshots/`:

- `01-raw-dry-run.png`
- `02-perfdhcp-dry-run.png`
- `03-macvlan-up-dry-run.png`
- `04-macvlan-status-dry-run.png`
- `05-macvlan-down-dry-run.png`

## Development and verification

Run the deterministic test suite from the repository root. It does not require root, a live network, containers, or external Python packages.

```bash
just test
# Equivalent:
python3 -m unittest discover -s tests -v
```

The tests cover MAC generation and caps, DHCP frame encoding/decoding including malformed packets, requested lease time and DHCPRELEASE packet generation, release failure reporting, an in-memory DORA handshake and timeout path, JSON report shape, pure progress/summary table rendering, non-TTY progress rendering, dry-run tables/footers for all subcommands, shared validation, and mocked macvlan status/down/up/rollback and release behavior. `just test` is the regular deterministic test target; `just test-e2e` runs the slower integration lab.

For the repeatable non-dry-run lab inside a rootless Podman container, run:

```bash
just test-e2e
```

`just test-e2e` runs `tests/e2e/run-e2e.sh`, which provisions a fresh isolated container, installs the lab tools inside it, starts the fake DHCP server network, checks raw/macvlan/perfdhcp behavior, and removes the container. It requires Podman and network access for apt inside the container. For the manual step-by-step version, expected leases, timeout checks, cleanup, and caveats, see [TESTING.md](TESTING.md). The live raw-socket and macvlan paths require a privileged lab interface, so verify them there after any change to packet handling, status parsing, or command construction.

For a syntax-only compile check without running tests:

```bash
python3 -m py_compile dhcp-sim lib/*.py tests/lab/fake_dhcp_server.py
```

## Layout

- `dhcp-sim`: Python executable entry point. Adds the repo to `sys.path` and calls the package dispatcher.
- `lib/cli.py`: top-level command dispatch and help text.
- `lib/common.py`: shared 1000-client cap, MAC parsing/generation, and aligned ASCII table helper.
- `lib/dhcp_fleet.py`: stdlib DHCPv4 wire format, transaction state machine, progress/summary renderers, and JSON reporting.
- `lib/perfdhcp.py`: argument validation for the `perfdhcp` wrapper, configuration table, and command construction.
- `lib/macvlan.py`: macvlan namespace lifecycle, tables, rollback, process cleanup, and status parsing.
- `tests/test_cli.py`: regular deterministic unit tests, a fake DHCP transport, and mocked macvlan action tests.
- `tests/e2e/run-e2e.sh`: container-based E2E integration runner used by `just test-e2e`.
- `tests/lab/fake_dhcp_server.py`: minimal stdlib DHCPv4 server for the fake-network lab.
- `justfile`: `just test` runs the regular deterministic suite; `just test-e2e` runs the container lab.
- `TESTING.md`: repeatable fake-network non-dry-run test steps in an isolated Podman container.
- `docs/screenshots/`: rendered dry-run terminal screenshots.
- `AGENTS.md`: repo instructions for coding agents.
