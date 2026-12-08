import { useCallback, useEffect, useMemo, useState, type ReactNode } from "react";
import { apiDelete, apiGet, apiPostJson, apiPutJson } from "../api";
import { CLIENT_COLUMNS, columnLabel } from "../columns";
import { useData } from "../data";
import {
  BANDS,
  bandLabel,
  collectClients,
  fmtAgo,
  fmtBytes,
  fmtDate,
  fmtDuration,
  matches,
  signalLevel,
  wifiGen,
  type Band,
  type ClientEntry,
} from "../format";
import type { ClientInfo, ClientRoam, ClientSample, ClientSession, KnownClient } from "../types";
import { Dialog, Empty, Icon, LineChart, SearchBox, Segmented, errMsg, useUi, type ChartPoint, type ChartSeries } from "../ui";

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

const CLIENT_RANGES = ["1h", "24h", "7d"] as const;
type ClientRange = (typeof CLIENT_RANGES)[number];

// Byte counter deltas as a rate; a roam to another AP resets the counters.
function clientRate(samples: ClientSample[], key: "rx" | "tx"): ChartPoint[] {
  const out: ChartPoint[] = [];
  for (let i = 1; i < samples.length; i++) {
    const a = samples[i - 1];
    const b = samples[i];
    const dt = b.ts - a.ts;
    if (a.host !== b.host || dt <= 0 || b[key] < a[key]) continue;
    out.push({ ts: b.ts, v: (b[key] - a[key]) / dt });
  }
  return out;
}

interface ClientDetail {
  client: KnownClient;
  sessions: ClientSession[];
  roams: ClientRoam[];
}

