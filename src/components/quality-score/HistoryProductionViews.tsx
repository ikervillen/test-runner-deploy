import { useMemo, useState } from "react";
import type { SimulationProduction } from "@/services/api";
import { physical, positions, spanish } from "./simulationComparison";
import {
  bucket,
  fmt,
  groupBy,
  percent,
  summary,
  type Closure,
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

function contributors(rows: Closure[]) {
  return (
    summary(rows)
      .contributions.filter((item) => item.sum > 0)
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
  ["mean", "Penalización media"],
  ["worst", "Peor cierre"],
  ["duration", "Horas acreditadas"],
  ["coverage", "Cobertura"],
  ["problematic", "Malos y críticos"],
  ["count", "Cierres acreditados"],
] as const;
type Sort = (typeof sorts)[number][0];

export function ProductionRanking({
  report,
  openProduction,
  open,
}: {
  report: HistoryReport;
  openProduction: (id: string) => void;
  open: OpenClosure;
}) {
  const [sort, setSort] = useState<Sort>("mean");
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
        rows,
      })),
    [report, metadata],
  );
  const ranked = [...rank].sort((a, b) => {
    const value = (item: typeof a) =>
      sort === "coverage"
        ? item.stats.official.length / item.stats.expected
        : sort === "count"
          ? item.stats.official.length
          : (item.stats[sort] ?? -Infinity);
    return value(b) - value(a);
  });
  const plotted = ranked.filter((item) => item.stats.mean !== null);
  const xMax = plotted.reduce((n, item) => Math.max(n, item.stats.duration), 1);
  const yMax = plotted.reduce((n, item) => Math.max(n, item.stats.mean!), 1);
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
                  "Media",
                  "Peor cierre",
                  "Malos o críticos",
                  "Contribuyentes",
                ].map((title) => (
                  <th key={title}>{title}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {ranked
                .slice(shown * step, (shown + 1) * step)
                .map(({ id, meta, stats, rows }) => (
                  <tr key={id}>
                    <th scope="row">
                      <button
                        type="button"
                        className="underline"
                        onClick={() => openProduction(id)}
                      >
                        {id}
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
                    <td>{fmt(stats.mean)}</td>
                    <td>{fmt(stats.worst)}</td>
                    <td>
                      {stats.problematic} ·{" "}
                      {percent(stats.problematic, stats.official.length)}
                    </td>
                    <td>{contributors(rows)}</td>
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
          Penalización media y duración acreditada
        </h3>
        <svg
          viewBox="0 0 900 252"
          role="img"
          aria-label="Gráfico de burbujas de producciones"
          className="w-full"
        >
          {[0, 0.25, 0.5, 0.75, 1].map((f) => (
            <g key={f}>
              <line
                x1="58"
                x2="866"
                y1={208 - 180 * f}
                y2={208 - 180 * f}
                stroke="#d7e1da"
              />
              <text x="52" y={212 - 180 * f} textAnchor="end" fontSize="12">
                {fmt(yMax * f)}
              </text>
              <text x={58 + 808 * f} y="229" textAnchor="middle" fontSize="11">
                {fmt(xMax * f)} h
              </text>
            </g>
          ))}
          {plotted.map(({ id, rows, stats }) => {
            const label = `${id} · ${rows[0].position}`;
            const x = 58 + (808 * stats.duration) / xMax;
            const y = 208 - (180 * stats.mean!) / yMax;
            return (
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
                  r={5 + (15 * stats.problematic) / stats.official.length}
                  fill="#176647"
                  fillOpacity=".42"
                  stroke="#176647"
                />
                <text x={x} y={y - 11} textAnchor="middle" fontSize="10">
                  {id.split(":").pop()} · {rows[0].position}
                </text>
                <title>
                  {label} · {fmt(stats.duration)} horas · media{" "}
                  {fmt(stats.mean)} ·{" "}
                  {percent(stats.problematic, stats.official.length)} malos o
                  críticos
                </title>
              </g>
            );
          })}
        </svg>
        <p className="text-xs text-[#52645e]">
          Cada burbuja representa una producción. El tamaño aumenta con la
          proporción de cierres malos o críticos.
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
      <Distribution rows={report.rows} />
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
    rows: Closure[];
  } | null>(null);
  const [page, setPage] = useState(0);
  const turns = useMemo(
    () =>
      [
        ...groupBy(report.rows, (row) => {
          const shift = bucket(row.hour, "shift", report.bounds);
          return `${row.position}|${shift.id}`;
        }),
      ]
        .map(([key, rows]) => ({
          key,
          position: rows[0].position,
          shift: bucket(rows[0].hour, "shift", report.bounds),
          rows,
          stats: summary(rows),
        }))
        .sort(
          (a, b) => (b.stats.mean ?? -Infinity) - (a.stats.mean ?? -Infinity),
        ),
    [report],
  );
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
  const step = 20;
  const chosen = selected
    ? report.changes.filter(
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
                              setSelected({ position, key: name, name, rows })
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
        <ul className="space-y-1">
          {turns.slice(page * step, (page + 1) * step).map((turn) => (
            <li key={turn.key} className="border-b pb-1">
              <button
                type="button"
                className="flex w-full flex-wrap justify-between text-left"
                onClick={() =>
                  setSelected({
                    position: turn.position,
                    key: turn.shift.id,
                    name: turn.shift.label,
                    rows: turn.rows,
                  })
                }
              >
                <span>
                  <strong>
                    {turn.position} · {turn.shift.label} ·{" "}
                    {spanish(turn.shift.id)}
                  </strong>
                  <br />
                  {[
                    ...new Set(
                      turn.rows
                        .filter((item) => item.row.production)
                        .map(
                          (item) =>
                            `${item.row.production} ${item.row.model ?? ""}`,
                        ),
                    ),
                  ].join(" · ") || "Producción pendiente"}
                  <br />
                  Contribuyentes {contributors(turn.rows)}
                </span>
                <span>
                  {fmt(turn.stats.mean)} · {turn.stats.official.length}/
                  {turn.stats.expected} cierres · {turn.stats.problematic} malos
                  o críticos
                </span>
              </button>
            </li>
          ))}
        </ul>
        {turns.length > step && (
          <div className="flex gap-2">
            <button
              type="button"
              className={badge}
              disabled={!page}
              onClick={() => setPage(page - 1)}
            >
              Anterior
            </button>
            <button
              type="button"
              className={badge}
              disabled={(page + 1) * step >= turns.length}
              onClick={() => setPage(page + 1)}
            >
              Siguiente
            </button>
          </div>
        )}
      </section>
      {selected && (
        <section className={panel} aria-label="Detalle del turno">
          <h3 className="font-semibold">
            {selected.position} · {selected.name}
            {selected.key !== selected.name && ` · ${spanish(selected.key)}`}
          </h3>
          {chosen.map((change) => (
            <p key={change.at} className="rounded bg-[#fff4cb] p-2">
              Relevo acreditado · {spanish(change.at)} ·{" "}
              {change.before_production} {change.before_model} →{" "}
              {change.after_production} {change.after_model}
            </p>
          ))}
          <HistoryTrend
            report={{
              ...report,
              rows: selected.rows,
              filters: {
                ...report.filters,
                start: selected.rows[0].hour,
                end: selected.rows[selected.rows.length - 1].end,
              },
            }}
            scale="hour"
          />
          <ClosureTable rows={selected.rows} open={open} />
        </section>
      )}
      <Causes report={report} open={open} />
    </div>
  );
}
