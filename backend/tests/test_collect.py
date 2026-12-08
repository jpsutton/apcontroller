import asyncio
import json
from pathlib import Path

import pytest

import apctl.poll_service as P
from apctl import collect, dhcp_bindings
from apctl.models import Host, RootConfig
from apctl.ssh_runner import SshConfig
from apctl.status_service import build_status, dedup_clients

FIXTURES = Path(__file__).parent / "fixtures"
NOW = 1_800_000_000.0


def _fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


# --- parser on real (anonymised) AP dumps ------------------------------------

def test_normalize_busy_ap() -> None:
    raw = _fixture("collect-ap01.json")
    n = collect.normalize(raw, NOW)
    assert n is not None
    assert n["format"] == 4
    assert n["model"] == "TP-Link EAP613 v1"
    assert n["software"] == "OpenWrt 25.12.4 r32933-4ccb782af7"
    assert n["load"] == "0.15 0.26 0.25"
    assert n["uptime"] == 2543
    assert (n["channels2g"], n["channels5g"]) == ("1", "36")
    assert len(n["clientslist2g"]) == 9 and len(n["clientslist5g"]) == 9
    assert "clientslist6g" not in n

    by_mac = {c["mac"]: c for c in n["clientslist2g"] + n["clientslist5g"]}
    # Name and address from the DHCP snooping table; rx/tx are the client's view.
    assert by_mac["02:00:00:00:00:03"] == {
        "ssid": "ssid-4", "ifname": "phy0-ap3", "mac": "02:00:00:00:00:03", "rx": 25529, "tx": 82964,
        "signal": -33, "connected": 2341, "wifi": 4, "ipaddr": "10.99.0.3",
        "name": "host-3", "inactive": 3260, "last_seen": 1799999996,
    }
    # Generation from hostapd's capability flags (HE client on 5 GHz).
    assert by_mac["02:00:00:00:00:15"]["wifi"] == 6
    assert sum(1 for c in n["clientslist2g"] if c["ipaddr"]) == 6
    assert sum(1 for c in n["clientslist5g"] if c["name"]) == 4

    # last_seen = receipt time - (end - section time) - inactive time.
    sec = next(s for s in raw["sections"] if s["name"] == "stations" and s.get("arg") == "phy1-ap3")
    expected = int(NOW - (raw["end"] - sec["t"]) - 1820 / 1000)
    assert by_mac["02:00:00:00:00:15"]["last_seen"] == expected

    assert len(n["dhcp"]) == 12
    assert n["dhcp_now"] == int(raw["clock"]["realtime"])


def test_normalize_idle_ap_and_bindings() -> None:
    n = collect.normalize(_fixture("collect-ap02.json"), NOW)
    assert n is not None
    assert "clientslist2g" not in n
    [c] = n["clientslist5g"]
    assert c["ipaddr"] and c["name"] and c["wifi"] == 5


def test_normalize_radio_channel_state() -> None:
    n = collect.normalize(_fixture("collect-ap01.json"), NOW)
    assert n is not None
    # In-use survey channel only: channel, busy % (busy_time / time), noise.
    # Width and transmit power come from the interface dump.
    assert n["radios"]["5g"] == {"channel": 36, "busy": 22, "noise": -91, "width": 80, "txpower": 20}
    assert n["radios"]["2g"] == {"channel": 1, "busy": 59, "noise": -88, "width": 20, "txpower": 20}


def test_normalize_bss_neighbour_reports() -> None:
    raw = _fixture("collect-ap01.json")
    ifname = next(i["ifname"] for s in raw["sections"] if s["name"] == "interfaces" for i in s["data"]
                  if i.get("iftype") == 3)
    own = ["e2:fa:c4:00:00:01", "Home", "e2fac4000001ef5900008024090603022a00"]
    other = ["E2:FA:C4:00:00:02", "Home", "E2FAC4000002EF5900008024090603022A00"]
    raw["sections"] += [
        {"name": "rrm-own", "arg": ifname, "t": 1, "data": {"value": own}},
        {"name": "rrm-list", "arg": ifname, "t": 1, "data": {"list": [other, ["bad"], ["x", "y", "zz"]]}},
    ]
    n = collect.normalize(raw, NOW)
    assert n is not None
    row = n["bss"][ifname]
    assert row["own"] == own
    # Normalised to lower case; malformed entries dropped.
    assert row["list"] == [[other[0].lower(), "Home", other[2].lower()]]
    assert row["bssid"] and row["band"] in ("2g", "5g")
    # Interfaces without rrm answers carry no own/list.
    assert all("own" not in r for k, r in n["bss"].items() if k != ifname)


