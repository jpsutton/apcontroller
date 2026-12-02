/* SPDX-License-Identifier: GPL-3.0-or-later */
#include <arpa/inet.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "table.h"

void table_init(struct table *t)
{
	memset(t, 0, sizeof(*t));
}

static struct entry *find(struct table *t, const uint8_t *mac)
{
	for (int i = 0; i < t->n; i++)
		if (!memcmp(t->e[i].mac, mac, 6))
			return &t->e[i];
	return NULL;
}

/* Find mac or make room for it, evicting the least recently seen entry. */
static struct entry *get(struct table *t, const uint8_t *mac)
{
	struct entry *e = find(t, mac);

	if (e)
		return e;
	if (t->n < TABLE_MAX) {
		e = &t->e[t->n++];
	} else {
		e = &t->e[0];
		for (int i = 1; i < t->n; i++)
			if (t->e[i].seen < e->seen)
				e = &t->e[i];
	}
	memset(e, 0, sizeof(*e));
	memcpy(e->mac, mac, 6);
	return e;
}

static int set_name(struct entry *e, const char *name)
{
	if (name[0] == '\0' || !strcmp(e->name, name))
		return 0;
	snprintf(e->name, sizeof(e->name), "%s", name);
	return 1;
}

int table_apply(struct table *t, const struct dhcp_msg *m, time_t now)
{
	static const uint8_t zero[6];
	struct entry *e;
	int changed = 0;

	if (!memcmp(m->chaddr, zero, 6) || (m->chaddr[0] & 1))
		return 0; /* no or multicast client address */

	switch (m->type) {
	case DHCP_DISCOVER:
	case DHCP_REQUEST:
		/* Client to server: carries the host name, not a usable address. */
		if (m->op != 1)
			return 0;
		e = get(t, m->chaddr);
		changed = set_name(e, m->name);
		e->seen = now;
		break;
	case DHCP_INFORM:
		/* Client with a configured address asking for options only. */
		if (m->op != 1)
			return 0;
		e = get(t, m->chaddr);
		changed = set_name(e, m->name);
		if (m->ciaddr && e->ip != m->ciaddr) {
			e->ip = m->ciaddr;
			changed = 1;
		}
		e->seen = now;
		break;
	case DHCP_ACK:
		/* Server to client: the binding. An ACK to an INFORM has no yiaddr. */
		if (m->op != 2 || m->yiaddr == 0)
			return 0;
		e = get(t, m->chaddr);
		if (e->ip != m->yiaddr) {
			e->ip = m->yiaddr;
			changed = 1;
		}
		e->expires = now + (m->lease_secs ? (time_t)m->lease_secs : TABLE_DEFAULT_LEASE);
		changed |= set_name(e, m->name);
		e->seen = now;
		changed = 1; /* expiry moved */
		break;
	case DHCP_RELEASE:
	case DHCP_DECLINE:
		if (m->op != 1)
			return 0;
		e = find(t, m->chaddr);
		if (!e || e->ip == 0)
			return 0;
		e->ip = 0;
		e->expires = 0;
		e->seen = now;
		changed = 1;
		break;
	default:
		return 0;
	}
	t->dirty |= changed;
	return changed;
}

int table_expire(struct table *t, time_t now)
{
	int changed = 0;

	for (int i = 0; i < t->n;) {
		struct entry *e = &t->e[i];
		/* No binding at all: forget after the grace period too. */
		time_t end = e->expires ? e->expires : e->seen;

		if (end + TABLE_GRACE_SECS < now) {
			t->e[i] = t->e[--t->n];
			changed = 1;
			continue;
		}
		i++;
	}
	t->dirty |= changed;
	return changed;
}

void table_write(const struct table *t, FILE *f)
{
	for (int i = 0; i < t->n; i++) {
		const struct entry *e = &t->e[i];
		char ip[INET_ADDRSTRLEN] = "";

		if (e->ip) {
			struct in_addr a = { .s_addr = e->ip };

			inet_ntop(AF_INET, &a, ip, sizeof(ip));
		}
		fprintf(f, "%02x:%02x:%02x:%02x:%02x:%02x\t%s\t%lld\t%lld\t%s\n",
			e->mac[0], e->mac[1], e->mac[2], e->mac[3], e->mac[4], e->mac[5],
			ip, (long long)e->expires, (long long)e->seen, e->name);
	}
}

void table_read(struct table *t, FILE *f)
{
	char line[256];

	while (fgets(line, sizeof(line), f) && t->n < TABLE_MAX) {
		char *fields[5];
		char *p = line;
		int nf = 0;

		line[strcspn(line, "\n")] = '\0';
		while (nf < 5) {
			fields[nf++] = p;
			p = strchr(p, '\t');
			if (!p)
				break;
			*p++ = '\0';
		}
		if (nf != 5)
			continue;
		unsigned int b[6];
		struct entry e;

		memset(&e, 0, sizeof(e));
		if (sscanf(fields[0], "%2x:%2x:%2x:%2x:%2x:%2x", &b[0], &b[1], &b[2], &b[3], &b[4], &b[5]) != 6)
			continue;
		for (int i = 0; i < 6; i++)
			e.mac[i] = (uint8_t)b[i];
		if (fields[1][0] && inet_pton(AF_INET, fields[1], &e.ip) != 1)
			continue;
		e.expires = (time_t)strtoll(fields[2], NULL, 10);
		e.seen = (time_t)strtoll(fields[3], NULL, 10);
		dhcp_sanitize_name((const uint8_t *)fields[4], strlen(fields[4]), e.name);
		if (find(t, e.mac))
			continue;
		t->e[t->n++] = e;
	}
}

int table_save(const struct table *t, const char *path)
{
	char tmp[512];
	FILE *f;

	if (snprintf(tmp, sizeof(tmp), "%s.tmp", path) >= (int)sizeof(tmp))
		return -1;
	f = fopen(tmp, "w");
	if (!f)
		return -1;
	table_write(t, f);
	if (fclose(f) != 0) {
		remove(tmp);
		return -1;
	}
	if (rename(tmp, path) != 0) {
		remove(tmp);
		return -1;
	}
	return 0;
}
