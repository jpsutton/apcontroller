import { useEffect, useState } from "react";
import { apiGetText } from "../api";
import { CLIENT_COLUMNS, DEVICE_COLUMNS } from "../columns";
import { useData } from "../data";
import type { GlobalSection } from "../types";
import { errMsg, Icon, ToggleChip, useUi } from "../ui";

// The Devices table always shows the device name, status and client count.
const ALWAYS_SHOWN = new Set(["name", "model", "enabled"]);

export default function SettingsPage() {
  const { cfg, save } = useData();
  const { toast } = useUi();
  const [g, setG] = useState<GlobalSection>(cfg.global);
  const [script, setScript] = useState(cfg.additional_script);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    setG(cfg.global);
    setScript(cfg.additional_script);
  }, [cfg]);

  const dirty = JSON.stringify(g) !== JSON.stringify(cfg.global) || script !== cfg.additional_script;
  const scriptGroups = cfg.groups.filter((x) => x.useadditionalscript).map((x) => x.name || x.id);

  useEffect(() => {
    if (!dirty) return;
    const warn = (e: BeforeUnloadEvent) => e.preventDefault();
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [dirty]);

  const toggleCol = (key: "column" | "clientcolumn", c: string) =>
    setG((cur) => ({ ...cur, [key]: cur[key].includes(c) ? cur[key].filter((x) => x !== c) : [...cur[key], c] }));

  return (
    <div className="page page-narrow">
      <header className="page-head">
        <div>
          <h1>Settings</h1>
          <p>Controller-wide options. Nothing here reaches the APs until a group deploys.</p>
        </div>
      </header>

      <section className="card card-pad section-split" aria-labelledby="poll-h">
        <div>
          <h2 id="poll-h">Polling</h2>
          <p>How often the controller SSHes into each AP for status. An AP counts as unreachable as soon as a poll fails; its last known clients are then left out of the counts.</p>
        </div>
        <div className="field-row">
          <label className="field">
            Interval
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
          <label className="field">
            Status cache directory
            <input type="text" className="mono" value={g.path} readOnly />
            <span className="hint">
              Kept for config compatibility only. The server writes under <span className="mono">APCTRL_STATE_DIR</span>.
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
            await save({ ...cfg, global: g, additional_script: script }, "Settings saved");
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
