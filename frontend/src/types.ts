export interface GlobalSection {
  interval: number;
  path: string;
  column: string[];
  clientcolumn: string[];
  columns_rev?: number;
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
  network: string;
  vlan: string;
}

export interface Group {
  id: string;
  name: string;
  host: string[];
  wifi: string[];
  delete: boolean;
  useadditionalscript: boolean;
}

export interface RootConfig {
  global: GlobalSection;
  hosts: Host[];
  wifis: Wifi[];
  vlans: Vlan[];
  groups: Group[];
  additional_script: string;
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