def test_normalize_netdev_counters() -> None:
    n = collect.normalize(_fixture("collect-ap01.json"), NOW)
    assert n is not None
    nd = n["netdev"]
    # Wireless interfaces by name, plus the bridge as the uplink.
    assert nd["phy0-ap3"] == {"rx": 151255, "tx": 43335701}
    assert nd["uplink"] == {"rx": 21398175, "tx": 22735264}
    assert "lo" not in nd


def test_netdev_falls_back_to_eth0_and_skips_junk() -> None:
    text = (
        "Inter-|   Receive |  Transmit\n"
        " face |bytes ...\n"
        "  eth0: 10 1 0 0 0 0 0 0 20 1 0 0 0 0 0\n"
        "  wl0: 5 1 0 0 0 0 0 0 6 1 0 0 0 0 0\n"
        "  bad: 1 2\n"
        "  huge: 999999999999999999999999 1 0 0 0 0 0 0 7 1 0 0 0 0 0\n"
    )
    out = collect._netdev(text, {"wl0": ("s", "2g")})
    assert out == {"wl0": {"rx": 5, "tx": 6}, "uplink": {"rx": 10, "tx": 20}}
    assert collect._netdev(None, {"wl0": ("s", "2g")}) == {}


def test_radios_ignore_hostile_survey() -> None:
    per_if = {
        ("survey", "wl0"): {"data": [
            "junk",
            {"survey_info": {"in_use": True, "frequency": "x"}},
            {"survey_info": {"in_use": False, "frequency": 2412, "time": 10, "busy": 5}},
            {"survey_info": {"in_use": True, "frequency": 2437, "time": 0, "busy": 0}},
        ]},
    }
    # In use but no elapsed time: busy is 0, not a division by zero.
    assert collect._radios(per_if) == {"2g": {"channel": 6, "busy": 0, "noise": 0}}


def test_snooped_bindings_merge(tmp_path: Path) -> None:
    n = collect.normalize(_fixture("collect-ap01.json"), NOW)
    dhcp_bindings.merge(tmp_path, n, int(NOW))
    table = dhcp_bindings.load(tmp_path, int(NOW))
    assert table["02:00:00:00:00:03"]["ip"] == "10.99.0.3"
    assert table["02:00:00:00:00:03"]["name"] == "host-3"


def test_fixtures_carry_no_credentials() -> None:
    for f in ("collect-ap01.json", "collect-ap02.json"):
        assert '"key"' not in (FIXTURES / f).read_text()


# --- parser robustness ---------------------------------------------------------

@pytest.mark.parametrize(
    "raw",
    [None, [], "x", {"format": 3}, {"format": 4}, {"format": 4, "sections": [], "clock": {}, "end": 1},
     {"format": 4, "sections": "x", "clock": {"realtime": 1}, "end": 1}],
)
def test_normalize_rejects_non_documents(raw) -> None:
    assert collect.normalize(raw, NOW) is None


def test_normalize_survives_hostile_sections() -> None:
    raw = {
        "format": 4,
        "clock": {"realtime": 100.0, "monotonic": 10.0},
        "end": 11.0,
        "sections": [
            "junk",
            {"name": 5},
            {"name": "board", "data": ["not", "a", "dict"]},
            {"name": "system", "data": {"load": ["a", None, 3], "uptime": "x"}},
            {"name": "interfaces", "data": [
                {"ifname": "wl0", "iftype": 3, "wiphy_freq": 5180, "ssid": "Net\u0000\u001bwork"},
                {"ifname": "wl1", "iftype": 3, "wiphy_freq": 99999},
                {"ifname": ["x"], "iftype": 3, "wiphy_freq": 2412},
            ]},
            {"name": "stations", "arg": "wl0", "t": 10.5, "data": [
                {"mac": "AA:BB:CC:00:00:01", "sta_info": {"inactive_time": -5, "signal": "x", "tx_bytes64": 2**70}},
                {"mac": "not-a-mac", "sta_info": {}},
                {"mac": "aa:bb:cc:00:00:02"},
                "junk",
            ]},
            {"name": "stations", "arg": "wl1", "data": [{"mac": "aa:bb:cc:00:00:03", "sta_info": {}}]},
            {"name": "snoop", "data": "aa:bb:cc:00:00:01\t300.1.1.1\tx\t1\tname\nshort\n"},
            {"name": "arp", "data": "header\n10.0.0.9 0x1 0x2 aa:bb:cc:00:00:01 * br-lan\n"},
            {"name": "leases", "data": 42},
        ],
    }
    n = collect.normalize(raw, NOW)
    assert n is not None
    [c] = n["clientslist5g"]
    assert c["mac"] == "aa:bb:cc:00:00:01"
    assert c["ssid"] == "Network"  # control characters stripped
    assert c["inactive"] == 0 and c["signal"] == 0 and c["rx"] == 0
    assert c["ipaddr"] == "10.0.0.9"  # from ARP; the snoop row was malformed
    assert n["load"] == "" and n["uptime"] == 0
    assert n["dhcp"] == []


