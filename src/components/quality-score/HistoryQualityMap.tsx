import { useMemo, useState } from "react";
import {
  buckets,
  changesByPeriod,
  closed,
  fmt,
  groupBy,
  operationalClass,
  productionLabels,
  summary,
  type Closure,
  type HistoryReport,
} from "./historyAnalysis";
import { qualityClass, qualityClasses } from "./qualityClasses";
import {
  clock,
  hourMs,
  localHour,
  physical,
  positions,
  spanish,
} from "./simulationComparison";
import type { OpenClosure } from "./HistoryAnalysisViews";

const controls =
  "rounded border border-[#afc3b9] px-3 py-1 text-sm disabled:opacity-40";
const coverageGray = "#d5dadd";
const idleGray = "#f0f2f2";

function hourStatus(rows: Closure[], inRange: boolean, manufacturing: boolean) {
  if (!inRange) return "Fuera del intervalo consultado";
  if (rows.some(closed)) return "Con cierre acreditado";
  const states = [
    rows.some(({ row }) => row.state === "withdrawn") && "Cierre retirado",
    rows.some(({ row }) => row.state === "partial") && "Cierre parcial",
    rows.some(({ row }) => row.state === "pending") && "Cierre pendiente",
  ].filter(Boolean);
  return (
    states.join(" · ") ||
    (manufacturing ? "Falta de cobertura" : "Sin fabricación acreditada")
  );
}

