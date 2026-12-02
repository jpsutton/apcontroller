import { useEffect, useState } from "react";
import { apiGet, apiPostJson } from "../api";
import { useData } from "../data";
import type { FirmwareInfo, Host, ScriptInfo } from "../types";
import { Console, Dialog, errMsg, Icon, Segmented, Spinner, Switch } from "../ui";

export function hostLabel(h: Host): string {
  return h.name || h.id;
}

export function PingDialog({ host, onClose }: { host: Host; onClose: () => void }) {
  const [out, setOut] = useState<string | null>(null);
  const [err, setErr] = useState("");
  const [run, setRun] = useState(0);

  useEffect(() => {
    let live = true;
    setOut(null);
    setErr("");
    apiPostJson<{ stdout: string; stderr: string; code: number }>(`/api/v1/hosts/${encodeURIComponent(host.id)}/ping`)
      .then((r) => live && setOut(r.stdout || r.stderr || "(no output)"))
      .catch((e) => live && setErr(errMsg(e)));
    return () => {
      live = false;
    };
  }, [host.id, run]);

  return (
    <Dialog
      open
      title={`Ping ${hostLabel(host)}`}
      onClose={onClose}
      footer={
        <>
          <button type="button" className="btn" disabled={out === null && !err} onClick={() => setRun((n) => n + 1)}>
            <Icon name="refresh" />
            Ping again
          </button>
          <button type="button" className="btn btn-primary" onClick={onClose}>
            Done
          </button>
        </>
      }
    >
      <p className="muted">
        From the controller to <span className="mono">{host.ipaddr}</span>
      </p>
      {out === null && !err && <Spinner label="Pinging…" />}
      {err && <p className="mono" style={{ color: "var(--bad-ink)" }}>{err}</p>}
      {out !== null && <Console label="Ping output">{out}</Console>}
    </Dialog>
  );
}

