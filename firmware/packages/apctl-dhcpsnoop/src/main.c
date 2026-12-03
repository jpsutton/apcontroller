/* SPDX-License-Identifier: GPL-3.0-or-later */
/*
 * apctl-dhcpsnoop: learn wireless clients' IPv4 addresses and host names by
 * watching the DHCP traffic an access point bridges, and keep them in a small
 * table the apcontroller agent reads.
 *
 * Capture point: one packet socket per wireless interface (those with a
 * phy80211 link), bound with ETH_P_ALL. On an AP the wireless interfaces are
 * bridge ports, and the bridge consumes every frame it forwards before
 * protocol-specific (ETH_P_IP) sockets run, so only an ETH_P_ALL tap on the
 * port itself sees the client's DISCOVER/REQUEST (received on the port) and
 * the server's unicast OFFER/ACK (transmitted on the port). No IP address is
 * needed on any VLAN.
 *
 * Cost: an in-kernel BPF filter passes only IPv4 UDP 67/68 to user space, so
 * the daemon itself wakes for a few packets per client per lease renewal.
 * The kernel runs that filter for every frame on the wireless interfaces and
 * clones each transmitted frame once to do so (as for tcpdump).
 *
 * Interfaces come and go on every `wifi reload`, so they are rescanned every
 * few seconds. The daemon runs as an unprivileged user and keeps only
 * CAP_NET_RAW, which opening sockets for new interfaces needs.
 */
#include <arpa/inet.h>
#include <errno.h>
#include <grp.h>
#include <linux/capability.h>
#include <linux/filter.h>
#include <linux/if_ether.h>
#include <linux/if_packet.h>
#include <net/if.h>
#include <poll.h>
#include <pwd.h>
#include <signal.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/prctl.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <syslog.h>
#include <time.h>
#include <unistd.h>

#include "dhcp.h"
#include "table.h"

#define DEFAULT_DIR "/var/run/apctl-dhcpsnoop"
#define TABLE_FILE "table.tsv"
#define MAX_SOCKS 32
#define MAX_NAMED 16
#define RESCAN_SECS 5
#define DRAIN_MAX 64

static volatile sig_atomic_t stop;
static int verbose;
static int use_syslog;

struct tap {
	int fd;
	int ifindex;              /* 0 = every interface (-a) */
	char name[IF_NAMESIZE];
};

static struct tap taps[MAX_SOCKS];
static int ntaps;

/* Interface selection: -a (one socket on every interface), -i names, or the
 * default of every wireless interface. */
static int all_ifaces;
static const char *named[MAX_NAMED];
static int nnamed;

static void logmsg(int prio, const char *fmt, ...)
{
	va_list ap;

	if (prio == LOG_DEBUG && !verbose)
		return;
	va_start(ap, fmt);
	if (use_syslog) {
		vsyslog(prio, fmt, ap);
	} else {
		vfprintf(stderr, fmt, ap);
		fputc('\n', stderr);
	}
	va_end(ap);
}

static void on_signal(int sig)
{
	(void)sig;
	stop = 1;
}

/*
 * Accept IPv4/UDP, not fragmented, with source or destination port 67 or 68.
 * The socket is SOCK_DGRAM, so offsets start at the IP header, for received
 * and transmitted frames alike; the ethertype comes from skb->protocol.
 */
