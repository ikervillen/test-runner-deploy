import { qualityClass } from "./qualityClasses";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api, ApiRequestError } from "@/services/api";
import type { LiveArchive, LiveResult, LiveScores } from "@/services/api";
import { ArchivePosition } from "./ArchivePosition";
import { HourlyDetails } from "./HourlyDetails";
import { forgetViews, loadView, saveView } from "./lastValid";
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

import { subscribeLive } from "./liveEvents";
import { LiveDetails } from "./liveDetails";

import {
  activeProduction,
  adjacentScore,
  changeLabel,
  hourMarker,
  inHour,
  productionPoints,
  useProductionArchive,
} from "./liveProductionTrend";

const labels: Record<string, string> = {
  partial: "Parcial",
  pending: "Pendiente",
  before_t0: "Anterior a T0",
  open: "En curso",
};

const reasons: Record<string, string> = {
  AR_CAVITY_UNRESOLVED: "Cavidad AR sin identificar",
  AR_MOULD_IDENTITY_PENDING: "Identidad del molde AR pendiente",
  AR_MOULD_ATTRIBUTION_PENDING: "Atribución del molde AR en conflicto",
  AR_SOURCE_COVERAGE_PENDING: "Cobertura Silver de avisos AR pendiente",
  CAPACITY_COVERAGE_GAP: "Intervalo sin capacidad acreditada",
  HOURLY_HANDOVER_AMBIGUOUS: "Relevo sin un cierre horario inequívoco",
  LISTA_RECH_BASE_MISSING: "Base de inspecciones MIA pendiente",
  MIA_REFERENCE_PENDING: "Referencia estadística MIA pendiente",
  MIA_SOURCE_COVERAGE_PENDING: "Cobertura Silver de MIA pendiente",
  MIA_TRANSITION_SAMPLE_UNRESOLVED:
    "Muestra de inspección cruza el corte del relevo",
  SOURCE_COVERAGE_PENDING: "Cobertura Silver pendiente",
  ZC_SOURCE_COVERAGE_PENDING: "Cobertura Silver de ZC pendiente",
  ZC_THEORETICAL_BASE_MISSING: "Base teórica ZC pendiente",
  ZC_TRANSITION_SAMPLE_UNRESOLVED: "Muestra ZC cruza el corte del relevo",
};

function closureDescription(row: LiveResult) {
  const codes = row.reason?.split(";").filter(Boolean) ?? [];
  return [
    row.model,
    row.production,
    row.cutoff && `${stamp(row.start)}–${stamp(row.cutoff)}`,
    ...codes.map((code) => {
      const label = reasons[code.split(":")[0]];
      return label ? `${label} (${code})` : code;
    }),
  ]
    .filter(Boolean)
    .join(" · ");
}

// Mesa de control: columns and order of the approved hourly table.
const components = [
  ["MIA", "MIA", "mia_score_details"],
  ["Critico", "Crít.", "aql_score_details"],
  ["Grave", "Grav.", "aql_score_details"],
  ["Mayor", "May.", "aql_score_details"],
  ["Menor", "Men.", "aql_score_details"],
  ["Leve", "Lev.", "aql_score_details"],
  ["DAR", "DAR", "dar_score_details"],
  ["ZC", "ZC", "zc_score_details"],
] as const;

const number = new Intl.NumberFormat("es-ES", { maximumFractionDigits: 4 });
const stamp = (value: string) => value.slice(11, 16);
const positions = [
  ["AV21", 4, "AV21"],
  ["AV22", 5, "AV22"],
  ["AV23", 6, "AV23"],
  ["AV31", 7, "AV31A"],
  ["AV31", 8, "AV31B"],
  ["AV32", 9, "AV32A"],
  ["AV32", 10, "AV32B"],
] as const;

const classification = (row: LiveResult) => {
  const appearance = qualityClass(row.classification);
  return appearance
    ? [appearance.name, appearance.color]
    : ["Sin clasificación", "#55645f"];
};

const plotted = (row: LiveResult) => row.total_penalty ?? row.partial_subtotal;

