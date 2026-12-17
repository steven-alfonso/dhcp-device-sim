# Testing dhcp-sim without a real network

Use this lab to exercise the non-dry-run paths (`raw`, `macvlan up/status/down`, and the `perfdhcp` wrapper) inside an isolated rootless Podman container. It creates a fake L2 network with veth pairs and a bridge, plus a small Python DHCPv4 server from `tests/lab/fake_dhcp_server.py`. Nothing here touches host interfaces.

These are integration/smoke checks, not a replacement for the deterministic unit tests in `just test` (`python3 -m unittest discover -s tests -v`).

Run all steps automatically in a fresh rootless Podman container with:

```bash
just test-e2e
```

That runs `tests/e2e/run-e2e.sh`, checks the same raw, timeout, release, macvlan, client-none, and perfdhcp behaviors, and removes the container on exit. It requires Podman and network access for apt inside the container. The manual walkthrough below is useful when debugging a failure or adapting the lab.

## 1. Start the lab container

From the repository root:

```bash
export REPO="$PWD"
podman rm -f dhcp-lab >/dev/null 2>&1 || true
podman run -d --name dhcp-lab \
  --cap-add NET_ADMIN --cap-add NET_RAW --cap-add SYS_ADMIN \
  -v "$REPO:/repo:ro" docker.io/library/debian:13.8-slim sleep infinity
```

Install the lab tools inside the container. `kea-admin` is only needed for the optional `perfdhcp` wrapper check:

```bash
podman exec dhcp-lab sh -c '
  apt-get update -qq &&
  DEBIAN_FRONTEND=noninteractive apt-get install -y -qq \
    python3 iproute2 isc-dhcp-client iputils-ping procps kea-admin
'
```

## 2. Work around rootless-container `ip netns exec`

Inside this rootless container, `ip netns exec` fails when it tries to mount `/sys` (`mount of /sys failed: Operation not permitted`). On a real root host no shim is needed. Put this wrapper first on `PATH` for the lab commands; it only rewrites `ip netns exec` to `nsenter` and delegates every other `ip` call unchanged:

```bash
podman exec dhcp-lab sh -c '
mkdir -p /tmp/ipwrap
cat > /tmp/ipwrap/ip <<"EOF"
#!/bin/sh
if [ "$1" = "netns" ] && [ "$2" = "exec" ]; then
  ns="$3"
  shift 3
  exec /usr/bin/nsenter --net="/var/run/netns/$ns" "$@"
fi
exec /usr/sbin/ip "$@"
EOF
chmod +x /tmp/ipwrap/ip
'
export LAB_PATH="/tmp/ipwrap:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
```

## 3. Create the fake network

Create one isolated L2 segment for raw clients (`rawsrv`/`rawcli`, client side in a `rawclient` namespace) and one bridge segment for macvlan clients (`br0`, with `srv0`/`srvbr` as the server attachment):

```bash
podman exec dhcp-lab sh -c '
  set -e
  ip link add br0 type bridge
  ip link set br0 up

  ip link add srv0 type veth peer name srvbr
  ip link set srvbr master br0
  ip addr add 10.77.2.1/24 dev srv0
  ip link set srv0 up
  ip link set srvbr up

  ip link add rawsrv type veth peer name rawcli
  ip link set rawsrv up
  ip addr add 10.77.1.1/24 dev rawsrv

  ip netns add rawclient
  ip link set rawcli netns rawclient
  nsenter --net=/var/run/netns/rawclient ip link set lo up
  nsenter --net=/var/run/netns/rawclient ip link set rawcli up
  nsenter --net=/var/run/netns/rawclient ip addr add 10.77.1.50/24 dev rawcli
'
```

Start the two DHCP servers. The raw server uses pool `10.77.1.100-150`; the macvlan server uses `10.77.2.100-150`.

```bash
podman exec -d dhcp-lab sh -c '
  python3 /repo/tests/lab/fake_dhcp_server.py \
    --iface rawsrv --server-ip 10.77.1.1 \
    --pool-start 10.77.1.100 --pool-end 10.77.1.150 \
    > /tmp/server-raw.log 2>&1
'
podman exec -d dhcp-lab sh -c '
  python3 /repo/tests/lab/fake_dhcp_server.py \
    --iface srv0 --server-ip 10.77.2.1 \
    --pool-start 10.77.2.100 --pool-end 10.77.2.150 \
    > /tmp/server-macvlan.log 2>&1
'
sleep 0.5
podman exec dhcp-lab sh -c 'cat /tmp/server-raw.log /tmp/server-macvlan.log'
```

