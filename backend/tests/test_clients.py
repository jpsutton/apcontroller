import asyncio
import json
import shlex
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

import apctl.main as M
from apctl.client_actions import kick_client, kick_command
from apctl.deploy_history import group_fingerprint
from apctl.deploy_service import build_deploy_document
from apctl.main import create_app
from apctl.models import ClientInfo, Group, Host, RootConfig, Wifi
from apctl.settings import Settings
from apctl.status_service import build_status

MAC = "aa:bb:cc:00:00:01"


# -- kick ---------------------------------------------------------------------

def _payload(cmd: str) -> dict:
    part = cmd.split("del_client ", 1)[1].rsplit("; done", 1)[0]
    return json.loads(shlex.split(part)[0])


def test_kick_command_payload() -> None:
    cmd = kick_command("AA:BB:CC:00:00:01", 60)
    assert "ubus list 'hostapd.*'" in cmd
    assert _payload(cmd) == {"addr": MAC, "deauth": True, "ban_time": 60000, "reason": 5}


def test_kick_command_clamps_and_rejects() -> None:
    assert _payload(kick_command(MAC, 10**9))["ban_time"] == 86400 * 1000
    with pytest.raises(ValueError):
        kick_command("not-a-mac")


def test_kick_client_runs_on_each_host(monkeypatch) -> None:
    calls = []

    async def fake_ssh(cmd, *, user, host, port, use_key, keyfile, password, cfg=None):
        calls.append((host, cmd))
        return (0, "", "") if host == "10.0.0.1" else (1, "", "no ubus")

    monkeypatch.setattr("apctl.client_actions.ssh_exec", fake_ssh)
    hosts = [
        Host(id="ap1", ipaddr="10.0.0.1", username="root"),
        Host(id="ap2", ipaddr="10.0.0.2", username="root"),
        Host(id="ap3", ipaddr="10.0.0.3", username="root", enabled=False),
    ]
    out = asyncio.run(kick_client(hosts, MAC, ban_secs=0, ssh_cfg=__import__("apctl.ssh_runner", fromlist=["SshConfig"]).SshConfig()))
    assert [r["host"] for r in out] == ["ap1", "ap2"]
    assert out[0]["ok"] is True and out[1]["ok"] is False and out[1]["output"] == "no ubus"
    assert len(calls) == 2


# -- MAC ACLs in the deploy document ------------------------------------------

def _cfg(**kw) -> RootConfig:
    base = dict(
        hosts=[Host(id="ap1", ipaddr="10.0.0.1")],
        wifis=[Wifi(id="w1", ssid="net", band=["5g"])],
        groups=[Group(id="g1", host=["ap1"], wifi=["w1"])],
    )
    base.update(kw)
    return RootConfig(**base)


def test_deploy_document_deny_list() -> None:
    cfg = _cfg(clients=[ClientInfo(mac=MAC, blocked=True), ClientInfo(mac="aa:bb:cc:00:00:02")])
    doc = build_deploy_document(cfg, cfg.groups[0], cfg.hosts[0])
    [w] = doc["wifis"]
    assert (w["macfilter"], w["maclist"]) == ("deny", MAC)


def test_deploy_document_allow_list_minus_blocked() -> None:
    cfg = _cfg(
        clients=[ClientInfo(mac=MAC, blocked=True)],
        wifis=[Wifi(id="w1", ssid="net", band=["5g"], mac_acl="allow", allowed_macs=[MAC, "aa:bb:cc:00:00:02"])],
    )
    [w] = build_deploy_document(cfg, cfg.groups[0], cfg.hosts[0])["wifis"]
    assert (w["macfilter"], w["maclist"]) == ("allow", "aa:bb:cc:00:00:02")


def test_deploy_document_no_filter() -> None:
    cfg = _cfg()
    [w] = build_deploy_document(cfg, cfg.groups[0], cfg.hosts[0])["wifis"]
    assert (w["macfilter"], w["maclist"]) == ("", "")


