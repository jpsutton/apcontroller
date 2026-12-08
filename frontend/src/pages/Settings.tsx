import { useCallback, useEffect, useState } from "react";
import { apiGet, apiGetText, apiPostJson } from "../api";
import { CLIENT_COLUMNS, DEVICE_COLUMNS } from "../columns";
import { useData } from "../data";
import type {
  AlertChannel,
  AlertRule,
  AlertsSettings,
  GlobalSection,
  HistorySettings,
  NtpMode,
  NtpSettings,
  NtpStatus,
  ObservabilitySettings,
} from "../types";
import { errMsg, Icon, Segmented, Switch, ToggleChip, useUi } from "../ui";

const NTP_DEFAULTS: NtpSettings = {
  mode: "relay",
  upstream: ["pool.ntp.org"],
  listen_port: 123,
  advertise_host: "",
  advertise_port: 0,
  servers: [],
  allow: [],
};

const NTP_MODES: { value: NtpMode; label: string; help: string }[] = [
  {
    value: "relay",
    label: "Relay",
    help: "Default. The controller syncs to the upstream servers and serves that time to the APs, which need no internet route. It never changes its host's clock.",
  },
  {
    value: "local",
    label: "Controller clock",
    help: "The controller serves its own clock, with no upstream, at stratum 10. For sites without internet whose controller host has its own time source.",
  },
  { value: "external", label: "External servers", help: "APs use the NTP servers below; the controller serves nothing." },
  {
    value: "off",
    label: "Off",
    help: "APs are left alone. An AP this controller configured before is returned to OpenWrt's default servers once.",
  },
];

// "a, b c" -> ["a", "b", "c"]
const splitList = (v: string) => v.split(/[\s,]+/).filter(Boolean);

const HISTORY_DEFAULTS: HistorySettings = {
  sample_secs: 60,
  raw_hours: 48,
  rollup5m_days: 30,
  rollup1h_days: 365,
  client_grace_secs: 90,
};

const ALERT_CHANNELS: AlertChannel[] = ["webhook", "ntfy", "email"];

// Rule metadata: label, help and the meaning of its threshold, if any.
const RULES: { key: string; label: string; help: string; threshold?: { label: string; unit: string; max: number } }[] = [
  { key: "ap_offline", label: "Access point offline", help: "An AP has not answered for a while.", threshold: { label: "After", unit: "minutes", max: 1440 } },
  { key: "ap_flapping", label: "Access point flapping", help: "An AP keeps dropping.", threshold: { label: "After", unit: "downs per hour", max: 60 } },
  { key: "ap_reboot", label: "Access point rebooted", help: "Uptime went down." },
  { key: "deploy_failed", label: "Deploy failed", help: "A group deploy had errors." },
  { key: "flash_failed", label: "Firmware flash failed", help: "A sysupgrade did not complete." },
  { key: "new_client", label: "New client", help: "A MAC was seen for the first time (noisy)." },
  { key: "ntp_failed", label: "NTP setup failed", help: "The AP could not be pointed at the time server." },
  { key: "clock_skew", label: "Clock skew", help: "An AP clock is far from the controller's.", threshold: { label: "More than", unit: "seconds", max: 86400 } },
  { key: "channel_change_failed", label: "Channel change failed", help: "The channel planner could not move a radio." },
  { key: "radar_fallback", label: "Radar on a DFS channel", help: "A radio left its DFS channel because of radar." },
];

const ALERTS_DEFAULTS: AlertsSettings = {
  enabled: true,
  webhook: { url: "", header: "" },
  ntfy: { url: "https://ntfy.sh", topic: "", token: "" },
  email: { host: "", port: 587, starttls: true, username: "", password: "", from: "", to: [] },
  rules: Object.fromEntries(RULES.map((r) => [r.key, { enabled: ["ap_offline", "ap_flapping", "ap_reboot", "deploy_failed", "flash_failed", "ntp_failed", "channel_change_failed"].includes(r.key), channels: ["webhook"], cooldown: 900, threshold: r.key === "ap_offline" ? 5 : r.key === "ap_flapping" ? 3 : r.key === "clock_skew" ? 60 : 0 }])),
};

const OBS_DEFAULTS: ObservabilitySettings = {
  syslog: { host: "", port: 514, proto: "udp" },
  ap_syslog: { host: "", port: 514, proto: "udp" },
};

