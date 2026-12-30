import { useState } from "react";
import type { LiveArchive, LiveResult } from "@/services/api";
import { HourlyDetails } from "./HourlyDetails";
import {
  chartAxis,
  chartAxisWidth,
  chartBottom,
  chartCeiling,
  chartGrid,
  chartHeight,
  chartInk,
  chartLabelSize,
  chartLabelWeight,
  chartTicks,
  chartTop,
  chartTrace,
  useChartWidth,
} from "./liveChart";

const number = new Intl.NumberFormat("es-ES", { maximumFractionDigits: 4 });
const hourLabel = (stamp: string) => stamp.slice(11, 16);
const shiftLabel = (stamp: string) =>
  stamp.slice(8, 10) + "/" + stamp.slice(5, 7);
const names: Record<string, string> = {
  Manana: "Mañana",
  Tarde: "Tarde",
  Noche: "Noche",
};
const status: Record<string, string> = {
  pending: "Pendiente",
  partial: "Parcial",
  complete: "Completo",
  unavailable: "Falta el score acreditado",
};

export function archivePoints(
  archive: LiveArchive | null,
  line: string,
  machine: number,
) {
  return weightedShifts(
    archive?.shifts ?? [],
    (row) => row.line === line && row.machine === machine,
  );
}

export function weightedShifts(
  shifts: LiveArchive["shifts"],
  include: (row: LiveResult) => boolean,
) {
  return shifts.map((shift) => {
    const hours = shift.hours.map((hour) => ({
      ...hour,
      results: hour.results.filter(include),
    }));
    // Handovers are weighted by the duration of each official result. The resulting
    // indicator is descriptive and must never acquire an official classification.
    let weighted = 0;
    let duration = 0;
    for (const h of hours) {
      for (const row of h.results) {
        if (row.total_penalty === null || !row.cutoff) continue;
        const elapsed =
          Date.parse(row.cutoff + "Z") - Date.parse(row.start + "Z");
        if (elapsed > 0) {
          weighted += row.total_penalty * elapsed;
          duration += elapsed;
        }
      }
    }
    return { ...shift, hours, value: duration ? weighted / duration : null };
  });
}

