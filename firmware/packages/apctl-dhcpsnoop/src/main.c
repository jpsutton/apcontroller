/* SPDX-License-Identifier: GPL-3.0-or-later */
/*
 * apctl-dhcpsnoop: learn wireless clients' IPv4 addresses and host names by
 * watching the DHCP traffic an access point bridges, and keep them in a small
 * table the apcontroller agent reads.
 *
 * A packet socket with an in-kernel BPF filter passes only UDP 67/68 to user
 * space, so the cost is a few packets per client per lease renewal. Only
 * frames on wireless interfaces (those with a phy80211 link) are used, which
 * covers every SSID and VLAN without an IP address on any of them.
 * Privileges are dropped right after the socket is opened.
 */
#include <arpa/inet.h>
#include <errno.h>
#include <grp.h>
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
#include <sys/socket.h>
#include <sys/stat.h>
#include <syslog.h>
#include <time.h>
#include <unistd.h>

#include "dhcp.h"
#include "table.h"

#define DEFAULT_DIR "/var/run/apctl-dhcpsnoop"
#define TABLE_FILE "table.tsv"
#define IFCACHE_MAX 64
#define IFCACHE_TTL 30

static volatile sig_atomic_t stop;
static int verbose;
static int use_syslog;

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
 * The socket is SOCK_DGRAM, so offsets start at the IP header.
 */
static int attach_filter(int fd)
{
	static struct sock_filter code[] = {
		BPF_STMT(BPF_LD | BPF_B | BPF_ABS, 9),           /* ip proto */
		BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, 17, 0, 9),   /* udp? */
		BPF_STMT(BPF_LD | BPF_H | BPF_ABS, 6),           /* flags+frag */
		BPF_JUMP(BPF_JMP | BPF_JSET | BPF_K, 0x1fff, 7, 0),
		BPF_STMT(BPF_LDX | BPF_B | BPF_MSH, 0),          /* x = ihl*4 */
		BPF_STMT(BPF_LD | BPF_H | BPF_IND, 0),           /* udp sport */
		BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, 67, 5, 0),
		BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, 68, 4, 0),
		BPF_STMT(BPF_LD | BPF_H | BPF_IND, 2),           /* udp dport */
		BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, 67, 2, 0),
		BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, 68, 1, 0),
		BPF_STMT(BPF_RET | BPF_K, 0),
		BPF_STMT(BPF_RET | BPF_K, 0xffff),
	};
	struct sock_fprog prog = { .len = sizeof(code) / sizeof(code[0]), .filter = code };

	return setsockopt(fd, SOL_SOCKET, SO_ATTACH_FILTER, &prog, sizeof(prog));
}

static struct {
	int ifindex;
	int wifi;
	time_t checked;
} ifcache[IFCACHE_MAX];

/* Is ifindex a wireless interface? Cached; interfaces come and go on wifi reload. */
static int is_wifi(int ifindex, time_t now)
{
	char name[IF_NAMESIZE], path[64 + IF_NAMESIZE];
	int slot = ifindex % IFCACHE_MAX;

	if (ifcache[slot].ifindex == ifindex && now - ifcache[slot].checked < IFCACHE_TTL)
		return ifcache[slot].wifi;
	int wifi = 0;

	if (if_indextoname((unsigned int)ifindex, name)) {
		snprintf(path, sizeof(path), "/sys/class/net/%s/phy80211", name);
		wifi = access(path, F_OK) == 0;
	}
	ifcache[slot].ifindex = ifindex;
	ifcache[slot].wifi = wifi;
	ifcache[slot].checked = now;
	return wifi;
}

