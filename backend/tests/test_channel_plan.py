from apctl.channel_plan import (
    UNHEARD_WEIGHT,
    PlanRadio,
    PowerRadio,
    keep_current,
    plan_channels,
    plan_power,
    weight,
)
from apctl.rf_channels import (
    centre_channel,
    channel_of,
    freq_of,
    htmode_for,
    htmode_prefix,
    htmode_width,
    overlap,
    sec_offset,
    span_of,
    subchannels,
)

US_5G_NON_DFS = [36, 40, 44, 48, 149, 153, 157, 161, 165]


def test_frequencies_round_trip() -> None:
    for band, ch in (("2g", 1), ("2g", 11), ("2g", 14), ("5g", 36), ("5g", 165), ("6g", 1), ("6g", 233)):
        assert channel_of(freq_of(band, ch)) == (band, ch)
    assert freq_of("2g", 15) == 0
    assert freq_of("6g", 3) == 0


def test_bonded_blocks() -> None:
    assert centre_channel("5g", 36, 40) == 38
    assert centre_channel("5g", 48, 80) == 42
    assert centre_channel("5g", 64, 160) == 50
    assert centre_channel("5g", 165, 40) is None  # no partner in the US plan
    assert centre_channel("5g", 149, 80) == 155
    assert subchannels("5g", 44, 80) == [36, 40, 44, 48]
    assert subchannels("6g", 5, 80) == [1, 5, 9, 13]
    assert subchannels("2g", 1, 40) == [1, 5]
    assert subchannels("2g", 11, 40) == [7, 11]
    assert sec_offset("5g", 44, 80) == 1
    assert sec_offset("5g", 48, 80) == -1
    assert sec_offset("2g", 1, 40) == 1
    assert sec_offset("2g", 11, 40) == -1
    assert sec_offset("5g", 36, 20) == 0


def test_overlap() -> None:
    # 1/6/11 are clear of each other; 1 and 3 are not.
    assert overlap(span_of("2g", 1, 20), span_of("2g", 6, 20)) == 0
    assert overlap(span_of("2g", 6, 20), span_of("2g", 11, 20)) == 0
    assert 0.5 < overlap(span_of("2g", 1, 20), span_of("2g", 3, 20)) < 1
    # A 20 MHz radio inside an 80 MHz block is fully overlapped.
    assert overlap(span_of("5g", 40, 20), span_of("5g", 36, 80)) == 1
    assert overlap(span_of("5g", 36, 80), span_of("5g", 149, 80)) == 0
    assert overlap(span_of("5g", 36, 40), span_of("5g", 44, 40)) == 0


def test_htmode_helpers() -> None:
    assert htmode_prefix("HE80") == "HE"
    assert htmode_prefix("HT40+") == "HT"
    assert htmode_prefix("VHT160") == "VHT"
    assert htmode_prefix("EHT320") == "EHT"
    assert htmode_width("HE80") == 80
    assert htmode_width("HT40-") == 40
    assert htmode_width("") == 0
    assert htmode_for("HE", "5g", 40) == "HE40"
    assert htmode_for("VHT", "2g", 20) == "HT20"
    assert htmode_for("HT", "5g", 80) == "HT40"


def _r(key: str, band: str = "5g", width: int = 20, current: int = 0, cands=None, **kw) -> PlanRadio:
    host = key.split("/")[0]
    return PlanRadio(key=key, host=host, band=band, width=width, current=current,
                     candidates=list(cands if cands is not None else US_5G_NON_DFS), **kw)


def _w(a: str, b: str, rssi: float) -> dict[frozenset[str], float]:
    return {frozenset((a, b)): weight(rssi)}


def test_two_aps_same_channel_get_separated() -> None:
    radios = [_r("ap1/5g", current=36), _r("ap2/5g", current=36)]
    p = plan_channels(radios, _w("ap1/5g", "ap2/5g", -55))
    a = p.assignment
    assert overlap(span_of("5g", a["ap1/5g"], 20), span_of("5g", a["ap2/5g"], 20)) == 0
    # Only one radio needs to move.
    assert len(p.changes) == 1
    assert p.cost_planned < p.cost_current
    assert not keep_current(p, 20)


def test_already_good_plan_stays() -> None:
    radios = [_r("ap1/5g", current=36), _r("ap2/5g", current=149)]
    p = plan_channels(radios, _w("ap1/5g", "ap2/5g", -55))
    assert p.changes == []
    assert keep_current(p, 20)


def test_three_aps_on_2g_use_1_6_11() -> None:
    keys = ["a/2g", "b/2g", "c/2g"]
    radios = [_r(k, band="2g", current=6, cands=[1, 6, 11]) for k in keys]
    w = {}
    for i, a in enumerate(keys):
        for b in keys[i + 1:]:
            w.update(_w(a, b, -60))
    p = plan_channels(radios, w)
    assert sorted(p.assignment.values()) == [1, 6, 11]


