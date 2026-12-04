"""Alert rules: turn controller events and conditions into notifications.

Two sources feed alerts:

- events from Telemetry (AP reboot, failed deploy or flash, new client,
  NTP failure) fire immediately, one notification per event subject to the
  rule's cooldown;
- conditions checked periodically (``check``): an AP offline longer than the
  rule's threshold, an AP flapping (N down-transitions in an hour), and AP
  clock skew. A condition that clears sends one "resolved" notice.

Channels are webhook, ntfy and email. Sends run off the event loop with a
timeout and retries; a failed send is recorded as an event (which never
triggers another alert), so a broken webhook cannot nest alerts.
"""

from __future__ import annotations

import asyncio
import json
import logging
import smtplib
import time
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from email.message import EmailMessage
from typing import Any

from apctl.history import History
from apctl.models import AlertRule, AlertsSettings, RootConfig
from apctl.status_service import build_status
from apctl.telemetry import Telemetry

log = logging.getLogger("apctl.alerts")

# Events produced by the alert path itself: never alert on them.
BOOKKEEPING = {"alert_sent", "alert_failed"}
FLAP_WINDOW = 3600
CHECK_INTERVAL = 15


@dataclass
class Alert:
    kind: str
    title: str
    message: str
    host: str = ""
    mac: str = ""
    severity: str = "warning"
    resolved: bool = False
    data: dict[str, Any] = field(default_factory=dict)


def _dur(secs: int) -> str:
    secs = max(0, int(secs))
    if secs >= 3600:
        return f"{secs // 3600} h {(secs % 3600) // 60} m"
    if secs >= 60:
        return f"{secs // 60} m"
    return f"{secs} s"


class Notifier:
    """Sends an alert to each requested channel, with retries."""

    def __init__(self, *, timeout: float = 10.0, retries: int = 3) -> None:
        self.timeout = timeout
        self.retries = retries

    async def send(self, cfg: AlertsSettings, alert: Alert, channels: list[str]) -> tuple[list[str], list[str]]:
        ok: list[str] = []
        failed: list[str] = []
        for ch in channels:
            for attempt in range(self.retries):
                try:
                    await self._one(cfg, ch, alert)
                    ok.append(ch)
                    break
                except Exception as e:  # any channel error is retried, then reported
                    if attempt == self.retries - 1:
                        failed.append(ch)
                        log.warning("alert %s via %s failed: %s", alert.kind, ch, e)
                    else:
                        await asyncio.sleep(0.5 * (attempt + 1))
        return ok, failed

    async def _one(self, cfg: AlertsSettings, channel: str, alert: Alert) -> None:
        if channel == "webhook":
            await asyncio.to_thread(self._webhook, cfg, alert)
        elif channel == "ntfy":
            await asyncio.to_thread(self._ntfy, cfg, alert)
        elif channel == "email":
            await asyncio.to_thread(self._email, cfg, alert)
        else:
            raise ValueError(f"unknown channel {channel}")

    def _post(self, url: str, body: bytes, headers: dict[str, str]) -> None:
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            if r.status >= 400:
                raise OSError(f"HTTP {r.status}")

    def _webhook(self, cfg: AlertsSettings, alert: Alert) -> None:
        url = cfg.webhook.url
        if not url:
            raise ValueError("webhook URL is not configured")
        headers = {"Content-Type": "application/json", "User-Agent": "apcontroller"}
        if ":" in cfg.webhook.header:
            name, _, value = cfg.webhook.header.partition(":")
            headers[name.strip()] = value.strip()
        body = json.dumps(
            {
                "title": alert.title,
                "message": alert.message,
                "kind": alert.kind,
                "host": alert.host,
                "mac": alert.mac,
                "severity": alert.severity,
                "resolved": alert.resolved,
                "ts": int(time.time()),
                "data": alert.data,
            }
        ).encode("utf-8")
        self._post(url, body, headers)

    def _ntfy(self, cfg: AlertsSettings, alert: Alert) -> None:
        n = cfg.ntfy
        if not n.topic:
            raise ValueError("ntfy topic is not configured")
        headers = {
            "Title": alert.title,
            "Tags": "white_check_mark" if alert.resolved else "warning",
        }
        if n.token:
            headers["Authorization"] = f"Bearer {n.token}"
        self._post(f"{n.url.rstrip('/')}/{n.topic}", alert.message.encode("utf-8"), headers)

    def _email(self, cfg: AlertsSettings, alert: Alert) -> None:
        e = cfg.email
        if not e.host or not e.to:
            raise ValueError("SMTP host or recipients are not configured")
        msg = EmailMessage()
        msg["Subject"] = alert.title
        msg["From"] = e.from_addr or e.username or "apcontroller@localhost"
        msg["To"] = ", ".join(e.to)
        msg.set_content(alert.message)
        with smtplib.SMTP(e.host, e.port, timeout=self.timeout) as smtp:
            if e.starttls:
                smtp.starttls()
            if e.username:
                smtp.login(e.username, e.password)
            smtp.send_message(msg)


