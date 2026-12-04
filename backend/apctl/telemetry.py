"""Turn AP snapshots and poll outcomes into history, sessions and events.

``Telemetry`` is the single sink the polling and streaming paths report to
(``poll_service.store_output`` / ``_record_poll`` call it when one is passed
in). It never raises into the poll path: history is a side record, so a
failure here is logged and the poll result stands.

What it derives, beyond storing the samples:

- AP reachability transitions (``ap_up``/``ap_down``) from the persisted
  per-AP state, so a controller restart does not lose them;
- AP reboots: uptime went down since the previous snapshot (in memory, so a
  reboot while the controller was down is not seen);
- client sessions: a session opens when a client is first listed and closes
  when no AP lists it for ``client_grace_secs`` (hostapd keeps a roamed
  client on the old AP for minutes); a change of best AP is a roam;
- ``new_client`` the first time a MAC is ever seen;
- ``ntp_failed`` when an AP's last NTP apply (recorded by poll_service)
  reports an error, once per apply.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from apctl import poll_service
from apctl.history import History
from apctl.models import HistorySettings, Host

log = logging.getLogger("apctl.telemetry")

BANDS = ("2g", "5g", "6g")


def _load1(load: Any) -> float | None:
    try:
        return float(str(load).split()[0])
    except (ValueError, IndexError):
        return None


def _is_mac(mac: str) -> bool:
    return len(mac) == 17 and all(ch in "0123456789abcdef:" for ch in mac)


def _best(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """One entry per MAC in an AP's client lists, newest activity wins."""
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        mac = str(r.get("mac", "")).lower()
        if not _is_mac(mac):
            continue
        ls = int(r.get("last_seen") or 0)
        cur = out.get(mac)
        if cur is None or ls >= int(cur.get("last_seen") or 0):
            out[mac] = r
    return out