def test_freq_band() -> None:
    assert collect.freq_band(2412) == ("2g", 1)
    assert collect.freq_band(2484) == ("2g", 14)
    assert collect.freq_band(5180) == ("5g", 36)
    assert collect.freq_band(5955) == ("6g", 1)
    assert collect.freq_band(5935) == ("6g", 2)
    assert collect.freq_band(900) is None


def test_wifi_generation_fallback_to_rates() -> None:
    assert collect.wifi_generation({"he": True, "vht": True}, {}) == 6
    assert collect.wifi_generation({"ht": False}, {"tx_bitrate": {"vht_mcs": 7}}) == 5
    assert collect.wifi_generation(None, {"rx_bitrate": {"mcs": 3}, "tx_bitrate": {"bitrate": 60}}) == 4
    assert collect.wifi_generation(None, {"tx_bitrate": {"bitrate": 60}}) == 0


def test_ap_mac_prefers_bridge() -> None:
    assert collect._ap_mac({"lo": "00:00:00:00:00:00", "eth0": "aa:bb:cc:00:00:01", "br-lan": "aa:bb:cc:00:00:02"}) == "aa:bb:cc:00:00:02"
    assert collect._ap_mac({"eth0": "AA:BB:CC:00:00:01"}) == "aa:bb:cc:00:00:01"
    assert collect._ap_mac(["x"]) == ""


# --- cross-AP dedup -------------------------------------------------------------

def _row(mac: str, last_seen: int | None, ssid: str = "s") -> dict:
    r = {"mac": mac, "ssid": ssid}
    if last_seen is not None:
        r["last_seen"] = last_seen
    return r


def test_dedup_keeps_most_recent_activity() -> None:
    laptop = "dc:53:60:00:00:01"
    hosts = [
        {"clientslist2g": [_row(laptop, 1000 - 162), _row("aa:00:00:00:00:01", 990)]},  # AP01: stale
        {"clientslist5g": [_row(laptop, 999)]},  # AP02: live
    ]
    dedup_clients(hosts)
    assert [c["mac"] for c in hosts[0]["clientslist2g"]] == ["aa:00:00:00:00:01"]
    assert [c["mac"] for c in hosts[1]["clientslist5g"]] == [laptop]


def test_dedup_same_ap_band_change_and_ties() -> None:
    mac = "aa:00:00:00:00:02"
    hosts = [{"clientslist2g": [_row(mac, 500)], "clientslist5g": [_row(mac, 700)]}]
    dedup_clients(hosts)
    assert hosts[0]["clientslist2g"] == [] and len(hosts[0]["clientslist5g"]) == 1
    tie = [{"clientslist2g": [_row(mac, 800)]}, {"clientslist2g": [_row(mac, 800)]}]
    dedup_clients(tie)
    assert len(tie[0]["clientslist2g"]) + len(tie[1]["clientslist2g"]) == 1


def test_dedup_leaves_legacy_entries_alone() -> None:
    mac = "aa:00:00:00:00:03"
    hosts = [{"clientslist2g": [_row(mac, None)]}, {"clientslist5g": [_row(mac, 900)]}]
    dedup_clients(hosts)
    assert len(hosts[0]["clientslist2g"]) == 1 and len(hosts[1]["clientslist5g"]) == 1


