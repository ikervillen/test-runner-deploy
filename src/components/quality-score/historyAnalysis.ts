import { weightedShifts } from "./ArchivePosition";
import {
  api,
  ApiRequestError,
  type HistoryBounds,
  type LiveResult,
  type SimulationChange,
  type SimulationProduction,
} from "@/services/api";
import { clock, hourMs, localHour, physical } from "./simulationComparison";

import { type QualityClass } from "./qualityClasses";
export { qualityClasses as status } from "./qualityClasses";

export type Granularity = "hour" | "shift" | "day";
export type Filters = {
  start: string;
  end: string;
  positions: string[];
  model: string;
  segments: string[];
  productions: string[];
};
export type Closure = {
  hour: string;
  end: string;
  row: LiveResult;
  position: string;
  segment: string | null;
};
export type HistoryReport = {
  publication: string;
  filters: Filters;
  bounds: HistoryBounds;
  rows: Closure[];
  productions: SimulationProduction[];
  changes: SimulationChange[];
};
export const parts = [
  ["MIA", "MIA"],
  ["Critico", "AQL crítico"],
  ["Grave", "AQL grave"],
  ["Mayor", "AQL mayor"],
  ["Menor", "AQL menor"],
  ["Leve", "AQL leve"],
  ["DAR", "DAR"],
  ["ZC", "ZC"],
] as const;
export const closed = (item: Closure) =>
  item.row.state === "complete" && item.row.total_penalty !== null;
export const amount = new Intl.NumberFormat("es-ES", {
  maximumFractionDigits: 2,
});
export const fmt = (value: number | null | undefined) =>
  value == null ? "—" : amount.format(value);
export const percent = (part: number, total: number) =>
  total ? `${fmt((part * 100) / total)} %` : "—";

export function summary(rows: Closure[]) {
  const official = rows.filter(closed);
  const penalty = official.reduce(
    (sum, item) => sum + item.row.total_penalty!,
    0,
  );
  const duration = official.reduce(
    (sum, { row }) =>
      sum +
      (row.cutoff
        ? Math.max(0, clock(row.cutoff) - clock(row.start)) / hourMs
        : 0),
    0,
  );
  const distribution: Record<QualityClass, number> = {
    good: 0,
    observed: 0,
    bad: 0,
    critical: 0,
  };
  for (const { row } of official) {
    const value = row.classification?.toLowerCase();
    if (
      value === "good" ||
      value === "observed" ||
      value === "bad" ||
      value === "critical"
    )
      distribution[value]++;
  }
  const problematic = distribution.bad + distribution.critical;
  const contributions = parts.map(([key, title]) => {
    const values = official.flatMap(({ row }) =>
      row.contributions[key] == null ? [] : [row.contributions[key]!],
    );
    const sum = values.reduce((total, value) => total + value, 0);
    return {
      key,
      title,
      sum,
      mean: values.length ? sum / values.length : null,
      count: values.length,
    };
  });
  return {
    official,
    expected: rows.length,
    problematic,
    duration,
    distribution,
    contributions,
    pending: rows.length - official.length,
    mean: official.length ? penalty / official.length : null,
    worst: official.length
      ? official.reduce(
          (max, item) => Math.max(max, item.row.total_penalty!),
          -Infinity,
        )
      : null,
  };
}

export function groupBy<T>(items: T[], key: (item: T) => string) {
  const result = new Map<string, T[]>();
  for (const item of items) {
    const id = key(item),
      group = result.get(id);
    if (group) group.push(item);
    else result.set(id, [item]);
  }
  return result;
}

export function bucket(
  hour: string,
  granularity: Granularity,
  bounds: HistoryBounds,
) {
  const iso = localHour(clock(hour));
  if (granularity === "hour")
    return { id: iso, label: iso.slice(11, 16), size: 1 };
  const midnight = clock(iso.slice(0, 10) + "T00:00:00");
  if (granularity === "day")
    return { id: localHour(midnight), label: iso.slice(0, 10), size: 24 };
  const shifts = bounds.shifts;
  const n = Number(iso.slice(11, 13));
  let i = shifts.length - 1;
  while (i >= 0 && shifts[i].hour > n) i--;
  const previous = i < 0;
  if (previous) i = shifts.length - 1;
  const shift = shifts[i];
  const next = shifts[(i + 1) % shifts.length];
  const size = (next.hour - shift.hour + 24) % 24 || 24;
  return {
    id: localHour(midnight + (shift.hour - (previous ? 24 : 0)) * hourMs),
    label: shift.name === "Manana" ? "Mañana" : shift.name,
    size,
  };
}

