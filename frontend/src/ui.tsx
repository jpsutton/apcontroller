import { createContext, useContext, useEffect, useId, useRef, useState, type ReactNode } from "react";
import { LINE_LABEL } from "./format";
import type { LineState } from "./types";

const PATHS: Record<string, ReactNode> = {
  devices: (
    <>
      <rect x="3" y="13" width="18" height="7" rx="2" />
      <path d="M7 16.5h.01M11 16.5h.01M8.5 9.5a5 5 0 0 1 7 0M6 7a8.5 8.5 0 0 1 12 0" />
    </>
  ),
  clients: (
    <>
      <rect x="4" y="5" width="16" height="11" rx="1.5" />
      <path d="M2 19h20" />
    </>
  ),
  events: (
    <>
      <path d="M4 5h16M4 12h16M4 19h9" />
      <circle cx="18" cy="19" r="2" />
    </>
  ),
  diff: (
    <>
      <rect x="3" y="3" width="8" height="14" rx="1.5" />
      <rect x="13" y="7" width="8" height="14" rx="1.5" />
      <path d="M5 7h4M5 10h4M15 14h4M15 17h4" />
    </>
  ),
  wifi: <path d="M2 8.5a15 15 0 0 1 20 0M5 12a10.5 10.5 0 0 1 14 0M8.5 15.5a5.5 5.5 0 0 1 7 0M12 19h.01" />,
  vlans: <path d="M12 3 2 8l10 5 10-5-10-5ZM2 13l10 5 10-5" />,
  groups: (
    <>
      <rect x="3" y="3" width="7" height="7" rx="1.5" />
      <rect x="14" y="3" width="7" height="7" rx="1.5" />
      <rect x="3" y="14" width="7" height="7" rx="1.5" />
      <path d="M17.5 14v7M14 17.5h7" />
    </>
  ),
  settings: (
    <>
      <path d="M4 6h10M18 6h2M4 12h4M12 12h8M4 18h12" />
      <circle cx="16" cy="6" r="2" />
      <circle cx="10" cy="12" r="2" />
      <circle cx="18" cy="18" r="2" />
    </>
  ),
  refresh: <path d="M20 11a8 8 0 1 0-2.3 5.7M20 4v7h-7" />,
  plus: <path d="M12 5v14M5 12h14" />,
  ping: <path d="M3 12h4l3-7 4 14 3-7h4" />,
  terminal: <path d="m5 8 4 4-4 4M12 17h7" />,
  chip: (
    <>
      <rect x="6" y="6" width="12" height="12" rx="2" />
      <path d="M9 2v4M15 2v4M9 18v4M15 18v4M2 9h4M2 15h4M18 9h4M18 15h4" />
    </>
  ),
  edit: <path d="M4 20h4L19 9l-4-4L4 16v4Z" />,
  external: <path d="M14 4h6v6M20 4l-9 9M18 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1h5" />,
  trash: <path d="M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13" />,
  search: (
    <>
      <circle cx="11" cy="11" r="7" />
      <path d="m20 20-4-4" />
    </>
  ),
  send: <path d="M4 12 20 4l-4 16-4-7-8-1Z" />,
  alert: (
    <>
      <circle cx="12" cy="12" r="9" />
      <path d="M12 7v6M12 16.5h.01" />
    </>
  ),
  eye: (
    <>
      <path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12Z" />
      <circle cx="12" cy="12" r="3" />
    </>
  ),
  eyeOff: <path d="M3 3l18 18M10.6 5.1A10 10 0 0 1 12 5c6.5 0 10 7 10 7a17 17 0 0 1-3.2 4.1M6.6 6.6A17 17 0 0 0 2 12s3.5 7 10 7a9.7 9.7 0 0 0 5.4-1.6M9.9 9.9a3 3 0 0 0 4.2 4.2" />,
  check: <path d="m5 12 5 5 9-10" />,
  x: <path d="M6 6l12 12M18 6 6 18" />,
};

export type IconName = keyof typeof PATHS;

export function Icon({ name, size = 16 }: { name: IconName; size?: number }) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth={size > 16 ? 1.8 : 2}
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      className="icon"
    >
      {PATHS[name]}
    </svg>
  );
}

export function StatusChip({ state }: { state: LineState }) {
  return (
    <span className={`chip chip-${state}`}>
      <span className="dot" />
      {LINE_LABEL[state]}
    </span>
  );
}

