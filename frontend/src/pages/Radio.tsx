import { useCallback, useEffect, useMemo, useState } from "react";
import { apiGet, apiPostJson } from "../api";
import { useData } from "../data";
import { bandLabel, fmtAgo, fmtDate } from "../format";
import type { BandPolicy, RadioOverride, RfApplyResult, RfFallback, RfMode, RfNeighbor, RfOverview, RfPlan, RfRadio, RfSettings } from "../types";
import { Empty, errMsg, Icon, Segmented, Switch, useUi } from "../ui";

const BANDS = ["2g", "5g", "6g"] as const;
const WIDTHS = [0, 20, 40, 80, 160];

export const RF_DEFAULTS: RfSettings = {
  mode: "auto",
  country: "US",
  allow_dfs: false,
  channels_2g: [1, 6, 11],
  window_start: "03:00",
  window_end: "05:00",
  min_improvement_pct: 20,
  tx_power_control: false,
  tx_target_dbm: -70,
  tx_min_dbm: 8,
  neighbor_reports: true,
  bands: {
    "2g": { enabled: true, channel: 0, width: 0, txpower: 0 },
    "5g": { enabled: true, channel: 0, width: 0, txpower: 0 },
    "6g": { enabled: true, channel: 0, width: 0, txpower: 0 },
  },
};

const MODE_HELP: Record<RfMode, string> = {
  auto: "Scans, plans and moves radios in the maintenance window.",
  recommend: "Scans and plans in the maintenance window; you apply the plan.",
  off: "Never scans or moves radios. Fixed values below still deploy.",
};

function widthLabel(w: number): string {
  return w ? `${w} MHz` : "Keep AP's";
}

function chanRange(chans: number[]): string {
  if (!chans.length) return "–";
  return chans.length === 1 ? String(chans[0]) : `${chans[0]}–${chans[chans.length - 1]}`;
}

function fallbackState(f: RfFallback): string {
  if (f.active) return "active";
  if (f.saved) return "saved; active after the radio next restarts";
  return "not saved on the AP yet";
}

function rssi(v: number | null | undefined): string {
  return v === null || v === undefined ? "–" : `${Math.round(v)} dBm`;
}

function heard(v: number | null, measuredAt: number, skipped: string): string {
  if (v !== null && v !== undefined) return rssi(v);
  if (!measuredAt) return skipped === "dfs" ? "not measured (DFS channel)" : "not measured";
  return "not heard";
}

function measured(n: RfNeighbor): string {
  const ats = [n.measured_a, n.measured_b].filter((x) => x > 0);
  if (!ats.length) return "never";
  return fmtAgo(Math.round(Date.now() / 1000 - Math.min(...ats)));
}