function HourlyTrend({
  hours,
  rows,
  markers,
  ceiling,
  selected,
  onSelect,
}: {
  hours: LiveScores["hours"];
  rows: LiveResult[][];
  markers: ReturnType<typeof hourMarker>[];
  ceiling: number;
  selected?: string | null;
  onSelect: (row: LiveResult) => void;
}) {
  const { ref, width } = useChartWidth(280);
  const left = 32;
  const right = width - 10;
  const top = chartTop;
  const bottom = chartBottom;
  const step = (right - left) / Math.max(hours.length, 1);
  const points = rows.map((entries) =>
    entries.filter((row) => plotted(row) != null),
  );
  const latest = points
    .flat()
    .sort((a, b) =>
      (b.cutoff ?? b.start).localeCompare(a.cutoff ?? a.start),
    )[0];
  const showTick = (i: number) =>
    step >= 42 ||
    i === 0 ||
    i === hours.length - 1 ||
    (step >= 23 && i % 2 === 0 && i < hours.length - 2);
  const x = (index: number) => left + (index + 0.5) * step;
  const y = (value: number) => bottom - (value / ceiling) * (bottom - top);
  return (
    <div>
      <svg
        ref={ref}
        className="block h-[260px] w-full"
        viewBox={`0 0 ${width} ${chartHeight}`}
        role="img"
        aria-label="Evolución horaria de la penalización total"
      >
        {hours.map((hour, i) => (
          <rect
            key={hour.start}
            x={left + i * step}
            y={top}
            width={step}
            height={bottom - top}
            fill={
              markers[i].handover
                ? "#ffec9f"
                : markers[i].missing
                  ? "#fff8dc"
                  : hour.state === "open"
                    ? "#eaf2f6"
                    : i % 2
                      ? "#f4f6f5"
                      : "#fff"
            }
            stroke="#dce4e0"
            strokeWidth=".5"
          >
            {markers[i].title && (
              <title>
                {stamp(hour.start)}–{stamp(hour.end)} · {markers[i].title}
              </title>
            )}
          </rect>
        ))}
        {chartTicks(ceiling).map((value) => (
          <g key={value}>
            <line
              x1={left}
              x2={right}
              y1={y(value)}
              y2={y(value)}
              stroke={chartGrid}
            />
            <text
              x={left - 5}
              y={y(value) + 4}
              textAnchor="end"
              fill={chartInk}
              fontSize={chartLabelSize}
              fontWeight={chartLabelWeight}
            >
              {number.format(value)}
            </text>
          </g>
        ))}
        <path
          d={`M${left},${top}V${bottom}H${right}V${top}`}
          fill="none"
          stroke={chartAxis}
          strokeWidth={chartAxisWidth}
        />
        <text
          x={right}
          y={top - 10}
          textAnchor="end"
          fill={chartTrace}
          fontSize={chartLabelSize}
          fontWeight={chartLabelWeight}
        >
          Actual
        </text>
        {hours.map((hour, i) => (
          <g key={hour.start}>
            {showTick(i) && (
              <text
                x={x(i)}
                y={bottom + 21}
                textAnchor="middle"
                fill={chartInk}
                fontSize={chartLabelSize}
                fontWeight={chartLabelWeight}
              >
                {stamp(hour.end)}
              </text>
            )}
            {points[i].length === 1 &&
              i > 0 &&
              points[i - 1].length === 1 &&
              adjacentScore(
                hours[i - 1],
                hour,
                points[i - 1][0],
                points[i][0],
              ) && (
                <line
                  x1={x(i - 1)}
                  y1={y(points[i - 1][0].total_penalty!)}
                  x2={x(i)}
                  y2={y(points[i][0].total_penalty!)}
                  stroke={chartTrace}
                  strokeWidth="2.3"
                />
              )}
          </g>
        ))}
        {points.map((entries, i) =>
          entries.map((row, j) => {
            const cx = x(i) + (j - (entries.length - 1) / 2) * 8;
            const cy = y(plotted(row)!);
            const highlighted = selected
              ? selected === row.result_id
              : row === latest;
            return (
              <g
                key={row.result_id ?? row.production}
                className="cursor-pointer"
                onClick={() => onSelect(row)}
              >
                {highlighted && (
                  <circle
                    cx={cx}
                    cy={cy}
                    r={8.2}
                    fill="none"
                    stroke={chartTrace}
                    strokeWidth="1.4"
                  />
                )}
                <circle
                  data-result={row.result_id ?? undefined}
                  data-state={row.state}
                  cx={cx}
                  cy={cy}
                  r={highlighted ? 5.2 : 3.7}
                  fill={classification(row)[1]}
                  stroke="white"
                  strokeWidth="1.5"
                />
                <title>
                  {stamp(row.cutoff ?? hours[i].end)} · {row.production} ·{" "}
                  {row.total_penalty === null ? "Parcial · " : ""}
                  {number.format(plotted(row)!)}
                </title>
              </g>
            );
          }),
        )}
      </svg>
      {markers.some((mark) => mark.missing || mark.handover) && (
        <div className="flex flex-wrap gap-x-3 gap-y-1 text-xs text-[#53645d]">
          {markers.some((mark) => mark.missing) && (
            <span>
              <span
                aria-hidden="true"
                className="mr-1 inline-block h-2.5 w-2.5 border border-[#d1b75c] bg-[#fff8dc]"
              />
              Sin score completo
            </span>
          )}
          {markers.some((mark) => mark.handover) && (
            <span>
              <span
                aria-hidden="true"
                className="mr-1 inline-block h-2.5 w-2.5 border border-[#a9790d] bg-[#ffec9f]"
              />
              Cambio acreditado
            </span>
          )}
        </div>
      )}
    </div>
  );
}

