#!/usr/bin/env python3
"""Anonymise raw collector dumps (format 4) for use as test fixtures.

    python3 anonymize.py OUT_DIR IN.json [IN.json ...]

Replaces, consistently across all inputs (so a client seen by two APs keeps
one identity):

- MAC addresses (aa:bb:..., also as 12 bare hex digits inside 802.11k
  neighbour-report strings) with locally administered 02:00:00:xx:xx:xx;
- IPv4 addresses with 10.99.x.y;
- SSIDs with ssid-N, and DHCP host names with host-N;
- credentials (key, sae_password, ...) are removed outright.

Review the output before committing it.
"""

from __future__ import annotations

import ipaddress
import json
import re
import sys
from pathlib import Path

SECRET_KEYS = {
    "key", "key1", "key2", "key3", "key4", "sae_password", "password",
    "auth_secret", "acct_secret", "dae_secret", "priv_key", "priv_key_pwd", "priv_key2_pwd",
}
MAC_RE = re.compile(r"(?i)\b[0-9a-f]{2}(?::[0-9a-f]{2}){5}\b")
IP_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
KEEP_MACS = {"00:00:00:00:00:00", "ff:ff:ff:ff:ff:ff"}


class Mapper:
    def __init__(self) -> None:
        self.macs: dict[str, str] = {}
        self.ips: dict[str, str] = {}
        self.ssids: dict[str, str] = {}
        self.names: dict[str, str] = {}

    def mac(self, m: str) -> str:
        m = m.lower()
        # Already-anonymised values pass through (sections are rewritten in
        # two passes).
        if m in KEEP_MACS or m in self.macs.values():
            return m
        if m not in self.macs:
            n = len(self.macs) + 1
            self.macs[m] = f"02:00:00:00:{n >> 8:02x}:{n & 0xff:02x}"
        return self.macs[m]

    def ip(self, s: str) -> str:
        try:
            a = ipaddress.IPv4Address(s)
        except ValueError:
            return s
        if a.is_loopback or a.is_unspecified or str(a).startswith("255.") or s in self.ips.values():
            return s
        if s not in self.ips:
            n = len(self.ips) + 1
            self.ips[s] = f"10.99.{n >> 8}.{n & 0xff}"
        return self.ips[s]

    def ssid(self, s: str) -> str:
        if not s:
            return s
        if s in self.ssids.values():
            return s
        return self.ssids.setdefault(s, f"ssid-{len(self.ssids) + 1}")

    def name(self, s: str) -> str:
        if not s or s == "*" or s in self.names.values():
            return s
        return self.names.setdefault(s, f"host-{len(self.names) + 1}")

    def text(self, s: str) -> str:
        s = MAC_RE.sub(lambda m: self.mac(m.group(0)), s)
        s = IP_RE.sub(lambda m: self.ip(m.group(0)), s)
        # Bare MACs (12 hex digits) leading 802.11k neighbour reports.
        for real, fake in self.macs.items():
            s = re.sub(real.replace(":", ""), fake.replace(":", ""), s, flags=re.I)
        return s


def walk(v, mp: Mapper, key: str | None = None):
    if isinstance(v, dict):
        return {mp.text(k): walk(x, mp, k) for k, x in v.items() if k not in SECRET_KEYS}
    if isinstance(v, list):
        if key == "rrm_nr" and len(v) == 3 and all(isinstance(x, str) for x in v):
            return [mp.text(v[0]), mp.ssid(v[1]), mp.text(v[2])]
        return [walk(x, mp, key) for x in v]
    if isinstance(v, str):
        if key == "ssid":
            return mp.ssid(v)
        return mp.text(v)
    return v


def snoop(text: str, mp: Mapper) -> str:
    out = []
    for line in text.splitlines():
        f = line.split("\t")
        if len(f) == 5:
            f = [mp.mac(f[0]), mp.ip(f[1]) if f[1] else "", f[2], f[3], mp.name(f[4])]
        out.append("\t".join(f))
    return "\n".join(out) + ("\n" if text.endswith("\n") else "")


def leases(text: str, mp: Mapper) -> str:
    out = []
    for line in text.splitlines():
        f = line.split()
        if len(f) >= 4:
            f[1], f[2], f[3] = mp.mac(f[1]), mp.ip(f[2]), mp.name(f[3])
            f[4:] = ["*"] * len(f[4:])
        out.append(" ".join(f))
    return "\n".join(out) + ("\n" if text.endswith("\n") else "")


def anonymize(doc: dict, mp: Mapper) -> dict:
    # Host names first, so the text pass below cannot leak them.
    for sec in doc.get("sections", []):
        if sec.get("name") == "snoop" and isinstance(sec.get("data"), str):
            sec["data"] = snoop(sec["data"], mp)
        elif sec.get("name") == "leases" and isinstance(sec.get("data"), str):
            sec["data"] = leases(sec["data"], mp)
    doc = walk(doc, mp)
    for sec in doc.get("sections", []):
        if sec.get("name") == "board" and isinstance(sec.get("data"), dict):
            sec["data"]["hostname"] = "ap"
    return doc


def main() -> None:
    out_dir = Path(sys.argv[1])
    mp = Mapper()
    for src in sys.argv[2:]:
        doc = anonymize(json.loads(Path(src).read_text()), mp)
        (out_dir / Path(src).name).write_text(json.dumps(doc, indent=1, sort_keys=True) + "\n")
    print(f"{len(mp.macs)} MACs, {len(mp.ips)} IPs, {len(mp.ssids)} SSIDs, {len(mp.names)} names mapped")


if __name__ == "__main__":
    main()