export function Spinner({ label }: { label?: string }) {
  return (
    <span className="spinner-wrap" role="status">
      <span className="spinner" aria-hidden="true" />
      {label && <span>{label}</span>}
    </span>
  );
}

export function Dialog({
  open,
  title,
  onClose,
  children,
  footer,
  wide,
}: {
  open: boolean;
  title: ReactNode;
  onClose: () => void;
  children: ReactNode;
  footer?: ReactNode;
  wide?: boolean;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  const titleId = useId();
  useEffect(() => {
    const d = ref.current;
    if (!d) return;
    if (open && !d.open) d.showModal();
    if (!open && d.open) d.close();
  }, [open]);
  return (
    <dialog
      ref={ref}
      className={`dialog${wide ? " dialog-wide" : ""}`}
      aria-labelledby={titleId}
      onCancel={(e) => {
        e.preventDefault();
        onClose();
      }}
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      {open && (
        <div className="dialog-body">
          <header className="dialog-head">
            <h2 id={titleId}>{title}</h2>
            <button type="button" className="btn btn-icon btn-quiet" aria-label="Close" onClick={onClose}>
              <Icon name="x" />
            </button>
          </header>
          <div className="dialog-content">{children}</div>
          {footer && <footer className="dialog-foot">{footer}</footer>}
        </div>
      )}
    </dialog>
  );
}

export function Switch({
  checked,
  onChange,
  label,
  help,
  disabled,
}: {
  checked: boolean;
  onChange: (v: boolean) => void;
  label: string;
  help?: ReactNode;
  disabled?: boolean;
}) {
  const id = useId();
  return (
    <div className="switch-row">
      <div className="switch-text">
        <span id={id} className="switch-label">
          {label}
        </span>
        {help && <span className="hint">{help}</span>}
      </div>
      <button
        type="button"
        role="switch"
        aria-checked={checked}
        aria-labelledby={id}
        className="switch"
        disabled={disabled}
        onClick={() => onChange(!checked)}
      >
        <span className="switch-knob" />
      </button>
    </div>
  );
}

export function Segmented<T extends string>({
  value,
  onChange,
  options,
  label,
}: {
  value: T;
  onChange: (v: T) => void;
  options: { value: T; label: ReactNode }[];
  label: string;
}) {
  return (
    <div className="seg" role="group" aria-label={label}>
      {options.map((o) => (
        <button
          key={o.value}
          type="button"
          aria-pressed={value === o.value}
          onClick={() => onChange(o.value)}
        >
          {o.label}
        </button>
      ))}
    </div>
  );
}

export function ToggleChip({
  on,
  onToggle,
  children,
  check,
}: {
  on: boolean;
  onToggle: () => void;
  children: ReactNode;
  check?: boolean;
}) {
  return (
    <button type="button" className={`toggle-chip${check ? " toggle-check" : ""}`} aria-pressed={on} onClick={onToggle}>
      {check && (
        <span className="check-box" aria-hidden="true">
          <Icon name="check" size={10} />
        </span>
      )}
      {children}
    </button>
  );
}

export function SearchBox({
  value,
  onChange,
  label,
  placeholder,
}: {
  value: string;
  onChange: (v: string) => void;
  label: string;
  placeholder: string;
}) {
  return (
    <label className="search">
      <Icon name="search" />
      <span className="sr-only">{label}</span>
      <input type="search" value={value} placeholder={placeholder} onChange={(e) => onChange(e.target.value)} />
    </label>
  );
}

export function Empty({ title, children, action }: { title: string; children?: ReactNode; action?: ReactNode }) {
  return (
    <div className="empty">
      <p className="empty-title">{title}</p>
      {children && <p className="muted">{children}</p>}
      {action}
    </div>
  );
}

export function Console({ children, label }: { children: ReactNode; label?: string }) {
  return (
    <pre className="console" aria-label={label} tabIndex={0}>
      {children}
    </pre>
  );
}

// -- charts -----------------------------------------------------------------

export interface ChartPoint {
  ts: number;
  v: number;
}

export interface ChartSeries {
  label: string;
  points: ChartPoint[];
  color?: string;
}

const CHART_COLORS = ["var(--accent)", "#e3a36f", "#6fbf8f", "#c98ad4", "#d46f6f"];

/** A round step that splits `span` into at most about `parts` parts: 1, 2, 2.5 or 5 × 10^n. */
function niceStep(span: number, integer: boolean, parts: number): number {
  const raw = span / parts;
  if (!(raw > 0)) return 1;
  const p = 10 ** Math.floor(Math.log10(raw));
  const m = raw / p;
  const steps = integer ? [1, 2, 5, 10] : [1, 2, 2.5, 5, 10];
  const step = (steps.find((c) => c >= m - 1e-9) ?? 10) * p;
  return integer ? Math.max(1, Math.round(step)) : step;
}

/** Round y-axis bounds and the tick values between them. */
function yAxis(lo: number, hi: number, fixedLo: boolean, fixedHi: boolean, integer: boolean, parts: number) {
  if (hi <= lo) hi = lo + (integer ? 4 : 1);
  const step = niceStep(hi - lo, integer, parts);
  const a = fixedLo ? lo : Math.floor(lo / step + 1e-9) * step;
  const b = fixedHi ? hi : Math.ceil(hi / step - 1e-9) * step;
  const ticks: number[] = [];
  for (let v = a; v <= b + step * 1e-6; v += step) ticks.push(Number(v.toFixed(10)));
  return { lo: a, hi: b, ticks };
}

const TIME_STEPS = [60, 300, 900, 1800, 3600, 7200, 10800, 21600, 43200, 86400, 2 * 86400, 7 * 86400, 14 * 86400];

/** Tick times on local clock boundaries (quarter hours, midnights, …), at most about seven. */
function timeTicks(x0: number, x1: number): { ts: number; label: string }[] {
  const span = x1 - x0;
  if (!(span > 0)) return [];
  const step = TIME_STEPS.find((s) => span / s <= 7) ?? 30 * 86400;
  const day = new Date(x0 * 1000);
  day.setHours(0, 0, 0, 0);
  const out: number[] = [];
  if (step < 86400) {
    const base = day.getTime() / 1000;
    for (let t = base + Math.ceil((x0 - base) / step) * step; t <= x1; t += step) out.push(t);
  } else {
    // Whole days, stepped with Date so DST changes don't drift off midnight.
    while (day.getTime() / 1000 < x0) day.setDate(day.getDate() + 1);
    for (; day.getTime() / 1000 <= x1; day.setDate(day.getDate() + step / 86400)) out.push(day.getTime() / 1000);
  }
  return out.map((ts) => {
    const d = new Date(ts * 1000);
    const midnight = d.getHours() === 0 && d.getMinutes() === 0;
    let label: string;
    if (step < 86400 && !midnight) label = d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
    else if (span <= 8 * 86400) label = `${d.toLocaleDateString([], { weekday: "short" })} ${d.getDate()}`;
    else label = d.toLocaleDateString([], { month: "short", day: "numeric" });
    return { ts, label };
  });
}

const fmtTick = (v: number) => String(Number(v.toFixed(2)));

/**
 * Small multi-series time chart (SVG, no dependency) with labelled axes.
 * x spans [xMin, xMax] when given (the selected range), else the union of the
 * series' timestamps; y is rounded out to tidy ticks and starts at 0 for data
 * that never goes negative. Hovering shows the nearest sample of each series.
 */
export function LineChart({
  series,
  height = 120,
  label,
  format = (v) => String(Math.round(v * 10) / 10),
  tickFormat = fmtTick,
  yMin,
  yMax,
  xMin,
  xMax,
  integer = false,
}: {
  series: ChartSeries[];
  height?: number;
  label: string;
  /** Formats values in the legend and hover readout. */
  format?: (v: number) => string;
  /** Formats y-axis tick labels; keep them short. */
  tickFormat?: (v: number) => string;
  yMin?: number;
  yMax?: number;
  xMin?: number;
  xMax?: number;
  /** Whole-number data (counts): ticks never fall between integers. */
  integer?: boolean;
}) {
  const [hover, setHover] = useState<number | null>(null);
  const W = 600;
  const H = height;
  const PAD = 6;
  const all = series.flatMap((s) => s.points);
  if (all.length === 0) return <p className="muted chart-empty">No history yet</p>;
  const xs = all.map((p) => p.ts);
  const x0 = xMin ?? Math.min(...xs);
  const x1 = xMax ?? Math.max(...xs);
  const vs = all.map((p) => p.v);
  const dataLo = Math.min(...vs);
  const y = yAxis(yMin ?? (dataLo >= 0 ? 0 : dataLo), yMax ?? Math.max(...vs), yMin != null, yMax != null, integer, H >= 100 ? 5 : 3);
  const lo = y.lo;
  const ySpan = y.hi - lo || 1;
  const xSpan = x1 - x0 || 1;
  const px = (ts: number) => PAD + ((ts - x0) / xSpan) * (W - PAD * 2);
  const py = (v: number) => H - PAD - ((v - lo) / ySpan) * (H - PAD * 2);
  const xTicks = timeTicks(x0, x1).filter((t) => {
    const f = (t.ts - x0) / xSpan;
    return f > 0.03 && f < 0.97;
  });
  const yLabels = y.ticks.map(tickFormat);
  const widest = yLabels.reduce((a, b) => (b.length > a.length ? b : a), "");
  const nearest = (s: ChartSeries, ts: number): ChartPoint | undefined =>
    s.points.reduce<ChartPoint | undefined>(
      (best, p) => (best === undefined || Math.abs(p.ts - ts) < Math.abs(best.ts - ts) ? p : best),
      undefined,
    );
  const hoverTs = hover == null ? null : x0 + ((hover - PAD) / (W - PAD * 2)) * xSpan;
  return (
    <div className="chart">
      <div className="chart-plot">
        <div className="chart-y" aria-hidden="true">
          <span className="chart-y-sizer">{widest}</span>
          {y.ticks.map((v, i) => (
            <span key={v} style={{ top: `${(py(v) / H) * 100}%` }}>
              {yLabels[i]}
            </span>
          ))}
        </div>
        <svg
          viewBox={`0 0 ${W} ${H}`}
          preserveAspectRatio="none"
          role="img"
          aria-label={`${label}, ${yLabels[0]} to ${yLabels[yLabels.length - 1]}, ${new Date(x0 * 1000).toLocaleString()} to ${new Date(x1 * 1000).toLocaleString()}`}
          style={{ height: H }}
          onMouseMove={(e) => {
            const r = e.currentTarget.getBoundingClientRect();
            setHover(PAD + ((e.clientX - r.left) / r.width) * (W - PAD * 2));
          }}
          onMouseLeave={() => setHover(null)}
        >
          {y.ticks.slice(1, -1).map((v) => (
            <line key={`y${v}`} x1={PAD} x2={W - PAD} y1={py(v)} y2={py(v)} className="chart-grid" vectorEffect="non-scaling-stroke" />
          ))}
          {xTicks.map((t) => (
            <line key={`x${t.ts}`} x1={px(t.ts)} x2={px(t.ts)} y1={PAD} y2={H - PAD} className="chart-grid" vectorEffect="non-scaling-stroke" />
          ))}
          {series.map((s, i) => (
            <polyline
              key={s.label}
              className="chart-line"
              points={s.points.map((p) => `${px(p.ts)},${py(p.v)}`).join(" ")}
              style={{ stroke: s.color ?? CHART_COLORS[i % CHART_COLORS.length] }}
              vectorEffect="non-scaling-stroke"
            />
          ))}
          {hoverTs != null && (
            <line x1={hover ?? 0} x2={hover ?? 0} y1={PAD} y2={H - PAD} className="chart-cursor" vectorEffect="non-scaling-stroke" />
          )}
        </svg>
        <span />
        <div className="chart-x" aria-hidden="true">
          {xTicks.map((t) => (
            <span key={t.ts} style={{ left: `${(px(t.ts) / W) * 100}%` }}>
              {t.label}
            </span>
          ))}
        </div>
      </div>
      <div className="chart-legend">
        {series.map((s, i) => {
          const p = hoverTs == null ? s.points[s.points.length - 1] : nearest(s, hoverTs);
          return (
            <span key={s.label}>
              <i style={{ background: s.color ?? CHART_COLORS[i % CHART_COLORS.length] }} />
              {s.label} <b>{p ? format(p.v) : "—"}</b>
            </span>
          );
        })}
        <span className="chart-when">
          {hoverTs != null ? new Date(hoverTs * 1000).toLocaleString() : "latest"}
        </span>
      </div>
    </div>
  );
}

// App-wide feedback: transient toasts and an awaitable confirm dialog.
export interface ConfirmOptions {
  title: string;
  body: ReactNode;
  confirmLabel: string;
  danger?: boolean;
}

export interface UiApi {
  toast: (msg: string, kind?: "ok" | "error") => void;
  confirm: (opts: ConfirmOptions) => Promise<boolean>;
}

export const UiContext = createContext<UiApi>({
  toast: () => undefined,
  confirm: async () => false,
});

export function useUi(): UiApi {
  return useContext(UiContext);
}

export function errMsg(e: unknown): string {
  return e instanceof Error ? e.message : String(e);
}
