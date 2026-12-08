from apctl.deploy_service import build_deploy_document
from apctl.models import Group, Host, RootConfig, Vlan, Wifi


def _cfg() -> RootConfig:
    return RootConfig(
        hosts=[Host(id="host1", ipaddr="192.168.1.2", trunk_port="lan1", mgmt_vlan=1)],
        vlans=[Vlan(id="vlan10", name="Guest", vlan_id=10, device="br-lan")],
        wifis=[
            Wifi(id="wifi1", ssid="Mgmt", band=["2g", "5g"], network="lan", vlan=""),
            Wifi(id="wifi2", ssid="Guest", band=["2g"], vlan="vlan10"),
        ],
        groups=[Group(id="group1", host=["host1"], wifi=["wifi1", "wifi2"])],
    )


def test_resolves_network_and_vlans() -> None:
    cfg = _cfg()
    doc = build_deploy_document(cfg, cfg.groups[0], cfg.hosts[0])

    assert doc["trunk_port"] == "lan1"
    assert doc["mgmt_vlan"] == 1

    # Untagged SSID keeps its management interface; one entry per band.
    mgmt = [w for w in doc["wifis"] if w["ssid"] == "Mgmt"]
    assert {w["network"] for w in mgmt} == {"lan"}
    assert len(mgmt) == 2

    # VLAN-mapped SSID points at the VLAN's interface section name.
    guest = [w for w in doc["wifis"] if w["ssid"] == "Guest"]
    assert len(guest) == 1
    assert guest[0]["network"] == "vlan10"

    # Only the referenced VLAN is provisioned, de-duplicated, with tag + device.
    assert doc["vlans"] == [{"name": "vlan10", "tag": 10, "device": "br-lan"}]


def test_unreferenced_vlan_is_omitted() -> None:
    cfg = _cfg()
    cfg.vlans.append(Vlan(id="vlan20", name="IoT", vlan_id=20))
    doc = build_deploy_document(cfg, cfg.groups[0], cfg.hosts[0])
    names = {v["name"] for v in doc["vlans"]}
    assert names == {"vlan10"}


def test_steering_flags() -> None:
    cfg = _cfg()
    doc = build_deploy_document(cfg, cfg.groups[0], cfg.hosts[0])
    assert doc["band_steering"] == 0
    assert all(w["steering"] == 0 for w in doc["wifis"])

    cfg.wifis[0].steering = True
    doc = build_deploy_document(cfg, cfg.groups[0], cfg.hosts[0])
    assert doc["band_steering"] == 1
    assert {w["steering"] for w in doc["wifis"] if w["ssid"] == "Mgmt"} == {1}
    assert {w["steering"] for w in doc["wifis"] if w["ssid"] == "Guest"} == {0}


def test_steering_defaults_off_for_existing_configs() -> None:
    # Configs saved before the field existed load with steering disabled.
    w = Wifi.model_validate({"id": "wifi9", "ssid": "Old"})
    assert w.steering is False


def test_radio_settings_in_document() -> None:
    from apctl.models import BandPolicy, RadioOverride

    cfg = _cfg()
    doc = build_deploy_document(cfg, cfg.groups[0], cfg.hosts[0])
    radios = {r["band"]: r for r in doc["radios"]}
    # Defaults: country US, everything else left as the AP has it.
    assert radios["5g"] == {"band": "5g", "enabled": 1, "country": "US", "width": 0, "channel": 0, "txpower": 0}

    cfg.rf.bands["5g"] = BandPolicy(width=40, txpower=17)
    cfg.hosts[0].radios["2g"] = RadioOverride(enabled=False)
    cfg.hosts[0].radios["5g"] = RadioOverride(channel=149, txpower=14)
    doc = build_deploy_document(cfg, cfg.groups[0], cfg.hosts[0])
    radios = {r["band"]: r for r in doc["radios"]}
    assert radios["2g"]["enabled"] == 0
    # Host overrides win over the band policy.
    assert radios["5g"]["width"] == 40 and radios["5g"]["channel"] == 149 and radios["5g"]["txpower"] == 14


def test_neighbour_reports_and_fast_roaming() -> None:
    cfg = _cfg()
    doc = build_deploy_document(cfg, cfg.groups[0], cfg.hosts[0])
    assert {w["rrm"] for w in doc["wifis"]} == {1}
    assert {w["ft"] for w in doc["wifis"]} == {0}
    assert {w["mobility_domain"] for w in doc["wifis"]} == {""}

    cfg.rf.neighbor_reports = False
    cfg.wifis[0].fast_roaming = True
    doc = build_deploy_document(cfg, cfg.groups[0], cfg.hosts[0])
    mgmt = [w for w in doc["wifis"] if w["ssid"] == "Mgmt"]
    assert {w["rrm"] for w in doc["wifis"]} == {0}
    assert {w["ft"] for w in mgmt} == {1}
    # Same mobility domain for the SSID on every AP and band: 4 hex digits.
    (md,) = {w["mobility_domain"] for w in mgmt}
    assert len(md) == 4 and int(md, 16) >= 0


def test_deploy_reports_agent_failure(tmp_path, monkeypatch) -> None:
    import asyncio

    import apctl.deploy_service as D
    from apctl.ssh_runner import SshConfig

    cmds: list[str] = []

    async def fake_scp(*a, **kw):
        return 0, "", ""

    async def fake_ssh(cmd, **kw):
        cmds.append(cmd)
        return 2, "", "/tmp/apcontroller-agent-setconfig: line 527: can't create : nonexistent directory\n"

    monkeypatch.setattr(D, "scp_upload", fake_scp)
    monkeypatch.setattr(D, "ssh_exec", fake_ssh)
    cfg = _cfg()
    cfg.hosts[0].name = "ap"
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    out = asyncio.run(D.deploy_group(cfg, cfg.groups[0], bundle_path=bundle, state_dir=tmp_path, ssh_cfg=SshConfig(), verbose=True))
    assert "ERROR (agent exit 2)" in out and "can't create" in out
    # No disarm attempt (the VLAN rollback must stay armed) and the PSK-bearing
    # command file is removed on the AP whatever the agent did.
    assert len(cmds) == 1
    assert "rm -f /tmp/cmds-group1" in cmds[0]
