import { useMemo, useState } from "react";
import type { SimulationPoint } from "@/services/api";
import {
  clock,
  comparisonGroups,
  hourMs,
  localHour,
  physical,
  spanish,
  type ComparisonGroup,
  type ComparisonRun,
} from "./simulationComparison";

const kinds = ["official", "simulated"] as const;
type Kind = (typeof kinds)[number];
const names = { official: "Oficial", simulated: "Simulado" };
const colors = [
  "#176647",
  "#235894",
  "#905409",
  "#79448b",
  "#aa4735",
  "#3b6871",
  "#606828",
];
const states = [
  ["good", "Bueno", "#176647"],
  ["observed", "Observado", "#9c740c"],
  ["bad", "Malo", "#bc4438"],
  ["critical", "Crítico", "#8e211d"],
] as const;
const components = [
  ["MIA", "MIA"],
  ["DAR", "DAR"],
  ["ZC", "ZC"],
  ["Critico", "AQL crítico"],
  ["Grave", "AQL grave"],
  ["Mayor", "AQL mayor"],
  ["Menor", "AQL menor"],
  ["Leve", "AQL leve"],
] as const;
const decimal = new Intl.NumberFormat("es-ES", { maximumFractionDigits: 2 });
const signed = new Intl.NumberFormat("es-ES", {
  maximumFractionDigits: 2,
  signDisplay: "exceptZero",
});
const score = (row: SimulationPoint, kind: Kind) => row[kind].total_penalty;

function average(
  rows: SimulationPoint[],
  select: (row: SimulationPoint) => number,
) {
  return rows.length
    ? rows.reduce((sum, row) => sum + select(row), 0) / rows.length
    : null;
}
function fmt(value: number | null) {
  return value === null ? "—" : decimal.format(value);
}
function totals(rows: SimulationPoint[]) {
  const official = average(rows, (row) => score(row, "official"));
  const simulated = average(rows, (row) => score(row, "simulated"));
  const difference =
    official === null || simulated === null ? null : simulated - official;
  return {
    official,
    simulated,
    difference,
    percent:
      official && difference !== null ? (100 * difference) / official : null,
  };
}
function sign(value: number | null) {
  return value === null ? "—" : signed.format(value);
}

