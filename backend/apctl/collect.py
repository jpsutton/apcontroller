"""Parse the AP status collector's raw output (format 4) into the status shape.

``share/apcontroller/apctl-collect.uc`` runs on the AP and returns raw
nl80211 dumps, ubus replies and a few files as one JSON document. This module
turns that into the same per-AP structure the legacy shell agent produced
(hostname, model, load, channels, per-band client lists...), plus:

- per client ``inactive`` (ms since the AP last heard from it) and
  ``last_seen`` (controller epoch seconds), which status_service uses to keep
  only the newest entry for a client several APs (or bands) still list;
- ``dhcp``/``dhcp_now`` from the DHCP snooping table, for dhcp_bindings.

AP clocks are not trusted (APs often have no NTP): every AP time is converted
with that AP's own clock readings and the time the controller received the
output. The document comes from the AP and is untrusted: every field is
type-checked and every list is capped.
"""

from __future__ import annotations

import ipaddress
import re
from typing import Any

FORMAT = 4
MAX_SECTIONS = 256
MAX_STATIONS_PER_IF = 512
MAX_TABLE_LINES = 4096
NAME_MAX = 63

# nl80211 interface types (include/uapi/linux/nl80211.h).
IFTYPE_AP = 3

_MAC = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$")


def _num(v: Any) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return float(v)


def _int(v: Any, default: int = 0) -> int:
    n = _num(v)
    if n is None or n != n or abs(n) > 2**62:  # NaN / absurd
        return default
    return int(n)


def _count(v: Any) -> int:
    """Unsigned decimal counter, as /proc files print it (text), or 0."""
    return int(v) if isinstance(v, str) and v.isdigit() else _int(v)


def _mac(v: Any) -> str:
    s = str(v).lower() if isinstance(v, str) else ""
    return s if _MAC.fullmatch(s) else ""


def _ipv4(v: Any) -> str:
    if not isinstance(v, str):
        return ""
    try:
        ip = ipaddress.IPv4Address(v)
    except ValueError:
        return ""
    return "" if ip.is_unspecified or ip.is_multicast else str(ip)


def _text(v: Any, limit: int = NAME_MAX) -> str:
    if not isinstance(v, str):
        return ""
    return "".join(c for c in v if c.isprintable())[:limit]


def _lines(v: Any) -> list[str]:
    if not isinstance(v, str):
        return []
    return v.splitlines()[:MAX_TABLE_LINES]


def freq_band(freq: int) -> tuple[str, int] | None:
    """(band, channel) for a centre frequency in MHz, or None."""
    if freq == 2484:
        return "2g", 14
    if 2412 <= freq <= 2472:
        return "2g", (freq - 2407) // 5
    if 5955 <= freq <= 7115:
        return "6g", (freq - 5950) // 5
    if freq == 5935:
        return "6g", 2
    if 5150 <= freq <= 5925:
        return "5g", (freq - 5000) // 5
    return None


def wifi_generation(hostapd_client: dict[str, Any] | None, sta_info: dict[str, Any]) -> int:
    """Highest Wi-Fi generation the client supports (7/6/5/4), 0 if unknown.

    hostapd's capability flags are authoritative. Without them, fall back to
    the modulation of the current rates, which under-reports an idle client
    that is using a basic rate at the moment.
    """
    if isinstance(hostapd_client, dict):
        for key, gen in (("eht", 7), ("he", 6), ("vht", 5), ("ht", 4)):
            if hostapd_client.get(key) is True:
                return gen
    best = 0
    for rate_key in ("tx_bitrate", "rx_bitrate"):
        rate = sta_info.get(rate_key)
        if not isinstance(rate, dict):
            continue
        for key, gen in (("eht_mcs", 7), ("he_mcs", 6), ("vht_mcs", 5), ("mcs", 4)):
            if key in rate:
                best = max(best, gen)
                break
    return best


def _parse_leases(text: Any) -> dict[str, tuple[str, str]]:
    """dnsmasq leases: '<expiry> <mac> <ip> <name|*> <client-id>'."""
    out: dict[str, tuple[str, str]] = {}
    for line in _lines(text):
        f = line.split()
        if len(f) >= 4 and _mac(f[1]):
            out[_mac(f[1])] = (_ipv4(f[2]), "" if f[3] == "*" else _text(f[3]))
    return out


