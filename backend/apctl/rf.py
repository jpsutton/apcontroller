"""RF data from the APs: scan parsing, the neighbour matrix and planner inputs.

``share/apcontroller/apctl-rfscan.uc`` reports, per radio, the channels the
radio may use, what it heard in its last scan and the channel survey.
``parse_report`` turns that untrusted document into a small per-band summary
(stored per AP by ``rf_service``); ``build_inputs`` combines the summaries of
all APs with their live status into the planner's inputs.

Managed radios are recognised in other APs' scans by their BSSIDs (one per
SSID), so a scan from AP A measures how loudly A hears B. Everything else in
a scan is a foreign network.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from apctl.channel_plan import (
    BUSY_FACTOR,
    CCA_DBM,
    FOREIGN_FACTOR,
    UNHEARD_WEIGHT,
    PlanRadio,
    PowerRadio,
    weight,
)
from apctl.models import Host, RootConfig
from apctl.rf_channels import (
    BANDS,
    Span,
    channel_of,
    freq_of,
    htmode_width,
    overlap,
    sec_offset,
    span_of,
    subchannels,
    valid_channel,
)

FORMAT = 1
MAX_BSS = 256
MAX_FREQS = 128
MAX_IFACES = 64
# Scan results older than this (ms) are left out: the driver keeps entries
# from scans made days ago.
MAX_SEEN_MS = 3600 * 1000
# A foreign AP counts at most this much (same scale as channel_plan.weight).
MAX_FOREIGN = 100.0

_MAC = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$")
_HEX = re.compile(r"^(?:[0-9a-f]{2})*$")


def _num(v: Any) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v:
        return None
    return float(v)


def _int(v: Any, default: int = 0) -> int:
    n = _num(v)
    return int(n) if n is not None and abs(n) < 2**53 else default


def _mac(v: Any) -> str:
    s = v.lower() if isinstance(v, str) else ""
    return s if _MAC.fullmatch(s) else ""


def _text(v: Any, limit: int = 64) -> str:
    if not isinstance(v, str):
        return ""
    return "".join(c for c in v if c.isprintable())[:limit]


# -- information elements -----------------------------------------------------


def parse_ies(hexstr: Any) -> dict[str, Any]:
    """SSID and operating width from a BSS's information elements (hex).

    Width comes from the HT operation (secondary channel) and VHT operation
    (80/160 MHz) elements. 6 GHz-only APs carry their width in the HE
    operation element, which is not decoded: they count as 20 MHz.
    """
    out: dict[str, Any] = {"ssid": "", "width": 20}
    if not isinstance(hexstr, str) or len(hexstr) > 8192 or not _HEX.fullmatch(hexstr.lower()):
        return out
    data = bytes.fromhex(hexstr)
    ht_sec = 0
    vht: tuple[int, int, int] | None = None
    i = 0
    while i + 2 <= len(data):
        eid, ln = data[i], data[i + 1]
        body = data[i + 2:i + 2 + ln]
        if len(body) < ln:
            break
        if eid == 0:
            out["ssid"] = "".join(chr(b) if 32 <= b < 127 else "?" for b in body)[:32]
        elif eid == 61 and ln >= 2:
            ht_sec = {1: 1, 3: -1}.get(body[1] & 0x03, 0)
        elif eid == 192 and ln >= 3:
            vht = (body[0], body[1], body[2])
        i += 2 + ln
    if vht and vht[0] >= 1:
        out["width"] = 160 if vht[2] and abs(vht[2] - vht[1]) == 8 else 80
    elif ht_sec:
        out["width"] = 40
        # Which side the secondary channel is on (2.4 GHz HT40+/-).
        out["sec"] = ht_sec
    return out


def foreign_span(band: str, channel: int, width: int, sec: int = 0):
    """Spectrum of a foreign BSS: like ``span_of``, but a 2.4 GHz HT40 network
    uses the secondary side it announced rather than the usual +/- rule."""
    if band == "2g" and width == 40 and sec:
        c = channel + 2 * sec
        f = freq_of(band, c)
        return Span(f - 20, f + 20) if f else span_of(band, channel, 20)
    return span_of(band, channel, width) or span_of(band, channel, 20)


# -- foreign networks -----------------------------------------------------------

# BSSIDs of one access point radio heard within this many dB of each other.
SAME_RADIO_DB = 4


def _related_macs(a: str, b: str) -> bool:
    """True when two BSSIDs look like virtual interfaces of one radio.

    Vendors derive the extra BSSIDs of a radio from its base address: by
    changing the first octet (locally administered variants), the last
    nibble or octet, or a middle octet. Matching on five of six octets, or on
    the last two, covers the common schemes.
    """
    x, y = a.split(":"), b.split(":")
    return x[1:] == y[1:] or x[:5] == y[:5] or x[4:] == y[4:]


def group_foreign(seen: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge the BSSIDs of each foreign radio into one entry.

    An access point that broadcasts four SSIDs shows up as four BSSIDs on the
    same channel at the same level; it is still one transmitter, and must
    count once. Entries are merged when they share channel and width, are
    within ``SAME_RADIO_DB`` of each other, and have related MACs. Each result
    keeps the loudest level, the SSIDs it carries and how many BSSIDs it had.
    """
    n = len(seen)
    parent = list(range(n))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i in range(n):
        for j in range(i + 1, n):
            a, b = seen[i], seen[j]
            if (a["channel"], a["width"]) == (b["channel"], b["width"]) \
                    and abs(a["signal"] - b["signal"]) <= SAME_RADIO_DB and _related_macs(a["bssid"], b["bssid"]):
                parent[find(i)] = find(j)
    groups: dict[int, list[dict[str, Any]]] = {}
    for i in range(n):
        groups.setdefault(find(i), []).append(seen[i])
    out = []
    for members in groups.values():
        loudest = max(members, key=lambda m: m["signal"])
        ssids = sorted({m["ssid"] for m in members if m.get("ssid")})
        out.append({**loudest, "ssid": ", ".join(ssids), "bssids": len(members)})
    return sorted(out, key=lambda f: -f["signal"])


