import asyncio
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

import apctl.poll_service as P
from apctl import ntp_service as N
from apctl.models import Host, NtpSettings, RootConfig
from apctl.ssh_runner import SshConfig
from apctl.status_service import build_host_payload


# --- settings ---------------------------------------------------------------

def test_relay_is_the_default() -> None:
    n = RootConfig().ntp
    assert n.mode == "relay" and n.upstream == ["pool.ntp.org"] and n.listen_port == 123
    # Configs saved before NTP existed load with the default.
    assert RootConfig.model_validate({"hosts": []}).ntp.mode == "relay"


@pytest.mark.parametrize(
    "bad",
    [
        {"mode": "sometimes"},
        {"listen_port": 0},
        {"listen_port": 70000},
        {"upstream": ["-oProxyCommand=x"]},
        {"upstream": ["pool.ntp.org; reboot"]},
        {"servers": ["host:99999"]},
        {"servers": ["$(reboot)"]},
        {"advertise_host": "a b"},
        {"allow": ["not-a-network"]},
    ],
)
def test_settings_validation(bad) -> None:
    with pytest.raises(ValidationError):
        NtpSettings(**bad)


def test_settings_accept_ports_and_networks() -> None:
    n = NtpSettings(servers=["192.168.0.1", "ntp.lan:1123", "[fd00::1]:123"], allow=["192.168.0.7/23"])
    assert n.servers == ["192.168.0.1", "ntp.lan:1123", "[fd00::1]:123"]
    assert n.allow == ["192.168.0.0/23"]


# --- chrony.conf -------------------------------------------------------------

HOSTS = [Host(id="ap1", ipaddr="192.168.0.41"), Host(id="ap2", ipaddr="192.168.0.42"), Host(id="ap3", ipaddr="ap3.lan")]


def test_chrony_conf_relay(tmp_path: Path) -> None:
    conf = N.render_chrony_conf(NtpSettings(allow=["10.0.0.0/8"]), tmp_path, HOSTS, "apctl")
    lines = conf.splitlines()
    assert "pool pool.ntp.org iburst maxsources 4" in lines
    assert "port 123" in lines
    # Only the configured APs (IP literals) and the extra networks are answered.
    assert [l for l in lines if l.startswith("allow")] == ["allow 192.168.0.41", "allow 192.168.0.42", "allow 10.0.0.0/8"]
    assert "cmdport 0" in lines  # no network command port
    assert f"bindcmdaddress {tmp_path / 'ntp' / 'chronyd.sock'}" in lines
    assert "user apctl" in lines
    assert not any(l.startswith("local") for l in lines)  # unsynced relay must not claim a time


def test_chrony_conf_local(tmp_path: Path) -> None:
    conf = N.render_chrony_conf(NtpSettings(mode="local", listen_port=1123), tmp_path, HOSTS, "apctl")
    assert "local stratum 10" in conf and "port 1123" in conf and "pool " not in conf


# --- what each AP is told ----------------------------------------------------

def test_ap_plan() -> None:
    assert N.ap_plan(NtpSettings()) == ("uci", ["AUTO"])
    assert N.ap_plan(NtpSettings(listen_port=1123)) == ("custom", ["AUTO:1123"])
    assert N.ap_plan(NtpSettings(advertise_host="192.168.0.3", advertise_port=1123)) == ("custom", ["192.168.0.3:1123"])
    assert N.ap_plan(NtpSettings(listen_port=1123, advertise_port=123)) == ("uci", ["AUTO"])
    assert N.ap_plan(NtpSettings(advertise_host="fd00::3", advertise_port=1123)) == ("custom", ["[fd00::3]:1123"])
    assert N.ap_plan(NtpSettings(mode="local")) == ("uci", ["AUTO"])
    assert N.ap_plan(NtpSettings(mode="external", servers=["10.0.0.1", "ntp.lan:123"])) == ("uci", ["10.0.0.1", "ntp.lan"])
    assert N.ap_plan(NtpSettings(mode="external", servers=["10.0.0.1:1123"])) == ("custom", ["10.0.0.1:1123"])
    assert N.ap_plan(NtpSettings(mode="external")) is None
    assert N.ap_plan(NtpSettings(mode="off")) is None


