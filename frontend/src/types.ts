export interface GlobalSection {
  interval: number;
  /** Seconds between status updates streamed by each AP. */
  stream_interval?: number;
  path: string;
  column: string[];
  clientcolumn: string[];
  columns_rev?: number;
  /** POSIX TZ for the APs (Wi-Fi schedules run in AP local time). */
  timezone?: string;
}

/** One on-window of an SSID schedule; days are 0 (Sunday) to 6. */
export interface ScheduleWindow {
  days: number[];
  start: string;
  end: string;
}

export interface Host {
  id: string;
  enabled: boolean;
  name: string;
  ipaddr: string;
  port: number;
  username: string;
  password: string;
  usekeyfile: boolean;
  keyfile: string;
  url: string;
  trunk_port: string;
  mgmt_vlan: number;
  dumb_ap: boolean;
  /** Per-band exceptions to the radio settings. */
  radios?: Record<string, RadioOverride>;
}

/** One AP's exception for one band: 0 means "use the planner/global value". */
export interface RadioOverride {
  enabled: boolean;
  channel: number;
  txpower: number;
}

export interface Vlan {
  id: string;
  name: string;
  vlan_id: number;
  device: string;
}

export interface Wifi {
  id: string;
  name: string;
  enabled: boolean;
  band: string[];
  ssid: string;
  encryption: string;
  key: string;
  hidden: boolean;
  isolate: boolean;
  steering: boolean;
  /** 802.11r fast transition between the controller's APs. */
  fast_roaming?: boolean;
  network: string;
  vlan: string;
  /** "off", or "allow": only allowed_macs may associate. */
  mac_acl?: "off" | "allow";
  allowed_macs?: string[];
  /** When the SSID is on; empty means always. */
  schedule?: ScheduleWindow[];
  /** Whole-SSID traffic cap (kbit/s). */
  rate_limit?: RateLimit;
}

/** Traffic cap in kbit/s; 0 means no cap in that direction. */
export interface RateLimit {
  down_kbps: number;
  up_kbps: number;
}

/** Controller-side client entry: alias, note and block flag. */
export interface ClientInfo {
  mac: string;
  alias: string;
  note: string;
  blocked: boolean;
  rate_limit?: RateLimit;
}

export interface Group {
  id: string;
  name: string;
  host: string[];
  wifi: string[];
  delete: boolean;
  useadditionalscript: boolean;
}

export type NtpMode = "relay" | "local" | "external" | "off";

export interface NtpSettings {
  mode: NtpMode;
  upstream: string[];
  listen_port: number;
  advertise_host: string;
  advertise_port: number;
  servers: string[];
  allow: string[];
}

export interface NtpStatus {
  mode: NtpMode | null;
  available: boolean;
  running: boolean;
  log?: string[];
  listen_port?: number;
  ap_servers?: string[];
  tracking?: {
    reference?: string;
    stratum?: number;
    offset?: number | null;
    leap?: string;
    synchronised?: boolean;
  };
  sources?: { state: string; name: string; stratum: number; reach: string }[];
}

export interface HistorySettings {
  sample_secs: number;
  raw_hours: number;
  rollup5m_days: number;
  rollup1h_days: number;
  client_grace_secs: number;
}

export interface WebhookChannel {
  url: string;
  header: string;
}

export interface NtfyChannel {
  url: string;
  topic: string;
  token: string;
}

export interface EmailChannel {
  host: string;
  port: number;
  starttls: boolean;
  username: string;
  password: string;
  from: string;
  to: string[];
}

export type AlertChannel = "webhook" | "ntfy" | "email";

export interface AlertRule {
  enabled: boolean;
  channels: AlertChannel[];
  cooldown: number;
  threshold: number;
}

export interface AlertsSettings {
  enabled: boolean;
  webhook: WebhookChannel;
  ntfy: NtfyChannel;
  email: EmailChannel;
  rules: Record<string, AlertRule>;
}

export interface SyslogTarget {
  host: string;
  port: number;
  proto: "udp" | "tcp";
}

