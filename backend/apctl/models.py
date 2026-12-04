from __future__ import annotations

import ipaddress

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from apctl.validation import (
    enc_token,
    host_or_ip,
    safe_ident,
    safe_key_path,
    safe_url,
    ssid_field,
    text_field,
)


class GlobalSection(BaseModel):
    # Minutes between polls of APs that cannot stream (legacy agent).
    interval: int = Field(5, ge=1, le=9999)
    # Seconds between status updates streamed by each AP.
    stream_interval: int = Field(30, ge=5, le=3600)
    # Retained for UCI/JSON back-compat but INERT server-side: the controller
    # writes its status cache under the operator-controlled state_dir (Settings),
    # never a path chosen by an API client. See settings.state_dir.
    path: str = "/tmp/apcontroller"
    column: list[str] = Field(
        default_factory=lambda: [
            "enabled",
            "name",
            "ipaddr",
            "lastcontact",
        ]
    )
    clientcolumn: list[str] = Field(
        default_factory=lambda: [
            "ap",
            "name",
            "mac",
            "vendor",
            "ipaddr",
            "band",
            "wifi",
            "signal",
            "connected",
            "rx",
            "tx",
        ]
    )
    # Bumped when a client column is added, so configs saved earlier show it
    # once. Each later save keeps the user's choice.
    columns_rev: int = 0

    @model_validator(mode="after")
    def _add_new_columns(self) -> "GlobalSection":
        if self.columns_rev < 1:
            if "vendor" not in self.clientcolumn:
                cols = list(self.clientcolumn)
                cols.insert(cols.index("mac") + 1 if "mac" in cols else len(cols), "vendor")
                self.clientcolumn = cols
            self.columns_rev = 1
        return self


class Host(BaseModel):
    id: str
    enabled: bool = True
    name: str = ""
    ipaddr: str = ""
    port: int = Field(22, ge=1, le=65535)
    username: str = "root"
    password: str = ""
    usekeyfile: bool = False
    keyfile: str = "/root/.ssh/id_dropbear"
    url: str = ""
    # Uplink/trunk port that carries tagged VLANs (e.g. "lan1"). Empty disables
    # VLAN provisioning on this host to avoid stranding the management link.
    trunk_port: str = ""
    # Untagged management VLAN tag, kept reachable on every br-lan port.
    mgmt_vlan: int = Field(1, ge=1, le=4094)
    # Disable dnsmasq, odhcpd, and firewall so the AP acts as a pure L2 bridge.
    dumb_ap: bool = True

    @field_validator("id")
    @classmethod
    def _v_id(cls, v: str) -> str:
        return safe_ident(v, field="host id")

    @field_validator("ipaddr")
    @classmethod
    def _v_ipaddr(cls, v: str) -> str:
        return host_or_ip(v, field="ipaddr")

    @field_validator("username")
    @classmethod
    def _v_username(cls, v: str) -> str:
        return safe_ident(v, field="username", maxlen=64)

    @field_validator("trunk_port")
    @classmethod
    def _v_trunk_port(cls, v: str) -> str:
        return safe_ident(v, field="trunk_port", maxlen=32, allow_empty=True)

    @field_validator("keyfile")
    @classmethod
    def _v_keyfile(cls, v: str) -> str:
        return safe_key_path(v, field="keyfile")

    @field_validator("name", "password")
    @classmethod
    def _v_text(cls, v: str) -> str:
        # Passwords may contain most printable characters; reject only control
        # chars/newlines and cap length so they stay a single safe token.
        return text_field(v, field="host text", maxlen=256)

    @field_validator("url")
    @classmethod
    def _v_url(cls, v: str) -> str:
        return safe_url(v, field="url")


class Vlan(BaseModel):
    id: str
    name: str = ""
    vlan_id: int = Field(ge=1, le=4094)
    device: str = "br-lan"

    @field_validator("id", "device")
    @classmethod
    def _v_ident(cls, v: str) -> str:
        return safe_ident(v, field="vlan id/device", maxlen=64)

    @field_validator("name")
    @classmethod
    def _v_name(cls, v: str) -> str:
        return text_field(v, field="vlan name", maxlen=128)


class Wifi(BaseModel):
    id: str
    name: str = ""
    enabled: bool = True
    band: list[str] = Field(default_factory=lambda: ["2g", "5g"])
    ssid: str = ""
    encryption: str = "psk2"
    key: str = ""
    hidden: bool = False
    isolate: bool = False
    # Band/client steering: advertise 802.11k (and 802.11v where the AP's
    # hostapd build supports it) and hand the SSID to usteer. The agent
    # installs usteer and the full wpad on the AP when they are missing.
    steering: bool = False
    network: str = "lan"
    # References a Vlan.id. Empty means the untagged management network above.
    vlan: str = ""

    @field_validator("id", "network")
    @classmethod
    def _v_ident(cls, v: str) -> str:
        return safe_ident(v, field="wifi id/network", maxlen=64)

    @field_validator("vlan")
    @classmethod
    def _v_vlan(cls, v: str) -> str:
        return safe_ident(v, field="vlan ref", maxlen=64, allow_empty=True)

    @field_validator("band")
    @classmethod
    def _v_band(cls, v: list[str]) -> list[str]:
        allowed = {"2g", "5g", "6g"}
        for b in v:
            if b not in allowed:
                raise ValueError(f"band must be one of {sorted(allowed)}")
        return v

    @field_validator("ssid")
    @classmethod
    def _v_ssid(cls, v: str) -> str:
        return ssid_field(v, field="ssid", maxlen=32)

    @field_validator("key")
    @classmethod
    def _v_key(cls, v: str) -> str:
        return text_field(v, field="wifi key", maxlen=63)

    @field_validator("name")
    @classmethod
    def _v_name(cls, v: str) -> str:
        return text_field(v, field="wifi name", maxlen=128)

    @field_validator("encryption")
    @classmethod
    def _v_encryption(cls, v: str) -> str:
        return enc_token(v, field="encryption")


