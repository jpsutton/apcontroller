import type { ClientRow, Host, LineState, RootConfig, StatusHost } from "./types";

export const BANDS = ["2g", "5g", "6g"] as const;
export type Band = (typeof BANDS)[number];

export function bandLabel(b: string | number): string {
  const k = String(b);
  if (k === "2" || k === "2g") return "2.4 GHz";
  if (k === "5" || k === "5g") return "5 GHz";
  if (k === "6" || k === "6g") return "6 GHz";
  return k;
}

// Encryption tokens as OpenWrt names them, with the label people recognize.
export const ENCRYPTIONS: { value: string; label: string }[] = [
  { value: "sae-mixed", label: "WPA3 / WPA2 mixed" },
  { value: "sae", label: "WPA3 (SAE)" },
  { value: "psk2", label: "WPA2" },
  { value: "psk2+ccmp", label: "WPA2 (CCMP)" },
  { value: "psk2+tkip", label: "WPA2 (TKIP)" },
  { value: "psk-mixed+ccmp", label: "WPA2 / WPA mixed (CCMP)" },
  { value: "psk-mixed+tkip", label: "WPA2 / WPA mixed (TKIP)" },
  { value: "psk", label: "WPA" },
  { value: "psk+ccmp", label: "WPA (CCMP)" },
  { value: "psk+tkip", label: "WPA (TKIP)" },
  { value: "owe", label: "Enhanced Open (OWE)" },
  { value: "none", label: "Open (no password)" },
];

export function encryptionLabel(v: string): string {
  return ENCRYPTIONS.find((e) => e.value === v)?.label ?? v;
}

export function needsKey(enc: string): boolean {
  return enc !== "none" && enc !== "owe";
}

export function hostLineState(host: Host, row: StatusHost | undefined, intervalMin: number): LineState {
  if (!host.enabled) return "disabled";
  if (!row) return "unknown";
  // The latest poll failed: unreachable now, even though older data exists.
  if (row.last_poll_ok === false) return "offline";
  if (row.lastcontact < 0) return "unknown";
  // Fallback when polling itself has stalled (no new attempts recorded).
  return row.lastcontact > intervalMin * 2.5 * 60 ? "offline" : "online";
}

export const LINE_LABEL: Record<LineState, string> = {
  online: "Online",
  offline: "Unreachable",
  unknown: "Unknown",
  disabled: "Not polled",
};

export function fmtDuration(totalSecs: number | undefined | null): string {
  if (totalSecs == null || totalSecs < 0 || !Number.isFinite(totalSecs)) return "—";
  const s = Math.floor(totalSecs);
  if (s < 60) return `${s} s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m} m`;
  const h = Math.floor(m / 60);
  if (h < 24) return `${h} h ${m % 60} m`;
  const d = Math.floor(h / 24);
  return `${d} d ${h % 24} h`;
}

export function fmtAgo(secs: number | undefined | null): string {
  if (secs == null || secs < 0) return "never";
  if (secs < 5) return "just now";
  return `${fmtDuration(secs)} ago`;
}

export function fmtBytes(n: number | undefined | null): string {
  if (n == null || !Number.isFinite(n) || n < 0) return "—";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let v = n;
  let i = 0;
  while (v >= 1000 && i < units.length - 1) {
    v /= 1000;
    i++;
  }
  return `${v >= 100 || i === 0 ? Math.round(v) : v.toFixed(1)} ${units[i]}`;
}

export function fmtDate(ts: number): string {
  return new Date(ts * 1000).toLocaleString(undefined, {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}

export function wifiGen(n: number): string {
  return n > 0 ? `Wi-Fi ${n}` : "—";
}

export type SignalLevel = { bars: number; weak: boolean };
export function signalLevel(dbm: number): SignalLevel {
  if (!dbm) return { bars: 0, weak: false };
  if (dbm >= -55) return { bars: 4, weak: false };
  if (dbm >= -62) return { bars: 3, weak: false };
  if (dbm >= -72) return { bars: 2, weak: false };
  return { bars: 1, weak: true };
}

export interface ClientEntry {
  key: string;
  apId: string;
  ap: string;
  band: Band;
  c: ClientRow;
}

export function collectClients(cfg: RootConfig, hosts: StatusHost[]): ClientEntry[] {
  const out: ClientEntry[] = [];
  for (const h of hosts) {
    const name = cfg.hosts.find((x) => x.id === h.section)?.name || h.section;
    for (const band of BANDS) {
      const list = h[`clientslist${band}` as keyof StatusHost] as ClientRow[] | undefined;
      list?.forEach((c) => out.push({ key: `${h.section}-${band}-${c.mac}`, apId: h.section, ap: name, band, c }));
    }
  }
  return out;
}

export function clientCount(row: StatusHost | undefined, band: Band): number | undefined {
  const list = row?.[`clientslist${band}` as keyof StatusHost] as ClientRow[] | undefined;
  return list?.length;
}

export function nextId(prefix: string, existing: { id: string }[]): string {
  let n = existing.length + 1;
  while (existing.some((x) => x.id === `${prefix}${n}`)) n++;
  return `${prefix}${n}`;
}

export function matches(q: string, ...fields: (string | number | undefined | null)[]): boolean {
  const needle = q.trim().toLowerCase();
  if (!needle) return true;
  return fields.some((f) => f != null && String(f).toLowerCase().includes(needle));
}
