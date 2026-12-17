#!/usr/bin/env bash
# Repeatable fake-network E2E lab for dhcp-sim. Requires rootless podman and network access for apt.
set -u

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
CONTAINER="dhcp-e2e-$$"
LAB_PATH="/tmp/ipwrap:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
PASS=0
FAIL=0

cleanup() {
  podman rm -f "$CONTAINER" >/dev/null 2>&1 || true
}
trap cleanup EXIT

record() {
  local rc=$1 name=$2
  if [ "$rc" -eq 0 ]; then
    echo "PASS: $name"
    PASS=$((PASS + 1))
  else
    echo "FAIL: $name" >&2
    FAIL=$((FAIL + 1))
  fi
}

check() {
  local name=$1
  shift
  if "$@"; then
    record 0 "$name"
  else
    record 1 "$name"
  fi
}

if ! command -v podman >/dev/null 2>&1; then
  echo "error: podman is required for test-e2e" >&2
  exit 2
fi

podman rm -f "$CONTAINER" >/dev/null 2>&1 || true
podman run -d --name "$CONTAINER" --cap-add NET_ADMIN --cap-add NET_RAW --cap-add SYS_ADMIN \
  -v "$REPO:/repo:ro" docker.io/library/debian:13.8-slim sleep infinity >/dev/null || exit 1

podman exec "$CONTAINER" sh -c '
  apt-get update -qq &&
  DEBIAN_FRONTEND=noninteractive apt-get install -y -qq \
    python3 iproute2 isc-dhcp-client iputils-ping procps kea-admin
' >/tmp/e2e-apt.log 2>&1 || {
  echo "FAIL: package install" >&2
  tail -20 /tmp/e2e-apt.log >&2
  exit 1
}
rm -f /tmp/e2e-apt.log

podman exec "$CONTAINER" sh -c '
  set -e
  mkdir -p /tmp/ipwrap
  cat > /tmp/ipwrap/ip <<"EOF"
#!/bin/sh
if [ "$1" = "netns" ] && [ "$2" = "exec" ]; then
  ns="$3"; shift 3
  exec /usr/bin/nsenter --net="/var/run/netns/$ns" "$@"
fi
exec /usr/sbin/ip "$@"
EOF
  chmod +x /tmp/ipwrap/ip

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
' || { echo "FAIL: network setup" >&2; exit 1; }

podman exec -d "$CONTAINER" sh -c \
  'python3 /repo/tests/lab/fake_dhcp_server.py --iface rawsrv --server-ip 10.77.1.1 --pool-start 10.77.1.100 --pool-end 10.77.1.150 >/tmp/server-raw.log 2>&1'
podman exec -d "$CONTAINER" sh -c \
  'python3 /repo/tests/lab/fake_dhcp_server.py --iface srv0 --server-ip 10.77.2.1 --pool-start 10.77.2.100 --pool-end 10.77.2.150 >/tmp/server-macvlan.log 2>&1'
sleep 0.6
check "fake DHCP servers listening" podman exec "$CONTAINER" sh -c \
  'grep -q "listening on rawsrv" /tmp/server-raw.log && grep -q "listening on srv0" /tmp/server-macvlan.log'

