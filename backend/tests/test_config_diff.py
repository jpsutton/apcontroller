import json
from pathlib import Path

from fastapi.testclient import TestClient

import apctl.main as M
from apctl.config_diff import (
    NETWORK_MARKER,
    config_diff,
    desired_view,
    parse_uci,
    running_view,
    side_by_side,
)
from apctl.main import create_app
from apctl.models import Group, Host, RootConfig, Vlan, Wifi
from apctl.settings import Settings

WIRELESS = """\
wireless.radio0=wifi-device
wireless.radio0.band='5g'
wireless.wifinet1=wifi-iface
wireless.wifinet1.device='radio0'
wireless.wifinet1.mode='ap'
wireless.wifinet1.ssid='Office'
wireless.wifinet1.network='lan'
wireless.wifinet1.encryption='psk2'
wireless.wifinet1.key='secret'
wireless.wifinet1.hidden='0'
wireless.wifinet1.isolate='0'
wireless.wifinet1.disabled='1'
wireless.wifinet1.macfilter='deny'
wireless.wifinet1.maclist='aa:bb:cc:00:00:02'
wireless.wifinet1.ieee80211k='1'
"""

NETWORK = """\
network.@bridge-vlan[0]=bridge-vlan
network.@bridge-vlan[0].device='br-lan'
network.@bridge-vlan[0].vlan='20'
network.@bridge-vlan[0].ports='lan1:u* lan2:u*'
network.vlan20=interface
network.vlan20.device='br-lan.20'
network.vlan20.proto='none'
network.lan=interface
network.lan.device='br-lan.1'
network.lan.proto='static'
network.wan=interface
network.wan.device='wan'
network.wan.proto='dhcp'
"""


def _cfg() -> RootConfig:
    return RootConfig(
        hosts=[Host(id="ap1", ipaddr="10.0.0.1", name="Hall", trunk_port="lan1")],
        wifis=[
            Wifi(
                id="w1", ssid="Office", band=["5g"], encryption="psk2", key="secret",
                steering=True, vlan="v20",
            )
        ],
        vlans=[Vlan(id="v20", vlan_id=20, device="br-lan")],
        groups=[Group(id="g1", host=["ap1"], wifi=["w1"])],
    )


def test_parse_uci() -> None:
    d = parse_uci("wireless.a.b='x y'\nwireless.a.c=1\nwireless.a=iface\nbad line\n")
    assert d["a"]["b"] == "x y"
    assert d["a"]["c"] == "1"
    assert d["a"]["__type__"] == "iface"


def test_running_view_filters_and_maps_bands() -> None:
    lines = running_view(WIRELESS, NETWORK)
    assert "wifi:Office@5g.disabled = 1" in lines
    assert "wifi:Office@5g.key = set" in lines
    assert "wifi:Office@5g.macfilter = deny" in lines
    assert "bridge-vlan:br-lan.20.ports = lan1:u* lan2:u*" in lines
    assert "interface:vlan20.device = br-lan.20" in lines
    assert "interface:lan.device = br-lan.1" in lines
    assert not any("wan" in x for x in lines)


def test_desired_view_never_leaks_key() -> None:
    cfg = _cfg()
    lines = desired_view(cfg, cfg.groups[0], cfg.hosts[0])
    assert "wifi:Office@5g.key = set" in lines
    assert "wifi:Office@5g.disabled = 0" in lines
    assert "wifi:Office@5g.ieee80211k = 1" in lines
    assert "bridge-vlan:br-lan.20.ports = lan1:t" in lines
    assert not any("secret" in x for x in lines)


def test_side_by_side_pairs_changes() -> None:
    rows, summary = side_by_side(["k1 = a", "k2 = b", "k3 = c"], ["k1 = a", "k2 = x", "k3 = c", "k4 = d"])
    assert [r["kind"] for r in rows] == ["same", "changed", "same", "added"]
    assert summary == {"same": 2, "changed": 1, "removed": 0, "added": 1}
    assert rows[1]["left"] == "k2 = b" and rows[1]["right"] == "k2 = x"
    assert rows[1]["ln"] == 2 and rows[1]["rn"] == 2
    # An extra line on the AP only is "removed".
    rows, summary = side_by_side(["k1 = a", "k2 = b"], ["k1 = a"])
    assert [r["kind"] for r in rows] == ["same", "removed"] and summary["removed"] == 1


