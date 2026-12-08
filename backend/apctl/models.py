from __future__ import annotations

import ipaddress
import re

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from apctl.rf_channels import valid_channel
from apctl.validation import (
    enc_token,
    host_or_ip,
    mac_address,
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
    # POSIX TZ for the APs (cron schedules run in the AP's local time), e.g.
    # "CET-1CEST,M3.5.0,M10.5.0/3". Empty keeps the AP's own setting.
    timezone: str = ""

    @field_validator("timezone")
    @classmethod
    def _v_timezone(cls, v: str) -> str:
        if len(v) > 64 or not re.fullmatch(r"[A-Za-z0-9+\-:,./<>]*", v):
            raise ValueError("timezone must be a POSIX TZ string like CET-1CEST,M3.5.0,M10.5.0/3")
        return v

    @model_validator(mode="after")
    def _add_new_columns(self) -> "GlobalSection":
        if self.columns_rev < 1:
            if "vendor" not in self.clientcolumn:
                cols = list(self.clientcolumn)
                cols.insert(cols.index("mac") + 1 if "mac" in cols else len(cols), "vendor")
                self.clientcolumn = cols
            self.columns_rev = 1
        return self


class RadioOverride(BaseModel):
    """Per-AP exceptions to the global radio settings for one band."""

    # False turns this AP's radio for the band off (e.g. surplus 2.4 GHz).
    enabled: bool = True
    # A fixed primary channel the planner must keep; 0 = planner/global.
    channel: int = Field(0, ge=0, le=233)
    # Fixed transmit power in dBm; 0 = planner/global.
    txpower: int = Field(0, ge=0, le=36)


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
    # Radio exceptions per band ("2g", "5g", "6g").
    radios: dict[str, RadioOverride] = Field(default_factory=dict)

    @field_validator("radios")
    @classmethod
    def _v_radios(cls, v: dict[str, RadioOverride]) -> dict[str, RadioOverride]:
        bad = [b for b in v if b not in ("2g", "5g", "6g")]
        if bad:
            raise ValueError(f"unknown radio band(s): {', '.join(bad)}")
        for band, ov in v.items():
            if ov.channel and not valid_channel(band, ov.channel):
                raise ValueError(f"channel {ov.channel} does not exist on {band}")
        return v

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


class RateLimit(BaseModel):
    """Traffic cap in kbit/s; 0 means no cap in that direction."""

    down_kbps: int = Field(0, ge=0, le=1000000)
    up_kbps: int = Field(0, ge=0, le=1000000)

    @property
    def active(self) -> bool:
        return self.down_kbps > 0 or self.up_kbps > 0


class ClientInfo(BaseModel):
    """Controller-side facts and policy for one client MAC."""

    mac: str
    alias: str = ""
    note: str = ""
    blocked: bool = False
    rate_limit: RateLimit = Field(default_factory=RateLimit)

    @field_validator("mac")
    @classmethod
    def _v_mac(cls, v: str) -> str:
        return mac_address(v, field="client mac")

    @field_validator("alias", "note")
    @classmethod
    def _v_text(cls, v: str) -> str:
        return text_field(v, field="client text", maxlen=128)


MAX_MAC_LIST = 512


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


class ScheduleWindow(BaseModel):
    """When an SSID is on: a local-time window on the given weekdays.

    Days are cron-style (0 = Sunday). Windows do not cross midnight
    (``end`` must be after ``start``); for an overnight window add one
    window ending at 23:59 and another starting at 00:00.
    """

    days: list[int] = Field(default_factory=lambda: [0, 1, 2, 3, 4, 5, 6])
    start: str = "08:00"
    end: str = "18:00"

    @field_validator("days")
    @classmethod
    def _v_days(cls, v: list[int]) -> list[int]:
        if not v:
            raise ValueError("a window needs at least one day")
        if any(d < 0 or d > 6 for d in v):
            raise ValueError("days are 0 (Sunday) to 6 (Saturday)")
        return sorted(set(v))

    @field_validator("start", "end")
    @classmethod
    def _v_time(cls, v: str) -> str:
        if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", v or ""):
            raise ValueError("time must be HH:MM (00:00-23:59)")
        return v

    @model_validator(mode="after")
    def _v_order(self) -> "ScheduleWindow":
        if self.end <= self.start:
            raise ValueError("end must be after start (windows do not cross midnight)")
        return self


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
    # 802.11r fast BSS transition between this controller's APs. Some old
    # clients cannot join an SSID that offers it, hence off by default.
    fast_roaming: bool = False
    network: str = "lan"
    # References a Vlan.id. Empty means the untagged management network above.
    vlan: str = ""
    # MAC filtering: "off", or "allow" (only allowed_macs may associate).
    # Blocked clients (RootConfig.clients) are a deny list on every SSID.
    mac_acl: str = "off"
    allowed_macs: list[str] = Field(default_factory=list)
    # When this SSID is on (empty: always). Applied on the APs by cron, so it
    # keeps working when the controller is down.
    schedule: list[ScheduleWindow] = Field(default_factory=list)
    # Whole-SSID traffic cap, applied on the APs with tc (needs the tc packages).
    rate_limit: RateLimit = Field(default_factory=RateLimit)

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

    @field_validator("mac_acl")
    @classmethod
    def _v_mac_acl(cls, v: str) -> str:
        if v not in ("off", "allow"):
            raise ValueError("mac_acl must be off or allow")
        return v

    @field_validator("allowed_macs")
    @classmethod
    def _v_allowed(cls, v: list[str]) -> list[str]:
        if len(v) > MAX_MAC_LIST:
            raise ValueError(f"at most {MAX_MAC_LIST} allowed MACs")
        return [mac_address(x, field="allowed mac") for x in v]

    @field_validator("schedule")
    @classmethod
    def _v_schedule(cls, v: list[ScheduleWindow]) -> list[ScheduleWindow]:
        if len(v) > 14:
            raise ValueError("at most 14 schedule windows")
        for i, a in enumerate(v):
            for b in v[i + 1:]:
                if set(a.days) & set(b.days) and a.start < b.end and b.start < a.end:
                    raise ValueError(f"schedule windows overlap: {a.start}-{a.end} and {b.start}-{b.end}")
        return v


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


ALERT_CHANNELS = ("webhook", "ntfy", "email")
ALERT_KINDS = (
    "ap_offline",
    "ap_flapping",
    "ap_reboot",
    "deploy_failed",
    "flash_failed",
    "new_client",
    "ntp_failed",
    "clock_skew",
    "channel_change_failed",
    "radar_fallback",
)

# rule kind -> (enabled, threshold, channels). Threshold: minutes for
# ap_offline, down-transitions for ap_flapping, seconds for clock_skew,
# unused otherwise.
_ALERT_DEFAULTS: dict[str, tuple[bool, int, list[str]]] = {
    "ap_offline": (True, 5, ["webhook"]),
    "ap_flapping": (True, 3, ["webhook"]),
    "ap_reboot": (True, 0, ["webhook"]),
    "deploy_failed": (True, 0, ["webhook"]),
    "flash_failed": (True, 0, ["webhook"]),
    "new_client": (False, 0, ["webhook"]),
    "ntp_failed": (True, 0, ["webhook"]),
    "clock_skew": (False, 60, ["webhook"]),
    "channel_change_failed": (True, 0, ["webhook"]),
    "radar_fallback": (False, 0, ["webhook"]),
}


def _http_url(v: str) -> str:
    v = v.strip()
    if v and not (v.startswith("http://") or v.startswith("https://")):
        raise ValueError("must be an http(s) URL")
    return v


class WebhookChannel(BaseModel):
    url: str = ""
    # Sent verbatim with the request, e.g. "Authorization: Bearer abc".
    header: str = ""

    @field_validator("url")
    @classmethod
    def _v_url(cls, v: str) -> str:
        return _http_url(v)

    @field_validator("header")
    @classmethod
    def _v_header(cls, v: str) -> str:
        return text_field(v, field="webhook header", maxlen=256)


class NtfyChannel(BaseModel):
    url: str = "https://ntfy.sh"
    topic: str = ""
    token: str = ""

    @field_validator("url")
    @classmethod
    def _v_url(cls, v: str) -> str:
        return _http_url(v)

    @field_validator("topic")
    @classmethod
    def _v_topic(cls, v: str) -> str:
        return safe_ident(v, field="ntfy topic", maxlen=64, allow_empty=True)

    @field_validator("token")
    @classmethod
    def _v_token(cls, v: str) -> str:
        return text_field(v, field="ntfy token", maxlen=256)


class EmailChannel(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    host: str = ""
    port: int = Field(587, ge=1, le=65535)
    starttls: bool = True
    username: str = ""
    password: str = ""
    from_addr: str = Field("", alias="from")
    to: list[str] = Field(default_factory=list)

    @field_validator("host")
    @classmethod
    def _v_host(cls, v: str) -> str:
        return host_or_ip(v, field="SMTP host")

    @field_validator("username", "password", "from_addr")
    @classmethod
    def _v_text(cls, v: str) -> str:
        return text_field(v, field="email field", maxlen=256)

    @field_validator("to")
    @classmethod
    def _v_to(cls, v: list[str]) -> list[str]:
        if len(v) > 8:
            raise ValueError("at most 8 recipients")
        return [text_field(x, field="email recipient", maxlen=254) for x in v]


class AlertRule(BaseModel):
    enabled: bool = True
    channels: list[str] = Field(default_factory=lambda: ["webhook"])
    # Seconds before the same condition may notify again.
    cooldown: int = Field(900, ge=0, le=86400)
    # Rule-specific: minutes offline, flap count, skew seconds.
    threshold: int = Field(0, ge=0, le=86400)

    @field_validator("channels")
    @classmethod
    def _v_channels(cls, v: list[str]) -> list[str]:
        bad = [c for c in v if c not in ALERT_CHANNELS]
        if bad:
            raise ValueError(f"unknown alert channel(s): {', '.join(bad)}")
        return v


def _default_rules() -> dict[str, AlertRule]:
    return {
        kind: AlertRule(enabled=enabled, threshold=threshold, channels=list(channels))
        for kind, (enabled, threshold, channels) in _ALERT_DEFAULTS.items()
    }


class AlertsSettings(BaseModel):
    """Notifications: channels, and per-rule switches, thresholds and cooldowns."""

    enabled: bool = True
    webhook: WebhookChannel = Field(default_factory=WebhookChannel)
    ntfy: NtfyChannel = Field(default_factory=NtfyChannel)
    email: EmailChannel = Field(default_factory=EmailChannel)
    rules: dict[str, AlertRule] = Field(default_factory=_default_rules)

    @model_validator(mode="after")
    def _fill_rules(self) -> "AlertsSettings":
        unknown = [k for k in self.rules if k not in ALERT_KINDS]
        if unknown:
            raise ValueError(f"unknown alert rule(s): {', '.join(unknown)}")
        defaults = _default_rules()
        for kind in ALERT_KINDS:
            self.rules.setdefault(kind, defaults[kind])
        return self


class SyslogTarget(BaseModel):
    """Where the controller sends its event log (empty host = not forwarded)."""

    host: str = ""
    port: int = Field(514, ge=1, le=65535)
    proto: str = "udp"

    @field_validator("host")
    @classmethod
    def _v_host(cls, v: str) -> str:
        return host_or_ip(v, field="syslog host")

    @field_validator("proto")
    @classmethod
    def _v_proto(cls, v: str) -> str:
        if v not in ("udp", "tcp"):
            raise ValueError("proto must be udp or tcp")
        return v


class ApSyslog(BaseModel):
    """Remote syslog target pushed to the APs (empty host = leave them alone)."""

    host: str = ""
    port: int = Field(514, ge=1, le=65535)
    proto: str = "udp"

    @field_validator("host")
    @classmethod
    def _v_host(cls, v: str) -> str:
        return host_or_ip(v, field="AP syslog host")

    @field_validator("proto")
    @classmethod
    def _v_proto(cls, v: str) -> str:
        if v not in ("udp", "tcp"):
            raise ValueError("proto must be udp or tcp")
        return v


class ObservabilitySettings(BaseModel):
    syslog: SyslogTarget = Field(default_factory=SyslogTarget)
    ap_syslog: ApSyslog = Field(default_factory=ApSyslog)


RF_MODES = ("off", "recommend", "auto")
_HHMM = re.compile(r"([01]\d|2[0-3]):[0-5]\d")


class BandPolicy(BaseModel):
    """Radio settings for one band on every AP (per-AP overrides on Host)."""

    enabled: bool = True
    # Fixed primary channel for every AP; 0 = the planner picks.
    channel: int = Field(0, ge=0, le=233)
    # Channel width in MHz; 0 keeps each AP's own setting.
    width: int = 0
    # Fixed transmit power in dBm; 0 keeps each AP's own setting (or the
    # planner's, when transmit power control is on).
    txpower: int = Field(0, ge=0, le=36)

    @field_validator("width")
    @classmethod
    def _v_width(cls, v: int) -> int:
        if v not in (0, 20, 40, 80, 160):
            raise ValueError("width must be 0 (keep), 20, 40, 80 or 160")
        return v


def _default_bands() -> dict[str, BandPolicy]:
    return {"2g": BandPolicy(), "5g": BandPolicy(), "6g": BandPolicy()}


class RfSettings(BaseModel):
    """Radio management: regulatory domain, channel planning, power, roaming.

    mode off       -- the controller sets only the country and the fixed
                      values below; it never scans or moves channels.
    mode recommend -- scans and plans in the maintenance window; an operator
                      applies the plan.
    mode auto      -- scans, plans and applies in the maintenance window.
    """

    mode: str = "auto"
    # ISO 3166 country for the regulatory domain; empty leaves the APs' own.
    country: str = "US"
    # Use DFS channels (radar detection; a channel change there takes 1-10
    # minutes of listening before the radio transmits).
    allow_dfs: bool = False
    # Channels the planner may use on 2.4 GHz.
    channels_2g: list[int] = Field(default_factory=lambda: [1, 6, 11])
    # Daily maintenance window (controller local time) for scans and moves.
    window_start: str = "03:00"
    window_end: str = "05:00"
    # A plan is applied only when it cuts interference by at least this much.
    min_improvement_pct: int = Field(20, ge=0, le=100)
    # Transmit power control: lower power where APs hear each other loudly.
    tx_power_control: bool = False
    tx_target_dbm: int = Field(-70, ge=-90, le=-50)
    tx_min_dbm: int = Field(8, ge=1, le=30)
    # 802.11k neighbour reports for SSIDs without band steering (usteer
    # maintains them for steered SSIDs).
    neighbor_reports: bool = True
    bands: dict[str, BandPolicy] = Field(default_factory=_default_bands)

    @field_validator("mode")
    @classmethod
    def _v_mode(cls, v: str) -> str:
        if v not in RF_MODES:
            raise ValueError(f"mode must be one of {', '.join(RF_MODES)}")
        return v

    @field_validator("country")
    @classmethod
    def _v_country(cls, v: str) -> str:
        v = v.upper()
        if v and not re.fullmatch(r"[A-Z]{2}|00", v):
            raise ValueError("country must be a two-letter ISO 3166 code")
        return v

    @field_validator("channels_2g")
    @classmethod
    def _v_ch2(cls, v: list[int]) -> list[int]:
        if not v or any(c < 1 or c > 14 for c in v):
            raise ValueError("2.4 GHz channels are 1 to 14, at least one")
        return sorted(set(v))

    @field_validator("window_start", "window_end")
    @classmethod
    def _v_time(cls, v: str) -> str:
        if not _HHMM.fullmatch(v or ""):
            raise ValueError("time must be HH:MM (00:00-23:59)")
        return v

    @model_validator(mode="after")
    def _fill_bands(self) -> "RfSettings":
        bad = [b for b in self.bands if b not in ("2g", "5g", "6g")]
        if bad:
            raise ValueError(f"unknown band(s): {', '.join(bad)}")
        for b in ("2g", "5g", "6g"):
            self.bands.setdefault(b, BandPolicy())
        for b, bp in self.bands.items():
            if bp.channel and not valid_channel(b, bp.channel):
                raise ValueError(f"channel {bp.channel} does not exist on {b}")
            if b == "2g" and bp.width > 40:
                raise ValueError("2.4 GHz channels are at most 40 MHz wide")
        return self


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
    alerts: AlertsSettings = Field(default_factory=AlertsSettings)
    observability: ObservabilitySettings = Field(default_factory=ObservabilitySettings)
    rf: RfSettings = Field(default_factory=RfSettings)
    clients: list[ClientInfo] = Field(default_factory=list)

    @field_validator("clients")
    @classmethod
    def _v_clients(cls, v: list[ClientInfo]) -> list[ClientInfo]:
        if len(v) > 4096:
            raise ValueError("at most 4096 client entries")
        macs = [c.mac for c in v]
        if len(set(macs)) != len(macs):
            raise ValueError("duplicate client MAC")
        return v