# -- report parsing -----------------------------------------------------------


def parse_chanlist(v: Any, band: str) -> list[int]:
    """Channels of a hostapd ``chanlist`` / UCI ``channels`` value.

    Accepts a string or list of items such as ``"36 40"``, ``"36-48"`` or
    ``"36,40"``; ranges are expanded to the valid channels of ``band``.
    """
    items = v if isinstance(v, list) else [v] if isinstance(v, str) else []
    out: set[int] = set()
    for item in items[:64]:
        if not isinstance(item, str):
            continue
        for tok in re.split(r"[\s,]+", item.strip())[:64]:
            lo, _, hi = tok.partition("-")
            if not lo.isdigit() or (hi and not hi.isdigit()):
                continue
            a, b = int(lo), int(hi or lo)
            if 0 < a <= b <= 233:
                out.update(c for c in range(a, b + 1) if valid_channel(band, c))
    return sorted(out)


def _band_of_freq(freq: int) -> tuple[str, int] | None:
    return channel_of(freq)


def parse_report(doc: Any, received_at: float) -> dict[str, Any] | None:
    """Per-band summary of one AP's rfscan document, or None if malformed."""
    if not isinstance(doc, dict) or doc.get("format") != FORMAT:
        return None
    ifaces = doc.get("ifaces") if isinstance(doc.get("ifaces"), list) else []
    radios_cfg = doc.get("radios") if isinstance(doc.get("radios"), dict) else {}
    phys = doc.get("phys") if isinstance(doc.get("phys"), list) else []

    # wiphy -> band, its AP interfaces and their BSSIDs.
    by_wiphy: dict[int, dict[str, Any]] = {}
    for i in ifaces[:MAX_IFACES]:
        if not isinstance(i, dict) or not isinstance(i.get("ifname"), str):
            continue
        cb = _band_of_freq(_int(i.get("freq")))
        if cb is None:
            continue
        w = by_wiphy.setdefault(_int(i.get("wiphy"), -1), {
            "band": cb[0], "channel": cb[1], "ifnames": [], "bssids": [],
            "width": {0: 20, 1: 20, 2: 40, 3: 80, 4: 160, 5: 160}.get(_int(i.get("channel_width"), -1), 0),
            "txpower": _int(i.get("txpower")) // 100,
        })
        w["ifnames"].append(_text(i["ifname"], 32))
        if _mac(i.get("mac")):
            w["bssids"].append(_mac(i.get("mac")))

    out: dict[str, Any] = {"at": int(received_at), "mode": _text(doc.get("mode"), 8), "radios": {}}
    for p in phys[:8]:
        if not isinstance(p, dict):
            continue
        w = by_wiphy.get(_int(p.get("wiphy"), -1))
        if w is None or w["band"] in out["radios"]:
            continue
        band = w["band"]
        # UCI radio section and its settings, matched through the interfaces.
        radio_name, rcfg = "", {}
        for name, r in radios_cfg.items():
            if isinstance(r, dict) and isinstance(r.get("ifnames"), list) and set(r["ifnames"]) & set(w["ifnames"]):
                radio_name, rcfg = _text(name, 32), r
                break
        allowed = []
        for f in (p.get("freqs") if isinstance(p.get("freqs"), list) else [])[:MAX_FREQS]:
            if not isinstance(f, dict):
                continue
            cb = _band_of_freq(_int(f.get("freq")))
            if cb is None or cb[0] != band or f.get("disabled") is True:
                continue
            radar = f.get("radar") is True
            # no_ir without radar: the AP may not start a network there at all
            # (passive-only in this regulatory domain).
            if f.get("no_ir") is True and not radar:
                continue
            allowed.append({
                "channel": cb[1],
                "dfs": radar,
                "max_dbm": _int(f.get("max_tx_power")) // 100,
                "no40p": f.get("no_ht40_plus") is True,
                "no40m": f.get("no_ht40_minus") is True,
                "no80": f.get("no_80mhz") is True,
                "no160": f.get("no_160mhz") is True,
            })
        survey: dict[str, dict[str, int]] = {}
        for s in (p.get("survey") if isinstance(p.get("survey"), list) else [])[:MAX_FREQS]:
            if not isinstance(s, dict):
                continue
            cb = _band_of_freq(_int(s.get("freq")))
            t, busy = _int(s.get("time")), _int(s.get("busy"))
            if cb is None or cb[0] != band or t <= 0:
                continue
            survey[str(cb[1])] = {"busy": round(min(busy, t) * 100 / t), "noise": _int(s.get("noise"))}
        scan = p.get("scan") if isinstance(p.get("scan"), dict) else {}
        seen = []
        for b in (scan.get("bss") if isinstance(scan.get("bss"), list) else [])[:MAX_BSS]:
            if not isinstance(b, dict) or not _mac(b.get("bssid")):
                continue
            cb = _band_of_freq(_int(b.get("freq")))
            sig = _num(b.get("signal"))
            age = _int(b.get("seen_ms"), 0)
            if cb is None or cb[0] != band or sig is None or age > MAX_SEEN_MS:
                continue
            ie = parse_ies(b.get("ies"))
            seen.append({
                "bssid": _mac(b.get("bssid")),
                "ssid": ie["ssid"],
                "channel": cb[1],
                "width": ie["width"],
                "sec": ie.get("sec", 0),
                "signal": round(sig / 100),
            })
        scan_error = _text(scan.get("error"), 120)
        skipped = ""
        if scan_error and w["channel"]:
            # Linux does not let a radio leave a DFS channel to scan (outside
            # ETSI): it must keep listening for radar there.
            dfs_chans = {a["channel"] for a in allowed if a["dfs"]}
            span = subchannels(band, w["channel"], w["width"] or 20)
            if dfs_chans & set(span):
                skipped = "dfs"
                scan_error = f"not possible on a DFS channel ({scan_error})"[:120]
        out["radios"][band] = {
            "radio": radio_name,
            "ifnames": w["ifnames"],
            "bssids": w["bssids"],
            "channel": w["channel"],
            "width": w["width"] or htmode_width(str(rcfg.get("htmode") or "")),
            "txpower": w["txpower"],
            "htmode": _text(rcfg.get("htmode"), 16),
            "country": _text(rcfg.get("country"), 4),
            "allowed": allowed,
            "survey": survey,
            "scanned": scan.get("triggered") is True,
            "scan_error": scan_error,
            "scan_skipped": skipped,
            # When ``seen`` was measured by a real scan (0: kernel cache only).
            "seen_at": int(received_at) if scan.get("triggered") is True else 0,
            "seen": seen,
            # Radar fallback channels: saved in UCI, and running in hostapd.
            "chanlist_saved": parse_chanlist(rcfg.get("chanlist"), band),
            "chanlist": parse_chanlist(p.get("chanlist"), band),
        }
    return out