class Group(BaseModel):
    id: str
    name: str = ""
    host: list[str] = Field(default_factory=list)
    wifi: list[str] = Field(default_factory=list)
    delete: bool = False
    useadditionalscript: bool = False

    @field_validator("id")
    @classmethod
    def _v_id(cls, v: str) -> str:
        return safe_ident(v, field="group id")

    @field_validator("name")
    @classmethod
    def _v_name(cls, v: str) -> str:
        return text_field(v, field="group name", maxlen=128)

    @field_validator("host", "wifi")
    @classmethod
    def _v_refs(cls, v: list[str]) -> list[str]:
        return [safe_ident(x, field="group ref", maxlen=64) for x in v]


NTP_MODES = ("relay", "local", "external", "off")


def _host_port(v: str, *, field: str) -> str:
    """'host' or 'host:port' (IPv6 literals as '[addr]:port')."""
    host, port = v, ""
    if v.startswith("["):
        host, _, rest = v[1:].partition("]")
        if rest.startswith(":"):
            port = rest[1:]
        elif rest:
            raise ValueError(f"{field} must be host or host:port")
    elif v.count(":") == 1:
        host, port = v.split(":")
    host_or_ip(host, field=field, allow_empty=False)
    if port and (not port.isdigit() or not 1 <= int(port) <= 65535):
        raise ValueError(f"{field} has an invalid port")
    return v


class NtpSettings(BaseModel):
    """Time service for the managed APs.

    relay    -- the controller syncs to ``upstream`` and serves that time
                (chronyd -x: it never sets the host clock). Default.
    local    -- the controller serves its own clock with no upstream, at a
                high stratum (air-gapped sites whose host has its own source).
    external -- the controller serves nothing; APs use ``servers``.
    off      -- APs are left alone (an AP this controller configured before is
                returned to OpenWrt's default servers once).
    """

    mode: str = "relay"
    upstream: list[str] = Field(default_factory=lambda: ["pool.ntp.org"])
    # UDP port chronyd listens on (inside the container).
    listen_port: int = Field(123, ge=1, le=65535)
    # What APs are told. Empty host = the controller address each AP sees as
    # its SSH client; 0 port = listen_port.
    advertise_host: str = ""
    advertise_port: int = Field(0, ge=0, le=65535)
    # external mode: host or host:port entries.
    servers: list[str] = Field(default_factory=list)
    # Extra client networks chronyd answers (CIDR); the configured APs always.
    allow: list[str] = Field(default_factory=list)

    @field_validator("mode")
    @classmethod
    def _v_mode(cls, v: str) -> str:
        if v not in NTP_MODES:
            raise ValueError(f"mode must be one of {', '.join(NTP_MODES)}")
        return v

    @field_validator("upstream")
    @classmethod
    def _v_upstream(cls, v: list[str]) -> list[str]:
        if len(v) > 8:
            raise ValueError("at most 8 upstream servers")
        return [host_or_ip(x, field="upstream server", allow_empty=False) for x in v]

    @field_validator("servers")
    @classmethod
    def _v_servers(cls, v: list[str]) -> list[str]:
        if len(v) > 8:
            raise ValueError("at most 8 NTP servers")
        return [_host_port(x, field="NTP server") for x in v]

    @field_validator("advertise_host")
    @classmethod
    def _v_adv(cls, v: str) -> str:
        return host_or_ip(v, field="advertise_host")

    @field_validator("allow")
    @classmethod
    def _v_allow(cls, v: list[str]) -> list[str]:
        if len(v) > 32:
            raise ValueError("at most 32 allowed networks")
        out = []
        for x in v:
            try:
                out.append(str(ipaddress.ip_network(x, strict=False)))
            except ValueError as e:
                raise ValueError(f"allow entry {x!r} is not an address or network") from e
        return out


class HistorySettings(BaseModel):
    """What the controller keeps in its history database (state_dir/history.db).

    Raw samples are one row per AP per ``sample_secs``; coarser resolutions
    (5 minutes, 1 hour) are rolled up from them and kept longer. The client
    ``grace_secs`` is how long a client that no AP lists any more is still
    considered connected (hostapd keeps stale stations for a few minutes).
    """

    sample_secs: int = Field(60, ge=5, le=3600)
    raw_hours: int = Field(48, ge=1, le=720)
    rollup5m_days: int = Field(30, ge=1, le=3650)
    rollup1h_days: int = Field(365, ge=1, le=3650)
    client_grace_secs: int = Field(90, ge=10, le=3600)


class RootConfig(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    global_: GlobalSection = Field(alias="global", default_factory=GlobalSection)
    hosts: list[Host] = Field(default_factory=list)
    wifis: list[Wifi] = Field(default_factory=list)
    vlans: list[Vlan] = Field(default_factory=list)
    groups: list[Group] = Field(default_factory=list)
    additional_script: str = ""
    ntp: NtpSettings = Field(default_factory=NtpSettings)
    history: HistorySettings = Field(default_factory=HistorySettings)
