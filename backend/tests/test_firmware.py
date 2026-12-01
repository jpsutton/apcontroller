import asyncio
import hashlib
import json
from pathlib import Path

import pytest

import apctl.firmware_service as F
from apctl.models import Host
from apctl.ssh_runner import SshConfig

BOARD = {"board_name": "tplink,eap613-v1", "model": "TP-Link EAP613 v1", "release": {"version": "25.12.4"}}


def _build(tmp_path: Path, data: bytes = b"image-bytes") -> tuple[Path, str]:
    name = "openwrt-apctl-sysupgrade.bin"
    (tmp_path / name).write_bytes(data)
    sha = hashlib.sha256(data).hexdigest()
    manifest = {
        "version": "25.12.4-apctl.1",
        "release": "25.12.4",
        "images": [{"file": name, "sha256": sha, "size": len(data), "boards": ["tplink,eap613-v1"]}],
    }
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    return tmp_path, sha


def _inspect_out(board: dict = BOARD, marker: str = "") -> str:
    return json.dumps(board) + "\n---apctl-image---\n" + marker


def test_manifest_and_board_lookup(tmp_path: Path) -> None:
    d, sha = _build(tmp_path)
    images = F.load_manifest(d)
    assert images[0].sha256 == sha
    assert F.image_for_board(images, "tplink,eap613-v1") is images[0]
    assert F.image_for_board(images, "other,board") is None


def test_manifest_rejects_path_outside_dir(tmp_path: Path) -> None:
    (tmp_path / "manifest.json").write_text(
        json.dumps({"version": "x", "images": [{"file": "../evil.bin", "sha256": "0" * 64, "boards": []}]})
    )
    with pytest.raises(F.FirmwareError):
        F.load_manifest(tmp_path)


def test_parse_inspect_stock_and_managed() -> None:
    stock = F.parse_inspect_output(_inspect_out())
    assert stock.board_name == "tplink,eap613-v1"
    assert stock.release == "25.12.4"
    assert stock.managed_version is None

    managed = F.parse_inspect_output(
        _inspect_out(marker="APCTL_IMAGE_VERSION='25.12.4-apctl.1'\nAPCTL_OPENWRT_RELEASE='25.12.4'\n")
    )
    assert managed.managed_version == "25.12.4-apctl.1"


class FakeAP:
    """Records commands; answers like an OpenWrt AP."""

    def __init__(self, board: dict = BOARD, remote_sha: str | None = None, test_rc: int = 0):
        self.board = board
        self.remote_sha = remote_sha
        self.test_rc = test_rc
        self.cmds: list[str] = []
        self.uploads: list[str] = []

    async def scp(self, local, remote_path, *, user, host, port, use_key, keyfile, password, cfg=None):
        self.uploads.append(remote_path)
        if self.remote_sha is None:
            self.remote_sha = hashlib.sha256(Path(local).read_bytes()).hexdigest()
        return 0, "", ""

    async def ssh(self, remote_cmd, *, user, host, port, use_key, keyfile, password, cfg=None):
        self.cmds.append(remote_cmd)
        if remote_cmd.startswith("ubus call system board"):
            return 0, _inspect_out(self.board), ""
        if remote_cmd.startswith("sha256sum"):
            return 0, f"{self.remote_sha}  {F.REMOTE_IMAGE}\n", ""
        if remote_cmd.startswith("sysupgrade -T"):
            return self.test_rc, "Image check failed" if self.test_rc else "", ""
        return 0, "", ""

    @property
    def launched(self) -> bool:
        return any("setsid" in c for c in self.cmds)


def _run_flash(tmp_path: Path, monkeypatch, ap: FakeAP) -> str:
    monkeypatch.setattr(F, "scp_upload", ap.scp)
    monkeypatch.setattr(F, "ssh_exec", ap.ssh)
    d, _ = _build(tmp_path)
    image = F.load_manifest(d)[0]
    host = Host(id="host1", name="AP1", ipaddr="192.168.1.2", password="pw")
    return asyncio.run(F.flash_host(host, image, ssh_cfg=SshConfig()))


def test_flash_happy_path(tmp_path: Path, monkeypatch) -> None:
    ap = FakeAP()
    out = _run_flash(tmp_path, monkeypatch, ap)
    assert ap.uploads == [F.REMOTE_IMAGE]
    assert any(c.startswith("sysupgrade -T") for c in ap.cmds)
    assert ap.launched
    assert "25.12.4-apctl.1" in out


def test_flash_refuses_other_board_before_upload(tmp_path: Path, monkeypatch) -> None:
    ap = FakeAP(board={**BOARD, "board_name": "other,board"})
    with pytest.raises(F.FirmwareError, match="Board mismatch"):
        _run_flash(tmp_path, monkeypatch, ap)
    assert ap.uploads == []
    assert not ap.launched


def test_flash_stops_on_remote_checksum_mismatch(tmp_path: Path, monkeypatch) -> None:
    ap = FakeAP(remote_sha="0" * 64)
    with pytest.raises(F.FirmwareError, match="checksum"):
        _run_flash(tmp_path, monkeypatch, ap)
    assert not any(c.startswith("sysupgrade") for c in ap.cmds)
    assert not ap.launched


def test_flash_stops_when_sysupgrade_test_fails(tmp_path: Path, monkeypatch) -> None:
    ap = FakeAP(test_rc=1)
    with pytest.raises(F.FirmwareError, match="rejected"):
        _run_flash(tmp_path, monkeypatch, ap)
    assert not ap.launched


def test_flash_refuses_tampered_local_image(tmp_path: Path, monkeypatch) -> None:
    ap = FakeAP()
    monkeypatch.setattr(F, "scp_upload", ap.scp)
    monkeypatch.setattr(F, "ssh_exec", ap.ssh)
    d, _ = _build(tmp_path)
    image = F.load_manifest(d)[0]
    image.path.write_bytes(b"tampered")
    host = Host(id="host1", ipaddr="192.168.1.2")
    with pytest.raises(F.FirmwareError, match="manifest sha256"):
        asyncio.run(F.flash_host(host, image, ssh_cfg=SshConfig()))
    assert ap.cmds == [] and ap.uploads == []
