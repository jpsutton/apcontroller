import { useCallback, useEffect, useMemo, useState } from "react";
import { apiGet } from "../api";
import { useData } from "../data";
import { fmtDate, matches } from "../format";
import type { ControllerEvent } from "../types";
import { Empty, Icon, SearchBox } from "../ui";

const EVENT_KINDS = [
  "ap_down",
  "ap_up",
  "ap_reboot",
  "deploy_ok",
  "deploy_failed",
  "flash_ok",
  "flash_failed",
  "config_saved",
  "ntp_failed",
  "new_client",
  "client_roam",
  "rf_plan",
  "channel_changed",
  "channel_change_failed",
  "radar_fallback",
];

export default function EventsPage() {
  const { cfg } = useData();
  const [events, setEvents] = useState<ControllerEvent[] | null>(null);
  const [kind, setKind] = useState("all");
  const [host, setHost] = useState("all");
  const [q, setQ] = useState("");
  const [busy, setBusy] = useState(false);

  const load = useCallback(() => {
    const p = new URLSearchParams({ limit: "500" });
    if (kind !== "all") p.set("kind", kind);
    if (host !== "all") p.set("host", host);
    setBusy(true);
    apiGet<{ events: ControllerEvent[] }>(`/api/v1/events?${p.toString()}`)
      .then((r) => setEvents(r.events))
      .catch(() => setEvents([]))
      .finally(() => setBusy(false));
  }, [kind, host]);

  useEffect(() => {
    load();
  }, [load]);

  const shown = useMemo(
    () => (events ?? []).filter((e) => matches(q, e.message, e.mac, e.host, e.kind)),
    [events, q],
  );
  const warnings = (events ?? []).filter((e) => e.severity !== "info").length;

  return (
    <div className="page">
      <header className="page-head">
        <div>
          <h1>Events</h1>
          <p>
            What the controller recorded: AP reachability and reboots, deploys, firmware, config changes and client
            activity. Kept for a year.
          </p>
        </div>
        <button type="button" className="btn" onClick={load} disabled={busy}>
          {busy ? <span className="spinner" aria-hidden="true" /> : <Icon name="refresh" />}
          Refresh
        </button>
      </header>

      <section className="card" aria-label="Event log">
        <div className="toolbar">
          <label className="row" style={{ fontSize: "0.8125rem", color: "var(--muted)" }}>
            Kind
            <select className="input" style={{ width: "auto", minHeight: 38 }} value={kind} onChange={(e) => setKind(e.target.value)}>
              <option value="all">All events</option>
              {EVENT_KINDS.map((k) => (
                <option key={k} value={k}>
                  {k}
                </option>
              ))}
            </select>
          </label>
          <label className="row" style={{ fontSize: "0.8125rem", color: "var(--muted)" }}>
            Access point
            <select className="input" style={{ width: "auto", minHeight: 38 }} value={host} onChange={(e) => setHost(e.target.value)}>
              <option value="all">All access points</option>
              {cfg.hosts.map((h) => (
                <option key={h.id} value={h.id}>
                  {h.name || h.id}
                </option>
              ))}
            </select>
          </label>
          <SearchBox value={q} onChange={setQ} label="Search events" placeholder="Message, MAC or kind" />
        </div>
        <div className="table-wrap">
          <table className="data">
            <thead>
              <tr>
                <th scope="col">When</th>
                <th scope="col">Severity</th>
                <th scope="col">Kind</th>
                <th scope="col">Event</th>
              </tr>
            </thead>
            <tbody>
              {shown.map((e) => (
                <tr key={e.id}>
                  <td style={{ whiteSpace: "nowrap" }}>{fmtDate(e.ts)}</td>
                  <td>
                    <span className={`sev sev-${e.severity}`}>{e.severity}</span>
                  </td>
                  <td className="kind">{e.kind}</td>
                  <td>
                    {e.message}
                    {e.mac && <span className="mono hint"> {e.mac}</span>}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          {events === null ? (
            <Empty title="Loading events…" />
          ) : shown.length === 0 ? (
            <Empty title="No events match">
              {warnings > 0 ? "Try another kind, access point or search." : "The controller records events as they happen."}
            </Empty>
          ) : null}
        </div>
        <div className="card-foot">
          <span>
            Showing {shown.length} of {events?.length ?? 0}
          </span>
          <span>{warnings} warning{warnings === 1 ? "" : "s"} in the loaded window</span>
        </div>
      </section>
    </div>
  );
}