def _parse_snoop(text: Any) -> list[dict[str, Any]]:
    """apctl-dhcpsnoop table: mac TAB ip TAB lease-end TAB last-seen TAB name."""
    rows = []
    for line in _lines(text):
        f = line.split("\t")
        if len(f) != 5 or not _mac(f[0]):
            continue
        try:
            expires, seen = int(f[2]), int(f[3])
        except ValueError:
            continue
        row: dict[str, Any] = {"mac": _mac(f[0]), "expires": expires, "seen": seen}
        if _ipv4(f[1]):
            row["ip"] = _ipv4(f[1])
        if _text(f[4]):
            row["name"] = _text(f[4])
        rows.append(row)
    return rows


def _parse_arp(text: Any) -> dict[str, str]:
    """/proc/net/arp: IP, HW type, Flags, HW address, Mask, Device."""
    out: dict[str, str] = {}
    for line in _lines(text)[1:]:
        f = line.split()
        # Flags 0x2 = complete, 0x6 = complete + permanent.
        if len(f) >= 4 and f[2] in ("0x2", "0x6") and _mac(f[3]) and _ipv4(f[0]):
            out.setdefault(_mac(f[3]), _ipv4(f[0]))
    return out


def _load_str(values: Any) -> str:
    """ubus system info load (fixed point, 1 << 16) -> '0.53 0.38 0.28'."""
    if not isinstance(values, list) or len(values) < 3:
        return ""
    nums = [_num(v) for v in values[:3]]
    if any(n is None for n in nums):
        return ""
    return " ".join(f"{n / 65536:.2f}" for n in nums)  # type: ignore[operator]


def _ap_mac(addrs: Any) -> str:
    if not isinstance(addrs, dict):
        return ""
    for name in ("br-lan", "eth0"):
        m = _mac(addrs.get(name))
        if m and m != "00:00:00:00:00:00":
            return m
    return ""