function ClientDrawer({ mac, onClose }: { mac: string; onClose: () => void }) {
  const { cfg, refresh } = useData();
  const { toast, confirm } = useUi();
  const [detail, setDetail] = useState<ClientDetail | null>(null);
  const [range, setRange] = useState<ClientRange>("24h");
  const [samples, setSamples] = useState<ClientSample[] | null>(null);
  const [alias, setAlias] = useState("");
  const [note, setNote] = useState("");
  const [rlDown, setRlDown] = useState(0);
  const [rlUp, setRlUp] = useState(0);
  const [busy, setBusy] = useState(false);
  const info: ClientInfo | undefined = (cfg.clients ?? []).find((x) => x.mac === mac);

  useEffect(() => {
    let live = true;
    apiGet<ClientDetail>(`/api/v1/clients/${encodeURIComponent(mac)}`)
      .then((r) => live && setDetail(r))
      .catch(() => live && onClose());
    return () => {
      live = false;
    };
  }, [mac, onClose]);

  useEffect(() => {
    setAlias(info?.alias ?? "");
    setNote(info?.note ?? "");
    setRlDown(info?.rate_limit?.down_kbps ?? 0);
    setRlUp(info?.rate_limit?.up_kbps ?? 0);
  }, [mac, info?.alias, info?.note, info?.rate_limit?.down_kbps, info?.rate_limit?.up_kbps]);

  const saveInfo = async (patch: Partial<ClientInfo>) => {
    setBusy(true);
    try {
      await apiPutJson(`/api/v1/clients/${encodeURIComponent(mac)}/info`, patch);
      toast(patch.blocked === true ? "Client blocked and disconnected" : patch.blocked === false ? "Client unblocked" : "Client saved");
      await refresh();
    } catch (e) {
      toast(errMsg(e), "error");
    } finally {
      setBusy(false);
    }
  };

  const forget = async () => {
    setBusy(true);
    try {
      await apiDelete(`/api/v1/clients/${encodeURIComponent(mac)}/info`);
      toast("Client entry removed");
      await refresh();
    } catch (e) {
      toast(errMsg(e), "error");
    } finally {
      setBusy(false);
    }
  };

  const kick = async () => {
    const ok = await confirm({
      title: "Disconnect this client?",
      body: <p>It is deauthenticated from every AP that lists it and usually reconnects at once.</p>,
      confirmLabel: "Disconnect",
    });
    if (!ok) return;
    setBusy(true);
    try {
      await apiPostJson(`/api/v1/clients/${encodeURIComponent(mac)}/kick?ban_secs=0`);
      toast("Client disconnected");
    } catch (e) {
      toast(errMsg(e), "error");
    } finally {
      setBusy(false);
    }
  };

  const block = async () => {
    const blocked = !!info?.blocked;
    const ok = await confirm({
      title: blocked ? "Unblock this client?" : "Block this client?",
      body: blocked ? (
        <p>It may associate again. Redeploy to remove it from the APs' deny lists.</p>
      ) : (
        <p>It is kicked and banned for 24 hours at once, and denied on every SSID at the next deploy.</p>
      ),
      confirmLabel: blocked ? "Unblock" : "Block",
      danger: !blocked,
    });
    if (ok) await saveInfo({ blocked: !blocked });
  };

  useEffect(() => {
    let live = true;
    setSamples(null);
    apiGet<{ samples: ClientSample[] }>(`/api/v1/clients/${encodeURIComponent(mac)}/history?range=${range}`)
      .then((r) => live && setSamples(r.samples))
      .catch(() => live && setSamples([]));
    return () => {
      live = false;
    };
  }, [mac, range]);

  const c = detail?.client;
  const now = Math.floor(Date.now() / 1000);
  const s = samples ?? [];
  const signal: ChartSeries[] = [
    { label: "Signal", points: s.filter((x) => x.signal !== 0).map((x) => ({ ts: x.ts, v: x.signal })) },
  ];
  const throughput: ChartSeries[] = [
    { label: "Download", points: clientRate(s, "rx") },
    { label: "Upload", points: clientRate(s, "tx") },
  ];

  return (
    <Dialog open title={c?.name || mac} onClose={onClose} wide>
      {!c ? (
        <span className="hint">Loading…</span>
      ) : (
        <div className="stack" style={{ gap: 16 }}>
          <dl className="facts">
            {(
              [
                ["MAC", c.mac],
                ["Vendor", c.vendor || "—"],
                ["Address", c.ip || "—"],
                ["Network", c.ssid || "—"],
                ["Access point", c.host || "—"],
                ["First seen", fmtDate(c.first_seen)],
                ["Last seen", `${fmtDate(c.last_seen)} (${fmtAgo(now - c.last_seen)})`],
                ["Sessions", String(c.sessions)],
                ["Transferred", fmtBytes(c.bytes)],
              ] as [string, string][]
            ).map(([k, v]) => (
              <div key={k}>
                <dt>{k}</dt>
                <dd>{v}</dd>
              </div>
            ))}
          </dl>

          <div className="field-row">
            <label className="field">
              Alias
              <input type="text" value={alias} placeholder="Shown instead of the DHCP name" onChange={(e) => setAlias(e.target.value)} />
            </label>
            <label className="field">
              Note
              <input type="text" value={note} onChange={(e) => setNote(e.target.value)} />
            </label>
            <label className="field">
              Down
              <span className="affix">
                <input
                  type="number"
                  min={0}
                  max={1000000}
                  value={rlDown}
                  onChange={(e) => setRlDown(Math.max(0, Number(e.target.value) || 0))}
                />
                <span className="affix-text">kbit/s</span>
              </span>
            </label>
            <label className="field">
              Up
              <span className="affix">
                <input
                  type="number"
                  min={0}
                  max={1000000}
                  value={rlUp}
                  onChange={(e) => setRlUp(Math.max(0, Number(e.target.value) || 0))}
                />
                <span className="affix-text">kbit/s</span>
              </span>
            </label>
            <button
              type="button"
              className="btn btn-sm"
              disabled={
                busy ||
                (alias === (info?.alias ?? "") &&
                  note === (info?.note ?? "") &&
                  rlDown === (info?.rate_limit?.down_kbps ?? 0) &&
                  rlUp === (info?.rate_limit?.up_kbps ?? 0))
              }
              onClick={() => void saveInfo({ alias, note, rate_limit: { down_kbps: rlDown, up_kbps: rlUp } })}
            >
              Save
            </button>
          </div>
          <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
            <button type="button" className="btn btn-sm" disabled={busy} onClick={() => void kick()}>
              <Icon name="x" size={14} />
              Disconnect
            </button>
            <button type="button" className={`btn btn-sm${info?.blocked ? "" : " btn-danger"}`} disabled={busy} onClick={() => void block()}>
              {info?.blocked ? "Unblock" : "Block"}
            </button>
            {info && (
              <button type="button" className="btn btn-sm btn-quiet" disabled={busy} onClick={() => void forget()}>
                Forget entry
              </button>
            )}
            {info?.blocked && <span className="chip chip-offline">Blocked</span>}
          </div>
          <span className="hint">Blocking kicks the client and denies it on every SSID at the next deploy.</span>

          <div className="row" style={{ justifyContent: "space-between", alignItems: "center" }}>
            <h3 style={{ margin: 0 }}>History</h3>
            <Segmented<ClientRange>
              label="History range"
              value={range}
              onChange={setRange}
              options={CLIENT_RANGES.map((r) => ({ value: r, label: r }))}
            />
          </div>
          {samples === null ? (
            <span className="hint">Loading…</span>
          ) : s.length === 0 ? (
            <span className="hint">No samples for this range yet.</span>
          ) : (
            <>
              <LineChart label="Signal over time" series={signal} height={80} format={(v) => `${Math.round(v)} dBm`} />
              <LineChart
                label="Throughput over time"
                series={throughput}
                height={80}
                format={(v) => `${fmtBytes(v)}/s`}
                tickFormat={(v) => `${fmtBytes(v).replace(".0 ", " ")}/s`}
              />
            </>
          )}

          <div className="stack" style={{ gap: 6 }}>
            <h3 style={{ margin: 0 }}>Sessions</h3>
            {detail && detail.sessions.length > 0 ? (
              <div className="table-wrap">
                <table className="data">
                  <thead>
                    <tr>
                      <th scope="col">Started</th>
                      <th scope="col">Access point</th>
                      <th scope="col">Network</th>
                      <th scope="col">Duration</th>
                    </tr>
                  </thead>
                  <tbody>
                    {detail.sessions.map((x) => (
                      <tr key={x.id}>
                        <td>{fmtDate(x.start_ts)}</td>
                        <td>{x.host}</td>
                        <td>
                          {x.ssid || "—"} <span className="hint">{bandLabel(x.band)}</span>
                        </td>
                        <td>{fmtDuration((x.end_ts ?? now) - x.start_ts)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ) : (
              <span className="hint">No sessions recorded.</span>
            )}
          </div>

          {detail && detail.roams.length > 0 && (
            <div className="stack" style={{ gap: 6 }}>
              <h3 style={{ margin: 0 }}>Roams</h3>
              <ul className="roams">
                {detail.roams.map((r) => (
                  <li key={`${r.ts}-${r.from_host}-${r.to_host}`}>
                    <span className="mono">{fmtDate(r.ts)}</span> {r.from_host} → {r.to_host}
                  </li>
                ))}
              </ul>
            </div>
          )}
        </div>
      )}
    </Dialog>
  );
}

export default function ClientsPage() {
  const { cfg, hosts, refresh } = useData();
  const [band, setBand] = useState<"all" | Band>("all");
  const [ap, setAp] = useState("all");
  const [q, setQ] = useState("");
  const [busy, setBusy] = useState(false);
  const [view, setView] = useState<"connected" | "known">("connected");
  const [known, setKnown] = useState<KnownClient[] | null>(null);
  const [mac, setMac] = useState<string | null>(null);

  const loadKnown = useCallback(() => {
    apiGet<{ clients: KnownClient[] }>(`/api/v1/clients?state=known&q=${encodeURIComponent(q)}&limit=500`)
      .then((r) => setKnown(r.clients))
      .catch(() => setKnown([]));
  }, [q]);

  useEffect(() => {
    if (view === "known") loadKnown();
  }, [view, loadKnown]);

  const all = useMemo(
    () =>
      collectClients(cfg, hosts).sort(
        (a, b) => a.ap.localeCompare(b.ap) || (b.c.signal || -999) - (a.c.signal || -999),
      ),
    [cfg, hosts],
  );
  const infoByMac = useMemo(() => new Map((cfg.clients ?? []).map((c) => [c.mac, c])), [cfg.clients]);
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
            if (view === "known") loadKnown();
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
          <Segmented<"connected" | "known">
            label="Client list"
            value={view}
            onChange={setView}
            options={[
              { value: "connected", label: "Connected" },
              { value: "known", label: "All known" },
            ]}
          />
          {view === "connected" && (
            <>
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
            </>
          )}
          <SearchBox value={q} onChange={setQ} label="Search clients" placeholder="Name, MAC or IP" />
        </div>
        {view === "known" ? (
          <div className="table-wrap">
            <table className="data">
              <thead>
                <tr>
                  <th scope="col">Client</th>
                  <th scope="col">Vendor</th>
                  <th scope="col">Address</th>
                  <th scope="col">Network</th>
                  <th scope="col">Last AP</th>
                  <th scope="col">Last seen</th>
                  <th scope="col" className="num">
                    Sessions
                  </th>
                  <th scope="col" className="num">
                    Bytes
                  </th>
                </tr>
              </thead>
              <tbody>
                {(known ?? []).map((k) => {
                  const info = infoByMac.get(k.mac);
                  return (
                    <tr key={k.mac} className="clickable" onClick={() => setMac(k.mac)}>
                      <td>
                        <strong>{info?.alias || k.name || <span className="muted">Unknown</span>}</strong>
                        {info?.blocked && <span className="chip chip-offline" style={{ marginLeft: 6 }}>Blocked</span>}
                        <span className="mono hint">{k.mac}</span>
                      </td>
                      <td>{k.vendor || "—"}</td>
                      <td className="mono">{k.ip || "—"}</td>
                      <td>
                        {k.ssid || "—"} <span className="hint">{k.band ? bandLabel(k.band) : ""}</span>
                      </td>
                      <td>{k.host || "—"}</td>
                      <td>{fmtAgo(Math.floor(Date.now() / 1000) - k.last_seen)}</td>
                      <td className="num">{k.sessions}</td>
                      <td className="num">{fmtBytes(k.bytes)}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
            {known && known.length === 0 && (
              <Empty title="No known clients yet">Clients appear here once an AP has reported them.</Empty>
            )}
          </div>
        ) : cols.length === 0 ? (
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
            {view === "connected"
              ? `Showing ${shown.length} of ${all.length}`
              : `${known?.length ?? 0} known client${(known?.length ?? 0) === 1 ? "" : "s"}`}
          </span>
          <span>
            Columns follow <a href="#/settings">Settings</a>
          </span>
        </div>
      </section>
      {mac && <ClientDrawer mac={mac} onClose={() => setMac(null)} />}
    </div>
  );
}