export default function RadioPage() {
  const { cfg, save } = useData();
  const { toast, confirm } = useUi();
  const [ov, setOv] = useState<RfOverview | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const saved = useMemo(() => ({ ...RF_DEFAULTS, ...(cfg.rf ?? {}) }), [cfg.rf]);
  const [rf, setRf] = useState<RfSettings>(saved);
  useEffect(() => setRf(saved), [saved]);
  const dirty = JSON.stringify(rf) !== JSON.stringify(saved);

  const load = useCallback(async () => {
    try {
      setOv(await apiGet<RfOverview>("/api/v1/rf"));
    } catch (e) {
      toast(`Couldn’t load radio data: ${errMsg(e)}`, "error");
    }
  }, [toast]);

  useEffect(() => {
    void load();
  }, [load]);

  const run = async (label: string, fn: () => Promise<void>) => {
    setBusy(label);
    try {
      await fn();
    } catch (e) {
      const m = errMsg(e);
      toast(m.includes("409") ? "Radio management is busy; try again shortly." : `${label} failed: ${m}`, "error");
    } finally {
      setBusy(null);
      void load();
    }
  };

  const scan = async (trigger: boolean) => {
    if (
      trigger &&
      !(await confirm({
        title: "Scan now?",
        body: "Each radio leaves its channel for a few tens of milliseconds per channel scanned. Clients stay connected but may notice a short stall. The scheduled scan runs in the maintenance window.",
        confirmLabel: "Scan now",
      }))
    )
      return;
    await run(trigger ? "Scan" : "Refresh", async () => {
      const r = await apiPostJson<{ results: { host: string; ok: boolean; error?: string }[] }>(
        `/api/v1/rf/scan?trigger=${trigger}`,
      );
      const bad = r.results.filter((x) => !x.ok);
      if (bad.length) toast(`${bad.length} AP${bad.length === 1 ? "" : "s"} failed: ${bad.map((b) => `${b.host}: ${b.error}`).join("; ")}`, "error");
      else toast(trigger ? "Scan finished" : "Radio data refreshed");
    });
  };

  const plan = () =>
    run("Plan", async () => {
      const p = await apiPostJson<RfPlan>("/api/v1/rf/plan");
      toast(p.proposed.length ? `Plan ready: ${p.proposed.length} change${p.proposed.length === 1 ? "" : "s"}` : "Current channels are already the best plan");
    });

  const apply = async (force: boolean) => {
    const p = ov?.plan;
    if (!p) return;
    const list = force ? p.proposed : p.changes;
    const arms = p.arm?.length ?? 0;
    const n = list.length + Object.keys(p.power).length + arms;
    if (
      !(await confirm({
        title: `Apply ${n} radio change${n === 1 ? "" : "s"}?`,
        body:
          "Radios switch channel with a channel switch announcement, so most clients follow without reconnecting. A radio that cannot switch live restarts, which drops its clients for a few seconds. DFS channels listen for radar for 1–10 minutes first." +
          (arms ? " Radar fallback channels are saved on the AP without a restart; they take effect when the radio next restarts." : ""),
        confirmLabel: "Apply",
      }))
    )
      return;
    await run("Apply", async () => {
      const r = await apiPostJson<{ results: RfApplyResult[] }>(`/api/v1/rf/apply${force ? "?force=true" : ""}`);
      const bad = r.results.filter((x) => !x.ok);
      toast(bad.length ? `${bad.length} change${bad.length === 1 ? "" : "s"} failed` : `Applied ${r.results.length} change${r.results.length === 1 ? "" : "s"}`, bad.length ? "error" : "ok");
    });
  };

  const setOverride = async (host: string, band: string, patch: Partial<RadioOverride>) => {
    const hosts = cfg.hosts.map((h) => {
      if (h.id !== host) return h;
      const cur: RadioOverride = h.radios?.[band] ?? { enabled: true, channel: 0, txpower: 0 };
      return { ...h, radios: { ...(h.radios ?? {}), [band]: { ...cur, ...patch } } };
    });
    await save({ ...cfg, hosts }, "Radio override saved. Deploy the AP’s group to apply it.");
  };

  const setBand = (band: string, patch: Partial<BandPolicy>) =>
    setRf({ ...rf, bands: { ...rf.bands, [band]: { ...(rf.bands[band] ?? RF_DEFAULTS.bands[band]), ...patch } } });

  const radios = ov?.radios ?? [];
  const label = (key: string) => {
    const r = radios.find((x) => x.key === key);
    return r ? `${r.name} ${bandLabel(r.band)}` : key;
  };
  const countryMismatch = radios.filter((r) => rf.country && r.country !== rf.country && r.scanned_at);
  const p = ov?.plan ?? null;

  return (
    <div className="page">
      <header className="page-head">
        <div>
          <h1>Radio &amp; channels</h1>
          <p>
            Channels, widths and transmit power for every AP. APs that hear each other get different channels, picked from
            what each AP measured: other APs it hears, and how busy each channel is.
          </p>
        </div>
        <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
          <button type="button" className="btn" disabled={!!busy} onClick={() => void scan(false)} title="Read each AP’s radio state without scanning">
            {busy === "Refresh" ? <span className="spinner" aria-hidden="true" /> : <Icon name="refresh" />}
            Refresh
          </button>
          <button type="button" className="btn" disabled={!!busy} onClick={() => void scan(true)}>
            {busy === "Scan" ? <span className="spinner" aria-hidden="true" /> : <Icon name="search" />}
            Scan now
          </button>
          <button type="button" className="btn btn-primary" disabled={!!busy || !radios.length} onClick={() => void plan()}>
            {busy === "Plan" && <span className="spinner" aria-hidden="true" />}
            Plan channels
          </button>
        </div>
      </header>

      {ov?.busy && (
        <div className="banner" role="status">
          <Icon name="refresh" size={20} />
          <div className="banner-text">
            <strong>Radio management is working</strong>
            {ov.activity || "A scan or channel change is running."}
          </div>
        </div>
      )}

      {countryMismatch.length > 0 && (
        <div className="banner" role="status">
          <Icon name="alert" size={20} />
          <div className="banner-text">
            <strong>Country {rf.country} is not on every AP yet</strong>
            {countryMismatch.map((r) => `${r.name} ${bandLabel(r.band)} (${r.country || "unset"})`).join(", ")}. Until a deploy
            sets it, those radios may only use the channels every country allows. Deploy their groups, then refresh.
          </div>
        </div>
      )}

      {p && (
        <section className="card card-pad" aria-labelledby="plan-h">
          <div className="row" style={{ justifyContent: "space-between", flexWrap: "wrap", gap: 12 }}>
            <div>
              <h2 id="plan-h" style={{ margin: 0 }}>
                Channel plan
              </h2>
              <p className="muted" style={{ margin: "4px 0 0" }}>
                Made {fmtDate(p.at)}. Interference score {p.cost_current ?? "–"} → {p.cost_planned}
                {p.cost_current !== null && ` (${p.improvement_pct}% better)`}.
                {p.applied_at ? ` Applied ${fmtDate(p.applied_at)}.` : ""}
              </p>
            </div>
            <div className="row" style={{ gap: 8 }}>
              {p.hold && p.proposed.length > 0 && (
                <button type="button" className="btn" disabled={!!busy} onClick={() => void apply(true)}>
                  Apply anyway
                </button>
              )}
              <button
                type="button"
                className="btn btn-primary"
                disabled={!!busy || (!p.changes.length && !Object.keys(p.power).length && !p.arm?.length) || !!p.applied_at}
                onClick={() => void apply(false)}
              >
                {busy === "Apply" && <span className="spinner" aria-hidden="true" />}
                Apply plan
              </button>
            </div>
          </div>
          {p.bands && Object.entries(p.bands).some(([, b]) => b.proposed > 0) && (
            <ul className="hint">
              {Object.entries(p.bands)
                .filter(([, b]) => b.proposed > 0)
                .map(([band, b]) => (
                  <li key={band}>
                    {bandLabel(band)}: {b.proposed} move{b.proposed === 1 ? "" : "s"}, interference {b.cost_current ?? "–"} →{" "}
                    {b.cost_planned}
                    {b.cost_current !== null && ` (${b.improvement_pct}% better)`}
                    {b.hold && `: kept, below the ${rf.min_improvement_pct}% threshold`}
                  </li>
                ))}
            </ul>
          )}
          {!p.proposed.length && !Object.keys(p.power).length && <p className="hint">Every radio is already on its best channel.</p>}
          {p.fallbacks && Object.keys(p.fallbacks).length > 0 && (
            <ul className="hint">
              {Object.entries(p.fallbacks).map(([key, f]) => (
                <li key={key}>
                  If radar hits {label(key)}, it moves to channel{f.channels.length > 1 ? "s" : ""} {chanRange(f.channels)} (no
                  radar check there, so no outage): {p.arm?.includes(key) ? "applying the plan saves this on the AP" : fallbackState(f)}.
                </li>
              ))}
            </ul>
          )}
          {p.conflicts.length > 0 && (
            <ul className="hint">
              {p.conflicts.map((c) => (
                <li key={`${c.a}-${c.b}`}>
                  {label(c.a)} and {label(c.b)} still overlap (heard at {rssi(c.rssi)}): there are not enough free channels at this
                  width. A narrower width, DFS channels or a lower transmit power would separate them.
                </li>
              ))}
            </ul>
          )}
          {p.results && p.results.length > 0 && (
            <ul className="hint">
              {p.results.map((r) => (
                <li key={r.key}>
                  {r.ok ? "✓" : "✗"} {label(r.key)}: {r.message}
                </li>
              ))}
            </ul>
          )}
        </section>
      )}

      <section className="card" aria-labelledby="radios-h">
        <div className="card-head">
          <div>
            <h2 id="radios-h">Radios</h2>
            <p>
              Pin a channel or power to keep the planner off it. A pin or a disabled radio reaches the AP with its group’s
              next deploy.
            </p>
          </div>
        </div>
        <div className="table-wrap">
          <table className="data">
            <thead>
              <tr>
                <th scope="col">Access point</th>
                <th scope="col">Band</th>
                <th scope="col">Channel</th>
                <th scope="col">Plan</th>
                <th scope="col">Power</th>
                <th scope="col">Busy</th>
                <th scope="col">Clients</th>
                <th scope="col">Pin channel</th>
                <th scope="col">Pin power</th>
                <th scope="col">On</th>
              </tr>
            </thead>
            <tbody>
              {radios.map((r) => (
                <RadioRow key={r.key} r={r} radar={ov?.radar[r.key] ?? []} onOverride={setOverride} />
              ))}
            </tbody>
          </table>
          {ov === null ? (
            <Empty title="Loading radios…" />
          ) : radios.length === 0 ? (
            <Empty title="No radio data yet">Refresh reads each AP’s radios; a scan also measures the neighbours.</Empty>
          ) : null}
        </div>
        <div className="card-foot">
          <span>
            {ov?.last_scan
              ? `Last ${ov.last_scan.triggered ? "scan" : "refresh"} ${fmtAgo(Math.round(Date.now() / 1000 - ov.last_scan.at))}`
              : "Never scanned"}
          </span>
          <span>{ov?.window_day ? `Maintenance window last ran ${ov.window_day}` : ""}</span>
        </div>
      </section>

      <section className="card" aria-labelledby="neigh-h">
        <div className="card-head">
          <div>
            <h2 id="neigh-h">Who hears whom</h2>
            <p>
              Signal level at which each AP hears the other in its scans. Louder than about −82 dBm means they share airtime on a
              common channel. A radio on a DFS channel cannot scan, so its last scan from another channel is used; a pair never
              measured is planned as if the APs hear each other.
            </p>
          </div>
        </div>
        <div className="table-wrap">
          <table className="data">
            <thead>
              <tr>
                <th scope="col">Band</th>
                <th scope="col">Access point A</th>
                <th scope="col">Access point B</th>
                <th scope="col">A hears B</th>
                <th scope="col">B hears A</th>
                <th scope="col">Measured</th>
              </tr>
            </thead>
            <tbody>
              {(ov?.neighbors ?? []).map((n) => (
                <tr key={`${n.a}-${n.b}`}>
                  <td>{bandLabel(n.band)}</td>
                  <td>{label(n.a)}</td>
                  <td>{label(n.b)}</td>
                  <td>{heard(n.rssi_ab, n.measured_a, n.skipped_a)}</td>
                  <td>{heard(n.rssi_ba, n.measured_b, n.skipped_b)}</td>
                  <td>{measured(n)}</td>
                </tr>
              ))}
            </tbody>
          </table>
          {ov && !ov.neighbors.length && <Empty title="No managed APs heard each other">Run a scan to measure them.</Empty>}
        </div>
        {ov && Object.keys(ov.foreign).length > 0 && (
          <details className="advanced" style={{ padding: "0 16px 16px" }}>
            <summary>Other networks nearby</summary>
            {Object.entries(ov.foreign).map(([key, list]) => (
              <div key={key} style={{ marginTop: 12 }}>
                <strong>{label(key)}</strong>
                <table className="data">
                  <tbody>
                    {list.map((f) => (
                      <tr key={f.bssid}>
                        <td>{f.ssid || <span className="muted">(hidden)</span>}</td>
                        <td className="mono">
                          {f.bssid}
                          {f.bssids && f.bssids > 1 ? <span className="hint"> +{f.bssids - 1}</span> : null}
                        </td>
                        <td>
                          ch {f.channel} · {f.width} MHz
                        </td>
                        <td>{rssi(f.signal)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ))}
          </details>
        )}
      </section>

      <section className="card card-pad section-split" aria-labelledby="rfmode-h">
        <div>
          <h2 id="rfmode-h">Channel planning</h2>
          <p>
            In the maintenance window (controller time) the APs scan, one at a time, and the planner picks channels. A plan only
            moves radios when it cuts interference by the threshold, so channels stay put from day to day.
          </p>
        </div>
        <div className="stack" style={{ gap: 12 }}>
          <Segmented<RfMode>
            label="Planning mode"
            value={rf.mode}
            onChange={(mode) => setRf({ ...rf, mode })}
            options={[
              { value: "auto", label: "Automatic" },
              { value: "recommend", label: "Recommend" },
              { value: "off", label: "Off" },
            ]}
          />
          <span className="hint">{MODE_HELP[rf.mode]}</span>
          <div className="field-row">
            <label className="field">
              Window start
              <input type="time" value={rf.window_start} onChange={(e) => setRf({ ...rf, window_start: e.target.value })} />
            </label>
            <label className="field">
              Window end
              <input type="time" value={rf.window_end} onChange={(e) => setRf({ ...rf, window_end: e.target.value })} />
            </label>
            <label className="field">
              Move only if better by
              <span className="affix">
                <input
                  type="number"
                  min={0}
                  max={100}
                  value={rf.min_improvement_pct}
                  onChange={(e) => setRf({ ...rf, min_improvement_pct: Math.min(100, Math.max(0, Number(e.target.value) || 0)) })}
                />
                <span className="affix-text">%</span>
              </span>
            </label>
          </div>
          <div className="field-row">
            <label className="field">
              Country
              <input
                type="text"
                className="mono"
                maxLength={2}
                value={rf.country}
                onChange={(e) => setRf({ ...rf, country: e.target.value.toUpperCase().replace(/[^A-Z0-9]/g, "") })}
              />
              <span className="hint">Two-letter code; sets the legal channels and power. Empty leaves the APs’ own.</span>
            </label>
          </div>
          <fieldset className="field">
            <legend>2.4 GHz channels</legend>
            <div className="chips">
              {Array.from({ length: 13 }, (_, i) => i + 1).map((ch) => {
                const on = rf.channels_2g.includes(ch);
                return (
                  <button
                    key={ch}
                    type="button"
                    className="toggle-chip"
                    aria-pressed={on}
                    onClick={() =>
                      setRf({
                        ...rf,
                        channels_2g: on ? rf.channels_2g.filter((c) => c !== ch) : [...rf.channels_2g, ch].sort((a, b) => a - b),
                      })
                    }
                  >
                    {ch}
                  </button>
                );
              })}
            </div>
            <span className="hint">1, 6 and 11 are the only 2.4 GHz channels that don’t overlap.</span>
          </fieldset>
          <div className="switch-list">
            <Switch
              label="Use DFS channels"
              help="More 5 GHz channels, but the AP must listen for radar for 1–10 minutes before using one, and leaves it when radar appears."
              checked={rf.allow_dfs}
              onChange={(v) => setRf({ ...rf, allow_dfs: v })}
            />
            <Switch
              label="Transmit power control"
              help="Lower the power of APs whose third-loudest neighbour hears them above the target, so cells overlap less."
              checked={rf.tx_power_control}
              onChange={(v) => setRf({ ...rf, tx_power_control: v })}
            />
            <Switch
              label="802.11k neighbour reports"
              help="Tell clients which other APs carry the same SSID, so they roam faster. Steered SSIDs get theirs from usteer."
              checked={rf.neighbor_reports}
              onChange={(v) => setRf({ ...rf, neighbor_reports: v })}
            />
          </div>
          {rf.tx_power_control && (
            <div className="field-row">
              <label className="field">
                Target level at neighbours
                <span className="affix">
                  <input
                    type="number"
                    min={-90}
                    max={-50}
                    value={rf.tx_target_dbm}
                    onChange={(e) => setRf({ ...rf, tx_target_dbm: Math.min(-50, Math.max(-90, Number(e.target.value) || -70)) })}
                  />
                  <span className="affix-text">dBm</span>
                </span>
              </label>
              <label className="field">
                Lowest power
                <span className="affix">
                  <input
                    type="number"
                    min={1}
                    max={30}
                    value={rf.tx_min_dbm}
                    onChange={(e) => setRf({ ...rf, tx_min_dbm: Math.min(30, Math.max(1, Number(e.target.value) || 8)) })}
                  />
                  <span className="affix-text">dBm</span>
                </span>
              </label>
            </div>
          )}
        </div>
      </section>

      <section className="card card-pad section-split" aria-labelledby="bands-h">
        <div>
          <h2 id="bands-h">Per band</h2>
          <p>
            Values for every AP; a deploy writes them. Narrower channels leave more channels to separate APs: with two or more
            APs, 40 MHz on 5 GHz often beats 80 MHz shared.
          </p>
        </div>
        <div className="stack" style={{ gap: 16 }}>
          {BANDS.map((b) => {
            const bp = rf.bands[b] ?? RF_DEFAULTS.bands[b];
            return (
              <fieldset key={b} className="field">
                <legend>{bandLabel(b)}</legend>
                <Switch label="Radio on" checked={bp.enabled} onChange={(v) => setBand(b, { enabled: v })} />
                <div className="field-row">
                  <label className="field">
                    Width
                    <select className="input" value={bp.width} onChange={(e) => setBand(b, { width: Number(e.target.value) })}>
                      {WIDTHS.filter((w) => b !== "2g" || w <= 40).map((w) => (
                        <option key={w} value={w}>
                          {widthLabel(w)}
                        </option>
                      ))}
                    </select>
                  </label>
                  <label className="field">
                    Fixed channel
                    <input
                      type="number"
                      min={0}
                      max={233}
                      value={bp.channel}
                      onChange={(e) => setBand(b, { channel: Math.max(0, Number(e.target.value) || 0) })}
                    />
                    <span className="hint">0 = planner</span>
                  </label>
                  <label className="field">
                    Fixed power
                    <span className="affix">
                      <input
                        type="number"
                        min={0}
                        max={36}
                        value={bp.txpower}
                        onChange={(e) => setBand(b, { txpower: Math.max(0, Number(e.target.value) || 0) })}
                      />
                      <span className="affix-text">dBm</span>
                    </span>
                    <span className="hint">0 = AP’s own / planner</span>
                  </label>
                </div>
              </fieldset>
            );
          })}
        </div>
      </section>

      <div className="card save-bar">
        <span className={dirty ? "dirty" : undefined}>{dirty ? "Unsaved changes" : "All changes saved"}</span>
        <button type="button" className="btn" disabled={!dirty || !!busy} onClick={() => setRf(saved)}>
          Discard
        </button>
        <button
          type="button"
          className="btn btn-primary"
          disabled={!dirty || !!busy}
          onClick={async () => {
            setBusy("Save");
            await save({ ...cfg, rf }, "Radio settings saved. Country, width, fixed values and 802.11k reach the APs with the next deploy.");
            setBusy(null);
          }}
        >
          {busy === "Save" && <span className="spinner" aria-hidden="true" />}
          Save radio settings
        </button>
      </div>
    </div>
  );
}

function RadioRow({
  r,
  radar,
  onOverride,
}: {
  r: RfRadio;
  radar: number[];
  onOverride: (host: string, band: string, patch: Partial<RadioOverride>) => Promise<void>;
}) {
  const { cfg } = useData();
  const ovr = cfg.hosts.find((h) => h.id === r.host)?.radios?.[r.band];
  const choices = Array.from(new Set([...(r.candidates ?? []), ...(ovr?.channel ? [ovr.channel] : [])])).sort((a, b) => a - b);
  return (
    <tr>
      <td>{r.name}</td>
      <td>{bandLabel(r.band)}</td>
      <td>
        {r.channel || "–"}
        <span className="hint"> · {r.width || "?"} MHz</span>
        {radar.length > 0 && <span className="chip chip-warn" title="Radar seen; avoided for 24 hours">radar {radar.join(", ")}</span>}
        {r.dfs_channel && <span className="hint"> · DFS</span>}
        {r.fallback && (
          <div className="hint" title={`Radar fallback: ${fallbackState(r.fallback)}`}>
            radar → {chanRange(r.fallback.channels)} ({r.fallback.active ? "active" : r.fallback.saved ? "after restart" : "not saved"})
          </div>
        )}
        {r.scan_error && (
          <div className="hint" title={r.scan_error}>
            {r.scan_skipped === "dfs" ? "no scan on a DFS channel" : `scan failed: ${r.scan_error}`}
            {r.scanned_at ? `; last scan ${fmtAgo(Math.round(Date.now() / 1000 - r.scanned_at))}` : ""}
          </div>
        )}
      </td>
      <td>{r.planned ? <strong>→ {r.planned}</strong> : <span className="muted">–</span>}</td>
      <td>
        {r.txpower ? `${r.txpower} dBm` : "–"}
        {r.planned_txpower ? <strong> → {r.planned_txpower}</strong> : null}
      </td>
      <td>{r.busy ? `${r.busy}%` : "–"}</td>
      <td>{r.clients}</td>
      <td>
        <select
          className="input"
          aria-label={`Pin channel for ${r.name} ${bandLabel(r.band)}`}
          value={ovr?.channel ?? 0}
          onChange={(e) => void onOverride(r.host, r.band, { channel: Number(e.target.value) })}
        >
          <option value={0}>Planner</option>
          {choices.map((c) => (
            <option key={c} value={c}>
              {c}
            </option>
          ))}
        </select>
      </td>
      <td>
        <input
          type="number"
          className="input"
          style={{ width: 72 }}
          min={0}
          max={r.max_dbm || 36}
          aria-label={`Pin power for ${r.name} ${bandLabel(r.band)}`}
          defaultValue={ovr?.txpower ?? 0}
          onBlur={(e) => {
            const v = Math.max(0, Number(e.target.value) || 0);
            if (v !== (ovr?.txpower ?? 0)) void onOverride(r.host, r.band, { txpower: v });
          }}
        />
      </td>
      <td>
        <input
          type="checkbox"
          aria-label={`${r.name} ${bandLabel(r.band)} radio on`}
          checked={ovr?.enabled ?? true}
          onChange={(e) => void onOverride(r.host, r.band, { enabled: e.target.checked })}
        />
      </td>
    </tr>
  );
}
