import { useEffect, useMemo, useState, type ReactNode } from "react";
import { apiGet } from "../api";
import { columnLabel, DEVICE_COLUMNS } from "../columns";
import { useData } from "../data";
import {
  BANDS,
  bandLabel,
  clientCount,
  collectClients,
  fmtAgo,
  fmtBytes,
  fmtDuration,
  hostLineState,
  matches,
  nextId,
  type Band,
} from "../format";
import type { ActivityPoint, ApSample, Host, LineState, StatusHost } from "../types";
import { safeHref } from "../url";
import { Empty, Icon, LineChart, SearchBox, Segmented, StatusChip, useUi, type ChartPoint, type ChartSeries } from "../ui";
import { FirmwareDialog, HostEditor, hostLabel, PingDialog, ScriptDialog } from "./DeviceDialogs";

type Filter = "all" | "online" | "offline";
type DialogKind = "ping" | "script" | "firmware" | "edit" | "add";

// Columns always shown in their own place, so the column setting skips them.
const FIXED = new Set(["name", "model", "enabled"]);

function cellFor(key: string, row: StatusHost | undefined, h: Host): ReactNode {
  switch (key) {
    case "ipaddr":
      return <span className="mono">{h.ipaddr}</span>;
    case "lastcontact":
      return row && row.lastcontact >= 0 ? fmtAgo(row.lastcontact) : "—";
    case "uptime":
      return fmtDuration(row?.uptime);
    case "load":
      return <span className="mono">{row?.load?.split(" ")[0] ?? "—"}</span>;
    case "mac":
    case "hostname":
    case "software":
      return <span className={key === "software" ? "" : "mono"}>{row?.[key] || "—"}</span>;
    case "clients2g":
    case "clients5g":
    case "clients6g":
      return clientCount(row, key.slice(7) as (typeof BANDS)[number]) ?? "—";
    case "channels2g":
    case "channels5g":
    case "channels6g":
      return <span className="mono">{row?.[key] || "—"}</span>;
    default:
      return "—";
  }
}

function fmtClockOffset(secs: number): string {
  const a = Math.abs(secs);
  if (a < 2) return "in sync";
  const when = secs > 0 ? "ahead" : "behind";
  return `${fmtDuration(a)} ${when}`;
}

function ntpLabel(ntp: StatusHost["ntp"] | undefined): string {
  if (!ntp) return "not managed";
  const target = ntp.mode === "default" ? "OpenWrt's default servers" : "the configured servers";
  switch (ntp.result) {
    case "changed":
    case "unchanged":
      return `Using ${target} (checked ${fmtAgo(ntp.ago)})`;
    case "unreachable":
      return `Not switched: ${ntp.detail.replace(/^unreachable /, "")} did not answer with a synchronised time`;
    default:
      return `Error: ${ntp.detail || ntp.result}`;
  }
}

const HISTORY_RANGES = ["1h", "24h", "7d", "30d"] as const;
type HistoryRange = (typeof HISTORY_RANGES)[number];

const sampleNum = (s: ApSample, key: "clients" | "busy" | "noise", b: Band): number =>
  (s[`${key}${b}` as keyof ApSample] as number | null) ?? 0;

// Byte counter deltas between samples as a rate (bytes per second).
function counterRate(samples: ApSample[], key: "rx_bytes" | "tx_bytes"): ChartPoint[] {
  const out: ChartPoint[] = [];
  for (let i = 1; i < samples.length; i++) {
    const a = samples[i - 1];
    const b = samples[i];
    const av = a[key];
    const bv = b[key];
    const dt = b.ts - a.ts;
    // A reset (reboot) makes the counter go backwards: skip that step.
    if (dt <= 0 || av == null || bv == null || bv < av) continue;
    out.push({ ts: b.ts, v: (bv - av) / dt });
  }
  return out;
}