export function buckets(
  report: HistoryReport,
  granularity: Granularity,
  rows = report.rows,
) {
  const byTime = groupBy(
    rows,
    (item) => bucket(item.hour, granularity, report.bounds).id,
  );
  const result = [];
  let stamp = clock(report.filters.start);
  const end = clock(report.filters.end);
  while (stamp < end) {
    const period = bucket(localHour(stamp), granularity, report.bounds);
    result.push({ ...period, rows: byTime.get(period.id) ?? [] });
    stamp = clock(period.id) + period.size * hourMs;
  }
  return result;
}

export type HistoryHorizon = "yesterday" | "24h" | "7d" | "30d" | "all";

export function historyHorizon(bounds: HistoryBounds, choice: HistoryHorizon) {
  const hourFloor = Math.floor(clock(bounds.t0) / hourMs) * hourMs;
  const last = clock(bounds.until);
  const day = 24 * hourMs;
  const startOfDay =
    Math.min(...bounds.shifts.map((shift) => shift.hour)) * hourMs;
  const lastBoundary = Math.floor((last - startOfDay) / day) * day + startOfDay;
  let start = hourFloor;
  let end = last;

  if (choice === "24h") start = Math.max(start, last - day);
  if (choice === "7d" || choice === "30d") {
    const days = choice === "7d" ? 7 : 30;
    start = Math.max(start, lastBoundary - days * day);
    if (lastBoundary > start) end = lastBoundary;
  }
  if (choice === "yesterday") {
    const today =
      bounds.plant_today ?? localHour(last + 8 * hourMs).slice(0, 10);
    const boundary = clock(today + "T00:00:00") + startOfDay;
    start = Math.max(start, boundary - day);
    end = Math.min(last, boundary);
  }
  return end > start ? { start: localHour(start), end: localHour(end) } : null;
}

export function weightedPeriods(periods: ReturnType<typeof buckets>) {
  const values = weightedShifts(
    periods.map((period) => ({
      start: period.id,
      end: localHour(clock(period.id) + period.size * hourMs),
      name: period.label,
      partial_t0: false,
      accruing: false,
      hours: [...groupBy(period.rows.filter(closed), (item) => item.hour)].map(
        ([start, rows]) => ({
          start,
          end: rows[0].end,
          state: "closed",
          results: rows.map((item) => item.row),
        }),
      ),
    })),
    () => true,
  );
  return periods.map((period, index) => ({
    ...period,
    value: values[index].value,
  }));
}

export function roundedAxis(max: number) {
  const ideal = Math.max(1, max / 4);
  const magnitude = 10 ** Math.floor(Math.log10(ideal));
  const step =
    ([1, 2, 2.5, 5, 10].find((value) => value * magnitude >= ideal) ?? 10) *
    magnitude;
  const ticks = Array.from(
    { length: Math.max(1, Math.ceil(max / step)) + 1 },
    (_, index) => index * step,
  );
  return { max: ticks[ticks.length - 1], ticks };
}

export function operationalClass(
  stats: ReturnType<typeof summary>,
): QualityClass | null {
  const counts = stats.distribution;
  if (counts.critical) return "critical";
  if (counts.bad) return "bad";
  if (counts.observed) return "observed";
  return counts.good > 0 && counts.good === stats.official.length
    ? "good"
    : null;
}

type ShiftSummary = ReturnType<typeof summary>;
const byShift = (rows: Closure[], bounds: HistoryBounds) =>
  groupBy(rows, (item) => bucket(item.hour, "shift", bounds).id);

function classifyProductionTurns(turns: Iterable<ShiftSummary>) {
  const counts: Record<QualityClass, number> = {
    good: 0,
    observed: 0,
    bad: 0,
    critical: 0,
  };
  for (const turn of turns) {
    const value = operationalClass(turn);
    if (value) counts[value]++;
  }
  return {
    counts,
    index: 3 * counts.critical + 2 * counts.bad + counts.observed,
  };
}

// Each caller supplies the rows for one production. Shifts without a class add no points.
export function productionCriticality(rows: Closure[], bounds: HistoryBounds) {
  return classifyProductionTurns(
    Array.from(byShift(rows, bounds).values(), summary),
  );
}

