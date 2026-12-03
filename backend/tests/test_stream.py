import asyncio
import json
import sys
from pathlib import Path

import pytest

import apctl.poll_service as P
import apctl.stream_service as S
from apctl.models import GlobalSection, Host, RootConfig
from apctl.ssh_runner import SshConfig, _common_opts, ssh_args

FIXTURE = (Path(__file__).parent / "fixtures" / "collect-ap02.json").read_text()
ONE_LINE = json.dumps(json.loads(FIXTURE))  # one document per line, as streamed


def _bundle(tmp_path: Path, collector: bool = True) -> Path:
    b = tmp_path / "bundle"
    b.mkdir(exist_ok=True)
    (b / "apcontroller-agent").write_text("#!/bin/sh\n")
    if collector:
        (b / "apctl-collect.uc").write_text("// collector\n")
    return b


def _fake_stream(monkeypatch, script: str, calls: dict) -> None:
    """Replace the SSH stream with a local Python process running ``script``."""

    async def fake_scp(local, remote_path, *, user, host, port, use_key, keyfile, password, cfg=None):
        calls.setdefault("uploads", []).append([Path(p).name for p in local])
        return 0, "", ""

    def fake_ssh_args(remote_cmd, **kw):
        calls.setdefault("cmds", []).append((remote_cmd, kw.get("master"), tuple(kw.get("extra_opts", ()))))
        return [sys.executable, "-c", script], None

    monkeypatch.setattr(S, "scp_upload", fake_scp)
    monkeypatch.setattr(S, "ssh_args", fake_ssh_args)


def _worker(tmp_path: Path, collector: bool = True) -> S.StreamWorker:
    h = Host(id="ap2", ipaddr="10.0.0.2", username="root")
    m = S.StreamManager(bundle_path=_bundle(tmp_path, collector), state_dir=tmp_path / "state", ssh_cfg=SshConfig())
    (tmp_path / "state").mkdir(exist_ok=True)
    m.cfg = RootConfig(hosts=[h])
    return S.StreamWorker(h, m, interval=30)


def test_stream_stores_each_snapshot(tmp_path: Path, monkeypatch) -> None:
    calls: dict = {}
    script = f"import sys\nline = {ONE_LINE!r}\nfor _ in range(3):\n    print(line, flush=True)\n"
    _fake_stream(monkeypatch, script, calls)
    ntp_calls = []

    async def fake_ntp(host, **kw):
        ntp_calls.append(kw["reconnected"])

    monkeypatch.setattr(P, "maybe_apply_ntp", fake_ntp)
    w = _worker(tmp_path)
    got, clean = asyncio.run(w._stream_once())
    assert (got, clean) == (True, True)
    remote, master, opts = calls["cmds"][0]
    assert remote == "exec ucode /tmp/apctl-collect.uc stream 30"
    assert master is True and "ServerAliveInterval=15" in opts
    state = tmp_path / "state"
    cached = json.loads((state / "10.0.0.2-ap2").read_text())
    assert cached["format"] == 4 and len(cached["clientslist5g"]) == 1
    assert json.loads((state / "10.0.0.2-ap2.poll").read_text())["ok"] is True
    assert ntp_calls == [False, False, False]


def test_stream_stall_marks_unreachable(tmp_path: Path, monkeypatch) -> None:
    calls: dict = {}
    script = f"import time\nprint({ONE_LINE!r}, flush=True)\ntime.sleep(30)\n"
    _fake_stream(monkeypatch, script, calls)
    monkeypatch.setattr(P, "maybe_apply_ntp", lambda *a, **k: asyncio.sleep(0))
    w = _worker(tmp_path)
    monkeypatch.setattr(w, "stall_timeout", lambda: 1.0)
    got, clean = asyncio.run(asyncio.wait_for(w._stream_once(), 10))
    assert (got, clean) == (True, False)
    rec = json.loads((tmp_path / "state" / "10.0.0.2-ap2.poll").read_text())
    assert rec["ok"] is False and "no update" in rec["error"]


def test_stream_connection_failure(tmp_path: Path, monkeypatch) -> None:
    calls: dict = {}
    _fake_stream(monkeypatch, "import sys\nsys.stderr.write('Connection refused')\nsys.exit(255)\n", calls)
    w = _worker(tmp_path)
    got, clean = asyncio.run(w._stream_once())
    assert (got, clean) == (False, False) and not w.polling
    rec = json.loads((tmp_path / "state" / "10.0.0.2-ap2.poll").read_text())
    assert rec["ok"] is False and "Connection refused" in rec["error"]


