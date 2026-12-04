"""Controller history: AP and client time series, client sessions, events.

One SQLite database (``state_dir/history.db``, stdlib ``sqlite3``) holds what
the controller learns over time from the AP snapshots it already collects:

- ``ap_samples``     per-AP samples at several resolutions (raw, 5 min, 1 h):
                     clients per band, load, uptime, uplink bytes, channel
                     busy % and noise per band;
- ``client_samples`` per-client signal and byte counters;
- ``clients``        one row per MAC ever seen: first/last seen, last AP,
                     address, name and accumulated bytes;
- ``sessions``       association per client with the AP it was on, opened
                     when a client is first listed and closed when no AP
                     lists it any more (after a grace period);
- ``roams``          one row each time a client's best AP changes;
- ``events``         the controller event log (AP up/down/reboot, deploys,
                     client connect/roam/disconnect, ...);
- ``ap_state``       last reachability per AP, so transitions survive a
                     controller restart.

The database is untrusted-input adjacent: every value is converted to a
bounded int/float or a capped text before it is stored. Samples are capped at
one per AP per ``sample_secs`` and old rows are rolled up and pruned by
``maintenance`` (retention in ``models.HistorySettings``).
"""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any

from apctl.models import HistorySettings

SCHEMA_VERSION = 1
# Resolutions kept in ap_samples, in seconds.
RES_RAW = 60
RES_5M = 300
RES_1H = 3600
MAX_EVENTS_LIMIT = 2000
MAX_TEXT = 128
MAX_DATA = 4096

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS ap_samples (
    host TEXT NOT NULL,
    res INTEGER NOT NULL,
    ts INTEGER NOT NULL,
    clients2g INTEGER NOT NULL DEFAULT 0,
    clients5g INTEGER NOT NULL DEFAULT 0,
    clients6g INTEGER NOT NULL DEFAULT 0,
    load1 REAL,
    uptime INTEGER,
    rx_bytes INTEGER,
    tx_bytes INTEGER,
    busy2g INTEGER, busy5g INTEGER, busy6g INTEGER,
    noise2g INTEGER, noise5g INTEGER, noise6g INTEGER,
    PRIMARY KEY (host, res, ts)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS client_samples (
    mac TEXT NOT NULL,
    host TEXT NOT NULL,
    ts INTEGER NOT NULL,
    band TEXT NOT NULL DEFAULT '',
    ssid TEXT NOT NULL DEFAULT '',
    signal INTEGER NOT NULL DEFAULT 0,
    rx INTEGER NOT NULL DEFAULT 0,
    tx INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS client_samples_mac ON client_samples (mac, ts);
CREATE INDEX IF NOT EXISTS client_samples_ts ON client_samples (ts);

CREATE TABLE IF NOT EXISTS clients (
    mac TEXT PRIMARY KEY,
    first_seen INTEGER NOT NULL,
    last_seen INTEGER NOT NULL,
    host TEXT NOT NULL DEFAULT '',
    band TEXT NOT NULL DEFAULT '',
    ssid TEXT NOT NULL DEFAULT '',
    ip TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL DEFAULT '',
    vendor TEXT NOT NULL DEFAULT '',
    rx INTEGER NOT NULL DEFAULT 0,
    tx INTEGER NOT NULL DEFAULT 0,
    bytes INTEGER NOT NULL DEFAULT 0,
    sessions INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY,
    mac TEXT NOT NULL,
    host TEXT NOT NULL,
    band TEXT NOT NULL DEFAULT '',
    ssid TEXT NOT NULL DEFAULT '',
    ip TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL DEFAULT '',
    start_ts INTEGER NOT NULL,
    end_ts INTEGER
);
CREATE INDEX IF NOT EXISTS sessions_mac ON sessions (mac, start_ts);
CREATE INDEX IF NOT EXISTS sessions_open ON sessions (end_ts);

CREATE TABLE IF NOT EXISTS roams (
    ts INTEGER NOT NULL,
    mac TEXT NOT NULL,
    from_host TEXT NOT NULL,
    to_host TEXT NOT NULL,
    from_band TEXT NOT NULL DEFAULT '',
    to_band TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS roams_mac ON roams (mac, ts);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    ts INTEGER NOT NULL,
    kind TEXT NOT NULL,
    severity TEXT NOT NULL DEFAULT 'info',
    host TEXT NOT NULL DEFAULT '',
    mac TEXT NOT NULL DEFAULT '',
    message TEXT NOT NULL DEFAULT '',
    data TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS events_ts ON events (ts);
CREATE INDEX IF NOT EXISTS events_kind ON events (kind, ts);

CREATE TABLE IF NOT EXISTS ap_state (
    host TEXT PRIMARY KEY,
    up INTEGER NOT NULL,
    since INTEGER NOT NULL
);
"""


def _i(v: Any, default: int = 0) -> int:
    """Bounded int from untrusted agent data (bool is not a counter)."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return default
    try:
        n = int(v)
    except (ValueError, OverflowError):
        return default
    return max(-2**62, min(n, 2**62))


def _f(v: Any) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    f = float(v)
    return f if f == f and abs(f) < 1e18 else None


def _t(v: Any, limit: int = MAX_TEXT) -> str:
    s = "".join(c for c in str(v) if c.isprintable())[:limit] if v is not None else ""
    return s


MAC_LEN = 17


def _mac(v: Any) -> str:
    s = str(v).lower() if isinstance(v, str) else ""
    return s if len(s) == MAC_LEN and all(c in "0123456789abcdef:" for c in s) else ""


class History:
    """The history database. Thread-safe; every call is bounded and validated."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.RLock()
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        with self._lock, self._db:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA synchronous=NORMAL")
            self._db.executescript(_SCHEMA)
            self._db.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('schema', ?)",
                (str(SCHEMA_VERSION),),
            )
        self._last_client_sample: dict[str, int] = {}
        try:
            path.chmod(0o600)
        except OSError:
            pass

    def close(self) -> None:
        with self._lock:
            self._db.close()

    # -- AP samples -----------------------------------------------------------

    def add_ap_sample(self, ts: int, host: str, sample: dict[str, Any], sample_secs: int = RES_RAW) -> None:
        """One AP sample, at most one per ``sample_secs`` bucket."""
        res = max(5, int(sample_secs))
        ts = int(ts) // res * res
        row = (
            _t(host),
            res,
            ts,
            _i(sample.get("clients2g")),
            _i(sample.get("clients5g")),
            _i(sample.get("clients6g")),
            _f(sample.get("load1")),
            _i(sample.get("uptime")),
            _i(sample.get("rx_bytes")),
            _i(sample.get("tx_bytes")),
            _i(sample.get("busy2g"), -1), _i(sample.get("busy5g"), -1), _i(sample.get("busy6g"), -1),
            _i(sample.get("noise2g"), 0), _i(sample.get("noise5g"), 0), _i(sample.get("noise6g"), 0),
        )
        with self._lock, self._db:
            self._db.execute(
                "INSERT OR IGNORE INTO ap_samples (host, res, ts, clients2g, clients5g, clients6g, "
                "load1, uptime, rx_bytes, tx_bytes, busy2g, busy5g, busy6g, noise2g, noise5g, noise6g) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                row,
            )

    def ap_history(self, host: str, since: int, until: int, res: int = RES_RAW) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM ap_samples WHERE host=? AND res=? AND ts>=? AND ts<=? ORDER BY ts",
                (_t(host), int(res), int(since), int(until)),
            ).fetchall()
        return [dict(r) for r in rows]

    # -- clients ------------------------------------------------------------

    def add_client_sample(self, ts: int, host: str, c: dict[str, Any], sample_secs: int = RES_RAW) -> None:
        mac = _mac(c.get("mac"))
        if not mac:
            return
        ts = int(ts)
        # At most one sample per MAC per bucket, kept in memory: a snapshot
        # repeats the same clients every interval.
        bucket = ts // max(5, sample_secs)
        if self._last_client_sample.get(mac) == bucket:
            return
        self._last_client_sample[mac] = bucket
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO client_samples (mac, host, ts, band, ssid, signal, rx, tx) VALUES (?,?,?,?,?,?,?,?)",
                (
                    mac, _t(host), ts, _t(c.get("band"), 8), _t(c.get("ssid"), 32),
                    _i(c.get("signal")), _i(c.get("rx")), _i(c.get("tx")),
                ),
            )

    def upsert_client(self, ts: int, host: str, c: dict[str, Any]) -> None:
        """Record a sighting; returns nothing. ``bytes`` accumulates rx+tx growth
        on the same AP (a roam resets the counters, so no delta is added)."""
        mac = _mac(c.get("mac"))
        if not mac:
            return
        ts = int(ts)
        rx, tx = _i(c.get("rx")), _i(c.get("tx"))
        with self._lock, self._db:
            cur = self._db.execute("SELECT * FROM clients WHERE mac=?", (mac,)).fetchone()
            if cur is None:
                self._db.execute(
                    "INSERT INTO clients (mac, first_seen, last_seen, host, band, ssid, ip, name, vendor, rx, tx, bytes, sessions) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,0)",
                    (
                        mac, ts, ts, _t(host), _t(c.get("band"), 8), _t(c.get("ssid"), 32),
                        _t(c.get("ipaddr"), 64), _t(c.get("name"), 63), _t(c.get("vendor"), 64),
                        rx, tx, max(0, rx) + max(0, tx),
                    ),
                )
                return
            grown = (max(0, rx - cur["rx"]) + max(0, tx - cur["tx"])) if cur["host"] == host else 0
            self._db.execute(
                "UPDATE clients SET last_seen=?, host=?, band=?, ssid=?, "
                "ip=CASE WHEN ?<>'' THEN ? ELSE ip END, name=CASE WHEN ?<>'' THEN ? ELSE name END, "
                "vendor=CASE WHEN ?<>'' THEN ? ELSE vendor END, rx=?, tx=?, bytes=bytes+? WHERE mac=?",
                (
                    ts, _t(host), _t(c.get("band"), 8), _t(c.get("ssid"), 32),
                    _t(c.get("ipaddr"), 64), _t(c.get("ipaddr"), 64),
                    _t(c.get("name"), 63), _t(c.get("name"), 63),
                    _t(c.get("vendor"), 64), _t(c.get("vendor"), 64),
                    rx, tx, grown, mac,
                ),
            )

    def client(self, mac: str) -> dict[str, Any] | None:
        m = _mac(mac)
        if not m:
            return None
        with self._lock:
            row = self._db.execute("SELECT * FROM clients WHERE mac=?", (m,)).fetchone()
        return dict(row) if row else None

    def clients(self, state: str = "known", q: str = "", limit: int = 500) -> list[dict[str, Any]]:
        """Known clients, newest activity first. ``state='connected'`` keeps
        only those with an open session."""
        limit = max(1, min(int(limit), MAX_EVENTS_LIMIT))
        sql = "SELECT c.*, s.host AS session_host, s.start_ts AS session_start FROM clients c "
        if state == "connected":
            sql += "JOIN sessions s ON s.mac=c.mac AND s.end_ts IS NULL "
        else:
            sql += "LEFT JOIN sessions s ON s.mac=c.mac AND s.end_ts IS NULL "
        params: list[Any] = []
        q = q.strip()[:64]
        if q:
            like = f"%{q}%"
            sql += "WHERE c.mac LIKE ? OR c.name LIKE ? OR c.ip LIKE ? OR c.vendor LIKE ? OR c.ssid LIKE ? "
            params += [like] * 5
        sql += "ORDER BY c.last_seen DESC LIMIT ?"
        params.append(limit)
        with self._lock:
            rows = self._db.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def client_history(self, mac: str, since: int, until: int) -> list[dict[str, Any]]:
        m = _mac(mac)
        if not m:
            return []
        with self._lock:
            rows = self._db.execute(
                "SELECT ts, host, band, ssid, signal, rx, tx FROM client_samples "
                "WHERE mac=? AND ts>=? AND ts<=? ORDER BY ts",
                (m, int(since), int(until)),
            ).fetchall()
        return [dict(r) for r in rows]

    # -- sessions and roams ---------------------------------------------------

    def open_sessions(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM sessions WHERE end_ts IS NULL").fetchall()
        return {r["mac"]: dict(r) for r in rows}

    def open_session(self, ts: int, mac: str, host: str, c: dict[str, Any]) -> int:
        m = _mac(mac)
        with self._lock, self._db:
            cur = self._db.execute(
                "INSERT INTO sessions (mac, host, band, ssid, ip, name, start_ts) VALUES (?,?,?,?,?,?,?)",
                (
                    m, _t(host), _t(c.get("band"), 8), _t(c.get("ssid"), 32),
                    _t(c.get("ipaddr"), 64), _t(c.get("name"), 63), int(ts),
                ),
            )
            self._db.execute("UPDATE clients SET sessions=sessions+1 WHERE mac=?", (m,))
            return int(cur.lastrowid or 0)

    def close_session(self, ts: int, session_id: int) -> None:
        with self._lock, self._db:
            self._db.execute(
                "UPDATE sessions SET end_ts=? WHERE id=? AND end_ts IS NULL", (int(ts), int(session_id))
            )

    def close_stale_sessions(self, ts: int, present: set[str]) -> int:
        """Close every open session whose client is not in ``present``."""
        n = 0
        for mac, s in self.open_sessions().items():
            if mac not in present:
                self.close_session(ts, s["id"])
                n += 1
        return n

    def record_roam(self, ts: int, mac: str, frm: dict[str, Any], to: dict[str, Any]) -> None:
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO roams (ts, mac, from_host, to_host, from_band, to_band) VALUES (?,?,?,?,?,?)",
                (
                    int(ts), _mac(mac), _t(frm.get("host")), _t(to.get("host")),
                    _t(frm.get("band"), 8), _t(to.get("band"), 8),
                ),
            )

    def roams(self, mac: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), MAX_EVENTS_LIMIT))
        with self._lock:
            if mac and _mac(mac):
                rows = self._db.execute(
                    "SELECT * FROM roams WHERE mac=? ORDER BY ts DESC LIMIT ?", (_mac(mac), limit)
                ).fetchall()
            else:
                rows = self._db.execute("SELECT * FROM roams ORDER BY ts DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    def sessions(self, mac: str, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM sessions WHERE mac=? ORDER BY start_ts DESC LIMIT ?",
                (_mac(mac), max(1, min(int(limit), MAX_EVENTS_LIMIT))),
            ).fetchall()
        return [dict(r) for r in rows]

    # -- events -------------------------------------------------------------

    def add_event(
        self,
        ts: int,
        kind: str,
        *,
        severity: str = "info",
        host: str = "",
        mac: str = "",
        message: str = "",
        data: dict[str, Any] | None = None,
    ) -> int:
        blob = ""
        if data:
            try:
                blob = json.dumps(data, separators=(",", ":"))[:MAX_DATA]
            except (TypeError, ValueError):
                blob = ""
        with self._lock, self._db:
            cur = self._db.execute(
                "INSERT INTO events (ts, kind, severity, host, mac, message, data) VALUES (?,?,?,?,?,?,?)",
                (int(ts), _t(kind, 32), _t(severity, 8), _t(host), _t(mac), _t(message, 512), blob),
            )
            return int(cur.lastrowid or 0)

    def events(
        self,
        *,
        since: int = 0,
        kind: str | None = None,
        host: str | None = None,
        mac: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM events WHERE ts>=?"
        params: list[Any] = [int(since)]
        if kind:
            sql += " AND kind=?"
            params.append(_t(kind, 32))
        if host:
            sql += " AND host=?"
            params.append(_t(host))
        if mac:
            sql += " AND mac=?"
            params.append(_mac(mac))
        sql += " ORDER BY ts DESC, id DESC LIMIT ?"
        params.append(max(1, min(int(limit), MAX_EVENTS_LIMIT)))
        with self._lock:
            rows = self._db.execute(sql, params).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["data"] = json.loads(d["data"]) if d.get("data") else None
            out.append(d)
        return out

    # -- AP reachability ------------------------------------------------------

    def set_ap_state(self, host: str, up: bool, ts: int) -> str | None:
        """Record reachability; returns 'up'/'down' on a transition, else None."""
        h = _t(host)
        with self._lock, self._db:
            cur = self._db.execute("SELECT up FROM ap_state WHERE host=?", (h,)).fetchone()
            if cur is None:
                self._db.execute(
                    "INSERT INTO ap_state (host, up, since) VALUES (?,?,?)", (h, int(up), int(ts))
                )
                return None
            was = bool(cur["up"])
            if was == up:
                return None
            self._db.execute("UPDATE ap_state SET up=?, since=? WHERE host=?", (int(up), int(ts), h))
            return "up" if up else "down"

    def ap_state(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM ap_state").fetchall()
        return {r["host"]: dict(r) for r in rows}

    # -- retention ------------------------------------------------------------

    def rollup_and_prune(self, settings: HistorySettings, now: int) -> None:
        """Average raw samples into 5-minute and hourly rows, then prune.

        Counters (rx/tx bytes) are averaged like the gauges: the rolled-up
        rows are for trends and charts, not for billing.
        """
        now = int(now)
        raw_cut = now - settings.raw_hours * 3600
        m5_cut = now - settings.rollup5m_days * 86400
        h1_cut = now - settings.rollup1h_days * 86400
        with self._lock, self._db:
            for src, dst in ((RES_RAW, RES_5M), (RES_5M, RES_1H)):
                self._db.execute(
                    "INSERT OR IGNORE INTO ap_samples (host, res, ts, clients2g, clients5g, clients6g, "
                    "load1, uptime, rx_bytes, tx_bytes, busy2g, busy5g, busy6g, noise2g, noise5g, noise6g) "
                    "SELECT host, ?, (ts / ?) * ?, "
                    "CAST(AVG(clients2g) AS INTEGER), CAST(AVG(clients5g) AS INTEGER), CAST(AVG(clients6g) AS INTEGER), "
                    "AVG(load1), CAST(AVG(uptime) AS INTEGER), CAST(AVG(rx_bytes) AS INTEGER), CAST(AVG(tx_bytes) AS INTEGER), "
                    "CAST(AVG(busy2g) AS INTEGER), CAST(AVG(busy5g) AS INTEGER), CAST(AVG(busy6g) AS INTEGER), "
                    "CAST(AVG(noise2g) AS INTEGER), CAST(AVG(noise5g) AS INTEGER), CAST(AVG(noise6g) AS INTEGER) "
                    "FROM ap_samples WHERE res=? GROUP BY host, ts / ?",
                    (dst, dst, dst, src, dst),
                )
            self._db.execute("DELETE FROM ap_samples WHERE res=? AND ts<?", (RES_RAW, raw_cut))
            self._db.execute("DELETE FROM ap_samples WHERE res=? AND ts<?", (RES_5M, m5_cut))
            self._db.execute("DELETE FROM ap_samples WHERE res=? AND ts<?", (RES_1H, h1_cut))
            self._db.execute("DELETE FROM client_samples WHERE ts<?", (raw_cut,))
            self._db.execute("DELETE FROM roams WHERE ts<?", (h1_cut,))
            self._db.execute("DELETE FROM sessions WHERE end_ts IS NOT NULL AND end_ts<?", (h1_cut,))
            self._db.execute("DELETE FROM events WHERE ts<?", (h1_cut,))
