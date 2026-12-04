import pytest
from pydantic import ValidationError

from apctl.deploy_service import build_deploy_document
from apctl.models import GlobalSection, Group, Host, RootConfig, ScheduleWindow, Wifi


def test_window_validation() -> None:
    w = ScheduleWindow(days=[5, 1, 1], start="08:00", end="18:00")
    assert w.days == [1, 5]
    with pytest.raises(ValidationError):
        ScheduleWindow(start="8:00")
    with pytest.raises(ValidationError):
        ScheduleWindow(start="24:00")
    with pytest.raises(ValidationError):
        ScheduleWindow(start="18:00", end="08:00")  # no overnight windows
    with pytest.raises(ValidationError):
        ScheduleWindow(start="08:00", end="08:00")
    with pytest.raises(ValidationError):
        ScheduleWindow(days=[])
    with pytest.raises(ValidationError):
        ScheduleWindow(days=[7])


def test_overlap_rejected() -> None:
    with pytest.raises(ValidationError):
        Wifi(
            id="w",
            schedule=[
                {"days": [1], "start": "08:00", "end": "12:00"},
                {"days": [1], "start": "11:00", "end": "13:00"},
            ],
        )
    # Different days, or touching windows, do not overlap.
    Wifi(
        id="w",
        schedule=[
            {"days": [1], "start": "08:00", "end": "12:00"},
            {"days": [1], "start": "12:00", "end": "13:00"},
            {"days": [2], "start": "11:00", "end": "13:00"},
        ],
    )


def test_timezone_validation() -> None:
    assert GlobalSection(timezone="CET-1CEST,M3.5.0,M10.5.0/3").timezone
    assert GlobalSection().timezone == ""
    with pytest.raises(ValidationError):
        GlobalSection(timezone="bad tz")
    with pytest.raises(ValidationError):
        GlobalSection(timezone="x" * 65)


def test_deploy_document_schedule() -> None:
    cfg = RootConfig(
        hosts=[Host(id="ap1", ipaddr="10.0.0.1")],
        wifis=[Wifi(id="w1", ssid="net", band=["5g"], schedule=[{"days": [1, 2], "start": "08:00", "end": "18:00"}])],
        groups=[Group(id="g1", host=["ap1"], wifi=["w1"])],
        global_=GlobalSection(timezone="UTC0"),
    )
    doc = build_deploy_document(cfg, cfg.groups[0], cfg.hosts[0])
    assert doc["timezone"] == "UTC0"
    [w] = doc["wifis"]
    assert w["schedule"] == [{"days": "1,2", "start": "08:00", "end": "18:00"}]


def test_deploy_document_without_schedule() -> None:
    cfg = RootConfig(
        hosts=[Host(id="ap1", ipaddr="10.0.0.1")],
        wifis=[Wifi(id="w1", ssid="net", band=["5g"])],
        groups=[Group(id="g1", host=["ap1"], wifi=["w1"])],
    )
    doc = build_deploy_document(cfg, cfg.groups[0], cfg.hosts[0])
    assert doc["timezone"] == ""
    assert doc["wifis"][0]["schedule"] == []