export interface ObservabilitySettings {
  syslog: SyslogTarget;
  ap_syslog: SyslogTarget;
}

export interface RootConfig {
  global: GlobalSection;
  hosts: Host[];
  wifis: Wifi[];
  vlans: Vlan[];
  groups: Group[];
  additional_script: string;
  ntp?: NtpSettings;
  history?: HistorySettings;
  alerts?: AlertsSettings;
  observability?: ObservabilitySettings;
  clients?: ClientInfo[];
  rf?: RfSettings;
}

export type RfMode = "off" | "recommend" | "auto";

/** Radio settings for one band on every AP; 0 keeps the AP's own value. */
export interface BandPolicy {
  enabled: boolean;
  channel: number;
  width: number;
  txpower: number;
}

export interface RfSettings {
  mode: RfMode;
  country: string;
  allow_dfs: boolean;
  channels_2g: number[];
  window_start: string;
  window_end: string;
  min_improvement_pct: number;
  tx_power_control: boolean;
  tx_target_dbm: number;
  tx_min_dbm: number;
  neighbor_reports: boolean;
  bands: Record<string, BandPolicy>;
}

/** One managed radio as /api/v1/rf reports it. */
export interface RfRadio {
  key: string;
  host: string;
  name: string;
  band: string;
  enabled: boolean;
  channel: number;
  width: number;
  plan_width: number;
  txpower: number;
  max_dbm: number;
  busy: number;
  clients: number;
  pinned: number;
  fixed_txpower: number;
  candidates: number[];
  htmode: string;
  country: string;
  scanned_at: number;
  planned: number | null;
  planned_txpower: number | null;
  scan_error: string;
  /** Why the last scan did not run: "dfs" = the radio is on a DFS channel. */
  scan_skipped: string;
  dfs_channel: boolean;
  /** Where hostapd goes if radar hits the radio's DFS channel. */
  fallback: RfFallback | null;
  /** Fallback channels hostapd runs with, and the ones saved on the AP. */
  chanlist: number[];
  chanlist_saved: number[];
}

export interface RfFallback {
  channel: number;
  channels: number[];
  saved: boolean;
  active: boolean;
}

export interface RfNeighbor {
  a: string;
  b: string;
  band: string;
  rssi_ab: number | null;
  rssi_ba: number | null;
  /** When each side last scanned (0 = never). */
  measured_a: number;
  measured_b: number;
  skipped_a: string;
  skipped_b: string;
}

export interface RfChange {
  key: string;
  host: string;
  band: string;
  from: number;
  to: number;
  width: number;
}

export interface RfApplyResult {
  key: string;
  host: string;
  band: string;
  from: number;
  to: number;
  txpower: number;
  ok: boolean;
  message: string;
}

export interface RfPlan {
  at: number;
  changes: RfChange[];
  proposed: RfChange[];
  power: Record<string, number>;
  cost_current: number | null;
  cost_planned: number;
  improvement_pct: number;
  hold: boolean;
  conflicts: { a: string; b: string; band: string; channels: number[]; rssi: number }[];
  applied_at: number;
  results?: RfApplyResult[];
  /** Per band: each band is planned and held against the threshold alone. */
  bands?: Record<string, { cost_current: number | null; cost_planned: number; improvement_pct: number; hold: boolean; proposed: number }>;
  /** Radar fallback per radio that ends up on a DFS channel. */
  fallbacks?: Record<string, RfFallback>;
  /** Radios whose fallback list the plan saves on the AP. */
  arm?: string[];
}

export interface RfForeign {
  bssid: string;
  ssid: string;
  channel: number;
  width: number;
  signal: number;
  /** BSSIDs merged into this entry (one radio broadcasting several SSIDs). */
  bssids?: number;
}

export interface RfOverview {
  radios: RfRadio[];
  neighbors: RfNeighbor[];
  foreign: Record<string, RfForeign[]>;
  plan: RfPlan | null;
  last_scan: { at: number; triggered: boolean; results: { host: string; ok: boolean; error?: string; errors?: string[] }[] } | null;
  window_day: string | null;
  radar: Record<string, number[]>;
  busy: boolean;
  activity: string;
}

