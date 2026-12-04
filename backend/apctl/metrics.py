"""Prometheus metrics and syslog forwarding.

``render_metrics`` turns the cached per-AP status into Prometheus text
exposition (hand-written: no dependency). Every value comes from an AP, so it
is bounded and sanitized first, and label values are escaped.

``apply_syslog`` attaches (or removes) a syslog handler on the ``apctl``
logger, which is where events are logged.
"""

from __future__ import annotations

import json
import logging
import logging.handlers
import math
import socket
from pathlib import Path
from typing import Any

from apctl.models import Host, RootConfig, SyslogTarget
from apctl.poll_service import MAX_AGENT_BYTES, poll_state_path
from apctl.validation import confine_path, safe_int

log = logging.getLogger("apctl.metrics")

BANDS = ("2g", "5g", "6g")


def _esc(v: Any) -> str:
    return str(v).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _labels(**kv: Any) -> str:
    return "{" + ",".join(f'{k}="{_esc(v)}"' for k, v in kv.items()) + "}"


def _num(v: Any) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    f = float(v)
    return f if math.isfinite(f) else None


def _status(state_dir: Path, host: Host) -> dict[str, Any]:
    try:
        raw = confine_path(state_dir, f"{host.ipaddr}-{host.id}").read_bytes()[:MAX_AGENT_BYTES]
        doc = json.loads(raw.decode("utf-8", "replace"))
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def _poll_ok(state_dir: Path, host: Host) -> bool:
    try:
        rec = json.loads(poll_state_path(state_dir, host).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(rec, dict) and rec.get("ok") is True


def _load1(load: Any) -> float | None:
    try:
        return float(str(load).split()[0])
    except (ValueError, IndexError):
        return None


def render_metrics(cfg: RootConfig, state_dir: Path, *, include_clients: bool = False) -> str:
    """Prometheus text exposition for the configured APs."""
    out: list[str] = []

    def family(name: str, typ: str, help_: str, samples: list[tuple[str, str | float]]) -> None:
        if not samples:
            return
        out.append(f"# HELP {name} {help_}")
        out.append(f"# TYPE {name} {typ}")
        for labels, value in samples:
            out.append(f"{name}{labels} {value}")

    up: list[tuple[str, int]] = []
    clients: list[tuple[str, int]] = []
    load: list[tuple[str, float]] = []
    uptime: list[tuple[str, int]] = []
    rx: list[tuple[str, int]] = []
    tx: list[tuple[str, int]] = []
    busy: list[tuple[str, int]] = []
    noise: list[tuple[str, int]] = []
    c_signal: list[tuple[str, int]] = []
    c_rx: list[tuple[str, int]] = []
    c_tx: list[tuple[str, int]] = []

    for h in cfg.hosts:
        if not h.enabled:
            continue
        lbl = _labels(host=h.id, name=h.name or h.id)
        up.append((lbl, 1 if h.ipaddr and _poll_ok(state_dir, h) else 0))
        st = _status(state_dir, h)
        for band in BANDS:
            rows = st.get(f"clientslist{band}")
            rows = rows if isinstance(rows, list) else []
            clients.append((_labels(host=h.id, band=band), len(rows)))
        l1 = _load1(st.get("load"))
        if l1 is not None:
            load.append((lbl, l1))
        ut = _num(st.get("uptime"))
        if ut is not None:
            uptime.append((lbl, int(ut)))
        netdev = st.get("netdev") if isinstance(st.get("netdev"), dict) else {}
        uplink = netdev.get("uplink") if isinstance(netdev.get("uplink"), dict) else {}
        for key, dest in (("rx", rx), ("tx", tx)):
            n = _num(uplink.get(key))
            if n is not None and n >= 0:
                dest.append((lbl, int(n)))
        radios = st.get("radios") if isinstance(st.get("radios"), dict) else {}
        for band in BANDS:
            radio = radios.get(band) if isinstance(radios.get(band), dict) else None
            if not radio:
                continue
            b = _num(radio.get("busy"))
            if b is not None and 0 <= b <= 100:
                busy.append((_labels(host=h.id, band=band), int(b)))
            n = _num(radio.get("noise"))
            if n is not None:
                noise.append((_labels(host=h.id, band=band), int(n)))
        if include_clients:
            seen: dict[str, dict[str, Any]] = {}
            for band in BANDS:
                for c in st.get(f"clientslist{band}") or []:
                    if isinstance(c, dict) and isinstance(c.get("mac"), str):
                        prev = seen.get(c["mac"])
                        if prev is None or safe_int(c.get("last_seen")) >= safe_int(prev.get("last_seen")):
                            seen[c["mac"]] = c
            for mac, c in seen.items():
                cl = _labels(host=h.id, mac=mac)
                s = _num(c.get("signal"))
                if s is not None:
                    c_signal.append((cl, int(s)))
                for key, dest in (("rx", c_rx), ("tx", c_tx)):
                    n = _num(c.get(key))
                    if n is not None and n >= 0:
                        dest.append((cl, int(n)))

    family("apctl_ap_up", "gauge", "AP answered its last poll (1) or not (0).", up)
    family("apctl_ap_clients", "gauge", "Associated clients per band.", clients)
    family("apctl_ap_load1", "gauge", "One-minute load average.", load)
    family("apctl_ap_uptime_seconds", "gauge", "AP uptime in seconds.", uptime)
    family("apctl_ap_rx_bytes_total", "counter", "Uplink received bytes.", rx)
    family("apctl_ap_tx_bytes_total", "counter", "Uplink transmitted bytes.", tx)
    family("apctl_radio_busy_ratio", "gauge", "In-use channel busy percentage.", busy)
    family("apctl_radio_noise_dbm", "gauge", "In-use channel noise floor (dBm).", noise)
    family("apctl_client_signal_dbm", "gauge", "Client signal (dBm).", c_signal)
    family("apctl_client_rx_bytes_total", "counter", "Client received bytes.", c_rx)
    family("apctl_client_tx_bytes_total", "counter", "Client transmitted bytes.", c_tx)
    return "\n".join(out) + ("\n" if out else "")


_SYSLOG: logging.handlers.SysLogHandler | None = None


def apply_syslog(target: SyslogTarget) -> None:
    """Forward the controller's log to ``target`` (empty host removes it)."""
    global _SYSLOG
    root = logging.getLogger("apctl")
    if _SYSLOG is not None:
        root.removeHandler(_SYSLOG)
        _SYSLOG.close()
        _SYSLOG = None
    if not target.host:
        return
    socktype = socket.SOCK_DGRAM if target.proto == "udp" else socket.SOCK_STREAM
    handler = logging.handlers.SysLogHandler(address=(target.host, target.port), socktype=socktype)
    handler.setFormatter(logging.Formatter("apcontroller: %(message)s"))
    handler.setLevel(logging.INFO)
    root.addHandler(handler)
    _SYSLOG = handler
