"""Radio management: scans, channel/power plans, their application, and
802.11k neighbour reports.

``RfManager`` owns the controller side:

- ``scan``      runs ``apctl-rfscan.uc`` on the APs (one at a time) and keeps
                each AP's parsed report in ``<state_dir>/rf/<host>.json``;
- ``make_plan`` turns the reports and the live status into a channel plan
                (and a transmit power plan when that is on);
- ``apply``     moves the radios with ``apctl-radio``, one radio at a time;
- ``tick``      runs every minute: keeps neighbour reports in step, notices
                radios that left their planned channel (radar), and in the
                maintenance window scans, plans and (mode auto) applies.

State that must survive a restart (last plan, the day of the last window run,
radar blocks, the channel each radio was given) is in ``<state_dir>/rf/state.json``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import shlex
import time
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

from apctl import rf
from apctl.channel_plan import keep_current, plan_channels, plan_power
from apctl.models import Host, RootConfig
from apctl.poll_service import ssh_kw
from apctl.rf_channels import centre_channel, centre_freq, freq_of, overlap, sec_offset, span_of, subchannels
from apctl.ssh_runner import SshConfig, scp_upload, ssh_exec
from apctl.status_service import cached_status

log = logging.getLogger("apctl.rf")

RFSCAN = "apctl-rfscan.uc"
RADIO = "apctl-radio"
SCAN_TIMEOUT = 90.0
APPLY_TIMEOUT = 240.0
MAX_REPORT_BYTES = 2 * 1024 * 1024
# A radio that left its planned channel this long after being moved, onto a
# channel nobody planned, is taken to have met radar (DFS) or a manual change.
DRIFT_GRACE_SECS = 300
RADAR_BLOCK_SECS = 24 * 3600
# A move onto a DFS channel waits for the radar check (up to 10 minutes on
# weather-radar channels) before the radio shows the new channel.
DFS_GRACE_SECS = 900
# Do not push the same neighbour list to the same BSS more often than this.
NR_REPUSH_SECS = 600


def _in_window(start: str, end: str, now: time.struct_time) -> bool:
    cur = now.tm_hour * 60 + now.tm_min
    s = int(start[:2]) * 60 + int(start[3:])
    e = int(end[:2]) * 60 + int(end[3:])
    if s == e:
        return False
    return s <= cur < e if s < e else cur >= s or cur < e


class RfManager:
    def __init__(
        self,
        *,
        bundle_path: Path,
        state_dir: Path,
        ssh_cfg: SshConfig,
        event: Callable[..., None] | None = None,
    ) -> None:
        self.bundle_path = bundle_path
        self.dir = state_dir / "rf"
        self.state_dir = state_dir
        self.ssh_cfg = ssh_cfg
        self.event = event or (lambda *a, **k: None)
        self.lock = asyncio.Lock()
        self.activity = ""

    # -- storage ----------------------------------------------------------------

    def _write(self, path: Path, data: Any) -> None:
        for d in (self.dir, path.parent):
            d.mkdir(parents=True, exist_ok=True)
            try:
                d.chmod(0o700)
            except OSError:
                pass
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
        tmp.chmod(0o600)
        tmp.replace(path)

    def _read(self, path: Path) -> Any:
        try:
            return json.loads(path.read_bytes()[:MAX_REPORT_BYTES])
        except (OSError, ValueError, RecursionError):
            return None

    def state(self) -> dict[str, Any]:
        s = self._read(self.dir / "state.json")
        return s if isinstance(s, dict) else {}

    def save_state(self, s: dict[str, Any]) -> None:
        self._write(self.dir / "state.json", s)

    def _report_path(self, host_id: str) -> Path:
        return self.dir / "reports" / f"{host_id}.json"

    def report(self, host_id: str) -> dict[str, Any] | None:
        r = self._read(self._report_path(host_id))
        return r if isinstance(r, dict) else None

    def reports(self, cfg: RootConfig) -> dict[str, dict[str, Any]]:
        return {h.id: r for h in cfg.hosts if (r := self.report(h.id))}

    def statuses(self, cfg: RootConfig) -> dict[str, dict[str, Any]]:
        return {h.id: cached_status(h, self.state_dir) for h in cfg.hosts if h.enabled}

    # -- SSH --------------------------------------------------------------------

    async def _run(self, host: Host, script: str, args: list[str], timeout: float) -> tuple[int, str, str]:
        local = self.bundle_path / script
        if not local.is_file():
            return 127, "", f"{script} is missing from the controller bundle"
        cfg = replace(self.ssh_cfg, timeout=timeout)
        rc, _, err = await scp_upload(local, f"/tmp/{script}", cfg=cfg, **ssh_kw(host))
        if rc != 0:
            return rc, "", err or "upload failed"
        runner = "ucode " if script.endswith(".uc") else "sh "
        cmd = runner + shlex.join([f"/tmp/{script}", *args]) + f"; rc=$?; rm -f /tmp/{script}; exit $rc"
        return await ssh_exec(cmd, cfg=cfg, **ssh_kw(host))

    # -- scan -------------------------------------------------------------------

    async def scan(self, cfg: RootConfig, *, trigger: bool, hosts: list[str] | None = None) -> list[dict[str, Any]]:
        """Collect an RF report from each AP; ``trigger`` runs a real scan."""
        results = []
        for h in cfg.hosts:
            if not h.enabled or not h.ipaddr or (hosts and h.id not in hosts):
                continue
            self.activity = f"scanning {h.name or h.id}"
            rc, out, err = await self._run(h, RFSCAN, ["scan" if trigger else "info"], SCAN_TIMEOUT)
            row: dict[str, Any] = {"host": h.id, "ok": False}
            if rc == 0:
                try:
                    doc = json.loads(out[:MAX_REPORT_BYTES])
                except (ValueError, RecursionError):
                    doc = None
                rep = rf.parse_report(doc, time.time())
                if rep is not None:
                    self._write(self._report_path(h.id), rep)
                    row["ok"] = True
                    row["errors"] = [
                        f"{b}: {r['scan_error']}" for b, r in rep["radios"].items() if r.get("scan_error")
                    ]
                else:
                    row["error"] = "unreadable scan output"
            else:
                row["error"] = (err or out).strip()[:200] or f"exit {rc}"
            results.append(row)
        self.activity = ""
        s = self.state()
        s["last_scan"] = {"at": int(time.time()), "triggered": trigger, "results": results}
        self.save_state(s)
        return results

    # -- planning ---------------------------------------------------------------

    def _blocked(self, s: dict[str, Any], now: float) -> dict[str, list[int]]:
        out: dict[str, list[int]] = {}
        for key, chans in (s.get("radar") or {}).items():
            live = [int(ch) for ch, until in chans.items() if until > now]
            if live:
                out[key] = live
        return out

    def inputs(self, cfg: RootConfig) -> rf.Inputs:
        return rf.build_inputs(
            cfg, self.reports(cfg), self.statuses(cfg), blocked=self._blocked(self.state(), time.time())
        )

    def make_plan(self, cfg: RootConfig) -> dict[str, Any]:
        """Compute (and store) a channel plan, plus power when that is on."""
        inp = self.inputs(cfg)
        # Bands do not interfere with each other, so each is planned, and
        # judged against the improvement threshold, on its own: a big gain on
        # one band must not carry a marginal move on another.
        bands: dict[str, dict[str, Any]] = {}
        assignment: dict[str, int] = {}
        changes: list[dict[str, Any]] = []
        proposed: list[dict[str, Any]] = []
        for band in sorted({r.band for r in inp.plan_radios}):
            p = plan_channels([r for r in inp.plan_radios if r.band == band], inp.weights)
            held = keep_current(p, cfg.rf.min_improvement_pct)
            bands[band] = {
                "cost_current": p.cost_current,
                "cost_planned": p.cost_planned,
                "improvement_pct": p.improvement_pct,
                "hold": held,
                "proposed": len(p.changes),
            }
            proposed += p.changes
            if not held:
                changes += p.changes
                assignment.update(p.assignment)
        currents = [b["cost_current"] for b in bands.values()]
        cost_current = round(sum(currents), 2) if currents and None not in currents else None
        cost_planned = round(sum(
            b["cost_current"] if b["hold"] and b["cost_current"] is not None else b["cost_planned"]
            for b in bands.values()
        ), 2)
        hold = bool(proposed) and not changes
        power: dict[str, int] = {}
        if cfg.rf.tx_power_control:
            power = plan_power(rf.power_inputs(inp, min_dbm=cfg.rf.tx_min_dbm), target_dbm=cfg.rf.tx_target_dbm)
        # Radios that still share spectrum with a loud neighbour after the plan.
        final = {k: v.channel for k, v in inp.radios.items()}
        final.update(assignment)
        conflicts = []
        for (a, b), lvl in inp.heard.items():
            va, vb = inp.radios[a], inp.radios[b]
            if a > b or lvl <= -75 or not final.get(a) or not final.get(b):
                continue
            if overlap(span_of(va.band, final[a], va.plan_width), span_of(vb.band, final[b], vb.plan_width)) > 0:
                conflicts.append({"a": a, "b": b, "band": va.band, "channels": [final[a], final[b]], "rssi": lvl})
        out = {
            "at": int(time.time()),
            "changes": changes,
            "proposed": proposed,
            "power": power,
            "cost_current": cost_current,
            "cost_planned": cost_planned,
            "improvement_pct": (
                round(100 * (cost_current - cost_planned) / cost_current, 1) if cost_current else 0.0
            ),
            "hold": hold,
            "bands": bands,
            "conflicts": conflicts,
            "applied_at": 0,
        }
        s = self.state()
        s["plan"] = out
        self.save_state(s)
        return out

    # -- applying ---------------------------------------------------------------

    def _radio_args(self, band: str, channel: int, width: int, txpower: int, dfs: bool) -> list[str]:
        c = centre_channel(band, channel, width) or channel
        return [
            band, str(channel), str(freq_of(band, channel)), str(width),
            str(centre_freq(band, c)), str(sec_offset(band, channel, width)), str(txpower), "1" if dfs else "0",
        ]

    @staticmethod
    def _apply_order(moves: dict[str, dict[str, int]], inp: rf.Inputs) -> list[str]:
        """Radio keys in the order to move them: per AP, restarts first.

        A live switch (CSA) changes the channel in UCI but not in netifd's
        copy of the config, so a later ``wifi reload`` on the same AP (which
        a DFS target or a width change needs) would restart that radio too.
        Doing the restarting moves first avoids the extra outage.
        """
        def restarts(key: str) -> bool:
            v = inp.radios.get(key)
            if v is None:
                return False
            ch = moves[key].get("channel", v.channel)
            dfs = any(sub in v.dfs for sub in subchannels(v.band, ch, v.plan_width))
            return dfs or bool(v.width and v.plan_width != v.width)

        return sorted(moves, key=lambda k: (k.split("/")[0], not restarts(k), k))

    async def apply(self, cfg: RootConfig, plan: dict[str, Any] | None = None, *, reason: str = "manual") -> list[dict[str, Any]]:
        """Move radios to a stored plan's channels and powers, one at a time."""
        s = self.state()
        plan = plan or s.get("plan") or {}
        inp = self.inputs(cfg)
        hosts = {h.id: h for h in cfg.hosts}
        moves: dict[str, dict[str, int]] = {}
        for c in plan.get("changes", []):
            moves.setdefault(c["key"], {})["channel"] = int(c["to"])
        for key, dbm in (plan.get("power") or {}).items():
            moves.setdefault(key, {})["txpower"] = int(dbm)
        results = []
        assigned = s.setdefault("assigned", {})
        for key in self._apply_order(moves, inp):
            v = inp.radios.get(key)
            h = hosts.get(key.split("/")[0])
            if v is None or h is None or not h.enabled:
                continue
            m = moves[key]
            ch = m.get("channel", v.channel)
            width = v.plan_width
            # The plan may be old: never move onto a channel the radio may no
            # longer use (radar block, settings changed, regulatory domain).
            if ch != v.channel and ch not in v.candidates:
                results.append({"key": key, "host": h.id, "band": v.band, "from": v.channel, "to": ch,
                                "txpower": m.get("txpower", 0), "ok": False,
                                "message": f"skipped: channel {ch} is no longer allowed; plan again"})
                continue
            dfs = any(sub in v.dfs for sub in subchannels(v.band, ch, width))
            self.activity = f"moving {h.name or h.id} {v.band}"
            rc, out, err = await self._run(
                h, RADIO, self._radio_args(v.band, ch, width, m.get("txpower", 0), dfs), APPLY_TIMEOUT
            )
            msg = (out or err).strip().splitlines()[-1:] or [f"exit {rc}"]
            ok = rc == 0
            row = {"key": key, "host": h.id, "band": v.band, "from": v.channel, "to": ch,
                   "txpower": m.get("txpower", 0), "ok": ok, "message": msg[0][:200]}
            results.append(row)
            if ok:
                assigned[key] = {"channel": ch, "at": int(time.time()), "dfs": dfs}
            what = f"channel {v.channel} -> {ch}" if ch != v.channel else ""
            if m.get("txpower"):
                what += f"{', ' if what else ''}power {v.txpower} -> {m['txpower']} dBm"
            self.event(
                "channel_changed" if ok else "channel_change_failed",
                f"{h.name or h.id} {v.band}: {what} ({reason}): {row['message']}",
                host=h.id, severity="info" if ok else "warning",
                data={k: row[k] for k in ("band", "from", "to", "txpower")},
            )
        self.activity = ""
        s = self.state()
        s["assigned"] = {**s.get("assigned", {}), **assigned}
        if s.get("plan"):
            s["plan"]["applied_at"] = int(time.time())
            s["plan"]["results"] = results
        self.save_state(s)
        return results

    # -- periodic work ------------------------------------------------------------

    def check_drift(self, cfg: RootConfig, now: float | None = None) -> None:
        """Note radios that left their assigned channel (radar on DFS)."""
        now = now if now is not None else time.time()
        s = self.state()
        assigned = s.get("assigned") or {}
        if not assigned:
            return
        inp = self.inputs(cfg)
        changed = False
        for key, a in list(assigned.items()):
            v = inp.radios.get(key)
            grace = DFS_GRACE_SECS if a.get("dfs") else DRIFT_GRACE_SECS
            if v is None or not v.channel or now - a.get("at", 0) < grace:
                continue
            want = int(a.get("channel", 0))
            if want and v.channel != want:
                dfs = any(sub in v.dfs for sub in subchannels(v.band, want, v.plan_width or 20))
                if dfs:
                    s.setdefault("radar", {}).setdefault(key, {})[str(want)] = now + RADAR_BLOCK_SECS
                    self.event(
                        "radar_fallback",
                        f"{v.host} {v.band} left DFS channel {want} for {v.channel} (radar); "
                        f"channel {want} is avoided for 24 hours",
                        host=v.host, severity="warning", data={"band": v.band, "from": want, "to": v.channel},
                    )
                assigned[key] = {"channel": v.channel, "at": int(now)}
                changed = True
        if changed:
            s["assigned"] = assigned
            self.save_state(s)

    def neighbor_updates(self, cfg: RootConfig) -> dict[str, list[tuple[str, list[list[str]]]]]:
        """Per host, the (ifname, list) pairs whose neighbour report must change.

        Every BSS of an SSID gets the entries of all other managed BSSes of
        that SSID (other APs, and this AP's other bands). Steered SSIDs are
        left to usteer, which keeps their lists itself.
        """
        if not cfg.rf.neighbor_reports:
            return {}
        steered = {w.ssid for w in cfg.wifis if w.steering}
        statuses = self.statuses(cfg)
        entries: dict[str, list[list[str]]] = {}
        for st in statuses.values():
            for row in (st.get("bss") or {}).values():
                if isinstance(row, dict) and row.get("own") and row.get("ssid") not in steered:
                    entries.setdefault(row["ssid"], []).append(row["own"])
        out: dict[str, list[tuple[str, list[list[str]]]]] = {}
        for hid, st in statuses.items():
            for ifname, row in (st.get("bss") or {}).items():
                if not isinstance(row, dict) or not row.get("own") or row.get("ssid") in steered:
                    continue
                want = sorted(e for e in entries.get(row["ssid"], []) if e[0] != row["own"][0])
                have = sorted(row.get("list") or [])
                if want != have:
                    out.setdefault(hid, []).append((ifname, want))
        return out

    async def sync_neighbors(self, cfg: RootConfig, now: float | None = None) -> int:
        now = now if now is not None else time.time()
        s = self.state()
        pushed = s.get("nr_pushed") or {}
        hosts = {h.id: h for h in cfg.hosts}
        count = 0
        for hid, updates in self.neighbor_updates(cfg).items():
            h = hosts.get(hid)
            if h is None or not h.enabled:
                continue
            cmds = []
            sent: dict[str, dict[str, Any]] = {}
            for ifname, lst in updates:
                digest = hashlib.sha256(json.dumps(lst).encode()).hexdigest()[:16]
                prev = pushed.get(f"{hid}/{ifname}") or {}
                if prev.get("hash") == digest and now - prev.get("at", 0) < NR_REPUSH_SECS:
                    continue
                sent[f"{hid}/{ifname}"] = {"hash": digest, "at": int(now)}
                body = json.dumps({"list": lst}, separators=(",", ":"))
                cmds.append(f"ubus call {shlex.quote('hostapd.' + ifname)} rrm_nr_set {shlex.quote(body)}")
            if not cmds:
                continue
            rc, _, err = await ssh_exec("; ".join(cmds), cfg=self.ssh_cfg, **ssh_kw(h))
            if rc != 0:
                log.warning("neighbour reports on %s: %s", hid, err.strip()[:200])
                continue
            pushed.update(sent)
            count += len(cmds)
        if count:
            s = self.state()
            s["nr_pushed"] = pushed
            self.save_state(s)
        return count

    async def window_run(self, cfg: RootConfig) -> dict[str, Any]:
        """Maintenance window job: scan, plan and (mode auto) apply."""
        await self.scan(cfg, trigger=True)
        plan = self.make_plan(cfg)
        applied: list[dict[str, Any]] = []
        if cfg.rf.mode == "auto" and (plan["changes"] or plan["power"]):
            applied = await self.apply(cfg, plan, reason="automatic plan")
        n = len(plan["proposed"])
        if not n and not applied:
            return plan
        per_band = "; ".join(
            f"{b} {d['cost_current']} -> {d['cost_planned']}"
            + (" (held: below threshold)" if d["hold"] else "")
            for b, d in plan["bands"].items() if d["proposed"]
        )
        self.event(
            "rf_plan",
            f"Channel plan: {n} change{'s' if n != 1 else ''} proposed ({per_band})"
            + (f"; applied {sum(r['ok'] for r in applied)}/{len(applied)}" if applied else ""),
            data={
                "proposed": [f"{c['key']} {c['from']}->{c['to']}" for c in plan["proposed"]][:16],
                "applied": [f"{r['key']} {'ok' if r['ok'] else 'failed'}" for r in applied][:16],
                "bands": plan["bands"],
            },
        )
        return plan

    async def tick(self, cfg: RootConfig, now: float | None = None) -> None:
        now = now if now is not None else time.time()
        if self.lock.locked():
            return
        async with self.lock:
            try:
                await self.sync_neighbors(cfg, now)
            except Exception:
                log.exception("neighbour report sync failed")
            if cfg.rf.mode == "off":
                return
            self.check_drift(cfg, now)
            lt = time.localtime(now)
            today = time.strftime("%Y-%m-%d", lt)
            s = self.state()
            if _in_window(cfg.rf.window_start, cfg.rf.window_end, lt) and s.get("window_day") != today:
                s["window_day"] = today
                self.save_state(s)
                await self.window_run(cfg)

    # -- overview for the API -----------------------------------------------------

    def overview(self, cfg: RootConfig) -> dict[str, Any]:
        s = self.state()
        inp = self.inputs(cfg)
        names = {h.id: h.name or h.id for h in cfg.hosts}
        plan = s.get("plan") or None
        planned = {c["key"]: c["to"] for c in (plan or {}).get("proposed", [])}
        power = (plan or {}).get("power") or {}
        radios = []
        for key in sorted(inp.radios):
            v = inp.radios[key]
            radios.append({
                "key": key, "host": v.host, "name": names.get(v.host, v.host), "band": v.band,
                "enabled": v.enabled, "channel": v.channel, "width": v.width, "plan_width": v.plan_width,
                "txpower": v.txpower, "max_dbm": v.max_dbm, "busy": v.busy, "clients": v.clients,
                "pinned": v.pinned, "fixed_txpower": v.fixed_txpower, "candidates": v.candidates,
                "htmode": v.htmode, "country": v.country, "scanned_at": v.scanned_at,
                "planned": planned.get(key), "planned_txpower": power.get(key),
            })
        neighbours = []
        done = set()
        for (a, b), lvl in sorted(inp.heard.items()):
            pair = tuple(sorted((a, b)))
            if pair in done:
                continue
            done.add(pair)
            neighbours.append({
                "a": pair[0], "b": pair[1], "band": inp.radios[pair[0]].band,
                "rssi_ab": inp.heard.get((pair[0], pair[1])), "rssi_ba": inp.heard.get((pair[1], pair[0])),
            })
        foreign = {
            k: sorted(v, key=lambda f: -f["signal"])[:12] for k, v in inp.foreign.items()
        }
        return {
            "radios": radios,
            "neighbors": neighbours,
            "foreign": foreign,
            "plan": plan,
            "last_scan": s.get("last_scan"),
            "window_day": s.get("window_day"),
            "radar": self._blocked(s, time.time()),
            "busy": self.lock.locked(),
            "activity": self.activity,
        }
