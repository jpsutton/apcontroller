import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from apctl import collect
from apctl.deploy_service import build_deploy_document
from apctl.main import create_app
from apctl.models import ClientInfo, Group, Host, RateLimit, RootConfig, Wifi
from apctl.settings import Settings

MAC = "aa:bb:cc:00:00:01"
NOW = 1_800_000_000.0


def test_rate_limit_bounds() -> None:
    assert RateLimit().active is False
    assert RateLimit(down_kbps=1000).active is True
    with pytest.raises(ValidationError):
        RateLimit(down_kbps=-1)
    with pytest.raises(ValidationError):
        RateLimit(up_kbps=10**9)


def test_deploy_document_rate_limits() -> None:
    cfg = RootConfig(
        hosts=[Host(id="ap1", ipaddr="10.0.0.1")],
        wifis=[Wifi(id="w1", ssid="net", band=["5g"], rate_limit={"down_kbps": 20000, "up_kbps": 5000})],
        clients=[ClientInfo(mac=MAC, rate_limit={"down_kbps": 1000}), ClientInfo(mac="aa:bb:cc:00:00:02")],
        groups=[Group(id="g1", host=["ap1"], wifi=["w1"])],
    )
    doc = build_deploy_document(cfg, cfg.groups[0], cfg.hosts[0])
    assert doc["wifis"][0]["rate_limit"] == {"down": 20000, "up": 5000}
    assert doc["client_rate_limits"] == [{"mac": MAC, "down": 1000, "up": 0}]


def test_collector_reports_capabilities() -> None:
    raw = {
        "format": 4,
        "clock": {"realtime": 100.0, "monotonic": 10.0},
        "end": 11.0,
        "sections": [{"name": "capabilities", "data": {"tc": True, "cron": "x"}}],
    }
    n = collect.normalize(raw, NOW)
    assert n is not None
    assert n["capabilities"] == {"tc": True, "cron": False}


def test_client_rate_limit_api(tmp_path: Path) -> None:
    cfgp = tmp_path / "config.json"
    cfgp.write_text(json.dumps({"hosts": [], "global": {}}))
    s = Settings(config_path=cfgp, bundle_path=tmp_path / "bundle")
    (s.bundle_path / "scripts").mkdir(parents=True)
    app = create_app(s)
    with TestClient(app) as c:
        r = c.put(f"/api/v1/clients/{MAC}/info", json={"alias": "tv", "rate_limit": {"down_kbps": 4000, "up_kbps": 500}})
        assert r.status_code == 200
        assert r.json()["client"]["rate_limit"] == {"down_kbps": 4000, "up_kbps": 500}
        # A partial update keeps the rate limit.
        r = c.put(f"/api/v1/clients/{MAC}/info", json={"blocked": False})
        assert r.json()["client"]["rate_limit"]["down_kbps"] == 4000
