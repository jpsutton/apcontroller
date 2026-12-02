import { useState } from "react";
import { apiPostJson } from "../api";
import { useData } from "../data";
import { fmtAgo, fmtDate, hostLineState, nextId } from "../format";
import type { Group, Host } from "../types";
import { Console, Dialog, Empty, errMsg, Icon, Switch, useUi } from "../ui";

type StepState = "ok" | "fail" | "run" | "skip";

interface Step {
  host: Host;
  state: StepState;
  note: string;
}

interface Run {
  groupId: string;
  name: string;
  status: "running" | "done" | "error";
  startedAt: number;
  steps: Step[];
  output: string;
}

const HOST_LINE = /^(.*) \(([^()]*)\): (.*)$/;

// Turn deploy_group's verbose output into one result per AP. Each host gets an
// unindented "<name> (<ip>): RESULT" line, followed by indented agent notes.
function parseDeploy(output: string, hosts: Host[]): Step[] {
  const ips = new Set(hosts.map((h) => h.ipaddr));
  const byIp = new Map<string, { state: StepState; note: string[] }>();
  let current: { state: StepState; note: string[] } | null = null;
  for (const line of output.split("\n")) {
    const m = line.match(HOST_LINE);
    // Agent notes are indented two spaces; a host line is not (an unnamed host
    // prints " (<ip>): ..." with a single leading space).
    if (m && !line.startsWith("  ") && ips.has(m[2])) {
      const result = m[3];
      current = {
        state: result.startsWith("OK") ? "ok" : "fail",
        note: [
          result.startsWith("OK")
            ? result.includes("VLAN") ? "Applied, VLAN change verified" : "Applied"
            : result.startsWith("UNREACHABLE")
              ? "Unreachable after VLAN change; the AP will restore its previous config"
              : "Couldn’t upload or apply the config",
        ],
      };
      byIp.set(m[2], current);
    } else if (current && line.trim()) {
      current.note.push(line.trim());
    }
  }
  return hosts.map((h) => {
    const r = byIp.get(h.ipaddr);
    if (r) return { host: h, state: r.state, note: r.note.join("\n") };
    return { host: h, state: "skip", note: output.startsWith("No Wi-Fi") ? "Nothing to deploy" : "Skipped" };
  });
}

function deployTargets(hosts: Host[], g: Group): Host[] {
  return g.host
    .map((id) => hosts.find((h) => h.id === id))
    .filter((h): h is Host => !!h && h.enabled && !!h.ipaddr);
}

