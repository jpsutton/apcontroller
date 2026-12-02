/* SPDX-License-Identifier: GPL-3.0-or-later */
#ifndef APCTL_DHCP_H
#define APCTL_DHCP_H

#include <stddef.h>
#include <stdint.h>

#define DHCP_NAME_MAX 63

/* DHCP message types (option 53). */
enum {
	DHCP_DISCOVER = 1,
	DHCP_OFFER = 2,
	DHCP_REQUEST = 3,
	DHCP_DECLINE = 4,
	DHCP_ACK = 5,
	DHCP_NAK = 6,
	DHCP_RELEASE = 7,
	DHCP_INFORM = 8,
};

struct dhcp_msg {
	int op;              /* 1 = BOOTREQUEST, 2 = BOOTREPLY */
	int type;            /* option 53, 0 when absent */
	uint8_t chaddr[6];   /* client MAC */
	uint32_t ciaddr;     /* network byte order */
	uint32_t yiaddr;     /* network byte order */
	uint32_t lease_secs; /* option 51, 0 when absent */
	char name[DHCP_NAME_MAX + 1]; /* option 12 or 81, sanitised; "" when absent */
};

/*
 * Parse one IPv4 packet (starting at the IP header) carrying a DHCP message
 * over UDP port 67/68. Returns 0 and fills *m on success, -1 when the packet
 * is not a well-formed Ethernet DHCP message. Never reads past buf[len-1].
 */
int dhcp_parse_ip(const uint8_t *buf, size_t len, struct dhcp_msg *m);

/*
 * Parse a BOOTP/DHCP payload (the UDP payload). Same contract as above.
 */
int dhcp_parse(const uint8_t *buf, size_t len, struct dhcp_msg *m);

/*
 * Copy a client-supplied host name into out (size DHCP_NAME_MAX + 1),
 * keeping only [A-Za-z0-9._-] and truncating. The result never contains
 * whitespace, quotes or control characters.
 */
void dhcp_sanitize_name(const uint8_t *in, size_t len, char *out);

#endif
