import { useMemo, useState } from "react";
import { HistoryQualityMap } from "./HistoryQualityMap";
import { qualityClass } from "./qualityClasses";
import { HourlyDetails } from "./HourlyDetails";
import {
  clock,
  hourMs,
  localHour,
  physical,
  spanish,
} from "./simulationComparison";
import {
  bucket,
  buckets,
  changesByPeriod,
  operationalClass,
  productionLabels,
  closed,
  fmt,
  groupBy,
  parts,
  percent,
  status,
  summary,
  type Closure,
  type Granularity,
  type HistoryReport,
} from "./historyAnalysis";

const table =
  "w-full whitespace-nowrap text-left text-sm tabular-nums [&_td]:p-2 [&_th]:p-2 [&_tbody_tr]:border-t";
const panel = "space-y-3 rounded border border-[#d6e1d9] bg-white p-4";
const ghost =
  "rounded border border-[#afc3b9] px-3 py-1 text-sm aria-pressed:bg-[#176647] aria-pressed:text-white";
const classifications = new Map<string, { name: string; color: string }>(
  status.map(([key, name, color]) => [key, { name, color }]),
);
const dates = (stamp: string) => spanish(stamp).slice(0, 10);
const phase = (value: string) =>
  ({
    complete: "Completo",
    partial: "Parcial",
    pending: "Pendiente",
    unavailable: "No disponible",
    withdrawn: "Retirado",
  })[value] ?? "No disponible";
export type OpenClosure = (row: Closure, component?: string) => void;

export function GranularityControl({
  value,
  change,
}: {
  value: Granularity;
  change: (value: Granularity) => void;
}) {
  return (
    <div className="flex flex-wrap gap-2" aria-label="Agrupación temporal">
      {(["hour", "shift", "day"] as const).map((key) => (
        <button
          key={key}
          type="button"
          className={ghost}
          aria-pressed={key === value}
          onClick={() => change(key)}
        >
          {key === "hour"
            ? "Por hora"
            : key === "shift"
              ? "Por turno"
              : "Por día"}
        </button>
      ))}
    </div>
  );
}

