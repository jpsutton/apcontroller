"""Controller-managed firmware: inspect an AP and sysupgrade it to our image.

Images come from ``firmware/build.sh``, whose output directory (pointed to by
``APCTRL_FIRMWARE_DIR``) holds the sysupgrade images and a ``manifest.json``
listing each image's file name, sha256 and supported board names. Each image
carries an ``/etc/apctl-image`` marker so the controller can tell its own
build from a stock OpenWrt install.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, replace
from pathlib import Path

from apctl.models import Host
from apctl.ssh_runner import SshConfig, scp_upload, ssh_exec

REMOTE_IMAGE = "/tmp/apctl-firmware.bin"
# An ~8 MiB image over a slow management link; the default 60 s is too short.
UPLOAD_TIMEOUT_SECS = 300.0

_SEP = "---apctl-image---"
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_FILE_RE = re.compile(r"^[A-Za-z0-9._+-]+\.bin$")
_MARK_RE = re.compile(r"^APCTL_IMAGE_VERSION='([^']*)'$", re.MULTILINE)


class FirmwareError(Exception):
    """A flash/inspect step failed; the message is safe to show to the user."""


@dataclass(frozen=True)
class FirmwareImage:
    version: str
    release: str
    path: Path
    sha256: str
    size: int
    boards: tuple[str, ...]


@dataclass(frozen=True)
class HostFirmware:
    board_name: str
    model: str
    release: str
    managed_version: str | None


def load_manifest(firmware_dir: Path) -> list[FirmwareImage]:
    try:
        raw = json.loads((firmware_dir / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise FirmwareError(f"Cannot read firmware manifest: {e}") from e
    version = str(raw.get("version", ""))
    release = str(raw.get("release", ""))
    images: list[FirmwareImage] = []
    for img in raw.get("images", []):
        name = str(img.get("file", ""))
        sha = str(img.get("sha256", "")).lower()
        # The manifest names a file inside firmware_dir; refuse anything that
        # could point elsewhere.
        if not _FILE_RE.match(name) or not _SHA_RE.match(sha):
            raise FirmwareError("Firmware manifest has an invalid image entry")
        images.append(
            FirmwareImage(
                version=version,
                release=release,
                path=firmware_dir / name,
                sha256=sha,
                size=int(img.get("size", 0)),
                boards=tuple(str(b) for b in img.get("boards", [])),
            )
        )
    return images


def image_for_board(images: list[FirmwareImage], board_name: str) -> FirmwareImage | None:
    return next((i for i in images if board_name in i.boards), None)


def parse_inspect_output(out: str) -> HostFirmware:
    board_part, _, marker_part = out.partition(_SEP)
    try:
        board = json.loads(board_part)
    except ValueError as e:
        raise FirmwareError("AP returned unreadable board info") from e
    if not isinstance(board, dict) or not board.get("board_name"):
        raise FirmwareError("AP returned no board name")
    release = board.get("release") or {}
    m = _MARK_RE.search(marker_part)
    return HostFirmware(
        board_name=str(board["board_name"]),
        model=str(board.get("model", "")),
        release=str(release.get("version", "")) if isinstance(release, dict) else "",
        managed_version=m.group(1) if m else None,
    )


def _ssh_kwargs(host: Host) -> dict:
    return {
        "user": host.username,
        "host": host.ipaddr,
        "port": host.port,
        "use_key": host.usekeyfile,
        "keyfile": Path(host.keyfile) if host.keyfile else None,
        "password": host.password,
    }


async def inspect_host(host: Host, *, ssh_cfg: SshConfig) -> HostFirmware:
    code, out, err = await ssh_exec(
        f"ubus call system board; echo '{_SEP}'; cat /etc/apctl-image 2>/dev/null; true",
        cfg=ssh_cfg,
        **_ssh_kwargs(host),
    )
    if code != 0:
        raise FirmwareError(f"Cannot reach AP over SSH (exit {code})")
    return parse_inspect_output(out)


def _local_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


async def flash_host(
    host: Host,
    image: FirmwareImage,
    *,
    ssh_cfg: SshConfig,
) -> str:
    """Upload ``image`` to ``host``, verify it, and start a detached sysupgrade.

    Settings are kept (plain ``sysupgrade``). Returns once the upgrade has been
    launched; the AP then writes flash and reboots on its own. Every check runs
    before the upgrade starts, so a failure leaves the AP untouched.
    """
    if not image.path.is_file():
        raise FirmwareError(f"Image file missing on controller: {image.path.name}")
    if _local_sha256(image.path) != image.sha256:
        raise FirmwareError("Image on controller does not match its manifest sha256")

    current = await inspect_host(host, ssh_cfg=ssh_cfg)
    if current.board_name not in image.boards:
        raise FirmwareError(
            f"Board mismatch: AP is {current.board_name}, image supports {', '.join(image.boards)}"
        )

    kw = _ssh_kwargs(host)
    code, _, err = await scp_upload(
        image.path,
        REMOTE_IMAGE,
        cfg=replace(ssh_cfg, timeout=max(ssh_cfg.timeout, UPLOAD_TIMEOUT_SECS)),
        **kw,
    )
    if code != 0:
        raise FirmwareError(f"Upload failed (exit {code}): {err.strip()[:200]}")

    code, out, _ = await ssh_exec(f"sha256sum {REMOTE_IMAGE}", cfg=ssh_cfg, **kw)
    remote_sha = out.split()[0].lower() if out.split() else ""
    if code != 0 or remote_sha != image.sha256:
        await ssh_exec(f"rm -f {REMOTE_IMAGE}", cfg=ssh_cfg, **kw)
        raise FirmwareError("Uploaded image checksum does not match; nothing flashed")

    code, out, err = await ssh_exec(f"sysupgrade -T {REMOTE_IMAGE} 2>&1", cfg=ssh_cfg, **kw)
    if code != 0:
        await ssh_exec(f"rm -f {REMOTE_IMAGE}", cfg=ssh_cfg, **kw)
        detail = (out or err).strip()[:300]
        raise FirmwareError(f"sysupgrade rejected the image: {detail}")

    # Detach so the SSH session closes cleanly before sysupgrade kills it.
    launch = (
        f"if command -v setsid >/dev/null 2>&1; then "
        f"setsid sh -c 'sleep 2; sysupgrade {REMOTE_IMAGE}' </dev/null >/dev/null 2>&1 & "
        f"else (sleep 2; sysupgrade {REMOTE_IMAGE}) </dev/null >/dev/null 2>&1 & fi"
    )
    code, _, err = await ssh_exec(launch, cfg=ssh_cfg, **kw)
    if code != 0:
        raise FirmwareError(f"Could not start sysupgrade (exit {code})")
    return (
        f"{host.name or host.id} ({host.ipaddr}): sysupgrade to {image.version} started "
        f"(was {current.managed_version or 'stock ' + current.release}). "
        "The AP reboots in a few minutes with its settings kept.\n"
    )
