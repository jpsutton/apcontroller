"""Side-by-side diff of an AP's running config against what a group deploys.

The AP side is ``uci show wireless`` and ``uci show network`` read over SSH
(read-only). The controller side is ``build_deploy_document``: exactly what a
deploy would send for this group and AP. Both are reduced to one canonical
``<object>.<field> = <value>`` line per setting, sorted, so the diff is stable
whatever the order of the UCI sections:

- ``wifi:<ssid>@<band>.<field>``  wifi-iface settings (the key is only ever
  reported as set/unset, never its value);
- ``bridge-vlan:<device>.<tag>.ports``  bridge VLAN membership;
- ``interface:<name>.<field>``  L3 stub interfaces (device, proto).

Everything comes from an AP (untrusted): values are length-capped and the
diff is plain text.
"""

from __future__ import annotations

from typing import Any

from apctl.deploy_service import build_deploy_document
from apctl.models import Group, Host, RootConfig
from apctl.rf_channels import htmode_width

MAX_VALUE = 160
NETWORK_MARKER = "--NETWORK--"

# Fields compared for a wifi-iface. bss_transition is left out: it depends on
# the wpad build on the AP, not on the controller's config.
WIFI_FIELDS = (
    "mode",
    "network",
    "encryption",
    "key",
    "hidden",
    "isolate",
    "disabled",
    "macfilter",
    "maclist",
    "ieee80211k",
    "ieee80211r",
    "mobility_domain",
)


def _v(v: Any) -> str:
    return "".join(c for c in str(v) if c.isprintable())[:MAX_VALUE]


def parse_uci(text: str) -> dict[str, dict[str, str]]:
    """{section: {field: value}} from ``uci show`` output (``__type__`` for the
    section's type line)."""
    out: dict[str, dict[str, str]] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or "=" not in line:
            continue
        left, _, right = line.partition("=")
        # uci show prints "<package>.<section>[.<field>]=..."
        _, _, rest = left.partition(".")
        sec, _, field = rest.partition(".")
        val = right
        if len(val) >= 2 and val[0] == val[-1] == "'":
            val = val[1:-1]
        out.setdefault(sec, {})[("__type__" if not field else field)] = _v(val)
    return out


def _band(radio: dict[str, str], device: str) -> str:
    b = radio.get("band", "")
    if b:
        return b
    hw = radio.get("hwmode", "")
    if hw == "11g":
        return "2g"
    if hw == "11a":
        return "5g"
    return device or "?"


def running_view(wireless: str, network: str, *, iface_names: set[str] | None = None) -> list[str]:
    """Canonical lines for the AP's running Wi-Fi and relevant network config."""
    wl = parse_uci(wireless)
    nw = parse_uci(network)
    lines: list[str] = []
    seen: dict[str, int] = {}
    for sec, f in wl.items():
        if f.get("__type__") != "wifi-iface":
            continue
        device = f.get("device", "")
        key = f"{f.get('ssid', '')}@{_band(wl.get(device, {}), device)}"
        seen[key] = seen.get(key, 0) + 1
        if seen[key] > 1:
            key = f"{key}#{seen[key]}"
        for field in WIFI_FIELDS:
            if field == "key":
                lines.append(f"wifi:{key}.key = {'set' if f.get('key') else 'unset'}")
            elif field == "mode":
                lines.append(f"wifi:{key}.mode = {f.get('mode', '')}")
            elif field in ("hidden", "isolate", "disabled", "ieee80211k", "ieee80211r"):
                lines.append(f"wifi:{key}.{field} = {f.get(field, '0')}")
            else:
                lines.append(f"wifi:{key}.{field} = {f.get(field, '')}")
    for sec, f in wl.items():
        if f.get("__type__") != "wifi-device":
            continue
        band = _band(f, sec)
        lines.append(f"radio:{band}.country = {f.get('country', '')}")
        lines.append(f"radio:{band}.channel = {f.get('channel', '')}")
        lines.append(f"radio:{band}.width = {htmode_width(f.get('htmode', ''))}")
        lines.append(f"radio:{band}.txpower = {f.get('txpower', '')}")
        lines.append(f"radio:{band}.disabled = {f.get('disabled', '0')}")
    for sec, f in nw.items():
        typ = f.get("__type__")
        if typ == "bridge-vlan":
            lines.append(f"bridge-vlan:{f.get('device', '')}.{f.get('vlan', '')}.ports = {f.get('ports', '')}")
        elif typ == "interface":
            dev = f.get("device", "")
            if dev.startswith("br-lan") or sec in (iface_names or set()):
                lines.append(f"interface:{sec}.device = {dev}")
                lines.append(f"interface:{sec}.proto = {f.get('proto', '')}")
    return sorted(lines)


