# Agent instructions

This repo provides one user-facing CLI, `dhcp-sim`, for simulating many DHCP clients from one Linux host. It is a lab tool.

## Safety boundary

Run only against an isolated test VLAN and DHCP scope the operator controls. Default to unit tests and `--dry-run` output. Do not run non-dry-run `raw`, `perfdhcp`, or `macvlan` commands against a network unless the human explicitly authorized that test network and interface. These commands can exhaust DHCP pools, fill switch/service tables, and disrupt real clients.

## Verify changes

Run these before claiming a change works:

```bash
python3 -m unittest discover -s tests -v
bash -n dhcp-sim
python3 -m py_compile lib/dhcp_fleet.py
```

These checks do not require root, raw sockets, `perfdhcp`, or a live interface. The real `raw` and `macvlan` paths need a privileged lab machine; say so instead of claiming live verification from unit tests alone. To inspect command construction without a network, use:

```bash
./dhcp-sim raw --dry-run --count 3
./dhcp-sim perfdhcp --dry-run --server 192.0.2.10
./dhcp-sim macvlan up --dry-run --count 3 --client dhclient
./dhcp-sim macvlan down --dry-run --count 3
./dhcp-sim macvlan status --dry-run --count 3
```

## Repo map

- `dhcp-sim` owns the single CLI surface, Bash option parsing, `raw` dispatch to Python, `perfdhcp` argv construction, and `macvlan` namespace lifecycle. It prints commands under `--dry-run` without requiring root, tools, or interfaces.
- `lib/dhcp_fleet.py` owns DHCPv4 frame construction/parsing, deterministic client identities, transaction state, and JSON reporting. It uses only the Python standard library.
- `tests/test_cli.py` owns behavior tests. `FakeDhcpServer` provides an in-memory transport with a fake clock so the DORA state machine and retry path run without a network.
- `README.md` owns user-facing usage and the validation checklist. Keep CLI help, README examples, and tests in sync when flags change.

## Invariants to preserve

- Keep dependencies to Bash, Python standard library, and optional external commands already wrapped (`perfdhcp`, `dhclient`/`udhcpc`, `ip`). Keep everything reachable through `dhcp-sim`; do not add separate user-facing scripts that duplicate it.
- Client MACs are deterministic locally administered unicast addresses derived from `base MAC + client index`. Validate the base and index range in both Bash and Python, and keep MACs unique across clients.
- DHCP parsing faces untrusted wire data: return `None` for malformed frames instead of raising. `decode_options` stops cleanly on truncated options.
- `dhcp-sim raw` exits `0` only when every client gets a lease, `1` when any client fails, and `2` for invalid configuration, an unwritable JSON path, or socket setup errors. Per-client send failures after setup are `send_error` results, not exit `2`.
- `dhcp-sim macvlan` exits `0` on success, `1` when any DHCP client fails to get a lease, and `2` for invalid arguments or failed preflight checks. `up` rolls back resources it created on partial failure; `down` cleans namespaces and leftover host interfaces.
- JSON reports contain top-level `summary` and `clients`; keep statuses explicit (`ok`, `timeout`, `nak`, `bad_offer`, `send_error`) rather than collapsing failures. ACKs must match the offered IP and selected server ID; mismatched ACKs are ignored.
- Every subcommand caps simulated clients at 1000 per run (raw `--count`, perfdhcp `--clients`, macvlan `--count`). Validate numeric arguments with bounded patterns before Bash arithmetic so oversized values cannot wrap. Bash and Python MAC generation must agree, including rejecting ranges that carry into a non-local or multicast first octet.
- Preserve the single-command contract: `dhcp-sim <raw|perfdhcp|macvlan> ...`. New simulation modes belong behind this CLI unless the operator asks to split them out.

## Making changes

When changing wire behavior, add or update packet tests in `PacketTests` and an end-to-end case through `FakeDhcpServer` when the DORA state machine changes. When adding or changing a CLI flag, add a dry-run test and update the relevant help text and README. When changing report fields, update `FleetReport`, the JSON shape test, and README's status/field description.

Known gaps: the Python simulator supports DHCPv4 DORA only (no release/renew, no DHCPv6); `macvlan` is wired-only and leaves namespaces until `down`; `--no-broadcast` may need the interface in promiscuous mode to capture unicast replies; the `perfdhcp` wrapper exposes only a subset of `perfdhcp` options. The `macvlan` rollback and process-cleanup paths require root and a lab interface, so unit tests cover only the dry-run and validation behavior.