def test_config_diff_end_to_end() -> None:
    cfg = _cfg()
    res = config_diff(cfg, cfg.groups[0], cfg.hosts[0], WIRELESS, NETWORK)
    rows = res["rows"]
    by_key = {(r["left"] or r["right"]): r["kind"] for r in rows}
    # Running disabled=1, controller wants 0.
    assert by_key["wifi:Office@5g.disabled = 1"] == "changed"
    # The controller sets the trunk VLAN port; the AP still has the management layout.
    assert any(r["kind"] == "changed" and r["right"].startswith("bridge-vlan:br-lan.20.ports") for r in rows)
    # The pre-shared key value never reaches a row.
    assert not any("secret" in ((r["left"] or "") + (r["right"] or "")) for r in rows)


# -- API ----------------------------------------------------------------------

def _app(tmp_path: Path):
    cfgp = tmp_path / "config.json"
    cfgp.write_text(
        json.dumps(
            {
                "hosts": [{"id": "ap1", "ipaddr": "10.0.0.1", "enabled": False}],
                "groups": [{"id": "g1", "host": ["ap1"], "wifi": ["w1"]}],
                "wifis": [{"id": "w1", "ssid": "Office", "band": ["5g"]}],
            }
        )
    )
    s = Settings(config_path=cfgp, bundle_path=tmp_path / "bundle")
    (s.bundle_path / "scripts").mkdir(parents=True)
    return create_app(s)


def test_config_diff_api(tmp_path: Path, monkeypatch) -> None:
    calls = {}

    async def fake_ssh(cmd, *, user, host, port, use_key, keyfile, password, cfg=None):
        calls["cmd"] = cmd
        return 0, WIRELESS + NETWORK_MARKER + NETWORK, ""

    monkeypatch.setattr(M, "ssh_exec", fake_ssh)
    app = _app(tmp_path)
    with TestClient(app) as c:
        r = c.get("/api/v1/groups/g1/config-diff?host_id=ap1")
        assert r.status_code == 200
        body = r.json()
        assert body["host"] == "ap1" and body["host_name"] == "ap1"
        assert body["summary"]["same"] >= 1
        assert calls["cmd"].startswith("uci show wireless;")
        assert c.get("/api/v1/groups/g1/config-diff?host_id=other").status_code == 400
        assert c.get("/api/v1/groups/g1/config-diff").status_code == 422
        assert c.get("/api/v1/groups/nope/config-diff?host_id=ap1").status_code == 404


def test_config_diff_api_ssh_failure(tmp_path: Path, monkeypatch) -> None:
    async def fake_ssh(cmd, **kw):
        return 255, "", "Connection refused"

    monkeypatch.setattr(M, "ssh_exec", fake_ssh)
    app = _app(tmp_path)
    with TestClient(app) as c:
        r = c.get("/api/v1/groups/g1/config-diff?host_id=ap1")
        assert r.status_code == 502
        assert "Connection refused" in r.json()["detail"]


def test_radio_and_roaming_lines() -> None:
    from apctl.models import BandPolicy

    cfg = _cfg()
    cfg.wifis[0].fast_roaming = True
    cfg.rf.bands["5g"] = BandPolicy(width=40)
    wireless = WIRELESS + "wireless.radio0.channel='36'\nwireless.radio0.htmode='HE80'\n"
    d = config_diff(cfg, cfg.groups[0], cfg.hosts[0], wireless, NETWORK)
    by_key = {(r["right"] or r["left"]).partition(" = ")[0]: r for r in d["rows"]}
    # Country and width are managed; the planner's channel is not compared.
    assert by_key["radio:5g.country"]["kind"] == "changed" and by_key["radio:5g.country"]["right"].endswith("= US")
    assert by_key["radio:5g.width"]["left"].endswith("= 80") and by_key["radio:5g.width"]["right"].endswith("= 40")
    assert "radio:5g.channel" not in by_key
    # The AP has no 2.4/6 GHz radio: nothing is shown for them.
    assert not any(k.startswith(("radio:2g", "radio:6g")) for k in by_key)
    assert by_key["wifi:Office@5g.ieee80211r"]["right"].endswith("= 1")
    assert by_key["wifi:Office@5g.mobility_domain"]["kind"] == "changed"