# -- channel candidates ---------------------------------------------------------


def candidates(radio: dict[str, Any], band: str, width: int, *, allow_dfs: bool,
               only: list[int] | None = None) -> list[int]:
    """Primary channels this radio may use at ``width``."""
    allowed = {a["channel"]: a for a in radio.get("allowed", []) if isinstance(a, dict)}
    out = []
    for ch, a in sorted(allowed.items()):
        if only is not None and ch not in only:
            continue
        subs = subchannels(band, ch, width)
        if not subs or any(s not in allowed for s in subs):
            continue
        if not allow_dfs and any(allowed[s]["dfs"] for s in subs):
            continue
        if width == 40:
            off = sec_offset(band, ch, width)
            if (off > 0 and a.get("no40p")) or (off < 0 and a.get("no40m")):
                continue
        if width == 80 and any(allowed[s].get("no80") for s in subs):
            continue
        if width == 160 and any(allowed[s].get("no160") for s in subs):
            continue
        out.append(ch)
    return out


# -- planner inputs -----------------------------------------------------------


@dataclass
class RadioView:
    """Everything known about one managed radio, for the planner and the UI."""

    key: str
    host: str
    band: str
    enabled: bool = True
    channel: int = 0
    width: int = 0
    plan_width: int = 0
    txpower: int = 0
    max_dbm: int = 0
    clients: int = 0
    busy: int = 0
    pinned: int = 0
    fixed_txpower: int = 0
    candidates: list[int] = field(default_factory=list)
    dfs: list[int] = field(default_factory=list)
    htmode: str = ""
    country: str = ""
    scanned_at: int = 0
    scanned: bool = False
    scan_error: str = ""
    # Why the last scan did not run ("dfs": the radio is on a DFS channel).
    scan_skipped: str = ""
    # Radar fallback channels saved on the AP, and the ones hostapd runs with.
    chanlist_saved: list[int] = field(default_factory=list)
    chanlist: list[int] = field(default_factory=list)

    def is_dfs(self, channel: int, width: int = 0) -> bool:
        """True when ``channel`` at ``width`` touches a DFS channel."""
        return any(sub in self.dfs for sub in subchannels(self.band, channel, width or self.plan_width or 20))


