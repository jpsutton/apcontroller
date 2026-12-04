import json
from pathlib import Path

from fastapi.testclient import TestClient

from apctl.deploy_service import build_deploy_document
from apctl.main import create_app
from apctl.metrics import _esc, render_metrics
from apctl.models import (
    ApSyslog,
    Group,
    Host,
    ObservabilitySettings,
    RootConfig,
    Wifi,
)
from apctl.settings import Settings


def _state(tmp_path: Path, host: Host, status: dict, poll_ok: bool = True) -> None:
    (tmp_path / f"{host.ipaddr}-{host.id}").write_text(json.dumps(status))
    (tmp_path / f"{host.ipaddr}-{host.id}.poll").write_text(
        json.dumps({"ts": 1, "ok": poll_ok, "error": "" if poll_ok else "timeout"})
    )


def test_render_metrics(tmp_path: Path) -> None:
    h = Host(id="ap1", ipaddr="10.0.0.1", name='hall "main"')
    _state(
        tmp_path,
        h,
        {
            "load": "0.5 0.4 0.3",
            "uptime": 100,
            "clientslist5g": [
                {"mac": "aa:bb:cc:00:00:01", "signal": -55, "rx": 1, "tx": 2, "last_seen": 5},
                {"mac": "aa:bb:cc:00:00:02", "signal": "x", "rx": -1, "tx": 3},
            ],
            "netdev": {"uplink": {"rx": 10, "tx": 20}},
            "radios": {"5g": {"busy": 20, "noise": -90}, "2g": {"busy": 120, "noise": -80}},
        },
    )
    text = render_metrics(RootConfig(hosts=[h]), tmp_path, include_clients=True)
    assert 'apctl_ap_up{host="ap1",name="hall \\"main\\""} 1' in text
    assert 'apctl_ap_clients{host="ap1",band="5g"} 2' in text
    assert 'apctl_ap_load1{host="ap1",name="hall \\"main\\""} 0.5' in text
    assert 'apctl_ap_uptime_seconds{host="ap1",name="hall \\"main\\""} 100' in text
    assert 'apctl_ap_rx_bytes_total{host="ap1",name="hall \\"main\\""} 10' in text
    assert 'apctl_radio_busy_ratio{host="ap1",band="5g"} 20' in text
    assert "band=\"2g\"} 120" not in text  # busy > 100 is dropped
    assert 'apctl_radio_noise_dbm{host="ap1",band="2g"} -80' in text
    assert 'apctl_client_signal_dbm{host="ap1",mac="aa:bb:cc:00:00:01"} -55' in text
    assert "mac=\"aa:bb:cc:00:00:02\"} -" not in text  # non-numeric signal dropped
    assert text.count("# TYPE") == text.count("# HELP")


def test_per_client_series_off_by_default(tmp_path: Path) -> None:
    h = Host(id="ap1", ipaddr="10.0.0.1")
    _state(tmp_path, h, {"clientslist2g": [{"mac": "aa:bb:cc:00:00:01", "signal": -50}]})
    assert "apctl_client_signal_dbm" not in render_metrics(RootConfig(hosts=[h]), tmp_path)


def test_render_metrics_handles_bad_status(tmp_path: Path) -> None:
    h = Host(id="ap1", ipaddr="10.0.0.1")
    (tmp_path / "10.0.0.1-ap1").write_text("{not json")
    text = render_metrics(RootConfig(hosts=[h]), tmp_path)
    assert 'apctl_ap_up{host="ap1",name="ap1"} 0' in text
    assert 'apctl_ap_clients{host="ap1",band="2g"} 0' in text


def test_disabled_host_has_no_series(tmp_path: Path) -> None:
    h = Host(id="ap1", ipaddr="10.0.0.1", enabled=False)
    assert render_metrics(RootConfig(hosts=[h]), tmp_path) == ""


def test_esc() -> None:
    assert _esc('a"b\\c\nd') == 'a\\"b\\\\c\\nd'


def test_metrics_auth(tmp_path: Path) -> None:
    cfgp = tmp_path / "config.json"
    cfgp.write_text("{}")
    s = Settings(config_path=cfgp, bundle_path=tmp_path / "bundle", api_key="k", metrics_token="t")
    (s.bundle_path / "scripts").mkdir(parents=True)
    c = TestClient(create_app(s))
    assert c.get("/metrics").status_code == 401
    assert c.get("/metrics", headers={"X-API-Key": "k"}).status_code == 200
    assert c.get("/metrics", headers={"Authorization": "Bearer t"}).status_code == 200
    assert c.get("/metrics", headers={"Authorization": "Bearer x"}).status_code == 401


def test_metrics_open_when_unconfigured(tmp_path: Path) -> None:
    cfgp = tmp_path / "config.json"
    cfgp.write_text("{}")
    s = Settings(config_path=cfgp, bundle_path=tmp_path / "bundle")
    (s.bundle_path / "scripts").mkdir(parents=True)
    assert TestClient(create_app(s)).get("/metrics").status_code == 200


def test_ap_syslog_in_deploy_document() -> None:
    cfg = RootConfig(
        hosts=[Host(id="ap1", ipaddr="10.0.0.1")],
        wifis=[Wifi(id="w1", ssid="net")],
        groups=[Group(id="g1", host=["ap1"], wifi=["w1"])],
        observability=ObservabilitySettings(ap_syslog=ApSyslog(host="10.0.0.9", port=5514, proto="tcp")),
    )
    doc = build_deploy_document(cfg, cfg.groups[0], cfg.hosts[0])
    assert (doc["log_ip"], doc["log_port"], doc["log_proto"]) == ("10.0.0.9", 5514, "tcp")
    plain = build_deploy_document(RootConfig(groups=cfg.groups, wifis=cfg.wifis, hosts=cfg.hosts), cfg.groups[0], cfg.hosts[0])
    assert plain["log_ip"] == ""