export function HistoryTrend({
  report,
  scale,
  elapsed,
  showShifts = false,
}: {
  report: HistoryReport;
  scale: Granularity;
  elapsed?: string;
  showShifts?: boolean;
}) {
  const [visible, setVisible] = useState(true);
  const periods = useMemo(
    () =>
      buckets(report, scale).map((period) => ({
        ...period,
        stats: summary(period.rows),
      })),
    [report, scale],
  );
  const changes = useMemo(
    () => changesByPeriod(report, scale),
    [report, scale],
  );
  const max = Math.max(
    10,
    Math.ceil(
      periods.reduce(
        (value, { stats }) =>
          Math.max(value, (scale === "hour" ? stats.worst : stats.mean) ?? 0),
        0,
      ) / 10,
    ) * 10,
  );
  const x = (n: number) => 56 + (812 * n) / Math.max(1, periods.length - 1);
  const y = (n: number) => 198 - (170 * n) / max;
  let previous = false;
  const path = periods
    .map(({ stats }, i) => {
      const current = stats.mean !== null;
      const coordinate = current
        ? `${previous ? "L" : "M"}${x(i)},${y(stats.mean!)}`
        : "";
      previous = current;
      return coordinate;
    })
    .join(" ");
  const jump = Math.max(1, Math.ceil(periods.length / 9));
  return (
    <div className="space-y-2">
      <button
        type="button"
        className={ghost}
        aria-pressed={visible}
        onClick={() => setVisible(!visible)}
      >
        Penalización media
      </button>
      <svg
        viewBox="0 0 900 231"
        role="img"
        aria-label="Evolución de la penalización media oficial"
        className="w-full"
      >
        {showShifts &&
          scale === "hour" &&
          periods.map((period, i) => {
            const shift = bucket(period.id, "shift", report.bounds);
            const first =
              i === 0 ||
              bucket(periods[i - 1].id, "shift", report.bounds).id !== shift.id;
            return first ? (
              <rect
                key={period.id}
                x={x(i)}
                y="28"
                width={Math.min(868 - x(i), x(i + shift.size) - x(i))}
                height="170"
                fill={
                  shift.label === "Tarde"
                    ? "#f5f8f6"
                    : shift.label === "Noche"
                      ? "#e8efeb"
                      : "#f1f5f2"
                }
              >
                <title>{shift.label}</title>
              </rect>
            ) : null;
          })}
        {[0, 0.25, 0.5, 0.75, 1].map((factor) => (
          <g key={factor}>
            <line
              x1="56"
              x2="868"
              y1={y(max * factor)}
              y2={y(max * factor)}
              stroke="#d7e1da"
            />
            <text x="49" y={y(max * factor) + 4} textAnchor="end" fontSize="12">
              {fmt(max * factor)}
            </text>
          </g>
        ))}
        {visible && (
          <path d={path} fill="none" stroke="#176647" strokeWidth="2" />
        )}
        {periods.map((period, i) => {
          const points =
            scale === "hour"
              ? period.stats.official.map((item) => ({
                  key: item.row.result_id ?? item.row.production,
                  value: item.row.total_penalty!,
                  appearance: qualityClass(item.row.classification),
                  names: productionLabels([item]).join(" / "),
                  position: item.position,
                }))
              : period.stats.mean === null
                ? []
                : [
                    {
                      key: period.id,
                      value: period.stats.mean,
                      appearance: qualityClass(operationalClass(period.stats)),
                      names: productionLabels(period.rows).join(" / "),
                      position: "",
                    },
                  ];
          const shift = bucket(period.id, "shift", report.bounds);
          const end = localHour(clock(period.id) + period.size * hourMs);
          const clipped =
            clock(period.id) <
              Math.max(clock(report.bounds.t0), clock(report.filters.start)) ||
            clock(end) > clock(report.filters.end);
          const partial = clipped || period.stats.pending > 0;
          const handovers = changes.get(period.id) ?? [];
          const when = `${spanish(period.id)}–${spanish(end)}${scale === "day" ? "" : ` · Turno ${shift.label}`}`;
          const distribution = status
            .map(([key, name]) => `${name} ${period.stats.distribution[key]}`)
            .join(" · ");
          const coverage = `Cobertura ${period.stats.official.length}/${period.stats.expected}${partial ? " · Cobertura parcial" : ""}`;
          return (
            <g key={period.id}>
              {handovers.length > 0 && (
                <line
                  x1={x(i)}
                  x2={x(i)}
                  y1="28"
                  y2="198"
                  stroke="#ad7911"
                  strokeDasharray="4 3"
                >
                  <title>
                    {handovers
                      .map((change) =>
                        [
                          spanish(change.at),
                          physical(change.line, change.machine),
                          change.zone,
                          change.before_model,
                          "→",
                          change.after_model,
                        ]
                          .filter(Boolean)
                          .join(" "),
                      )
                      .join(" / ")}
                  </title>
                </line>
              )}
              {visible && !points.length && (
                <path
                  d={`M${x(i) - 3},198h6`}
                  stroke={partial ? "#687872" : "#a8b2ae"}
                  strokeWidth="3"
                >
                  <title>
                    {when} ·{" "}
                    {period.stats.pending
                      ? "Cierre parcial o pendiente"
                      : "Sin datos acreditados"}{" "}
                    · {coverage}
                  </title>
                </path>
              )}
              {visible &&
                points.map((point, index) => {
                  const spacing = Math.min(
                    7,
                    812 /
                      Math.max(1, periods.length) /
                      Math.max(1, points.length),
                  );
                  const offset = (index - (points.length - 1) / 2) * spacing;
                  return (
                    <circle
                      key={point.key}
                      cx={x(i) + offset}
                      cy={y(point.value)}
                      r={partial ? 4.5 : 3.5}
                      fill={point.appearance?.color ?? "#687872"}
                      stroke={partial ? "#31413b" : "white"}
                      strokeWidth="1.2"
                      strokeDasharray={partial ? "2 1" : undefined}
                    >
                      <title>
                        {[
                          when,
                          point.position,
                          point.names,
                          `${fmt(point.value)} puntos`,
                          point.appearance?.name ?? "Sin clasificación",
                          distribution,
                          coverage,
                        ]
                          .filter(Boolean)
                          .join(" · ")}
                      </title>
                    </circle>
                  );
                })}
              {(i % jump === 0 || i === periods.length - 1) && (
                <text
                  x={x(i)}
                  y="221"
                  textAnchor={
                    i === 0
                      ? "start"
                      : i === periods.length - 1
                        ? "end"
                        : "middle"
                  }
                  fontSize="11"
                >
                  {elapsed
                    ? `${fmt(Math.max(0, clock(period.id) - clock(elapsed)) / hourMs)} h`
                    : scale === "day"
                      ? dates(period.id).slice(0, 5)
                      : `${dates(period.id).slice(0, 5)} ${period.id.slice(11, 16)}`}
                </text>
              )}
            </g>
          );
        })}
      </svg>
      <div className="flex flex-wrap gap-x-3 gap-y-1 text-xs text-[#52645e]">
        {status.map(([id, name, color]) => (
          <span key={id} style={{ color }}>
            ● {name}
          </span>
        ))}
        <span>◌ Cobertura parcial</span>
        <span>— Sin resultado acreditado</span>
        <span>┆ Relevo acreditado</span>
      </div>
      {scale !== "hour" && (
        <p className="text-xs text-[#52645e]">
          Color por máxima gravedad acreditada del{" "}
          {scale === "day" ? "día" : "turno"}. La altura representa la media de
          penalización.
        </p>
      )}
    </div>
  );
}