Both logs should contain `listening on ...` before continuing. Both servers default to a 600 second (10 minute) lease; add `--lease <seconds>` to the server commands if a shorter test lease is desired.

## 4. Raw simulator checks

Success path: expect exit `0` and 20 unique leases.

```bash
podman exec dhcp-lab env PATH="$LAB_PATH" \
  nsenter --net=/var/run/netns/rawclient sh -c '
    cd /repo &&
    ./dhcp-sim raw --iface rawcli --count 20 --rate 50 \
      --timeout 1.5 --retries 1 --json-out /tmp/raw.json
  '
echo "raw_success_exit=$?"

podman exec -i dhcp-lab python3 - <<'PY'
import json
data = json.load(open("/tmp/raw.json"))
print(data["summary"])
print(data["clients"][0], data["clients"][-1])
PY
```

Failure path: create a disconnected veth pair inside the client namespace; expect exit `1`, status `timeout`, and a first-failure table.

```bash
podman exec dhcp-lab env PATH="$LAB_PATH" \
  nsenter --net=/var/run/netns/rawclient sh -c '
    set +e
    ip link add dead0 type veth peer name dead1
    ip link set dead0 up
    ip link set dead1 up
    cd /repo
    ./dhcp-sim raw --iface dead0 --count 1 --rate 0 --timeout 0.2 --retries 0 --quiet
    rc=$?
    ip link del dead0
    exit $rc
  '
echo "raw_timeout_exit=$?"   # expect 1
```

Check the server saw the requests, then verify opt-in DHCPRELEASE cleanup. A release run should report `attempted 2`, `sent 2`, `failed 0` and the server log should log `type=7->release`:

```bash
podman exec dhcp-lab sh -c 'tail -20 /tmp/server-raw.log'

podman exec dhcp-lab env PATH="$LAB_PATH" \
  nsenter --net=/var/run/netns/rawclient sh -c '
    cd /repo &&
    ./dhcp-sim raw --iface rawcli --count 2 --rate 10 \
      --timeout 1.5 --release --quiet
  '
echo "raw_release_exit=$?"   # expect 0

podman exec dhcp-lab sh -c 'grep "type=7->release" /tmp/server-raw.log | tail -5'
```

To exercise release load, repeat each client's release and pace the burst. Two clients with 25 copies generate 50 release frames at 500 per second; the summary should show `attempted 50`, `sent 50`, `failed 0`, and the fake server should log 50 new `type=7->` events (first release accepted, duplicates ignored), which is 52 total lines including the two earlier releases:

```bash
podman exec dhcp-lab env PATH="$LAB_PATH" \
  nsenter --net=/var/run/netns/rawclient sh -c '
    cd /repo &&
    ./dhcp-sim raw --iface rawcli --count 2 --start-index 30 --rate 10 \
      --timeout 1.5 --release --release-repeat 25 --release-rate 500 --quiet
  '
echo "raw_release_load_exit=$?"   # expect 0

podman exec dhcp-lab sh -c 'grep -c "type=7->" /tmp/server-raw.log'
```

## 5. macvlan checks

Create three real namespaces with `dhclient` leases. Expect exit `0`, three `leased` rows in `status`, and no leftover namespaces or host interfaces after `down --release`:

```bash
podman exec dhcp-lab env PATH="$LAB_PATH" sh -c '
  cd /repo && ./dhcp-sim macvlan up --parent br0 --count 3 --prefix lab --client dhclient
'
echo "macvlan_up_exit=$?"

podman exec dhcp-lab env PATH="$LAB_PATH" sh -c '
  cd /repo && ./dhcp-sim macvlan status --parent br0 --prefix lab --count 3
'
echo "macvlan_status_exit=$?"

podman exec dhcp-lab env PATH="$LAB_PATH" sh -c '
  cd /repo && ./dhcp-sim macvlan down --parent br0 --prefix lab --count 3 --release
'
echo "macvlan_down_exit=$?"

podman exec dhcp-lab sh -c '
  echo "--- remaining namespaces ---"
  ip netns list
  echo "--- remaining mv/lab links ---"
  ip -br link show | grep -E "mv|lab" || echo none
  echo "--- server log ---"
  tail -20 /tmp/server-macvlan.log
'
```

