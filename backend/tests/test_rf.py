import asyncio
import json
import time
from pathlib import Path

import pytest

from apctl import rf
from apctl.models import Host, RootConfig, Wifi
from apctl.rf_service import RfManager, _in_window
from apctl.ssh_runner import SshConfig

FIX = Path(__file__).parent / "fixtures"


def _doc(name: str) -> dict:
    return json.loads((FIX / f"rfscan-{name}.json").read_text())


def _reports() -> dict:
    return {
        "host1": rf.parse_report(_doc("ap01"), 1000),
        "host2": rf.parse_report(_doc("ap02"), 1000),
    }


def _cfg() -> RootConfig:
    return RootConfig(hosts=[Host(id="host1", ipaddr="10.0.0.1"), Host(id="host2", ipaddr="10.0.0.2")])


def _ie(eid: int, body: bytes) -> str:
    return bytes([eid, len(body)]).hex() + body.hex()


def test_parse_ies() -> None:
    ssid = _ie(0, b"Home")
    assert rf.parse_ies(ssid) == {"ssid": "Home", "width": 20}
    # HT operation: primary 44, secondary below.
    assert rf.parse_ies(ssid + _ie(61, bytes([44, 0x03]) + bytes(20)))["width"] == 40
    # VHT operation: 80 MHz, centre 42.
    assert rf.parse_ies(_ie(192, bytes([1, 42, 0])))["width"] == 80
    # VHT operation, 160 MHz signalled with seg1 = seg0 +/- 8.
    assert rf.parse_ies(_ie(192, bytes([1, 42, 50])))["width"] == 160
    # Garbage and truncation are tolerated.
    assert rf.parse_ies("zz") == {"ssid": "", "width": 20}
    assert rf.parse_ies("00ff41")["ssid"] == ""


def test_parse_report_fixture() -> None:
    rep = rf.parse_report(_doc("ap01"), 1000)
    assert rep is not None and set(rep["radios"]) == {"2g", "5g"}
    r5 = rep["radios"]["5g"]
    assert (r5["radio"], r5["channel"], r5["width"], r5["txpower"], r5["htmode"]) == ("radio1", 36, 80, 20, "HE80")
    chans = [a["channel"] for a in r5["allowed"]]
    # World regulatory domain: 149-165 are passive only, so not usable.
    assert 36 in chans and 52 in chans and 149 not in chans
    assert {a["channel"] for a in r5["allowed"] if a["dfs"]} >= {52, 100, 144}
    assert len(r5["bssids"]) == 4
    assert rep["radios"]["2g"]["seen"]
    assert all(s["signal"] < 0 for s in rep["radios"]["2g"]["seen"])
    assert rf.parse_report({"format": 9}, 0) is None
    assert rf.parse_report("x", 0) is None


def test_candidates() -> None:
    r5 = rf.parse_report(_doc("ap01"), 1000)["radios"]["5g"]
    assert rf.candidates(r5, "5g", 80, allow_dfs=False) == [36, 40, 44, 48]
    assert 52 in rf.candidates(r5, "5g", 80, allow_dfs=True)
    assert rf.candidates(r5, "5g", 20, allow_dfs=False) == [36, 40, 44, 48]
    r2 = rf.parse_report(_doc("ap01"), 1000)["radios"]["2g"]
    assert rf.candidates(r2, "2g", 20, allow_dfs=False, only=[1, 6, 11]) == [1, 6, 11]


def test_build_inputs_from_real_scans() -> None:
    inp = rf.build_inputs(_cfg(), _reports(), {})
    assert set(inp.radios) == {"host1/2g", "host1/5g", "host2/2g", "host2/5g"}
    # The APs hear each other on 2.4 GHz (their BSSIDs are in each other's scans).
    assert inp.heard[("host1/2g", "host2/2g")] == -53
    assert ("host2/2g", "host1/2g") in inp.heard
    assert inp.foreign["host1/2g"]
    from apctl.channel_plan import plan_channels

    plan = plan_channels(inp.plan_radios, inp.weights)
    a = plan.assignment
    assert a["host1/2g"] != a["host2/2g"]
    assert {a["host1/2g"], a["host2/2g"]} <= {1, 6, 11}


