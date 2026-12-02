import asyncio
import contextlib
import json
from pathlib import Path

import apctl.poll_service as P
from apctl.models import Host, RootConfig
from apctl.ssh_runner import SshConfig
from apctl.status_service import build_host_payload


def test_one_hung_host_does_not_wedge_others(tmp_path: Path, monkeypatch):
    """A host whose SSH hangs must not block polling of the others."""
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (bundle / "apcontroller-agent").write_text("#!/bin/sh\n")
    state = tmp_path / "state"

    async def fake_scp(local, remote_path, *, user, host, port, use_key, keyfile, password, cfg=None):
        if host == "10.0.0.1":  # the "dead" host: hang past the per-host timeout
            await asyncio.sleep(30)
        return 0, "", ""

    async def fake_ssh(remote_cmd, *, user, host, port, use_key, keyfile, password, cfg=None):
        return 0, json.dumps({"hostname": host}), ""

    monkeypatch.setattr(P, "scp_upload", fake_scp)
    monkeypatch.setattr(P, "ssh_exec", fake_ssh)

    cfg = RootConfig(
        hosts=[
            Host(id="dead", ipaddr="10.0.0.1", username="root"),
            Host(id="live", ipaddr="10.0.0.2", username="root"),
        ]
    )
    ssh_cfg = SshConfig(timeout=0.2)

    async def go():
        task = asyncio.create_task(
            P.poll_all(cfg, bundle_path=bundle, state_dir=state, ssh_cfg=ssh_cfg)
        )
        # The live host must be polled promptly even while the dead host hangs
        # (concurrent, not serial). Poll for its cache file to appear.
        for _ in range(50):
            if (state / "10.0.0.2-live").is_file():
                break
            await asyncio.sleep(0.1)
        assert (state / "10.0.0.2-live").is_file()
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    asyncio.run(go())


def test_status_survives_hostile_agent_output(tmp_path: Path):
    state = tmp_path / "state"
    state.mkdir()
    h = Host(id="host1", ipaddr="1.2.3.4", enabled=True)
    cache = state / "1.2.3.4-host1"

    for payload in [
        "not json{{{",
        "[" * 20000,  # would RecursionError a naive json.loads
        json.dumps({"clientslist2g": [{"rx": "abc", "tx": None, "signal": "x", "mac": "m"}]}),
        "A" * (2 * 1024 * 1024),  # oversized
    ]:
        cache.write_text(payload)
        p = build_host_payload(h, state_dir=state, include_secrets=False)
        assert p["lastcontact"] >= 0  # never raises / 500s


def _poll_once(tmp_path: Path, monkeypatch, *, scp_rc: int = 0, ssh_rc: int = 0, out: str = "") -> tuple[Host, Path]:
    bundle = tmp_path / "bundle"
    bundle.mkdir(exist_ok=True)
    (bundle / "apcontroller-agent").write_text("#!/bin/sh\n")
    state = tmp_path / "state"

    async def fake_scp(local, remote_path, *, user, host, port, use_key, keyfile, password, cfg=None):
        return scp_rc, "", ""

    async def fake_ssh(remote_cmd, *, user, host, port, use_key, keyfile, password, cfg=None):
        return ssh_rc, out, ""

    monkeypatch.setattr(P, "scp_upload", fake_scp)
    monkeypatch.setattr(P, "ssh_exec", fake_ssh)
    h = Host(id="ap2", ipaddr="10.0.0.2", username="root")
    asyncio.run(P.poll_all(RootConfig(hosts=[h]), bundle_path=bundle, state_dir=state, ssh_cfg=SshConfig()))
    return h, state


AGENT_OK = json.dumps(
    {"hostname": "AP02", "clientslist2g": [{"mac": "aa:bb:cc:dd:ee:ff", "ssid": "Home", "signal": -50}]}
)


def test_failed_poll_marks_unreachable_and_drops_stale_clients(tmp_path: Path, monkeypatch):
    h, state = _poll_once(tmp_path, monkeypatch, out=AGENT_OK)
    p = build_host_payload(h, state_dir=state, include_secrets=False)
    assert p["last_poll_ok"] is True
    assert len(p["clientslist2g"]) == 1

    # Next poll fails (AP rebooting): last good payload is kept on disk, but
    # the status reports the failure and no longer lists its old clients.
    _poll_once(tmp_path, monkeypatch, scp_rc=255)
    p = build_host_payload(h, state_dir=state, include_secrets=False)
    assert p["last_poll_ok"] is False
    assert "upload failed" in p["last_poll_error"]
    assert "clientslist2g" not in p
    assert p["hostname"] == "AP02"  # AP details from the last good poll remain
    assert p["lastcontact"] >= 0

    # Reachability history records the failed sample.
    samples = (state / "10.0.0.2.txt").read_text().split()
    assert samples[-1] == "0"


def test_agent_failure_keeps_last_good_payload(tmp_path: Path, monkeypatch):
    h, state = _poll_once(tmp_path, monkeypatch, out=AGENT_OK)
    _poll_once(tmp_path, monkeypatch, ssh_rc=1, out="")
    assert json.loads((state / "10.0.0.2-ap2").read_text())["hostname"] == "AP02"
    p = build_host_payload(h, state_dir=state, include_secrets=False)
    assert p["last_poll_ok"] is False
    assert "clientslist2g" not in p


def test_status_before_first_poll(tmp_path: Path):
    h = Host(id="ap9", ipaddr="10.0.0.9")
    p = build_host_payload(h, state_dir=tmp_path, include_secrets=False)
    assert p["last_poll_ok"] is None
    assert p["lastcontact"] == -1
