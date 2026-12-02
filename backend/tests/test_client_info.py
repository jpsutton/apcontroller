import json
from pathlib import Path

from apctl import dhcp_bindings as B
from apctl import oui
from apctl.models import GlobalSection, Host, RootConfig
from apctl.status_service import build_status


# --- OUI vendor -------------------------------------------------------------

def test_vendor_lookup() -> None:
    assert oui.vendor("00:17:f2:01:02:03") == "Apple, Inc."
    assert oui.vendor("00-17-F2-01-02-03") == "Apple, Inc."
    # A 36-bit MA-S block wins over its 24-bit parent.
    assert oui.vendor("00:1b:c5:00:00:01") == "Converging Systems Inc."


def test_vendor_randomized_and_invalid() -> None:
    assert oui.vendor("02:ce:43:8c:18:a6") == oui.RANDOMIZED  # locally administered
    assert oui.vendor("fa:12:34:00:00:01") == oui.RANDOMIZED
    # Some locally administered blocks are registered (IEEE CID); the registry wins.
    assert oui.vendor("da:a1:19:00:00:01") == "Google, Inc."
    assert oui.vendor("") == ""
    assert oui.vendor("not-a-mac") == ""
    assert oui.vendor("00:17:f2") == ""


# --- client column migration ------------------------------------------------

def test_vendor_column_added_once() -> None:
    old = GlobalSection.model_validate({"clientcolumn": ["ap", "name", "mac", "signal"]})
    assert old.clientcolumn == ["ap", "name", "mac", "vendor", "signal"]
    assert old.columns_rev == 1

    # Once saved with the revision, a user's choice to hide it sticks.
    hidden = GlobalSection.model_validate({"clientcolumn": ["ap", "mac"], "columns_rev": 1})
    assert hidden.clientcolumn == ["ap", "mac"]

    assert "vendor" in GlobalSection().clientcolumn


# --- DHCP bindings merge ----------------------------------------------------

NOW = 1_800_000_000


def _agent(ap_now: int, rows: list[dict]) -> dict:
    return {"dhcp_now": ap_now, "dhcp": rows}


def test_merge_converts_ap_clock(tmp_path: Path) -> None:
    # AP clock is a day behind; times are taken relative to it.
    ap_now = NOW - 86400
    B.merge(
        tmp_path,
        _agent(ap_now, [{"mac": "02:CE:43:8C:18:A6", "ip": "192.168.1.83", "expires": ap_now + 600, "seen": ap_now - 10, "name": "cam"}]),
        NOW,
    )
    t = B.load(tmp_path, NOW)
    b = t["02:ce:43:8c:18:a6"]
    assert b == {"ip": "192.168.1.83", "ip_expires": NOW + 600, "name": "cam", "seen": NOW - 10}


def test_merge_field_wise_newest_wins(tmp_path: Path) -> None:
    mac = "aa:bb:cc:00:00:01"
    B.merge(tmp_path, _agent(NOW, [{"mac": mac, "ip": "10.0.0.5", "expires": NOW + 3600, "seen": NOW - 100, "name": "old"}]), NOW)
    # Another AP saw only a REQUEST (name, no address) more recently.
    B.merge(tmp_path, _agent(NOW, [{"mac": mac, "expires": 0, "seen": NOW - 5, "name": "new"}]), NOW)
    b = B.load(tmp_path, NOW)[mac]
    assert b["ip"] == "10.0.0.5"  # kept from the older, still valid lease
    assert b["name"] == "new"
    assert b["seen"] == NOW - 5
    # An older report must not overwrite newer data.
    B.merge(tmp_path, _agent(NOW, [{"mac": mac, "ip": "10.0.0.9", "expires": NOW + 3600, "seen": NOW - 500, "name": "older"}]), NOW)
    b = B.load(tmp_path, NOW)[mac]
    assert (b["ip"], b["name"]) == ("10.0.0.5", "new")


def test_merge_rejects_hostile_input(tmp_path: Path) -> None:
    B.merge(
        tmp_path,
        _agent(
            NOW,
            [
                {"mac": "../../etc", "ip": "10.0.0.1", "seen": NOW},
                {"mac": "aa:bb:cc:00:00:02", "ip": "not-an-ip", "seen": NOW, "name": "<script>"},
                {"mac": "aa:bb:cc:00:00:03", "ip": "224.0.0.1", "seen": NOW, "name": "x" * 64},
                "garbage",
            ],
        ),
        NOW,
    )
    t = B.load(tmp_path, NOW)
    assert set(t) == {"aa:bb:cc:00:00:02", "aa:bb:cc:00:00:03"}
    assert all(b["ip"] == "" and b["name"] == "" for b in t.values())
    # Missing/invalid clock: nothing merged.
    B.merge(tmp_path / "x", {"dhcp": [{"mac": "aa:bb:cc:00:00:04"}]}, NOW)
    assert not (tmp_path / "x" / B.STATE_FILE).exists()


def test_expired_bindings_dropped(tmp_path: Path) -> None:
    B.merge(tmp_path, _agent(NOW, [{"mac": "aa:bb:cc:00:00:05", "ip": "10.0.0.7", "expires": NOW + 60, "seen": NOW}]), NOW)
    assert B.load(tmp_path, NOW + 60 + B.GRACE_SECS)
    assert not B.load(tmp_path, NOW + 61 + B.GRACE_SECS)


def test_status_fills_roamed_client(tmp_path: Path) -> None:
    """AP2 reports a client with no name/IP; AP1's snooped binding fills it."""
    mac = "aa:bb:cc:00:00:06"
    import time

    now = int(time.time())
    B.merge(tmp_path, _agent(now, [{"mac": mac, "ip": "192.168.0.60", "expires": now + 3600, "seen": now, "name": "laptop"}]), now)
    h = Host(id="ap2", ipaddr="10.0.0.2")
    (tmp_path / "10.0.0.2-ap2").write_text(
        json.dumps({"clientslist5g": [{"mac": mac, "ipaddr": "", "name": ""}, {"mac": "00:17:f2:00:00:01", "name": "mbp"}]})
    )
    st = build_status(RootConfig(hosts=[h]), state_dir=tmp_path)
    rows = st["hosts"][0]["clientslist5g"]
    assert rows[0]["ipaddr"] == "192.168.0.60" and rows[0]["name"] == "laptop"
    assert rows[1]["name"] == "mbp" and rows[1]["vendor"] == "Apple, Inc."