def policy(cfg: RootConfig, host: Host, band: str) -> tuple[bool, int, int, int]:
    """(enabled, fixed channel, width, fixed txpower) for one radio."""
    bp = cfg.rf.bands.get(band)
    ov = host.radios.get(band)
    enabled = (bp.enabled if bp else True) and (ov.enabled if ov else True)
    channel = (ov.channel if ov and ov.channel else 0) or (bp.channel if bp else 0)
    txpower = (ov.txpower if ov and ov.txpower else 0) or (bp.txpower if bp else 0)
    return enabled, channel, bp.width if bp else 0, txpower


@dataclass
class Inputs:
    radios: dict[str, RadioView]
    plan_radios: list[PlanRadio]
    weights: dict[frozenset[str], float]
    # (hearer key, heard key) -> RSSI in dBm.
    heard: dict[tuple[str, str], float]
    foreign: dict[str, list[dict[str, Any]]]


def build_inputs(
    cfg: RootConfig,
    reports: dict[str, dict[str, Any]],
    statuses: dict[str, dict[str, Any]],
    *,
    blocked: dict[str, list[int]] | None = None,
) -> Inputs:
    """Planner inputs from the stored RF reports and the live status.

    ``reports`` and ``statuses`` are keyed by host id. ``blocked`` lists, per
    radio key, channels to avoid for now (radar hits).
    """
    rf = cfg.rf
    views: dict[str, RadioView] = {}
    owner: dict[str, str] = {}  # bssid -> radio key
    for h in cfg.hosts:
        if not h.enabled:
            continue
        rep = (reports.get(h.id) or {}).get("radios", {})
        st = statuses.get(h.id) or {}
        st_radios = st.get("radios") if isinstance(st.get("radios"), dict) else {}
        for band in BANDS:
            r = rep.get(band)
            sr = st_radios.get(band) if isinstance(st_radios.get(band), dict) else None
            if r is None and sr is None:
                continue
            key = f"{h.id}/{band}"
            enabled, pinned, width, fixed_tx = policy(cfg, h, band)
            v = RadioView(key=key, host=h.id, band=band, enabled=enabled, pinned=pinned, fixed_txpower=fixed_tx)
            # Live state first; the RF report fills in what status lacks.
            v.channel = _int((sr or {}).get("channel")) or _int((r or {}).get("channel"))
            v.width = _int((sr or {}).get("width")) or _int((r or {}).get("width"))
            v.txpower = _int((sr or {}).get("txpower")) or _int((r or {}).get("txpower"))
            v.busy = _int((sr or {}).get("busy"))
            v.clients = len(st.get(f"clientslist{band}") or [])
            v.plan_width = width or v.width or 20
            if r:
                v.htmode, v.country = r.get("htmode", ""), r.get("country", "")
                v.scanned = bool(r.get("scanned"))
                # Reports from before seen_at existed: the report time.
                v.scanned_at = _int(r.get("seen_at")) if "seen_at" in r else _int((reports.get(h.id) or {}).get("at"))
                v.scan_error = _text(r.get("scan_error"), 120)
                v.scan_skipped = _text(r.get("scan_skipped"), 16)
                v.chanlist_saved = [c for c in r.get("chanlist_saved", []) if isinstance(c, int)]
                v.chanlist = [c for c in r.get("chanlist", []) if isinstance(c, int)]
                only = rf.channels_2g if band == "2g" else None
                cands = candidates(r, band, v.plan_width, allow_dfs=rf.allow_dfs, only=only)
                bad = set((blocked or {}).get(key, []))
                v.candidates = [c for c in cands if not bad & set(subchannels(band, c, v.plan_width))]
                v.dfs = [a["channel"] for a in r.get("allowed", []) if a.get("dfs")]
                v.max_dbm = max((a.get("max_dbm", 0) for a in r.get("allowed", [])
                                 if a.get("channel") == v.channel), default=0)
                for b in r.get("bssids", []):
                    owner[b] = key
            views[key] = v

    # Who hears whom, and foreign networks per radio.
    heard: dict[tuple[str, str], float] = {}
    foreign: dict[str, list[dict[str, Any]]] = {}
    for key, v in views.items():
        r = (reports.get(v.host) or {}).get("radios", {}).get(v.band)
        if not r:
            continue
        for s in r.get("seen", []):
            other = owner.get(s["bssid"])
            if other == key:
                continue
            if other:
                if views[other].band == v.band:
                    heard[(key, other)] = max(heard.get((key, other), -200.0), float(s["signal"]))
            else:
                foreign.setdefault(key, []).append(s)
    foreign = {k: group_foreign(v) for k, v in foreign.items()}

    weights: dict[frozenset[str], float] = {}
    keys = sorted(views)
    for i, a in enumerate(keys):
        for b in keys[i + 1:]:
            if views[a].band != views[b].band:
                continue
            levels = [heard[p] for p in ((a, b), (b, a)) if p in heard]
            if levels:
                weights[frozenset((a, b))] = weight(sum(levels) / len(levels))
            elif views[a].scanned and views[b].scanned:
                weights[frozenset((a, b))] = UNHEARD_WEIGHT

    plan_radios = []
    for key, v in views.items():
        # A radio that is off, or whose channel is unknown, is not planned; a
        # pin the radio cannot use (wrong band, not allowed here) keeps it
        # where it is rather than moving it somewhere invalid.
        if not v.enabled or not v.channel:
            continue
        if v.pinned and v.pinned not in v.candidates:
            continue
        ext: dict[int, float] = {}
        r = (reports.get(v.host) or {}).get("radios", {}).get(v.band) or {}
        survey = r.get("survey", {})
        own = set(subchannels(v.band, v.channel, v.width or 20)) if v.channel else set()
        for ch in v.candidates:
            span = span_of(v.band, ch, v.plan_width)
            cost = 0.0
            for f in foreign.get(key, []):
                o = overlap(span, foreign_span(v.band, f["channel"], f["width"], f.get("sec", 0)))
                if o:
                    cost += o * min(MAX_FOREIGN, 10 ** ((f["signal"] - CCA_DBM) / 10)) * FOREIGN_FACTOR
            # Busy time on the channel's 20 MHz parts, except where this radio
            # itself transmits (its own traffic is not interference).
            subs = [s for s in subchannels(v.band, ch, v.plan_width) if s not in own]
            busy = [survey[str(s)]["busy"] for s in subs if str(s) in survey]
            if busy:
                cost += BUSY_FACTOR * max(busy)
            ext[ch] = round(cost, 3)
        plan_radios.append(PlanRadio(
            key=key, host=v.host, band=v.band, width=v.plan_width, current=v.channel,
            candidates=v.candidates, pinned=v.pinned,
            clients=v.clients, external=ext,
        ))
    return Inputs(radios=views, plan_radios=plan_radios, weights=weights, heard=heard, foreign=foreign)


def power_inputs(inp: Inputs, *, min_dbm: int) -> list[PowerRadio]:
    """Transmit power control inputs: how loudly neighbours hear each radio."""
    out = []
    for key, v in inp.radios.items():
        if not v.enabled or v.fixed_txpower or v.txpower <= 0:
            continue
        heard_by = [lvl for (hearer, heard), lvl in inp.heard.items() if heard == key]
        out.append(PowerRadio(key=key, txpower=v.txpower, min_dbm=min_dbm,
                              max_dbm=v.max_dbm or v.txpower, heard_by=heard_by))
    return out


def channel_freq(band: str, channel: int) -> int:
    return freq_of(band, channel)
