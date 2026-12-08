#!/usr/bin/ucode
// apcontroller status collector (format 4). The controller uploads this and
// runs it with ucode; it falls back to apcontroller-agent when ucode or its
// nl80211/ubus/fs modules are missing.
//
//   ucode apctl-collect.uc              one snapshot, then exit
//   ucode apctl-collect.uc stream N     a snapshot every N seconds, one JSON
//                                       document per line, until the
//                                       controller disconnects (or 24 h)
//
// The whole collection runs in ONE process and emits raw data only: nl80211
// dumps and ubus replies as they come, and a few files. The controller does
// all interpretation (backend/apctl/collect.py).
//
// Every section has "t", the AP's monotonic clock (seconds) when it was read;
// "clock" pairs the AP's realtime and monotonic clocks so the controller can
// convert AP times to its own. nl80211 station entries carry inactive time
// and connected time: the per-client last-activity timestamp used for
// cross-AP dedup.
'use strict';

import * as fs from 'fs';
import * as ubus from 'ubus';
import * as nl80211 from 'nl80211';

const NL = nl80211.const;
const MAX_STREAM_SECS = 86400;

// Never send credentials: network.wireless status includes each SSID's key.
const SECRET_KEYS = [ 'key', 'key1', 'key2', 'key3', 'key4', 'sae_password', 'password',
	'auth_secret', 'acct_secret', 'dae_secret', 'priv_key', 'priv_key_pwd', 'priv_key2_pwd' ];

function mono() {
	let m = clock(true);
	return m[0] + m[1] / 1e9;
}

function scrub(v) {
	if (type(v) == 'object') {
		for (let k in SECRET_KEYS)
			delete v[k];
		for (let k, x in v)
			scrub(x);
	}
	else if (type(v) == 'array') {
		for (let x in v)
			scrub(x);
	}
	return v;
}

let conn = null;
let conn_err = null;

function collect() {
	let out = { format: 4, sections: [] };
	let rt = clock();
	out.clock = { realtime: rt[0] + rt[1] / 1e9, monotonic: mono() };

	function add(name, arg, data, err) {
		let s = { name, t: mono(), data };
		if (arg != null) s.arg = arg;
		if (err) s.error = err;
		push(out.sections, s);
	}

	// (Re)connect to ubus each round if needed: ubusd can restart.
	if (!conn) {
		conn = ubus.connect();
		conn_err = conn ? null : ubus.error();
	}

	function ucall(name, obj, method, arg) {
		if (!conn) {
			add(name, arg, null, 'ubus: ' + conn_err);
			return null;
		}
		let r = conn.call(obj, method, {});
		let err = (r == null) ? conn.error() : null;
		add(name, arg, r, err ? 'ubus: ' + err : null);
		return r;
	}

	function nl(name, arg, cmd, flags, msg) {
		let r = nl80211.request(cmd, flags, msg);
		let err = (r == null) ? nl80211.error() : null;

		// A dump with no entries (e.g. an interface without stations) comes
		// back as null with no error set: that is an empty list, not a failure.
		if (r == null && err == null && (flags & NL.NLM_F_DUMP))
			r = [];
		add(name, arg, r, err ? 'nl80211: ' + err : null);
		return r;
	}

	function file(name, path) {
		add(name, null, fs.readfile(path));
	}

	ucall('system', 'system', 'info');
	ucall('board', 'system', 'board');
	file('apctl-image', '/etc/apctl-image');
	// Optional tooling the controller can use on this AP (rate limits need tc).
	add('capabilities', null, {
		tc: fs.stat('/sbin/tc') != null || fs.stat('/usr/sbin/tc') != null,
		cron: fs.stat('/etc/init.d/cron') != null,
	});
	scrub(ucall('wireless', 'network.wireless', 'status'));

	let ifaces = nl('interfaces', null, NL.NL80211_CMD_GET_INTERFACE, NL.NLM_F_DUMP);
	let seen_phy = {};
	for (let i in (ifaces ?? [])) {
		if (i.iftype != NL.NL80211_IFTYPE_AP)
			continue;
		let st = nl('stations', i.ifname, NL.NL80211_CMD_GET_STATION, NL.NLM_F_DUMP, { dev: i.ifname });
		// Per-TID counters are ~80% of each station entry and unused: drop them.
		for (let e in (st ?? []))
			if (e.sta_info)
				delete e.sta_info.tid_stats;
		if (length(st))
			ucall('hostapd-clients', 'hostapd.' + i.ifname, 'get_clients', i.ifname);
		// 802.11k: this BSS's own neighbour report entry and the list it
		// hands out, so the controller can keep the lists in step.
		ucall('rrm-own', 'hostapd.' + i.ifname, 'rrm_nr_get_own', i.ifname);
		ucall('rrm-list', 'hostapd.' + i.ifname, 'rrm_nr_list', i.ifname);
		if (!seen_phy[i.wiphy]) {
			seen_phy[i.wiphy] = true;
			nl('survey', i.ifname, NL.NL80211_CMD_GET_SURVEY, NL.NLM_F_DUMP, { dev: i.ifname });
		}
	}

	file('netdev', '/proc/net/dev');

	// MAC address of every network interface (the controller picks the AP's).
	let addrs = {};
	for (let n in (fs.lsdir('/sys/class/net') ?? []))
		addrs[n] = trim(fs.readfile('/sys/class/net/' + n + '/address') ?? '');
	add('netdev-addr', null, addrs);
	ucall('usteer-local', 'usteer', 'local_info');
	ucall('usteer-remote', 'usteer', 'remote_info');
	file('arp', '/proc/net/arp');
	file('snoop', '/var/run/apctl-dhcpsnoop/table.tsv');
	file('leases', '/tmp/dhcp.leases');

	out.end = mono();
	return out;
}

// One document per line (sprintf %J never emits a raw newline), flushed at
// once so the controller sees it now, not when a pipe buffer fills. ucode
// ignores SIGPIPE, so a failed write is how a closed SSH channel shows up:
// exit then, or the AP would keep an orphaned collector running.
function emit(doc) {
	if (fs.stdout.write(sprintf('%J\n', doc)) == null || !fs.stdout.flush())
		exit(0);
}

if (ARGV[0] == 'stream') {
	let interval = +(ARGV[1] ?? 30);
	if (interval < 5)
		interval = 5;
	let started = mono();
	// emit() exits once the SSH channel is closed; the time limit makes the
	// controller reconnect (and refresh this script) daily.
	while (mono() - started < MAX_STREAM_SECS) {
		let t0 = mono();
		emit(collect());
		// The ubus connection (libubox uloop) catches SIGTERM; restore the
		// default so a plain `kill` still stops a stream.
		signal('SIGTERM', 'default');
		let wait = interval - (mono() - t0);
		if (wait > 0)
			sleep(int(wait * 1000));
	}
}
else {
	emit(collect());
}
