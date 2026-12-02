"""Client IPv4 addresses and host names learned by the APs' DHCP snooping.

Each AP running the controller firmware reports the bindings its
apctl-dhcpsnoop daemon has seen (agent payload: "dhcp" plus "dhcp_now", the
AP's clock when it reported). The controller merges them across APs, so a
client that roamed to another AP without a new DHCP exchange still has a
name and address. Times are converted relative to the AP's own clock, which
may be wrong on an AP without NTP.

The data comes from untrusted wireless clients and APs: every field is
validated and the table is capped.
"""

from __future__ import annotations

import ipaddress
import json
import re
from pathlib import Path
from typing import Any

from apctl.validation import confine_path, safe_int

STATE_FILE = "dhcp-bindings.json"
MAX_BINDINGS = 4096
# Keep a binding this long after its lease ended or, without a lease, after
# it was last seen.
GRACE_SECS = 3600

_MAC = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$")
_NAME = re.compile(r"^[A-Za-z0-9._-]{1,63}$")


def _path(state_dir: Path) -> Path:
    return confine_path(state_dir, STATE_FILE)


def _valid_ip(v: Any) -> str:
    if not isinstance(v, str):
        return ""
    try:
        ip = ipaddress.IPv4Address(v)
    except ValueError:
        return ""
    return "" if ip.is_unspecified or ip.is_multicast else str(ip)


def _valid_name(v: Any) -> str:
    return v if isinstance(v, str) and _NAME.fullmatch(v) else ""


def _alive(b: dict[str, Any], now: int) -> bool:
    end = b["ip_expires"] if b.get("ip") and b["ip_expires"] else b["seen"]
    return end + GRACE_SECS >= now


def load(state_dir: Path, now: int) -> dict[str, dict[str, Any]]:
    """{mac: {ip, ip_expires, name, seen}} with expired bindings dropped."""
    try:
        raw = json.loads(_path(state_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    out: dict[str, dict[str, Any]] = {}
    if not isinstance(raw, dict):
        return out
    for mac, b in list(raw.items())[:MAX_BINDINGS]:
        if not isinstance(mac, str) or not _MAC.fullmatch(mac) or not isinstance(b, dict):
            continue
        entry = {
            "ip": _valid_ip(b.get("ip")),
            "ip_expires": safe_int(b.get("ip_expires", 0)),
            "name": _valid_name(b.get("name")),
            "seen": safe_int(b.get("seen", 0)),
        }
        if _alive(entry, now):
            out[mac] = entry
    return out


def _save(state_dir: Path, table: dict[str, dict[str, Any]]) -> None:
    path = _path(state_dir)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(table, separators=(",", ":")), encoding="utf-8")
    try:
        tmp.chmod(0o600)
    except OSError:
        pass
    tmp.replace(path)


def parse_agent(agent: dict[str, Any], now: int) -> list[dict[str, Any]]:
    """Validated bindings from one agent payload, with times on the controller's clock."""
    rows = agent.get("dhcp")
    ap_now = safe_int(agent.get("dhcp_now", 0))
    if not isinstance(rows, list) or ap_now <= 0:
        return []
    out = []
    for r in rows[:MAX_BINDINGS]:
        if not isinstance(r, dict):
            continue
        mac = str(r.get("mac", "")).lower()
        if not _MAC.fullmatch(mac):
            continue
        seen_ago = max(0, ap_now - safe_int(r.get("seen", 0)))
        expires = safe_int(r.get("expires", 0))
        ip = _valid_ip(r.get("ip"))
        out.append(
            {
                "mac": mac,
                "ip": ip,
                "ip_expires": now + (expires - ap_now) if ip and expires > 0 else 0,
                "name": _valid_name(r.get("name")),
                "seen": now - seen_ago,
            }
        )
    return out


def merge(state_dir: Path, agent: dict[str, Any], now: int) -> None:
    """Merge one AP's bindings into the controller's table.

    Per MAC the newest observation wins, field by field: a newer sighting with
    only a host name keeps the address from an older, still valid lease.
    """
    incoming = parse_agent(agent, now)
    if not incoming:
        return
    table = load(state_dir, now)
    for b in incoming:
        cur = table.get(b["mac"])
        if cur is None:
            cur = {"ip": "", "ip_expires": 0, "name": "", "seen": 0}
            table[b["mac"]] = cur
        newer = b["seen"] >= cur["seen"]
        if b["ip"] and (newer or not cur["ip"]):
            cur["ip"], cur["ip_expires"] = b["ip"], b["ip_expires"]
        if b["name"] and (newer or not cur["name"]):
            cur["name"] = b["name"]
        cur["seen"] = max(cur["seen"], b["seen"])
    table = {m: b for m, b in table.items() if _alive(b, now)}
    if len(table) > MAX_BINDINGS:
        keep = sorted(table, key=lambda m: table[m]["seen"], reverse=True)[:MAX_BINDINGS]
        table = {m: table[m] for m in keep}
    _save(state_dir, table)
