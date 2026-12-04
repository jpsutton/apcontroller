import json
import time
from pathlib import Path

from fastapi.testclient import TestClient

from apctl.history import History
from apctl.main import create_app
from apctl.models import HistorySettings, Host
from apctl.settings import Settings
from apctl.telemetry import Telemetry

MAC_A = "aa:bb:cc:00:00:01"
MAC_B = "aa:bb:cc:00:00:02"


def _status(*clients: dict, band: str = "5g", uptime: int = 100, load: str = "0.5 0.4 0.3") -> dict:
    return {
        f"clientslist{band}": list(clients),
        "load": load,
        "uptime": uptime,
        "netdev": {"uplink": {"rx": 1000, "tx": 2000}},
        "radios": {band: {"channel": 36, "busy": 20, "noise": -90}},
    }


def _client(mac: str, last_seen: int, **kw) -> dict:
    return {"mac": mac, "ssid": "net", "signal": -55, "rx": 10, "tx": 20, "last_seen": last_seen, **kw}


def _telemetry(tmp_path: Path, **settings) -> Telemetry:
    return Telemetry(History(tmp_path / "history.db"), HistorySettings(**settings))


def test_samples_are_capped_per_bucket(tmp_path: Path) -> None:
    t = _telemetry(tmp_path)
    h = Host(id="ap1", ipaddr="10.0.0.1")
    t.on_snapshot(h, _status(), ts=1000)
    t.on_snapshot(h, _status(), ts=1010)  # same 60 s bucket
    t.on_snapshot(h, _status(), ts=1061)
    [raw] = [s for s in t.history.ap_history("ap1", 0, 10_000, 60)[1:]]
    assert raw["ts"] == 1020
    assert len(t.history.ap_history("ap1", 0, 10_000, 60)) == 2


def test_ap_sample_fields(tmp_path: Path) -> None:
    t = _telemetry(tmp_path)
    h = Host(id="ap1", ipaddr="10.0.0.1")
    t.on_snapshot(h, _status(_client(MAC_A, 990), _client(MAC_B, 995)), ts=1000)
    [s] = t.history.ap_history("ap1", 0, 2000, 60)
    assert s["clients5g"] == 2 and s["clients2g"] == 0
    assert s["load1"] == 0.5 and s["uptime"] == 100
    assert s["rx_bytes"] == 1000 and s["tx_bytes"] == 2000
    assert s["busy5g"] == 20 and s["noise5g"] == -90
    assert s["busy2g"] == -1  # no 2g radio reported


def test_reachability_events(tmp_path: Path) -> None:
    t = _telemetry(tmp_path)
    h = Host(id="ap1", ipaddr="10.0.0.1", name="Hall")
    t.on_poll_result(h, True, "", ts=90)  # first observation is a silent baseline
    t.on_poll_result(h, False, "timeout", ts=100)
    t.on_poll_result(h, False, "timeout", ts=110)  # no duplicate event
    t.on_poll_result(h, True, "", ts=120)
    kinds = [(e["kind"], e["host"]) for e in t.history.events()]
    assert kinds == [("ap_up", "ap1"), ("ap_down", "ap1")]
    assert "timeout" in t.history.events()[1]["message"]
    # State persists across a new Telemetry instance (controller restart).
    t2 = Telemetry(History(t.history.path), HistorySettings())
    t2.on_poll_result(h, False, "gone", ts=200)
    assert t2.history.events()[0]["kind"] == "ap_down"


def test_reboot_event(tmp_path: Path) -> None:
    t = _telemetry(tmp_path)
    h = Host(id="ap1", ipaddr="10.0.0.1")
    t.on_snapshot(h, _status(uptime=500), ts=1000)
    t.on_snapshot(h, _status(uptime=900), ts=1060)
    t.on_snapshot(h, _status(uptime=50), ts=1120)
    [e] = [e for e in t.history.events() if e["kind"] == "ap_reboot"]
    assert e["data"] == {"uptime": 50, "was": 900}


def test_client_sessions_and_roam(tmp_path: Path) -> None:
    t = _telemetry(tmp_path)
    a, b = Host(id="ap1", ipaddr="10.0.0.1"), Host(id="ap2", ipaddr="10.0.0.2")
    t.on_snapshot(a, _status(_client(MAC_A, 1000, name="laptop")), ts=1000)
    [s] = t.history.open_sessions().values()
    assert s["host"] == "ap1" and s["name"] == "laptop"
    t.on_snapshot(a, _status(_client(MAC_A, 1030)), ts=1030)
    assert len(t.history.open_sessions()) == 1  # same session
    # Roams to ap2: old session closed, new one opened, roar recorded.
    t.on_snapshot(b, _status(_client(MAC_A, 1060)), ts=1060)
    t.on_snapshot(a, _status(), ts=1060)
    [s] = t.history.open_sessions().values()
    assert s["host"] == "ap2"
    [r] = t.history.roams(MAC_A)
    assert (r["from_host"], r["to_host"]) == ("ap1", "ap2")
    assert {e["kind"] for e in t.history.events() if e["mac"] == MAC_A} == {"new_client", "client_roam"}
    c = t.history.client(MAC_A)
    assert c["sessions"] == 2 and c["name"] == "laptop"