def _radios(per_if: dict[tuple[str, str], dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Per-band radio channel state from the nl80211 survey of each phy.

    The survey lists every channel with its airtime counters; only the in-use
    one (the channel the AP is on) is kept, first entry per band. busy % is
    busy_time over elapsed survey time, the same figure ``iw dev ... survey``
    prints, and 0-100.
    """
    out: dict[str, dict[str, Any]] = {}
    for (name, _ifname), sec in per_if.items():
        if name != "survey":
            continue
        rows = sec.get("data")
        if not isinstance(rows, list):
            continue
        for r in rows[:MAX_TABLE_LINES]:
            info = r.get("survey_info") if isinstance(r, dict) else None
            if not isinstance(info, dict) or info.get("in_use") is not True:
                continue
            fb = freq_band(_int(info.get("frequency")))
            if fb is None or fb[0] in out:
                continue
            busy, total = _int(info.get("busy_time", info.get("busy"))), _int(info.get("time"))
            out[fb[0]] = {
                "channel": fb[1],
                "busy": round(min(busy, total) * 100 / total) if total > 0 else 0,
                "noise": _int(info.get("noise")),
            }
    return out


# nl80211 channel width enum -> MHz (include/uapi/linux/nl80211.h).
CHAN_WIDTH_MHZ = {0: 20, 1: 20, 2: 40, 3: 80, 4: 160, 5: 160, 13: 320}
_HEX = re.compile(r"^[0-9a-f]{2,512}$")
MAX_NR = 64


def _nr_entry(v: Any) -> list[str] | None:
    """One neighbour report entry: [bssid, ssid, hex report], or None."""
    if not isinstance(v, list) or len(v) != 3 or not all(isinstance(x, str) for x in v):
        return None
    bssid, ssid, nr = _mac(v[0]), _text(v[1], 32), v[2].lower()
    if not bssid or not _HEX.fullmatch(nr):
        return None
    return [bssid, ssid, nr]


def _bss(vifs: dict[str, tuple[str, str]], bssids: dict[str, str], per_if: dict[tuple[str, str], dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Per AP interface: SSID, band, BSSID and 802.11k neighbour report state.

    ``own`` is the entry this BSS advertises for itself (rrm_nr_get_own) and
    ``list`` what it currently hands to clients (rrm_nr_list); both are
    absent when the AP did not answer (802.11k off, or an older collector).
    """
    out: dict[str, dict[str, Any]] = {}
    for ifname, (ssid, band) in vifs.items():
        row: dict[str, Any] = {"ssid": ssid, "band": band, "bssid": bssids.get(ifname, "")}
        own = per_if.get(("rrm-own", ifname), {}).get("data")
        if isinstance(own, dict) and _nr_entry(own.get("value")):
            row["own"] = _nr_entry(own.get("value"))
        lst = per_if.get(("rrm-list", ifname), {}).get("data")
        if isinstance(lst, dict) and isinstance(lst.get("list"), list):
            row["list"] = [e for e in (_nr_entry(x) for x in lst["list"][:MAX_NR]) if e]
        out[ifname] = row
    return out


def _netdev(text: Any, vifs: dict[str, tuple[str, str]]) -> dict[str, dict[str, int]]:
    """/proc/net/dev counters for the wireless interfaces and the uplink.

    Uplink is the bridge (br-lan) when present, else eth0: its rx is what
    reached the controller's network from all APs' clients.
    """
    rows: dict[str, tuple[int, int]] = {}
    for line in _lines(text):
        name, _, rest = line.partition(":")
        if not rest:
            continue
        f = rest.split()
        # /proc/net/dev: rx bytes, 7 more rx fields, tx bytes, ... (decimal text)
        if len(f) < 9:
            continue
        rows[name.strip()] = (_count(f[0]), _count(f[8]))
    out: dict[str, dict[str, int]] = {}
    for ifname in vifs:
        if ifname in rows:
            out[ifname] = {"rx": rows[ifname][0], "tx": rows[ifname][1]}
    for up in ("br-lan", "eth0"):
        if up in rows:
            out["uplink"] = {"rx": rows[up][0], "tx": rows[up][1]}
            break
    return out


def normalize(raw: Any, received_at: float) -> dict[str, Any] | None:
    """Status dict for one AP, or None when ``raw`` is not a format-4 document."""
    if not isinstance(raw, dict) or raw.get("format") != FORMAT:
        return None
    sections = raw.get("sections")
    clock = raw.get("clock")
    end = _num(raw.get("end"))
    if not isinstance(sections, list) or not isinstance(clock, dict) or end is None:
        return None
    ap_realtime = _num(clock.get("realtime"))
    if ap_realtime is None:
        return None

    def at(t: Any) -> float:
        """Controller time for an AP monotonic reading (end of output ~= receipt)."""
        n = _num(t)
        return received_at - (end - n) if n is not None and n <= end else received_at

    first: dict[str, dict[str, Any]] = {}
    per_if: dict[tuple[str, str], dict[str, Any]] = {}
    for sec in sections[:MAX_SECTIONS]:
        if not isinstance(sec, dict) or not isinstance(sec.get("name"), str):
            continue
        name, arg = sec["name"], sec.get("arg")
        first.setdefault(name, sec)
        if isinstance(arg, str):
            per_if[(name, arg)] = sec

    def data(name: str) -> Any:
        sec = first.get(name)
        return sec.get("data") if sec else None

    out: dict[str, Any] = {"format": FORMAT, "collected_at": int(received_at)}
    # AP wall clock minus controller clock, at the moment the output ended.
    ap_mono = _num(clock.get("monotonic"))
    if ap_mono is not None and ap_mono <= end:
        # "+ 0.0" turns -0.0 (a tiny negative offset rounded) into 0.0.
        out["clock_offset"] = round(ap_realtime + (end - ap_mono) - received_at, 1) + 0.0

    board = data("board") if isinstance(data("board"), dict) else {}
    out["hostname"] = _text(board.get("hostname"), 64)
    out["model"] = _text(board.get("model"), 128)
    release = board.get("release") if isinstance(board.get("release"), dict) else {}
    out["software"] = _text(release.get("description"), 128)

    system = data("system") if isinstance(data("system"), dict) else {}
    out["load"] = _load_str(system.get("load"))
    out["uptime"] = _int(system.get("uptime"))
    out["mac"] = _ap_mac(data("netdev-addr"))
    caps = data("capabilities")
    if isinstance(caps, dict):
        out["capabilities"] = {k: caps.get(k) is True for k in ("tc", "cron")}

    # Access-point interfaces: ifname -> (ssid, band).
    vifs: dict[str, tuple[str, str]] = {}
    bssids: dict[str, str] = {}
    channels: dict[str, set[int]] = {}
    radio_info: dict[str, dict[str, int]] = {}
    ifaces = data("interfaces")
    for i in ifaces[:MAX_SECTIONS] if isinstance(ifaces, list) else []:
        if not isinstance(i, dict) or _int(i.get("iftype"), -1) != IFTYPE_AP:
            continue
        ifname = i.get("ifname")
        fb = freq_band(_int(i.get("wiphy_freq")))
        if not isinstance(ifname, str) or fb is None:
            continue
        vifs[ifname] = (_text(i.get("ssid"), 32), fb[0])
        bssids[ifname] = _mac(i.get("mac"))
        channels.setdefault(fb[0], set()).add(fb[1])
        if fb[0] not in radio_info:
            info = {"width": CHAN_WIDTH_MHZ.get(_int(i.get("channel_width"), -1), 0)}
            # Transmit power in mBm (1/100 dBm).
            if _int(i.get("wiphy_tx_power_level")) > 0:
                info["txpower"] = _int(i.get("wiphy_tx_power_level")) // 100
            radio_info[fb[0]] = info
    for band, chans in channels.items():
        out[f"channels{band}"] = " ".join(str(c) for c in sorted(chans))

    out["radios"] = _radios(per_if)
    for band, info in radio_info.items():
        out["radios"].setdefault(band, {"channel": min(channels[band]), "busy": 0, "noise": 0}).update(info)
    out["bss"] = _bss(vifs, bssids, per_if)
    out["netdev"] = _netdev(data("netdev"), vifs)

    leases = _parse_leases(data("leases"))
    snoop = _parse_snoop(data("snoop"))
    snoop_by_mac = {r["mac"]: r for r in snoop}
    arp = _parse_arp(data("arp"))

    clients: dict[str, list[dict[str, Any]]] = {}
    for ifname, (ssid, band) in vifs.items():
        sec = per_if.get(("stations", ifname))
        stations = sec.get("data") if sec else None
        if not isinstance(stations, list):
            continue
        hc_sec = per_if.get(("hostapd-clients", ifname))
        hc_data = hc_sec.get("data") if hc_sec else None
        hc = hc_data.get("clients") if isinstance(hc_data, dict) else None
        hc = {_mac(k): v for k, v in hc.items()} if isinstance(hc, dict) else {}
        sampled_at = at(sec.get("t"))
        for st in stations[:MAX_STATIONS_PER_IF]:
            if not isinstance(st, dict):
                continue
            mac = _mac(st.get("mac"))
            info = st.get("sta_info")
            if not mac or not isinstance(info, dict):
                continue
            inactive = max(0, _int(info.get("inactive_time")))
            lease_ip, lease_name = leases.get(mac, ("", ""))
            snooped = snoop_by_mac.get(mac, {})
            clients.setdefault(band, []).append(
                {
                    "ssid": ssid,
                    "ifname": ifname,
                    "mac": mac,
                    # The AP's tx is what the client received, and vice versa.
                    "rx": _int(info.get("tx_bytes64", info.get("tx_bytes"))),
                    "tx": _int(info.get("rx_bytes64", info.get("rx_bytes"))),
                    "signal": _int(info.get("signal")),
                    "connected": _int(info.get("connected_time")),
                    "wifi": wifi_generation(hc.get(mac), info),
                    "ipaddr": lease_ip or snooped.get("ip", "") or arp.get(mac, ""),
                    "name": lease_name or snooped.get("name", ""),
                    "inactive": inactive,
                    "last_seen": int(sampled_at - inactive / 1000),
                }
            )
    for band, rows in clients.items():
        out[f"clientslist{band}"] = rows

    # DHCP snooping table for dhcp_bindings (times on the AP's clock).
    if first.get("snoop") is not None:
        out["dhcp_now"] = int(ap_realtime)
        out["dhcp"] = snoop
    return out
