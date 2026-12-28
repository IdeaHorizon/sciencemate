import type { MapEdge, ResearchMapModel } from "./research-map";

/** The arc bands scale horizontally only. Labels and hit targets live in a
 * separate HTML grid so long translations cannot collide with return arcs. */
export const WIDTH = 440;

export function stationX(index: number, total: number) {
  return ((index + 0.5) * WIDTH) / total;
}

export function mapBands({stations, edges}: ResearchMapModel, focus?: string) {
  const positions = new Map(stations.map((station, i) => [station.nodeType, i]));
  const forward: Arc[] = [];
  const backward: Arc[] = [];
  for (const edge of edges) {
    if (focus && edge.from !== focus && edge.to !== focus) continue;
    const from = positions.get(edge.from);
    const to = positions.get(edge.to);
    if (from === undefined || to === undefined || from === to) continue;
    (from < to ? forward : backward).push({
      edge,
      x1: stationX(from, stations.length),
      x2: stationX(to, stations.length),
      rise: 10 + (Math.abs(to - from) - 1) * 7,
    });
  }
  return {forward, backward};
}

export type Arc = {edge: MapEdge; x1: number; x2: number; rise: number};

export function bandHeight(arcs: readonly Arc[]) {
  return arcs.length ? Math.max(...arcs.map(arc => arc.rise)) + 4 : 0;
}