class Telemetry:
    def __init__(self, history: History, settings: HistorySettings | None = None) -> None:
        self.history = history
        self.settings = settings or HistorySettings()
        # Called with every recorded event (alerts subscribe here). A listener
        # must not raise: one is logged and the others still run.
        self.listeners: list[Any] = []
        # Operator aliases (mac -> alias), kept in step with the config.
        self.aliases: dict[str, str] = {}
        self._rows: dict[str, dict[str, dict[str, Any]]] = {}
        self._seen_at: dict[str, int] = {}
        self._down_at: dict[str, int] = {}
        self._uptime: dict[str, int] = {}
        self._last_listed: dict[str, int] = {}
        self._last_ntp: dict[str, str] = {}

    # -- entry points -------------------------------------------------------

    def on_snapshot(self, host: Host, status: dict[str, Any], ts: float | None = None) -> None:
        """A parsed AP status document (collector format 4 or legacy agent)."""
        now = int(ts if ts is not None else time.time())
        try:
            self._snapshot(host, status, now)
        except Exception:  # history must never break polling
            log.exception("history: snapshot for %s failed", host.id)

    def on_poll_result(self, host: Host, ok: bool, error: str, ts: float | None = None) -> None:
        now = int(ts if ts is not None else time.time())
        try:
            self._reachability(host, ok, error, now)
            self._ntp(host, now)
        except Exception:
            log.exception("history: poll result for %s failed", host.id)

    def event(self, kind: str, message: str = "", *, host: str = "", mac: str = "", severity: str = "info",
              data: dict[str, Any] | None = None, ts: float | None = None) -> None:
        """Record a controller event (deploy, flash, config save, ...)."""
        at = int(ts if ts is not None else time.time())
        try:
            eid = self.history.add_event(
                at, kind, severity=severity, host=host, mac=mac, message=message, data=data,
            )
        except Exception:
            log.exception("history: event %s failed", kind)
            return
        record = {
            "id": eid, "ts": at, "kind": kind, "severity": severity,
            "host": host, "mac": mac, "message": message, "data": data,
        }
        log.info("event %s%s: %s", kind, f" ({host})" if host else "", message)
        for fn in self.listeners:
            try:
                fn(record)
            except Exception:
                log.exception("history: event listener failed for %s", kind)

    def maintenance(self, now: float | None = None) -> None:
        try:
            self.history.rollup_and_prune(self.settings, int(now if now is not None else time.time()))
        except Exception:
            log.exception("history: rollup/prune failed")

    # -- internals ------------------------------------------------------------

    def _reachability(self, host: Host, ok: bool, error: str, now: int) -> None:
        # A failed poll marks the AP down even with no state transition (its
        # first observation), so its clients age out after the grace period.
        if ok:
            self._down_at.pop(host.id, None)
        else:
            self._down_at[host.id] = now
        transition = self.history.set_ap_state(host.id, ok, now)
        if transition == "down":
            self.event(
                "ap_down", f"{host.name or host.id} is unreachable{f': {error}' if error else ''}",
                host=host.id, severity="warning", ts=now,
            )
        elif transition == "up":
            self.event("ap_up", f"{host.name or host.id} is reachable again", host=host.id, ts=now)

    def _ntp(self, host: Host, now: int) -> None:
        state = poll_service._read_json(poll_service.ntp_state_path(self.history.path.parent, host))
        if not state:
            return
        result = str(state.get("result", ""))
        key = f"{state.get('ts')}:{result}"
        if self._last_ntp.get(host.id) == key:
            return
        self._last_ntp[host.id] = key
        if result not in ("changed", "unchanged"):
            self.event(
                "ntp_failed",
                f"{host.name or host.id}: NTP setup failed ({str(state.get('detail', result))[:120]})",
                host=host.id, severity="warning", ts=now,
            )

    def _snapshot(self, host: Host, status: dict[str, Any], now: int) -> None:
        # AP gauges.
        uptime = int(status.get("uptime") or 0)
        if uptime and host.id in self._uptime and uptime < self._uptime[host.id]:
            self.event(
                "ap_reboot", f"{host.name or host.id} rebooted", host=host.id, ts=now,
                data={"uptime": uptime, "was": self._uptime[host.id]},
            )
        if uptime:
            self._uptime[host.id] = uptime
        netdev = status.get("netdev") if isinstance(status.get("netdev"), dict) else {}
        uplink = netdev.get("uplink") if isinstance(netdev.get("uplink"), dict) else {}
        radios = status.get("radios") if isinstance(status.get("radios"), dict) else {}
        sample: dict[str, Any] = {
            "load1": _load1(status.get("load")),
            "uptime": uptime,
            "rx_bytes": uplink.get("rx"),
            "tx_bytes": uplink.get("tx"),
        }
        rows: list[dict[str, Any]] = []
        for band in BANDS:
            clients = status.get(f"clientslist{band}")
            clients = clients if isinstance(clients, list) else []
            sample[f"clients{band}"] = len(clients)
            radio = radios.get(band) if isinstance(radios.get(band), dict) else None
            if radio:
                sample[f"busy{band}"] = radio.get("busy")
                sample[f"noise{band}"] = radio.get("noise")
            for c in clients:
                if isinstance(c, dict):
                    rows.append({**c, "band": band})
        self.history.add_ap_sample(now, host.id, sample, self.settings.sample_secs)

        # Clients of this AP.
        best = _best(rows)
        for mac, c in best.items():
            alias = self.aliases.get(mac)
            if alias:
                c = {**c, "name": alias}
            self.history.add_client_sample(now, host.id, c, self.settings.sample_secs)
            is_new = self.history.client(mac) is None
            self.history.upsert_client(now, host.id, c)
            if is_new:
                self.event(
                    "new_client", f"New client {c.get('name') or mac} on {host.name or host.id}",
                    mac=mac, ts=now, data={"ip": c.get("ipaddr", ""), "ssid": c.get("ssid", "")},
                )
        self._rows[host.id] = best
        self._seen_at[host.id] = now
        self._track(now)

    def _track(self, now: int) -> None:
        """Diff the global client view against the open sessions."""
        grace = self.settings.client_grace_secs
        listed: dict[str, dict[str, Any]] = {}
        for hid, rows in self._rows.items():
            # A down AP keeps its last clients for the grace period only.
            down = self._down_at.get(hid)
            if down is not None and now - down > grace:
                continue
            for mac, c in rows.items():
                cur = listed.get(mac)
                if cur is None or int(c.get("last_seen") or 0) >= int(cur.get("last_seen") or 0):
                    listed[mac] = {**c, "host": hid}
        open_sessions = self.history.open_sessions()
        for mac, s in open_sessions.items():
            if mac in listed:
                continue
            if now - self._last_listed.get(mac, s["start_ts"]) > grace:
                self.history.close_session(now, s["id"])
        for mac, c in listed.items():
            self._last_listed[mac] = now
            s = open_sessions.get(mac)
            if s is None:
                self.history.open_session(now, mac, c["host"], c)
                continue
            if s["host"] != c["host"]:
                self.history.record_roam(now, mac, s, c)
                self.history.close_session(now, s["id"])
                self.history.open_session(now, mac, c["host"], c)
                self.event(
                    "client_roam", f"{c.get('name') or mac} roamed {s['host']} -> {c['host']}",
                    mac=mac, ts=now, data={"from": s["host"], "to": c["host"]},
                )