def test_blocking_changes_group_fingerprint() -> None:
    cfg = _cfg()
    before = group_fingerprint(cfg, cfg.groups[0])
    cfg.clients = [ClientInfo(mac=MAC, blocked=True)]
    assert group_fingerprint(cfg, cfg.groups[0]) != before


def test_wifi_acl_validation() -> None:
    assert Wifi(id="w", mac_acl="allow", allowed_macs=["AA:BB:CC:00:00:01"]).allowed_macs == [MAC]
    with pytest.raises(ValidationError):
        Wifi(id="w", mac_acl="deny")
    with pytest.raises(ValidationError):
        Wifi(id="w", allowed_macs=["nope"])


def test_client_info_validation() -> None:
    assert ClientInfo(mac="AA:BB:CC:00:00:01").mac == MAC
    with pytest.raises(ValidationError):
        ClientInfo(mac="nope")
    with pytest.raises(ValidationError):
        RootConfig(clients=[ClientInfo(mac=MAC), ClientInfo(mac=MAC)])


# -- alias in status ----------------------------------------------------------

def test_alias_overrides_snooped_name(tmp_path: Path) -> None:
    h = Host(id="ap1", ipaddr="10.0.0.1")
    (tmp_path / "10.0.0.1-ap1").write_text(
        json.dumps({"clientslist5g": [{"mac": MAC, "name": "snooped", "ssid": "net"}]})
    )
    cfg = RootConfig(hosts=[h], clients=[ClientInfo(mac=MAC, alias="laptop")])
    [host] = build_status(cfg, state_dir=tmp_path)["hosts"]
    assert host["clientslist5g"][0]["name"] == "laptop"
    assert build_status(RootConfig(hosts=[h]), state_dir=tmp_path)["hosts"][0]["clientslist5g"][0]["name"] == "snooped"


# -- API ----------------------------------------------------------------------

def _app(tmp_path: Path):
    cfgp = tmp_path / "config.json"
    cfgp.write_text(json.dumps({"hosts": [{"id": "ap1", "ipaddr": "10.0.0.1", "enabled": False}], "global": {}}))
    s = Settings(config_path=cfgp, bundle_path=tmp_path / "bundle")
    (s.bundle_path / "scripts").mkdir(parents=True)
    return create_app(s)


def test_client_info_api(tmp_path: Path, monkeypatch) -> None:
    kicked = []

    async def fake_kick(request, mac, ban_secs):
        kicked.append((mac, ban_secs))
        return [{"host": "ap1", "ok": True, "output": ""}]

    monkeypatch.setattr(M, "_kick_client", fake_kick)
    app = _app(tmp_path)
    with TestClient(app) as c:
        r = c.put(f"/api/v1/clients/{MAC.upper()}/info", json={"alias": "laptop", "note": "office"})
        assert r.status_code == 200
        assert r.json()["client"] == {
            "mac": MAC, "alias": "laptop", "note": "office", "blocked": False,
            "rate_limit": {"down_kbps": 0, "up_kbps": 0},
        }
        assert app.state.telemetry.aliases == {MAC: "laptop"}
        # Partial update keeps the alias.
        r = c.put(f"/api/v1/clients/{MAC}/info", json={"blocked": True})
        assert r.json()["client"]["alias"] == "laptop" and r.json()["client"]["blocked"] is True
        assert kicked == [(MAC, 86400)]
        kinds = [e["kind"] for e in app.state.history.events()]
        assert "block" in kinds
        assert c.put("/api/v1/clients/nope/info", json={"alias": "x"}).status_code == 400
        assert c.delete(f"/api/v1/clients/{MAC}/info").status_code == 200
        assert app.state.telemetry.aliases == {}


def test_kick_api(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(M, "_kick_client", lambda request, mac, ban: _async([{"host": "ap1", "ok": True, "output": ""}]))
    app = _app(tmp_path)
    with TestClient(app) as c:
        r = c.post(f"/api/v1/clients/{MAC}/kick?ban_secs=30")
        assert r.status_code == 200 and r.json()["results"][0]["host"] == "ap1"
        assert c.post("/api/v1/clients/nope/kick").status_code == 400
        assert [e["kind"] for e in app.state.history.events()] == ["kick"]


async def _async(v):
    return v