export function SimulationComparisonResult({ run }: { run: ComparisonRun }) {
  const groups = useMemo(() => comparisonGroups(run), [run]);
  const [joint, setJoint] = useState(false);
  const [elapsed, setElapsed] = useState(!run.interval);
  const [breakdown, setBreakdown] = useState("");
  const okJoint =
    !run.interval &&
    groups.length > 1 &&
    !!groups[0].model &&
    groups.every((group) => group.model === groups[0].model);
  const combined = joint && okJoint;
  const rows = groups.flatMap((group) => group.rows);
  const yMax = Math.max(
    10,
    Math.ceil(
      rows.reduce(
        (max, row) =>
          Math.max(max, score(row, "official"), score(row, "simulated")),
        0,
      ) / 10,
    ) * 10,
  );
  const overall = totals(rows);
  const selected = groups.find((group) => group.key === breakdown);
  const componentRows = (selected?.rows ?? rows).filter(
    (row) => row.components,
  );
  const excluded = groups.reduce((count, group) => count + group.excluded, 0);
  const excludedSlots = groups.reduce(
    (count, group) => count + group.excludedSlots,
    0,
  );
  return (
    <section className="space-y-5 rounded border border-[#cbd8d1] p-4 text-sm">
      <div>
        <h3 className="text-xl font-semibold">Resumen de la comparativa</h3>
        <p title={run.publication}>
          Publicación Gold {run.publication.slice(0, 12)}
        </p>
      </div>
      <div className="grid gap-3 sm:grid-cols-3">
        <p>
          Cierres comparados{" "}
          <strong className="block text-xl">{rows.length}</strong>
        </p>
        <p>
          Penalización media oficial{" "}
          <strong className="block text-xl">{fmt(overall.official)}</strong>
        </p>
        <p>
          Penalización media simulada{" "}
          <strong className="block text-xl">{fmt(overall.simulated)}</strong>
        </p>
      </div>
      {run.interval && excludedSlots > 0 && (
        <p className="rounded bg-[#fff4cb] p-3">
          Se excluyeron {excludedSlots} cierres anteriores al último relevo de
          cada línea, {excluded} con score comparable. El gráfico y las
          estadísticas usan el tramo posterior.
        </p>
      )}
      <div className="flex flex-wrap gap-3">
        {okJoint && (
          <div className="flex gap-2" aria-label="Presentación">
            <button
              type="button"
              aria-pressed={!joint}
              className="rounded border px-3 py-1 aria-pressed:bg-[#176647] aria-pressed:text-white"
              onClick={() => setJoint(false)}
            >
              Gráficos separados
            </button>
            <button
              type="button"
              aria-pressed={joint}
              className="rounded border px-3 py-1 aria-pressed:bg-[#176647] aria-pressed:text-white"
              onClick={() => {
                setJoint(true);
                setElapsed(true);
              }}
            >
              Gráfico conjunto
            </button>
          </div>
        )}
        {!run.interval && (
          <label>
            Eje horizontal{" "}
            <select
              className="rounded border px-2 py-1"
              value={elapsed ? "elapsed" : "date"}
              onChange={(event) => setElapsed(event.target.value === "elapsed")}
            >
              <option value="elapsed">Horas desde el inicio</option>
              <option value="date">Fecha y hora real</option>
            </select>
          </label>
        )}
      </div>
      {combined ? (
        <ComparisonChart
          groups={groups}
          elapsed={elapsed}
          max={yMax}
          combined
        />
      ) : (
        groups.map((group) => (
          <section
            key={group.key}
            className="space-y-2 rounded border border-[#dce5df] p-3"
            aria-label={group.title}
          >
            <div className="flex flex-wrap justify-between gap-2">
              <h4 className="font-semibold">
                {group.title}
                {group.model && ` · ${group.model}`}
              </h4>
              <p>
                {group.rows.length}/{group.expected} cierres ·{" "}
                {fmt(totals(group.rows).official)} →{" "}
                {fmt(totals(group.rows).simulated)}
              </p>
            </div>
            {group.transitions.map((change) => (
              <p
                key={change.at + change.zone}
                className="rounded border border-[#e4c66b] bg-[#fff7da] p-2"
              >
                <strong>
                  {change.kind === "model"
                    ? "Cambio de modelo"
                    : "Cambio de producción"}
                </strong>
                {" · "}
                {spanish(change.at)} · {physical(change.line, change.machine)}.{" "}
                {change.before_production ?? "—"}{" "}
                {change.before_model && `· ${change.before_model}`} →{" "}
                {change.after_production ?? "—"}{" "}
                {change.after_model && `· ${change.after_model}`}
              </p>
            ))}
            <ComparisonChart groups={[group]} elapsed={elapsed} max={yMax} />
          </section>
        ))
      )}
      {run.interval && (
        <p>Amarillo: relevo acreditado · Gris: cierre pendiente o sin datos.</p>
      )}
      <div className="overflow-auto">
        <table className="w-full text-left tabular-nums">
          <caption className="mb-2 text-left font-semibold">
            Resultados por producción o línea
          </caption>
          <thead>
            <tr>
              {[
                "Producción / línea",
                "Cierres y cobertura",
                "Oficial",
                "Simulada",
                "Variación",
                "Variación %",
              ].map((x) => (
                <th key={x}>{x}</th>
              ))}
            </tr>
          </thead>
          <tbody>
            {groups.map((group) => {
              const values = totals(group.rows);
              const coverage = group.expected
                ? fmt((100 * group.rows.length) / group.expected)
                : "—";
              return (
                <tr key={group.key} className="border-t">
                  <th scope="row">{group.title}</th>
                  <td>
                    {group.rows.length}/{group.expected} ({coverage} %)
                    {group.production?.partial_t0 && " · Parcial por T0"}
                    {(group.pending > 0 || group.unavailable > 0) &&
                      ` · ${group.pending} pendientes · ${group.unavailable} no verificables`}
                  </td>
                  <td>{fmt(values.official)}</td>
                  <td>{fmt(values.simulated)}</td>
                  <td>{sign(values.difference)}</td>
                  <td>
                    {values.percent === null
                      ? "—"
                      : `${sign(values.percent)} %`}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      <section className="space-y-3">
        <h4 className="font-semibold">Distribución del semáforo</h4>
        <div className="flex flex-wrap gap-3">
          {states.map(([key, title, color]) => (
            <span key={key} style={{ color }}>
              ● {title}
            </span>
          ))}
        </div>
        {groups
          .filter((group) => group.rows.length)
          .map((group) => (
            <div key={group.key} className="space-y-1">
              <h5 className="font-medium">{group.title}</h5>
              {kinds.map((kind) => (
                <div
                  key={kind}
                  className="grid grid-cols-[5rem_1fr] items-center gap-2"
                >
                  <span>{names[kind]}</span>
                  <div className="flex h-5 overflow-hidden rounded">
                    {states.map(([key, title, color]) => {
                      const count = group.rows.filter(
                        (row) => row[kind].estado_interpretacion === key,
                      ).length;
                      return count ? (
                        <span
                          key={key}
                          title={`${title}: ${count}`}
                          className="text-center text-xs text-white"
                          style={{
                            backgroundColor: color,
                            width: `${(100 * count) / group.rows.length}%`,
                          }}
                        >
                          {count}
                        </span>
                      ) : null;
                    })}
                  </div>
                </div>
              ))}
            </div>
          ))}
        <table className="w-full text-left tabular-nums">
          <caption className="sr-only">
            Distribución consolidada del semáforo
          </caption>
          <thead>
            <tr>
              <th>Clasificación</th>
              <th>Oficial</th>
              <th>Simulada</th>
            </tr>
          </thead>
          <tbody>
            {states.map(([key, title]) => (
              <tr key={key}>
                <th scope="row">{title}</th>
                {kinds.map((kind) => (
                  <td key={kind}>
                    {
                      rows.filter(
                        (row) => row[kind].estado_interpretacion === key,
                      ).length
                    }
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </section>
      <section className="space-y-2">
        <h4 className="font-semibold">Impacto medio por componente</h4>
        <label>
          Desglose{" "}
          <select
            className="rounded border px-2 py-1"
            value={breakdown}
            onChange={(event) => setBreakdown(event.target.value)}
          >
            <option value="">Consolidado</option>
            {groups.map((group) => (
              <option key={group.key} value={group.key}>
                {group.title}
              </option>
            ))}
          </select>
        </label>
        <table className="w-full text-left tabular-nums">
          <thead>
            <tr>
              <th>Componente</th>
              <th>Oficial</th>
              <th>Simulado</th>
              <th>Variación</th>
            </tr>
          </thead>
          <tbody>
            {components.map(([key, title]) => {
              const valid = componentRows.filter(
                (row) =>
                  row.components?.official[key] != null &&
                  row.components?.simulated[key] != null,
              );
              const a = average(valid, (row) => row.components!.official[key]);
              const b = average(valid, (row) => row.components!.simulated[key]);
              return (
                <tr key={key} className="border-t">
                  <th scope="row">{title}</th>
                  <td>{fmt(a)}</td>
                  <td>{fmt(b)}</td>
                  <td>{a === null || b === null ? "—" : sign(b - a)}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </section>
      <p className="text-[#52645e]">
        La variación refleja el efecto de los pesos y umbrales sobre los mismos
        cierres. Una penalización inferior no implica una mejora física de la
        calidad.
      </p>
    </section>
  );
}

function ComparisonChart({
  groups,
  elapsed,
  max,
  combined = false,
}: {
  groups: ComparisonGroup[];
  elapsed: boolean;
  max: number;
  combined?: boolean;
}) {
  const [hidden, setHidden] = useState<Set<string>>(new Set());
  const coord = (group: ComparisonGroup, stamp: number) =>
    elapsed ? Math.max(0, stamp - group.start) : stamp;
  const left = elapsed
    ? 0
    : Math.min(...groups.map((group) => group.plotStart));
  const right = Math.max(
    ...groups.map((group) => coord(group, group.end)),
    left + hourMs,
  );
  const x = (n: number) => 56 + (816 * (n - left)) / (right - left);
  const y = (n: number) => 220 - (192 * n) / max;
  const series = groups.flatMap((group, i) =>
    kinds.map((kind) => ({
      group,
      kind,
      key: `${group.key}:${kind}`,
      title: combined ? `${group.title} · ${names[kind]}` : names[kind],
      color: combined
        ? (colors[i] ?? `hsl(${(i * 137.508) % 360} 58% 36%)`)
        : kind === "official"
          ? colors[0]
          : colors[1],
    })),
  );
  const group = groups[0];
  const lastChange = group.transitions[group.transitions.length - 1];
  const changes = lastChange ? clock(lastChange.at) : -Infinity;
  const gaps: [number, number][] = [];
  if (!combined) {
    const valid = new Set(group.rows.map((row) => clock(row.hour)));
    for (
      let hour =
        Math.floor(Math.max(group.plotStart, changes) / hourMs) * hourMs +
        hourMs;
      hour <= group.end;
      hour += hourMs
    ) {
      if (!valid.has(hour)) {
        const start = Math.max(hour - hourMs, group.plotStart, changes);
        const previous = gaps[gaps.length - 1];
        if (previous?.[1] === start) previous[1] = hour;
        else gaps.push([start, hour]);
      }
    }
  }
  return (
    <figure className="space-y-2">
      <figcaption
        className="flex flex-wrap gap-2"
        aria-label="Leyenda de series"
      >
        {series.map((item) => (
          <button
            key={item.key}
            type="button"
            aria-pressed={!hidden.has(item.key)}
            className="flex items-center gap-1 rounded border px-2 py-1 aria-pressed:border-[#8aa99c] aria-pressed:font-semibold"
            onClick={() =>
              setHidden((previous) => {
                const next = new Set(previous);
                if (next.has(item.key)) next.delete(item.key);
                else next.add(item.key);
                return next;
              })
            }
          >
            <span
              aria-hidden="true"
              style={{
                width: "1.25rem",
                borderTop: `2px ${item.kind === "official" ? "solid" : "dashed"} ${item.color}`,
              }}
            />
            {item.title}
          </button>
        ))}
      </figcaption>
      <svg
        viewBox="0 0 900 252"
        className="w-full"
        role="img"
        aria-label="Penalización oficial y simulada de los cierres comparados"
      >
        {[0, 0.25, 0.5, 0.75, 1].map((factor) => (
          <g key={factor}>
            <line
              x1="56"
              x2="872"
              y1={y(max * factor)}
              y2={y(max * factor)}
              stroke="#dbe4df"
            />
            <text x="49" y={y(max * factor) + 4} textAnchor="end" fontSize="12">
              {fmt(max * factor)}
            </text>
          </g>
        ))}
        {gaps.map(([start, end]) => (
          <rect
            key={start}
            x={x(coord(group, start))}
            y="28"
            width={Math.max(1, x(coord(group, end)) - x(coord(group, start)))}
            height="192"
            fill="#d6dddf"
            opacity=".8"
          >
            <title>Cierre pendiente o sin datos</title>
          </rect>
        ))}
        {!combined &&
          group.transitions.map((change) => (
            <g key={change.at + change.zone}>
              <rect
                x={x(coord(group, clock(change.at))) - 4}
                width="8"
                y="28"
                height="192"
                fill="#e1ae21"
                opacity=".55"
              />
              <title>{spanish(change.at)} · Relevo acreditado</title>
            </g>
          ))}
        {series
          .filter((item) => !hidden.has(item.key))
          .map(({ group: owner, kind, key, color }) => (
            <g key={key} data-series={key}>
              {owner.rows.map((row, i) => {
                const time = clock(
                  (owner.production && row.cutoff) || row.hour,
                );
                const previous = owner.rows[i - 1];
                const xp = x(coord(owner, time)),
                  yp = y(score(row, kind));
                return (
                  <g key={row.result_id}>
                    {previous &&
                      clock(row.hour) - clock(previous.hour) === hourMs &&
                      previous.production === row.production && (
                        <line
                          x1={x(
                            coord(
                              owner,
                              clock(
                                (owner.production && previous.cutoff) ||
                                  previous.hour,
                              ),
                            ),
                          )}
                          y1={y(score(previous, kind))}
                          x2={xp}
                          y2={yp}
                          stroke={color}
                          strokeWidth="2"
                          strokeDasharray={
                            kind === "simulated" ? "5 4" : undefined
                          }
                        />
                      )}
                    <circle cx={xp} cy={yp} r="3" fill={color}>
                      <title>
                        {spanish(row.hour)} · {row.production} ·{" "}
                        {row.cutoff &&
                          row.cutoff !== row.hour &&
                          `Corte efectivo ${spanish(row.cutoff)} · `}
                        {row.model ?? "Modelo sin dato"} ·{" "}
                        {physical(row.line, row.machine)} · Oficial{" "}
                        {fmt(score(row, "official"))} · Simulada{" "}
                        {fmt(score(row, "simulated"))} · Variación{" "}
                        {sign(score(row, "simulated") - score(row, "official"))}
                      </title>
                    </circle>
                  </g>
                );
              })}
            </g>
          ))}
        {[0, 0.25, 0.5, 0.75, 1].map((fraction) => {
          const value = left + fraction * (right - left);
          return (
            <text
              key={fraction}
              x={x(value)}
              y="240"
              textAnchor={
                fraction === 0 ? "start" : fraction === 1 ? "end" : "middle"
              }
              fontSize="12"
            >
              {elapsed ? `${fmt(value / hourMs)} h` : spanish(localHour(value))}
            </text>
          );
        })}
      </svg>
    </figure>
  );
}