function TimeStatus({ ntp }: { ntp: NtpSettings }) {
  const [st, setSt] = useState<NtpStatus | null>(null);
  const [err, setErr] = useState("");
  const load = useCallback(() => {
    apiGet<NtpStatus>("/api/v1/ntp")
      .then((r) => {
        setSt(r);
        setErr("");
      })
      .catch((e: Error) => setErr(e.message));
  }, []);
  useEffect(() => {
    load();
    const t = window.setInterval(load, 15000);
    return () => window.clearInterval(t);
  }, [load]);

  if (err) return <p className="err">{err}</p>;
  if (!st) return <p className="muted">Checking…</p>;
  if (ntp.mode !== "relay" && ntp.mode !== "local") return null;
  if (!st.available)
    return <p className="err">chronyd is not installed on the controller host, so it cannot serve time. The container image includes it.</p>;
  const t = st.tracking;
  const synced = !!t?.synchronised;
  return (
    <div className="stack" style={{ gap: 6 }}>
      <div className="row" style={{ gap: 8 }}>
        <span className={`chip ${st.running && synced ? "chip-online" : "chip-offline"}`}>
          {!st.running ? "Not running" : synced ? "Serving time" : "Not synchronised yet"}
        </span>
        {st.running && t && synced && (
          <span className="muted" style={{ fontSize: "0.8125rem" }}>
            stratum {t.stratum} via <span className="mono">{t.reference}</span>
            {t.offset != null && <> · offset {(t.offset * 1000).toFixed(1)} ms</>}
          </span>
        )}
        <button type="button" className="btn btn-sm" onClick={load}>
          <Icon name="refresh" size={14} />
          Refresh
        </button>
      </div>
      {st.ap_servers && st.ap_servers.length > 0 && (
        <span className="hint">
          APs are pointed at{" "}
          {st.ap_servers.map((x) => (x.startsWith("AUTO") ? `the controller${x.slice(4)} (the address each AP connects from)` : x)).join(", ")}
        </span>
      )}
      {(!st.running || !synced) && st.log && st.log.length > 0 && (
        <pre className="code" style={{ maxHeight: 140, overflow: "auto", fontSize: "0.75rem" }}>
          {st.log.join("\n")}
        </pre>
      )}
    </div>
  );
}

// The Devices table always shows the device name, status and client count.
const ALWAYS_SHOWN = new Set(["name", "model", "enabled"]);