const minutesSince = (stamp: number) =>
  Math.max(0, Math.floor((Date.now() - stamp) / 60_000));
const accessDenied = (error: unknown) =>
  error instanceof ApiRequestError &&
  (error.status === 401 || error.status === 403);

export function LiveView({ historyOnly = false }: { historyOnly?: boolean }) {
  const archiveKey = historyOnly ? "archive" : "archive-trend";
  const [savedArchive] = useState(() => loadView<LiveArchive>(archiveKey));
  const [archive, setArchive] = useState<LiveArchive | null>(
    savedArchive?.payload ?? null,
  );
  const [archiveAt, setArchiveAt] = useState(savedArchive?.receivedAt);
  const [archiveCached, setArchiveCached] = useState(Boolean(savedArchive));
  const [archiveError, setArchiveError] = useState(false);
  const [before, setBefore] = useState<string | null>(null);
  const previousBefore = useRef(before);
  const [savedLive] = useState(() =>
    historyOnly ? null : loadView<LiveScores>("live"),
  );
  const [view, setView] = useState<LiveScores | null>(
    savedLive?.payload ?? null,
  );
  const [viewAt, setViewAt] = useState(savedLive?.receivedAt);
  const [viewCached, setViewCached] = useState(Boolean(savedLive));
  const [error, setError] = useState(false);
  const [chosenByPosition, setChosenByPosition] = useState<
    Partial<
      Record<string, { row: LiveResult; hour: string; component?: string }>
    >
  >({});
  const [details] = useState(
    () =>
      new LiveDetails(() => {
        forgetViews();
        setArchive(null);
        setView(null);
        setChosenByPosition({});
        setError(true);
      }),
  );
  const [events] = useState(() => new EventTarget());
  useEffect(
    () => subscribeLive(events, () => details.deny()),
    [events, details],
  );
  useEffect(() => {
    const controller = new AbortController();
    let running = false;
    let changed = false;
    async function refreshArchive() {
      if (running) {
        changed = true;
        return;
      }
      running = true;
      const authorization = details.authorization;
      try {
        const data = await api.getLiveArchive(
          before,
          controller.signal,
          historyOnly ? undefined : 21,
        );
        if (
          !controller.signal.aborted &&
          authorization === details.authorization
        ) {
          const stamp = Date.now();
          if (!before) saveView(archiveKey, data, stamp);
          setArchive(data);
          setArchiveAt(stamp);
          setArchiveCached(false);
          setArchiveError(false);
        }
      } catch (error) {
        if (
          !controller.signal.aborted &&
          authorization === details.authorization
        ) {
          if (accessDenied(error)) details.deny();
          setArchiveError(true);
        }
      } finally {
        running = false;
        if (!controller.signal.aborted && changed) {
          changed = false;
          void refreshArchive();
        }
      }
    }
    if (!before || historyOnly)
      events.addEventListener("archive", refreshArchive);
    if (previousBefore.current !== before) {
      previousBefore.current = before;
      void refreshArchive();
    }
    return () => {
      controller.abort();
      events.removeEventListener("archive", refreshArchive);
    };
  }, [archiveKey, before, details, events, historyOnly]);
  useEffect(() => {
    if (historyOnly) return;
    const controller = new AbortController();
    let running = false;
    let pending: Event | undefined;
    let loaded: string | undefined;
    async function refresh(event: Event) {
      if (running) {
        pending = event;
        return;
      }
      if (
        event instanceof CustomEvent &&
        event.detail &&
        event.detail === loaded
      )
        return;
      running = true;
      const authorization = details.authorization;
      try {
        const data = await api.getLiveScores(controller.signal);
        if (
          !controller.signal.aborted &&
          authorization === details.authorization
        ) {
          const stamp = Date.now();
          loaded = data.publication_id;
          details.observe(data);
          saveView("live", data, stamp);
          setView(data);
          setViewAt(stamp);
          setViewCached(false);
          setError(false);
        }
      } catch (error) {
        if (
          !controller.signal.aborted &&
          authorization === details.authorization
        ) {
          if (accessDenied(error)) details.deny();
          setError(true);
        }
      } finally {
        running = false;
        if (!controller.signal.aborted && pending) {
          const next = pending;
          pending = undefined;
          void refresh(next);
        }
      }
    }
    events.addEventListener("live", refresh);
    return () => {
      controller.abort();
      events.removeEventListener("live", refresh);
      details.clear();
    };
  }, [details, events, historyOnly]);
  const oldestActive = useMemo(
    () =>
      historyOnly
        ? null
        : (positions
            .flatMap(
              ([line, machine]) =>
                activeProduction(view, line, machine)?.start ?? [],
            )
            .sort()[0] ?? null),
    [view, historyOnly],
  );
  const denyArchive = useCallback(() => details.deny(), [details]);
  const trendArchive = useProductionArchive(archive, oldestActive, denyArchive);
  const positionTrends = useMemo(
    () =>
      positions.map(([line, machine]) =>
        productionPoints(
          trendArchive,
          view?.hours ?? [],
          activeProduction(view, line, machine),
        ),
      ),
    [trendArchive, view],
  );
  const ceiling = chartCeiling(
    Math.max(
      0,
      ...(view?.hours.flatMap((hour) =>
        hour.results
          .filter((row) => inHour(hour, row))
          .map((row) => plotted(row) ?? 0),
      ) ?? []),
      ...positionTrends.flatMap((points) =>
        points.map((point) => point.value ?? 0),
      ),
    ),
  );
  return (
    <main className="bg-white px-5 py-6 text-[#182c25] sm:px-8">
      <div className="flex flex-wrap items-end justify-between gap-2 border-b border-[#dce4e0] pb-5">
        <div>
          <p className="text-xs uppercase tracking-wider text-[#53645d]">
            Visión de planta
          </p>
          <h1 className="text-3xl font-semibold tracking-tight">
            {historyOnly
              ? "Histórico acumulado de Gold Live"
              : "Estado de las líneas"}
          </h1>
        </div>
        {view && (
          <p className="text-sm text-[#53645d]">
            Publicación Gold {view.published_at}
            {view.mia_provisional && " · Criterio MIA provisional"}
          </p>
        )}
      </div>
      {error && (
        <p role="alert">
          {view
            ? "Conexión interrumpida. Se conserva la última consulta."
            : "Gold Live no disponible."}
        </p>
      )}
      {view && (viewCached || error) && viewAt !== undefined && (
        <p role="status">
          Live · copia sin verificar desde hace {minutesSince(viewAt)} min.
        </p>
      )}
      {archive &&
        (archiveCached || archiveError) &&
        archiveAt !== undefined && (
          <p role="status">
            Histórico · copia sin verificar desde hace {minutesSince(archiveAt)}{" "}
            min.
          </p>
        )}
      {view?.stale && (
        <p role="status">La publicación Gold está desactualizada.</p>
      )}
      {!historyOnly && !view && !error && (
        <p role="status">Cargando Gold Live…</p>
      )}
      {historyOnly && (
        <nav aria-label="Turnos archivados" className="my-4 flex gap-4">
          <button
            type="button"
            disabled={!archive?.next_before}
            onClick={() => setBefore(archive?.next_before ?? null)}
          >
            Turnos anteriores
          </button>
          {before && (
            <button type="button" onClick={() => setBefore(null)}>
              Volver a los últimos turnos
            </button>
          )}
        </nav>
      )}
      {historyOnly &&
        positions.map(([line, machine, label]) => (
          <section key={label} className="border-b border-[#dce4e0] py-5">
            <h2 className="text-3xl font-semibold">{label}</h2>
            <ArchivePosition
              archive={archive}
              error={archiveError}
              line={line}
              machine={machine}
              components={components}
            />
          </section>
        ))}
      {view &&
        !historyOnly &&
        positions.map(([line, machine, label], index) => {
          const position = `${line}:${machine}`;
          const chosen = chosenByPosition[position];
          const chosenHour = view.hours.find(
            (hour) => hour.start === chosen?.hour,
          );
          const currentRow = chosenHour?.results.find(
            (row) =>
              row.line === line &&
              row.machine === machine &&
              row.production === chosen?.row.production,
          );
          const unavailable = !chosenHour
            ? "Este cierre ha salido de la ventana Live."
            : !currentRow?.result_id
              ? "Este resultado ha sido retirado o está pendiente de acreditación en Gold."
              : undefined;
          const changes = (view.production_changes ?? []).filter(
            (change) =>
              change.line === line &&
              change.machine === machine &&
              view.hours.some(
                (hour) => change.at >= hour.start && change.at < hour.end,
              ),
          );
          const latestChange = changes[changes.length - 1];
          const active = view.active_productions?.find(
            (item) => item.line === line && item.machine === machine,
          );
          const modelLabel = view.stale
            ? "Modelo sin actualizar"
            : active?.state === "ambiguous"
              ? "Producción sin confirmar"
              : active?.zf_ambiguous
                ? `ZC · ${active.model ?? "sin confirmar"} | ZF · sin confirmar`
                : active?.zf_model && active.zf_model !== active.model
                  ? `ZC · ${active.model ?? "sin confirmar"} | ZF · ${active.zf_model}`
                  : active?.model
                    ? `Modelo ${active.model}`
                    : active || !view.active_productions
                      ? "Modelo no disponible"
                      : "Sin producción activa acreditada";
          const rows = view.hours.map((hour) =>
            hour.results.filter(
              (row) =>
                row.line === line &&
                row.machine === machine &&
                inHour(hour, row),
            ),
          );
          const markers = view.hours.map((hour, i) =>
            hourMarker(hour, rows[i], changes),
          );
          const headline = rows
            .slice()
            .reverse()
            .flatMap((entries) =>
              entries
                .filter((row) => row.total_penalty !== null)
                .sort((a, b) =>
                  (b.cutoff ?? b.start).localeCompare(a.cutoff ?? a.start),
                ),
            )[0];
          const select = (row: LiveResult, component?: string) => {
            const hour = view.hours.find((hour) => hour.results.includes(row));
            if (row.result_id && hour)
              setChosenByPosition((previous) => ({
                ...previous,
                [position]: { row, hour: hour.start, component },
              }));
          };
          return (
            <section
              key={label}
              aria-label={label}
              className="border-b border-[#dce4e0] py-5"
            >
              <div className="mb-3 flex items-baseline justify-between gap-3">
                <h2 className="flex min-w-0 flex-wrap items-baseline gap-x-3 gap-y-1">
                  <span className="shrink-0 text-4xl font-semibold tracking-tight md:text-[44px]">
                    {label}
                  </span>
                  <span
                    className="truncate text-sm font-medium text-[#496357] md:text-base"
                    title={modelLabel}
                  >
                    {modelLabel}
                  </span>
                  {latestChange && (
                    <span
                      className="shrink-0 rounded bg-[#fff4cb] px-2 py-0.5 text-sm font-bold text-[#6b4d00] md:text-base"
                      title={changes
                        .map(
                          (change) => `${change.zone} ${changeLabel(change)}`,
                        )
                        .join(" · ")}
                    >
                      {changeLabel(latestChange)}
                    </span>
                  )}
                  <span className="sr-only">Máquina {machine}</span>
                </h2>
                <p
                  className="text-4xl font-semibold tabular-nums md:text-[44px]"
                  style={{
                    color: headline ? classification(headline)[1] : undefined,
                  }}
                >
                  <span className="sr-only">
                    Penalización total publicada:{" "}
                  </span>
                  {headline ? number.format(headline.total_penalty!) : "—"}
                  {headline?.model &&
                    active?.production &&
                    headline.production !== active.production && (
                      <span
                        className="ml-2 inline-block max-w-32 truncate align-middle text-xs font-medium"
                        title={`Score del modelo ${headline.model}`}
                      >
                        Modelo {headline.model}
                      </span>
                    )}
                  {headline && (
                    <span className="sr-only">
                      {" "}
                      · {classification(headline)[0]} ·{" "}
                      {stamp(headline.cutoff ?? headline.start)}
                    </span>
                  )}
                </p>
              </div>
              <div className="grid items-start gap-[18px] lg:grid-cols-[minmax(0,2.05fr)_minmax(408px,1fr)]">
                <div className="grid min-w-0 items-start gap-3 sm:grid-cols-[minmax(0,69fr)_minmax(0,31fr)] sm:gap-6">
                  <ArchivePosition
                    archive={archive}
                    error={archiveError}
                    line={line}
                    machine={machine}
                    components={components}
                    ceiling={ceiling}
                    livePoints={positionTrends[index]}
                    active={Boolean(activeProduction(view, line, machine))}
                    compact
                  />
                  <HourlyTrend
                    hours={view.hours}
                    rows={rows}
                    markers={markers}
                    ceiling={ceiling}
                    selected={currentRow?.result_id}
                    onSelect={select}
                  />
                </div>
                <div className="overflow-x-auto pt-3">
                  <table className="w-full min-w-[408px] text-left text-sm tabular-nums">
                    <caption className="sr-only">
                      Desglose horario de {label}
                    </caption>
                    <thead>
                      <tr className="text-[#53645d]">
                        <th scope="col" className="px-1 text-xs font-medium">
                          Hora
                        </th>
                        {components.map(([code, title]) => (
                          <th
                            key={code}
                            scope="col"
                            className="px-1 text-right text-xs font-medium"
                          >
                            {title}
                          </th>
                        ))}
                        <th
                          scope="col"
                          className="border-l border-[#dce4e0] px-1 text-right text-xs font-medium"
                        >
                          Total
                        </th>
                      </tr>
                    </thead>
                    <tbody>
                      {view.hours.map((hour, i) => {
                        const entries = rows[i];
                        const marker = markers[i];
                        const changeClass = marker.handover
                          ? "bg-[#fff4cb]"
                          : marker.missing
                            ? "bg-[#fff8dc]"
                            : "";
                        if (!entries.length)
                          return (
                            <tr
                              key={hour.start}
                              className={`h-[26px] border-t border-[#dce4e0] ${changeClass || (hour.state === "open" ? "bg-[#eaf2f6]" : "")}`}
                              title={marker.title}
                            >
                              <th
                                scope="row"
                                className="px-1 font-normal"
                                title={hour.start}
                              >
                                {stamp(hour.end)}
                                <span className="block text-[11px] leading-tight text-[#53645d]">
                                  {labels[hour.state] ?? "Sin producción"}
                                </span>
                              </th>
                              {components.map(([code]) => (
                                <td
                                  key={code}
                                  className="px-1 text-right text-[#53645d]"
                                >
                                  —
                                </td>
                              ))}
                              <td className="border-l border-[#dce4e0] px-1 text-right text-[#53645d]">
                                —
                              </td>
                            </tr>
                          );
                        return entries
                          .slice()
                          .sort((a, b) => a.start.localeCompare(b.start))
                          .map((row) => {
                            const selected = currentRow === row;
                            const [status, color] = classification(row);
                            const open = hour.state === "open";
                            const state = open
                              ? labels.open
                              : labels[row.state];
                            return (
                              <tr
                                key={row.production + row.start}
                                className={`h-[26px] border-t border-[#dce4e0] ${changeClass || (selected ? "bg-[#eaf2ef]" : open ? "bg-[#eaf2f6]" : "")}`}
                                title={marker.title}
                              >
                                <th
                                  scope="row"
                                  className="px-1 font-normal"
                                  title={closureDescription(row)}
                                >
                                  {stamp(hour.end)}
                                  {marker.title && (
                                    <span className="sr-only">
                                      {" "}
                                      · {marker.title}
                                    </span>
                                  )}
                                  {state && (
                                    <span className="block text-[11px] leading-tight text-[#53645d]">
                                      {state}
                                      {open &&
                                        row.cutoff &&
                                        ` · ${stamp(row.cutoff)}`}
                                    </span>
                                  )}
                                </th>
                                {components.map(([code, title, detail]) => {
                                  const value = row.contributions?.[code];
                                  return (
                                    <td
                                      key={code}
                                      className="px-1 text-right"
                                      title={
                                        row.component_states?.[code] ===
                                        "WAITING_DEPENDENCY"
                                          ? closureDescription(row)
                                          : undefined
                                      }
                                    >
                                      {value === undefined || !row.result_id ? (
                                        row.component_states?.[code] ===
                                        "NOT_APPLICABLE" ? (
                                          <abbr title="No aplicable">N/A</abbr>
                                        ) : (
                                          "—"
                                        )
                                      ) : (
                                        <button
                                          type="button"
                                          className="hover:underline focus-visible:underline"
                                          aria-label={`Detalle ${title} · ${label} · ${stamp(hour.end)} · ${number.format(value)}`}
                                          onClick={() => select(row, detail)}
                                        >
                                          {number.format(value)}
                                        </button>
                                      )}
                                    </td>
                                  );
                                })}
                                <td className="border-l border-[#dce4e0] px-1 text-right">
                                  {row.result_id &&
                                  row.total_penalty !== null ? (
                                    <button
                                      type="button"
                                      className="font-semibold hover:underline focus-visible:underline"
                                      aria-pressed={selected}
                                      aria-label={`Ver desglose de ${label} · ${stamp(hour.end)} · ${number.format(row.total_penalty)} · ${status}`}
                                      style={{ color }}
                                      onClick={() => select(row)}
                                    >
                                      {number.format(row.total_penalty)}
                                    </button>
                                  ) : row.partial_subtotal != null ? (
                                    <span className="text-[#53645d]">
                                      {number.format(row.partial_subtotal)}
                                      <span className="block text-[11px] leading-tight">
                                        Subtotal provisional
                                      </span>
                                    </span>
                                  ) : (
                                    "—"
                                  )}
                                </td>
                              </tr>
                            );
                          });
                      })}
                    </tbody>
                  </table>
                </div>
              </div>
              {chosen && (
                <section className="rounded-lg border bg-white p-4">
                  <div className="flex justify-between">
                    <h2 className="font-semibold">{chosen.row.production}</h2>
                    <button
                      type="button"
                      onClick={() =>
                        setChosenByPosition((previous) => ({
                          ...previous,
                          [position]: undefined,
                        }))
                      }
                    >
                      Cerrar detalle
                    </button>
                  </div>
                  <HourlyDetails
                    key={chosen.hour + chosen.row.production}
                    row={currentRow ?? chosen.row}
                    publication={view.publication_id}
                    kind="live"
                    liveDetails={details}
                    component={chosen.component}
                    unavailable={unavailable}
                  />
                </section>
              )}
            </section>
          );
        })}
    </main>
  );
}
