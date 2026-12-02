/* SPDX-License-Identifier: GPL-3.0-or-later */
/* Host-built unit tests for the parser and table: make -C test */
#include <arpa/inet.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "../src/dhcp.h"
#include "../src/table.h"

static int failures;

#define CHECK(cond)                                                          \
	do {                                                                 \
		if (!(cond)) {                                               \
			fprintf(stderr, "%s:%d: CHECK failed: %s\n", __FILE__, \
				__LINE__, #cond);                            \
			failures++;                                          \
		}                                                            \
	} while (0)

static const uint8_t MAC[6] = { 0x02, 0xce, 0x43, 0x8c, 0x18, 0xa6 };

/* Build a BOOTP/DHCP payload. opts is the raw option bytes (without end). */
static size_t build(uint8_t *b, int op, const uint8_t *mac, const char *yi,
		    const char *ci, const uint8_t *opts, size_t olen)
{
	memset(b, 0, 236);
	b[0] = (uint8_t)op;
	b[1] = 1;
	b[2] = 6;
	if (ci)
		inet_pton(AF_INET, ci, b + 12);
	if (yi)
		inet_pton(AF_INET, yi, b + 16);
	memcpy(b + 28, mac, 6);
	b[236] = 0x63; b[237] = 0x82; b[238] = 0x53; b[239] = 0x63;
	memcpy(b + 240, opts, olen);
	b[240 + olen] = 255;
	return 240 + olen + 1;
}

/* Wrap a payload in IPv4 + UDP headers. */
static size_t wrap(uint8_t *out, const uint8_t *payload, size_t plen, int sport, int dport)
{
	size_t total = 20 + 8 + plen;

	memset(out, 0, 28);
	out[0] = 0x45;
	out[2] = (uint8_t)(total >> 8);
	out[3] = (uint8_t)total;
	out[8] = 64;
	out[9] = 17;
	out[20] = (uint8_t)(sport >> 8); out[21] = (uint8_t)sport;
	out[22] = (uint8_t)(dport >> 8); out[23] = (uint8_t)dport;
	out[24] = (uint8_t)((plen + 8) >> 8); out[25] = (uint8_t)(plen + 8);
	memcpy(out + 28, payload, plen);
	return total;
}

static void test_request_and_ack(void)
{
	uint8_t p[600], ip[700];
	struct dhcp_msg m;
	struct table t;
	const uint8_t req_opts[] = { 53, 1, 3, 12, 17, 'f', 'r', 'o', 'n', 't', 'd', 'o', 'o', 'r', '-',
				     'w', 'y', 'z', 'e', '-', 'v', '3' };
	const uint8_t ack_opts[] = { 53, 1, 5, 51, 4, 0, 0, 0x0e, 0x10 }; /* 3600 s */

	table_init(&t);
	size_t n = build(p, 1, MAC, NULL, NULL, req_opts, sizeof(req_opts));

	CHECK(dhcp_parse_ip(ip, wrap(ip, p, n, 68, 67), &m) == 0);
	CHECK(m.type == DHCP_REQUEST);
	CHECK(!strcmp(m.name, "frontdoor-wyze-v3"));
	CHECK(table_apply(&t, &m, 1000) == 1);
	CHECK(t.n == 1 && t.e[0].ip == 0);

	n = build(p, 2, MAC, "192.168.1.83", NULL, ack_opts, sizeof(ack_opts));
	CHECK(dhcp_parse_ip(ip, wrap(ip, p, n, 67, 68), &m) == 0);
	CHECK(m.type == DHCP_ACK && m.lease_secs == 3600);
	CHECK(table_apply(&t, &m, 1000) == 1);
	CHECK(t.n == 1);
	struct in_addr a = { .s_addr = t.e[0].ip };

	CHECK(!strcmp(inet_ntoa(a), "192.168.1.83"));
	CHECK(t.e[0].expires == 4600);
	CHECK(!strcmp(t.e[0].name, "frontdoor-wyze-v3"));

	/* Kept through the grace period, dropped after it. */
	CHECK(table_expire(&t, 4600 + TABLE_GRACE_SECS) == 0 && t.n == 1);
	CHECK(table_expire(&t, 4601 + TABLE_GRACE_SECS) == 1 && t.n == 0);
}

static void test_fqdn_and_sanitize(void)
{
	uint8_t p[600];
	struct dhcp_msg m;
	/* Option 81, E flag (wire format): "\x06laptop\x04home\x00" */
	const uint8_t wire[] = { 53, 1, 1, 81, 15, 0x05, 0, 0, 6, 'l', 'a', 'p', 't', 'o', 'p', 4, 'h', 'o', 'm', 'e' };
	/* Option 81 ASCII, and a hostile option 12 that must lose to nothing: 12 wins when present. */
	const uint8_t ascii[] = { 53, 1, 1, 81, 13, 0x00, 0, 0, 'p', 'h', 'o', 'n', 'e', '.', 'l', 'a', 'n', 0 };

	CHECK(dhcp_parse(p, build(p, 1, MAC, NULL, NULL, wire, sizeof(wire)), &m) == 0);
	CHECK(!strcmp(m.name, "laptop"));
	CHECK(dhcp_parse(p, build(p, 1, MAC, NULL, NULL, ascii, sizeof(ascii) - 1), &m) == 0);
	CHECK(!strcmp(m.name, "phone"));

	char out[DHCP_NAME_MAX + 1];
	const char *evil = "Jared's \"iPhone\"\t<script>\n";

	dhcp_sanitize_name((const uint8_t *)evil, strlen(evil), out);
	CHECK(!strcmp(out, "Jareds-iPhonescript"));
	char longname[200];

	memset(longname, 'a', sizeof(longname));
	dhcp_sanitize_name((const uint8_t *)longname, sizeof(longname), out);
	CHECK(strlen(out) == DHCP_NAME_MAX);
}

static void test_malformed(void)
{
	uint8_t p[600], ip[700];
	struct dhcp_msg m;
	const uint8_t opts[] = { 53, 1, 3 };
	size_t n = build(p, 1, MAC, NULL, NULL, opts, sizeof(opts));

	/* Every truncation of a valid message must be rejected or parsed safely. */
	for (size_t cut = 0; cut < n; cut++)
		(void)dhcp_parse(p, cut, &m);
	CHECK(dhcp_parse(p, 239, &m) == -1);

	/* Option length running past the end. */
	const uint8_t bad[] = { 53, 1, 3, 12, 200, 'x' };

	n = build(p, 1, MAC, NULL, NULL, bad, sizeof(bad));
	CHECK(dhcp_parse(p, n, &m) == -1);

	/* Wrong cookie, wrong hlen, plain BOOTP (no option 53). */
	n = build(p, 1, MAC, NULL, NULL, opts, sizeof(opts));
	p[236] = 0;
	CHECK(dhcp_parse(p, n, &m) == -1);
	n = build(p, 1, MAC, NULL, NULL, opts, sizeof(opts));
	p[2] = 16;
	CHECK(dhcp_parse(p, n, &m) == -1);
	n = build(p, 1, MAC, NULL, NULL, (const uint8_t *)"", 0);
	CHECK(dhcp_parse(p, n, &m) == -1);

	/* IP layer: not UDP, fragment, other ports, UDP length past IP length. */
	n = build(p, 1, MAC, NULL, NULL, opts, sizeof(opts));
	size_t in = wrap(ip, p, n, 68, 67);

	CHECK(dhcp_parse_ip(ip, in, &m) == 0);
	ip[9] = 6;
	CHECK(dhcp_parse_ip(ip, in, &m) == -1);
	in = wrap(ip, p, n, 68, 67);
	ip[6] = 0x20; /* MF */
	CHECK(dhcp_parse_ip(ip, in, &m) == -1);
	in = wrap(ip, p, n, 68, 53);
	CHECK(dhcp_parse_ip(ip, in, &m) == -1);
	in = wrap(ip, p, n, 68, 67);
	ip[24] = 0xff;
	CHECK(dhcp_parse_ip(ip, in, &m) == -1);
	in = wrap(ip, p, n, 68, 67);
	CHECK(dhcp_parse_ip(ip, in - 1, &m) == -1); /* IP total length > captured */
}

static void test_table_rules(void)
{
	struct table t;
	struct dhcp_msg m;

	table_init(&t);
	memset(&m, 0, sizeof(m));
	memcpy(m.chaddr, MAC, 6);

	/* A REQUEST with a yiaddr-like field must not create a binding. */
	m.op = 1;
	m.type = DHCP_REQUEST;
	inet_pton(AF_INET, "10.0.0.9", &m.yiaddr);
	table_apply(&t, &m, 10);
	CHECK(t.n == 1 && t.e[0].ip == 0);

	/* ACK from the wrong direction (op 1) is ignored. */
	m.type = DHCP_ACK;
	CHECK(table_apply(&t, &m, 10) == 0 && t.e[0].ip == 0);

	/* ACK without lease time uses the default. */
	m.op = 2;
	CHECK(table_apply(&t, &m, 10) == 1);
	CHECK(t.e[0].expires == 10 + TABLE_DEFAULT_LEASE);

	/* RELEASE clears the address. */
	m.op = 1;
	m.type = DHCP_RELEASE;
	CHECK(table_apply(&t, &m, 20) == 1 && t.e[0].ip == 0);

	/* INFORM records the client's own address. */
	m.type = DHCP_INFORM;
	inet_pton(AF_INET, "10.0.0.50", &m.ciaddr);
	CHECK(table_apply(&t, &m, 30) == 1);
	struct in_addr a = { .s_addr = t.e[0].ip };

	CHECK(!strcmp(inet_ntoa(a), "10.0.0.50"));

	/* Broadcast/zero client addresses are ignored. */
	uint8_t bcast[6] = { 0xff, 0xff, 0xff, 0xff, 0xff, 0xff };

	memcpy(m.chaddr, bcast, 6);
	CHECK(table_apply(&t, &m, 30) == 0);

	/* Full table evicts the least recently seen entry. */
	table_init(&t);
	m.op = 1;
	m.type = DHCP_DISCOVER;
	for (int i = 0; i < TABLE_MAX + 1; i++) {
		m.chaddr[0] = 0x02;
		m.chaddr[4] = (uint8_t)(i >> 8);
		m.chaddr[5] = (uint8_t)i;
		table_apply(&t, &m, 100 + i);
	}
	CHECK(t.n == TABLE_MAX);
	int found_first = 0;

	for (int i = 0; i < t.n; i++)
		if (t.e[i].seen == 100)
			found_first = 1;
	CHECK(!found_first);
}

static void test_roundtrip(void)
{
	struct table t, u;
	struct dhcp_msg m;
	char buf[4096];

	table_init(&t);
	memset(&m, 0, sizeof(m));
	memcpy(m.chaddr, MAC, 6);
	m.op = 2;
	m.type = DHCP_ACK;
	inet_pton(AF_INET, "192.168.0.77", &m.yiaddr);
	strcpy(m.name, "cam");
	table_apply(&t, &m, 50);
	m.chaddr[5] = 0x01;
	m.name[0] = '\0';
	table_apply(&t, &m, 60);

	FILE *f = fmemopen(buf, sizeof(buf), "w");

	table_write(&t, f);
	fclose(f);
	CHECK(strstr(buf, "02:ce:43:8c:18:a6\t192.168.0.77\t86450\t50\tcam\n") != NULL);

	table_init(&u);
	f = fmemopen(buf, strlen(buf), "r");
	table_read(&u, f);
	fclose(f);
	CHECK(u.n == 2);
	CHECK(!strcmp(u.e[0].name, "cam") && u.e[0].seen == 50);

	/* Malformed lines are skipped. */
	const char *junk = "zz\tnot an ip\t1\t2\tx\nonly\tthree\tfields\n";

	table_init(&u);
	f = fmemopen((void *)junk, strlen(junk), "r");
	table_read(&u, f);
	fclose(f);
	CHECK(u.n == 0);
}

int main(void)
{
	test_request_and_ack();
	test_fqdn_and_sanitize();
	test_malformed();
	test_table_rules();
	test_roundtrip();
	if (failures) {
		fprintf(stderr, "%d check(s) failed\n", failures);
		return 1;
	}
	printf("all tests passed\n");
	return 0;
}
