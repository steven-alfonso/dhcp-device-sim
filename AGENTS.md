# Agent instructions

This repo provides one user-facing CLI, `dhcp-sim`, for simulating many DHCP clients from one Linux host. It is a lab tool implemented in Python using only the standard library.

## Safety boundary

Run only against an isolated test VLAN and DHCP scope the operator controls. Default to unit tests and `--dry-run` output. Do not run non-dry-run `raw`, `perfdhcp`, or `macvlan` commands against a network unless the human explicitly authorized that test network and interface. These commands can exhaust DHCP pools, fill switch/service tables, and disrupt real clients.

## Verify changes

Run these before claiming a change works:

```bash
just test
python3 -m py_compile dhcp-sim lib/*.py tests/lab/fake_dhcp_server.py
```

`just test` is the regular deterministic test target. It runs `python3 -m unittest discover -s tests -v` and does not require root, raw sockets, `perfdhcp`, containers, or a live interface.

For the more involved integration checks, run the container lab:

```bash
just test-e2e
```

`just test-e2e` runs `tests/e2e/run-e2e.sh` in a fresh rootless Podman container; it requires Podman and network access for apt inside the container, touches no host interfaces, and removes the container afterward. Manual steps are in [TESTING.md](TESTING.md), which uses `tests/lab/fake_dhcp_server.py`. The real `raw` and `macvlan` paths need a privileged lab machine; say so instead of claiming live verification from unit tests alone. To inspect output and command construction without a network, use:

```bash
./dhcp-sim raw --dry-run --count 3
./dhcp-sim perfdhcp --dry-run --server 192.0.2.10
./dhcp-sim macvlan up --dry-run --count 3 --client dhclient
./dhcp-sim macvlan down --dry-run --count 3
./dhcp-sim macvlan status --dry-run --count 3
```

## Repo map

- `dhcp-sim` is a Python executable entry point that calls `lib.cli.main`.
- `lib/cli.py` owns top-level command dispatch, usage text, and unknown-command handling.
- `lib/common.py` owns the 1000-client cap, strict MAC parsing/generation, and aligned ASCII `format_table` helper shared by all subcommands.
- `lib/dhcp_fleet.py` owns DHCPv4 frame construction/parsing, deterministic client identities, the transaction state machine, JSON reporting, and pure progress/summary table renderers plus the non-TTY-safe live progress renderer.
- `lib/perfdhcp.py` owns `perfdhcp` argument parsing/validation, configuration/preflight table, argv construction, and exec behavior.
- `lib/macvlan.py` owns macvlan argument validation, configuration/plan/progress/status/down tables, namespace lifecycle, preflight conflict checks, rollback, signal escalation, and leftover host interface cleanup.
- `tests/test_cli.py` owns behavior tests. `FakeDhcpServer` provides an in-memory transport with a fake clock so the DORA state machine, retry path, progress snapshots, lease-time option, and DHCPRELEASE paths run without a network; rendering tests cover table alignment and non-TTY output; mocked tests cover macvlan status/down/up/rollback and release behavior.
- `tests/e2e/run-e2e.sh` owns the automated container-based E2E runner behind `just test-e2e`; it checks the fake-network lab invariants and cleans up its container.
- `tests/lab/fake_dhcp_server.py` is the minimal stdlib DHCPv4 server used by the fake-network smoke test; it handles raw-client port 68 traffic, `perfdhcp` port 67 traffic, and DHCPRELEASE, with a 600 second (10 minute) default lease.
- `justfile` owns the `test` recipe (regular deterministic unit tests) and `test-e2e` recipe (container integration lab); `just` with no arguments runs `test`.
- `TESTING.md` owns the manual step-by-step non-dry-run fake-network test procedure in an isolated rootless Podman container, including expected results and lab-only caveats; `just test-e2e` automates it.
- `README.md` owns user-facing usage and the validation checklist. Keep CLI help, README examples, and tests in sync when flags or output tables change.

## Invariants to preserve

