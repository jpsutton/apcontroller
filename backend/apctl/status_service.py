from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from apctl import dhcp_bindings, oui
from apctl.models import Host, RootConfig
from apctl.poll_service import MAX_AGENT_BYTES, ntp_state_path, poll_state_path
from apctl.validation import confine_path, safe_int

# Cap the number of client rows parsed from a single (untrusted) AP payload.
MAX_CLIENTS_PER_BAND = 512
BANDS = ("2g", "5g", "6g")


def _strip_secrets(host_obj: dict[str, Any]) -> dict[str, Any]:
    out = dict(host_obj)
    if "password" in out:
        out["password"] = ""
    return out


def _load_agent(data_path: Path) -> dict[str, Any]:
    """Parse the cached agent JSON defensively.

    The file content is whatever a managed AP returned, so treat it as hostile:
    cap the bytes read and swallow any parse error (including RecursionError from
    a deeply nested document) rather than letting it 500 the status endpoint.
    """
    try:
        raw = data_path.read_bytes()[:MAX_AGENT_BYTES]
        parsed = json.loads(raw.decode("utf-8", "replace"))
        return parsed if isinstance(parsed, dict) else {}
    except (ValueError, RecursionError, OSError):
        return {}


def cached_status(host: Host, state_dir: Path) -> dict[str, Any]:
    """The last parsed status document of ``host`` ({} when there is none)."""
    path = confine_path(state_dir, f"{host.ipaddr}-{host.id}")
    return _load_agent(path) if path.is_file() else {}


def _load_poll_state(path: Path) -> dict[str, Any] | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return None
    if not isinstance(raw, dict) or not isinstance(raw.get("ok"), bool):
        return None
    return raw


def _load_poll_state_any(path: Path) -> dict[str, Any] | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return None
    return raw if isinstance(raw, dict) else None


def build_host_payload(
    host: Host,
    *,
    state_dir: Path,
    include_secrets: bool,
    bindings: dict[str, dict[str, Any]] | None = None,
    aliases: dict[str, str] | None = None,
) -> dict[str, Any]:
    data_path = confine_path(state_dir, f"{host.ipaddr}-{host.id}")
    now = int(time.time())
    lastcontact = -1
    payload: dict[str, Any] = {
        "section": host.id,
        "enabled": bool(host.enabled),
        "name": host.name,
        "ipaddr": host.ipaddr,
        "port": host.port,
        "username": host.username,
        "password": host.password if include_secrets else "",
    }

    # Outcome of the latest poll attempt. When it failed, the cached payload is
    # from an earlier poll: AP details stay, but its client lists are dropped,
    # since those clients have most likely moved to another AP.
    poll = _load_poll_state(poll_state_path(state_dir, host)) if host.enabled else None
    payload["last_poll_ok"] = poll["ok"] if poll else None
    payload["last_poll_ago"] = max(0, now - safe_int(poll.get("ts", now))) if poll else -1
    payload["last_poll_error"] = str(poll.get("error", ""))[:200] if poll and not poll["ok"] else ""
    stale = bool(poll) and not poll["ok"]

    if host.enabled and data_path.is_file() and data_path.stat().st_size > 0:
        lastcontact = now - int(data_path.stat().st_mtime)
        agent = _load_agent(data_path)
        for key in (
            "hostname",
            "model",
            "load",
            "uptime",
            "mac",
            "software",
            "channels2g",
            "channels5g",
            "channels6g",
            "capabilities",
            "radios",
        ):
            if key in agent and agent[key] is not None:
                payload[key] = agent[key]
        for band in ("2g", "5g", "6g"):
            ck = f"clientslist{band}"
            if stale:
                continue
            if ck in agent and isinstance(agent[ck], list):
                clients: list[dict[str, Any]] = []
                for c in agent[ck][:MAX_CLIENTS_PER_BAND]:
                    if not isinstance(c, dict):
                        continue
                    mac = str(c.get("mac", ""))
                    ipaddr = str(c.get("ipaddr", "") or "")
                    name = str(c.get("name", "") or "")
                    # Fill gaps from bindings other APs snooped (client roamed
                    # here without a new DHCP exchange).
                    b = (bindings or {}).get(mac.lower())
                    if b:
                        ipaddr = ipaddr or b["ip"]
                        name = name or b["name"]
                    # An operator alias always wins over the snooped name.
                    name = (aliases or {}).get(mac.lower(), name)
                    row = {
                            "ssid": str(c.get("ssid", "")),
                            "mac": mac,
                            "vendor": oui.vendor(mac),
                            "rx": safe_int(c.get("rx", 0)),
                            "tx": safe_int(c.get("tx", 0)),
                            "signal": safe_int(c.get("signal", 0)),
                            "connected": safe_int(c.get("connected", 0)),
                            "wifi": safe_int(c.get("wifi", 0)),
                            "ipaddr": ipaddr,
                            "name": name,
                        }
                    # Collector (format 4) only: ms since the AP last heard the
                    # client, and that moment on the controller's clock.
                    if "last_seen" in c:
                        row["inactive"] = safe_int(c.get("inactive", 0))
                        row["last_seen"] = safe_int(c.get("last_seen", 0))
                    clients.append(row)
                payload[ck] = clients

    if host.enabled and data_path.is_file() and data_path.stat().st_size > 0:
        off = agent.get("clock_offset")
        if isinstance(off, (int, float)) and not isinstance(off, bool):
            payload["clock_offset"] = round(float(off), 1) + 0.0  # no -0.0
    ntp = _load_poll_state_any(ntp_state_path(state_dir, host)) if host.enabled else None
    if ntp:
        payload["ntp"] = {
            "mode": str(ntp.get("mode", ""))[:16],
            "result": str(ntp.get("result", ""))[:16],
            "detail": str(ntp.get("detail", ""))[:200],
            "ago": max(0, now - safe_int(ntp.get("ts", now))),
        }

    payload["lastcontact"] = lastcontact
    if not include_secrets:
        return _strip_secrets(payload)
    return payload