static int drop_privileges(const char *user, const char *dir)
{
	struct passwd *pw = getpwnam(user);

	if (!pw) {
		logmsg(LOG_ERR, "unknown user %s", user);
		return -1;
	}
	if (chown(dir, pw->pw_uid, pw->pw_gid) != 0) {
		logmsg(LOG_ERR, "chown %s: %s", dir, strerror(errno));
		return -1;
	}
	if (setgroups(0, NULL) != 0 || setgid(pw->pw_gid) != 0 || setuid(pw->pw_uid) != 0) {
		logmsg(LOG_ERR, "dropping privileges: %s", strerror(errno));
		return -1;
	}
	if (setuid(0) == 0) {
		logmsg(LOG_ERR, "privileges were not dropped");
		return -1;
	}
	return 0;
}

static void usage(const char *prog)
{
	fprintf(stderr,
		"usage: %s [-d dir] [-u user] [-a] [-s] [-v]\n"
		"  -d dir   state directory (default " DEFAULT_DIR "), table in dir/" TABLE_FILE "\n"
		"  -u user  user to run as after opening the socket (default nobody;\n"
		"           \"\" keeps the current user, for tests only)\n"
		"  -a       use DHCP seen on every interface, not only wireless ones\n"
		"  -s       log to syslog\n"
		"  -v       log every binding change\n",
		prog);
}

int main(int argc, char **argv)
{
	const char *dir = DEFAULT_DIR, *user = "nobody";
	int all_ifaces = 0, opt;
	char path[512];
	static struct table table;

	while ((opt = getopt(argc, argv, "d:u:asvh")) != -1) {
		switch (opt) {
		case 'd': dir = optarg; break;
		case 'u': user = optarg; break;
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

	int fd = socket(AF_PACKET, SOCK_DGRAM | SOCK_CLOEXEC, htons(ETH_P_IP));

	if (fd < 0) {
		logmsg(LOG_ERR, "packet socket: %s", strerror(errno));
		return 1;
	}
	if (attach_filter(fd) != 0) {
		logmsg(LOG_ERR, "attaching BPF filter: %s", strerror(errno));
		return 1;
	}
	if (getuid() == 0 && user[0] && drop_privileges(user, dir) != 0)
		return 1;

	struct sigaction sa = { .sa_handler = on_signal };

	sigaction(SIGTERM, &sa, NULL);
	sigaction(SIGINT, &sa, NULL);
	signal(SIGPIPE, SIG_IGN);

	/* Write the (possibly reloaded) table so readers see a file at once. */
	table.dirty = 1;
	time_t last_expire = 0;
	uint8_t buf[2048];

	logmsg(LOG_INFO, "watching DHCP on %s interfaces, table %s",
	       all_ifaces ? "all" : "wireless", path);
	while (!stop) {
		struct pollfd pfd = { .fd = fd, .events = POLLIN };
		int r = poll(&pfd, 1, 1000);
		time_t now = time(NULL);

		if (r > 0 && (pfd.revents & POLLIN)) {
			struct sockaddr_ll sll;
			socklen_t sl = sizeof(sll);
			ssize_t n = recvfrom(fd, buf, sizeof(buf), MSG_TRUNC, (struct sockaddr *)&sll, &sl);
			struct dhcp_msg m;

			if (n > 0 && (size_t)n <= sizeof(buf) &&
			    (all_ifaces || is_wifi(sll.sll_ifindex, now)) &&
			    dhcp_parse_ip(buf, (size_t)n, &m) == 0 &&
			    table_apply(&table, &m, now)) {
				char ip[INET_ADDRSTRLEN] = "";
				struct in_addr a = { .s_addr = m.yiaddr ? m.yiaddr : m.ciaddr };

				inet_ntop(AF_INET, &a, ip, sizeof(ip));
				logmsg(LOG_DEBUG, "type %d %02x:%02x:%02x:%02x:%02x:%02x %s %s",
				       m.type, m.chaddr[0], m.chaddr[1], m.chaddr[2], m.chaddr[3],
				       m.chaddr[4], m.chaddr[5], ip, m.name);
			}
		} else if (r < 0 && errno != EINTR) {
			logmsg(LOG_ERR, "poll: %s", strerror(errno));
			break;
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
	close(fd);
	return 0;
}