export default function SettingsPage() {
  const { cfg, save } = useData();
  const { toast } = useUi();
  const [g, setG] = useState<GlobalSection>(cfg.global);
  const [script, setScript] = useState(cfg.additional_script);
  const savedNtp = cfg.ntp ?? NTP_DEFAULTS;
  const [ntp, setNtp] = useState<NtpSettings>(savedNtp);
  const savedHistory = cfg.history ?? HISTORY_DEFAULTS;
  const [hist, setHist] = useState<HistorySettings>(savedHistory);
  const savedAlerts = cfg.alerts ?? ALERTS_DEFAULTS;
  const [alerts, setAlerts] = useState<AlertsSettings>(savedAlerts);
  const savedObs = cfg.observability ?? OBS_DEFAULTS;
  const [obs, setObs] = useState<ObservabilitySettings>(savedObs);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    setG(cfg.global);
    setScript(cfg.additional_script);
    setNtp(cfg.ntp ?? NTP_DEFAULTS);
    setHist(cfg.history ?? HISTORY_DEFAULTS);
    setAlerts(cfg.alerts ?? ALERTS_DEFAULTS);
    setObs(cfg.observability ?? OBS_DEFAULTS);
  }, [cfg]);

  const dirty =
    JSON.stringify(g) !== JSON.stringify(cfg.global) ||
    script !== cfg.additional_script ||
    JSON.stringify(ntp) !== JSON.stringify(savedNtp) ||
    JSON.stringify(hist) !== JSON.stringify(savedHistory) ||
    JSON.stringify(alerts) !== JSON.stringify(savedAlerts) ||
    JSON.stringify(obs) !== JSON.stringify(savedObs);
  const serves = ntp.mode === "relay" || ntp.mode === "local";
  const scriptGroups = cfg.groups.filter((x) => x.useadditionalscript).map((x) => x.name || x.id);

  useEffect(() => {
    if (!dirty) return;
    const warn = (e: BeforeUnloadEvent) => e.preventDefault();
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [dirty]);

  const toggleCol = (key: "column" | "clientcolumn", c: string) =>
    setG((cur) => ({ ...cur, [key]: cur[key].includes(c) ? cur[key].filter((x) => x !== c) : [...cur[key], c] }));

  const setRule = (key: string, patch: Partial<AlertRule>) =>
    setAlerts((a) => ({ ...a, rules: { ...a.rules, [key]: { ...a.rules[key], ...patch } } }));

  const toggleChannel = (key: string, ch: AlertChannel) =>
    setAlerts((a) => {
      const r = a.rules[key];
      const channels = r.channels.includes(ch) ? r.channels.filter((x) => x !== ch) : [...r.channels, ch];
      return { ...a, rules: { ...a.rules, [key]: { ...r, channels } } };
    });

  const testChannel = async (ch: AlertChannel) => {
    try {
      const r = await apiPostJson<{ ok: string[]; failed: string[] }>(`/api/v1/alerts/test?channel=${ch}`);
      toast(r.ok.length ? `Test notification sent via ${ch}` : `Test notification failed via ${ch}`, r.ok.length ? "ok" : "error");
    } catch (e) {
      toast(errMsg(e), "error");
    }
  };

  return (
    <div className="page page-narrow">
      <header className="page-head">
        <div>
          <h1>Settings</h1>
          <p>Controller-wide options. Time settings reach the APs with their next status update; nothing else here does until a group deploys.</p>
        </div>
      </header>

      <section className="card card-pad section-split" aria-labelledby="poll-h">
        <div>
          <h2 id="poll-h">Status updates</h2>
          <p>
            The controller keeps one SSH session open to each AP, and the AP sends its status over it at this interval. An AP counts
            as unreachable as soon as its session breaks or an update is overdue; its last known clients are then left out of the
            counts. APs that cannot stream (no <span className="mono">ucode</span>) are polled instead.
          </p>
        </div>
        <div className="stack" style={{ gap: 12 }}>
          <div className="field-row">
            <label className="field">
              Update interval
              <span className="affix">
                <input
                  type="number"
                  min={5}
                  max={3600}
                  value={g.stream_interval ?? 30}
                  onChange={(e) => setG({ ...g, stream_interval: Math.max(5, Number(e.target.value) || 30) })}
                />
                <span className="affix-text">seconds</span>
              </span>
            </label>
            <label className="field">
              Poll interval (APs that cannot stream)
              <span className="affix">
                <input
                  type="number"
                  min={1}
                  max={9999}
                  value={g.interval}
                  onChange={(e) => setG({ ...g, interval: Number(e.target.value) || 1 })}
                />
                <span className="affix-text">minutes</span>
              </span>
            </label>
          </div>
          <details className="advanced">
            <summary>Advanced</summary>
            <label className="field">
              Status cache directory
              <input type="text" className="mono" value={g.path} readOnly />
              <span className="hint">
                Kept for compatibility with configs imported from the original LuCI app; the server writes under{" "}
                <span className="mono">APCTRL_STATE_DIR</span>.
              </span>
            </label>
          </details>
        </div>
      </section>

      <section className="card card-pad section-split" aria-labelledby="history-h">
        <div>
          <h2 id="history-h">History</h2>
          <p>
            The controller keeps per-AP and per-client samples, client sessions and the event log in{" "}
            <span className="mono">history.db</span> under its state directory. Old samples are averaged into 5-minute and
            hourly rows, then pruned.
          </p>
        </div>
        <div className="stack" style={{ gap: 12 }}>
          <div className="field-row">
            <label className="field">
              Sample every
              <span className="affix">
                <input
                  type="number"
                  min={5}
                  max={3600}
                  value={hist.sample_secs}
                  onChange={(e) => setHist({ ...hist, sample_secs: Math.max(5, Number(e.target.value) || 60) })}
                />
                <span className="affix-text">seconds</span>
              </span>
            </label>
            <label className="field">
              Client disconnect grace
              <span className="affix">
                <input
                  type="number"
                  min={10}
                  max={3600}
                  value={hist.client_grace_secs}
                  onChange={(e) => setHist({ ...hist, client_grace_secs: Math.max(10, Number(e.target.value) || 90) })}
                />
                <span className="affix-text">seconds</span>
              </span>
              <span className="hint">How long a client no AP lists stays "connected" (roamed clients linger on the old AP).</span>
            </label>
          </div>
          <div className="field-row">
            <label className="field">
              Raw samples kept
              <span className="affix">
                <input
                  type="number"
                  min={1}
                  max={720}
                  value={hist.raw_hours}
                  onChange={(e) => setHist({ ...hist, raw_hours: Math.max(1, Number(e.target.value) || 48) })}
                />
                <span className="affix-text">hours</span>
              </span>
            </label>
            <label className="field">
              5-minute rollups kept
              <span className="affix">
                <input
                  type="number"
                  min={1}
                  max={3650}
                  value={hist.rollup5m_days}
                  onChange={(e) => setHist({ ...hist, rollup5m_days: Math.max(1, Number(e.target.value) || 30) })}
                />
                <span className="affix-text">days</span>
              </span>
            </label>
            <label className="field">
              Hourly rollups kept
              <span className="affix">
                <input
                  type="number"
                  min={1}
                  max={3650}
                  value={hist.rollup1h_days}
                  onChange={(e) => setHist({ ...hist, rollup1h_days: Math.max(1, Number(e.target.value) || 365) })}
                />
                <span className="affix-text">days</span>
              </span>
            </label>
          </div>
        </div>
      </section>

      <section className="card card-pad section-split" aria-labelledby="alerts-h">
        <div>
          <h2 id="alerts-h">Notifications</h2>
          <p>
            Where alerts go: AP offline, flapping, reboots, failed deploys or flashes, new clients, NTP failures and
            clock skew. Test buttons use the saved settings.
          </p>
        </div>
        <div className="stack" style={{ gap: 14 }}>
          <Switch
            checked={alerts.enabled}
            onChange={(v) => setAlerts({ ...alerts, enabled: v })}
            label="Send alerts"
            help="Events are recorded either way; this only stops notifications."
          />
          <div className="field-row">
            <label className="field">
              Webhook URL
              <input
                type="text"
                className="mono"
                placeholder="https://…"
                value={alerts.webhook.url}
                onChange={(e) => setAlerts({ ...alerts, webhook: { ...alerts.webhook, url: e.target.value.trim() } })}
              />
            </label>
            <label className="field">
              Webhook header
              <input
                type="text"
                className="mono"
                placeholder="Authorization: Bearer …"
                value={alerts.webhook.header}
                onChange={(e) => setAlerts({ ...alerts, webhook: { ...alerts.webhook, header: e.target.value } })}
              />
            </label>
            <button type="button" className="btn btn-sm" onClick={() => void testChannel("webhook")}>
              <Icon name="send" size={14} />
              Send test
            </button>
          </div>
          <div className="field-row">
            <label className="field">
              ntfy server
              <input
                type="text"
                className="mono"
                value={alerts.ntfy.url}
                onChange={(e) => setAlerts({ ...alerts, ntfy: { ...alerts.ntfy, url: e.target.value.trim() } })}
              />
            </label>
            <label className="field">
              ntfy topic
              <input
                type="text"
                className="mono"
                value={alerts.ntfy.topic}
                onChange={(e) => setAlerts({ ...alerts, ntfy: { ...alerts.ntfy, topic: e.target.value.trim() } })}
              />
            </label>
            <label className="field">
              ntfy token
              <input
                type="password"
                value={alerts.ntfy.token}
                placeholder="unchanged if empty"
                onChange={(e) => setAlerts({ ...alerts, ntfy: { ...alerts.ntfy, token: e.target.value } })}
              />
            </label>
            <button type="button" className="btn btn-sm" onClick={() => void testChannel("ntfy")}>
              <Icon name="send" size={14} />
              Send test
            </button>
          </div>
          <div className="field-row">
            <label className="field">
              SMTP server
              <input
                type="text"
                className="mono"
                value={alerts.email.host}
                onChange={(e) => setAlerts({ ...alerts, email: { ...alerts.email, host: e.target.value.trim() } })}
              />
            </label>
            <label className="field">
              Port
              <input
                type="number"
                min={1}
                max={65535}
                value={alerts.email.port}
                onChange={(e) => setAlerts({ ...alerts, email: { ...alerts.email, port: Number(e.target.value) || 587 } })}
              />
            </label>
            <label className="field">
              To
              <input
                type="text"
                className="mono"
                placeholder="a@example.com b@example.com"
                value={alerts.email.to.join(" ")}
                onChange={(e) => setAlerts({ ...alerts, email: { ...alerts.email, to: splitList(e.target.value) } })}
              />
            </label>
            <button type="button" className="btn btn-sm" onClick={() => void testChannel("email")}>
              <Icon name="send" size={14} />
              Send test
            </button>
          </div>
          <div className="field-row">
            <label className="field">
              SMTP user
              <input
                type="text"
                value={alerts.email.username}
                onChange={(e) => setAlerts({ ...alerts, email: { ...alerts.email, username: e.target.value } })}
              />
            </label>
            <label className="field">
              SMTP password
              <input
                type="password"
                placeholder="unchanged if empty"
                value={alerts.email.password}
                onChange={(e) => setAlerts({ ...alerts, email: { ...alerts.email, password: e.target.value } })}
              />
            </label>
            <label className="field">
              From
              <input
                type="text"
                className="mono"
                value={alerts.email.from}
                onChange={(e) => setAlerts({ ...alerts, email: { ...alerts.email, from: e.target.value.trim() } })}
              />
            </label>
            <Switch
              checked={alerts.email.starttls}
              onChange={(v) => setAlerts({ ...alerts, email: { ...alerts.email, starttls: v } })}
              label="STARTTLS"
            />
          </div>

          <fieldset className="field">
            <legend>Rules</legend>
            <div className="stack" style={{ gap: 10 }}>
              {RULES.map((r) => {
                const rule = alerts.rules[r.key] ?? { enabled: false, channels: [], cooldown: 900, threshold: 0 };
                return (
                  <div key={r.key} className="alert-rule">
                    <Switch
                      checked={rule.enabled}
                      onChange={(v) => setRule(r.key, { enabled: v })}
                      label={r.label}
                      help={r.help}
                    />
                    <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
                      {ALERT_CHANNELS.map((ch) => (
                        <ToggleChip key={ch} check on={rule.channels.includes(ch)} onToggle={() => toggleChannel(r.key, ch)}>
                          {ch}
                        </ToggleChip>
                      ))}
                      {r.threshold && (
                        <label className="row" style={{ fontSize: "0.75rem", color: "var(--muted)" }}>
                          {r.threshold.label}
                          <input
                            className="input"
                            type="number"
                            min={0}
                            max={r.threshold.max}
                            style={{ width: 80, minHeight: 32 }}
                            value={rule.threshold}
                            onChange={(e) => setRule(r.key, { threshold: Math.max(0, Number(e.target.value) || 0) })}
                          />
                          {r.threshold.unit}
                        </label>
                      )}
                      <label className="row" style={{ fontSize: "0.75rem", color: "var(--muted)" }}>
                        Cooldown
                        <input
                          className="input"
                          type="number"
                          min={0}
                          max={86400}
                          style={{ width: 90, minHeight: 32 }}
                          value={rule.cooldown}
                          onChange={(e) => setRule(r.key, { cooldown: Math.max(0, Number(e.target.value) || 0) })}
                        />
                        s
                      </label>
                    </div>
                  </div>
                );
              })}
            </div>
          </fieldset>
        </div>
      </section>

      <section className="card card-pad section-split" aria-labelledby="obs-h">
        <div>
          <h2 id="obs-h">Logging &amp; metrics</h2>
          <p>
            Forward the controller's event log to a syslog collector, and the APs' own logs to one too (applied by the
            next deploy). Prometheus can scrape <span className="mono">/metrics</span>.
          </p>
        </div>
        <div className="stack" style={{ gap: 14 }}>
          <div className="field-row">
            <label className="field">
              Controller syslog
              <input
                type="text"
                className="mono"
                placeholder="collector address (empty: off)"
                value={obs.syslog.host}
                onChange={(e) => setObs({ ...obs, syslog: { ...obs.syslog, host: e.target.value.trim() } })}
              />
            </label>
            <label className="field">
              Port
              <input
                type="number"
                min={1}
                max={65535}
                value={obs.syslog.port}
                onChange={(e) => setObs({ ...obs, syslog: { ...obs.syslog, port: Number(e.target.value) || 514 } })}
              />
            </label>
            <div className="field">
              <span>Protocol</span>
              <Segmented<"udp" | "tcp">
                label="Controller syslog protocol"
                value={obs.syslog.proto}
                onChange={(proto) => setObs({ ...obs, syslog: { ...obs.syslog, proto } })}
                options={[
                  { value: "udp", label: "UDP" },
                  { value: "tcp", label: "TCP" },
                ]}
              />
            </div>
          </div>
          <div className="field-row">
            <label className="field">
              AP syslog
              <input
                type="text"
                className="mono"
                placeholder="collector address (empty: leave APs alone)"
                value={obs.ap_syslog.host}
                onChange={(e) => setObs({ ...obs, ap_syslog: { ...obs.ap_syslog, host: e.target.value.trim() } })}
              />
              <span className="hint">APs send their own log here; applied by the next deploy of a group with them.</span>
            </label>
            <label className="field">
              Port
              <input
                type="number"
                min={1}
                max={65535}
                value={obs.ap_syslog.port}
                onChange={(e) => setObs({ ...obs, ap_syslog: { ...obs.ap_syslog, port: Number(e.target.value) || 514 } })}
              />
            </label>
            <div className="field">
              <span>Protocol</span>
              <Segmented<"udp" | "tcp">
                label="AP syslog protocol"
                value={obs.ap_syslog.proto}
                onChange={(proto) => setObs({ ...obs, ap_syslog: { ...obs.ap_syslog, proto } })}
                options={[
                  { value: "udp", label: "UDP" },
                  { value: "tcp", label: "TCP" },
                ]}
              />
            </div>
          </div>
          <span className="hint">
            Metrics are open on loopback. When the API key is set, scrape with <span className="mono">X-API-Key</span>, or set{" "}
            <span className="mono">APCTRL_METRICS_TOKEN</span> and use <span className="mono">Authorization: Bearer …</span>.
          </span>
        </div>
      </section>

      <section className="card card-pad section-split" aria-labelledby="time-h">
        <div>
          <h2 id="time-h">Time (NTP)</h2>
          <p>
            Where the APs get their time. Before switching an AP, the controller has it query the new server once without setting its
            clock, and leaves the AP alone when that server does not answer with a synchronised time.
          </p>
        </div>
        <div className="stack" style={{ gap: 14 }}>
          <div className="field">
            <span>Mode</span>
            <Segmented
              label="NTP mode"
              value={ntp.mode}
              onChange={(mode) => setNtp({ ...ntp, mode })}
              options={NTP_MODES.map((m) => ({ value: m.value, label: m.label }))}
            />
            <span className="hint">{NTP_MODES.find((m) => m.value === ntp.mode)?.help}</span>
          </div>
          {ntp.mode === "relay" && (
            <label className="field">
              Upstream servers
              <input
                type="text"
                className="mono"
                value={ntp.upstream.join(" ")}
                onChange={(e) => setNtp({ ...ntp, upstream: splitList(e.target.value) })}
              />
              <span className="hint">Host names or addresses, space-separated. Pool names give several servers each.</span>
            </label>
          )}
          {serves && (
            <>
              <div className="field-row">
                <label className="field">
                  Listen port
                  <input
                    type="number"
                    min={1}
                    max={65535}
                    value={ntp.listen_port}
                    onChange={(e) => setNtp({ ...ntp, listen_port: Number(e.target.value) || 123 })}
                  />
                  <span className="hint">UDP port the controller listens on. In Docker, publish it (default 123/udp).</span>
                </label>
                <label className="field">
                  Port the APs use
                  <input
                    type="number"
                    min={1}
                    max={65535}
                    placeholder={`same as listen port (${ntp.listen_port})`}
                    value={ntp.advertise_port || ""}
                    onChange={(e) => setNtp({ ...ntp, advertise_port: Number(e.target.value) || 0 })}
                  />
                  <span className="hint">Set it when the host publishes a different port, e.g. 1123:123/udp.</span>
                </label>
              </div>
              <label className="field">
                Address the APs use
                <input
                  type="text"
                  className="mono"
                  placeholder="automatic: the address each AP connects from"
                  value={ntp.advertise_host}
                  onChange={(e) => setNtp({ ...ntp, advertise_host: e.target.value.trim() })}
                />
              </label>
              <label className="field">
                Also answer these networks
                <input
                  type="text"
                  className="mono"
                  placeholder="e.g. 192.168.0.0/23"
                  value={ntp.allow.join(" ")}
                  onChange={(e) => setNtp({ ...ntp, allow: splitList(e.target.value) })}
                />
                <span className="hint">The configured APs are always allowed. Add networks if APs reach the controller through NAT.</span>
              </label>
              <TimeStatus ntp={savedNtp} />
            </>
          )}
          {ntp.mode === "external" && (
            <label className="field">
              NTP servers
              <input
                type="text"
                className="mono"
                value={ntp.servers.join(" ")}
                onChange={(e) => setNtp({ ...ntp, servers: splitList(e.target.value) })}
              />
              <span className="hint">host or host:port, space-separated.</span>
            </label>
          )}
          <label className="field">
            AP timezone
            <input
              type="text"
              className="mono"
              placeholder="e.g. CET-1CEST,M3.5.0,M10.5.0/3"
              value={g.timezone ?? ""}
              onChange={(e) => setG({ ...g, timezone: e.target.value.trim() })}
            />
            <span className="hint">
              POSIX TZ for the APs. Wi-Fi schedules run in this local time. Empty keeps each AP's own setting.
            </span>
          </label>
        </div>
      </section>

      <section className="card card-pad section-split" aria-labelledby="cols-h">
        <div>
          <h2 id="cols-h">Table columns</h2>
          <p>What the Devices and Clients tables show. Devices always shows name, status and client count.</p>
        </div>
        <div className="stack" style={{ gap: 18 }}>
          <fieldset className="field">
            <legend>Devices table</legend>
            <div className="chips">
              {DEVICE_COLUMNS.filter((c) => !ALWAYS_SHOWN.has(c.key)).map((c) => (
                <ToggleChip key={c.key} on={g.column.includes(c.key)} onToggle={() => toggleCol("column", c.key)}>
                  {c.label}
                </ToggleChip>
              ))}
            </div>
          </fieldset>
          <fieldset className="field">
            <legend>Clients table</legend>
            <div className="chips">
              {CLIENT_COLUMNS.map((c) => (
                <ToggleChip key={c.key} on={g.clientcolumn.includes(c.key)} onToggle={() => toggleCol("clientcolumn", c.key)}>
                  {c.label}
                </ToggleChip>
              ))}
            </div>
          </fieldset>
        </div>
      </section>

      <section className="card card-pad stack" style={{ gap: 14 }} aria-labelledby="script-h">
        <div className="row" style={{ justifyContent: "space-between", alignItems: "flex-start" }}>
          <div style={{ maxWidth: 600 }}>
            <h2 id="script-h" style={{ fontSize: "0.9375rem", fontWeight: 650 }}>
              Additional script
            </h2>
            <p className="muted" style={{ margin: "4px 0 0", fontSize: "0.8125rem" }}>
              Shell run as root on each AP, once per Wi-Fi network, before Wi-Fi changes.{" "}
              {scriptGroups.length
                ? `Used by ${scriptGroups.join(", ")}.`
                : "No group runs it yet; turn it on per group."}
            </p>
          </div>
          <button
            type="button"
            className="btn btn-sm"
            onClick={async () => {
              try {
                setScript(await apiGetText("/api/v1/additional-script"));
                toast("Reloaded script from the server");
              } catch (e) {
                toast(errMsg(e), "error");
              }
            }}
          >
            <Icon name="refresh" size={14} />
            Reload from server
          </button>
        </div>
        <div className="row" style={{ gap: 6, fontSize: "0.75rem", color: "var(--muted)" }}>
          Variables:
          {["$_ENABLED", "$_SSID", "$_BAND", "$_NETWORK"].map((v) => (
            <span key={v} className="chip chip-sq mono" style={{ background: "var(--surface-3)", color: "var(--text)" }}>
              {v}
            </span>
          ))}
        </div>
        <label>
          <span className="sr-only">Additional script</span>
          <textarea className="code" spellCheck={false} value={script} onChange={(e) => setScript(e.target.value)} />
        </label>
      </section>

      <div className="card save-bar">
        <span className={dirty ? "dirty" : undefined}>{dirty ? "Unsaved changes" : "All changes saved"}</span>
        <button
          type="button"
          className="btn"
          disabled={!dirty || busy}
          onClick={() => {
            setG(cfg.global);
            setScript(cfg.additional_script);
            setNtp(savedNtp);
            setHist(savedHistory);
            setAlerts(savedAlerts);
            setObs(savedObs);
          }}
        >
          Discard
        </button>
        <button
          type="button"
          className="btn btn-primary"
          disabled={!dirty || busy}
          onClick={async () => {
            setBusy(true);
            await save(
              { ...cfg, global: g, additional_script: script, ntp, history: hist, alerts, observability: obs },
              "Settings saved",
            );
            setBusy(false);
          }}
        >
          {busy && <span className="spinner" aria-hidden="true" />}
          Save settings
        </button>
      </div>
    </div>
  );
}