/** One AP sample from /hosts/{id}/history (nullable gauges are averages). */
export interface ApSample {
  ts: number;
  host: string;
  res: number;
  clients2g: number;
  clients5g: number;
  clients6g: number;
  load1: number | null;
  uptime: number | null;
  rx_bytes: number | null;
  tx_bytes: number | null;
  busy2g: number;
  busy5g: number;
  busy6g: number;
  noise2g: number;
  noise5g: number;
  noise6g: number;
}

/** One client sample from /clients/{mac}/history. */
export interface ClientSample {
  ts: number;
  host: string;
  band: string;
  ssid: string;
  signal: number;
  rx: number;
  tx: number;
}

/** A row of the clients table (seen at least once, connected or not). */
export interface KnownClient {
  mac: string;
  first_seen: number;
  last_seen: number;
  host: string;
  band: string;
  ssid: string;
  ip: string;
  name: string;
  vendor: string;
  rx: number;
  tx: number;
  bytes: number;
  sessions: number;
  session_host?: string | null;
  session_start?: number | null;
}

export interface ClientSession {
  id: number;
  mac: string;
  host: string;
  band: string;
  ssid: string;
  ip: string;
  name: string;
  start_ts: number;
  end_ts: number | null;
}

export interface ClientRoam {
  ts: number;
  mac: string;
  from_host: string;
  to_host: string;
  from_band: string;
  to_band: string;
}

export type EventSeverity = "info" | "warning" | "error";

export type DiffKind = "same" | "changed" | "removed" | "added";

/** One row of the running-vs-controller config diff (left = AP, right = controller). */
export interface DiffRow {
  left: string | null;
  right: string | null;
  ln: number | null;
  rn: number | null;
  kind: DiffKind;
}

export interface ConfigDiff {
  host: string;
  host_name: string;
  rows: DiffRow[];
  summary: Record<DiffKind, number>;
}

export interface ControllerEvent {
  id: number;
  ts: number;
  kind: string;
  severity: EventSeverity;
  host: string;
  mac: string;
  message: string;
  data: Record<string, unknown> | null;
}

export interface StatusHost {
  section: string;
  enabled: boolean;
  name: string;
  ipaddr: string;
  port: number;
  username: string;
  password: string;
  lastcontact: number;
  /** Outcome of the latest poll attempt; null before the first poll. */
  last_poll_ok?: boolean | null;
  last_poll_ago?: number;
  last_poll_error?: string;
  /** AP clock minus controller clock, seconds (status collector only). */
  clock_offset?: number;
  /** Last time-sync change pushed to this AP. */
  ntp?: { mode: string; result: string; detail: string; ago: number };
  hostname?: string;
  model?: string;
  load?: string;
  uptime?: number;
  mac?: string;
  software?: string;
  channels2g?: string;
  channels5g?: string;
  channels6g?: string;
  clientslist2g?: ClientRow[];
  clientslist5g?: ClientRow[];
  clientslist6g?: ClientRow[];
}

export interface ClientRow {
  ssid: string;
  mac: string;
  rx: number;
  tx: number;
  signal: number;
  connected: number;
  wifi: number;
  ipaddr: string;
  name: string;
  /** Vendor from the MAC's OUI, "Private (randomized MAC)", or "". */
  vendor?: string;
  /** Status collector only: ms since the AP last heard from the client. */
  inactive?: number;
  /** Status collector only: that moment, as controller epoch seconds. */
  last_seen?: number;
}

export interface ActivityPoint {
  timestamp: number;
  value: number;
}

export interface FirmwareInfo {
  board_name: string;
  model: string;
  release: string;
  managed_version: string | null;
  available_version: string | null;
  up_to_date: boolean;
}

export interface DeployState {
  last_deployed: number | null;
  ok: number | null;
  total: number | null;
  pending: boolean;
}

export interface ScriptInfo {
  file: string;
  description: string;
  warn: number;
}

export type LineState = "online" | "offline" | "unknown" | "disabled";