def dedup_clients(hosts: list[dict[str, Any]]) -> None:
    """Keep one entry per client MAC across all APs and bands.

    After a client roams or is steered, the AP it left keeps listing it until
    its inactivity timer expires (hostapd's default is 5 minutes). The entry
    with the most recent activity (``last_seen``, controller clock) wins.
    Entries without ``last_seen`` (legacy agent) are never dropped and never
    displace others.
    """
    best: dict[str, int] = {}
    for h in hosts:
        for band in BANDS:
            for c in h.get(f"clientslist{band}", ()):
                ls = c.get("last_seen")
                if ls:
                    key = c["mac"].lower()
                    best[key] = max(best.get(key, ls), ls)
    for h in hosts:
        for band in BANDS:
            ck = f"clientslist{band}"
            if ck in h:
                h[ck] = [
                    c
                    for c in h[ck]
                    if not c.get("last_seen") or c["last_seen"] >= best.get(c["mac"].lower(), 0)
                ]
    # Exact ties (same second) could still leave two: keep the first.
    seen: set[str] = set()
    for h in hosts:
        for band in BANDS:
            ck = f"clientslist{band}"
            if ck in h:
                kept = []
                for c in h[ck]:
                    key = c["mac"].lower()
                    if c.get("last_seen"):
                        if key in seen:
                            continue
                        seen.add(key)
                    kept.append(c)
                h[ck] = kept


def build_status(cfg: RootConfig, *, state_dir: Path, include_secrets: bool = False) -> dict[str, Any]:
    bindings = dhcp_bindings.load(state_dir, int(time.time()))
    aliases = {c.mac: c.alias for c in cfg.clients if c.alias}
    hosts = [
        build_host_payload(
            h, state_dir=state_dir, include_secrets=include_secrets, bindings=bindings, aliases=aliases
        )
        for h in cfg.hosts
    ]
    dedup_clients(hosts)
    return {"hosts": hosts}


def build_activity(host: Host, *, state_dir: Path) -> dict[str, Any]:
    path = confine_path(state_dir, f"{host.ipaddr}.txt")
    activity: list[dict[str, Any]] = []
    if host.enabled and host.ipaddr and path.is_file() and path.stat().st_size > 0:
        lines = path.read_text(encoding="utf-8").splitlines()
        for line in lines[-672:]:
            parts = line.split()
            if len(parts) >= 2:
                try:
                    activity.append({"timestamp": int(parts[0]), "value": int(parts[1])})
                except ValueError:
                    continue
    return {"activity": activity}