static int attach_filter(int fd)
{
	static struct sock_filter code[] = {
		BPF_STMT(BPF_LD | BPF_H | BPF_ABS, SKF_AD_OFF + SKF_AD_PROTOCOL),
		BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, ETH_P_IP, 0, 11),  /* IPv4? */
		BPF_STMT(BPF_LD | BPF_B | BPF_ABS, 9),                 /* ip proto */
		BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, 17, 0, 9),         /* udp? */
		BPF_STMT(BPF_LD | BPF_H | BPF_ABS, 6),                 /* flags+frag */
		BPF_JUMP(BPF_JMP | BPF_JSET | BPF_K, 0x1fff, 7, 0),
		BPF_STMT(BPF_LDX | BPF_B | BPF_MSH, 0),                /* x = ihl*4 */
		BPF_STMT(BPF_LD | BPF_H | BPF_IND, 0),                 /* udp sport */
		BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, 67, 5, 0),
		BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, 68, 4, 0),
		BPF_STMT(BPF_LD | BPF_H | BPF_IND, 2),                 /* udp dport */
		BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, 67, 2, 0),
		BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, 68, 1, 0),
		BPF_STMT(BPF_RET | BPF_K, 0),
		BPF_STMT(BPF_RET | BPF_K, 0xffff),
	};
	struct sock_fprog prog = { .len = sizeof(code) / sizeof(code[0]), .filter = code };

	return setsockopt(fd, SOL_SOCKET, SO_ATTACH_FILTER, &prog, sizeof(prog));
}

/* Open a tap on ifindex (0 = every interface). The filter is attached before
 * the socket is bound, so it never queues unfiltered frames. */
static int open_tap(int ifindex)
{
	struct sockaddr_ll sll = {
		.sll_family = AF_PACKET,
		.sll_protocol = htons(ETH_P_ALL),
		.sll_ifindex = ifindex,
	};
	int fd = socket(AF_PACKET, SOCK_DGRAM | SOCK_CLOEXEC | SOCK_NONBLOCK, 0);

	if (fd < 0)
		return -1;
	if (attach_filter(fd) != 0 || bind(fd, (struct sockaddr *)&sll, sizeof(sll)) != 0) {
		int e = errno;

		close(fd);
		errno = e;
		return -1;
	}
	return fd;
}

static void close_tap(int i, const char *why)
{
	logmsg(LOG_INFO, "stopped watching %s (%s)", taps[i].name[0] ? taps[i].name : "all interfaces", why);
	close(taps[i].fd);
	taps[i] = taps[--ntaps];
}

static int is_wifi_name(const char *name)
{
	char path[64 + IF_NAMESIZE];

	snprintf(path, sizeof(path), "/sys/class/net/%s/phy80211", name);
	return access(path, F_OK) == 0;
}

static int wanted(const char *name)
{
	if (nnamed == 0)
		return is_wifi_name(name);
	for (int i = 0; i < nnamed; i++)
		if (!strcmp(named[i], name))
			return 1;
	return 0;
}

static int have_tap(int ifindex)
{
	for (int i = 0; i < ntaps; i++)
		if (taps[i].ifindex == ifindex)
			return 1;
	return 0;
}

/* Bring the set of taps in line with the interfaces present now. */
static void rescan(void)
{
	char name[IF_NAMESIZE];

	if (all_ifaces) {
		if (ntaps == 0) {
			int fd = open_tap(0);

			if (fd < 0) {
				logmsg(LOG_ERR, "packet socket: %s", strerror(errno));
				return;
			}
			taps[ntaps++] = (struct tap){ .fd = fd, .ifindex = 0 };
			logmsg(LOG_INFO, "watching all interfaces");
		}
		return;
	}

	/* Drop taps whose interface is gone or no longer wanted (an ifindex can
	 * be reused by a different interface after a reload). */
	for (int i = 0; i < ntaps;) {
		if (!if_indextoname((unsigned int)taps[i].ifindex, name) || strcmp(name, taps[i].name) ||
		    !wanted(name)) {
			close_tap(i, "interface gone");
			continue;
		}
		i++;
	}

	struct if_nameindex *ifs = if_nameindex();

	if (!ifs)
		return;
	for (struct if_nameindex *it = ifs; it->if_index != 0 && ntaps < MAX_SOCKS; it++) {
		int ifindex = (int)it->if_index;

		if (have_tap(ifindex) || !wanted(it->if_name))
			continue;
		int fd = open_tap(ifindex);

		if (fd < 0) {
			logmsg(LOG_WARNING, "watching %s: %s", it->if_name, strerror(errno));
			continue;
		}
		taps[ntaps].fd = fd;
		taps[ntaps].ifindex = ifindex;
		snprintf(taps[ntaps].name, sizeof(taps[ntaps].name), "%s", it->if_name);
		ntaps++;
		logmsg(LOG_INFO, "watching %s", it->if_name);
	}
	if_freenameindex(ifs);
}

