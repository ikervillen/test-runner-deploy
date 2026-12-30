import { useEffect, useState } from "react";
import { api, ApiRequestError } from "@/services/api";
import type {
  ArchivedShift,
  LiveArchive,
  LiveResult,
  LiveScores,
} from "@/services/api";
import { weightedShifts } from "./ArchivePosition";

type ActiveProduction = NonNullable<LiveScores["active_productions"]>[number];
type Hour = LiveScores["hours"][number];
type Change = NonNullable<LiveScores["production_changes"]>[number];

export function activeProduction(
  view: LiveScores | null,
  line: string,
  machine: number,
) {
  const active = view?.active_productions?.find(
    (item) => item.line === line && item.machine === machine,
  );
  return !view?.stale &&
    active?.state === "active" &&
    active.production &&
    active.start
    ? active
    : undefined;
}

export function inHour(hour: Hour, row: LiveResult) {
  return (
    hour.state !== "open" ||
    (!!row.cutoff &&
      row.start >= hour.start &&
      row.cutoff > row.start &&
      row.cutoff <= hour.end)
  );
}

export function productionPoints(
  archive: LiveArchive | null,
  hours: Hour[],
  active?: ActiveProduction,
) {
  if (!active?.production || !active.start) return [];
  const from = active.start;
  const shifts = new Map(
    (archive?.shifts ?? [])
      .filter((shift) => shift.end > from)
      .map((shift) => [shift.start, { ...shift, hours: [...shift.hours] }]),
  );
  for (const hour of hours) {
    if (hour.state === "before_t0" || hour.end <= from) continue;
    const shift = plantShift(hour.start);
    const entry = shifts.get(shift.start) ?? shift;
    // The latest Live hour replaces the archived hour even after a withdrawal.
    entry.hours = [
      ...entry.hours.filter((old) => old.start !== hour.start),
      { ...hour, results: hour.results.filter((row) => inHour(hour, row)) },
    ];
    shifts.set(shift.start, entry);
  }
  return weightedShifts(
    [...shifts.values()].sort((a, b) => a.start.localeCompare(b.start)),
    (row) =>
      row.line === active.line &&
      row.machine === active.machine &&
      row.production === active.production &&
      row.start >= from &&
      (!active.model || active.model === row.model),
  );
}

function plantShift(stamp: string): ArchivedShift {
  // Gold emits plant-local clocks. UTC arithmetic here only groups those labels.
  const day = new Date(stamp.slice(0, 19) + "Z");
  const hour = day.getUTCHours();
  const start = hour >= 22 || hour < 6 ? 22 : hour >= 14 ? 14 : 6;
  if (hour < 6) day.setUTCDate(day.getUTCDate() - 1);
  day.setUTCHours(start, 0, 0, 0);
  const local = (ms: number) => new Date(ms).toISOString().slice(0, 19);
  return {
    start: local(day.getTime()),
    end: local(day.getTime() + 8 * 60 * 60 * 1000),
    name: start === 22 ? "Noche" : start === 14 ? "Tarde" : "Manana",
    partial_t0: false,
    accruing: true,
    hours: [],
  };
}

export function changeLabel(change: Change) {
  return `(cambio ${change.kind === "model" ? "modelo" : "producción"} ${change.at.slice(11, 16)})`;
}

export function hourMarker(hour: Hour, rows: LiveResult[], changes: Change[]) {
  const handovers = changes
    .filter((change) => change.at >= hour.start && change.at < hour.end)
    .map((change) => `${change.zone} ${changeLabel(change)}`);
  const missing =
    hour.state === "closed" && !rows.some((row) => row.total_penalty !== null);
  const reason = missing
    ? rows.some((row) => row.state === "partial")
      ? "Score parcial"
      : rows.length
        ? "Score pendiente"
        : "Sin datos publicados"
    : undefined;
  return {
    handover: handovers.length > 0,
    missing,
    reason,
    title: [...handovers, ...(reason ? [reason] : [])].join(" · ") || undefined,
  };
}

export function adjacentScore(
  previousHour: Hour,
  hour: Hour,
  previous: LiveResult,
  current: LiveResult,
) {
  return (
    previous.total_penalty !== null &&
    current.total_penalty !== null &&
    previousHour.end === hour.start &&
    previous.cutoff === current.start &&
    previous.production === current.production &&
    previous.model === current.model
  );
}

export function useProductionArchive(
  archive: LiveArchive | null,
  start: string | null,
  onDenied: () => void,
) {
  const publication = archive?.publication;
  const before = archive?.next_before;
  const floor = archive?.t0;
  const from = start && floor && start < floor ? floor : start;
  const key =
    publication && before && from && from < before
      ? `${publication}/${before}/${from}`
      : null;
  const [earlier, setEarlier] = useState<{
    key: string;
    shifts: ArchivedShift[];
  }>();
  useEffect(() => {
    if (!key || !from || !publication || !before) return;
    const controller = new AbortController();
    async function read(cursor: string) {
      const shifts: ArchivedShift[] = [];
      while (!controller.signal.aborted && cursor > from!) {
        try {
          const page = await api.getLiveArchive(
            cursor,
            controller.signal,
            21,
            publication,
          );
          if (controller.signal.aborted || page.publication !== publication)
            return;
          shifts.push(...page.shifts);
          setEarlier({ key: key!, shifts: [...shifts] });
          if (!page.next_before || page.next_before >= cursor) return;
          cursor = page.next_before;
        } catch (error) {
          if (
            !controller.signal.aborted &&
            error instanceof ApiRequestError &&
            (error.status === 401 || error.status === 403)
          )
            onDenied();
          return;
        }
      }
    }
    void read(before);
    return () => controller.abort();
  }, [key, from, before, publication, onDenied]);
  return archive && key && earlier?.key === key
    ? { ...archive, shifts: [...earlier.shifts, ...archive.shifts] }
    : archive;
}