const RANGE_SECONDS: Record<HistoryRange, number> = { "1h": 3600, "24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400 };
const RANGE_NOTE: Record<HistoryRange, string> = {
  "1h": "Last hour",
  "24h": "Last 24 hours",
  "7d": "Last 7 days",
  "30d": "Last 30 days",
};

const rateTick = (v: number) => fmtBytes(v).replace(".0 ", " ");

function HostHistory({ hostId }: { hostId: string }) {
  const [range, setRange] = useState<HistoryRange>("24h");
  // `at` pins the x axis to the range ending when the samples were fetched.
  const [data, setData] = useState<{ samples: ApSample[]; at: number } | null>(null);

  useEffect(() => {
    let live = true;
    setData(null);
    const done = (samples: ApSample[]) => live && setData({ samples, at: Date.now() / 1000 });
    apiGet<{ samples: ApSample[] }>(`/api/v1/hosts/${encodeURIComponent(hostId)}/history?range=${range}`)
      .then((r) => done(r.samples))
      .catch(() => done([]));
    return () => {
      live = false;
    };
  }, [hostId, range]);

  const samples = data?.samples ?? null;
  const s = samples ?? [];
  const xMax = data?.at;
  const xMin = xMax == null ? undefined : xMax - RANGE_SECONDS[range];
  const bandSeries = (key: "clients" | "busy"): ChartSeries[] =>
    BANDS.map((b) => ({
      label: bandLabel(b),
      points: s.map((x) => ({ ts: x.ts, v: sampleNum(x, key, b) })).filter((p) => p.v >= 0),
    })).filter((x) => x.points.length > 0);
  const clients = bandSeries("clients").filter((x) => x.points.some((p) => p.v > 0));
  const busy = bandSeries("busy");
  const load: ChartSeries[] = [
    { label: "Load (1 min)", points: s.filter((x) => x.load1 != null).map((x) => ({ ts: x.ts, v: x.load1 as number })) },
  ];
  const uplink: ChartSeries[] = [
    { label: "Download", points: counterRate(s, "rx_bytes") },
    { label: "Upload", points: counterRate(s, "tx_bytes") },
  ];

  return (
    <div className="stack" style={{ gap: 14 }}>
      <div className="row" style={{ justifyContent: "space-between", alignItems: "center" }}>
        <div>
          <h3 className="section-title">History</h3>
          <p className="hint" style={{ margin: "2px 0 0" }}>
            {RANGE_NOTE[range]}
          </p>
        </div>
        <Segmented<HistoryRange>
          label="History range"
          value={range}
          onChange={setRange}
          options={HISTORY_RANGES.map((r) => ({ value: r, label: r }))}
        />
      </div>
      {samples === null ? (
        <span className="hint">Loading…</span>
      ) : s.length === 0 ? (
        <span className="hint">No history for this range yet. The controller starts recording on its next poll.</span>
      ) : (
        <div className="chart-cards">
          <div className="chart-block">
            <h3 className="chart-title">
              Clients <span>(connected)</span>
            </h3>
            <LineChart label="Clients per band" series={clients} xMin={xMin} xMax={xMax} integer />
          </div>
          <div className="chart-block">
            <h3 className="chart-title">
              Channel busy <span>(%)</span>
            </h3>
            <LineChart
              label="Channel busy per band, percent"
              series={busy}
              xMin={xMin}
              xMax={xMax}
              yMin={0}
              yMax={100}
              format={(v) => `${Math.round(v)}%`}
            />
          </div>
          <div className="chart-block">
            <h3 className="chart-title">
              Uplink throughput <span>(per second)</span>
            </h3>
            <LineChart
              label="Uplink throughput per second"
              series={uplink}
              xMin={xMin}
              xMax={xMax}
              format={(v) => `${fmtBytes(v)}/s`}
              tickFormat={rateTick}
            />
          </div>
          <div className="chart-block">
            <h3 className="chart-title">
              Load <span>(1-min average)</span>
            </h3>
            <LineChart label="System load, 1-minute average" series={load} xMin={xMin} xMax={xMax} yMin={0} />
          </div>
        </div>
      )}
    </div>
  );
}

export default function DevicesPage() {
  const { cfg, statusBy, hosts, deploys, polledAgo, polling, pollNow, save } = useData();
  const { confirm } = useUi();
  const [filter, setFilter] = useState<Filter>("all");
  const [q, setQ] = useState("");
  const [selected, setSelected] = useState<string | null>(cfg.hosts[0]?.id ?? null);
  const [dialog, setDialog] = useState<{ kind: DialogKind; host: Host } | null>(null);

  const iv = cfg.global.interval;
  const rows = cfg.hosts.map((h) => ({ h, row: statusBy.get(h.id), state: hostLineState(h, statusBy.get(h.id), iv) }));
  const count = (s: LineState) => rows.filter((r) => r.state === s).length;
  const online = count("online");
  const offline = count("offline");
  const polled = rows.filter((r) => r.state !== "disabled").length;

  const clients = useMemo(() => collectClients(cfg, hosts), [cfg, hosts]);
  const byBand = BANDS.map((b) => ({ b, n: clients.filter((c) => c.band === b).length })).filter((x) => x.n > 0);
  const pending = cfg.groups.filter((g) => deploys[g.id]?.pending && g.host.length && g.wifi.length);

  const shown = rows.filter(
    (r) =>
      (filter === "all" || (filter === "online" ? r.state === "online" : r.state === "offline")) &&
      matches(q, r.h.name, r.h.ipaddr, r.row?.model, r.row?.hostname),
  );

  const extraCols = cfg.global.column.filter((c) => !FIXED.has(c) && DEVICE_COLUMNS.some((d) => d.key === c));
  const sel = rows.find((r) => r.h.id === selected) ?? rows[0];

  const addDevice = () =>
    setDialog({
      kind: "add",
      host: {
        id: nextId("host", cfg.hosts),
        enabled: true,
        name: "",
        ipaddr: "",
        port: 22,
        username: "root",
        password: "",
        usekeyfile: false,
        keyfile: "/root/.ssh/id_dropbear",
        url: "",
        trunk_port: "",
        mgmt_vlan: 1,
        dumb_ap: true,
      },
    });

  const remove = async (h: Host) => {
    const inGroups = cfg.groups.filter((g) => g.host.includes(h.id));
    const ok = await confirm({
      title: `Remove ${hostLabel(h)}?`,
      body: (
        <p>
          The controller stops polling and deploying to <span className="mono">{h.ipaddr}</span>
          {inGroups.length > 0 && <> and drops it from {inGroups.map((g) => g.name || g.id).join(", ")}</>}. The AP
          itself keeps its current configuration.
        </p>
      ),
      confirmLabel: "Remove device",
      danger: true,
    });
    if (!ok) return;
    await save(
      {
        ...cfg,
        hosts: cfg.hosts.filter((x) => x.id !== h.id),
        groups: cfg.groups.map((g) => ({ ...g, host: g.host.filter((x) => x !== h.id) })),
      },
      `Removed ${hostLabel(h)}`,
    );
    if (selected === h.id) setSelected(null);
  };

  return (
    <div className="page">
      <header className="page-head">
        <div>
          <h1>Devices</h1>
          <p>
            {cfg.hosts.length === 0
              ? "No access points yet"
              : `${online} of ${polled} access points reachable · polled ${fmtAgo(polledAgo)}`}
          </p>
        </div>
        <div className="row">
          <button type="button" className="btn" onClick={() => void pollNow()} disabled={polling}>
            {polling ? <span className="spinner" aria-hidden="true" /> : <Icon name="refresh" />}
            {polling ? "Polling…" : "Poll now"}
          </button>
          <button type="button" className="btn btn-primary" onClick={addDevice}>
            <Icon name="plus" />
            Add device
          </button>
        </div>
      </header>

      {cfg.hosts.length === 0 ? (
        <div className="card">
          <Empty
            title="Add your first access point"
            action={
              <button type="button" className="btn btn-primary" onClick={addDevice}>
                <Icon name="plus" />
                Add device
              </button>
            }
          >
            The controller reaches each AP over SSH to read status and push Wi-Fi config.
          </Empty>
        </div>
      ) : (
        <>
          <div className="stats">
            <div className="card stat">
              <span className="stat-label">Reachable</span>
              <span className="stat-value">
                {online}
                <small> / {polled}</small>
              </span>
              <div className="segbar" aria-hidden="true">
                {rows
                  .filter((r) => r.state !== "disabled")
                  .map((r) => (
                    <span key={r.h.id} className={r.state === "offline" ? "off" : r.state === "unknown" ? "unk" : ""} />
                  ))}
              </div>
            </div>
            <div className="card stat">
              <span className="stat-label">Unreachable</span>
              <span className={`stat-value${offline ? " bad" : ""}`}>{offline}</span>
              <span className="stat-note">
                {offline === 0
                  ? "Every polled AP answered"
                  : rows
                      .filter((r) => r.state === "offline")
                      .map((r) => `${hostLabel(r.h)} · silent ${fmtDuration(r.row?.lastcontact)}`)
                      .join(", ")}
              </span>
            </div>
            <div className="card stat">
              <span className="stat-label">Wireless clients</span>
              <span className="stat-value">{clients.length}</span>
              <span className="stat-note">
                {byBand.length ? byBand.map((x) => `${x.n} on ${bandLabel(x.b)}`).join(" · ") : "None connected"}
              </span>
            </div>
            <a className="card stat" href="#/groups">
              <span className="stat-label">Undeployed changes</span>
              <span className="stat-value">
                {pending.length}
                <small> {pending.length === 1 ? "group" : "groups"}</small>
              </span>
              <span className="stat-note">
                {pending.length ? pending.map((g) => g.name || g.id).join(", ") : "APs match saved config"}
              </span>
            </a>
          </div>

          <section className="card" aria-label="Access points">
            <div className="toolbar">
              <Segmented<Filter>
                label="Filter by status"
                value={filter}
                onChange={setFilter}
                options={[
                  { value: "all", label: `All ${rows.length}` },
                  { value: "online", label: `Online ${online}` },
                  { value: "offline", label: `Unreachable ${offline}` },
                ]}
              />
              <SearchBox value={q} onChange={setQ} label="Filter devices" placeholder="Name, IP or model" />
            </div>
            <div className="table-wrap table-scroll">
              <table className="data">
                <thead>
                  <tr>
                    <th scope="col">Device</th>
                    <th scope="col">Status</th>
                    <th scope="col">Clients</th>
                    {extraCols.map((c) => (
                      <th key={c} scope="col">
                        {columnLabel(DEVICE_COLUMNS, c)}
                      </th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {shown.map(({ h, row, state }) => {
                    const per = BANDS.map((b) => clientCount(row, b)).filter((n): n is number => n !== undefined);
                    const isSel = sel?.h.id === h.id;
                    return (
                      <tr
                        key={h.id}
                        className={`clickable${isSel ? " selected" : ""}`}
                        onClick={() => setSelected(h.id)}
                      >
                        <td>
                          <button
                            type="button"
                            className="row-button cell-title"
                            aria-pressed={isSel}
                            onClick={(e) => {
                              e.stopPropagation();
                              setSelected(h.id);
                            }}
                          >
                            <strong>{hostLabel(h)}</strong>
                            <span>{row?.model || h.ipaddr}</span>
                          </button>
                        </td>
                        <td>
                          <StatusChip state={state} />
                        </td>
                        <td>
                          {per.length ? (
                            <>
                              <strong>{per.reduce((a, b) => a + b, 0)}</strong>{" "}
                              <span className="hint">{per.length > 1 ? per.join(" · ") : ""}</span>
                            </>
                          ) : (
                            "—"
                          )}
                        </td>
                        {extraCols.map((c) => (
                          <td key={c}>{cellFor(c, row, h)}</td>
                        ))}
                      </tr>
                    );
                  })}
                </tbody>
              </table>
              {shown.length === 0 && <Empty title="No devices match">Try another filter or search.</Empty>}
            </div>
          </section>

          {sel && (
            <DevicePanel
              key={sel.h.id}
              host={sel.h}
              row={sel.row}
              state={sel.state}
              onAction={(kind) => setDialog({ kind, host: sel.h })}
              onRemove={() => void remove(sel.h)}
            />
          )}
        </>
      )}

      {dialog?.kind === "ping" && <PingDialog host={dialog.host} onClose={() => setDialog(null)} />}
      {dialog?.kind === "script" && <ScriptDialog host={dialog.host} onClose={() => setDialog(null)} />}
      {dialog?.kind === "firmware" && <FirmwareDialog host={dialog.host} onClose={() => setDialog(null)} />}
      {(dialog?.kind === "edit" || dialog?.kind === "add") && (
        <HostEditor
          initial={dialog.host}
          isNew={dialog.kind === "add"}
          onClose={() => {
            if (dialog.kind === "add") setSelected(dialog.host.id);
            setDialog(null);
          }}
        />
      )}
    </div>
  );
}

function DevicePanel({
  host,
  row,
  state,
  onAction,
  onRemove,
}: {
  host: Host;
  row: StatusHost | undefined;
  state: LineState;
  onAction: (k: DialogKind) => void;
  onRemove: () => void;
}) {
  const [activity, setActivity] = useState<ActivityPoint[] | null>(null);
  const reachable = state === "online";
  const href = safeHref(host.url);

  useEffect(() => {
    let live = true;
    apiGet<{ activity: ActivityPoint[] }>(`/api/v1/hosts/${encodeURIComponent(host.id)}/activity`)
      .then((r) => live && setActivity(r.activity.slice(-24)))
      .catch(() => live && setActivity([]));
    return () => {
      live = false;
    };
  }, [host.id, row?.lastcontact]);

  const missed = activity?.filter((a) => !a.value).length ?? 0;
  const summary = !activity
    ? "Loading…"
    : activity.length === 0
      ? "No poll history yet"
      : missed === 0
        ? `Answered all ${activity.length} hourly polls`
        : `Missed ${missed} of ${activity.length} hourly polls`;

  const radios = BANDS.filter((b) => row?.[`channels${b}`] || clientCount(row, b) !== undefined).map((b) => {
    const n = clientCount(row, b) ?? 0;
    return { b, ch: row?.[`channels${b}`] || "—", clients: n === 0 ? "No clients" : `${n} client${n === 1 ? "" : "s"}` };
  });

  const facts: [string, string][] = [
    ["MAC", row?.mac || "—"],
    ["Hostname", row?.hostname || "—"],
    ["Software", row?.software || "—"],
    ["Load", row?.load || "—"],
    ["Uptime", reachable ? fmtDuration(row?.uptime) : "—"],
    ["Clock", row?.clock_offset == null ? "—" : fmtClockOffset(row.clock_offset)],
    ["Time sync", ntpLabel(row?.ntp)],
    ["SSH", `${host.username}@${host.ipaddr}:${host.port}`],
    ["Trunk port", host.trunk_port || "none (no VLANs)"],
    ["Mgmt VLAN", `${host.mgmt_vlan} (untagged)`],
    ["Mode", host.dumb_ap ? "Dumb AP" : "Router services on"],
  ];

  return (
    <section className="card device-detail" aria-labelledby="device-detail-name">
      <div className="device-head">
        <div className="device-title">
          <span className="device-icon" aria-hidden="true">
            <Icon name="devices" size={22} />
          </span>
          <div style={{ minWidth: 0 }}>
            <div className="row" style={{ gap: 10 }}>
              <h2 id="device-detail-name">{hostLabel(host)}</h2>
              <StatusChip state={state} />
            </div>
            <p className="muted" style={{ margin: "2px 0 0", fontSize: "0.8125rem" }}>
              {row?.model ? `${row.model} · ` : ""}
              <span className="mono">{host.ipaddr}</span>
            </p>
          </div>
        </div>
        <div className="row">
          <button type="button" className="btn" disabled={!reachable} onClick={() => onAction("ping")}>
            <Icon name="ping" />
            Ping
          </button>
          <button type="button" className="btn" disabled={!reachable} onClick={() => onAction("script")}>
            <Icon name="terminal" />
            Run script
          </button>
          <button type="button" className="btn" disabled={!reachable} onClick={() => onAction("firmware")}>
            <Icon name="chip" />
            Firmware
          </button>
          <button type="button" className="btn" onClick={() => onAction("edit")}>
            <Icon name="edit" />
            Edit
          </button>
          {href && (
            <a href={href} target="_blank" rel="noreferrer" className="btn btn-quiet">
              Open LuCI
              <Icon name="external" size={14} />
            </a>
          )}
        </div>
      </div>
      {!reachable && state !== "disabled" && (
        <p className="hint" style={{ margin: "-12px 0 0" }}>
          Ping, scripts and firmware need the AP to answer a poll first.
        </p>
      )}

      <div className="device-tiles">
        <div className="tile tile-wide">
          <div className="row" style={{ justifyContent: "space-between" }}>
            <h3>Reachability</h3>
            <span className="hint">hourly, last 24 h</span>
          </div>
          <div className="bars" role="img" aria-label={summary}>
            {activity?.map((a) => (
              <span key={a.timestamp} className={a.value ? "" : "miss"} title={new Date(a.timestamp * 1000).toLocaleString()} />
            ))}
          </div>
          <span className="hint">{summary}</span>
        </div>
        {radios.map((r) => (
          <div key={r.b} className="tile">
            <h3>{bandLabel(r.b)}</h3>
            <span className="tile-value mono">ch {r.ch}</span>
            <span className="hint">{r.clients}</span>
          </div>
        ))}
        <div className="tile">
          <h3>Uptime</h3>
          <span className="tile-value">{reachable ? fmtDuration(row?.uptime) : "—"}</span>
          <span className="hint">
            load <span className="mono">{row?.load ? row.load.split(" ").join(" · ") : "—"}</span>
          </span>
        </div>
      </div>

      <HostHistory hostId={host.id} />

      <div className="stack" style={{ gap: 6 }}>
        <h3 className="section-title">Details</h3>
        <dl className="facts facts-cols">
          {facts.map(([k, v]) => (
            <div key={k}>
              <dt>{k}</dt>
              <dd>{v}</dd>
            </div>
          ))}
        </dl>
      </div>

      <button type="button" className="btn btn-link-danger" style={{ alignSelf: "flex-start" }} onClick={onRemove}>
        <Icon name="trash" size={15} />
        Remove device
      </button>
    </section>
  );
}
