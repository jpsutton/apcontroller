import { useState } from "react";
import { useData } from "../data";
import { nextId } from "../format";
import type { Host, RootConfig, Vlan } from "../types";
import { Empty, Icon, useUi } from "../ui";

type Cell = "U" | "T" | "N" | "W";

// Which VLANs a deploy would provision on each AP: those used by an SSID in
// any group the AP belongs to. Without a trunk port the agent skips them.
function vlanMatrix(cfg: RootConfig, host: Host): Record<string, Cell> {
  const used = new Set<string>();
  for (const g of cfg.groups) {
    if (!g.host.includes(host.id)) continue;
    for (const wid of g.wifi) {
      const w = cfg.wifis.find((x) => x.id === wid);
      if (w?.vlan) used.add(w.vlan);
    }
  }
  const out: Record<string, Cell> = {};
  for (const v of cfg.vlans) out[v.id] = !used.has(v.id) ? "N" : host.trunk_port ? "T" : "W";
  return out;
}

const CELL_TITLE: Record<Cell, string> = {
  U: "Untagged",
  T: "Tagged on the trunk port",
  N: "Not provisioned",
  W: "Needed, but this AP has no trunk port set",
};

export default function VlansPage() {
  const { cfg, save } = useData();
  const { confirm } = useUi();
  const [editing, setEditing] = useState<Vlan | null>(null);
  const [add, setAdd] = useState({ name: "", vlan_id: "", device: "br-lan" });

  const ssidsOn = (vid: string) => cfg.wifis.filter((w) => w.vlan === vid);
  const untagged = cfg.wifis.filter((w) => !w.vlan);
  const tagTaken = (tag: number, except?: string) => cfg.vlans.some((v) => v.vlan_id === tag && v.id !== except);

  const addTag = Number(add.vlan_id);
  const addValid = add.vlan_id !== "" && addTag >= 1 && addTag <= 4094 && !tagTaken(addTag) && add.device.trim() !== "";

  const submitAdd = async () => {
    const v: Vlan = { id: nextId("vlan", cfg.vlans), name: add.name.trim(), vlan_id: addTag, device: add.device.trim() };
    if (await save({ ...cfg, vlans: [...cfg.vlans, v] }, `Added VLAN ${v.vlan_id}`)) {
      setAdd({ name: "", vlan_id: "", device: "br-lan" });
    }
  };

  const submitEdit = async () => {
    if (!editing) return;
    if (await save({ ...cfg, vlans: cfg.vlans.map((v) => (v.id === editing.id ? editing : v)) }, "VLAN saved")) {
      setEditing(null);
    }
  };

  const remove = async (v: Vlan) => {
    const affected = ssidsOn(v.id);
    const ok = await confirm({
      title: `Delete VLAN ${v.vlan_id}${v.name ? ` (${v.name})` : ""}?`,
      body:
        affected.length > 0 ? (
          <p>
            {affected.map((w) => w.ssid).join(", ")} will move to the untagged management network. Deploy the affected
            groups to apply that on the APs.
          </p>
        ) : (
          <p>No Wi-Fi network uses it.</p>
        ),
      confirmLabel: "Delete VLAN",
      danger: true,
    });
    if (!ok) return;
    await save(
      {
        ...cfg,
        vlans: cfg.vlans.filter((x) => x.id !== v.id),
        wifis: cfg.wifis.map((w) => (w.vlan === v.id ? { ...w, vlan: "" } : w)),
      },
      `Deleted VLAN ${v.vlan_id}`,
    );
  };

  const editTag = editing ? editing.vlan_id : 0;
  const editValid = !!editing && editTag >= 1 && editTag <= 4094 && !tagTaken(editTag, editing.id) && editing.device.trim() !== "";

  return (
    <div className="page">
      <header className="page-head">
        <div>
          <h1>VLANs</h1>
          <p>
            Tagged networks are built on each AP’s bridge over its trunk port (set per device). The management network
            stays untagged on every port. Put an SSID on a VLAN from <a href="#/wifi">Wi-Fi networks</a>.
          </p>
        </div>
      </header>

      <section className="card" aria-label="VLAN list">
        <div className="table-wrap">
          <table className="data" style={{ minWidth: 680 }}>
            <thead>
              <tr>
                <th scope="col">Name</th>
                <th scope="col">802.1Q tag</th>
                <th scope="col">Bridge</th>
                <th scope="col">Carried SSIDs</th>
                <th scope="col" className="num">
                  <span className="sr-only">Actions</span>
                </th>
              </tr>
            </thead>
            <tbody>
              <tr style={{ background: "var(--surface-2)" }}>
                <td>
                  <strong>Management</strong> <span className="hint">built in</span>
                </td>
                <td className="mono">untagged</td>
                <td className="mono">per AP</td>
                <td>
                  <div className="chips">
                    {untagged.length ? untagged.map((w) => <span key={w.id} className="chip chip-accent">{w.ssid}</span>) : "—"}
                  </div>
                </td>
                <td />
              </tr>
              {cfg.vlans.map((v) =>
                editing?.id === v.id ? (
                  <tr key={v.id}>
                    <td>
                      <input
                        className="input"
                        aria-label="Name"
                        value={editing.name}
                        onChange={(e) => setEditing({ ...editing, name: e.target.value })}
                      />
                    </td>
                    <td>
                      <input
                        className="input mono"
                        type="number"
                        min={1}
                        max={4094}
                        aria-label="802.1Q tag"
                        aria-invalid={!editValid || undefined}
                        style={{ width: 110 }}
                        value={editing.vlan_id}
                        onChange={(e) => setEditing({ ...editing, vlan_id: Number(e.target.value) })}
                      />
                    </td>
                    <td>
                      <input
                        className="input mono"
                        aria-label="Bridge device"
                        style={{ width: 140 }}
                        value={editing.device}
                        onChange={(e) => setEditing({ ...editing, device: e.target.value })}
                      />
                    </td>
                    <td className="hint">{tagTaken(editTag, editing.id) ? "Tag already used" : ""}</td>
                    <td className="num" style={{ whiteSpace: "nowrap" }}>
                      <button type="button" className="btn btn-sm" onClick={() => setEditing(null)}>
                        Cancel
                      </button>{" "}
                      <button type="button" className="btn btn-sm btn-primary" disabled={!editValid} onClick={() => void submitEdit()}>
                        Save
                      </button>
                    </td>
                  </tr>
                ) : (
                  <tr key={v.id}>
                    <td>
                      <strong>{v.name || v.id}</strong>
                    </td>
                    <td className="mono">{v.vlan_id}</td>
                    <td className="mono">{v.device}</td>
                    <td>
                      <div className="chips">
                        {ssidsOn(v.id).length
                          ? ssidsOn(v.id).map((w) => <span key={w.id} className="chip chip-accent">{w.ssid}</span>)
                          : <span className="muted">None</span>}
                      </div>
                    </td>
                    <td className="num" style={{ whiteSpace: "nowrap" }}>
                      <button type="button" className="btn btn-sm" onClick={() => setEditing({ ...v })}>
                        Edit
                      </button>{" "}
                      <button type="button" className="btn btn-sm btn-link-danger" onClick={() => void remove(v)}>
                        Delete
                      </button>
                    </td>
                  </tr>
                ),
              )}
            </tbody>
          </table>
        </div>
        <form
          className="toolbar"
          style={{ borderBottom: 0, borderTop: "1px solid var(--line)", background: "var(--surface-2)", alignItems: "flex-end" }}
          onSubmit={(e) => {
            e.preventDefault();
            if (addValid) void submitAdd();
          }}
        >
          <label className="field" style={{ flex: "2 1 200px" }}>
            Name
            <input type="text" placeholder="e.g. Cameras" value={add.name} onChange={(e) => setAdd({ ...add, name: e.target.value })} />
          </label>
          <label className="field" style={{ flex: "1 1 120px" }}>
            Tag (1–4094)
            <input
              type="number"
              className="mono"
              min={1}
              max={4094}
              value={add.vlan_id}
              aria-invalid={(add.vlan_id !== "" && !addValid) || undefined}
              onChange={(e) => setAdd({ ...add, vlan_id: e.target.value })}
            />
          </label>
          <label className="field" style={{ flex: "1 1 140px" }}>
            Bridge
            <input type="text" className="mono" value={add.device} onChange={(e) => setAdd({ ...add, device: e.target.value })} />
          </label>
          <button type="submit" className="btn btn-primary" disabled={!addValid}>
            <Icon name="plus" />
            Add VLAN
          </button>
          {add.vlan_id !== "" && tagTaken(addTag) && (
            <span className="hint" style={{ color: "var(--bad-ink)", flexBasis: "100%" }}>
              VLAN {addTag} already exists.
            </span>
          )}
        </form>
      </section>

      <section className="card" aria-labelledby="matrix-h">
        <div className="card-head">
          <div>
            <h2 id="matrix-h">What each AP will carry</h2>
            <p>Worked out from group membership. A VLAN only reaches an AP that broadcasts an SSID on it.</p>
          </div>
          <div className="legend" style={{ gap: 14 }}>
            {(["U", "T", "N", "W"] as Cell[]).map((c) => (
              <span key={c} className="row" style={{ gap: 6 }}>
                <span className={`mcell mcell-${c.toLowerCase()}`} aria-hidden="true">
                  {c === "N" ? "–" : c === "W" ? "!" : c}
                </span>
                {CELL_TITLE[c].replace(", but this AP has no trunk port set", " (no trunk port)")}
              </span>
            ))}
          </div>
        </div>
        {cfg.hosts.length === 0 ? (
          <Empty title="No access points yet">Add devices to see what each one will carry.</Empty>
        ) : (
          <div className="table-wrap">
            <table className="data" style={{ minWidth: 520 }}>
              <thead>
                <tr>
                  <th scope="col">Access point</th>
                  <th scope="col">Trunk port</th>
                  <th scope="col" className="center">
                    Mgmt
                  </th>
                  {cfg.vlans.map((v) => (
                    <th key={v.id} scope="col" className="center">
                      {v.name || v.id} · {v.vlan_id}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {cfg.hosts.map((h) => {
                  const m = vlanMatrix(cfg, h);
                  return (
                    <tr key={h.id}>
                      <th scope="row">{h.name || h.id}</th>
                      <td className="mono">{h.trunk_port || <span className="muted">none</span>}</td>
                      <td className="center">
                        <span className="mcell mcell-u" title={`Untagged, VLAN ${h.mgmt_vlan}`}>
                          <span aria-hidden="true">U</span>
                          <span className="sr-only">Untagged, VLAN {h.mgmt_vlan}</span>
                        </span>
                      </td>
                      {cfg.vlans.map((v) => {
                        const c = m[v.id];
                        return (
                          <td key={v.id} className="center">
                            <span className={`mcell mcell-${c.toLowerCase()}`} title={CELL_TITLE[c]}>
                              <span aria-hidden="true">{c === "N" ? "–" : c === "W" ? "!" : c}</span>
                              <span className="sr-only">{CELL_TITLE[c]}</span>
                            </span>
                          </td>
                        );
                      })}
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </div>
  );
}