def test_status_dedups_across_cached_aps(tmp_path: Path) -> None:
    import time

    now = int(time.time())
    a = Host(id="ap1", ipaddr="10.0.0.1")
    b = Host(id="ap2", ipaddr="10.0.0.2")
    mac = "dc:53:60:00:00:01"
    (tmp_path / "10.0.0.1-ap1").write_text(json.dumps({"format": 4, "clientslist2g": [
        {"mac": mac, "ssid": "s", "inactive": 162520, "last_seen": now - 162}]}))
    (tmp_path / "10.0.0.2-ap2").write_text(json.dumps({"format": 4, "clientslist5g": [
        {"mac": mac, "ssid": "s", "inactive": 1060, "last_seen": now - 1}]}))
    st = build_status(RootConfig(hosts=[a, b]), state_dir=tmp_path)
    assert st["hosts"][0]["clientslist2g"] == []
    [c] = st["hosts"][1]["clientslist5g"]
    assert c["inactive"] == 1060 and c["last_seen"] == now - 1


# --- polling with the collector ------------------------------------------------

def _poll(tmp_path: Path, monkeypatch, out: str, *, with_collector: bool = True):
    bundle = tmp_path / "bundle"
    bundle.mkdir(exist_ok=True)
    (bundle / "apcontroller-agent").write_text("#!/bin/sh\n")
    if with_collector:
        (bundle / "apctl-collect.uc").write_text("// collector\n")
    state = tmp_path / "state"
    calls: dict = {}

    async def fake_scp(local, remote_path, *, user, host, port, use_key, keyfile, password, cfg=None):
        calls["upload"] = ([Path(p).name for p in local], remote_path)
        return 0, "", ""

    async def fake_ssh(remote_cmd, *, user, host, port, use_key, keyfile, password, cfg=None):
        calls["cmd"] = remote_cmd
        return 0, out, ""

    monkeypatch.setattr(P, "scp_upload", fake_scp)
    monkeypatch.setattr(P, "ssh_exec", fake_ssh)
    h = Host(id="ap1", ipaddr="10.0.0.1", username="root")
    asyncio.run(P.poll_all(RootConfig(hosts=[h]), bundle_path=bundle, state_dir=state, ssh_cfg=SshConfig()))
    return h, state, calls


def test_poll_with_collector(tmp_path: Path, monkeypatch) -> None:
    raw = (FIXTURES / "collect-ap01.json").read_text()
    h, state, calls = _poll(tmp_path, monkeypatch, raw)
    assert calls["upload"] == (["apctl-collect.uc", "apcontroller-agent"], "/tmp/")
    assert calls["cmd"].startswith("ucode /tmp/apctl-collect.uc") and "|| /tmp/apcontroller-agent" in calls["cmd"]
    cached = json.loads((state / "10.0.0.1-ap1").read_text())
    assert cached["format"] == 4 and len(cached["clientslist5g"]) == 9
    assert (state / "10.0.0.1-ap1.raw.json").read_text() == raw
    assert json.loads((state / "10.0.0.1-ap1.poll").read_text())["ok"] is True
    # Snooped bindings reached the controller-wide table.
    assert dhcp_bindings.load(state, int(__import__("time").time()))


def test_poll_legacy_agent_fallback(tmp_path: Path, monkeypatch) -> None:
    legacy = json.dumps({"hostname": "old", "clientslist2g": [{"mac": "aa:00:00:00:00:09"}]})
    h, state, _ = _poll(tmp_path, monkeypatch, legacy)
    cached = json.loads((state / "10.0.0.1-ap1").read_text())
    assert cached["hostname"] == "old" and "format" not in cached
    assert not (state / "10.0.0.1-ap1.raw.json").exists()


def test_poll_without_collector_runs_legacy_only(tmp_path: Path, monkeypatch) -> None:
    _, _, calls = _poll(tmp_path, monkeypatch, json.dumps({"hostname": "x"}), with_collector=False)
    assert calls["upload"] == (["apcontroller-agent"], "/tmp/")
    assert calls["cmd"] == "/tmp/apcontroller-agent"


def test_poll_rejects_malformed_collector_output(tmp_path: Path, monkeypatch) -> None:
    h, state, _ = _poll(tmp_path, monkeypatch, json.dumps({"format": 4, "sections": "x"}))
    rec = json.loads((state / "10.0.0.1-ap1.poll").read_text())
    assert rec["ok"] is False and "malformed" in rec["error"]