def test_policy_and_pins() -> None:
    from apctl.models import BandPolicy, RadioOverride

    cfg = _cfg()
    cfg.rf.bands["5g"] = BandPolicy(width=20)
    cfg.hosts[0].radios["5g"] = RadioOverride(channel=44)
    cfg.hosts[1].radios["2g"] = RadioOverride(enabled=False)
    inp = rf.build_inputs(cfg, _reports(), {})
    v = inp.radios["host1/5g"]
    assert v.plan_width == 20 and v.pinned == 44
    assert not inp.radios["host2/2g"].enabled
    assert "host2/2g" not in {r.key for r in inp.plan_radios}


def test_window() -> None:
    def at(h: int, m: int) -> time.struct_time:
        return time.struct_time((2026, 1, 1, h, m, 0, 0, 1, -1))

    assert _in_window("03:00", "05:00", at(3, 0))
    assert _in_window("03:00", "05:00", at(4, 59))
    assert not _in_window("03:00", "05:00", at(5, 0))
    assert _in_window("23:00", "01:00", at(0, 30))
    assert not _in_window("23:00", "01:00", at(12, 0))
    assert not _in_window("03:00", "03:00", at(3, 0))


@pytest.fixture
def mgr(tmp_path: Path) -> tuple[RfManager, list]:
    events: list = []
    m = RfManager(
        bundle_path=tmp_path / "bundle",
        state_dir=tmp_path,
        ssh_cfg=SshConfig(),
        event=lambda kind, msg="", **kw: events.append((kind, msg, kw)),
    )
    m.statuses = lambda cfg: {}  # type: ignore[method-assign]
    return m, events


def test_scan_plan_apply(mgr) -> None:
    m, events = mgr
    calls: list = []
    docs = {"10.0.0.1": _doc("ap01"), "10.0.0.2": _doc("ap02")}

    async def fake_run(host, script, args, timeout):
        calls.append((host.id, script, args))
        if script == "apctl-rfscan.uc":
            return 0, json.dumps(docs[host.ipaddr]), ""
        return 0, f"radio: radio0 switched to channel {args[1]}\n", ""

    m._run = fake_run  # type: ignore[method-assign]
    cfg = _cfg()
    results = asyncio.run(m.scan(cfg, trigger=False))
    assert [r["ok"] for r in results] == [True, True]
    assert ("host1", "apctl-rfscan.uc", ["info"]) in calls
    assert m.report("host1")["radios"]["5g"]["channel"] == 36
    assert oct(m._report_path("host1").stat().st_mode & 0o777) == "0o600"

    plan = m.make_plan(cfg)
    assert plan["changes"], plan
    keys = {c["key"] for c in plan["changes"]}
    assert keys <= {"host1/2g", "host2/2g"}
    # 5 GHz: both APs stay on the only non-DFS 80 MHz block of this domain,
    # and the plan says so.
    assert any(c["band"] == "5g" for c in plan["conflicts"])

    calls.clear()
    res = asyncio.run(m.apply(cfg))
    assert res and all(r["ok"] for r in res)
    radio_calls = [c for c in calls if c[1] == "apctl-radio"]
    assert len(radio_calls) == len(plan["changes"])
    band, ch, freq, width, cf1, sec, txp, dfs, fb = radio_calls[0][2]
    assert band == "2g" and int(freq) == 2407 + 5 * int(ch) and width == "20" and sec == "0" and dfs == "0"
    assert fb == "-"
    st = m.state()
    assert st["plan"]["applied_at"] > 0
    assert set(st["assigned"]) == keys
    assert [e[0] for e in events] == ["channel_changed"] * len(res)


def test_radar_fallback(mgr) -> None:
    m, events = mgr
    cfg = _cfg()
    for hid, rep in _reports().items():
        m._write(m._report_path(hid), rep)
    m.save_state({"assigned": {"host1/5g": {"channel": 52, "at": 0}}})
    # Live status: the radio is on 36, not the planned DFS channel 52.
    m.statuses = lambda cfg: {"host1": {"radios": {"5g": {"channel": 36, "width": 80}}}}  # type: ignore[method-assign]
    now = time.time()
    m.check_drift(cfg, now=now)
    st = m.state()
    assert st["radar"]["host1/5g"]["52"] > now
    assert st["assigned"]["host1/5g"]["channel"] == 36
    assert events[0][0] == "radar_fallback"
    # The blocked channel is no candidate while the block lasts.
    cfg.rf.allow_dfs = True
    # (at 80 MHz that is the whole 52-64 block).
    cands = m.inputs(cfg).radios["host1/5g"].candidates
    assert 100 in cands and not {52, 56, 60, 64} & set(cands)