def test_disconnect_after_grace(tmp_path: Path) -> None:
    t = _telemetry(tmp_path, client_grace_secs=90)
    a = Host(id="ap1", ipaddr="10.0.0.1")
    t.on_snapshot(a, _status(_client(MAC_A, 1000)), ts=1000)
    t.on_snapshot(a, _status(), ts=1050)  # within grace
    assert len(t.history.open_sessions()) == 1
    t.on_snapshot(a, _status(), ts=1120)  # past grace
    assert t.history.open_sessions() == {}


def test_down_ap_keeps_clients_for_grace(tmp_path: Path) -> None:
    t = _telemetry(tmp_path, client_grace_secs=90)
    a, b = Host(id="ap1", ipaddr="10.0.0.1"), Host(id="ap2", ipaddr="10.0.0.2")
    t.on_snapshot(a, _status(_client(MAC_A, 1000)), ts=1000)
    t.on_poll_result(a, False, "down", ts=1010)
    # Another AP's snapshot drives the diff while ap1 is down: its clients
    # stay listed for the grace period, then the session closes.
    t.on_snapshot(b, _status(), ts=1060)
    assert len(t.history.open_sessions()) == 1
    # Grace counts from the last time the client was listed (1060).
    t.on_snapshot(b, _status(), ts=1120)
    assert len(t.history.open_sessions()) == 1
    t.on_snapshot(b, _status(), ts=1180)
    assert t.history.open_sessions() == {}


def test_rollup_and_prune(tmp_path: Path) -> None:
    h = History(tmp_path / "history.db")
    now = 10_000_000
    base = (now - 7200) // 3600 * 3600  # hour-aligned, older than 1 h
    for i in range(5):
        h.add_ap_sample(base + i * 60, "ap1", {"clients5g": i, "load1": 1.0}, sample_secs=60)
    h.add_event(now - 600, "deploy_ok", message="recent")
    h.add_event(now - 400 * 86400, "deploy_ok", message="ancient")
    s = HistorySettings(raw_hours=1, rollup5m_days=30, rollup1h_days=365)
    h.rollup_and_prune(s, now)
    assert h.ap_history("ap1", 0, now, 60) == []  # raw pruned
    [row5] = h.ap_history("ap1", 0, now, 300)
    assert row5["clients5g"] == 2  # average of 0..4
    h.rollup_and_prune(s, now)
    [row1h] = h.ap_history("ap1", 0, now, 3600)
    assert row1h["clients5g"] == 2
    assert [e["message"] for e in h.events()] == ["recent"]


def test_hostile_client_data_is_bounded(tmp_path: Path) -> None:
    t = _telemetry(tmp_path)
    a = Host(id="ap1", ipaddr="10.0.0.1")
    bad = {"mac": "not-a-mac", "signal": "x", "rx": 2**70, "tx": -5, "ssid": "a" * 500}
    t.on_snapshot(a, _status(bad, _client(MAC_A, 1, signal=float("nan"))), ts=1000)
    assert [c["mac"] for c in t.history.clients()] == [MAC_A]
    [s] = t.history.client_history(MAC_A, 0, 2000)
    assert s["ssid"] == "net" and s["signal"] == 0


# -- API ---------------------------------------------------------------------

def _app(tmp_path: Path):
    cfgp = tmp_path / "config.json"
    cfgp.write_text(json.dumps({"hosts": [{"id": "ap1", "ipaddr": "10.0.0.1", "enabled": False}], "global": {}}))
    s = Settings(config_path=cfgp, bundle_path=tmp_path / "bundle")
    (s.bundle_path / "scripts").mkdir(parents=True)
    return create_app(s)


def test_history_api(tmp_path: Path) -> None:
    app = _app(tmp_path)
    with TestClient(app) as c:
        t = app.state.telemetry
        a = Host(id="ap1", ipaddr="10.0.0.1")
        t.on_snapshot(a, _status(_client(MAC_A, int(time.time()))), ts=time.time())
        now = int(time.time())
        assert c.get("/api/v1/events").json()["events"][0]["kind"] == "new_client"
        r = c.get("/api/v1/hosts/ap1/history?range=1h").json()
        assert r["res"] == 60 and r["samples"][0]["host"] == "ap1"
        assert c.get("/api/v1/hosts/nope/history").status_code == 404
        assert c.get("/api/v1/hosts/ap1/history?range=2h").status_code == 400
        clients = c.get("/api/v1/clients?state=connected").json()["clients"]
        assert [x["mac"] for x in clients] == [MAC_A]
        one = c.get(f"/api/v1/clients/{MAC_A}").json()
        assert len(one["sessions"]) == 1 and one["client"]["last_seen"] >= now
        hist = c.get(f"/api/v1/clients/{MAC_A}/history?range=1h").json()
        assert hist["samples"][0]["host"] == "ap1"
        assert c.get("/api/v1/clients/zz:zz:zz:zz:zz:zz").status_code == 404
        ev = c.get(f"/api/v1/events?kind=new_client&mac={MAC_A}&limit=1").json()["events"]
        assert len(ev) == 1 and ev[0]["data"]["ssid"] == "net"
