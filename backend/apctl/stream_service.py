"""Streamed AP status: one long-lived SSH session per AP.

Instead of logging in to every AP each poll interval, the controller keeps one
SSH session per AP open. Over it the collector (``apctl-collect.uc stream N``)
writes a snapshot every N seconds, one JSON document per line, which goes
through the same parsing and storage as a poll. The session is also an
OpenSSH shared connection, so deploys, flashes, scripts and NTP changes run
over it without logging in again.

Per AP a worker:
- uploads the bundle and starts the stream (one login);
- stores each snapshot; no snapshot within ``3 x interval + 30 s`` or a
  broken connection marks the AP unreachable at once;
- reconnects with backoff (2 s after a clean end, then 5 s ... 5 min);
- falls back to timed polling for an AP that cannot stream (no ucode: the
  legacy agent), trying the stream again hourly.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from apctl import poll_service as P
from apctl.models import Host, RootConfig
from apctl.ssh_runner import SshConfig, scp_upload, ssh_args

log = logging.getLogger("apctl.stream")

BACKOFF = (5, 10, 30, 60, 120, 300)
RECONNECT_AFTER_CLEAN_END = 2
STREAM_RETRY_SECS = 3600  # while polling an AP that could not stream
SSH_CONNECTION_ERROR = 255  # ssh's exit status for connection failures

# ServerAlive: notice a vanished AP (power cut, cable) within ~45 s even
# between snapshots.
STREAM_SSH_OPTS = ("-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3")


def stream_cmd(interval: int) -> str:
    # exec: the collector replaces the login shell, so closing the session
    # reaches it directly (HUP, or a failed write).
    return f"exec ucode /tmp/{P.COLLECTOR} stream {int(interval)}"


def host_signature(h: Host, interval: int) -> tuple:
    """A worker restarts when any of this changes."""
    return (h.ipaddr, h.port, h.username, h.password, h.usekeyfile, h.keyfile, interval)


@dataclass
class _Ctx:
    bundle_path: Path
    state_dir: Path
    ssh_cfg: SshConfig
    telemetry: Any = field(default=None)


class StreamWorker:
    def __init__(self, host: Host, manager: StreamManager, interval: int) -> None:
        self.host = host
        self.manager = manager
        self.interval = interval
        self.polling = False  # this AP cannot stream: poll it instead
        self.task: asyncio.Task | None = None

    # -- helpers -------------------------------------------------------------

    @property
    def ctx(self) -> _Ctx:
        return self.manager.ctx

    def _fail(self, error: str) -> None:
        with contextlib.suppress(OSError):
            P._record_poll(
                self.ctx.state_dir, self.host, time.time(), False, error[:200], telemetry=self.ctx.telemetry
            )

    async def _ntp(self, reconnected: bool) -> None:
        plan, key = P.ntp_plan_for(self.manager.cfg, self.ctx.bundle_path)
        await P.maybe_apply_ntp(
            self.host,
            basepath=self.ctx.state_dir,
            ssh_cfg=self.ctx.ssh_cfg,
            ntp_plan=plan,
            ntp_key=key,
            reconnected=reconnected,
        )

    # -- main loop -----------------------------------------------------------

    async def run(self) -> None:
        attempt = 0
        last_stream_try = 0.0
        while True:
            if self.polling and time.monotonic() - last_stream_try < STREAM_RETRY_SECS:
                await self._poll_once()
                await asyncio.sleep(self._poll_period())
                continue
            last_stream_try = time.monotonic()
            got, clean = await self._stream_once()
            if self.polling:  # _stream_once already polled once
                await asyncio.sleep(self._poll_period())
                continue
            if got:
                attempt = 0
                if clean:
                    await asyncio.sleep(RECONNECT_AFTER_CLEAN_END)
                    continue
            await asyncio.sleep(BACKOFF[min(attempt, len(BACKOFF) - 1)])
            attempt += 1

    def stall_timeout(self) -> float:
        """Seconds without a snapshot before the AP counts as unreachable."""
        return self.interval * 3 + 30

    def _poll_period(self) -> float:
        # A collector-capable AP that cannot stream is polled at the stream
        # interval; a legacy-agent AP at the configured poll interval.
        if self.manager.legacy.get(self.host.id):
            return max(60, int(self.manager.cfg.global_.interval) * 60)
        return self.interval

    async def _poll_once(self) -> dict | None:
        plan, key = P.ntp_plan_for(self.manager.cfg, self.ctx.bundle_path)
        try:
            status = await asyncio.wait_for(
                P.poll_host(
                    self.host,
                    basepath=self.ctx.state_dir,
                    agent_paths=P.bundle_files(self.ctx.bundle_path),
                    ssh_cfg=self.ctx.ssh_cfg,
                    ntp_plan=plan,
                    ntp_key=key,
                    telemetry=self.ctx.telemetry,
                ),
                timeout=P._per_host_timeout(self.ctx.ssh_cfg),
            )
        except asyncio.TimeoutError:
            self._fail("poll timed out")
            return None
        except OSError as e:
            self._fail(f"poll error: {e}")
            return None
        if status is not None:
            self.manager.legacy[self.host.id] = status.get("format") != 4
        return status

    async def _stream_once(self) -> tuple[bool, bool]:
        """One session. Returns (got any snapshot, ended cleanly)."""
        ctx = self.ctx
        kw = P.ssh_kw(self.host)
        try:
            files = P.bundle_files(ctx.bundle_path)
        except FileNotFoundError as e:
            self._fail(str(e))
            return False, False
        if not any(f.name == P.COLLECTOR for f in files):
            self.polling = True
            return False, False
        prev = P._read_json(P.poll_state_path(ctx.state_dir, self.host))
        rc, _, err = await scp_upload(files, "/tmp/", cfg=ctx.ssh_cfg, **kw)
        if rc != 0:
            self._fail(f"agent upload failed (exit {rc})")
            return False, False

        args, env = ssh_args(
            stream_cmd(self.interval), cfg=ctx.ssh_cfg, extra_opts=STREAM_SSH_OPTS, master=True, **kw
        )
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            limit=P.MAX_AGENT_BYTES + 1,
            # Own process group: stopping kills sshpass *and* ssh.
            start_new_session=True,
        )
        assert proc.stdout is not None and proc.stderr is not None
        n = 0
        failure = ""
        try:
            while True:
                try:
                    line = await asyncio.wait_for(proc.stdout.readline(), timeout=self.stall_timeout())
                except asyncio.TimeoutError:
                    failure = f"no update for {int(self.stall_timeout())} s"
                    break
                except (ValueError, asyncio.LimitOverrunError):
                    failure = "update larger than the size limit"
                    break
                if not line:
                    break  # session ended
                now = time.time()
                status = P.store_output(
                    self.host, line.decode("utf-8", "replace"), basepath=ctx.state_dir, started=now,
                    received_at=now, telemetry=ctx.telemetry,
                )
                if status is None:
                    continue  # store_output recorded the failure; keep reading
                n += 1
                # Cheap unless due (plan change, reconnect, hourly, retry).
                await self._ntp(reconnected=n == 1 and bool(prev) and prev.get("ok") is False)
        finally:
            await _terminate(proc)
        rc = proc.returncode
        if n == 0 and not failure:
            stderr = (await proc.stderr.read(400)).decode("utf-8", "replace").strip()
            if rc == SSH_CONNECTION_ERROR:
                self._fail(f"connection failed{': ' + stderr if stderr else ''}")
                return False, False
            # Logged in but could not stream (e.g. no ucode): poll instead.
            log.info("%s: cannot stream (exit %s), polling instead", self.host.id, rc)
            self.polling = True
            status = await self._poll_once()
            return status is not None, False
        if failure:
            self._fail(failure)
            return n > 0, False
        if rc not in (0, None):
            self._fail(f"connection lost (exit {rc})")
            return n > 0, False
        return n > 0, True


async def _terminate(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, sig)
        try:
            await asyncio.wait_for(proc.wait(), 3)
            return
        except asyncio.TimeoutError:
            continue


class StreamManager:
    """One StreamWorker per enabled AP, kept in line with the config."""

    def __init__(
        self, *, bundle_path: Path, state_dir: Path, ssh_cfg: SshConfig, telemetry: Any = None
    ) -> None:
        self.ctx = _Ctx(bundle_path, state_dir, ssh_cfg, telemetry)
        self.cfg = RootConfig()
        self.workers: dict[str, tuple[tuple, StreamWorker]] = {}
        self.legacy: dict[str, bool] = {}

    def reconcile(self, cfg: RootConfig) -> None:
        self.cfg = cfg
        interval = int(cfg.global_.stream_interval)
        want = {
            h.id: (h, host_signature(h, interval))
            for h in cfg.hosts
            if h.enabled and h.ipaddr and h.username
        }
        for hid in list(self.workers):
            sig, w = self.workers[hid]
            if hid not in want or want[hid][1] != sig:
                self._stop(hid)
        for hid, (h, sig) in want.items():
            if hid not in self.workers:
                w = StreamWorker(h, self, interval)
                w.task = asyncio.create_task(w.run(), name=f"stream-{hid}")
                self.workers[hid] = (sig, w)

    def _stop(self, hid: str) -> None:
        _, w = self.workers.pop(hid)
        if w.task:
            w.task.cancel()

    async def stop_all(self) -> None:
        tasks = [w.task for _, w in self.workers.values() if w.task]
        for hid in list(self.workers):
            self._stop(hid)
        for t in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t