export function ScriptDialog({ host, onClose }: { host: Host; onClose: () => void }) {
  const [scripts, setScripts] = useState<ScriptInfo[] | null>(null);
  const [sel, setSel] = useState("");
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<{ stdout: string; stderr: string } | null>(null);
  const [err, setErr] = useState("");
  const [confirming, setConfirming] = useState(false);

  useEffect(() => {
    apiGet<{ scripts: ScriptInfo[] }>("/api/v1/scripts")
      .then((r) => {
        setScripts(r.scripts);
        setSel(r.scripts[0]?.file ?? "");
      })
      .catch((e) => setErr(errMsg(e)));
  }, []);

  const chosen = scripts?.find((s) => s.file === sel);

  const execute = async () => {
    if (chosen?.warn && !confirming) {
      setConfirming(true);
      return;
    }
    setConfirming(false);
    setBusy(true);
    setErr("");
    setResult(null);
    try {
      setResult(
        await apiPostJson<{ stdout: string; stderr: string }>(
          `/api/v1/hosts/${encodeURIComponent(host.id)}/scripts/${encodeURIComponent(sel)}/run`,
        ),
      );
    } catch (e) {
      setErr(errMsg(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Dialog
      open
      wide
      title={`Run script on ${hostLabel(host)}`}
      onClose={onClose}
      footer={
        <>
          <button type="button" className="btn" onClick={onClose}>
            Close
          </button>
          <button
            type="button"
            className={`btn ${confirming ? "btn-danger" : "btn-primary"}`}
            disabled={!sel || busy}
            onClick={() => void execute()}
          >
            {busy ? <span className="spinner" aria-hidden="true" /> : <Icon name="terminal" />}
            {busy ? "Running…" : confirming ? `Yes, run “${chosen?.description}”` : "Run script"}
          </button>
        </>
      }
    >
      {!scripts && !err && <Spinner label="Loading scripts…" />}
      {scripts && scripts.length === 0 && <p className="muted">No scripts are installed on the controller.</p>}
      {scripts && scripts.length > 0 && (
        <fieldset className="field">
          <legend>Script</legend>
          <div className="check-list">
            {scripts.map((s) => (
              <label key={s.file}>
                <input
                  type="radio"
                  name="script"
                  checked={sel === s.file}
                  onChange={() => {
                    setSel(s.file);
                    setConfirming(false);
                  }}
                />
                {s.description}
                {s.warn ? <span className="chip chip-warn chip-sq" style={{ marginLeft: "auto" }}>Disruptive</span> : null}
              </label>
            ))}
          </div>
        </fieldset>
      )}
      {confirming && (
        <p style={{ color: "var(--bad-ink)" }}>
          “{chosen?.description}” is marked disruptive. Press the button again to run it on {hostLabel(host)}.
        </p>
      )}
      {err && <p className="mono" style={{ color: "var(--bad-ink)" }}>{err}</p>}
      {result && (
        <>
          <div className="field">
            <span>Output</span>
            <Console label="stdout">{result.stdout || "(empty)"}</Console>
          </div>
          {result.stderr && (
            <div className="field">
              <span>Errors</span>
              <Console label="stderr">{result.stderr}</Console>
            </div>
          )}
        </>
      )}
    </Dialog>
  );
}

export function FirmwareDialog({ host, onClose }: { host: Host; onClose: () => void }) {
  const path = `/api/v1/hosts/${encodeURIComponent(host.id)}/firmware`;
  const [info, setInfo] = useState<FirmwareInfo | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const [result, setResult] = useState("");

  useEffect(() => {
    apiGet<FirmwareInfo>(path)
      .then(setInfo)
      .catch((e) => setError(errMsg(e)));
  }, [path]);

  const flash = async () => {
    if (!info?.available_version) return;
    setBusy(true);
    setError("");
    try {
      const r = await apiPostJson<{ stdout: string }>(`${path}/flash${info.up_to_date ? "?force=true" : ""}`);
      setResult(r.stdout);
    } catch (e) {
      setError(errMsg(e));
    } finally {
      setBusy(false);
      setConfirming(false);
    }
  };

  const canFlash = !!info?.available_version && !result;

  return (
    <Dialog
      open
      title={`Firmware · ${hostLabel(host)}`}
      onClose={onClose}
      footer={
        <>
          <button type="button" className="btn" onClick={onClose} disabled={busy}>
            {result ? "Done" : "Close"}
          </button>
          {canFlash && !confirming && (
            <button type="button" className="btn btn-primary" onClick={() => setConfirming(true)}>
              <Icon name="chip" />
              {info?.up_to_date ? "Reflash same version" : "Flash controller image"}
            </button>
          )}
          {canFlash && confirming && (
            <button type="button" className="btn btn-danger" disabled={busy} onClick={() => void flash()}>
              {busy && <span className="spinner" aria-hidden="true" />}
              {busy ? "Uploading…" : "Yes, sysupgrade now"}
            </button>
          )}
        </>
      }
    >
      {!info && !error && <Spinner label="Checking the AP…" />}
      {info && (
        <dl className="facts">
          <div>
            <dt>Model</dt>
            <dd>
              {info.model} ({info.board_name})
            </dd>
          </div>
          <div>
            <dt>Running</dt>
            <dd>{info.managed_version ?? `stock OpenWrt ${info.release}`}</dd>
          </div>
          <div>
            <dt>Controller image</dt>
            <dd>{info.available_version ?? "none for this board"}</dd>
          </div>
          <div>
            <dt>Status</dt>
            <dd>
              {!info.available_version ? (
                "—"
              ) : info.up_to_date ? (
                <span className="chip">Current</span>
              ) : (
                <span className="chip chip-accent">Update available</span>
              )}
            </dd>
          </div>
        </dl>
      )}
      {confirming && (
        <div className="banner" role="alert">
          <Icon name="alert" size={20} />
          <div className="banner-text">
            <strong>
              Sysupgrade {hostLabel(host)} to {info?.available_version}?
            </strong>
            The AP keeps its settings, writes flash and reboots. It is offline for a few minutes. Don’t power it off
            during the upgrade.
          </div>
        </div>
      )}
      {error && <p className="mono" style={{ color: "var(--bad-ink)" }}>{error}</p>}
      {result && <Console label="Flash output">{result}</Console>}
    </Dialog>
  );
}

export function HostEditor({ initial, isNew, onClose }: { initial: Host; isNew: boolean; onClose: () => void }) {
  const { cfg, save } = useData();
  const [h, setH] = useState<Host>(initial);
  const [busy, setBusy] = useState(false);
  const set = (patch: Partial<Host>) => setH((cur) => ({ ...cur, ...patch }));
  const valid = h.ipaddr.trim() !== "";

  const submit = async () => {
    setBusy(true);
    const hosts = isNew ? [...cfg.hosts, h] : cfg.hosts.map((x) => (x.id === h.id ? h : x));
    const ok = await save({ ...cfg, hosts }, isNew ? `Added ${hostLabel(h)}` : `Saved ${hostLabel(h)}`);
    setBusy(false);
    if (ok) onClose();
  };

  return (
    <Dialog
      open
      wide
      title={isNew ? "Add access point" : `Edit ${hostLabel(initial)}`}
      onClose={onClose}
      footer={
        <>
          <button type="button" className="btn" onClick={onClose}>
            Cancel
          </button>
          <button type="submit" form="host-form" className="btn btn-primary" disabled={!valid || busy}>
            {busy && <span className="spinner" aria-hidden="true" />}
            {isNew ? "Add device" : "Save device"}
          </button>
        </>
      }
    >
      <form
        id="host-form"
        className="stack"
        style={{ gap: 18 }}
        onSubmit={(e) => {
          e.preventDefault();
          if (valid) void submit();
        }}
      >
        <div className="field-row">
          <label className="field">
            Name
            <input type="text" value={h.name} placeholder="e.g. office" onChange={(e) => set({ name: e.target.value })} />
          </label>
          <label className="field">
            IP address or hostname
            <input
              type="text"
              className="mono"
              required
              value={h.ipaddr}
              placeholder="10.0.10.12"
              onChange={(e) => set({ ipaddr: e.target.value })}
            />
          </label>
        </div>

        <div className="field-row">
          <label className="field">
            SSH user
            <input type="text" className="mono" value={h.username} onChange={(e) => set({ username: e.target.value })} />
          </label>
          <label className="field">
            SSH port
            <input
              type="number"
              className="mono"
              min={1}
              max={65535}
              value={h.port}
              onChange={(e) => set({ port: Number(e.target.value) || 22 })}
            />
          </label>
        </div>

        <fieldset className="field">
          <legend>Authentication</legend>
          <Segmented
            label="Authentication"
            value={h.usekeyfile ? "key" : "password"}
            onChange={(v) => set({ usekeyfile: v === "key" })}
            options={[
              { value: "password", label: "Password" },
              { value: "key", label: "SSH key" },
            ]}
          />
        </fieldset>
        {h.usekeyfile ? (
          <label className="field">
            Key file on the controller
            <input type="text" className="mono" value={h.keyfile} onChange={(e) => set({ keyfile: e.target.value })} />
          </label>
        ) : (
          <label className="field">
            Password
            <input
              type="password"
              autoComplete="new-password"
              value={h.password}
              onChange={(e) => set({ password: e.target.value })}
            />
          </label>
        )}

        <div className="field-row">
          <label className="field">
            Trunk / uplink port
            <input
              type="text"
              className="mono"
              value={h.trunk_port}
              placeholder="e.g. lan1"
              onChange={(e) => set({ trunk_port: e.target.value })}
            />
            <span className="hint">Required for tagged VLANs. Leave empty to skip VLAN setup on this AP.</span>
          </label>
          <label className="field">
            Management VLAN (untagged)
            <input
              type="number"
              className="mono"
              min={1}
              max={4094}
              value={h.mgmt_vlan}
              onChange={(e) => set({ mgmt_vlan: Number(e.target.value) || 1 })}
            />
          </label>
        </div>

        <label className="field">
          Web interface URL
          <input type="url" value={h.url} placeholder="https://10.0.10.12/" onChange={(e) => set({ url: e.target.value })} />
          <span className="hint">Linked from the device panel as “Open LuCI”.</span>
        </label>

        <div className="switch-list">
          <Switch
            label="Poll this AP"
            help={`Checked every ${cfg.global.interval} min for status and clients`}
            checked={h.enabled}
            onChange={(v) => set({ enabled: v })}
          />
          <Switch
            label="Dumb AP mode"
            help="Disables dnsmasq, odhcpd and the firewall so the AP is a pure bridge"
            checked={h.dumb_ap ?? true}
            onChange={(v) => set({ dumb_ap: v })}
          />
        </div>
      </form>
    </Dialog>
  );
}
