import { useMemo, useState, type ReactNode } from "react";
import { CLIENT_COLUMNS, columnLabel } from "../columns";
import { useData } from "../data";
import {
  BANDS,
  bandLabel,
  collectClients,
  fmtBytes,
  fmtDuration,
  matches,
  signalLevel,
  wifiGen,
  type Band,
  type ClientEntry,
} from "../format";
import { Empty, Icon, SearchBox, Segmented } from "../ui";

// Vendor string the backend uses for locally administered (randomized) MACs.
const RANDOMIZED = "Private (randomized MAC)";

// Shades of the accent for the per-AP share bar, darkest first.
const SHARE_COLORS = ["var(--accent)", "#6f8fe3", "#a9bdf0", "#cbd7f6", "#dfe6f9"];

export function Signal({ dbm }: { dbm: number }) {
  if (!dbm) return <>—</>;
  const { bars, weak } = signalLevel(dbm);
  return (
    <span className={`signal${weak ? " weak" : ""}`}>
      <span className="signal-bars" aria-hidden="true">
        {[5, 8, 11, 14].map((h, i) => (
          <span key={h} className={i < bars ? "on" : ""} style={{ height: h }} />
        ))}
      </span>
      <span className="mono">{dbm} dBm</span>
    </span>
  );
}

function cell(key: string, e: ClientEntry): ReactNode {
  const c = e.c;
  switch (key) {
    case "ap":
      return e.ap;
    case "ssid":
      return c.ssid || "—";
    case "name":
      return c.name ? <strong>{c.name}</strong> : <span className="muted">Unknown</span>;
    case "mac":
      return <span className="mono">{c.mac}</span>;
    case "vendor":
      if (!c.vendor) return <span className="muted">—</span>;
      return (
        <span className={`vendor${c.vendor === RANDOMIZED ? " muted" : ""}`} title={c.vendor}>
          {c.vendor === RANDOMIZED ? "Randomized MAC" : c.vendor}
        </span>
      );
    case "ipaddr":
      return <span className="mono">{c.ipaddr || "—"}</span>;
    case "band":
      return <span className={`chip chip-sq band-${e.band}`}>{bandLabel(e.band)}</span>;
    case "wifi":
      return wifiGen(c.wifi);
    case "signal":
      return <Signal dbm={c.signal} />;
    case "connected":
      return fmtDuration(c.connected);
    case "rx":
    case "tx":
      return <span className="mono">{fmtBytes(c[key])}</span>;
    default:
      return "—";
  }
}