export default function GroupsPage() {
  const { cfg, deploys, statusBy, save, refresh } = useData();
  const { confirm, toast } = useUi();
  const [run, setRun] = useState<Run | null>(null);
  const [editing, setEditing] = useState<{ g: Group; isNew: boolean } | null>(null);

  const iv = cfg.global.interval;
  const now = Math.floor(Date.now() / 1000);
  const deployable = (g: Group) => g.host.length > 0 && g.wifi.length > 0;
  const pending = cfg.groups.filter((g) => deploys[g.id]?.pending && deployable(g));
  const busy = run?.status === "running";

  const lastText = (g: Group) => {
    const d = deploys[g.id];
    if (!d?.last_deployed) return "Never deployed";
    const res = d.total ? ` · ${d.ok} of ${d.total} succeeded` : "";
    return `Last deployed ${fmtAgo(now - d.last_deployed)}${res}`;
  };

  const deployOne = async (g: Group): Promise<boolean> => {
    const targets = deployTargets(cfg.hosts, g);
    setRun({
      groupId: g.id,
      name: g.name || g.id,
      status: "running",
      startedAt: Date.now(),
      steps: targets.map((host) => ({ host, state: "run", note: "Deploying…" })),
      output: "",
    });
    try {
      const r = await apiPostJson<{ stdout: string; stderr: string }>(
        `/api/v1/groups/${encodeURIComponent(g.id)}/deploy?verbose=true`,
      );
      const steps = parseDeploy(r.stdout, targets);
      setRun((cur) => cur && { ...cur, status: "done", steps, output: r.stdout || "(no output)" });
      const failed = steps.filter((s) => s.state === "fail").length;
      if (failed) toast(`${g.name || g.id}: ${failed} AP${failed === 1 ? "" : "s"} failed`, "error");
      else toast(`Deployed ${g.name || g.id}`);
      return failed === 0;
    } catch (e) {
      const m = errMsg(e);
      setRun(
        (cur) =>
          cur && {
            ...cur,
            status: "error",
            steps: cur.steps.map((s) => ({ ...s, state: "skip", note: "Not attempted" })),
            output: m.includes("409")
              ? "Another deploy is already running. Try again when it finishes."
              : `The deploy request failed (${m}). Check the controller log for details.`,
          },
      );
      return false;
    } finally {
      void refresh().catch(() => undefined);
    }
  };

  const askDeploy = async (groups: Group[]) => {
    const offline = new Set<string>();
    groups.forEach((g) =>
      deployTargets(cfg.hosts, g).forEach((h) => {
        if (hostLineState(h, statusBy.get(h.id), iv) === "offline") offline.add(h.name || h.id);
      }),
    );
    const wipes = groups.filter((g) => g.delete);
    const one = groups.length === 1 ? groups[0] : null;
    const targets = new Set(groups.flatMap((g) => deployTargets(cfg.hosts, g).map((h) => h.id)));
    const ok = await confirm({
      title: one ? `Deploy ${one.name || one.id}?` : `Deploy ${groups.length} groups?`,
      body: (
        <>
          <p>
            Pushes Wi-Fi config to {targets.size} access point{targets.size === 1 ? "" : "s"}. Wi-Fi on each AP restarts,
            so connected clients drop briefly.
          </p>
          {wipes.length > 0 && (
            <p>
              <strong>{wipes.map((g) => g.name || g.id).join(", ")}</strong> removes all existing Wi-Fi on its APs
              first.
            </p>
          )}
          {offline.size > 0 && (
            <p style={{ color: "var(--bad-ink)" }}>
              {[...offline].join(", ")} {offline.size === 1 ? "is" : "are"} unreachable and will likely fail.
            </p>
          )}
        </>
      ),
      confirmLabel: one ? "Deploy" : `Deploy ${groups.length} groups`,
    });
    if (!ok) return;
    for (const g of groups) await deployOne(g);
  };

  const newGroup = () =>
    setEditing({
      isNew: true,
      g: { id: nextId("group", cfg.groups), name: "", host: [], wifi: [], delete: false, useadditionalscript: false },
    });

  return (
    <div className="page">
      <header className="page-head">
        <div>
          <h1>Groups &amp; deploy</h1>
          <p>A group pairs access points with the Wi-Fi networks they should broadcast. Deploying pushes them out.</p>
        </div>
        <button type="button" className="btn" onClick={newGroup}>
          <Icon name="plus" />
          New group
        </button>
      </header>

      {pending.length > 0 && (
        <div className="banner" role="status">
          <Icon name="alert" size={20} />
          <div className="banner-text">
            <strong>Saved changes aren’t on the APs yet</strong>
            {pending.map((g) => g.name || g.id).join(", ")} {pending.length === 1 ? "differs" : "differ"} from what was
            last deployed.
          </div>
          <button type="button" className="btn btn-dark" disabled={busy} onClick={() => void askDeploy(pending)}>
            {pending.length === 1 ? `Deploy ${pending[0].name || pending[0].id}` : `Deploy ${pending.length} groups`}
          </button>
        </div>
      )}

      {cfg.groups.length === 0 ? (
        <div className="card">
          <Empty
            title="No groups yet"
            action={
              <button type="button" className="btn btn-primary" onClick={newGroup}>
                <Icon name="plus" />
                New group
              </button>
            }
          >
            Create a group, pick its access points and Wi-Fi networks, then deploy.
          </Empty>
        </div>
      ) : (
        <div className="split">
          <div className="split-main stack">
            {cfg.groups.map((g) => {
              const d = deploys[g.id];
              const opts = [
                g.useadditionalscript && "Runs the additional script first",
                g.delete && "Removes existing Wi-Fi on the AP first",
              ].filter(Boolean) as string[];
              return (
                <article key={g.id} className={`card group-card${run?.groupId === g.id ? " active" : ""}`}>
                  <div className="row" style={{ justifyContent: "space-between", alignItems: "flex-start" }}>
                    <div className="stack" style={{ gap: 3 }}>
                      <div className="row">
                        <h2>{g.name || g.id}</h2>
                        {d?.pending && deployable(g) && <span className="chip chip-warn chip-sq">Changes pending</span>}
                      </div>
                      <span className="hint" style={{ fontSize: "0.8125rem" }} title={d?.last_deployed ? fmtDate(d.last_deployed) : undefined}>
                        {lastText(g)}
                      </span>
                    </div>
                    <div className="row">
                      <button
                        type="button"
                        className="btn btn-icon"
                        aria-label={`Edit ${g.name || g.id}`}
                        onClick={() => setEditing({ g: { ...g }, isNew: false })}
                      >
                        <Icon name="edit" />
                      </button>
                      <button
                        type="button"
                        className="btn btn-primary"
                        disabled={busy || !deployable(g)}
                        onClick={() => void askDeploy([g])}
                      >
                        <Icon name="send" />
                        Deploy
                      </button>
                    </div>
                  </div>
                  <div className="group-cols">
                    <div>
                      <span className="label-sm">Access points</span>
                      <div className="chips">
                        {g.host.length === 0 && <span className="muted">None</span>}
                        {g.host.map((id) => {
                          const h = cfg.hosts.find((x) => x.id === id);
                          if (!h) return null;
                          const st = hostLineState(h, statusBy.get(id), iv);
                          return (
                            <span key={id} className={`chip chip-light chip-${st}`} title={st}>
                              <span className="dot" aria-hidden="true" />
                              {h.name || h.id}
                            </span>
                          );
                        })}
                      </div>
                    </div>
                    <div>
                      <span className="label-sm">Networks</span>
                      <div className="chips">
                        {g.wifi.length === 0 && <span className="muted">None</span>}
                        {g.wifi.map((id) => {
                          const w = cfg.wifis.find((x) => x.id === id);
                          return (
                            <span key={id} className="chip chip-accent" style={{ fontSize: "0.8125rem" }}>
                              {w ? w.ssid || w.name || id : id}
                            </span>
                          );
                        })}
                      </div>
                    </div>
                  </div>
                  {opts.length > 0 && (
                    <div className="chips group-opts">
                      {opts.map((o) => (
                        <span key={o} className="chip chip-outline">
                          {o}
                        </span>
                      ))}
                    </div>
                  )}
                </article>
              );
            })}
          </div>

          <section className="card split-side" aria-label="Deploy run" aria-live="polite">
            {!run ? (
              <Empty title="No deploy in this session">Deploy a group to see per-AP results here.</Empty>
            ) : (
              <>
                <div className="card-head">
                  <div>
                    <h2>Deploy · {run.name}</h2>
                    <p>
                      {run.status === "running"
                        ? `Pushing to ${run.steps.length} AP${run.steps.length === 1 ? "" : "s"}…`
                        : `${run.steps.filter((s) => s.state === "ok").length} of ${run.steps.length} succeeded`}
                    </p>
                  </div>
                  <RunChip run={run} />
                </div>
                <ol className="steps">
                  {run.steps.map((s) => (
                    <li key={s.host.id}>
                      <span className={`step-mark ${s.state}`} aria-hidden="true">
                        {s.state === "run" ? (
                          <span className="spinner" />
                        ) : s.state === "ok" ? (
                          <Icon name="check" size={14} />
                        ) : s.state === "fail" ? (
                          <Icon name="x" size={14} />
                        ) : (
                          "–"
                        )}
                      </span>
                      <span className="step-text">
                        {s.host.name || s.host.id}
                        <span className={s.state === "fail" ? "fail" : undefined}>{s.note}</span>
                      </span>
                    </li>
                  ))}
                </ol>
                {run.output && (
                  <div style={{ padding: "0 18px 18px" }}>
                    <Console label="Deploy output">{run.output}</Console>
                  </div>
                )}
              </>
            )}
          </section>
        </div>
      )}

      {editing && (
        <GroupEditor
          initial={editing.g}
          isNew={editing.isNew}
          onClose={() => setEditing(null)}
          onDelete={async () => {
            const g = editing.g;
            const ok = await confirm({
              title: `Delete ${g.name || g.id}?`,
              body: <p>The group is removed from the controller. Its APs keep their current Wi-Fi.</p>,
              confirmLabel: "Delete group",
              danger: true,
            });
            if (ok && (await save({ ...cfg, groups: cfg.groups.filter((x) => x.id !== g.id) }, `Deleted ${g.name || g.id}`))) {
              setEditing(null);
            }
          }}
        />
      )}
    </div>
  );
}