def test_ntp_due() -> None:
    plan, key = ("uci", ["AUTO"]), "k1"
    ok = {"key": key, "ts": 1000, "mode": "uci", "result": "unchanged"}
    assert P._ntp_due(plan, key, None, 1000, False) == plan  # never applied
    assert P._ntp_due(plan, key, ok, 1010, False) is None  # applied recently
    assert P._ntp_due(plan, key, ok, 1000 + P.NTP_RECHECK_SECS, False) == plan  # hourly recheck
    assert P._ntp_due(plan, key, ok, 1010, True) == plan  # AP came back
    assert P._ntp_due(plan, "k2", ok, 1010, False) == plan  # settings or script changed
    bad = {**ok, "result": "unreachable"}
    assert P._ntp_due(plan, key, bad, 1010, False) is None  # not on every poll
    assert P._ntp_due(plan, key, bad, 1000 + P.NTP_RETRY_SECS, False) == plan  # retry later
    # Off: restore defaults once on an AP this controller configured, else nothing.
    assert P._ntp_due(None, None, ok, 1010, False) == ("default", [])
    assert P._ntp_due(None, None, {**ok, "mode": "default", "result": "changed"}, 1010, False) is None
    assert P._ntp_due(None, None, None, 1010, False) is None
    assert P._ntp_due(None, None, {**ok, "result": "unreachable"}, 1010, False) is None


# --- chronyc parsing ---------------------------------------------------------

def test_parse_chronyc() -> None:
    t = N._parse_tracking(
        "C62EFE82,198.46.254.130,3,1796324033.931433716,-0.002149115,0.003261707,0.003261707,0.000,30.302,1000000.000,0.028417334,5.635446548,1.7,Normal\n"
    )
    assert t["synchronised"] is True and t["stratum"] == 3 and t["reference"] == "198.46.254.130"
    assert abs(t["offset"] + 0.002149115) < 1e-9
    unsync = N._parse_tracking("00000000,,0,0.0,0.0,0.0,0.0,0.0,0.0,0.0,1.0,1.0,0.0,Not synchronised")
    assert unsync["synchronised"] is False
    assert N._parse_tracking("") == {}
    s = N._parse_sources("^,*,198.46.254.130,2,6,17,5,-0.0007,0.0024,0.0145\n^,-,45.63.54.13,2,6,17,5,0.0016,0.0016,0.0339\nbad\n")
    assert [x["state"] for x in s] == ["*", "-"] and s[0]["stratum"] == 2


# --- polling applies it ------------------------------------------------------

def _poll(tmp_path: Path, monkeypatch, cfg: RootConfig, setup_out: str = "changed"):
    bundle = tmp_path / "bundle"
    bundle.mkdir(exist_ok=True)
    (bundle / "apcontroller-agent").write_text("#!/bin/sh\n")
    (bundle / "apctl-ntp-setup").write_text("#!/bin/sh\necho changed\n")
    state = tmp_path / "state"
    cmds: list[str] = []
    uploads: list[list[str]] = []

    async def fake_scp(local, remote_path, *, user, host, port, use_key, keyfile, password, cfg=None):
        uploads.append([Path(p).name for p in local])
        return 0, "", ""

    async def fake_ssh(remote_cmd, *, user, host, port, use_key, keyfile, password, cfg=None):
        cmds.append(remote_cmd)
        if "apctl-ntp-setup" in remote_cmd:
            return 0, setup_out + "\n", ""
        return 0, json.dumps({"hostname": "ap"}), ""

    monkeypatch.setattr(P, "scp_upload", fake_scp)
    monkeypatch.setattr(P, "ssh_exec", fake_ssh)
    asyncio.run(P.poll_all(cfg, bundle_path=bundle, state_dir=state, ssh_cfg=SshConfig()))
    return state, cmds, uploads