/* Switch to user, keeping only CAP_NET_RAW (new taps after a wifi reload). */
static int drop_privileges(const char *user, const char *dir)
{
	struct passwd *pw = getpwnam(user);
	struct __user_cap_header_struct hdr = { .version = _LINUX_CAPABILITY_VERSION_3 };
	struct __user_cap_data_struct data[_LINUX_CAPABILITY_U32S_3];

	if (!pw) {
		logmsg(LOG_ERR, "unknown user %s", user);
		return -1;
	}
	if (chown(dir, pw->pw_uid, pw->pw_gid) != 0) {
		logmsg(LOG_ERR, "chown %s: %s", dir, strerror(errno));
		return -1;
	}
	if (prctl(PR_SET_KEEPCAPS, 1, 0, 0, 0) != 0 ||
	    setgroups(0, NULL) != 0 || setgid(pw->pw_gid) != 0 || setuid(pw->pw_uid) != 0) {
		logmsg(LOG_ERR, "dropping privileges: %s", strerror(errno));
		return -1;
	}
	memset(data, 0, sizeof(data));
	data[CAP_TO_INDEX(CAP_NET_RAW)].permitted = CAP_TO_MASK(CAP_NET_RAW);
	data[CAP_TO_INDEX(CAP_NET_RAW)].effective = CAP_TO_MASK(CAP_NET_RAW);
	if (syscall(SYS_capset, &hdr, data) != 0) {
		logmsg(LOG_ERR, "capset: %s", strerror(errno));
		return -1;
	}
	prctl(PR_SET_KEEPCAPS, 0, 0, 0, 0);
	prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0);
	if (setuid(0) == 0) {
		logmsg(LOG_ERR, "privileges were not dropped");
		return -1;
	}
	return 0;
}

static void usage(const char *prog)
{
	fprintf(stderr,
		"usage: %s [-d dir] [-u user] [-i ifname]... [-a] [-s] [-v]\n"
		"  -d dir     state directory (default " DEFAULT_DIR "), table in dir/" TABLE_FILE "\n"
		"  -u user    user to run as, keeping only CAP_NET_RAW (default nobody;\n"
		"             \"\" keeps the current user, for tests only)\n"
		"  -i ifname  watch this interface instead of every wireless one (repeatable)\n"
		"  -a         watch every interface with one socket (debugging)\n"
		"  -s         log to syslog\n"
		"  -v         log every DHCP message seen\n",
		prog);
}

/* Read one frame from tap t. Returns -1 when nothing was queued. */
static int handle(const struct tap *t, struct table *table, time_t now)
{
	static uint8_t buf[2048];
	struct sockaddr_ll sll;
	socklen_t sl = sizeof(sll);
	ssize_t n = recvfrom(t->fd, buf, sizeof(buf), MSG_TRUNC, (struct sockaddr *)&sll, &sl);
	struct dhcp_msg m;

	if (n < 0)
		return -1;
	if (n == 0 || (size_t)n > sizeof(buf) || dhcp_parse_ip(buf, (size_t)n, &m) != 0)
		return 0;
	int changed = table_apply(table, &m, now);

	if (verbose) {
		char ip[INET_ADDRSTRLEN] = "", ifn[IF_NAMESIZE];
		struct in_addr a = { .s_addr = m.yiaddr ? m.yiaddr : m.ciaddr };
		const char *dev = t->name[0] ? t->name
			: if_indextoname((unsigned int)sll.sll_ifindex, ifn) ? ifn : "?";

		inet_ntop(AF_INET, &a, ip, sizeof(ip));
		logmsg(LOG_DEBUG, "%s %s type %d %02x:%02x:%02x:%02x:%02x:%02x %s %s%s",
		       dev, sll.sll_pkttype == PACKET_OUTGOING ? "out" : "in", m.type,
		       m.chaddr[0], m.chaddr[1], m.chaddr[2], m.chaddr[3], m.chaddr[4], m.chaddr[5],
		       ip, m.name, changed ? " (updated)" : "");
	}
	return 0;
}