def test_chain_reuses_channels() -> None:
    # a - b - c in a line on 2.4 GHz with only two channels: a and c can share.
    radios = [_r(k, band="2g", cands=[1, 11]) for k in ("a/2g", "b/2g", "c/2g")]
    w = {**_w("a/2g", "b/2g", -55), **_w("b/2g", "c/2g", -55), frozenset(("a/2g", "c/2g")): UNHEARD_WEIGHT}
    p = plan_channels(radios, w)
    assert p.assignment["a/2g"] == p.assignment["c/2g"] != p.assignment["b/2g"]


def test_pinned_radio_is_kept_and_avoided() -> None:
    radios = [_r("ap1/5g", current=36, pinned=36), _r("ap2/5g", current=36)]
    p = plan_channels(radios, _w("ap1/5g", "ap2/5g", -50))
    assert p.assignment["ap1/5g"] == 36
    assert p.assignment["ap2/5g"] != 36


def test_invalid_current_channel_forces_move() -> None:
    # Current channel 52 is DFS and not among the candidates.
    radios = [_r("ap1/5g", current=52)]
    p = plan_channels(radios, {})
    assert p.cost_current is None
    assert p.assignment["ap1/5g"] in US_5G_NON_DFS
    assert not keep_current(p, 20)


def test_external_interference_steers_choice() -> None:
    ext = {ch: 50.0 for ch in US_5G_NON_DFS}
    ext[157] = 0.0
    radios = [_r("ap1/5g", current=36, external=ext)]
    p = plan_channels(radios, {})
    assert p.assignment["ap1/5g"] == 157


def test_wide_channels_do_not_overlap() -> None:
    c80 = [36, 40, 44, 48, 149, 153, 157, 161]
    radios = [_r("ap1/5g", width=80, current=36, cands=c80), _r("ap2/5g", width=80, current=44, cands=c80)]
    p = plan_channels(radios, _w("ap1/5g", "ap2/5g", -60))
    a, b = p.assignment["ap1/5g"], p.assignment["ap2/5g"]
    assert overlap(span_of("5g", a, 80), span_of("5g", b, 80)) == 0


def test_bands_are_independent() -> None:
    radios = [_r("ap1/2g", band="2g", current=6, cands=[1, 6, 11]), _r("ap1/5g", current=36)]
    p = plan_channels(radios, {})
    assert p.changes == []


def test_unmeasured_neighbours_are_spread() -> None:
    radios = [_r("ap1/5g", current=36), _r("ap2/5g", current=36)]
    p = plan_channels(radios, {})
    assert p.assignment["ap1/5g"] != p.assignment["ap2/5g"]


def test_deterministic() -> None:
    radios = [_r(f"ap{i}/5g", current=36) for i in range(8)]
    a = plan_channels(radios, {}).assignment
    b = plan_channels(radios, {}).assignment
    assert a == b


def test_power_plan() -> None:
    dense = PowerRadio("a/5g", txpower=23, min_dbm=8, max_dbm=23, heard_by=[-50, -55, -60, -80])
    sparse = PowerRadio("b/5g", txpower=14, min_dbm=8, max_dbm=23, heard_by=[-60])
    fine = PowerRadio("c/5g", txpower=20, min_dbm=8, max_dbm=23, heard_by=[-60, -65, -71])
    out = plan_power([dense, sparse, fine])
    assert out["a/5g"] == 13  # 3rd loudest -60 -> -70 is 10 dB less
    assert out["b/5g"] == 23  # too few neighbours: full power
    assert "c/5g" not in out  # within the hysteresis step
    clamp = PowerRadio("d/5g", txpower=14, min_dbm=8, max_dbm=23, heard_by=[-30, -30, -30])
    assert plan_power([clamp])["d/5g"] == 8


def test_6g_blocks_have_spectrum() -> None:
    from apctl.rf_channels import centre_freq

    assert centre_freq("6g", 7) == 5985
    s = span_of("6g", 1, 80)
    assert s is not None and (s.lo, s.hi) == (5945, 6025)
    assert overlap(span_of("6g", 1, 80), span_of("6g", 13, 20)) == 1
    assert overlap(span_of("6g", 1, 80), span_of("6g", 17, 80)) == 0


def test_band_channel_validation() -> None:
    import pytest
    from pydantic import ValidationError

    from apctl.models import BandPolicy, Host, RadioOverride, RfSettings

    with pytest.raises(ValidationError):
        RfSettings(bands={"2g": BandPolicy(channel=36)})
    with pytest.raises(ValidationError):
        RfSettings(bands={"2g": BandPolicy(width=80)})
    with pytest.raises(ValidationError):
        Host(id="h", radios={"5g": RadioOverride(channel=7)})
    assert Host(id="h", radios={"5g": RadioOverride(channel=149)}).radios["5g"].channel == 149