def test_neighbour_updates(mgr) -> None:
    m, _ = mgr
    cfg = _cfg()
    cfg.wifis = [Wifi(id="w1", ssid="Home"), Wifi(id="w2", ssid="Steered", steering=True)]
    own = {
        "a2": ["02:00:00:00:00:01", "Home", "aa"],
        "a5": ["02:00:00:00:00:02", "Home", "bb"],
        "b5": ["02:00:00:00:00:03", "Home", "cc"],
    }
    m.statuses = lambda cfg: {  # type: ignore[method-assign]
        "host1": {"bss": {
            "phy0-ap0": {"ssid": "Home", "band": "2g", "own": own["a2"], "list": []},
            "phy1-ap0": {"ssid": "Home", "band": "5g", "own": own["a5"], "list": sorted([own["a2"], own["b5"]])},
            "phy1-ap1": {"ssid": "Steered", "band": "5g", "own": ["02:00:00:00:00:09", "Steered", "dd"], "list": []},
        }},
        "host2": {"bss": {"phy1-ap0": {"ssid": "Home", "band": "5g", "own": own["b5"]}}},
    }
    up = m.neighbor_updates(cfg)
    # host1/phy1-ap0 is already right; steered SSIDs are usteer's.
    assert up == {
        "host1": [("phy0-ap0", sorted([own["a5"], own["b5"]]))],
        "host2": [("phy1-ap0", sorted([own["a2"], own["a5"]]))],
    }
    cfg.rf.neighbor_reports = False
    assert m.neighbor_updates(cfg) == {}

    cfg.rf.neighbor_reports = True
    sent: list = []

    async def fake_ssh(cmd, **kw):
        sent.append((kw["host"], cmd))
        return 0, "", ""

    import apctl.rf_service as S

    orig = S.ssh_exec
    S.ssh_exec = fake_ssh
    try:
        assert asyncio.run(m.sync_neighbors(cfg, now=100)) == 2
        assert "rrm_nr_set" in sent[0][1] and "hostapd.phy0-ap0" in sent[0][1]
        # The same list is not pushed again right away.
        assert asyncio.run(m.sync_neighbors(cfg, now=200)) == 0
    finally:
        S.ssh_exec = orig


def test_tick_runs_window_once_a_day(mgr) -> None:
    m, _ = mgr
    runs: list = []

    async def fake_window(cfg):
        runs.append(1)
        return {}

    m.window_run = fake_window  # type: ignore[method-assign]
    cfg = _cfg()
    cfg.rf.window_start, cfg.rf.window_end = "00:00", "23:59"
    now = time.mktime((2026, 6, 1, 12, 0, 0, 0, 0, -1))
    asyncio.run(m.tick(cfg, now))
    asyncio.run(m.tick(cfg, now + 60))
    assert runs == [1]
    cfg.rf.mode = "off"
    asyncio.run(m.tick(cfg, now + 86400))
    assert runs == [1]