export function HistoryQualityMap({
  report,
  open,
  initialLine,
}: {
  report: HistoryReport;
  open: OpenClosure;
  initialLine?: string;
}) {
  const [page, setPage] = useState<number | null>(null);
  const [selected, setSelected] = useState<{
    line: string;
    shift: string;
  } | null>(null);
  const periods = useMemo(
    () =>
      buckets(report, "shift").map((period) => ({
        ...period,
        lines: groupBy(period.rows, (row) => row.position),
      })),
    [report],
  );
  const changes = useMemo(() => changesByPeriod(report, "shift"), [report]);
  const manufacturing = useMemo(() => {
    const { productions, model, segment } = report.filters;
    const ids = new Set(productions);
    const matches = (actual: string | null, wanted: string) =>
      !wanted || actual?.toLowerCase() === wanted.trim().toLowerCase();
    return groupBy(
      report.productions.filter(
        (item) =>
          (!ids.size || ids.has(item.production)) &&
          matches(item.model, model) &&
          matches(item.segment, segment),
      ),
      (item) => physical(item.line, item.machine),
    );
  }, [report]);

  const first = clock(report.filters.start);
  const last = clock(report.filters.end);
  const t0 = clock(report.bounds.t0);
  const lines = positions
    .map(([, , position]) => position)
    .filter(
      (line) =>
        (!initialLine || line === initialLine) &&
        (!report.filters.position || line === report.filters.position),
    );
  const size = 9;
  const index = Math.min(
    page ?? Infinity,
    Math.max(0, Math.ceil(periods.length / size) - 1),
  );
  const shown = periods.slice(index * size, (index + 1) * size);

  function inspect(period: (typeof periods)[number], line: string) {
    const start = clock(period.id);
    const rows = period.lines.get(line) ?? [];
    const byHour = groupBy(rows, (item) => item.hour);
    const shifts = (changes.get(period.id) ?? []).filter(
      (change) => physical(change.line, change.machine) === line,
    );
    const slots = Array.from({ length: period.size }, (_, offset) => {
      const hour = start + offset * hourMs;
      const end = hour + hourMs;
      const key = localHour(hour);
      const entries = byHour.get(key) ?? [];
      const inRange = hour >= first && end <= last && end > t0;
      const active =
        entries.length > 0 ||
        (manufacturing.get(line) ?? []).some(
          (item) =>
            clock(item.started) < end &&
            (!item.ended || clock(item.ended) > hour),
        );
      const handovers = shifts.filter(
        (change) => clock(change.at) >= hour && clock(change.at) < end,
      );
      return {
        key,
        entries,
        inRange,
        active,
        handovers,
        description: hourStatus(entries, inRange, active),
      };
    });
    const partial =
      slots.some(
        (slot) =>
          !slot.inRange ||
          (slot.active &&
            (!slot.entries.length || slot.entries.some((row) => !closed(row)))),
      ) ||
      (start < t0 && t0 < start + period.size * hourMs);
    return { rows, slots, shifts, partial };
  }
  const picked =
    selected && shown.find((period) => period.id === selected.shift);
  const details = picked && selected ? inspect(picked, selected.line) : null;

  return (
    <section className="space-y-3 rounded border border-[#d6e1d9] bg-white p-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 className="font-semibold">Mapa de calidad por línea y turno</h3>
        <div className="flex gap-2">
          <button
            type="button"
            className={controls}
            disabled={index === 0}
            onClick={() => {
              setSelected(null);
              setPage(index - 1);
            }}
          >
            Anterior
          </button>
          <button
            type="button"
            className={controls}
            disabled={(index + 1) * size >= periods.length}
            onClick={() => {
              setSelected(null);
              setPage(index + 1);
            }}
          >
            Siguiente
          </button>
        </div>
      </div>
      <p className="text-sm">
        Clasificación operativa según el cierre acreditado más grave de cada
        turno.
      </p>
      <div className="overflow-auto">
        <table className="w-full text-center text-xs">
          <thead>
            <tr>
              <th>Línea</th>
              {shown.map((period) => (
                <th key={period.id}>
                  {spanish(period.id).slice(0, 5)}
                  <br />
                  {period.label}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {lines.map((line) => (
              <tr key={line}>
                <th scope="row">{line}</th>
                {shown.map((period) => {
                  const { rows, slots, shifts, partial } = inspect(
                    period,
                    line,
                  );
                  const stats = summary(rows);
                  const classification = qualityClass(operationalClass(stats));
                  const active = slots.some(
                    (slot) => slot.inRange && slot.active,
                  );
                  const state =
                    classification?.name ??
                    (stats.official.length
                      ? "Sin clasificación acreditada"
                      : active
                        ? "Falta de cobertura"
                        : "Sin fabricación acreditada");
                  const label = [
                    line,
                    period.label,
                    spanish(period.id),
                    state,
                    partial && "Turno parcial",
                    shifts.length && "Relevo acreditado",
                  ]
                    .filter(Boolean)
                    .join(" · ");
                  return (
                    <td key={period.id} className="p-0.5">
                      <button
                        type="button"
                        title={label}
                        aria-label={label}
                        aria-pressed={
                          selected?.line === line &&
                          selected.shift === period.id
                        }
                        className="min-h-8 w-full min-w-9 rounded border border-[#31413b]/20 px-1 font-bold aria-pressed:outline aria-pressed:outline-2"
                        style={{
                          backgroundColor:
                            classification?.color ??
                            (active ? coverageGray : idleGray),
                          color: classification ? "white" : "#182c25",
                        }}
                        onClick={() => setSelected({ line, shift: period.id })}
                      >
                        {partial && <span aria-hidden="true">◐</span>}
                        {shifts.length > 0 && (
                          <span aria-hidden="true"> ↻</span>
                        )}
                      </button>
                    </td>
                  );
                })}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <div className="flex flex-wrap gap-3 text-xs">
        {qualityClasses.map(([key, name, color]) => (
          <span key={key} style={{ color }}>
            ● {name}
          </span>
        ))}
        <span>● Falta de cobertura</span>
        <span>○ Sin fabricación acreditada</span>
        <span>◐ Parcial</span>
        <span>↻ Relevo</span>
      </div>
      {picked && selected && details && (
        <section
          className="space-y-2 border-t pt-3"
          aria-label="Mapa horario del turno"
        >
          <h4 className="font-semibold">
            {selected.line} · {picked.label} · {spanish(picked.id)}
          </h4>
          <p className="text-xs">
            Clasificación oficial de cada cierre horario.
          </p>
          <ol className="grid grid-cols-2 gap-2 sm:grid-cols-4 lg:grid-cols-8">
            {details.slots.map((slot) => (
              <li key={slot.key} className="min-w-0 space-y-1">
                <p className="text-xs font-semibold">
                  {slot.key.slice(11, 16)}
                  {slot.handovers.length > 0 && (
                    <span
                      className="rounded bg-amber-100 px-1 text-amber-950"
                      title={slot.handovers
                        .map(
                          (change) =>
                            `${change.at.slice(11, 16)} · ${change.zone}`,
                        )
                        .join(", ")}
                    >
                      {" "}
                      ↻ Relevo
                    </span>
                  )}
                </p>
                {!slot.entries.length && (
                  <span
                    className="block rounded p-1 text-xs"
                    style={{
                      backgroundColor:
                        slot.active && slot.inRange ? coverageGray : idleGray,
                    }}
                  >
                    {slot.description}
                  </span>
                )}
                {slot.entries.map((closure) => {
                  const { row } = closure;
                  const official = closed(closure);
                  const classification = official
                    ? qualityClass(row.classification)
                    : undefined;
                  const state =
                    classification?.name ??
                    (official
                      ? "Sin clasificación"
                      : hourStatus([closure], slot.inRange, slot.active));
                  const label = [
                    state,
                    official && `${fmt(row.total_penalty)} puntos`,
                    ...productionLabels([closure]),
                  ]
                    .filter(Boolean)
                    .join(" · ");
                  return (
                    <button
                      type="button"
                      key={row.result_id ?? row.production}
                      title={label}
                      aria-label={`${slot.key.slice(11, 16)} · ${label}`}
                      className="block w-full rounded px-1 py-1 text-left text-xs font-medium enabled:hover:underline disabled:cursor-default"
                      style={{
                        backgroundColor: classification?.color ?? coverageGray,
                        color: classification ? "white" : "#182c25",
                      }}
                      disabled={!row.result_id || row.state === "withdrawn"}
                      onClick={() => open(closure)}
                    >
                      {state}
                      {official && ` · ${fmt(row.total_penalty)}`}
                      {slot.entries.length > 1 && (
                        <span className="block truncate">
                          {productionLabels([closure])[0]}
                        </span>
                      )}
                    </button>
                  );
                })}
              </li>
            ))}
          </ol>
        </section>
      )}
    </section>
  );
}