def desired_view(cfg: RootConfig, group: Group, host: Host) -> list[str]:
    """Canonical lines for what a deploy of ``group`` sends to ``host``."""
    doc = build_deploy_document(cfg, group, host)
    lines: list[str] = []
    for w in doc["wifis"]:
        key = f"{w['ssid']}@{w['band']}"
        vals = {
            "mode": "ap",
            "network": w["network"],
            "encryption": w["encryption"],
            "key": "set" if w["key"] else "unset",
            "hidden": w["hidden"],
            "isolate": w["isolate"],
            "disabled": 0 if w["enabled"] else 1,
            "macfilter": w["macfilter"],
            "maclist": w["maclist"],
            "ieee80211k": 1 if w.get("rrm", w["steering"]) else 0,
        }
        ft = w.get("ft") and str(w["encryption"]).startswith(("psk", "sae", "wpa"))
        vals["ieee80211r"] = 1 if ft else 0
        vals["mobility_domain"] = w.get("mobility_domain", "") if ft else ""
        for field, val in vals.items():
            lines.append(f"wifi:{key}.{field} = {val}")
    # Radio options a deploy writes; 0/"" means it leaves them alone, and the
    # channel planner's choices are not the group's configuration.
    for r in doc.get("radios", []):
        b = r["band"]
        if r["country"]:
            lines.append(f"radio:{b}.country = {r['country']}")
        for field in ("channel", "width", "txpower"):
            if r[field]:
                lines.append(f"radio:{b}.{field} = {r[field]}")
        if not r["enabled"]:
            lines.append(f"radio:{b}.disabled = 1")
    if doc.get("trunk_port"):
        for v in doc["vlans"]:
            lines.append(f"bridge-vlan:{v['device']}.{v['tag']}.ports = {doc['trunk_port']}:t")
            lines.append(f"interface:{v['name']}.device = {v['device']}.{v['tag']}")
            lines.append(f"interface:{v['name']}.proto = none")
    return sorted(lines)


def _key(line: str) -> str:
    return line.partition(" = ")[0]


def side_by_side(left: list[str], right: list[str]) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Rows pairing the left (running) and right (controller) lines by key.

    Lines are ``<object>.<field> = <value>``, so the key (everything before
    `` = ``) identifies the setting: a setting present on both sides with
    different values is one ``changed`` row, not an unrelated remove/add pair.
    Rows are ordered by key; each row has ``left``/``right`` text (None when
    absent), ``ln``/``rn`` line numbers on each side, and ``kind``: same,
    changed, removed (only on the AP) or added (only in the controller).
    """
    lmap: dict[str, list[str]] = {}
    rmap: dict[str, list[str]] = {}
    for x in left:
        lmap.setdefault(_key(x), []).append(x)
    for x in right:
        rmap.setdefault(_key(x), []).append(x)
    rows: list[dict[str, Any]] = []
    summary = {"same": 0, "changed": 0, "removed": 0, "added": 0}
    ln = rn = 0
    for key in sorted(set(lmap) | set(rmap)):
        lvals = lmap.get(key, [])
        rvals = rmap.get(key, [])
        for i in range(max(len(lvals), len(rvals))):
            l = lvals[i] if i < len(lvals) else None
            r = rvals[i] if i < len(rvals) else None
            if l is not None:
                ln += 1
            if r is not None:
                rn += 1
            if l == r:
                kind = "same"
            elif l is not None and r is not None:
                kind = "changed"
            elif l is not None:
                kind = "removed"
            else:
                kind = "added"
            rows.append(
                {"left": l, "right": r, "ln": ln if l is not None else None,
                 "rn": rn if r is not None else None, "kind": kind}
            )
            summary[kind] += 1
    return rows, summary


def config_diff(
    cfg: RootConfig, group: Group, host: Host, wireless: str, network: str
) -> dict[str, Any]:
    desired = desired_view(cfg, group, host)
    ifaces = {v.id for v in cfg.vlans if any(w.vlan == v.id for w in cfg.wifis if w.id in group.wifi)}
    running = running_view(wireless, network, iface_names=ifaces)
    # Radio lines: only the bands this AP has, and on the AP side only the
    # options the controller manages.
    bands = {_key(x).split(".")[0] for x in running if x.startswith("radio:")}
    desired = [x for x in desired if not x.startswith("radio:") or _key(x).split(".")[0] in bands]
    wanted = {_key(x) for x in desired}
    running = [x for x in running if not x.startswith("radio:") or _key(x) in wanted]
    rows, summary = side_by_side(running, desired)
    return {"rows": rows, "summary": summary}