class AlertManager:
    """Evaluates rules against events and conditions, and sends notifications."""

    def __init__(
        self,
        telemetry: Telemetry,
        cfg_getter: Callable[[], RootConfig],
        history: History,
        state_dir: Any,
        *,
        notifier: Notifier | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.telemetry = telemetry
        self.cfg_getter = cfg_getter
        self.history = history
        self.state_dir = state_dir
        self.notifier = notifier or Notifier()
        self.clock = clock
        self._active: dict[str, int] = {}
        self._sent: dict[str, int] = {}
        self._tasks: set[asyncio.Task] = set()
        self.pending: list[tuple[Alert, list[str]]] = []

    # -- dispatch ------------------------------------------------------------

    def _fire(self, key: str, alert: Alert, rule: AlertRule, now: int) -> None:
        if alert.resolved:
            if key not in self._active:
                return
            self._active.pop(key, None)
            self._sent.pop(key, None)
        else:
            last = self._sent.get(key)
            if key in self._active and last is not None and now - last < rule.cooldown:
                return
            self._active[key] = now
            self._sent[key] = now
        channels = list(rule.channels)
        if not channels:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self.pending.append((alert, channels))
            return
        task = loop.create_task(self.deliver(alert, channels))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def deliver(self, alert: Alert, channels: list[str]) -> None:
        cfg = self.cfg_getter().alerts
        ok, failed = await self.notifier.send(cfg, alert, channels)
        if ok:
            self.telemetry.event(
                "alert_sent", f"{alert.kind} notification sent via {', '.join(ok)}",
                host=alert.host, mac=alert.mac,
            )
        if failed:
            self.telemetry.event(
                "alert_failed", f"{alert.kind} notification failed via {', '.join(failed)}",
                host=alert.host, mac=alert.mac, severity="warning",
            )

    async def flush(self) -> None:
        """Wait for in-flight notifications (tests and shutdown)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    # -- events ---------------------------------------------------------------

    def on_event(self, record: dict[str, Any]) -> None:
        kind = record.get("kind", "")
        if kind in BOOKKEEPING:
            return
        cfg = self.cfg_getter().alerts
        rule = cfg.rules.get(kind)
        if not cfg.enabled or rule is None or not rule.enabled:
            return
        alert = Alert(
            kind,
            f"AP Controller: {kind.replace('_', ' ')}",
            record.get("message") or kind,
            host=record.get("host", ""),
            mac=record.get("mac", ""),
            severity=record.get("severity", "warning"),
            data=record.get("data") or {},
        )
        self._fire(f"{kind}:{alert.host or alert.mac}", alert, rule, int(self.clock()))

    # -- conditions -----------------------------------------------------------

    async def check(self, now: int | None = None) -> None:
        cfg = self.cfg_getter()
        alerts = cfg.alerts
        if not alerts.enabled:
            return
        now = int(now if now is not None else self.clock())
        hosts = {h.id: h for h in cfg.hosts}

        def name(hid: str) -> str:
            h = hosts.get(hid)
            return (h.name or h.id) if h else hid

        states = self.history.ap_state()

        rule = alerts.rules["ap_offline"]
        if rule.enabled:
            for hid, st in states.items():
                key = f"ap_offline:{hid}"
                offline = not st["up"] and now - int(st["since"]) >= rule.threshold * 60
                if offline:
                    self._fire(
                        key,
                        Alert(
                            "ap_offline", f"AP Controller: {name(hid)} offline",
                            f"{name(hid)} has been unreachable for {_dur(now - int(st['since']))}",
                            host=hid, severity="warning",
                        ),
                        rule, now,
                    )
                else:
                    self._fire(
                        key,
                        Alert(
                            "ap_offline", f"AP Controller: {name(hid)} back online",
                            f"{name(hid)} is reachable again", host=hid,
                            severity="info", resolved=True,
                        ),
                        rule, now,
                    )

        rule = alerts.rules["ap_flapping"]
        if rule.enabled:
            counts: dict[str, int] = {}
            for e in self.history.events(since=now - FLAP_WINDOW, kind="ap_down", limit=2000):
                if e["host"]:
                    counts[e["host"]] = counts.get(e["host"], 0) + 1
            for hid, n in counts.items():
                key = f"ap_flapping:{hid}"
                if n >= max(1, rule.threshold):
                    self._fire(
                        key,
                        Alert(
                            "ap_flapping", f"AP Controller: {name(hid)} flapping",
                            f"{name(hid)} went down {n} times in the last hour",
                            host=hid, severity="warning",
                        ),
                        rule, now,
                    )
                else:
                    self._fire(
                        key,
                        Alert("ap_flapping", f"AP Controller: {name(hid)} stable", f"{name(hid)} stopped flapping",
                              host=hid, severity="info", resolved=True),
                        rule, now,
                    )

        rule = alerts.rules["clock_skew"]
        if rule.enabled:
            threshold = max(1, rule.threshold)
            for h in build_status(cfg, state_dir=self.state_dir)["hosts"]:
                off = h.get("clock_offset")
                key = f"clock_skew:{h['section']}"
                if isinstance(off, (int, float)) and abs(off) >= threshold:
                    self._fire(
                        key,
                        Alert(
                            "clock_skew", f"AP Controller: {name(h['section'])} clock skewed",
                            f"{name(h['section'])} clock is {_dur(int(abs(off)))} off the controller's",
                            host=h["section"], severity="warning",
                        ),
                        rule, now,
                    )
                else:
                    self._fire(
                        key,
                        Alert("clock_skew", f"AP Controller: {name(h['section'])} clock in sync",
                              f"{name(h['section'])} clock is back within {threshold} s", host=h["section"],
                              severity="info", resolved=True),
                        rule, now,
                    )