int main(int argc, char **argv)
{
	const char *dir = DEFAULT_DIR, *user = "nobody";
	int opt;
	char path[512];
	static struct table table;

	while ((opt = getopt(argc, argv, "d:u:i:asvh")) != -1) {
		switch (opt) {
		case 'd': dir = optarg; break;
		case 'u': user = optarg; break;
		case 'i':
			if (nnamed == MAX_NAMED || strlen(optarg) >= IF_NAMESIZE) {
				usage(argv[0]);
				return 2;
			}
			named[nnamed++] = optarg;
			break;
		case 'a': all_ifaces = 1; break;
		case 's': use_syslog = 1; break;
		case 'v': verbose = 1; break;
		default: usage(argv[0]); return opt == 'h' ? 0 : 2;
		}
	}
	if (use_syslog)
		openlog("apctl-dhcpsnoop", LOG_PID, LOG_DAEMON);
	if (snprintf(path, sizeof(path), "%s/%s", dir, TABLE_FILE) >= (int)sizeof(path)) {
		logmsg(LOG_ERR, "state directory path too long");
		return 1;
	}
	if (mkdir(dir, 0755) != 0 && errno != EEXIST) {
		logmsg(LOG_ERR, "mkdir %s: %s", dir, strerror(errno));
		return 1;
	}

	table_init(&table);
	FILE *f = fopen(path, "r");

	if (f) {
		table_read(&table, f);
		fclose(f);
	}

	/* Fail early if packet sockets cannot be opened at all. */
	int probe = socket(AF_PACKET, SOCK_DGRAM | SOCK_CLOEXEC, 0);

	if (probe < 0) {
		logmsg(LOG_ERR, "packet socket: %s", strerror(errno));
		return 1;
	}
	close(probe);
	if (getuid() == 0 && user[0] && drop_privileges(user, dir) != 0)
		return 1;

	struct sigaction sa = { .sa_handler = on_signal };

	sigaction(SIGTERM, &sa, NULL);
	sigaction(SIGINT, &sa, NULL);
	signal(SIGPIPE, SIG_IGN);

	/* Write the (possibly reloaded) table so readers see a file at once. */
	table.dirty = 1;
	time_t last_expire = 0, last_scan = 0;

	logmsg(LOG_INFO, "table %s", path);
	while (!stop) {
		time_t now = time(NULL);

		if (now - last_scan >= RESCAN_SECS) {
			rescan();
			last_scan = now;
		}

		struct pollfd pfd[MAX_SOCKS];
		int n = ntaps;

		for (int i = 0; i < n; i++)
			pfd[i] = (struct pollfd){ .fd = taps[i].fd, .events = POLLIN };
		int r = poll(pfd, (nfds_t)n, 1000);

		now = time(NULL);
		if (r < 0 && errno != EINTR) {
			logmsg(LOG_ERR, "poll: %s", strerror(errno));
			break;
		}
		/* Backwards, so close_tap's swap-with-last keeps pfd[] aligned. */
		for (int i = r > 0 ? n - 1 : -1; i >= 0; i--) {
			if (pfd[i].revents & POLLIN)
				for (int k = 0; k < DRAIN_MAX && handle(&taps[i], &table, now) == 0; k++)
					;
			/* The interface was deleted (ENETDOWN) or the socket broke. */
			if (pfd[i].revents & (POLLERR | POLLHUP | POLLNVAL))
				close_tap(i, "socket error");
		}
		if (now - last_expire >= 60) {
			table_expire(&table, now);
			last_expire = now;
		}
		/* At most one write per second, only when something changed. */
		if (table.dirty) {
			if (table_save(&table, path) == 0)
				table.dirty = 0;
			else
				logmsg(LOG_WARNING, "writing %s: %s", path, strerror(errno));
		}
	}
	if (table.dirty)
		table_save(&table, path);
	while (ntaps > 0)
		close(taps[--ntaps].fd);
	return 0;
}
