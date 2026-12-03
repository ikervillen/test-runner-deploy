import { useMemo, useState } from "react";
import type { SimulationProduction } from "@/services/api";
import { physical, positions, spanish } from "./simulationComparison";
import {
  bucket,
  bubbleRadius,
  changesByPeriod,
  lineTurns,
  priorityTurns,
  productionCriticality,
  productionLabels,
  shortProduction,
  status,
  fmt,
  groupBy,
  percent,
  summary,
  type Granularity,
  type HistoryReport,
} from "./historyAnalysis";
import {
  Causes,
  ClosureTable,
  Distribution,
  GranularityControl,
  HistoryTrend,
  type OpenClosure,
} from "./HistoryAnalysisViews";

const panel = "space-y-3 rounded border border-[#d6e1d9] bg-white p-4";
const table =
  "w-full whitespace-nowrap text-left text-sm tabular-nums [&_td]:p-2 [&_th]:p-2 [&_tbody_tr]:border-t";
const badge = "rounded border border-[#afc3b9] px-3 py-1 text-sm";

function contributors(stats: ReturnType<typeof summary>) {
  return (
    stats.contributions
      .filter((item) => item.sum > 0)
      .sort((a, b) => b.sum - a.sum)
      .slice(0, 3)
      .map((item) => item.title)
      .join(" / ") || "—"
  );
}
const stage = (record?: SimulationProduction) =>
  record?.state === "active"
    ? "En marcha"
    : record?.state === "closed"
      ? "Finalizada"
      : "Estado pendiente";

const sorts = [
  ["criticality", "Índice de criticidad"],
  ["critical", "Turnos críticos"],
  ["bad", "Turnos malos"],
  ["observed", "Turnos observados"],
  ["good", "Turnos buenos"],
  ["mean", "Penalización media"],
  ["worst", "Peor cierre"],
  ["duration", "Horas acreditadas"],
  ["coverage", "Cobertura"],
  ["problematic", "Malos y críticos"],
  ["count", "Cierres acreditados"],
] as const;
type Sort = (typeof sorts)[number][0];

const shiftCounts = ({
  good,
  observed,
  bad,
  critical,
}: ReturnType<typeof productionCriticality>["counts"]) =>
  [good, observed, bad, critical].join(" / ");

function bubbleLabels(
  bubbles: {
    id: string;
    label: string;
    x: number;
    y: number;
    radius: number;
  }[],
) {
  const labels = new Map<
    string,
    { text: string; x: number; y: number; half: number }
  >();
  for (const bubble of bubbles) {
    const half = bubble.label.length * 3;
    const x = Math.min(895 - half, Math.max(35 + half, bubble.x));
    const above = bubble.y - bubble.radius;
    const below = bubble.y + bubble.radius;
    const y = [above - 5, below + 12, above - 18].find(
      (y) =>
        y >= 12 &&
        y <= 224 &&
        [...labels.values()].every(
          (item) =>
            Math.abs(item.y - y) >= 12 ||
            Math.abs(item.x - x) > item.half + half + 3,
        ),
    );
    if (y !== undefined)
      labels.set(bubble.id, { text: bubble.label, x, y, half });
  }
  return labels;
}

