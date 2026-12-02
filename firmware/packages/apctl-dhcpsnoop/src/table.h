/* SPDX-License-Identifier: GPL-3.0-or-later */
#ifndef APCTL_TABLE_H
#define APCTL_TABLE_H

#include <stdint.h>
#include <stdio.h>
#include <time.h>

#include "dhcp.h"

#define TABLE_MAX 1024
/* Keep a binding this long after its lease ran out (client may have left). */
#define TABLE_GRACE_SECS 3600
/* Lease assumed when the ACK carries no lease time. */
#define TABLE_DEFAULT_LEASE 86400

struct entry {
	uint8_t mac[6];
	uint32_t ip;      /* network byte order, 0 = unknown */
	time_t expires;   /* lease end (epoch), 0 = unknown */
	time_t seen;      /* last DHCP packet from/for this client (epoch) */
	char name[DHCP_NAME_MAX + 1];
};

struct table {
	struct entry e[TABLE_MAX];
	int n;
	int dirty;
};

void table_init(struct table *t);

/* Apply one parsed DHCP message seen at time now. Returns 1 if it changed the table. */
int table_apply(struct table *t, const struct dhcp_msg *m, time_t now);

/* Drop bindings whose lease ended more than TABLE_GRACE_SECS ago. Returns 1 on change. */
int table_expire(struct table *t, time_t now);

/*
 * One line per client, tab-separated:
 *   mac  ip  expires  seen  name
 * ip is "" when unknown and name "" when the client sent none.
 */
void table_write(const struct table *t, FILE *f);

/* Load lines written by table_write (ignores malformed lines). */
void table_read(struct table *t, FILE *f);

/* Write atomically to path (via path.tmp + rename). Returns 0 on success. */
int table_save(const struct table *t, const char *path);

#endif