export function Distribution({ rows }: { rows: Closure[] }) {
  const stats = summary(rows);
  return (
    <section className={panel}>
      <h3 className="font-semibold">
        Distribución de clasificaciones oficiales
      </h3>
      <div className="flex h-6 overflow-hidden rounded bg-[#edf1ef]">
        {status.map(([id, name, color]) => {
          const count = stats.distribution[id];
          return count ? (
            <span
              key={id}
              title={`${name}: ${count}`}
              style={{
                backgroundColor: color,
                width: `${(100 * count) / stats.official.length}%`,
              }}
              className="text-center text-sm font-semibold text-white"
            >
              {count}
            </span>
          ) : null;
        })}
      </div>
      <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
        {status.map(([id, name, color]) => (
          <p key={id}>
            <span style={{ color }}>●</span> {name}{" "}
            <strong>{stats.distribution[id]}</strong> ·{" "}
            {percent(stats.distribution[id], stats.official.length)}
          </p>
        ))}
      </div>
    </section>
  );
}

export function ClosureTable({
  rows,
  open,
}: {
  rows: Closure[];
  open: OpenClosure;
}) {
  const [page, setPage] = useState(0);
  const batch = 48;
  if (!rows.length)
    return (
      <p className="text-sm text-[#52645e]">
        No hay cierres acreditados ni estados registrados para esta selección.
      </p>
    );
  const cursor = Math.min(page, Math.ceil(rows.length / batch) - 1);
  return (
    <div className="space-y-2 overflow-auto">
      <table className={table}>
        <thead>
          <tr>
            {[
              "Cierre",
              "Línea",
              "Producción / modelo",
              ...parts.map(([, title]) => title),
              "Total",
              "Estado",
              "Versión",
              "Detalle",
            ].map((title) => (
              <th key={title}>{title}</th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows
            .slice(cursor * batch, (cursor + 1) * batch)
            .map(({ row, ...item }) => (
              <tr
                key={
                  row.result_id ??
                  `${item.hour}:${item.position}:${row.production}`
                }
              >
                <th scope="row">{spanish(item.end)}</th>
                <td>{item.position}</td>
                <td>
                  {row.production || "—"} {row.model && `· ${row.model}`}
                </td>
                {parts.map(([key]) => (
                  <td key={key}>{fmt(row.contributions[key])}</td>
                ))}
                <td>
                  {closed({ ...item, row }) ? fmt(row.total_penalty) : "—"}
                </td>
                <td title={row.reason ?? undefined}>
                  {phase(row.state)}
                  {row.classification && closed({ ...item, row })
                    ? ` · ${classifications.get(row.classification)?.name ?? "Sin clasificación"}`
                    : ""}
                </td>
                <td>{row.configuration_version?.slice(0, 8) ?? "—"}</td>
                <td>
                  {row.result_id && row.state !== "withdrawn" && (
                    <button
                      className="underline"
                      type="button"
                      onClick={() => open({ ...item, row })}
                    >
                      Ver detalle
                    </button>
                  )}
                </td>
              </tr>
            ))}
        </tbody>
      </table>
      {rows.length > batch && (
        <div className="flex items-center gap-2">
          <button
            type="button"
            disabled={cursor === 0}
            className={ghost}
            onClick={() => setPage(cursor - 1)}
          >
            Anterior
          </button>
          <span>
            {cursor + 1} / {Math.ceil(rows.length / batch)}
          </span>
          <button
            type="button"
            disabled={(cursor + 1) * batch >= rows.length}
            className={ghost}
            onClick={() => setPage(cursor + 1)}
          >
            Siguiente
          </button>
        </div>
      )}
    </div>
  );
}

export function OfficialDetail({
  selected,
  publication,
  close,
}: {
  selected: { closure: Closure; component?: string };
  publication: string;
  close: () => void;
}) {
  return (
    <section className={panel} aria-label="Detalle oficial del cierre">
      <div className="flex items-center justify-between gap-2">
        <h3 className="font-semibold">
          {selected.closure.position} · {spanish(selected.closure.end)} ·{" "}
          {selected.closure.row.production}
        </h3>
        <button type="button" className={ghost} onClick={close}>
          Cerrar detalle
        </button>
      </div>
      <HourlyDetails
        row={selected.closure.row}
        component={selected.component}
        kind="archive"
        publication={publication}
      />
    </section>
  );
}

export function Causes({
  report,
  open,
}: {
  report: HistoryReport;
  open: OpenClosure;
}) {
  const [component, setComponent] = useState("MIA");
  const [dimension, setDimension] = useState("line");
  const stats = summary(report.rows);
  const components = [...stats.contributions].sort((a, b) => b.sum - a.sum);
  const total = components.reduce((sum, item) => sum + item.sum, 0);
  let stop = 0;
  const colors = [
    "#176647",
    "#3778a4",
    "#bc8e15",
    "#ba5449",
    "#627f75",
    "#526682",
    "#714b7b",
    "#96a47c",
  ];
  const gradient = components
    .map((item, i) => {
      const start = stop;
      stop += total ? (item.sum * 100) / total : 0;
      return `${colors[i]} ${start}% ${stop}%`;
    })
    .join(",");
  const grouped = [
    ...groupBy(stats.official, (item) => {
      if (dimension === "production")
        return item.row.production || "Sin producción acreditada";
      if (dimension === "model") return item.row.model || "Modelo pendiente";
      if (dimension === "segment") return item.segment || "Segmento pendiente";
      if (dimension === "shift")
        return bucket(item.hour, "shift", report.bounds).label;
      return item.position;
    }),
  ]
    .flatMap(([name, rows]) => {
      const valid = rows
        .filter((item) => item.row.contributions[component] != null)
        .sort(
          (a, b) =>
            b.row.contributions[component]! - a.row.contributions[component]!,
        );
      return valid.length
        ? [
            {
              name,
              count: valid.length,
              row: valid[0],
              value:
                valid.reduce(
                  (sum, item) => sum + item.row.contributions[component]!,
                  0,
                ) / valid.length,
            },
          ]
        : [];
    })
    .sort((a, b) => b.value - a.value);
  const detail =
    component === "MIA"
      ? "MIA"
      : component === "DAR"
        ? "DAR"
        : component === "ZC"
          ? "Rendimiento ZC"
          : "AQL";
  return (
    <section className={panel}>
      <h3 className="font-semibold">
        Principales contribuyentes a la penalización
      </h3>
      <div className="grid items-center gap-4 sm:grid-cols-[7rem_1fr]">
        <div
          className="mx-auto grid size-24 place-items-center rounded-full"
          aria-hidden="true"
          style={{
            background: total ? `conic-gradient(${gradient})` : "#edf1ef",
          }}
        >
          <span className="grid size-16 place-items-center rounded-full bg-white text-xs font-semibold">
            {components[0]?.sum ? percent(components[0].sum, total) : "—"}
          </span>
        </div>
        <ul className="grid gap-1 text-sm sm:grid-cols-2">
          {components.map((item, i) => (
            <li key={item.key}>
              <span style={{ color: colors[i] }}>●</span> {item.title} ·{" "}
              {percent(item.sum, total)} · media {fmt(item.mean)}
            </li>
          ))}
        </ul>
      </div>
      <div className="flex flex-wrap gap-2 text-sm">
        <label>
          Componente{" "}
          <select
            className={ghost}
            value={component}
            onChange={(event) => setComponent(event.target.value)}
          >
            {parts.map(([key, title]) => (
              <option key={key} value={key}>
                {title}
              </option>
            ))}
          </select>
        </label>
        <label>
          Desglosar por{" "}
          <select
            className={ghost}
            value={dimension}
            onChange={(event) => setDimension(event.target.value)}
          >
            <option value="line">Línea</option>
            <option value="production">Producción</option>
            <option value="model">Modelo</option>
            <option value="segment">Segmento</option>
            <option value="shift">Turno</option>
          </select>
        </label>
      </div>
      <div className="max-h-80 overflow-auto">
        <table className={table}>
          <thead>
            <tr>
              <th>Grupo</th>
              <th>Cierres</th>
              <th>Contribución media</th>
              <th>Mayor contribución del grupo</th>
            </tr>
          </thead>
          <tbody>
            {grouped.map((item) => (
              <tr key={item.name}>
                <th scope="row">{item.name}</th>
                <td>{item.count}</td>
                <td>{fmt(item.value)}</td>
                <td>
                  <button
                    type="button"
                    className="underline"
                    onClick={() => open(item.row, detail)}
                  >
                    {spanish(item.row.end)} · {item.row.position}
                  </button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p className="text-sm text-[#52645e]">
        Las contribuciones explican el valor de la penalización. La causa física
        exige evidencia del defecto.
      </p>
    </section>
  );
}

export function Overview({
  report,
  scale,
  change,
  open,
}: {
  report: HistoryReport;
  scale: Granularity;
  change: (scale: Granularity) => void;
  open: OpenClosure;
}) {
  const stats = summary(report.rows);
  const [line, setLine] = useState("");
  const versions = new Set(
    stats.official.flatMap((item) =>
      item.row.configuration_version ? [item.row.configuration_version] : [],
    ),
  );
  const ranking = [...groupBy(report.rows, (row) => row.position)]
    .map(([key, rows]) => [key, summary(rows)] as const)
    .filter(([, value]) => value.mean !== null)
    .sort((a, b) => b[1].mean! - a[1].mean!);
  const top = ranking[0]?.[1].mean || 1;
  return (
    <div className="space-y-4">
      <section className={panel}>
        <h2 className="text-lg font-semibold">Resumen de calidad de planta</h2>
        <div className="grid grid-cols-2 gap-2 text-sm lg:grid-cols-5">
          {[
            [
              "Producciones analizadas",
              new Set(
                report.rows.map((item) => item.row.production).filter(Boolean),
              ).size,
              "",
            ],
            [
              "Penalización media",
              fmt(stats.mean),
              "Media de cierres oficiales",
            ],
            [
              "Cierres acreditados",
              stats.official.length,
              `${percent(stats.official.length, stats.expected)} de cobertura`,
            ],
            [
              "Malos o críticos",
              stats.problematic,
              percent(stats.problematic, stats.official.length),
            ],
            [
              "Pendientes o no disponibles",
              stats.pending,
              "Incluye parciales y retirados",
            ],
          ].map(([label, value, note]) => (
            <div key={label} className="rounded border border-[#d6e1d9] p-2">
              <p>{label}</p>
              <strong className="block text-xl">{value}</strong>
              {note && <span>{note}</span>}
            </div>
          ))}
        </div>
        {!!versions.size && (
          <p className="text-xs">
            Configuraciones acreditadas:{" "}
            {[...versions].map((value) => value.slice(0, 8)).join(", ")}
          </p>
        )}
        <GranularityControl value={scale} change={change} />
        <HistoryTrend report={report} scale={scale} />
      </section>
      <Distribution rows={report.rows} />
      <section className={panel}>
        <h3 className="font-semibold">
          Ranking de líneas por penalización media
        </h3>
        {ranking.map(([key, value]) => (
          <button
            key={key}
            type="button"
            onClick={() => setLine(line === key ? "" : key)}
            aria-pressed={line === key}
            className="grid w-full grid-cols-[4rem_1fr_16rem] items-center gap-2 text-left text-sm"
            title="Ver la línea en el mapa"
          >
            <strong>{key}</strong>
            <span
              className="h-3 rounded bg-[#176647]"
              style={{ width: `${(100 * value.mean!) / top}%` }}
            />
            <span>
              {fmt(value.mean)} · {value.official.length}/{value.expected}{" "}
              cierres · {percent(value.problematic, value.official.length)}{" "}
              malos/críticos
            </span>
          </button>
        ))}
      </section>
      <HistoryQualityMap
        key={`${report.publication}:${line}:${report.filters.start}:${report.filters.end}`}
        report={report}
        open={open}
        initialLine={line}
      />
      <Causes report={report} open={open} />
    </div>
  );
}
