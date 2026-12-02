/* SPDX-License-Identifier: GPL-3.0-or-later */
/*
 * Minimal, bounds-checked DHCPv4 parser. Input comes from untrusted
 * wireless clients and servers: every read is checked against the length.
 */
#include <string.h>

#include "dhcp.h"

#define BOOTP_FIXED_LEN 236 /* op..file, before the magic cookie */
#define DHCP_MAGIC 0x63825363u

static uint32_t rd32(const uint8_t *p)
{
	return ((uint32_t)p[0] << 24) | ((uint32_t)p[1] << 16) | ((uint32_t)p[2] << 8) | p[3];
}

static uint16_t rd16(const uint8_t *p)
{
	return (uint16_t)((p[0] << 8) | p[1]);
}

void dhcp_sanitize_name(const uint8_t *in, size_t len, char *out)
{
	size_t o = 0;

	for (size_t i = 0; i < len && o < DHCP_NAME_MAX; i++) {
		uint8_t c = in[i];

		if ((c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') ||
		    (c >= '0' && c <= '9') || c == '-' || c == '_' || c == '.')
			out[o++] = (char)c;
		else if (c == ' ' && o > 0 && out[o - 1] != '-')
			out[o++] = '-';
	}
	/* Names never end in a separator. */
	while (o > 0 && (out[o - 1] == '-' || out[o - 1] == '.'))
		o--;
	out[o] = '\0';
}

/*
 * Option 81 (client FQDN, RFC 4702): flags, rcode1, rcode2, then the name,
 * either ASCII or (E flag) DNS wire format. Keep the first label only, which
 * is the host name.
 */
static void parse_fqdn(const uint8_t *p, size_t len, char *out)
{
	if (len < 4)
		return;
	uint8_t flags = p[0];

	p += 3;
	len -= 3;
	if (flags & 0x04) {
		size_t l = p[0];

		if (l == 0 || l + 1 > len)
			return;
		dhcp_sanitize_name(p + 1, l, out);
		return;
	}
	size_t n = 0;

	while (n < len && p[n] != '.' && p[n] != '\0')
		n++;
	dhcp_sanitize_name(p, n, out);
}

int dhcp_parse(const uint8_t *buf, size_t len, struct dhcp_msg *m)
{
	char fqdn[DHCP_NAME_MAX + 1] = "";

	memset(m, 0, sizeof(*m));
	if (len < BOOTP_FIXED_LEN + 4)
		return -1;
	if (buf[0] != 1 && buf[0] != 2)
		return -1;
	if (buf[1] != 1 || buf[2] != 6) /* Ethernet, 6-byte MAC */
		return -1;
	if (rd32(buf + BOOTP_FIXED_LEN) != DHCP_MAGIC)
		return -1;

	m->op = buf[0];
	memcpy(&m->ciaddr, buf + 12, 4);
	memcpy(&m->yiaddr, buf + 16, 4);
	memcpy(m->chaddr, buf + 28, 6);

	size_t i = BOOTP_FIXED_LEN + 4;

	while (i < len) {
		uint8_t code = buf[i++];

		if (code == 0) /* pad */
			continue;
		if (code == 255) /* end */
			break;
		if (i >= len)
			return -1;
		size_t olen = buf[i++];

		if (olen > len - i)
			return -1;
		const uint8_t *v = buf + i;

		switch (code) {
		case 53:
			if (olen >= 1)
				m->type = v[0];
			break;
		case 51:
			if (olen >= 4)
				m->lease_secs = rd32(v);
			break;
		case 12:
			dhcp_sanitize_name(v, olen, m->name);
			break;
		case 81:
			parse_fqdn(v, olen, fqdn);
			break;
		}
		i += olen;
	}
	if (m->type == 0)
		return -1; /* plain BOOTP, not DHCP */
	if (m->name[0] == '\0' && fqdn[0] != '\0')
		memcpy(m->name, fqdn, sizeof(fqdn));
	return 0;
}

int dhcp_parse_ip(const uint8_t *buf, size_t len, struct dhcp_msg *m)
{
	if (len < 20 || (buf[0] >> 4) != 4)
		return -1;
	size_t ihl = (size_t)(buf[0] & 0x0f) * 4;

	if (ihl < 20 || len < ihl + 8)
		return -1;
	if (buf[9] != 17) /* UDP */
		return -1;
	if (rd16(buf + 6) & 0x3fff) /* MF set or non-zero offset: fragment */
		return -1;
	size_t total = rd16(buf + 2);

	if (total < ihl + 8 || total > len)
		return -1;
	const uint8_t *udp = buf + ihl;
	uint16_t sport = rd16(udp), dport = rd16(udp + 2);

	if (!((sport == 67 || sport == 68) && (dport == 67 || dport == 68)))
		return -1;
	size_t ulen = rd16(udp + 4);

	if (ulen < 8 || ulen > total - ihl)
		return -1;
	return dhcp_parse(udp + 8, ulen - 8, m);
}
