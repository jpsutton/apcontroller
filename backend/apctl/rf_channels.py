"""Wi-Fi channel arithmetic: frequencies, bonded blocks and overlap.

Channels are identified by band ("2g", "5g", "6g") and the primary 20 MHz
channel number. A radio of width W occupies a block of W MHz around a centre
frequency; two radios interfere in proportion to how much their blocks
overlap. All functions are pure and need no hardware data: which channels an
AP may actually use comes from its wiphy channel list (see ``rf.py``).
"""

from __future__ import annotations

from dataclasses import dataclass

BANDS = ("2g", "5g", "6g")
WIDTHS = (20, 40, 80, 160)

# 5 GHz bonded blocks by centre channel (IEEE 802.11 channelization; the
# U-NII-4 channels 169-177 are left out: few clients and few regulatory
# domains allow them).
_CENTRES_5G = {
    40: (38, 46, 54, 62, 102, 110, 118, 126, 134, 142, 151, 159),
    80: (42, 58, 106, 122, 138, 155),
    160: (50, 114),
}

# Spectral width of a 20 MHz 2.4 GHz transmission for overlap purposes. DSSS
# masks are 22 MHz wide, which is why only 1/6/11 are free of each other.
_WIDTH_24 = 22


def freq_of(band: str, channel: int) -> int:
    """Centre frequency (MHz) of a 20 MHz channel, 0 when invalid."""
    if band == "2g":
        if channel == 14:
            return 2484
        return 2407 + 5 * channel if 1 <= channel <= 13 else 0
    if band == "5g":
        return 5000 + 5 * channel if 32 <= channel <= 177 else 0
    if band == "6g":
        if channel == 2:
            return 5935
        return 5950 + 5 * channel if 1 <= channel <= 233 and channel % 4 == 1 else 0
    return 0


def centre_freq(band: str, channel: int) -> int:
    """Frequency (MHz) of a channel number used as a block centre.

    Like ``freq_of`` but also for the 6 GHz centre numbers (3, 7, 15, ...)
    that are not 20 MHz channels themselves.
    """
    if band == "6g" and 1 <= channel <= 233:
        return 5950 + 5 * channel
    return freq_of(band, channel)


def valid_channel(band: str, channel: int) -> bool:
    """True for a 20 MHz channel number that exists on ``band``."""
    if band == "5g":
        # 36-144 step 4, 149-177 step 4.
        return freq_of(band, channel) > 0 and channel % 4 == (0 if channel <= 144 else 1)
    return freq_of(band, channel) > 0


def channel_of(freq: int) -> tuple[str, int] | None:
    """(band, channel) for a 20 MHz centre frequency, or None."""
    if freq == 2484:
        return "2g", 14
    if 2412 <= freq <= 2472:
        return "2g", (freq - 2407) // 5
    if freq == 5935:
        return "6g", 2
    if 5955 <= freq <= 7115:
        return "6g", (freq - 5950) // 5
    if 5160 <= freq <= 5885:
        return "5g", (freq - 5000) // 5
    return None


def centre_channel(band: str, channel: int, width: int) -> int | None:
    """Centre channel number of the ``width`` block whose primary is ``channel``.

    None when that primary cannot carry that width. For 2.4 GHz 40 MHz the
    secondary channel goes up for channels 1-7 and down above (HT40+/-).
    """
    if width == 20:
        return channel if freq_of(band, channel) else None
    if band == "2g":
        if width != 40 or not freq_of(band, channel) or channel == 14:
            return None
        return channel + 2 if channel <= 7 else channel - 2
    if band == "5g":
        for c in _CENTRES_5G.get(width, ()):
            if abs(channel - c) < width // 10 and (channel - c) % 4 == 2:
                return c
        return None
    if band == "6g":
        if not freq_of(band, channel) or channel == 2:
            return None
        span = width // 5  # channel numbers per block
        if width not in (40, 80, 160):
            return None
        return (channel - 1) // span * span + 1 + (span - 4) // 2
    return None


def subchannels(band: str, channel: int, width: int) -> list[int]:
    """The 20 MHz channels a ``width`` block on primary ``channel`` covers."""
    if width == 20:
        return [channel] if freq_of(band, channel) else []
    c = centre_channel(band, channel, width)
    if c is None:
        return []
    if band == "2g":
        return sorted({channel, c * 2 - channel})
    n = width // 20
    first = c - 2 * (n - 1)
    return [first + 4 * i for i in range(n)]


def sec_offset(band: str, channel: int, width: int) -> int:
    """HT secondary channel offset: +1 above the primary, -1 below, 0 none."""
    if width < 40:
        return 0
    c = centre_channel(band, channel, width)
    if c is None:
        return 0
    if band == "2g":
        return 1 if c > channel else -1
    # In a bonded 5/6 GHz block the 40 MHz pair containing the primary sets it.
    first = subchannels(band, channel, width)[0]
    return 1 if (channel - first) % 8 == 0 else -1


@dataclass(frozen=True)
class Span:
    """Occupied spectrum in MHz [lo, hi)."""

    lo: float
    hi: float

    @property
    def width(self) -> float:
        return self.hi - self.lo


def span_of(band: str, channel: int, width: int) -> Span | None:
    """Spectrum a radio occupies, or None when the channel/width is invalid."""
    c = centre_channel(band, channel, width)
    if c is None:
        return None
    f = centre_freq(band, c)
    if not f:
        return None
    w = _WIDTH_24 if band == "2g" and width == 20 else width
    return Span(f - w / 2, f + w / 2)


def overlap(a: Span | None, b: Span | None) -> float:
    """How much two spans interfere, 0..1.

    The overlapping part relative to the narrower of the two: a 20 MHz radio
    inside an 80 MHz one is fully overlapped (1.0), while two 80 MHz blocks
    sharing one 20 MHz channel are a quarter overlapped.
    """
    if a is None or b is None:
        return 0.0
    shared = min(a.hi, b.hi) - max(a.lo, b.lo)
    if shared <= 0:
        return 0.0
    return min(1.0, shared / min(a.width, b.width))


def htmode_for(prefix: str, band: str, width: int) -> str:
    """UCI htmode for an htmode family (HT, VHT, HE, EHT) and width."""
    p = prefix.upper()
    if band == "2g" and p == "VHT":
        p = "HT"
    if p not in ("HT", "VHT", "HE", "EHT"):
        p = "HT"
    if p == "HT" and width > 40:
        width = 40
    return f"{p}{width}"


def htmode_prefix(htmode: str) -> str:
    """'HE80' -> 'HE', 'HT40+' -> 'HT', '' when not a known family."""
    s = (htmode or "").upper()
    for p in ("EHT", "VHT", "HE", "HT"):
        if s.startswith(p):
            return p
    return ""


def htmode_width(htmode: str) -> int:
    """Width in MHz from an htmode ('HE80' -> 80), 0 when unknown."""
    p = htmode_prefix(htmode)
    digits = "".join(ch for ch in (htmode or "")[len(p):] if ch.isdigit())
    try:
        w = int(digits)
    except ValueError:
        return 0
    return w if w in WIDTHS else 0