export function ProductionRanking({
  report,
  openProduction,
  open,
}: {
  report: HistoryReport;
  openProduction: (id: string) => void;
  open: OpenClosure;
}) {
  const [sort, setSort] = useState<Sort>("criticality");
  const metadata = useMemo(
    () => new Map(report.productions.map((row) => [row.production, row])),
    [report],
  );
  const rank = useMemo(
    () =>
      [
        ...groupBy(
          report.rows.filter((item) => item.row.production),
          (item) => item.row.production,
        ),
      ].map(([id, rows]) => ({
        id,
        meta: metadata.get(id),
        stats: summary(rows),
        shifts: productionCriticality(rows, report.bounds),
        rows,
      })),
    [report, metadata],
  );
  const ranked = [...rank].sort((a, b) => {
    const value = (item: typeof a) =>
      sort === "criticality"
        ? item.shifts.index
        : sort === "critical" ||
            sort === "bad" ||
            sort === "observed" ||
            sort === "good"
          ? item.shifts.counts[sort]
          : sort === "coverage"
            ? item.stats.official.length / item.stats.expected
            : sort === "count"
              ? item.stats.official.length
              : (item.stats[sort] ?? -Infinity);
    return value(b) - value(a);
  });
  const plotted = ranked.filter((item) => item.stats.official.length > 0);
  const xMax = plotted.reduce((n, item) => Math.max(n, item.stats.duration), 1);
  const yMax = Math.max(
    4,
    Math.ceil(
      plotted.reduce((n, item) => Math.max(n, item.shifts.index), 0) / 4,
    ) * 4,
  );
  const bubbles = plotted.map((item) => ({
    ...item,
    label: `${shortProduction(item.id)} · ${[...new Set(item.rows.map((row) => row.position))].join(" / ")}`,
    x: 70 + (770 * item.stats.duration) / xMax,
    y: 207 - (174 * item.shifts.index) / yMax,
    radius: bubbleRadius(item.stats.problematic, item.stats.official.length),
  }));
  const labels = bubbleLabels(bubbles);
  const [page, setPage] = useState(0);
  const step = 25,
    shown = Math.min(page, Math.max(0, Math.ceil(ranked.length / step) - 1));
  return (
    <div className="space-y-4">
      <section className={panel}>
        <div className="flex flex-wrap justify-between gap-2">
          <h2 className="text-lg font-semibold">
            Ranking de calidad por producciones
          </h2>
          <label>
            Ordenar por{" "}
            <select
              value={sort}
              className={badge}
              onChange={(event) => {
                setSort(event.target.value as Sort);
                setPage(0);
              }}
            >
              {sorts.map(([id, label]) => (
                <option value={id} key={id}>
                  {label}
                </option>
              ))}
            </select>
          </label>
        </div>
        <div className="overflow-auto">
          <table className={table}>
            <caption className="sr-only">Producciones de la selección</caption>
            <thead>
              <tr>
                {[
                  "Producción / modelo",
                  "Segmento",
                  "Línea",
                  "Inicio / fin",
                  "Estado",
                  "Duración / acreditada",
                  "Cobertura",
                  "Índice de criticidad",
                ].map((title) => (
                  <th key={title}>{title}</th>
                ))}
                {status.map(([id, , color]) => (
                  <th
                    key={id}
                    scope="col"
                    aria-sort={sort === id ? "descending" : "none"}
                  >
                    <button
                      type="button"
                      className="underline underline-offset-2"
                      style={{ color }}
                      onClick={() => {
                        setSort(id);
                        setPage(0);
                      }}
                    >
                      {sorts.find(([key]) => key === id)?.[1]}
                    </button>
                  </th>
                ))}
                <th scope="col">Penalización media</th>
                <th scope="col">Peor cierre</th>
                <th scope="col">Malos o críticos</th>
              </tr>
            </thead>
            <tbody>
              {ranked
                .slice(shown * step, (shown + 1) * step)
                .map(({ id, meta, stats, shifts, rows }) => (
                  <tr key={id}>
                    <th scope="row">
                      <button
                        type="button"
                        className="underline"
                        onClick={() => openProduction(id)}
                      >
                        {shortProduction(id)}
                      </button>
                      <br />
                      {meta?.model ?? rows[0].row.model ?? "—"}
                    </th>
                    <td>{meta?.segment ?? "—"}</td>
                    <td>{rows[0].position}</td>
                    <td>
                      {meta ? spanish(meta.started) : "—"}
                      <br />
                      {meta?.ended ? spanish(meta.ended) : "—"}
                    </td>
                    <td>
                      {stage(meta)}
                      {meta?.partial_t0 && (
                        <strong className="block">Parcial por T0</strong>
                      )}
                    </td>
                    <td>
                      {meta ? fmt(meta.duration_hours) : "—"} /{" "}
                      {fmt(stats.duration)} h
                    </td>
                    <td>
                      {stats.official.length}/{stats.expected} ·{" "}
                      {percent(stats.official.length, stats.expected)}
                    </td>
                    <td>{stats.official.length ? shifts.index : "—"}</td>
                    {status.map(([key, , color]) => (
                      <td key={key} className="font-semibold" style={{ color }}>
                        {shifts.counts[key]}
                      </td>
                    ))}
                    <td>{fmt(stats.mean)}</td>
                    <td>{fmt(stats.worst)}</td>
                    <td>
                      {stats.problematic} ·{" "}
                      {percent(stats.problematic, stats.official.length)}
                    </td>
                  </tr>
                ))}
            </tbody>
          </table>
        </div>
        {ranked.length > step && (
          <div className="flex items-center gap-2">
            <button
              type="button"
              className={badge}
              disabled={shown === 0}
              onClick={() => setPage(shown - 1)}
            >
              Anterior
            </button>
            <span>
              {shown + 1} / {Math.ceil(ranked.length / step)}
            </span>
            <button
              type="button"
              className={badge}
              disabled={(shown + 1) * step >= ranked.length}
              onClick={() => setPage(shown + 1)}
            >
              Siguiente
            </button>
          </div>
        )}
        <h3 className="font-semibold">
          Criticidad acumulada por turnos y duración acreditada
        </h3>
        <svg
          viewBox="0 0 900 264"
          role="group"
          aria-label="Gráfico de burbujas de producciones"
          className="w-full"
        >
          {[0, 0.25, 0.5, 0.75, 1].map((f) => (
            <g key={f}>
              <line
                x1="70"
                x2="840"
                y1={207 - 174 * f}
                y2={207 - 174 * f}
                stroke="#d7e1da"
              />
              <text x="60" y={211 - 174 * f} textAnchor="end" fontSize="12">
                {fmt(yMax * f)}
              </text>
              <text x={70 + 770 * f} y="235" textAnchor="middle" fontSize="11">
                {fmt(xMax * f)} h
              </text>
            </g>
          ))}
          <text
            x="18"
            y="120"
            transform="rotate(-90 18 120)"
            textAnchor="middle"
            fontSize="12"
          >
            Índice de criticidad
          </text>
          <text x="455" y="254" textAnchor="middle" fontSize="12">
            Duración acreditada
          </text>
          {[...bubbles]
            .sort((a, b) => b.radius - a.radius)
            .map(({ id, meta, rows, stats, shifts, label, x, y, radius }) => (
              <g
                key={id}
                role="button"
                tabIndex={0}
                aria-label={`Abrir producción ${label}`}
                className="cursor-pointer"
                onClick={() => openProduction(id)}
                onKeyDown={(event) => {
                  if (event.key === "Enter" || event.key === " ") {
                    event.preventDefault();
                    openProduction(id);
                  }
                }}
              >
                <circle
                  cx={x}
                  cy={y}
                  r={radius}
                  fill="#176647"
                  fillOpacity=".42"
                  stroke="#176647"
                />
                <title>
                  {[
                    label,
                    `Modelo ${meta?.model ?? rows[0].row.model ?? "—"}`,
                    `Segmento ${meta?.segment ?? "—"}`,
                    `Duración acreditada ${fmt(stats.duration)} h`,
                    `Cobertura ${stats.official.length}/${stats.expected} (${percent(stats.official.length, stats.expected)})`,
                    `Turnos ${shiftCounts(shifts.counts)} (buenos/observados/malos/críticos)`,
                    `Índice ${shifts.index}`,
                    `Cierres malos o críticos: ${percent(stats.problematic, stats.official.length)}`,
                    `Contribuyentes: ${contributors(stats)}`,
                  ].join(" · ")}
                </title>
              </g>
            ))}
          {[...labels].map(([id, label]) => (
            <text
              pointerEvents="none"
              key={id}
              x={label.x}
              y={label.y}
              textAnchor="middle"
              fontSize="10"
              aria-hidden="true"
            >
              {label.text}
            </text>
          ))}
        </svg>
        <p className="text-xs text-[#52645e]">
          Más arriba, mayor criticidad acumulada (3 por turno crítico, 2 por
          malo y 1 por observado). Más a la derecha, mayor duración. Más área,
          mayor proporción de cierres malos o críticos.
        </p>
      </section>
      <Causes report={report} open={open} />
    </div>
  );
}

