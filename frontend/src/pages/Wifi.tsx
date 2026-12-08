import { useState } from "react";
import { useData } from "../data";
import { BANDS, bandLabel, ENCRYPTIONS, encryptionLabel, needsKey, nextId } from "../format";
import type { RootConfig, ScheduleWindow, Wifi } from "../types";
import { Empty, Icon, Segmented, Switch, ToggleChip, useUi } from "../ui";

export function networkLabel(cfg: RootConfig, w: Wifi): string {
  if (!w.vlan) return `Management (${w.network}, untagged)`;
  const v = cfg.vlans.find((x) => x.id === w.vlan);
  return v ? `${v.name || v.id} · VLAN ${v.vlan_id}` : `${w.vlan} (missing VLAN)`;
}

function blankWifi(cfg: RootConfig): Wifi {
  return {
    id: nextId("wifi", cfg.wifis),
    name: "",
    enabled: true,
    band: ["2g", "5g"],
    ssid: "",
    encryption: "sae-mixed",
    key: "",
    hidden: false,
    isolate: false,
    steering: false,
    network: "lan",
    vlan: "",
    mac_acl: "off",
    allowed_macs: [],
    schedule: [],
    rate_limit: { down_kbps: 0, up_kbps: 0 },
  };
}

export default function WifiPage() {
  const { cfg, save } = useData();
  const { confirm } = useUi();
  const [draft, setDraft] = useState<Wifi | null>(cfg.wifis[0] ? { ...cfg.wifis[0] } : null);
  // Bumped to remount the editor (dropping its edits) when reverting.
  const [rev, setRev] = useState(0);
  const isNew = !!draft && !cfg.wifis.some((w) => w.id === draft.id);

  const pick = (w: Wifi) => setDraft({ ...w });

  const remove = async (w: Wifi) => {
    const groups = cfg.groups.filter((g) => g.wifi.includes(w.id));
    const ok = await confirm({
      title: `Delete ${w.ssid || w.name || w.id}?`,
      body: (
        <p>
          The profile is removed from the controller
          {groups.length > 0 && <> and from {groups.map((g) => g.name || g.id).join(", ")}</>}. APs keep broadcasting
          it until those groups are deployed again.
        </p>
      ),
      confirmLabel: "Delete network",
      danger: true,
    });
    if (!ok) return;
    const saved = await save(
      {
        ...cfg,
        wifis: cfg.wifis.filter((x) => x.id !== w.id),
        groups: cfg.groups.map((g) => ({ ...g, wifi: g.wifi.filter((x) => x !== w.id) })),
      },
      `Deleted ${w.ssid || w.id}`,
    );
    if (saved) setDraft(null);
  };

  return (
    <div className="page">
      <header className="page-head">
        <div>
          <h1>Wi-Fi networks</h1>
          <p>SSID profiles. Add them to a group, then deploy the group to put them on the air.</p>
        </div>
        <button type="button" className="btn btn-primary" onClick={() => setDraft(blankWifi(cfg))}>
          <Icon name="plus" />
          New network
        </button>
      </header>

      <div className="split">
        <div className="split-main stack" style={{ gap: 10 }}>
          {cfg.wifis.length === 0 && !draft && (
            <div className="card">
              <Empty
                title="No Wi-Fi networks yet"
                action={
                  <button type="button" className="btn btn-primary" onClick={() => setDraft(blankWifi(cfg))}>
                    <Icon name="plus" />
                    New network
                  </button>
                }
              >
                Define an SSID once and deploy it to any group of APs.
              </Empty>
            </div>
          )}
          {cfg.wifis.map((w) => {
            const flags = [w.steering && "Band steering", w.fast_roaming && "802.11r", w.isolate && "Isolated", w.hidden && "Hidden"].filter(Boolean);
            return (
              <button
                key={w.id}
                type="button"
                className="net-card"
                aria-pressed={draft?.id === w.id}
                onClick={() => pick(w)}
              >
                <span className={`net-icon${w.enabled ? "" : " off"}`}>
                  <Icon name="wifi" size={20} />
                </span>
                <span className="net-main">
                  <span className="row" style={{ gap: 8 }}>
                    <strong>{w.ssid || "(no SSID)"}</strong>
                    {!w.enabled && <span className="chip chip-sq">Disabled</span>}
                  </span>
                  <span>
                    {encryptionLabel(w.encryption)} · {networkLabel(cfg, w)}
                  </span>
                </span>
                <span className="chips">
                  {w.band.map((b) => (
                    <span key={b} className={`chip chip-sq band-${b}`}>
                      {bandLabel(b)}
                    </span>
                  ))}
                </span>
                {flags.length > 0 && (
                  <span className="chips" style={{ minWidth: 140, justifyContent: "flex-end" }}>
                    {flags.map((f) => (
                      <span key={f as string} className="chip chip-outline">
                        {f}
                      </span>
                    ))}
                  </span>
                )}
              </button>
            );
          })}
        </div>

        {draft && (
          <WifiEditor
            key={`${draft.id}-${rev}`}
            initial={draft}
            isNew={isNew}
            onSaved={(w) => setDraft({ ...w })}
            onCancel={() => {
              setDraft(isNew ? null : { ...cfg.wifis.find((w) => w.id === draft.id)! });
              setRev((r) => r + 1);
            }}
            onDelete={() => void remove(draft)}
          />
        )}
      </div>
    </div>
  );
}

