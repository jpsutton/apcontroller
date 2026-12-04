import asyncio
import json
import smtplib
from pathlib import Path

from apctl.alerts import Alert, AlertManager, Notifier
from apctl.history import History
from apctl.main import _preserve_secrets, _strip_config_secrets
from apctl.models import AlertRule, AlertsSettings, EmailChannel, NtfyChannel, RootConfig, WebhookChannel
from apctl.telemetry import Telemetry


def _telemetry(tmp_path: Path) -> Telemetry:
    return Telemetry(History(tmp_path / "history.db"))


class FakeNotifier(Notifier):
    def __init__(self) -> None:
        super().__init__()
        self.sent: list[Alert] = []

    async def send(self, cfg, alert, channels):  # type: ignore[override]
        self.sent.append(alert)
        return channels, []


def _manager(tmp_path: Path, cfg: RootConfig, clock=lambda: 1000) -> tuple[Telemetry, AlertManager, FakeNotifier]:
    t = _telemetry(tmp_path)
    n = FakeNotifier()
    m = AlertManager(t, lambda: cfg, t.history, tmp_path, notifier=n, clock=clock)
    t.listeners.append(m.on_event)
    return t, m, n


def test_event_alert_and_cooldown(tmp_path: Path) -> None:
    cfg = RootConfig(alerts=AlertsSettings(webhook=WebhookChannel(url="http://example.invalid/hook")))

    async def run() -> None:
        t, m, n = _manager(tmp_path, cfg)
        t.event("ap_reboot", "rebooted", host="ap1")
        await m.flush()
        assert [a.kind for a in n.sent] == ["ap_reboot"]
        t.event("ap_reboot", "again", host="ap1")  # within the cooldown
        await m.flush()
        assert len(n.sent) == 1

    asyncio.run(run())


def test_disabled_rule_and_bookkeeping(tmp_path: Path) -> None:
    cfg = RootConfig(alerts=AlertsSettings(rules={"ap_reboot": AlertRule(enabled=False)}))

    async def run() -> None:
        t, m, n = _manager(tmp_path, cfg)
        t.event("ap_reboot", "rebooted", host="ap1")
        t.event("alert_sent", "not an alert")
        t.event("new_client", "client", mac="aa:bb:cc:00:00:01")
        await m.flush()
        assert n.sent == []

    asyncio.run(run())


def test_offline_condition_and_resolve(tmp_path: Path) -> None:
    cfg = RootConfig(alerts=AlertsSettings(rules={"ap_offline": AlertRule(threshold=5), "ap_flapping": AlertRule(enabled=False), "clock_skew": AlertRule(enabled=False)}))

    async def run() -> None:
        t, m, n = _manager(tmp_path, cfg)
        t.history.set_ap_state("ap1", False, 1000)
        await m.check(now=1200)  # below the 5 minute threshold
        await m.flush()
        assert n.sent == []
        await m.check(now=1400)
        await m.flush()
        assert [a.kind for a in n.sent] == ["ap_offline"] and not n.sent[0].resolved
        t.history.set_ap_state("ap1", True, 1500)
        await m.check(now=1500)
        await m.flush()
        assert n.sent[-1].resolved

    asyncio.run(run())


def test_flapping_counts_down_events(tmp_path: Path) -> None:
    cfg = RootConfig(alerts=AlertsSettings(rules={"ap_flapping": AlertRule(threshold=2), "ap_offline": AlertRule(enabled=False), "clock_skew": AlertRule(enabled=False)}))

    async def run() -> None:
        t, m, n = _manager(tmp_path, cfg)
        for ts in (900, 950):
            t.history.add_event(ts, "ap_down", host="ap1", message="down")
        await m.check(now=1000)
        await m.flush()
        assert [a.kind for a in n.sent] == ["ap_flapping"]

    asyncio.run(run())


def test_webhook_payload_and_header() -> None:
    n = Notifier()
    calls: dict = {}

    def fake_post(url, body, headers):
        calls.update(url=url, body=json.loads(body), headers=headers)

    n._post = fake_post  # type: ignore[method-assign]
    cfg = AlertsSettings(webhook=WebhookChannel(url="http://hook.invalid/x", header="Authorization: Bearer t"))
    asyncio.run(n.send(cfg, Alert("ap_down", "title", "message", host="ap1"), ["webhook"]))
    assert calls["url"] == "http://hook.invalid/x"
    assert calls["headers"]["Authorization"] == "Bearer t"
    assert calls["body"]["kind"] == "ap_down" and calls["body"]["host"] == "ap1"


def test_ntfy_topic_and_token() -> None:
    n = Notifier()
    calls: dict = {}

    def fake_post(url, body, headers):
        calls.update(url=url, body=body, headers=headers)

    n._post = fake_post  # type: ignore[method-assign]
    cfg = AlertsSettings(ntfy=NtfyChannel(url="https://ntfy.sh/", topic="alerts", token="tok"))
    asyncio.run(n.send(cfg, Alert("ap_down", "Title", "Body"), ["ntfy"]))
    assert calls["url"] == "https://ntfy.sh/alerts"
    assert calls["headers"]["Authorization"] == "Bearer tok"
    assert calls["body"] == b"Body"


def test_email_send(monkeypatch) -> None:
    sent: dict = {}

    class FakeSMTP:
        def __init__(self, host, port, timeout=None):
            sent["host"] = host

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def starttls(self):
            sent["tls"] = True

        def login(self, user, password):
            sent["login"] = (user, password)

        def send_message(self, msg):
            sent["subject"] = msg["Subject"]
            sent["to"] = msg["To"]

    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    n = Notifier()
    cfg = AlertsSettings(
        email=EmailChannel(host="mail.invalid", username="u", password="p", to=["a@b.c"], **{"from": "x@y.z"})
    )
    ok, failed = asyncio.run(n.send(cfg, Alert("ap_down", "Subject", "Body"), ["email"]))
    assert ok == ["email"] and failed == []
    assert sent["host"] == "mail.invalid" and sent["tls"] and sent["subject"] == "Subject"


def test_unconfigured_channel_fails() -> None:
    n = Notifier(retries=1)
    ok, failed = asyncio.run(n.send(AlertsSettings(), Alert("ap_down", "t", "m"), ["webhook"]))
    assert ok == [] and failed == ["webhook"]


def test_alert_secrets_stripped_and_preserved() -> None:
    cfg = RootConfig(
        alerts=AlertsSettings(
            webhook=WebhookChannel(url="http://x", header="Authorization: Bearer s"),
            ntfy=NtfyChannel(topic="t", token="tok"),
            email=EmailChannel(password="pw"),
        )
    )
    data = cfg.model_dump(by_alias=True, mode="json")
    stripped = _strip_config_secrets(data)
    assert stripped["alerts"]["webhook"]["header"] == ""
    assert stripped["alerts"]["ntfy"]["token"] == ""
    assert stripped["alerts"]["email"]["password"] == ""
    incoming = RootConfig.model_validate(stripped)
    _preserve_secrets(incoming, cfg)
    assert incoming.alerts.webhook.header == "Authorization: Bearer s"
    assert incoming.alerts.ntfy.token == "tok"
    assert incoming.alerts.email.password == "pw"