Expected: `up` reports `leased 3`, `failed 0`; `status` lists three leases from `10.77.2.100` through `10.77.2.102` as `leased` (namespace-to-IP order may vary with DISCOVER timing); `down` reports `removed 3` and, when `dhclient` processes are still running in the namespaces, a `macvlan down DHCP release` table with `attempted 3`, `sent 3`, `failed 0`; no namespaces or links remain. `--release` is best-effort and only handles running `dhclient` processes; `udhcpc` and `none` clients are not released explicitly. The server log should show the resulting exchange and three `type=7->release` events covering the same three addresses, in any order. Each `dhclient` uses per-namespace PID and lease files under `/run/dhcp-sim-<namespace>.*` so releasing one namespace cannot kill another namespace's client.

Check the `--client none` path creates namespaces without DHCP and reports `no-lease`:

```bash
podman exec dhcp-lab env PATH="$LAB_PATH" sh -c '
  cd /repo &&
  ./dhcp-sim macvlan up --parent br0 --count 1 --prefix nolab --client none >/tmp/nolab-up.out &&
  ./dhcp-sim macvlan status --parent br0 --prefix nolab --count 1 &&
  ./dhcp-sim macvlan down --parent br0 --prefix nolab --count 1 >/tmp/nolab-down.out
'
echo "macvlan_none_exit=$?"
```

## 6. Optional `perfdhcp` wrapper check

`perfdhcp` sends DHCP with UDP source and destination port `67` and unicasts to the server MAC, so the lab server handles that style too. Run from the `rawclient` namespace with a configured IPv4 address:

```bash
podman exec dhcp-lab env PATH="$LAB_PATH" \
  nsenter --net=/var/run/netns/rawclient sh -c '
    cd /repo &&
    ./dhcp-sim perfdhcp --server 10.77.1.1 --iface rawcli \
      --clients 4 --rate 5 --interval 2
  '
echo "perfdhcp_exit=$?"
podman exec dhcp-lab sh -c 'tail -20 /tmp/server-raw.log'
```

The wrapper should print its configuration table, run `perfdhcp`, and pass through `perfdhcp`'s exit status. Against this tiny single-threaded Python server, `perfdhcp` may report one dropped offer and exit `3` because of synthetic-server timing; that is not a wrapper argument failure. Confirm the server log shows the corresponding `DISCOVER/OFFER` and `REQUEST/ACK` exchanges. If you need a cleaner run, try adding `--perfdhcp-delay 0.02` to the server command or lowering the client count/rate.

## 7. Tear down

```bash
podman rm -f dhcp-lab
```

Remove any temporary files you created outside the container if desired. The lab container has its own network namespace, so deleting it removes the fake bridge, veths, and namespaces; the host network is untouched.

## Known lab caveats

- The `ip netns exec` wrapper in step 2 is only for rootless containers that cannot remount `/sys`. On a real root lab host, use normal `ip netns exec` and skip it.
- `macvlan status` derives the MAC column from `--base-mac` and `--start-index`; always use the same values for `up`, `status`, and `down`.
- `dhclient -1` can leave short-lived defunct processes in a container whose PID 1 does not reap children (`sleep infinity`). On a normal host init reaps them; this is not a `dhcp-sim` failure.
- `macvlan down --release` is best-effort: it only runs `dhclient -r` where a running `dhclient` process is found in the namespace, with a 2 second timeout; `udhcpc`, `none`, or namespaces whose client already exited are not released explicitly. Per-namespace `-pf`/`-lf` paths isolate `dhclient` PID and lease files. DHCPRELEASE itself can be lost or ignored by the server, so keep test lease times short and reset test scopes between runs.
- In the fake network, the DHCP server IP is assigned to `srv0`, not `br0`, so unicast DHCPRELEASE packets reach the raw-socket server and are logged instead of being consumed by the bridge host stack.
- The synthetic Python DHCP server is intentionally minimal: no relay, no renewal state machine, no conflict detection, and no DHCPv6. It logs DHCPRELEASE and returns the released IP to its local free list on a later discover, but it exists to prove the non-dry-run client paths and lease exchange, not to validate a DHCP server implementation.