export function productionTurnDistribution(report: HistoryReport) {
  const { bounds, filters } = report;
  const known = new Map(
    report.productions.map((item) => [item.production, item]),
  );
  const rows = groupBy(
    report.rows.filter((item) => item.row.production),
    (item) => item.row.production,
  );
  const first = Math.max(clock(filters.start), clock(bounds.t0));
  const last = clock(filters.end);

  // The catalogue identifies intervals with a production. Only an accredited closure
  // can give a shift a quality class, including when part of the interval is missing.
  const relevant = report.productions.filter((item) => {
    return (
      clock(item.start) < last &&
      clock(item.end) > first &&
      matches(
        {
          line: item.line,
          machine: item.machine,
          production: item.production,
          model: item.model,
        },
        filters,
        item,
      )
    );
  });
  const ids = new Set([
    ...rows.keys(),
    ...relevant.map((item) => item.production),
  ]);

  return [...ids]
    .map((id) => {
      const entries = rows.get(id) ?? [];
      const meta = known.get(id);
      const grouped = byShift(entries, bounds);
      const shifts = new Map(
        [...grouped].map(([key, closures]) => [key, summary(closures)]),
      );
      const productionStart = Math.max(
        first,
        meta ? clock(meta.started) : first,
      );
      const productionEnd = Math.min(
        last,
        meta ? clock(meta.ended ?? meta.end) : last,
      );
      const missing = new Set<string>();
      if (meta) {
        for (let cursor = productionStart; cursor < productionEnd; ) {
          const period = bucket(localHour(cursor), "shift", bounds);
          if (!shifts.has(period.id)) missing.add(period.id);
          cursor = clock(period.id) + period.size * hourMs;
        }
      }
      const partial: Record<QualityClass, number> = {
        good: 0,
        observed: 0,
        bad: 0,
        critical: 0,
      };
      let unaccredited = missing.size;
      for (const [id, stats] of shifts) {
        const classification = operationalClass(stats);
        if (!classification) {
          unaccredited++;
          continue;
        }
        const period = bucket(id, "shift", bounds);
        const start = clock(id);
        const end = start + period.size * hourMs;
        const duration =
          Math.min(end, productionEnd) - Math.max(start, productionStart);
        const completeHours = new Set(stats.official.map((item) => item.hour))
          .size;
        if (
          duration < period.size * hourMs ||
          completeHours < period.size ||
          stats.pending
        )
          partial[classification]++;
      }
      const position = meta
        ? physical(meta.line, meta.machine)
        : entries[0].position;
      return {
        id,
        position,
        model: meta?.model ?? entries[0]?.row.model,
        shifts: classifyProductionTurns(shifts.values()),
        total: shifts.size + missing.size,
        partial,
        unaccredited,
      };
    })
    .filter((item) => item.total > 0)
    .sort((a, b) => b.shifts.index - a.shifts.index);
}

export function recurrenceColor(
  counts: Record<QualityClass, number>,
): QualityClass {
  if (counts.critical >= 3) return "critical";
  if (counts.bad >= 3) return "bad";
  if (counts.observed >= 3) return "observed";
  return "good";
}

export function bubbleRadius(problematic: number, complete: number) {
  const ratio = complete ? problematic / complete : 0;
  return Math.sqrt(5 ** 2 + ratio * (20 ** 2 - 5 ** 2));
}

export function lineTurns(rows: Closure[], bounds: HistoryBounds) {
  return [
    ...groupBy(
      rows,
      (item) => item.position + "|" + bucket(item.hour, "shift", bounds).id,
    ),
  ].map(([key, rows]) => ({
    key,
    position: rows[0].position,
    shift: bucket(rows[0].hour, "shift", bounds),
    rows,
    stats: summary(rows),
  }));
}

export function priorityTurns(
  turns: ReturnType<typeof lineTurns>,
  lines: string[],
) {
  const limit = lines.length === 1 ? 5 : 3;
  const byLine = groupBy(
    turns.filter((turn) => turn.stats.problematic > 0),
    (turn) => turn.position,
  );
  return lines.flatMap((position) => {
    const candidates = byLine.get(position);
    if (!candidates?.length) return [];
    return [
      {
        position,
        turns: candidates
          .sort(
            ({ stats: a, shift: left }, { stats: b, shift: right }) =>
              b.distribution.critical - a.distribution.critical ||
              b.distribution.bad - a.distribution.bad ||
              b.distribution.observed - a.distribution.observed ||
              b.mean! - a.mean! ||
              b.worst! - a.worst! ||
              right.id.localeCompare(left.id),
          )
          .slice(0, limit),
      },
    ];
  });
}

export const shortProduction = (value: string) => {
  const id = value.split(":").pop() ?? value;
  return id.length > 14 ? id.slice(0, 7) + "…" + id.slice(-4) : id;
};

export function productionLabels(rows: Closure[]) {
  return [
    ...new Set(
      rows.flatMap(({ row }) =>
        row.production
          ? [
              `Prod. ${shortProduction(row.production)}${row.model ? " · Modelo " + row.model : ""}`,
            ]
          : [],
      ),
    ),
  ];
}