export function ProductionHistory({
  report,
  production,
  back,
  open,
}: {
  report: HistoryReport;
  production: string;
  back: () => void;
  open: OpenClosure;
}) {
  const [scale, setScale] = useState<Granularity>("hour");
  const [elapsed, setElapsed] = useState(true);
  const meta = report.productions.find((row) => row.production === production);
  const stats = summary(report.rows);
  const turns = [
    ...groupBy(
      report.rows,
      (row) => bucket(row.hour, "shift", report.bounds).id,
    ),
  ]
    .map(([id, rows]) => ({ id, stats: summary(rows), rows }))
    .filter((item) => item.stats.mean !== null)
    .sort((a, b) => b.stats.mean! - a.stats.mean!);
  const configLink =
    "?" + new URLSearchParams({ tab: "configuration", production }).toString();
  return (
    <div className="space-y-4">
      <section className={panel}>
        <div className="flex flex-wrap justify-between gap-2">
          <button type="button" className={badge} onClick={back}>
            Volver al ranking
          </button>
          <a
            className="rounded bg-[#176647] px-3 py-1 text-white"
            href={configLink}
          >
            Simular esta producción
          </a>
        </div>
        <h2 className="text-xl font-semibold">Producción {production}</h2>
        <p>
          {meta ? physical(meta.line, meta.machine) : report.rows[0]?.position}{" "}
          · {meta?.model ?? report.rows[0]?.row.model ?? "Modelo pendiente"} ·{" "}
          {meta?.segment ?? "Segmento pendiente"}
        </p>
        <p>
          {stage(meta)}
          {meta &&
            ` · ${spanish(meta.started)}–${meta.ended ? spanish(meta.ended) : "en curso"} · ${fmt(meta.duration_hours)} h`}
          {meta?.partial_t0 && " · Parcial por T0"}
        </p>
        <p>
          Tramo consultado {spanish(report.filters.start)}–
          {spanish(report.filters.end)} · {fmt(stats.duration)} h acreditadas ·{" "}
          {stats.official.length}/{stats.expected} cierres.
        </p>
        <div className="grid gap-2 sm:grid-cols-3">
          <p>
            Penalización media{" "}
            <strong className="block text-xl">{fmt(stats.mean)}</strong>
          </p>
          <p>
            Peor cierre{" "}
            <strong className="block text-xl">{fmt(stats.worst)}</strong>
          </p>
          <p>
            Malos o críticos{" "}
            <strong className="block text-xl">
              {percent(stats.problematic, stats.official.length)}
            </strong>
          </p>
        </div>
        <GranularityControl value={scale} change={setScale} />
        <label>
          Eje{" "}
          <select
            className={badge}
            value={elapsed ? "elapsed" : "date"}
            onChange={(event) => setElapsed(event.target.value === "elapsed")}
          >
            <option value="elapsed">Tiempo desde el inicio</option>
            <option value="date">Fecha y hora real</option>
          </select>
        </label>
        <HistoryTrend
          showShifts
          report={report}
          scale={scale}
          elapsed={
            elapsed ? (meta?.started ?? report.filters.start) : undefined
          }
        />
      </section>
      <Distribution report={report} />
      <section className={panel}>
        <h3 className="font-semibold">
          Turnos y cierres con mayor penalización
        </h3>
        <div className="grid gap-4 lg:grid-cols-2">
          <ol className="space-y-1">
            {turns.slice(0, 5).map((turn) => (
              <li key={turn.id}>
                {spanish(turn.id)} ·{" "}
                {bucket(turn.id, "shift", report.bounds).label} ·{" "}
                {fmt(turn.stats.mean)} puntos
              </li>
            ))}
          </ol>
          <ol className="space-y-1">
            {[...stats.official]
              .sort((a, b) => b.row.total_penalty! - a.row.total_penalty!)
              .slice(0, 5)
              .map((item) => (
                <li key={item.row.result_id}>
                  <button
                    type="button"
                    className="underline"
                    onClick={() => open(item)}
                  >
                    {spanish(item.end)} · {fmt(item.row.total_penalty)} puntos
                  </button>
                </li>
              ))}
          </ol>
        </div>
      </section>
      <section className={panel}>
        <h3 className="font-semibold">Cierres de la producción</h3>
        <ClosureTable rows={report.rows} open={open} />
      </section>
      <Causes report={report} open={open} />
    </div>
  );
}