def test_poll_applies_ntp_once_then_rechecks_hourly(tmp_path: Path, monkeypatch) -> None:
    h = Host(id="ap1", ipaddr="10.0.0.1", username="root")
    cfg = RootConfig(hosts=[h])
    state, cmds, uploads = _poll(tmp_path, monkeypatch, cfg)
    assert "apctl-ntp-setup" in uploads[0]
    assert cmds[-1] == "sh /tmp/apctl-ntp-setup uci AUTO"
    rec = json.loads((state / "10.0.0.1-ap1.ntp").read_text())
    assert rec["result"] == "changed" and rec["mode"] == "uci"

    # Next poll: nothing to do.
    _, cmds2, _ = _poll(tmp_path, monkeypatch, cfg)
    assert not any("apctl-ntp-setup" in c for c in cmds2)

    # Status shows it.
    p = build_host_payload(h, state_dir=state, include_secrets=False)
    assert p["ntp"]["result"] == "changed" and p["ntp"]["mode"] == "uci"


def test_poll_records_unreachable_and_retries(tmp_path: Path, monkeypatch) -> None:
    cfg = RootConfig(hosts=[Host(id="ap1", ipaddr="10.0.0.1", username="root")], ntp=NtpSettings(listen_port=1123))
    state, cmds, _ = _poll(tmp_path, monkeypatch, cfg, setup_out="unreachable 10.0.0.9:1123")
    assert cmds[-1] == "sh /tmp/apctl-ntp-setup custom AUTO:1123"
    rec_path = state / "10.0.0.1-ap1.ntp"
    assert json.loads(rec_path.read_text())["result"] == "unreachable"
    _, cmds2, _ = _poll(tmp_path, monkeypatch, cfg, setup_out="changed")
    assert not any("apctl-ntp-setup" in c for c in cmds2)  # too soon
    rec = json.loads(rec_path.read_text())
    rec["ts"] -= P.NTP_RETRY_SECS
    rec_path.write_text(json.dumps(rec))
    _, cmds3, _ = _poll(tmp_path, monkeypatch, cfg, setup_out="changed")
    assert any("apctl-ntp-setup" in c for c in cmds3)


def test_poll_off_leaves_unmanaged_aps_alone(tmp_path: Path, monkeypatch) -> None:
    cfg = RootConfig(hosts=[Host(id="ap1", ipaddr="10.0.0.1", username="root")], ntp=NtpSettings(mode="off"))
    state, cmds, _ = _poll(tmp_path, monkeypatch, cfg)
    assert not any("apctl-ntp-setup" in c for c in cmds)
    assert not (state / "10.0.0.1-ap1.ntp").exists()


def test_status_clock_offset(tmp_path: Path) -> None:
    h = Host(id="ap1", ipaddr="10.0.0.1")
    (tmp_path / "10.0.0.1-ap1").write_text(json.dumps({"format": 4, "clock_offset": -29258.3}))
    assert build_host_payload(h, state_dir=tmp_path, include_secrets=False)["clock_offset"] == -29258.3


def test_collect_reports_clock_offset() -> None:
    from apctl import collect

    raw = {
        "format": 4,
        "clock": {"realtime": 1000.0, "monotonic": 50.0},
        "end": 50.5,
        "sections": [],
    }
    # AP wall clock at end of output = 1000.5; received at 1100.5 -> 100 s behind.
    assert collect.normalize(raw, 1100.5)["clock_offset"] == -100.0


def test_clock_offset_never_negative_zero(tmp_path: Path) -> None:
    import math

    h = Host(id="ap1", ipaddr="10.0.0.1")
    (tmp_path / "10.0.0.1-ap1").write_text(json.dumps({"format": 4, "clock_offset": -0.04}))
    off = build_host_payload(h, state_dir=tmp_path, include_secrets=False)["clock_offset"]
    assert off == 0.0 and math.copysign(1, off) == 1.0