export function changesByPeriod(report: HistoryReport, scale: Granularity) {
  const {
    positions,
    productions,
    model,
    segments: selectedSegments,
  } = report.filters;
  const selected = new Set(productions);
  const segments = new Map(
    report.productions.map((item) => [item.production, item.segment]),
  );
  const first = clock(report.filters.start);
  const last = clock(report.filters.end);
  return groupBy(
    report.changes.filter((change) => {
      const at = clock(change.at);
      const relevantProduction = [
        change.before_production,
        change.after_production,
      ];
      return (
        at >= first &&
        at < last &&
        (!positions.length ||
          positions.includes(physical(change.line, change.machine))) &&
        (!selected.size ||
          relevantProduction.some((id) => id !== null && selected.has(id))) &&
        (!model ||
          [change.before_model, change.after_model].some(
            (value) => value?.toLowerCase() === model.trim().toLowerCase(),
          )) &&
        (!selectedSegments.length ||
          relevantProduction.some((id) => {
            const segment = id && segments.get(id);
            return !!segment && selectedSegments.includes(segment);
          }))
      );
    }),
    (change) => bucket(change.at, scale, report.bounds).id,
  );
}

export function matches(
  row: Pick<LiveResult, "line" | "machine" | "production" | "model">,
  filters: Filters,
  production?: SimulationProduction,
) {
  return (
    (!filters.positions.length ||
      filters.positions.includes(physical(row.line, row.machine))) &&
    (!filters.productions.length ||
      filters.productions.includes(row.production)) &&
    (!filters.model ||
      (row.model ?? production?.model ?? "").toLowerCase() ===
        filters.model.trim().toLowerCase()) &&
    (!filters.segments.length ||
      (!!production?.segment && filters.segments.includes(production.segment)))
  );
}

export async function loadHistoryCatalog(signal: AbortSignal) {
  const productions: SimulationProduction[] = [];
  let publication = "";
  let offset: number | null = 0;
  do {
    const params = new URLSearchParams({ offset: String(offset) });
    if (publication) params.set("publication", publication);
    const page = await api.getSimulationProductions(params, signal);
    signal.throwIfAborted();
    if (publication && page.publication !== publication)
      throw new Error("Gold cambió la publicación del catálogo.");
    publication = page.publication;
    productions.push(...page.rows);
    offset = page.next_offset;
  } while (offset !== null);
  return { publication, productions };
}

export async function collectHistory(
  bounds: HistoryBounds,
  filters: Filters,
  signal: AbortSignal,
  progress: (stamp: string) => void,
  existing?: { publication: string; productions: SimulationProduction[] },
  exactProduction?: string,
): Promise<HistoryReport> {
  const { publication, productions } =
    existing ?? (await loadHistoryCatalog(signal));
  const catalog = new Map(productions.map((row) => [row.production, row]));
  const rows: Closure[] = [];
  const changes = new Map<string, SimulationChange>();
  let before = filters.end;
  let hours = 24;
  for (;;) {
    signal.throwIfAborted();
    const params = new URLSearchParams({
      after: filters.start,
      before,
      hours: String(hours),
      publication,
    });
    const single =
      exactProduction ??
      (filters.productions.length === 1 ? filters.productions[0] : null);
    if (single) params.set("production", single);
    let page;
    try {
      page = await api.getHistoryAnalysis(params, signal);
    } catch (error) {
      if (
        !(error instanceof ApiRequestError) ||
        error.status !== 413 ||
        hours === 1
      )
        throw error;
      hours = Math.max(1, Math.floor(hours / 2));
      continue;
    }
    signal.throwIfAborted();
    if (
      page.publication !== publication ||
      (page.next_before && clock(page.next_before) >= clock(before))
    )
      throw new Error("Gold no pudo continuar con la misma publicación.");
    for (const hour of page.hours) {
      for (const row of hour.results) {
        const production = catalog.get(row.production);
        if (!matches(row, filters, production)) continue;
        rows.push({
          hour: hour.start,
          end: hour.end,
          row,
          position: physical(row.line, row.machine),
          segment: production?.segment ?? null,
        });
      }
    }
    for (const change of page.changes)
      changes.set(
        JSON.stringify([
          change.line,
          change.machine,
          change.at,
          change.zone,
          change.kind,
          change.before_production,
          change.after_production,
        ]),
        change,
      );
    progress(page.next_before ?? filters.start);
    if (!page.next_before) break;
    before = page.next_before;
  }
  rows.sort(
    (a, b) =>
      a.hour.localeCompare(b.hour) ||
      a.position.localeCompare(b.position) ||
      a.row.production.localeCompare(b.row.production),
  );
  return {
    publication,
    bounds,
    filters,
    rows,
    productions,
    changes: [...changes.values()],
  };
}
