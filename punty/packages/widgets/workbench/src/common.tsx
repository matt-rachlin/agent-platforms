import { useSyncExternalStore, type ReactNode } from "react";
import type { ProjectionKey, ProjectionRecord, SelectionSnapshot } from "@punty/app-contracts";
import type { WidgetContext } from "@punty/widget-runtime";

export function useProjection<T>(context: WidgetContext, key: ProjectionKey): ProjectionRecord<T> | undefined {
  return useSyncExternalStore(
    (listener) => context.projections.subscribe([key], listener),
    () => context.projections.read<T>(key),
    () => context.projections.read<T>(key),
  );
}

export function useSelection(context: WidgetContext): SelectionSnapshot {
  return useSyncExternalStore(
    (listener) => context.selection.subscribe(listener),
    () => context.selection.current(),
    () => context.selection.current(),
  );
}

export function usePaletteState(context: WidgetContext): { readonly open: boolean; readonly input: string } {
  return useSyncExternalStore(
    (listener) => context.palette.subscribe(listener),
    () => context.palette.current(),
    () => context.palette.current(),
  );
}

export function Panel(props: {
  readonly title: string;
  readonly accent?: string;
  readonly detail?: ReactNode;
  readonly action?: ReactNode;
  readonly className?: string;
  readonly children: ReactNode;
  readonly ariaLabel?: string;
}): ReactNode {
  return (
    <section className={`wb-panel ${props.className ?? ""}`} aria-label={props.ariaLabel ?? props.title}>
      <header className="wb-panel-title">
        <span className="wb-panel-heading"><i aria-hidden="true" /><span title={props.title}>{props.title}</span></span>
        {props.detail === undefined ? null : <span className="wb-panel-detail">{props.detail}</span>}
        {props.action === undefined ? null : <span className="wb-panel-action">{props.action}</span>}
      </header>
      {props.children}
    </section>
  );
}

export function ProjectionNotice(props: { readonly record: ProjectionRecord<unknown> | undefined; readonly label: string }): ReactNode {
  const record = props.record;
  if (record?.health === "ready") return <div className="wb-projection-notice is-ready" aria-hidden="true" />;
  const health = record?.health ?? "loading";
  return (
    <div className={`wb-projection-notice is-${health}`} role={health === "unavailable" ? "alert" : "status"}>
      <b>{props.label} · {health}</b>
      <span>{record?.problem?.message ?? (health === "loading" ? "Loading authoritative state…" : "No authoritative projection is available.")}</span>
    </div>
  );
}

export function formatBytes(value: number | undefined): string {
  if (value === undefined) return "—";
  if (value < 1024) return `${value} B`;
  if (value < 1024 ** 2) return `${Math.round(value / 1024)} KB`;
  return `${Math.round(value / 1024 ** 2)} MB`;
}

export function shortId(value: string): string {
  return value.length > 14 ? `${value.slice(0, 7)}…${value.slice(-4)}` : value;
}

/**
 * A short badge that stays distinct for generated agent ids that share a long
 * prefix (`literal-agent-1-bd0t4t` / `literal-agent-2-bd0t4t` both produced "L").
 * Prefers the ordinal segment when one exists, otherwise the next word.
 */
export function agentInitials(name: string): string {
  const tokens = name.split(/[^A-Za-z0-9]+/).filter((token) => token.length > 0);
  const first = tokens[0];
  if (first === undefined) return "··";
  const ordinal = tokens.slice(1).find((token) => /^\d{1,2}$/.test(token));
  const second = ordinal ?? tokens[1]?.slice(0, 1) ?? first.slice(1, 2);
  return `${first.slice(0, 1)}${second ?? ""}`.toUpperCase();
}

export function titleCase(value: string): string {
  return value.replaceAll("_", " ").replaceAll("-", " ").replace(/\b\w/g, (character) => character.toUpperCase());
}