export function HistoryShifts({
  report,
  open,
}: {
  report: HistoryReport;
  open: OpenClosure;
}) {
  const [selected, setSelected] = useState<{
    position: string;
    key: string;
    name: string;
  } | null>(null);
  const turns = useMemo(() => lineTurns(report.rows, report.bounds), [report]);
  const names = report.bounds.shifts.map((shift) =>
    shift.name === "Manana" ? "Mañana" : shift.name,
  );
  const lines = positions
    .map(([, , position]) => position)
    .filter(
      (position) =>
        !report.filters.position || position === report.filters.position,
    );
  const indicators = groupBy(
    report.rows,
    (row) => bucket(row.hour, "shift", report.bounds).label,
  );
  const priorities = priorityTurns(turns, lines);
  const detailRows = !selected
    ? []
    : selected.key === selected.name
      ? (indicators.get(selected.name) ?? []).filter(
          (row) => row.position === selected.position,
        )
      : (turns.find(
          (turn) =>
            turn.position === selected.position &&
            turn.shift.id === selected.key,
        )?.rows ?? []);
  const chosen = selected
    ? [...changesByPeriod(report, "shift").values()]
        .flat()
        .filter(
          (change) =>
            physical(change.line, change.machine) === selected.position &&
            (selected.key === selected.name ||
              bucket(change.at, "shift", report.bounds).id === selected.key),
        )
    : [];
  return (
    <div className="space-y-4">
      <section className={panel}>
        <h2 className="text-lg font-semibold">
          Análisis de calidad por turnos
        </h2>
        <div className="grid grid-cols-3 gap-2">
          {names.map((name) => {
            const stats = summary(indicators.get(name) ?? []);
            return (
              <div key={name} className="rounded border p-2">
                <strong>{name}</strong>
                <p className="text-xl">{fmt(stats.mean)}</p>
                <p>
                  {stats.official.length}/{stats.expected} cierres ·{" "}
                  {stats.problematic} malos o críticos
                </p>
              </div>
            );
          })}
        </div>
        <div className="overflow-auto">
          <table className={table}>
            <caption className="text-left font-semibold">
              Penalización media por línea y turno
            </caption>
            <thead>
              <tr>
                <th>Línea</th>
                {names.map((name) => (
                  <th key={name}>{name}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {lines.map((position) => (
                <tr key={position}>
                  <th scope="row">{position}</th>
                  {names.map((name) => {
                    const rows = (indicators.get(name) ?? []).filter(
                      (row) => row.position === position,
                    );
                    const stats = summary(rows);
                    return (
                      <td key={name}>
                        {rows.length ? (
                          <button
                            className={badge}
                            type="button"
                            onClick={() =>
                              setSelected({ position, key: name, name })
                            }
                          >
                            {fmt(stats.mean)} · {stats.official.length}/
                            {stats.expected}
                          </button>
                        ) : (
                          "—"
                        )}
                      </td>
                    );
                  })}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>
      <section className={panel}>
        <h3 className="font-semibold">Turnos prioritarios para revisión</h3>
        {!priorities.length && (
          <p className="text-sm">
            No hay turnos con cierres malos o críticos en esta selección.
          </p>
        )}
        <div className="grid gap-3 xl:grid-cols-2">
          {priorities.map(({ position, turns }) => (
            <section
              key={position}
              aria-label={`Turnos prioritarios de ${position}`}
              className="rounded border border-[#d6e1d9] p-3"
            >
              <h4 className="font-semibold">{position}</h4>
              <ol className="divide-y">
                {turns.map((turn) => (
                  <li key={turn.key} className="py-2">
                    <div className="flex flex-wrap items-start justify-between gap-2 text-sm">
                      <div>
                        <strong>
                          {spanish(turn.shift.id)} · {turn.shift.label}
                        </strong>
                        <p>
                          {productionLabels(turn.rows).join(" / ") ||
                            "Producción pendiente"}
                        </p>
                        <p className="text-xs">
                          Contribuyentes {contributors(turn.stats)}
                        </p>
                      </div>
                      <button
                        type="button"
                        className={badge}
                        aria-label={`Ver detalle de ${position} · ${spanish(turn.shift.id)} · ${turn.shift.label}`}
                        onClick={() =>
                          setSelected({
                            position,
                            key: turn.shift.id,
                            name: turn.shift.label,
                          })
                        }
                      >
                        Ver detalle
                      </button>
                    </div>
                    <p className="text-xs">
                      {turn.stats.distribution.critical} críticos ·{" "}
                      {turn.stats.distribution.bad} malos ·{" "}
                      {turn.stats.distribution.observed} observados
                      {" · "}Cobertura {turn.stats.official.length}/
                      {turn.stats.expected} (
                      {percent(turn.stats.official.length, turn.stats.expected)}
                      ){" · "}Peor cierre {fmt(turn.stats.worst)} · Media{" "}
                      {fmt(turn.stats.mean)}
                    </p>
                  </li>
                ))}
              </ol>
            </section>
          ))}
        </div>
      </section>
      {selected && detailRows.length > 0 && (
        <section className={panel} aria-label="Detalle del turno">
          <h3 className="font-semibold">
            {selected.position} · {selected.name}
            {selected.key !== selected.name && ` · ${spanish(selected.key)}`}
          </h3>
          {chosen.map((change) => (
            <p
              key={`${change.at}:${change.zone}:${change.before_production}:${change.after_production}`}
              className="rounded bg-[#fff4cb] p-2"
            >
              Relevo acreditado · {spanish(change.at)} · {change.zone} ·{" "}
              {change.before_production &&
                shortProduction(change.before_production)}{" "}
              {change.before_model} →{" "}
              {change.after_production &&
                shortProduction(change.after_production)}{" "}
              {change.after_model}
            </p>
          ))}
          <HistoryTrend
            report={{
              ...report,
              rows: detailRows,
              filters: {
                ...report.filters,
                position: selected.position,
                start: detailRows[0].hour,
                end: detailRows[detailRows.length - 1].end,
              },
            }}
            scale="hour"
          />
          <ClosureTable rows={detailRows} open={open} />
        </section>
      )}
      <Causes report={report} open={open} />
    </div>
  );
}
