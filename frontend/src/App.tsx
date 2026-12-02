import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { apiGet, apiPost, apiPutJson } from "./api";
import { DataContext, type AppData } from "./data";
import { collectClients, fmtAgo } from "./format";
import ClientsPage from "./pages/Clients";
import DevicesPage from "./pages/Devices";
import GroupsPage from "./pages/Groups";
import SettingsPage from "./pages/Settings";
import VlansPage from "./pages/Vlans";
import WifiPage from "./pages/Wifi";
import type { DeployState, RootConfig, StatusHost } from "./types";
import { Dialog, errMsg, Icon, Spinner, UiContext, type ConfirmOptions, type IconName, type UiApi } from "./ui";

const ROUTES = [
  { id: "devices", label: "Devices", icon: "devices" },
  { id: "clients", label: "Clients", icon: "clients" },
  { id: "wifi", label: "Wi-Fi networks", icon: "wifi" },
  { id: "vlans", label: "VLANs", icon: "vlans" },
  { id: "groups", label: "Groups & deploy", icon: "groups" },
  { id: "settings", label: "Settings", icon: "settings" },
] as const satisfies readonly { id: string; label: string; icon: IconName }[];

type Route = (typeof ROUTES)[number]["id"];

function routeFromHash(): Route {
  const h = window.location.hash.replace(/^#\/?/, "");
  return (ROUTES.find((r) => r.id === h)?.id ?? "devices") as Route;
}

// Status is cheap to read (cached on the controller), so keep it fresh while
// the page is open. Polling the APs themselves stays on the server's schedule.
const STATUS_REFRESH_MS = 30_000;

interface Toast {
  id: number;
  msg: string;
  kind: "ok" | "error";
}

export default function App() {
  const [route, setRoute] = useState<Route>(routeFromHash);
  const [cfg, setCfg] = useState<RootConfig | null>(null);
  const [hosts, setHosts] = useState<StatusHost[]>([]);
  const [deploys, setDeploys] = useState<Record<string, DeployState>>({});
  const [loadErr, setLoadErr] = useState<string | null>(null);
  const [polling, setPolling] = useState(false);
  const [fetchedAt, setFetchedAt] = useState(() => Date.now());
  const [now, setNow] = useState(() => Date.now());
  const [toasts, setToasts] = useState<Toast[]>([]);
  const [confirmReq, setConfirmReq] = useState<(ConfirmOptions & { resolve: (v: boolean) => void }) | null>(null);
  const toastId = useRef(0);

  useEffect(() => {
    const onHash = () => setRoute(routeFromHash());
    window.addEventListener("hashchange", onHash);
    return () => window.removeEventListener("hashchange", onHash);
  }, []);

  useEffect(() => {
    const label = ROUTES.find((r) => r.id === route)?.label;
    document.title = `${label} · AP Controller`;
    window.scrollTo(0, 0);
  }, [route]);

  const toast = useCallback((msg: string, kind: "ok" | "error" = "ok") => {
    const id = ++toastId.current;
    setToasts((t) => [...t, { id, msg, kind }]);
    window.setTimeout(() => setToasts((t) => t.filter((x) => x.id !== id)), kind === "error" ? 9000 : 3500);
  }, []);

  const ui: UiApi = useMemo(
    () => ({
      toast,
      confirm: (opts) => new Promise<boolean>((resolve) => setConfirmReq({ ...opts, resolve })),
    }),
    [toast],
  );

  const closeConfirm = (v: boolean) => {
    confirmReq?.resolve(v);
    setConfirmReq(null);
  };

  const loadStatus = useCallback(async () => {
    const [s, d] = await Promise.all([
      apiGet<{ hosts: StatusHost[] }>("/api/v1/status"),
      apiGet<{ groups: Record<string, DeployState> }>("/api/v1/deploys"),
    ]);
    setHosts(s.hosts);
    setDeploys(d.groups);
    setFetchedAt(Date.now());
  }, []);

  const refresh = useCallback(async () => {
    try {
      const [c] = await Promise.all([apiGet<RootConfig>("/api/v1/config?include_secrets=true"), loadStatus()]);
      setCfg(c);
      setLoadErr(null);
    } catch (e) {
      setLoadErr(errMsg(e));
      throw e;
    }
  }, [loadStatus]);

  const pollNow = useCallback(async () => {
    setPolling(true);
    try {
      await apiPost("/api/v1/poll");
      await loadStatus();
    } catch (e) {
      const m = errMsg(e);
      toast(m.includes("409") ? "A poll is already running." : `Poll failed: ${m}`, "error");
    } finally {
      setPolling(false);
    }
  }, [loadStatus, toast]);

  useEffect(() => {
    // Show cached status immediately, then poll so reachability is live.
    void (async () => {
      try {
        await refresh();
      } catch {
        return;
      }
      setPolling(true);
      try {
        await apiPost("/api/v1/poll");
        await loadStatus();
      } catch {
        // Cached status stays in place.
      } finally {
        setPolling(false);
      }
    })();
  }, [refresh, loadStatus]);

  useEffect(() => {
    const t = window.setInterval(() => {
      void loadStatus().catch(() => undefined);
    }, STATUS_REFRESH_MS);
    const tick = window.setInterval(() => setNow(Date.now()), 5000);
    return () => {
      window.clearInterval(t);
      window.clearInterval(tick);
    };
  }, [loadStatus]);

  const save = useCallback(
    async (next: RootConfig, okMsg = "Saved") => {
      try {
        await apiPutJson("/api/v1/config", next);
        setCfg(next);
        toast(okMsg);
        void loadStatus().catch(() => undefined);
        return true;
      } catch (e) {
        toast(`Save failed: ${errMsg(e)}`, "error");
        return false;
      }
    },
    [toast, loadStatus],
  );

  const statusBy = useMemo(() => new Map(hosts.map((h) => [h.section, h])), [hosts]);

  const polledAgo = useMemo(() => {
    const seen = hosts.map((h) => h.lastcontact).filter((s) => s >= 0);
    if (!seen.length) return null;
    return Math.min(...seen) + Math.max(0, Math.round((now - fetchedAt) / 1000));
  }, [hosts, now, fetchedAt]);

  if (!cfg) {
    return (
      <div className="loading-screen">
        {loadErr ? (
          <>
            <p className="empty-title">Couldn’t reach the controller</p>
            <p className="muted mono">{loadErr}</p>
            <button type="button" className="btn btn-primary" onClick={() => void refresh().catch(() => undefined)}>
              Try again
            </button>
          </>
        ) : (
          <Spinner label="Loading…" />
        )}
      </div>
    );
  }

  const data: AppData = { cfg, hosts, statusBy, deploys, polledAgo, polling, save, refresh, pollNow };
  const clientTotal = collectClients(cfg, hosts).length;
  const pendingGroups = cfg.groups.filter((g) => deploys[g.id]?.pending && g.host.length && g.wifi.length).length;

  return (
    <UiContext.Provider value={ui}>
      <DataContext.Provider value={data}>
        <div className="shell">
          <nav className="nav" aria-label="Primary">
            <div className="nav-brand">
              <span className="nav-mark">
                <Icon name="wifi" size={18} />
              </span>
              <span className="nav-title">AP Controller</span>
            </div>
            <div className="nav-links">
              {ROUTES.map((r) => (
                <a
                  key={r.id}
                  href={`#/${r.id}`}
                  className="nav-link"
                  aria-current={route === r.id ? "page" : undefined}
                >
                  <Icon name={r.icon} size={18} />
                  {r.label}
                  {r.id === "devices" && <span className="nav-count">{cfg.hosts.length}</span>}
                  {r.id === "clients" && <span className="nav-count">{clientTotal}</span>}
                  {r.id === "groups" && pendingGroups > 0 && (
                    <span className="nav-dot" role="img" aria-label={`${pendingGroups} with undeployed changes`} />
                  )}
                </a>
              ))}
            </div>
            <div className="nav-status">
              <strong>
                {polling ? (
                  <span className="spinner" aria-hidden="true" />
                ) : (
                  <span className="dot" aria-hidden="true" />
                )}
                {polling ? "Polling APs…" : "Poller running"}
              </strong>
              <span>
                Every {cfg.global.interval} min · last {fmtAgo(polledAgo)}
              </span>
            </div>
          </nav>

          <main className="main">
            {route === "devices" && <DevicesPage />}
            {route === "clients" && <ClientsPage />}
            {route === "wifi" && <WifiPage />}
            {route === "vlans" && <VlansPage />}
            {route === "groups" && <GroupsPage />}
            {route === "settings" && <SettingsPage />}
          </main>
        </div>

        <div className="toasts" role="status" aria-live="polite">
          {toasts.map((t) => (
            <div key={t.id} className={`toast ${t.kind}`}>
              <Icon name={t.kind === "error" ? "alert" : "check"} />
              <span>{t.msg}</span>
              <button
                type="button"
                aria-label="Dismiss"
                onClick={() => setToasts((all) => all.filter((x) => x.id !== t.id))}
              >
                <Icon name="x" size={14} />
              </button>
            </div>
          ))}
        </div>

        <Dialog
          open={!!confirmReq}
          title={confirmReq?.title ?? ""}
          onClose={() => closeConfirm(false)}
          footer={
            <>
              <button type="button" className="btn" onClick={() => closeConfirm(false)}>
                Cancel
              </button>
              <button
                type="button"
                className={`btn ${confirmReq?.danger ? "btn-danger" : "btn-primary"}`}
                onClick={() => closeConfirm(true)}
              >
                {confirmReq?.confirmLabel}
              </button>
            </>
          }
        >
          {confirmReq?.body}
        </Dialog>
      </DataContext.Provider>
    </UiContext.Provider>
  );
}
