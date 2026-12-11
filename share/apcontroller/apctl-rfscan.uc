#!/usr/bin/ucode
// apcontroller RF scan (format 1). The controller uploads this to /tmp and
// runs it over SSH when it needs to know the radio environment:
//
//   ucode apctl-rfscan.uc scan    trigger one scan per radio, then report
//   ucode apctl-rfscan.uc info    report without scanning (cached results)
//
// A scan makes each radio leave its channel for a few tens of milliseconds per
// channel scanned (NL80211_SCAN_FLAG_AP keeps the BSSes up meanwhile), so the
// controller only asks for one in its maintenance window or on request.
//
// Output is one JSON document: per radio (wiphy) its channel list with
// regulatory flags, the scan results (BSSID, frequency, signal and the raw
// information elements as hex) and the channel survey; plus the AP
// interfaces and the radio configuration from netifd. The controller does all
// interpretation (backend/apctl/rf.py). Nothing here changes the AP's config.
'use strict';

import * as ubus from 'ubus';
import * as nl80211 from 'nl80211';
import * as fs from 'fs';

const NL = nl80211.const;
const SCAN_TIMEOUT_MS = 20000;
const MAX_BSS = 256;

function mono() {
	let m = clock(true);
	return m[0] + m[1] / 1e9;
}

function hex(s) {
	if (type(s) != 'string')
		return null;
	let o = '';
	for (let i = 0; i < length(s); i++)
		o += sprintf('%02x', ord(s, i));
	return o;
}

// Information elements come back either as the raw byte string or as a list
// of { type, data } objects, depending on the ucode version: hex both.
function ies(v) {
	if (type(v) == 'string')
		return hex(v);
	if (type(v) == 'array') {
		let o = '';
		for (let e in v)
			if (type(e) == 'object' && type(e.data) == 'string' && length(e.data) < 256)
				o += sprintf('%02x%02x', e.type, length(e.data)) + hex(e.data);
		return o;
	}
	return null;
}

function scan_results(ifname) {
	let r = nl80211.request(NL.NL80211_CMD_GET_SCAN, NL.NLM_F_DUMP, { dev: ifname });
	let out = [];
	for (let m in (r ?? [])) {
		let b = m?.bss;
		if (type(b) != 'object')
			continue;
		push(out, {
			bssid: b.bssid,
			freq: b.frequency,
			signal: b.signal_mbm,
			seen_ms: b.seen_ms_ago,
			ies: ies(b.information_elements ?? b.beacon_ies),
		});
		if (length(out) >= MAX_BSS)
			break;
	}
	return out;
}

function scan(ifname, trigger) {
	let res = { ifname, triggered: false };
	if (trigger) {
		let t0 = mono();
		let r = nl80211.request(NL.NL80211_CMD_TRIGGER_SCAN, 0,
			{ dev: ifname, scan_flags: NL.NL80211_SCAN_FLAG_AP });
		// error() clears the error it returns: read it once.
		let err = nl80211.error();
		if (r == null && err != null) {
			res.error = 'trigger: ' + err;
		}
		else {
			let ev = nl80211.waitfor([ NL.NL80211_CMD_NEW_SCAN_RESULTS, NL.NL80211_CMD_SCAN_ABORTED ],
				SCAN_TIMEOUT_MS);
			if (ev == null)
				res.error = 'timeout';
			else if (ev.cmd == NL.NL80211_CMD_SCAN_ABORTED)
				res.error = 'aborted';
			else
				res.triggered = true;
		}
		res.secs = mono() - t0;
	}
	res.bss = scan_results(ifname);
	return res;
}

// The chanlist hostapd is running with (radar fallback channels), from the
// config netifd generated for this phy; null when there is none.
function running_chanlist(phy) {
	let conf = phy ? fs.readfile('/var/run/hostapd-' + phy + '.conf') : null;
	let m = conf ? match(conf, /(^|\n)chanlist=([^\n]*)/) : null;
	return m ? trim(m[2]) : null;
}

function freqs(wiphy) {
	let out = [];
	for (let b in (wiphy?.wiphy_bands ?? []))
		for (let f in (b?.freqs ?? []))
			push(out, {
				freq: f.freq,
				disabled: !!f.disabled,
				no_ir: !!f.no_ir,
				radar: !!f.radar,
				max_tx_power: f.max_tx_power,
				dfs_state: f.dfs_state,
				no_ht40_minus: !!f.no_ht40_minus,
				no_ht40_plus: !!f.no_ht40_plus,
				no_80mhz: !!f.no_80mhz,
				no_160mhz: !!f.no_160mhz,
			});
	return out;
}

function survey(ifname) {
	let out = [];
	for (let r in (nl80211.request(NL.NL80211_CMD_GET_SURVEY, NL.NLM_F_DUMP, { dev: ifname }) ?? [])) {
		let s = r?.survey_info;
		if (type(s) == 'object')
			push(out, {
				freq: s.frequency,
				noise: s.noise,
				time: s.time,
				busy: s.busy_time ?? s.busy,
				in_use: !!s.in_use,
			});
	}
	return out;
}

let trigger = (ARGV[0] == 'scan');
let out = { format: 1, mode: trigger ? 'scan' : 'info', ifaces: [], radios: {}, phys: [] };

// Radio configuration from netifd, without the SSIDs' credentials.
let conn = ubus.connect();
let wl = conn ? conn.call('network.wireless', 'status', {}) : null;
for (let name, r in (wl ?? {})) {
	let c = r?.config ?? {};
	out.radios[name] = {
		up: !!r?.up,
		band: c.band, channel: c.channel, htmode: c.htmode, country: c.country,
		txpower: c.txpower, disabled: !!c.disabled, chanlist: c.channels ?? c.chanlist,
		ifnames: map(r?.interfaces ?? [], (i) => i?.ifname),
	};
}

let wiphys = {};
for (let w in (nl80211.request(NL.NL80211_CMD_GET_WIPHY, NL.NLM_F_DUMP, { split_wiphy_dump: true }) ?? [])) {
	let idx = w?.wiphy;
	if (idx == null)
		continue;
	if (!wiphys[idx])
		wiphys[idx] = { wiphy: idx, name: w.wiphy_name, freqs: [] };
	if (w.wiphy_name)
		wiphys[idx].name = w.wiphy_name;
	for (let f in freqs(w))
		push(wiphys[idx].freqs, f);
}

let first_if = {};
for (let i in (nl80211.request(NL.NL80211_CMD_GET_INTERFACE, NL.NLM_F_DUMP) ?? [])) {
	if (i.iftype != NL.NL80211_IFTYPE_AP)
		continue;
	push(out.ifaces, {
		ifname: i.ifname, wiphy: i.wiphy, mac: i.mac, ssid: i.ssid,
		freq: i.wiphy_freq, channel_width: i.channel_width, center_freq1: i.center_freq1,
		txpower: i.wiphy_tx_power_level,
	});
	if (!first_if[i.wiphy])
		first_if[i.wiphy] = i.ifname;
}

for (let idx, ifname in first_if) {
	let w = wiphys[idx] ?? { wiphy: +idx, freqs: [] };
	push(out.phys, {
		wiphy: w.wiphy, name: w.name, ifname, freqs: w.freqs,
		scan: scan(ifname, trigger),
		survey: survey(ifname),
		chanlist: running_chanlist(w.name),
	});
}

print(sprintf('%J\n', out));