function WifiEditor({
  initial,
  isNew,
  onSaved,
  onCancel,
  onDelete,
}: {
  initial: Wifi;
  isNew: boolean;
  onSaved: (w: Wifi) => void;
  onCancel: () => void;
  onDelete: () => void;
}) {
  const { cfg, save } = useData();
  const [w, setW] = useState<Wifi>(initial);
  const [showKey, setShowKey] = useState(false);
  const [busy, setBusy] = useState(false);
  const set = (patch: Partial<Wifi>) => setW((cur) => ({ ...cur, ...patch }));
  const updateWindow = (i: number, patch: Partial<ScheduleWindow>) =>
    set({ schedule: (w.schedule ?? []).map((x, xi) => (xi === i ? { ...x, ...patch } : x)) });

  const groups = cfg.groups.filter((g) => g.wifi.includes(w.id)).map((g) => g.name || g.id);
  const keyRequired = needsKey(w.encryption);
  const keyTooShort = keyRequired && w.key.length > 0 && w.key.length < 8;
  const problems = [
    !w.ssid.trim() && "an SSID",
    w.band.length === 0 && "at least one band",
    keyRequired && !w.key && "a passphrase",
  ].filter(Boolean) as string[];
  const dirty = JSON.stringify(w) !== JSON.stringify(initial) || isNew;

  const submit = async () => {
    setBusy(true);
    const wifis = isNew ? [...cfg.wifis, w] : cfg.wifis.map((x) => (x.id === w.id ? w : x));
    const ok = await save({ ...cfg, wifis }, `Saved ${w.ssid}`);
    setBusy(false);
    if (ok) onSaved(w);
  };

  return (
    <section className="card split-side" aria-label={isNew ? "New network" : `Edit ${initial.ssid}`}>
      <div className="editor-head">
        <div>
          <h2>{isNew ? "New network" : initial.ssid || initial.name || initial.id}</h2>
          <p>{isNew ? "Not saved yet" : groups.length ? `In groups: ${groups.join(", ")}` : "Not in any group"}</p>
        </div>
        {!isNew && (
          <button type="button" className="btn btn-icon" aria-label="Delete network" onClick={onDelete}>
            <Icon name="trash" />
          </button>
        )}
      </div>
      <form
        className="editor-body"
        onSubmit={(e) => {
          e.preventDefault();
          if (!problems.length && !keyTooShort) void submit();
        }}
      >
        <div className="field-row">
          <label className="field">
            SSID
            <input type="text" required value={w.ssid} onChange={(e) => set({ ssid: e.target.value })} />
          </label>
          <label className="field">
            Profile name
            <input type="text" value={w.name} placeholder="Optional" onChange={(e) => set({ name: e.target.value })} />
          </label>
        </div>

        <fieldset className="field">
          <legend>Bands</legend>
          <div className="chips" style={{ gap: 8 }}>
            {BANDS.map((b) => {
              const on = w.band.includes(b);
              return (
                <ToggleChip
                  key={b}
                  check
                  on={on}
                  onToggle={() => set({ band: on ? w.band.filter((x) => x !== b) : [...w.band, b] })}
                >
                  {bandLabel(b)}
                </ToggleChip>
              );
            })}
          </div>
        </fieldset>

        <div className="field-row">
          <label className="field">
            Security
            <select value={w.encryption} onChange={(e) => set({ encryption: e.target.value })}>
              {ENCRYPTIONS.map((x) => (
                <option key={x.value} value={x.value}>
                  {x.label}
                </option>
              ))}
            </select>
          </label>
          {keyRequired && (
            <label className="field">
              Passphrase
              <span className="affix">
                <input
                  type={showKey ? "text" : "password"}
                  autoComplete="new-password"
                  value={w.key}
                  aria-invalid={keyTooShort || undefined}
                  onChange={(e) => set({ key: e.target.value })}
                />
                <button
                  type="button"
                  className="btn btn-quiet btn-icon"
                  aria-label={showKey ? "Hide passphrase" : "Show passphrase"}
                  aria-pressed={showKey}
                  onClick={() => setShowKey((s) => !s)}
                >
                  <Icon name={showKey ? "eyeOff" : "eye"} />
                </button>
              </span>
              {keyTooShort && <span className="hint" style={{ color: "var(--bad-ink)" }}>At least 8 characters.</span>}
            </label>
          )}
        </div>

        <div className="field-row">
          <label className="field">
            Network
            <select value={w.vlan} onChange={(e) => set({ vlan: e.target.value })}>
              <option value="">Management (untagged)</option>
              {cfg.vlans.map((v) => (
                <option key={v.id} value={v.id}>
                  {v.name || v.id} · VLAN {v.vlan_id}
                </option>
              ))}
            </select>
            <span className="hint">
              {w.vlan ? "Tagged VLANs need a trunk port on each AP." : (
                <>
                  Add tagged networks under <a href="#/vlans">VLANs</a>.
                </>
              )}
            </span>
          </label>
          {!w.vlan && (
            <label className="field">
              Interface on the AP
              <input type="text" className="mono" value={w.network} onChange={(e) => set({ network: e.target.value })} />
              <span className="hint">The UCI interface, usually lan.</span>
            </label>
          )}
        </div>

        <div className="switch-list">
          <Switch label="Enabled" help="Broadcast this network when deployed" checked={w.enabled} onChange={(v) => set({ enabled: v })} />
          <Switch
            label="Band steering"
            help="usteer with 802.11k/v. The first deploy installs usteer and full wpad (needs package feeds); redeploy after a sysupgrade."
            checked={w.steering ?? false}
            onChange={(v) => set({ steering: v })}
          />
          <Switch
            label="Fast roaming (802.11r)"
            help="Clients move between APs without a full reconnect. Some older devices can’t join an SSID that offers it."
            checked={w.fast_roaming ?? false}
            onChange={(v) => set({ fast_roaming: v })}
          />
          <Switch label="Isolate clients" help="Stations on this SSID can’t reach each other" checked={w.isolate} onChange={(v) => set({ isolate: v })} />
          <Switch label="Hidden SSID" help="Don’t broadcast the network name" checked={w.hidden} onChange={(v) => set({ hidden: v })} />
        </div>

        <fieldset className="field">
          <legend>MAC filter</legend>
          <Segmented<"off" | "allow">
            label="MAC filter"
            value={w.mac_acl ?? "off"}
            onChange={(mac_acl) => set({ mac_acl })}
            options={[
              { value: "off", label: "Off" },
              { value: "allow", label: "Allow list" },
            ]}
          />
          {w.mac_acl === "allow" && (
            <label className="field">
              Allowed MACs
              <textarea
                className="code"
                style={{ minHeight: 80 }}
                placeholder="aa:bb:cc:dd:ee:ff"
                value={(w.allowed_macs ?? []).join("\n")}
                onChange={(e) =>
                  set({ allowed_macs: e.target.value.split(/[\s,]+/).filter(Boolean).map((x) => x.toLowerCase()) })
                }
              />
              <span className="hint">
                One per line. Blocked clients (Clients page) are denied even when listed here. Applied when a group
                deploys.
              </span>
            </label>
          )}
        </fieldset>

        <fieldset className="field">
          <legend>Schedule</legend>
          <span className="hint">
            The SSID is on only inside these windows, in AP local time (set the timezone in Settings). Empty: always
            on. The AP's cron applies it, so it keeps working when the controller is down.
          </span>
          {(w.schedule ?? []).map((win, i) => (
            <div key={i} className="alert-rule">
              <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
                {["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"].map((d, di) => (
                  <ToggleChip
                    key={d}
                    check
                    on={win.days.includes(di)}
                    onToggle={() =>
                      updateWindow(i, {
                        days: win.days.includes(di) ? win.days.filter((x) => x !== di) : [...win.days, di],
                      })
                    }
                  >
                    {d}
                  </ToggleChip>
                ))}
              </div>
              <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
                <label className="row" style={{ fontSize: "0.75rem", color: "var(--muted)" }}>
                  From
                  <input
                    type="time"
                    className="input"
                    style={{ width: "auto", minHeight: 32 }}
                    value={win.start}
                    onChange={(e) => updateWindow(i, { start: e.target.value })}
                  />
                </label>
                <label className="row" style={{ fontSize: "0.75rem", color: "var(--muted)" }}>
                  To
                  <input
                    type="time"
                    className="input"
                    style={{ width: "auto", minHeight: 32 }}
                    value={win.end}
                    onChange={(e) => updateWindow(i, { end: e.target.value })}
                  />
                </label>
                <button
                  type="button"
                  className="btn btn-sm btn-quiet"
                  onClick={() => set({ schedule: (w.schedule ?? []).filter((_, xi) => xi !== i) })}
                >
                  Remove
                </button>
              </div>
            </div>
          ))}
          <button
            type="button"
            className="btn btn-sm"
            style={{ alignSelf: "flex-start" }}
            onClick={() =>
              set({ schedule: [...(w.schedule ?? []), { days: [1, 2, 3, 4, 5], start: "08:00", end: "18:00" }] })
            }
          >
            <Icon name="plus" size={14} />
            Add window
          </button>
        </fieldset>

        <fieldset className="field">
          <legend>Rate limit</legend>
          <div className="field-row">
            <label className="field">
              Download
              <span className="affix">
                <input
                  type="number"
                  min={0}
                  max={1000000}
                  value={w.rate_limit?.down_kbps ?? 0}
                  onChange={(e) =>
                    set({
                      rate_limit: {
                        ...(w.rate_limit ?? { down_kbps: 0, up_kbps: 0 }),
                        down_kbps: Math.max(0, Number(e.target.value) || 0),
                      },
                    })
                  }
                />
                <span className="affix-text">kbit/s</span>
              </span>
            </label>
            <label className="field">
              Upload
              <span className="affix">
                <input
                  type="number"
                  min={0}
                  max={1000000}
                  value={w.rate_limit?.up_kbps ?? 0}
                  onChange={(e) =>
                    set({
                      rate_limit: {
                        ...(w.rate_limit ?? { down_kbps: 0, up_kbps: 0 }),
                        up_kbps: Math.max(0, Number(e.target.value) || 0),
                      },
                    })
                  }
                />
                <span className="affix-text">kbit/s</span>
              </span>
            </label>
          </div>
          <span className="hint">
            0 means no cap. Applied on the APs with tc (the controller firmware ships it; stock APs need the tc
            packages). Per-client caps are set from the Clients page.
          </span>
        </fieldset>

        <div className="row" style={{ gap: 10 }}>
          <button type="submit" className="btn btn-primary" disabled={busy || !dirty || problems.length > 0 || keyTooShort}>
            {busy && <span className="spinner" aria-hidden="true" />}
            {isNew ? "Create network" : "Save network"}
          </button>
          <button type="button" className="btn" onClick={onCancel} disabled={busy}>
            {isNew ? "Cancel" : "Revert"}
          </button>
          <span className="hint">
            {problems.length ? `Needs ${problems.join(", ")}.` : "Saving stores the profile. APs change when you deploy."}
          </span>
        </div>
      </form>
    </section>
  );
}
