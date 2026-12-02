import { createContext, useContext } from "react";
import type { DeployState, RootConfig, StatusHost } from "./types";

export interface AppData {
  cfg: RootConfig;
  hosts: StatusHost[];
  statusBy: Map<string, StatusHost>;
  deploys: Record<string, DeployState>;
  // Seconds since the most recent successful poll of any AP, or null if none.
  polledAgo: number | null;
  polling: boolean;
  // Saves the whole config; resolves true on success (errors are toasted).
  save: (next: RootConfig, okMsg?: string) => Promise<boolean>;
  refresh: () => Promise<void>;
  pollNow: () => Promise<void>;
}

export const DataContext = createContext<AppData | null>(null);

export function useData(): AppData {
  const d = useContext(DataContext);
  if (!d) throw new Error("useData outside DataContext");
  return d;
}