def test_rf_api(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from apctl.main import create_app
    from apctl.settings import Settings

    cfgp = tmp_path / "config.json"
    cfgp.write_text(json.dumps({"hosts": [{"id": "host1", "ipaddr": "10.0.0.1"}]}), encoding="utf-8")
    s = Settings(config_path=cfgp, bundle_path=tmp_path / "bundle", state_dir=tmp_path / "state")
    with TestClient(create_app(s)) as c:
        r = c.get("/api/v1/rf")
        assert r.status_code == 200
        body = r.json()
        assert body["radios"] == [] and body["plan"] is None
        assert c.post("/api/v1/rf/apply").status_code == 400
        p = c.post("/api/v1/rf/plan")
        assert p.status_code == 200 and p.json()["changes"] == []
        cfg = c.get("/api/v1/config").json()
        assert cfg["rf"]["mode"] == "auto" and cfg["rf"]["country"] == "US"


def test_foreign_ht40_side() -> None:
    below = rf.parse_ies(_ie(61, bytes([11, 0x03]) + bytes(20)))
    assert below == {"ssid": "", "width": 40, "sec": -1}
    # HT40- on channel 11 covers 7-11, so it overlaps channel 6 at 20 MHz...
    from apctl.rf_channels import overlap, span_of

    assert overlap(rf.foreign_span("2g", 11, 40, -1), span_of("2g", 6, 20)) > 0
    # ...but HT40+ on 1 does not reach 11.
    assert overlap(rf.foreign_span("2g", 1, 40, 1), span_of("2g", 11, 20)) == 0


def test_unusable_pin_is_not_planned() -> None:
    from apctl.models import RadioOverride

    cfg = _cfg()
    cfg.hosts[0].radios["5g"] = RadioOverride(channel=149)  # passive-only in this domain
    inp = rf.build_inputs(cfg, _reports(), {})
    assert "host1/5g" not in {r.key for r in inp.plan_radios}


def test_apply_skips_stale_plan(mgr) -> None:
    m, events = mgr
    for hid, rep in _reports().items():
        m._write(m._report_path(hid), rep)
    called: list = []

    async def fake_run(*a):
        called.append(a)
        return 0, "", ""

    m._run = fake_run  # type: ignore[method-assign]
    plan = {"changes": [{"key": "host1/5g", "to": 149}], "power": {}}
    res = asyncio.run(m.apply(_cfg(), plan))
    assert res[0]["ok"] is False and "no longer allowed" in res[0]["message"]
    assert called == [] and events == []


def test_group_foreign_merges_virtual_bssids() -> None:
    def f(mac, ssid, sig, ch=44, w=80):
        return {"bssid": mac, "ssid": ssid, "channel": ch, "width": w, "sec": 0, "signal": sig}

    seen = [
        # One radio, four BSSIDs (first octet varied).
        f("74:fe:ce:b6:a4:1d", "C&S", -71), f("7a:fe:ce:b6:a4:1d", "C&S_Guest", -72), f("7e:fe:ce:b6:a4:1d", "", -71),
        # One radio, last nibble varied.
        f("a4:6b:1f:c4:f5:07", "", -75, 64, 160), f("a4:6b:1f:c4:f5:0a", "Shukla", -75, 64, 160),
        # Middle octets varied, last two shared.
        f("18:a5:ff:68:33:19", "TMOBILE", -29, 48), f("18:a5:59:6f:33:19", "", -29, 48),
        # Same vendor block but a different radio (other level): kept apart.
        f("50:0f:f5:1a:a1:8c", "Home", -68, 40), f("50:0f:f5:1a:a1:7c", "Home", -77, 40),
    ]
    g = rf.group_foreign(seen)
    assert [(x["ssid"], x["bssids"]) for x in g] == [
        ("TMOBILE", 2), ("Home", 1), ("C&S, C&S_Guest", 3), ("Shukla", 2), ("Home", 1),
    ]
    assert g[0]["signal"] == -29


def test_bands_are_held_separately(mgr) -> None:
    from apctl.channel_plan import PlanRadio, weight

    m, _ = mgr
    c5 = [36, 40, 44, 48, 149, 153, 157, 161]
    radios = [
        # 2.4 GHz: both on 1 and loud: a clear win to split them.
        PlanRadio("a/2g", "a", "2g", 20, 1, [1, 6, 11]),
        PlanRadio("b/2g", "b", "2g", 20, 1, [1, 6, 11]),
        # 5 GHz: only a marginal gain from moving.
        # (50 -> 42 is 16%: worth more than the move cost, below 20%).
        PlanRadio("a/5g", "a", "5g", 20, 36, c5, external={c: (50.0 if c == 36 else 42.0) for c in c5}),
    ]
    weights = {frozenset(("a/2g", "b/2g")): weight(-50)}
    inp = rf.Inputs(radios={}, plan_radios=radios, weights=weights, heard={}, foreign={})
    m.inputs = lambda cfg: inp  # type: ignore[method-assign]
    plan = m.make_plan(_cfg())
    assert {c["key"] for c in plan["changes"]} == {"a/2g"} or {c["key"] for c in plan["changes"]} == {"b/2g"}
    assert plan["bands"]["2g"]["hold"] is False
    # The 5 GHz move is proposed but held: below the threshold on its own band.
    assert plan["bands"]["5g"]["proposed"] == 1 and plan["bands"]["5g"]["hold"] is True
    assert all(c["band"] == "2g" for c in plan["changes"])


def test_restarting_moves_go_first_per_ap() -> None:
    from apctl.rf_service import RfManager

    def v(key, ch, width=20, dfs=(), plan_width=None):
        host, band = key.split("/")
        return rf.RadioView(key=key, host=host, band=band, channel=ch, width=width,
                            plan_width=plan_width or width, dfs=list(dfs))

    radios = {
        "a/2g": v("a/2g", 1),
        "a/5g": v("a/5g", 149, 80, dfs=[52, 56, 60, 64, 100, 104, 108, 112, 116, 120, 124, 128, 132, 136, 140, 144]),
        "b/2g": v("b/2g", 11),
        "b/5g": v("b/5g", 36, 80, plan_width=40),  # width change: restart
        "c/2g": v("c/2g", 6),
        "c/5g": v("c/5g", 36, 80),
    }
    inp = rf.Inputs(radios=radios, plan_radios=[], weights={}, heard={}, foreign={})
    moves = {"a/2g": {"channel": 11}, "a/5g": {"channel": 132}, "b/2g": {"channel": 1},
             "b/5g": {"channel": 44}, "c/2g": {"channel": 1}, "c/5g": {"channel": 149}}
    assert RfManager._apply_order(moves, inp) == ["a/5g", "a/2g", "b/5g", "b/2g", "c/2g", "c/5g"]


def test_parse_chanlist() -> None:
    assert rf.parse_chanlist("36 40 44 48", "5g") == [36, 40, 44, 48]
    assert rf.parse_chanlist("36-48", "5g") == [36, 40, 44, 48]
    assert rf.parse_chanlist(["149", "153,157"], "5g") == [149, 153, 157]
    assert rf.parse_chanlist("1-11", "2g") == list(range(1, 12))
    assert rf.parse_chanlist(None, "5g") == [] and rf.parse_chanlist("x y-", "5g") == []


def _on_dfs(doc: dict, ch: int, error: str) -> dict:
    """An rfscan document whose 5 GHz radio runs on ``ch`` and could not scan."""
    doc = json.loads(json.dumps(doc))
    freq = 5000 + 5 * ch
    for i in doc["ifaces"]:
        if i["freq"] > 5000:
            i["freq"] = freq
    for p in doc["phys"]:
        if any(f.get("freq", 0) > 5000 for f in p.get("freqs", [])):
            p["scan"] = {"ifname": p["ifname"], "triggered": False, "error": error, "bss": []}
            p["chanlist"] = "36 40 44 48"
    return doc


def test_scan_on_dfs_is_labelled_and_keeps_last_results(mgr) -> None:
    m, _ = mgr
    good = rf.parse_report(_doc("ap01"), 1000)
    good["radios"]["5g"]["seen_at"] = 1000
    good["radios"]["5g"]["seen"] = [{"bssid": "02:00:00:00:00:01", "ssid": "x", "channel": 36,
                                     "width": 80, "sec": 0, "signal": -60}]
    rep = rf.parse_report(_on_dfs(_doc("ap01"), 100, "Device or resource busy"), 5000)
    r5 = rep["radios"]["5g"]
    assert r5["channel"] == 100 and r5["scan_skipped"] == "dfs"
    assert r5["scan_error"].startswith("not possible on a DFS channel") and r5["seen_at"] == 0
    assert r5["chanlist"] == [36, 40, 44, 48] and r5["chanlist_saved"] == []
    m._carry_seen(rep, good)
    assert r5["seen_at"] == 1000 and r5["scanned"] and r5["seen"][0]["bssid"] == "02:00:00:00:00:01"
    # Too old to keep.
    rep = rf.parse_report(_on_dfs(_doc("ap01"), 100, "busy"), 1000 + 15 * 86400)
    m._carry_seen(rep, good)
    assert rep["radios"]["5g"]["seen_at"] == 0


def test_radar_fallbacks_are_planned_and_saved(mgr) -> None:
    from apctl.models import BandPolicy

    m, events = mgr
    cfg = _cfg()
    cfg.rf.allow_dfs = True
    cfg.rf.bands["5g"] = BandPolicy(width=20)
    for hid, rep in _reports().items():
        m._write(m._report_path(hid), rep)
    m.statuses = lambda cfg: {  # type: ignore[method-assign]
        "host1": {"radios": {"5g": {"channel": 100, "width": 20}}},
        "host2": {"radios": {"5g": {"channel": 52, "width": 20}}},
    }
    plan = m.make_plan(cfg)
    fb = plan["fallbacks"]
    assert set(fb) >= {"host1/5g", "host2/5g"}
    # Non-DFS, and apart: both APs may meet the same radar.
    assert fb["host1/5g"]["channel"] in (36, 40, 44, 48) and fb["host2/5g"]["channel"] in (36, 40, 44, 48)
    assert fb["host1/5g"]["channel"] != fb["host2/5g"]["channel"]
    assert fb["host1/5g"]["channels"] == [fb["host1/5g"]["channel"]]
    calls: list = []

    async def fake_run(host, script, args, timeout):
        calls.append((host.id, args))
        return 0, "radio: radio1 radar fallback channels saved\n", ""

    m._run = fake_run  # type: ignore[method-assign]
    plan = {**plan, "changes": [c for c in plan["changes"] if c["band"] == "2g"], "power": {}}
    asyncio.run(m.apply(cfg, plan))
    arms = [a for _, a in calls if a[0] == "5g"]
    assert sorted(a[-1] for a in arms) == sorted(str(f["channel"]) for k, f in fb.items() if k.endswith("/5g"))
    assert all(a[1:8] == ["0"] * 7 for a in arms)
    # Moving onto a DFS channel carries the list with the move.
    m.statuses = lambda cfg: {  # type: ignore[method-assign]
        "host1": {"radios": {"5g": {"channel": 36, "width": 20}}},
        "host2": {"radios": {"5g": {"channel": 40, "width": 20}}},
    }
    calls.clear()
    asyncio.run(m.apply(cfg, {"changes": [{"key": "host1/5g", "to": 100}],
                              "fallbacks": {"host1/5g": {"channel": 44, "channels": [44]}}, "arm": []}))
    (hid, args), = calls
    assert args[1] == "100" and args[7] == "1" and args[8] == "44"


def test_radar_reaction_replans_and_saves_channel(mgr) -> None:
    m, events = mgr
    cfg = _cfg()
    cfg.rf.allow_dfs = True
    for hid, rep in _reports().items():
        m._write(m._report_path(hid), rep)
    now = time.time()
    m.save_state({"assigned": {"host1/5g": {"channel": 52, "at": now - 200, "dfs": True}}})
    # hostapd fell back to 36 after radar on 52.
    m.statuses = lambda cfg: {"host1": {"radios": {"5g": {"channel": 36, "width": 80}}}}  # type: ignore[method-assign]
    calls: list = []

    async def fake_run(host, script, args, timeout):
        calls.append((host.id, script, args))
        if script == "apctl-rfscan.uc":
            raise AssertionError("no scan on radar")
        return 0, f"radio: radio1 channel {args[1]} saved (already running on it)\n", ""

    m._run = fake_run  # type: ignore[method-assign]
    hits = m.check_drift(cfg, now=now)
    assert hits == ["host1/5g"]
    asyncio.run(m.handle_radar(cfg, hits))
    st = m.state()
    assert "52" in st["radar"]["host1/5g"]
    # The plan made after radar uses no DFS channel on 5 GHz.
    assert all(c["to"] in (36, 40, 44, 48) for c in st["plan"]["changes"] if c["band"] == "5g")
    saves = [a for h, s, a in calls if h == "host1" and a[0] == "5g"]
    assert saves and saves[-1][1] == "36" and saves[-1][-1] == "-"
    kinds = [e[0] for e in events]
    assert kinds[0] == "radar_fallback" and "rf_plan" in kinds


def test_dfs_grace_follows_cac_time(mgr) -> None:
    m, _ = mgr
    assert m._cac_grace("5g", 52, 80) < 300
    assert m._cac_grace("5g", 124, 20) >= 600


def test_overview_lists_unmeasured_pairs(mgr) -> None:
    m, _ = mgr
    cfg = _cfg()
    for hid, rep in _reports().items():
        m._write(m._report_path(hid), rep)
    ov = m.overview(cfg)
    pairs = {(n["a"], n["b"]): n for n in ov["neighbors"]}
    assert set(pairs) == {("host1/2g", "host2/2g"), ("host1/5g", "host2/5g")}
    assert pairs[("host1/2g", "host2/2g")]["rssi_ab"] is not None
