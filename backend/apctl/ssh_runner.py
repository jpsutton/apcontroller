from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Sequence

DEFAULT_CONNECT_TIMEOUT = 8
DEFAULT_TIMEOUT = 60.0


@dataclass(frozen=True)
class SshConfig:
    """Per-connection SSH policy threaded from Settings by the callers.

    ``strict`` selects the host-key policy: ``accept-new`` (TOFU, the default)
    pins each AP's key in ``known_hosts`` on first contact and refuses a later
    mismatch (MITM); ``yes`` is fully strict; ``no`` disables verification
    (documented lab opt-out only).
    """

    strict: str = "accept-new"
    known_hosts: Path | None = None
    connect_timeout: int = DEFAULT_CONNECT_TIMEOUT
    timeout: float = DEFAULT_TIMEOUT
    # Directory for OpenSSH connection-sharing sockets. When set, every ssh/scp
    # to an AP reuses an open connection to it (normally the status stream)
    # instead of logging in again; None disables sharing.
    control_dir: Path | None = None


# Unix socket paths are limited to 108 bytes. The socket is ControlPath (dir +
# "/" + 40 hex digits of %C), first created with a 17-character temporary
# suffix: the directory must fit in what is left.
_MAX_CONTROL_DIR = 48


def _prepare_known_hosts(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.touch(mode=0o600)
    else:
        try:
            path.chmod(0o600)
        except OSError:
            pass


def _hostkey_opts(cfg: SshConfig) -> list[str]:
    if cfg.strict == "no":
        return ["-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null"]
    mode = "yes" if cfg.strict == "yes" else "accept-new"
    opts = ["-o", f"StrictHostKeyChecking={mode}", "-o", "GlobalKnownHostsFile=/dev/null"]
    if cfg.known_hosts is not None:
        _prepare_known_hosts(cfg.known_hosts)
        opts += ["-o", f"UserKnownHostsFile={os.fspath(cfg.known_hosts)}"]
    return opts


def _control_opts(cfg: SshConfig, *, master: bool = False) -> list[str]:
    d = cfg.control_dir
    if d is None or len(os.fspath(d)) > _MAX_CONTROL_DIR:
        return []
    try:
        d.mkdir(parents=True, exist_ok=True)
        d.chmod(0o700)
    except OSError:
        return []
    # Only the long-lived status stream opens a shared connection (``master``).
    # Everything else (deploys, flashes, scripts, one-shot polls) uses it when
    # it exists and otherwise connects on its own: a short command must never
    # become the master, because with ControlPersist=no the master process
    # lives until every session sharing it has ended.
    mode = "auto" if master else "no"
    return ["-o", f"ControlMaster={mode}", "-o", f"ControlPath={os.fspath(d)}/%C", "-o", "ControlPersist=no"]


def _common_opts(cfg: SshConfig, *, master: bool = False) -> list[str]:
    return [
        *_hostkey_opts(cfg),
        "-o",
        f"ConnectTimeout={cfg.connect_timeout}",
        "-o",
        "BatchMode=no",
        *_control_opts(cfg, master=master),
    ]


async def run_cmd(
    args: Sequence[str],
    *,
    cwd: Path | None = None,
    timeout: float | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *args,
        cwd=os.fspath(cwd) if cwd else None,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=dict(env) if env is not None else None,
    )
    try:
        out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        await proc.wait()
        return 124, "", f"command timed out after {timeout}s"
    return proc.returncode or 0, out_b.decode(errors="replace"), err_b.decode(errors="replace")


def _sshpass_env(password: str) -> dict[str, str]:
    # sshpass -e reads the password from SSHPASS instead of argv, so it never
    # appears in the host process table.
    return {**os.environ, "SSHPASS": password}


async def scp_upload(
    local: Path | Sequence[Path],
    remote_path: str,
    *,
    user: str,
    host: str,
    port: int,
    use_key: bool,
    keyfile: Path | None,
    password: str,
    cfg: SshConfig | None = None,
) -> tuple[int, str, str]:
    """Upload ``local`` to ``user@host:remote_path``.

    ``local`` may be several files, uploaded in one connection; ``remote_path``
    must then be a directory (e.g. ``/tmp/``) and each file keeps its name.

    ``user``/``host`` are model-validated (no leading '-', no metachars) before
    reaching here, so they cannot be reparsed as scp options.
    """
    cfg = cfg or SshConfig()
    dest = f"{user}@{host}:{remote_path}"
    if isinstance(local, (str, os.PathLike)):
        sources = [os.fspath(local)]
    else:
        sources = [os.fspath(x) for x in local]
    if use_key and keyfile and keyfile.is_file():
        args = [
            "scp",
            "-O",
            "-i",
            os.fspath(keyfile),
            *_common_opts(cfg),
            "-P",
            str(port),
            "--",
            *sources,
            dest,
        ]
        return await run_cmd(args, timeout=cfg.timeout)
    args = [
        "sshpass",
        "-e",
        "scp",
        "-O",
        *_common_opts(cfg),
        "-P",
        str(port),
        "--",
        *sources,
        dest,
    ]
    return await run_cmd(args, timeout=cfg.timeout, env=_sshpass_env(password))


def ssh_args(
    remote_cmd: str,
    *,
    user: str,
    host: str,
    port: int,
    use_key: bool,
    keyfile: Path | None,
    password: str,
    cfg: SshConfig | None = None,
    extra_opts: Sequence[str] = (),
    master: bool = False,
) -> tuple[list[str], dict[str, str] | None]:
    """argv and environment for running ``remote_cmd`` on ``host`` as ``user``.

    Uses ``-l <user> <host>`` (not a ``user@host`` token) and validated inputs so
    a stray '-' can never be parsed as an ssh option on the controller.
    """
    cfg = cfg or SshConfig()
    base = ["ssh", "-q", *_common_opts(cfg, master=master), *extra_opts, "-p", str(port), "-l", user, host, remote_cmd]
    if use_key and keyfile and keyfile.is_file():
        return [base[0], base[1], "-i", os.fspath(keyfile), *base[2:]], None
    return ["sshpass", "-e", *base], _sshpass_env(password)


async def ssh_exec(
    remote_cmd: str,
    *,
    user: str,
    host: str,
    port: int,
    use_key: bool,
    keyfile: Path | None,
    password: str,
    cfg: SshConfig | None = None,
) -> tuple[int, str, str]:
    """Run ``remote_cmd`` on ``host`` as ``user`` and collect its output."""
    cfg = cfg or SshConfig()
    args, env = ssh_args(
        remote_cmd, user=user, host=host, port=port, use_key=use_key, keyfile=keyfile, password=password, cfg=cfg
    )
    return await run_cmd(args, timeout=cfg.timeout, env=env)