function RunChip({ run }: { run: Run }) {
  if (run.status === "running") return <span className="chip chip-accent">Running</span>;
  if (run.status === "error") return <span className="chip chip-offline">Failed</span>;
  const failed = run.steps.filter((s) => s.state === "fail").length;
  const ok = run.steps.filter((s) => s.state === "ok").length;
  if (failed === 0 && ok > 0) return <span className="chip chip-online">Succeeded</span>;
  if (ok === 0) return <span className="chip chip-offline">Failed</span>;
  return <span className="chip chip-offline">Partial</span>;
}

function GroupEditor({
  initial,
  isNew,
  onClose,
  onDelete,
}: {
  initial: Group;
  isNew: boolean;
  onClose: () => void;
  onDelete: () => void;
}) {
  const { cfg, save, statusBy } = useData();
  const [g, setG] = useState<Group>(initial);
  const [busy, setBusy] = useState(false);
  const toggle = (key: "host" | "wifi", id: string) =>
    setG((cur) => ({ ...cur, [key]: cur[key].includes(id) ? cur[key].filter((x) => x !== id) : [...cur[key], id] }));
  const valid = g.name.trim() !== "";

  const submit = async () => {
    setBusy(true);
    const groups = isNew ? [...cfg.groups, g] : cfg.groups.map((x) => (x.id === g.id ? g : x));
    const ok = await save({ ...cfg, groups }, `Saved ${g.name}`);
    setBusy(false);
    if (ok) onClose();
  };

  return (
    <Dialog
      open
      wide
      title={isNew ? "New group" : `Edit ${initial.name || initial.id}`}
      onClose={onClose}
      footer={
        <>
          {!isNew && (
            <button type="button" className="btn btn-link-danger" style={{ marginRight: "auto" }} onClick={onDelete}>
              <Icon name="trash" size={15} />
              Delete group
            </button>
          )}
          <button type="button" className="btn" onClick={onClose}>
            Cancel
          </button>
          <button type="submit" form="group-form" className="btn btn-primary" disabled={!valid || busy}>
            {busy && <span className="spinner" aria-hidden="true" />}
            {isNew ? "Create group" : "Save group"}
          </button>
        </>
      }
    >
      <form
        id="group-form"
        className="stack"
        style={{ gap: 18 }}
        onSubmit={(e) => {
          e.preventDefault();
          if (valid) void submit();
        }}
      >
        <label className="field">
          Name
          <input type="text" required value={g.name} placeholder="e.g. Whole house" onChange={(e) => setG({ ...g, name: e.target.value })} />
        </label>
        <div className="field-row">
          <fieldset className="field">
            <legend>Access points</legend>
            <div className="check-list">
              {cfg.hosts.length === 0 && <span className="muted" style={{ padding: 14 }}>No devices yet</span>}
              {cfg.hosts.map((h) => (
                <label key={h.id}>
                  <input type="checkbox" checked={g.host.includes(h.id)} onChange={() => toggle("host", h.id)} />
                  {h.name || h.id}
                  <span className="muted mono">
                    {h.ipaddr}
                    {hostLineState(h, statusBy.get(h.id), cfg.global.interval) === "offline" ? " · unreachable" : ""}
                  </span>
                </label>
              ))}
            </div>
          </fieldset>
          <fieldset className="field">
            <legend>Wi-Fi networks</legend>
            <div className="check-list">
              {cfg.wifis.length === 0 && <span className="muted" style={{ padding: 14 }}>No networks yet</span>}
              {cfg.wifis.map((w) => (
                <label key={w.id}>
                  <input type="checkbox" checked={g.wifi.includes(w.id)} onChange={() => toggle("wifi", w.id)} />
                  {w.ssid || w.name || w.id}
                  {!w.enabled && <span className="muted">disabled</span>}
                </label>
              ))}
            </div>
          </fieldset>
        </div>
        <div className="switch-list">
          <Switch
            label="Remove existing Wi-Fi first"
            help="Deletes every wifi-iface on the AP before applying this group’s networks"
            checked={g.delete}
            onChange={(v) => setG({ ...g, delete: v })}
          />
          <Switch
            label="Run the additional script"
            help={
              <>
                Runs the script from <a href="#/settings">Settings</a> once per network before Wi-Fi changes
              </>
            }
            checked={g.useadditionalscript}
            onChange={(v) => setG({ ...g, useadditionalscript: v })}
          />
        </div>
      </form>
    </Dialog>
  );
}
