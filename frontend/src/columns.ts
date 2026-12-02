// Column keys stored in config.global.column / clientcolumn (shared with the
// original LuCI app), with the labels the UI shows for them.

export const DEVICE_COLUMNS: { key: string; label: string }[] = [
  { key: "enabled", label: "Polling" },
  { key: "name", label: "Name" },
  { key: "ipaddr", label: "Address" },
  { key: "lastcontact", label: "Last contact" },
  { key: "mac", label: "MAC" },
  { key: "hostname", label: "Hostname" },
  { key: "model", label: "Model" },
  { key: "software", label: "Software" },
  { key: "uptime", label: "Uptime" },
  { key: "load", label: "Load" },
  { key: "clients2g", label: "Clients 2.4 GHz" },
  { key: "clients5g", label: "Clients 5 GHz" },
  { key: "clients6g", label: "Clients 6 GHz" },
  { key: "channels2g", label: "Channel 2.4 GHz" },
  { key: "channels5g", label: "Channel 5 GHz" },
  { key: "channels6g", label: "Channel 6 GHz" },
];

export const CLIENT_COLUMNS: { key: string; label: string }[] = [
  { key: "ap", label: "Access point" },
  { key: "ssid", label: "SSID" },
  { key: "name", label: "Name" },
  { key: "mac", label: "MAC" },
  { key: "vendor", label: "Vendor" },
  { key: "ipaddr", label: "IP address" },
  { key: "band", label: "Band" },
  { key: "wifi", label: "Wi-Fi generation" },
  { key: "signal", label: "Signal" },
  { key: "connected", label: "Connected" },
  { key: "rx", label: "Received" },
  { key: "tx", label: "Sent" },
];

export function columnLabel(defs: { key: string; label: string }[], key: string): string {
  return defs.find((d) => d.key === key)?.label ?? key;
}