export function ArchivePosition({
  archive,
  error,
  line,
  machine,
  components,
  ceiling,
  compact = false,
  livePoints,
  active = false,
}: {
  archive: LiveArchive | null;
  error: boolean;
  line: string;
  machine: number;
  components: ReadonlyArray<readonly [string, string, string]>;
  ceiling?: number;
  compact?: boolean;
  livePoints?: ReturnType<typeof weightedShifts>;
  active?: boolean;
}) {
  const [selected, setSelected] = useState<string | null>(null);
  const [result, setResult] = useState<{
    hour: string;
    row: LiveResult;
  } | null>(null);
  const points = livePoints ?? archivePoints(archive, line, machine);
  const current = points.find((point) => point.start === selected);
  const currentHour = current?.hours.find(
    (hour) => hour.start === result?.hour,
  );
  const currentResult = currentHour?.results.find(
    (row) => row.production === result?.row.production,
  );
  const { ref, width } = useChartWidth(640);
  const ymax =
    ceiling ?? chartCeiling(Math.max(0, ...points.map((p) => p.value ?? 0)));
  const left = 32;
  const right = width - 2;
  const top = chartTop;
  const bottom = chartBottom;
  const x = (i: number) =>
    points.length < 2
      ? (left + right) / 2
      : left + 7 + (i * (right - left - 14)) / (points.length - 1);
  const y = (value: number) => bottom - (value / ymax) * (bottom - top);
  const days = [...new Set(points.map((point) => point.start.slice(0, 10)))];
  const pick = (start: string) => {
    setSelected(start);
    setResult(null);
  };
  return (
    <div className="relative min-w-0">
      {!compact && (
        <h3 className="text-sm font-medium">Evolución por turnos</h3>
      )}
      {error && (
        <p
          className={`text-sm text-[#53645d] ${compact ? "absolute top-0" : ""}`}
        >
          Histórico acumulado no disponible
        </p>
      )}
      {(compact ? !error : archive) &&
        points.every((p) => p.value === null) && (
          <p
            className={`text-sm text-[#53645d] ${compact ? "absolute top-0" : ""}`}
          >
            {compact
              ? active
                ? "Sin scores de la producción activa"
                : "Sin producción activa acreditada"
              : "Sin scores archivados para esta posición"}
          </p>
        )}
      {(points.length > 0 || compact) && (
        <>
          {!compact && (
            <p className="text-xs text-[#53645d]">
              Media horaria ponderada por duración · indicador provisional
            </p>
          )}
          <svg
            ref={ref}
            className="block h-[260px] w-full"
            viewBox={`0 0 ${width} ${chartHeight}`}
            role="img"
            aria-label={
              compact
                ? "Tendencia provisional por turno de la producción activa"
                : "Tendencia provisional por turno"
            }
          >
            {chartTicks(ymax).map((tick) => (
              <g key={tick}>
                <line
                  x1={left}
                  x2={right}
                  y1={y(tick)}
                  y2={y(tick)}
                  stroke={chartGrid}
                />
                <text
                  x={left - 9}
                  y={y(tick) + 4}
                  textAnchor="end"
                  fill={chartInk}
                  fontSize={chartLabelSize}
                  fontWeight={chartLabelWeight}
                >
                  {number.format(tick)}
                </text>
              </g>
            ))}
            <path
              d={`M${left},${top}V${bottom}H${right}`}
              fill="none"
              stroke={chartAxis}
              strokeWidth={chartAxisWidth}
            />
            {days.map((day, i) => {
              const indexes = points.flatMap((point, index) =>
                point.start.startsWith(day) ? [index] : [],
              );
              const start = indexes[0];
              const end = indexes[indexes.length - 1];
              const boundary = start > 0 ? (x(start - 1) + x(start)) / 2 : null;
              return (
                <g key={day}>
                  {i > 0 && boundary !== null && (
                    <line
                      x1={boundary}
                      x2={boundary}
                      y1={top}
                      y2={bottom}
                      stroke={chartAxis}
                      opacity=".45"
                      strokeDasharray="3 6"
                    />
                  )}
                  {(i === 0 ||
                    i === days.length - 1 ||
                    (right - left) / days.length >= 39 ||
                    i % 2 === 0) && (
                    <text
                      x={Math.max(
                        left + 17,
                        Math.min(right - 18, (x(start) + x(end)) / 2),
                      )}
                      y={bottom + 39}
                      textAnchor="middle"
                      fill={chartInk}
                      fontSize={chartLabelSize}
                      fontWeight={chartLabelWeight}
                    >
                      {shiftLabel(day)}
                    </text>
                  )}
                </g>
              );
            })}
            {points.map((point, i) => {
              const previous = points[i - 1]?.value;
              return (
                <g key={point.start}>
                  {point.value !== null &&
                    previous != null &&
                    (!compact || points[i - 1].end === point.start) && (
                      <line
                        x1={x(i - 1)}
                        x2={x(i)}
                        y1={y(previous)}
                        y2={y(point.value)}
                        stroke={chartTrace}
                        strokeWidth="2.3"
                      />
                    )}
                  {point.value !== null && (
                    <circle
                      cx={x(i)}
                      cy={y(point.value)}
                      r={point.start === selected ? 5.2 : 3.7}
                      fill={chartTrace}
                      stroke="white"
                      strokeWidth="1.5"
                      className={compact ? undefined : "cursor-pointer"}
                      onClick={compact ? undefined : () => pick(point.start)}
                    >
                      <title>
                        {shiftLabel(point.start)} · {names[point.name]} ·{" "}
                        {number.format(point.value)} · Indicador provisional
                      </title>
                    </circle>
                  )}
                  {(points.length < 2 ||
                    (right - left) / points.length >= 13) && (
                    <text
                      x={x(i)}
                      y={bottom + 19}
                      textAnchor="middle"
                      fill={chartInk}
                      fontSize={chartLabelSize}
                      fontWeight={chartLabelWeight}
                    >
                      {point.name[0]}
                    </text>
                  )}
                </g>
              );
            })}
          </svg>
          {!compact && (
            <div className="flex flex-wrap gap-2 text-xs">
              {points.map((point) => (
                <button
                  type="button"
                  key={point.start}
                  className="rounded border border-[#dce4e0] px-2 py-1 hover:bg-[#eaf2ef]"
                  aria-pressed={point.start === selected}
                  onClick={() => pick(point.start)}
                >
                  {shiftLabel(point.start)} · {names[point.name]}
                  {point.partial_t0 && " · Parcial por T0"}
                </button>
              ))}
            </div>
          )}
        </>
      )}
      {!compact && current && (
        <div className="mt-3 overflow-x-auto">
          <h4 className="font-semibold">
            {shiftLabel(current.start)} · {names[current.name]}
            {current.partial_t0 ? " · Parcial por T0" : ""}
            {current.accruing && " · Aún incorporando horas"}
          </h4>
          <p className="text-xs text-[#53645d]">
            {current.hours.filter((h) => h.state !== "before_t0").length}/8
            horas elegibles ·{" "}
            {
              current.hours.filter(
                (h) =>
                  h.results.length &&
                  h.results.every((r) => r.state === "complete"),
              ).length
            }{" "}
            completas ·{" "}
            {
              current.hours.filter((h) =>
                h.results.some((r) => r.state === "partial"),
              ).length
            }{" "}
            con parciales ·{" "}
            {
              current.hours.filter((h) =>
                h.results.some((r) => r.state === "pending"),
              ).length
            }{" "}
            con pendientes ·{" "}
            {
              current.hours.filter((h) =>
                h.results.some((r) => r.state === "unavailable"),
              ).length
            }{" "}
            con cierres sin score
          </p>
          <table className="mt-2 w-full min-w-[430px] text-xs tabular-nums">
            <caption className="sr-only">
              Scores horarios oficiales del turno
            </caption>
            <thead>
              <tr>
                <th scope="col">Hora y producción</th>
                {components.map(([code, label]) => (
                  <th scope="col" key={code}>
                    {label}
                  </th>
                ))}
                <th scope="col">Total</th>
              </tr>
            </thead>
            <tbody>
              {current.hours.flatMap((h) =>
                h.results.length
                  ? h.results.map((row) => (
                      <tr
                        key={h.start + row.production}
                        className="border-t text-right"
                      >
                        <th scope="row" className="text-left font-normal">
                          {hourLabel(h.end)} · {row.model ?? row.production} ·{" "}
                          {status[row.state]}
                        </th>
                        {components.map(([code]) => (
                          <td key={code}>
                            {row.contributions[code] === undefined
                              ? "—"
                              : number.format(row.contributions[code]!)}
                          </td>
                        ))}
                        <td>
                          {row.result_id ? (
                            <button
                              type="button"
                              className="underline"
                              aria-pressed={currentResult === row}
                              onClick={() => setResult({ hour: h.start, row })}
                            >
                              {row.total_penalty === null
                                ? row.partial_subtotal != null
                                  ? "Parcial · " +
                                    number.format(row.partial_subtotal)
                                  : "Ver parcial"
                                : number.format(row.total_penalty)}
                            </button>
                          ) : (
                            "—"
                          )}
                        </td>
                      </tr>
                    ))
                  : [
                      <tr key={h.start} className="border-t">
                        <th scope="row" className="text-left font-normal">
                          {hourLabel(h.end)}
                        </th>
                        <td colSpan={9}>
                          {h.state === "before_t0"
                            ? "Anterior a T0"
                            : "Sin producción"}
                        </td>
                      </tr>,
                    ],
              )}
            </tbody>
          </table>
        </div>
      )}
      {!compact && result && archive && (
        <div className="mt-2 text-sm">
          <p>
            {result.row.production} · {line} / máquina {machine}
          </p>
          <button type="button" onClick={() => setResult(null)}>
            Cerrar detalle
          </button>
          <HourlyDetails
            key={result.hour + result.row.production}
            row={currentResult ?? result.row}
            publication={archive.publication}
            kind="archive"
            unavailable={
              !current
                ? "El turno seleccionado ya no está en esta página del Histórico."
                : currentResult?.result_id
                  ? undefined
                  : "Este resultado archivado ha sido retirado o está pendiente de acreditación en Gold."
            }
          />
        </div>
      )}
    </div>
  );
}
