#!/bin/sh
# SPDX-License-Identifier: GPL-3.0-or-later
# End-to-end test of apctl-dhcpsnoop on a bridge, the way an AP uses it: the
# watched interface (cl1, standing in for a wireless interface) is a bridge
# port, the client and the DHCP server sit in their own network namespaces,
# and the server's ACK is unicast to the client. Also recreates the port (as
# `wifi reload` does) and checks capture resumes.
#
# Needs CAP_NET_ADMIN and CAP_SYS_ADMIN in a fresh network namespace:
#   unshare -rn sh bridge-test.sh                          (unprivileged)
#   sudo env SNOOP_USER=nobody unshare -n sh bridge-test.sh   (also tests the
#                                                         privilege drop)
set -eu
HERE=$(cd "$(dirname "$0")" && pwd)
WORK=$(mktemp -d)
# The daemon may run as SNOOP_USER; let it reach its state directory.
chmod 755 "$WORK"
C=""
S=""
D=""
cleanup() {
	for p in $D $C $S; do kill "$p" 2>/dev/null || true; done
	rm -rf "$WORK"
}
trap cleanup EXIT

${CC:-cc} -O2 -std=gnu11 -Wall -Wextra -Werror -o "$WORK/snoopd" \
	"$HERE/../src/main.c" "$HERE/../src/dhcp.c" "$HERE/../src/table.c"

unshare -n sleep 120 & C=$!
unshare -n sleep 120 & S=$!
sleep 0.5

ip link add br0 type bridge
ip link set br0 up
ports() {
	ip link add cl0 type veth peer name cl1
	ip link add sv0 type veth peer name sv1
	ip link set cl0 netns "$C"
	ip link set sv0 netns "$S"
	nsenter -t "$C" -n ip link set cl0 up
	nsenter -t "$S" -n ip link set sv0 up
	for i in cl1 sv1; do ip link set "$i" up; ip link set "$i" master br0; done
}
exchange() { # name ip
	nsenter -t "$C" -n python3 "$HERE/dhcp_frames.py" client cl0 "$1"
	sleep 0.3
	nsenter -t "$S" -n python3 "$HERE/dhcp_frames.py" server sv0 "$2"
	sleep 1.5
}
expect() { # ip name
	if ! grep -q "^52:d1:90:49:85:bf	$1	[0-9]*	[0-9]*	$2\$" "$WORK/st/table.tsv"; then
		echo "FAIL: expected $1 $2 in table:" >&2
		cat "$WORK/st/table.tsv" >&2
		echo "--- daemon log" >&2
		cat "$WORK/log" >&2
		exit 1
	fi
	echo "ok: $1 $2"
}

ports
sleep 1
"$WORK/snoopd" -u "${SNOOP_USER:-}" -i cl1 -v -d "$WORK/st" 2>"$WORK/log" & D=$!
sleep 1.5

exchange phone 192.168.1.50
expect 192.168.1.50 phone

if [ -n "${SNOOP_USER:-}" ]; then
	grep -q '^CapEff:	0000000000002000$' "/proc/$D/status" || { echo "FAIL: CapEff is not CAP_NET_RAW only" >&2; grep Cap "/proc/$D/status" >&2; exit 1; }
	echo "ok: running as $SNOOP_USER with only CAP_NET_RAW"
fi

# Recreate the port, as `wifi reload` recreates wireless interfaces.
ip link del cl1
ip link del sv1
ports
sleep 6 # rescan interval
exchange phone2 192.168.1.51
expect 192.168.1.51 phone2

echo "bridge test passed"
