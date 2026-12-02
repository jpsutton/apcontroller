import json
from pathlib import Path

from fastapi.testclient import TestClient

from apctl.deploy_history import count_results, deploy_status, group_fingerprint, record_deploy
from apctl.main import create_app
from apctl.models import Group, Host, RootConfig, Vlan, Wifi
from apctl.settings import Settings


def _cfg() -> RootConfig:
    return RootConfig(
        hosts=[
            Host(id="host1", name="a", ipaddr="192.168.1.2"),
            Host(id="host2", name="b", ipaddr="192.168.1.3"),
        ],
        vlans=[Vlan(id="vlan10", name="Guest", vlan_id=10)],
        wifis=[
            Wifi(id="wifi1", ssid="Main", key="secret123"),
            Wifi(id="wifi2", ssid="Other", key="secret456"),
        ],
        groups=[Group(id="group1", host=["host1"], wifi=["wifi1"])],
        additional_script="echo hi",
    )


def test_count_results() -> None:
    out = (
        "a (192.168.1.2): OK\n"
        "  installed usteer\n"
        "b (192.168.1.3): ERROR\n"
        "c (192.168.1.4): UNREACHABLE after VLAN apply — host will auto-restore\n"
        "d (192.168.1.5): OK (VLAN apply verified)\n"
    )
    assert count_results(out) == (2, 4)
    assert count_results("No Wi-Fi definitions for this group.\n") == (0, 0)


def test_fingerprint_tracks_only_what_the_group_sends() -> None:
    cfg = _cfg()
    g = cfg.groups[0]
    base = group_fingerprint(cfg, g)

    # Unrelated SSID, host and (opted-out) script don't matter.
    cfg.wifis[1].ssid = "Changed"
    cfg.hosts[1].trunk_port = "lan2"
    cfg.additional_script = "echo bye"
    assert group_fingerprint(cfg, g) == base

    # The group's own SSID does.
    cfg.wifis[0].hidden = True
    assert group_fingerprint(cfg, g) != base

    # The script counts once the group opts in.
    cfg.wifis[0].hidden = False
    g.useadditionalscript = True
    with_script = group_fingerprint(cfg, g)
    assert with_script != base
    cfg.additional_script = "echo again"
    assert group_fingerprint(cfg, g) != with_script


def test_deploy_status_pending(tmp_path: Path) -> None:
    cfg = _cfg()
    assert deploy_status(cfg, tmp_path)["group1"] == {
        "last_deployed": None, "ok": None, "total": None, "pending": True,
    }
    record_deploy(tmp_path, "group1", fingerprint=group_fingerprint(cfg, cfg.groups[0]), ok=1, total=1, at=100)
    assert deploy_status(cfg, tmp_path)["group1"] == {
        "last_deployed": 100, "ok": 1, "total": 1, "pending": False,
    }
    cfg.wifis[0].ssid = "Renamed"
    assert deploy_status(cfg, tmp_path)["group1"]["pending"] is True


def test_corrupt_history_is_ignored(tmp_path: Path) -> None:
    (tmp_path / "deploy-history.json").write_text("{not json", encoding="utf-8")
    assert deploy_status(_cfg(), tmp_path)["group1"]["pending"] is True


def test_deploys_endpoint(tmp_path: Path) -> None:
    cfgp = tmp_path / "config.json"
    cfgp.write_text(json.dumps(_cfg().model_dump(by_alias=True, mode="json")), encoding="utf-8")
    s = Settings(config_path=cfgp, bundle_path=tmp_path / "bundle")
    c = TestClient(create_app(s))
    r = c.get("/api/v1/deploys")
    assert r.status_code == 200
    assert r.json() == {
        "groups": {"group1": {"last_deployed": None, "ok": None, "total": None, "pending": True}}
    }
