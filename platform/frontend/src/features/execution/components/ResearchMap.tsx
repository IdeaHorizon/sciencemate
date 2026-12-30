"use client";

import { useId, useState } from "react";
import {
  AlertTriangle, ArrowRight, ChartNoAxesCombined, ChevronDown, FlaskConical,
  Network, PenLine, Sigma, Telescope, type LucideIcon,
} from "lucide-react";
import { useLanguage, useT } from "@/shared/i18n";
import { nodeDisplayName } from "../lib/display-names";
import { bandHeight, mapBands, WIDTH, type Arc } from "../lib/research-map-layout";
import type { MapTarget, ResearchMapModel } from "../lib/research-map";

const icons: Record<string, LucideIcon> = {
  analysis: ChartNoAxesCombined, observation: Telescope,
  experiment: FlaskConical, derivation: Sigma, writing: PenLine,
};

function Arcs({ arcs, reverse = false }: { arcs: Arc[]; reverse?: boolean }) {
  const lang = useLanguage();
  const marker = useId().replaceAll(":", "");
  const height = bandHeight(arcs);
  if (!height) return null;
  return (
    <svg
      className="research-map-arcs"
      viewBox={`0 0 ${WIDTH} ${height}`}
      preserveAspectRatio="none"
      height={height}
      role="img"
      aria-label={arcs.map(({edge}) =>
        `${nodeDisplayName(edge.from, lang)} → ${nodeDisplayName(edge.to, lang)} ×${edge.count}`).join(", ")}
    >
      <defs>
        {["normal", "active"].map(tone => (
          <marker key={tone} id={`${marker}-${tone}`} viewBox="0 0 8 8" refX="7" refY="4"
            markerWidth="6" markerHeight="6" orient="auto">
            <path d="M0 0 L8 4 L0 8 L2 4 Z" fill={tone === "active" ? "var(--color-success)" : "var(--color-fg-subtle)"} />
          </marker>
        ))}
      </defs>
      {arcs.map(({edge, x1, x2, rise}) => {
        const y = reverse ? 1 : height - 1;
        // Fixed horizontal handles let long arcs separate from short arcs
        // leaving the same node. A symmetric cubic peaks at 3/4 of its lift.
        const top = y + (reverse ? 1 : -1) * rise * 4 / 3;
        const handle = reverse ? -30 : 30;
        return (
          <path key={edge.from + edge.to}
            d={`M${x1},${y} C${x1 + handle},${top} ${x2 - handle},${top} ${x2},${y}`}
            stroke={edge.active ? "var(--color-success)" : "var(--color-fg-subtle)"}
            strokeWidth={edge.active ? 1.7 : 1.2} fill="none"
            markerEnd={`url(#${marker}-${edge.active ? "active" : "normal"})`}
            className={edge.active ? "research-map-flow" : undefined}
          >
            <title>{nodeDisplayName(edge.from, lang)} → {nodeDisplayName(edge.to, lang)} ×{edge.count}</title>
          </path>
        );
      })}
    </svg>
  );
}

export function ResearchMap({ model, selected, onSelect }: {
  model: ResearchMapModel;
  selected: MapTarget | null;
  onSelect: (target: MapTarget | null) => void;
}) {
  const t = useT();
  const lang = useLanguage();
  const [open, setOpen] = useState(false);
  const [showAll, setShowAll] = useState(false);
  const { stations, rows } = model;
  if (!rows.length) return null;
  const focused = selected?.callerType === undefined ? selected?.nodeType : undefined;
  // Limit crossing arcs in long sessions. Every node stays selectable and
  // the direct call list always covers the complete session.
  const dense = model.edges.length > 4;
  const center = focused ?? (dense && !showAll ? model.latestStation : undefined);
  const { forward, backward } = mapBands(model, center);
  const total = rows.reduce((n, row) => n + row.children.reduce((sum, child) => sum + child.count, 0), 0);
  const running = t({ zh: "进行中", en: "Running" });
  const issue = t({ zh: "有问题", en: "Issue" });
  const unknown = t({ zh: "来源未知", en: "Unknown caller" });
  const calls = total === 1
    ? t({ zh: "1 次调用", en: "1 call" })
    : t({ zh: "{n} 次调用", en: "{n} calls" }, { n: total });
  return (
    <section className="research-map">
      <button type="button" className="research-map-head" aria-expanded={open} onClick={() => setOpen(!open)}>
        <Network size={14} aria-hidden />
        <strong>{t({ zh: "节点流程", en: "Node flow" })}</strong>
        <span>{calls}</span>
        <ChevronDown size={14} aria-hidden />
      </button>
      {open && (
        <>
          {stations.length > 0 && (
            <div className="research-map-route">
              {stations.length > 1 && (
                <div className="research-map-caption">
                  <span className="research-map-label">
                    {center
                      ? t({zh: "主线顺序 · {node}相关", en: "Start order · {node}"}, {node: nodeDisplayName(center, lang)})
                      : t({ zh: "主线启动顺序", en: "Main steps in start order" })}
                  </span>
                  {dense && !focused && (
                    <button type="button" onClick={() => setShowAll(!showAll)}>
                      {showAll ? t({zh: "聚焦最近节点", en: "Focus latest"}) : t({zh: "全部连线", en: "All links"})}
                    </button>
                  )}
                </div>
              )}
              <div className="research-map-track">
                <Arcs arcs={forward} />
                <div className="research-map-stations">
                  {stations.map(({ nodeType, visits, running: live }) => {
                    const Icon = icons[nodeType] ?? Network;
                    const name = nodeDisplayName(nodeType, lang);
                    const active = focused === nodeType;
                    const label = [name, `×${visits}`, live && running].filter(Boolean).join(" · ");
                    return (
                      <button key={nodeType} type="button" className={live ? "is-running" : ""}
                        aria-pressed={active} aria-label={label} title={label}
                        onClick={() => onSelect(active ? null : {nodeType})}>
                        <i><Icon size={15} aria-hidden /></i>
                        <span><span>{name}</span>{visits > 1 && <small>×{visits}</small>}</span>
                      </button>
                    );
                  })}
                </div>
                <Arcs arcs={backward} reverse />
              </div>
            </div>
          )}
          <div className="research-map-calls">
            <span className="research-map-label">{t({ zh: "调用关系", en: "Calls by parent" })}</span>
            {rows.map(({callerType, children}) => {
              const caller = callerType === null ? unknown : nodeDisplayName(callerType, lang);
              return (
                <div className="research-map-row" key={callerType ?? ""}>
                  <span className="research-map-caller">{caller}</span>
                  <ArrowRight size={14} aria-hidden />
                  <div className="research-map-children">
                    {children.map(({nodeType, count, running: live, hasIssue}) => {
                      const name = nodeDisplayName(nodeType, lang);
                      const active = selected?.callerType === callerType && selected.nodeType === nodeType && !selected.callerStepId;
                      const label = [`${caller} → ${name} ×${count}`, live && running, hasIssue && issue].filter(Boolean).join(" · ");
                      return (
                        <button key={nodeType} type="button" className={live ? "is-running" : ""}
                          title={label} aria-label={label} aria-pressed={active}
                          onClick={() => onSelect(active ? null : {callerType, nodeType})}>
                          {live && <i aria-hidden />}
                          <span>{name}</span>
                          {count > 1 && <small>×{count}</small>}
                          {hasIssue && <AlertTriangle size={12} aria-hidden />}
                        </button>
                      );
                    })}
                  </div>
                </div>
              );
            })}
          </div>
        </>
      )}
    </section>
  );
}