# 1. Raw success
out=$(podman exec "$CONTAINER" env PATH="$LAB_PATH" \
  nsenter --net=/var/run/netns/rawclient sh -c '
    cd /repo && ./dhcp-sim raw --iface rawcli --count 20 --rate 50 \
      --timeout 1.5 --retries 1 --json-out /tmp/raw.json
  ' 2>&1); rc=$?
record "$rc" "raw 20-client run exits 0"

json_out=$(podman exec -i "$CONTAINER" python3 - <<'PY' 2>&1
import json, sys
d = json.load(open("/tmp/raw.json"))
s = d["summary"]
ips = [c["ip"] for c in d["clients"] if c["status"] == "ok"]
lease_ok = all(c["lease_time"] == 600 for c in d["clients"])
ok = (
    s["total"] == 20 and s["ok"] == 20 and s["failed"] == 0
    and len(set(ips)) == 20 and lease_ok and "release" not in s
)
print(s, "unique_ips", len(set(ips)), "lease_times", sorted({c["lease_time"] for c in d["clients"]}))
sys.exit(0 if ok else 1)
PY
); rc=$?
echo "$json_out"
record "$rc" "raw JSON has 20 unique 600s leases"

# 2. Raw timeout path
out=$(podman exec "$CONTAINER" env PATH="$LAB_PATH" \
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
  ' 2>&1); rc=$?
check "raw timeout path exits 1" test "$rc" -eq 1
check "raw timeout summary reports timeout" sh -c \
  'test "$1" -eq 1 && printf "%s" "$2" | grep -q "timeout" && printf "%s" "$2" | grep -q "no offer after 1 attempts"' _ "$rc" "$out"

# 3. Raw release path
out=$(podman exec "$CONTAINER" env PATH="$LAB_PATH" \
  nsenter --net=/var/run/netns/rawclient sh -c '
    cd /repo && ./dhcp-sim raw --iface rawcli --count 2 --rate 10 \
      --timeout 1.5 --release --quiet
  ' 2>&1); rc=$?
record "$rc" "raw --release exits 0"
check "raw --release prints release table" sh -c \
  'printf "%s" "$1" | grep -q "DHCP release" && printf "%s" "$1" | grep -Eq "^[[:space:]]+2[[:space:]]+2[[:space:]]+0$"' _ "$out"
check "fake raw server logged 2 releases" sh -c \
  'test "$(podman exec "$1" sh -c "grep -c \"type=7->released\" /tmp/server-raw.log")" -eq 2' _ "$CONTAINER"

# 3b. Raw release load: 5 clients x 10 copies, paced at 500/s = 50 frames
before=$(podman exec "$CONTAINER" sh -c 'grep -c "type=7->" /tmp/server-raw.log')
out=$(podman exec "$CONTAINER" env PATH="$LAB_PATH" \
  nsenter --net=/var/run/netns/rawclient sh -c '
    cd /repo && ./dhcp-sim raw --iface rawcli --count 5 --start-index 30 --rate 20 \
      --timeout 2 --release --release-repeat 10 --release-rate 500 --quiet
  ' 2>&1); rc=$?
record "$rc" "raw release-load run exits 0"
check "raw release load reports 50/50/0" sh -c \
  'printf "%s" "$1" | grep -q "DHCP release" && printf "%s" "$1" | grep -Eq "^[[:space:]]+50[[:space:]]+50[[:space:]]+0$"' _ "$out"
after=$(podman exec "$CONTAINER" sh -c 'grep -c "type=7->" /tmp/server-raw.log')
record "$([ $((after - before)) -eq 50 ]; echo $?)" "raw release load logged 50 release frames"

# 4. macvlan up/status/down --release
out=$(podman exec "$CONTAINER" env PATH="$LAB_PATH" sh -c \
  'cd /repo && ./dhcp-sim macvlan up --parent br0 --count 3 --prefix lab --client dhclient' 2>&1); rc=$?
record "$rc" "macvlan up exits 0"
check "macvlan up leased 3" sh -c \
  'printf "%s" "$1" | grep -Eq "^leased[[:space:]]+3$" && printf "%s" "$1" | grep -Eq "^failed[[:space:]]+0$"' _ "$out"

out=$(podman exec "$CONTAINER" env PATH="$LAB_PATH" sh -c \
  'cd /repo && ./dhcp-sim macvlan status --parent br0 --prefix lab --count 3' 2>&1); rc=$?
check "macvlan status lists 3 leased" sh -c \
  'test "$1" -eq 0 && test "$(printf "%s" "$2" | grep -cE "leased$")" -eq 3' _ "$rc" "$out"

out=$(podman exec "$CONTAINER" env PATH="$LAB_PATH" sh -c \
  'cd /repo && ./dhcp-sim macvlan down --parent br0 --prefix lab --count 3 --release' 2>&1); rc=$?
record "$rc" "macvlan down --release exits 0"
check "macvlan down --release reports 3/3/0" sh -c \
  'printf "%s" "$1" | grep -q "macvlan down DHCP release" && printf "%s" "$1" | grep -Eq "^[[:space:]]+3[[:space:]]+3[[:space:]]+0$"' _ "$out"
check "fake macvlan server logged 3 releases" sh -c \
  'test "$(podman exec "$1" sh -c "grep -c \"type=7->released\" /tmp/server-macvlan.log")" -eq 3' _ "$CONTAINER"
check "macvlan teardown removed namespaces and run files" sh -c '
  extra_ns=$(podman exec "$1" sh -c "ip netns list" | awk "{print \$1}" | grep -v "^rawclient$" || true)
  [ -z "$extra_ns" ] &&
  ! podman exec "$1" sh -c "ls /run/dhcp-sim-* >/dev/null 2>&1" &&
  ! podman exec "$1" sh -c "ip -br link show | grep -Eq \"^(mv|lab)\""
' _ "$CONTAINER"

# 5. macvlan client none
out=$(podman exec "$CONTAINER" env PATH="$LAB_PATH" sh -c '
  cd /repo &&
  ./dhcp-sim macvlan up --parent br0 --count 1 --prefix nolab --client none >/tmp/nolab-up.out &&
  ./dhcp-sim macvlan status --parent br0 --prefix nolab --count 1 &&
  ./dhcp-sim macvlan down --parent br0 --prefix nolab --count 1 >/tmp/nolab-down.out
' 2>&1); rc=$?
check "macvlan client none reports no-lease" sh -c \
  'test "$1" -eq 0 && printf "%s" "$2" | grep -q "no-lease"' _ "$rc" "$out"

# 6. perfdhcp wrapper with stdout redirected (verifies flush before exec)
out=$(podman exec "$CONTAINER" env PATH="$LAB_PATH" \
  nsenter --net=/var/run/netns/rawclient sh -c '
    cd /repo && ./dhcp-sim perfdhcp --server 10.77.1.1 --iface rawcli \
      --clients 4 --rate 5 --interval 2
  ' 2>&1); rc=$?
check "perfdhcp wrapper prints config table before exec" sh -c \
  'printf "%s" "$1" | grep -q "perfdhcp configuration" && printf "%s" "$1" | grep -q "running perfdhcp"' _ "$out"
check "perfdhcp wrapper ran real perfdhcp exchanges" sh -c \
  'test "$(podman exec "$1" sh -c "grep -c \"style=67 .*type=1->2\" /tmp/server-raw.log")" -ge 1' _ "$CONTAINER"
if [ "$rc" -eq 0 ] || [ "$rc" -eq 3 ]; then
  record 0 "perfdhcp exit status is pass-through 0 or expected synthetic drop 3"
else
  record 1 "perfdhcp exit status is pass-through 0 or expected synthetic drop 3"
fi
echo "INFO: perfdhcp exit status was $rc"

echo "E2E summary: PASS=$PASS FAIL=$FAIL"
[ "$FAIL" -eq 0 ]