- Use only the Python standard library and optional external system commands already wrapped (`perfdhcp`, `ip`, `dhclient`/`udhcpc`, `timeout`). Do not add third-party Python packages or `pip install` requirements. Keep all user-facing behavior behind `dhcp-sim`; do not add separate scripts or user-facing entry points.
- Every subcommand caps simulated clients at 1000 per run (`raw --count`, `perfdhcp --clients`, `macvlan --count`). Validate numeric arguments in Python without wrapping or overflow-prone shell arithmetic; reject oversized values with exit code `2`.
- Client MACs are deterministic locally administered unicast addresses derived from `base MAC + client index`. Validate the base and both ends of the index range using shared Python helpers, and keep MACs unique across clients. `raw`, `perfdhcp`, and `macvlan` must agree on validation.
- DHCP parsing faces untrusted wire data: return `None` for malformed frames instead of raising. `decode_options` stops cleanly on truncated options.
- `dhcp-sim raw` exits `0` only when every client gets a lease and any requested releases send, `1` when any client fails or a requested DHCPRELEASE send fails, and `2` for invalid configuration, an unwritable JSON path, or socket setup errors. Per-client send failures after setup are `send_error` results, not exit `2`.
- `raw` requests a lease time of 600 seconds (10 minutes) by default through option 51, configurable with `--lease-time`; the server still decides the granted lease reported in results. `--release` is opt-in and, after all exchanges finish, sends DHCPRELEASE (type 7, `ciaddr`, server ID, and Client ID when enabled) for each successful lease, then reports attempted/sent/failed counts. `--release-repeat` (1-1000, default 1) multiplies release copies per successful client for release-load testing, and `--release-rate` (default 0, unlimited burst) paces releases per second; both require `--release`. Without `--release`, no release frames are sent.
- `dhcp-sim macvlan` exits `0` on success, `1` when any DHCP client fails to get a lease, a deletion/release command fails, and `2` for invalid arguments or failed preflight checks. `up` rolls back resources it created on partial failure, reaping remaining namespace processes before deletion; `down` cleans namespaces, removes leftover host interfaces only after verifying they are macvlan links with the expected generated MAC, and removes per-namespace `/run/dhcp-sim-*.pid`/`.leases` files for removed or already-missing namespaces (files are retained if namespace deletion fails so a retry can release). `dhclient` is started with per-namespace `-pf`/`-lf` paths so releases remain isolated. `--release` is valid only on `down` and is best-effort: it runs `dhclient -r` only where a running `dhclient` process exists; `udhcpc`, `none`, and missing `dhclient` processes are left to lease expiry.
- JSON reports contain top-level `summary` and `clients`; keep statuses explicit (`ok`, `timeout`, `nak`, `bad_offer`, `send_error`) rather than collapsing failures. ACKs must match the offered IP and selected server ID; mismatched ACKs are ignored. When `--release` is requested, `summary.release` has `attempted`, `sent`, and `failed`; otherwise the JSON shape stays unchanged. Human-readable table output must not otherwise change the JSON shape.
- Default human-facing output is aligned ASCII tables across `raw`, `perfdhcp`, and `macvlan`. Progress views cap client detail to a small bounded sample so hundreds of clients stay readable, and non-TTY progress output must not use ANSI redraw escapes or interleave badly with the final summary.
- `dhcp-sim perfdhcp` prints a configuration/preflight table and must not change the `perfdhcp` argv semantics. Dry-run must remain safe without root, external tools, or interfaces.
- Keep `just test` deterministic and hermetic: regular unit tests must not need root, containers, network, `perfdhcp`, or external Python packages. Put slower container/live checks behind `just test-e2e` and `tests/e2e/run-e2e.sh`, and keep them cleaning up their container even on failure.

## Making changes

When changing wire behavior, add or update packet tests in `PacketTests` and an end-to-end case through `FakeDhcpServer` when the DORA state machine changes. When adding or changing a CLI flag, add a dry-run test and update the relevant help text and README. When changing progress/summary tables, update the pure rendering tests and non-TTY renderer test. When changing report fields, update `FleetReport`, the JSON shape test, and README's status/field description. Keep dry-run and large-count tests bounded. When changing release behavior, cover requested-release success/failure, no-release-by-default, release-repeat/rate validation and pacing, and macvlan `down --release` detection in tests; keep the fake lab server's default lease at 600 seconds unless intentionally changed and documented.

Known gaps: the Python simulator supports DHCPv4 DORA and optional DHCPRELEASE only (no renew, no DHCPv6); `macvlan` is wired-only and leaves namespaces until `down`, and its `--release` path is best-effort for running `dhclient` clients only; the `perfdhcp` wrapper does not expose release-related `perfdhcp` flags (check the installed version directly); `--no-broadcast` may need the interface in promiscuous mode to capture unicast replies; `macvlan status` shows the deterministic MAC derived from `--base-mac`/`--start-index` rather than querying the interface; the `perfdhcp` wrapper exposes only a subset of `perfdhcp` options. Privileged live paths are not exercised by tests; real lab verification is still required after changes there.