export default function ClientsPage() {
  const { cfg, hosts, refresh } = useData();
  const [band, setBand] = useState<"all" | Band>("all");
  const [ap, setAp] = useState("all");
  const [q, setQ] = useState("");
  const [busy, setBusy] = useState(false);

  const all = useMemo(
    () =>
      collectClients(cfg, hosts).sort(
        (a, b) => a.ap.localeCompare(b.ap) || (b.c.signal || -999) - (a.c.signal || -999),
      ),
    [cfg, hosts],
  );
  const cols = cfg.global.clientcolumn.filter((k) => CLIENT_COLUMNS.some((c) => c.key === k));
  const shown = all.filter(
    (e) =>
      (band === "all" || e.band === band) &&
      (ap === "all" || e.apId === ap) &&
      matches(q, e.c.name, e.c.mac, e.c.ipaddr, e.c.ssid, e.c.vendor ?? "", e.ap),
  );

  const perAp = useMemo(() => {
    const m = new Map<string, number>();
    all.forEach((e) => m.set(e.ap, (m.get(e.ap) ?? 0) + 1));
    return [...m.entries()].sort((a, b) => b[1] - a[1]);
  }, [all]);
  const strong = all.filter((e) => e.c.signal >= -60 && e.c.signal !== 0).length;
  const weak = all.filter((e) => signalLevel(e.c.signal).weak).length;
  const apsWithClients = new Set(all.map((e) => e.apId)).size;

  return (
    <div className="page">
      <header className="page-head">
        <div>
          <h1>Clients</h1>
          <p>
            {all.length} station{all.length === 1 ? "" : "s"} associated across {apsWithClients} access point
            {apsWithClients === 1 ? "" : "s"}
          </p>
        </div>
        <button
          type="button"
          className="btn"
          disabled={busy}
          onClick={async () => {
            setBusy(true);
            await refresh().catch(() => undefined);
            setBusy(false);
          }}
        >
          {busy ? <span className="spinner" aria-hidden="true" /> : <Icon name="refresh" />}
          Refresh
        </button>
      </header>

      {all.length > 0 && (
        <div className="stats">
          <div className="card stat" style={{ gap: 12 }}>
            <span className="stat-label">By access point</span>
            <div className="stackbar" aria-hidden="true">
              {perAp.map(([name, n], i) => (
                <span key={name} style={{ flex: n, background: SHARE_COLORS[Math.min(i, SHARE_COLORS.length - 1)] }} />
              ))}
            </div>
            <div className="legend">
              {perAp.map(([name, n], i) => (
                <span key={name}>
                  <i style={{ background: SHARE_COLORS[Math.min(i, SHARE_COLORS.length - 1)] }} />
                  {name} <b>{n}</b>
                </span>
              ))}
            </div>
          </div>
          <div className="card stat" style={{ gap: 12 }}>
            <span className="stat-label">Signal quality</span>
            <div className="mini-stats">
              <span>
                <b>{strong}</b>
                <small>Strong ≥ −60 dBm</small>
              </span>
              <span>
                <b>{all.length - strong - weak}</b>
                <small>Fair</small>
              </span>
              <span>
                <b className={weak ? "bad" : ""}>{weak}</b>
                <small>Weak &lt; −72 dBm</small>
              </span>
            </div>
          </div>
          <div className="card stat" style={{ gap: 12 }}>
            <span className="stat-label">By band</span>
            <div className="mini-stats">
              {BANDS.map((b) => (
                <span key={b}>
                  <b>{all.filter((e) => e.band === b).length}</b>
                  <small>{bandLabel(b)}</small>
                </span>
              ))}
            </div>
          </div>
        </div>
      )}

      <section className="card" aria-label="Wireless clients">
        <div className="toolbar">
          <Segmented<"all" | Band>
            label="Band"
            value={band}
            onChange={setBand}
            options={[{ value: "all", label: "All bands" }, ...BANDS.map((b) => ({ value: b, label: bandLabel(b) }))]}
          />
          <label className="row" style={{ fontSize: "0.8125rem", color: "var(--muted)" }}>
            Access point
            <select className="input" style={{ width: "auto", minHeight: 38 }} value={ap} onChange={(e) => setAp(e.target.value)}>
              <option value="all">All access points</option>
              {cfg.hosts.map((h) => (
                <option key={h.id} value={h.id}>
                  {h.name || h.id}
                </option>
              ))}
            </select>
          </label>
          <SearchBox value={q} onChange={setQ} label="Search clients" placeholder="Name, MAC or IP" />
        </div>
        {cols.length === 0 ? (
          <Empty title="No columns selected">
            Pick client table columns in <a href="#/settings">Settings</a>.
          </Empty>
        ) : (
          <div className="table-wrap">
            <table className="data">
              <thead>
                <tr>
                  {cols.map((k) => (
                    <th key={k} scope="col" className={k === "rx" || k === "tx" ? "num" : undefined}>
                      {columnLabel(CLIENT_COLUMNS, k)}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {shown.map((e) => (
                  <tr key={e.key}>
                    {cols.map((k) => (
                      <td key={k} className={k === "rx" || k === "tx" ? "num" : undefined}>
                        {cell(k, e)}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
            {shown.length === 0 && (
              <Empty title={all.length ? "No clients match" : "No wireless clients"}>
                {all.length ? "Try another band, AP or search." : "Clients appear here after the next poll."}
              </Empty>
            )}
          </div>
        )}
        <div className="card-foot">
          <span>
            Showing {shown.length} of {all.length}
          </span>
          <span>
            Columns follow <a href="#/settings">Settings</a>
          </span>
        </div>
      </section>
    </div>
  );
}