def test_ap_that_cannot_stream_is_polled(tmp_path: Path, monkeypatch) -> None:
    calls: dict = {}
    _fake_stream(monkeypatch, "import sys\nsys.stderr.write('ucode: not found')\nsys.exit(127)\n", calls)
    polled = []

    async def fake_poll_host(host, **kw):
        polled.append(host.id)
        return {"hostname": "legacy"}  # legacy agent output (no format)

    monkeypatch.setattr(P, "poll_host", fake_poll_host)
    w = _worker(tmp_path)
    got, _ = asyncio.run(w._stream_once())
    assert got and w.polling and polled == ["ap2"]
    assert w.manager.legacy["ap2"] is True
    # Legacy APs are polled at the (minutes) poll interval.
    assert w._poll_period() == 5 * 60


def test_garbage_lines_do_not_end_the_stream(tmp_path: Path, monkeypatch) -> None:
    calls: dict = {}
    script = f"print('not json', flush=True)\nprint({ONE_LINE!r}, flush=True)\n"
    _fake_stream(monkeypatch, script, calls)
    monkeypatch.setattr(P, "maybe_apply_ntp", lambda *a, **k: asyncio.sleep(0))
    w = _worker(tmp_path)
    got, clean = asyncio.run(w._stream_once())
    assert got and clean
    assert json.loads((tmp_path / "state" / "10.0.0.2-ap2.poll").read_text())["ok"] is True


def test_manager_reconcile(tmp_path: Path, monkeypatch) -> None:
    started = []

    async def fake_run(self):
        started.append(self.host.id)
        await asyncio.sleep(3600)

    monkeypatch.setattr(S.StreamWorker, "run", fake_run)

    async def go():
        m = S.StreamManager(bundle_path=_bundle(tmp_path), state_dir=tmp_path / "state", ssh_cfg=SshConfig())
        a = Host(id="a", ipaddr="10.0.0.1", username="root")
        b = Host(id="b", ipaddr="10.0.0.2", username="root")
        off = Host(id="c", ipaddr="10.0.0.3", username="root", enabled=False)
        m.reconcile(RootConfig(hosts=[a, b, off]))
        await asyncio.sleep(0)
        assert set(m.workers) == {"a", "b"}
        first_b = m.workers["b"][1]
        # Changing b's address restarts only b; removing a stops it.
        m.reconcile(RootConfig(hosts=[b.model_copy(update={"ipaddr": "10.0.0.9"})]))
        await asyncio.sleep(0)
        assert set(m.workers) == {"b"} and m.workers["b"][1] is not first_b
        # A new stream interval restarts every worker.
        m.reconcile(RootConfig(hosts=[b.model_copy(update={"ipaddr": "10.0.0.9"})], **{"global": GlobalSection(stream_interval=10)}))
        assert m.workers["b"][1].interval == 10
        await asyncio.sleep(0)
        await m.stop_all()
        assert m.workers == {}

    asyncio.run(go())
    assert started.count("b") == 3 and started.count("a") == 1


def test_connection_sharing_options(tmp_path: Path) -> None:
    import tempfile

    short = Path(tempfile.mkdtemp(prefix="c", dir="/tmp"))
    cfg = SshConfig(control_dir=short / "ssh")
    joined = " ".join(_common_opts(cfg))
    assert "ControlMaster=no" in joined and f"ControlPath={short / 'ssh'}/%C" in joined
    args, _ = ssh_args("true", user="root", host="10.0.0.1", port=22, use_key=False, keyfile=None,
                       password="x", cfg=cfg, master=True)
    assert "ControlMaster=auto" in " ".join(args)
    assert (short / "ssh").stat().st_mode & 0o777 == 0o700
    import shutil

    shutil.rmtree(short)
    # Too long for a Unix socket path: sharing is simply off.
    long_cfg = SshConfig(control_dir=tmp_path / ("x" * 80))
    assert "ControlPath" not in " ".join(_common_opts(long_cfg))
    assert "ControlPath" not in " ".join(_common_opts(SshConfig()))
