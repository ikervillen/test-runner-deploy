import { useMemo, useState } from "react";
import {
  bucket,
  buckets,
  changesByPeriod,
  fmt,
  groupBy,
  operationalClass,
  roundedAxis,
  shortProduction,
  status,
  summary,
  weightedPeriods,
  type Granularity,
  type HistoryReport,
} from "./historyAnalysis";
import { qualityClass } from "./qualityClasses";
import {
  clock,
  hourMs,
  localHour,
  physical,
  positions,
  spanish,
} from "./simulationComparison";

const seriesColors = [
  "#176647",
  "#315e9d",
  "#8a477d",
  "#a55729",
  "#336c73",
  "#544ba0",
  "#536631",
];
const lineLabel = (label: string) =>
  label === "Mañana" ? "M" : label === "Tarde" ? "T" : "N";

export function evolutionSeries(report: HistoryReport, scale: Granularity) {
  const catalogue = new Map(
    report.productions.map((row) => [row.production, row.model]),
  );
  const modelFor = (id: string, model?: string | null) =>
    model ?? catalogue.get(id) ?? null;
  const scoped = report.rows.filter((item) => item.row.production);
  return [
    ...groupBy(scoped, ({ position, row }) =>
      JSON.stringify([
        position,
        row.production,
        modelFor(row.production, row.model),
      ]),
    ),
  ].map(([key, rows], index) => {
    const { position, row } = rows[0];
    const model = modelFor(row.production, row.model);
    const periods = weightedPeriods(
      [
        ...groupBy(rows, (item) => bucket(item.hour, scale, report.bounds).id),
      ].map(([id, entries]) => ({
        ...bucket(id, scale, report.bounds),
        rows: entries,
      })),
    ).map((period) => ({ ...period, stats: summary(period.rows) }));
    periods.sort((a, b) => a.id.localeCompare(b.id));
    return {
      key,
      position,
      color: seriesColors[index % seriesColors.length],
      label: `${shortProduction(row.production)} · ${model ?? "Modelo pendiente"} · ${position}`,
      periods,
    };
  });
}

export function HistoryProductionEvolution({
  report,
  scale,
}: {
  report: HistoryReport;
  scale: Granularity;
}) {
  const [combined, setCombined] = useState(false);
  const [hidden, setHidden] = useState<Set<string>>(new Set());
  const periods = useMemo(() => buckets(report, scale, []), [report, scale]);
  const indexes = useMemo(
    () => new Map(periods.map((period, i) => [period.id, i])),
    [periods],
  );
  const series = useMemo(() => evolutionSeries(report, scale), [report, scale]);
  const changes = useMemo(
    () => [...changesByPeriod(report, scale).values()].flat(),
    [report, scale],
  );
  const lines: string[] = positions
    .map(([, , position]) => position)
    .filter((line) =>
      report.filters.positions.length
        ? report.filters.positions.includes(line)
        : series.some((item) => item.position === line),
    );
  const axis = roundedAxis(
    series.reduce(
      (max, item) =>
        item.periods.reduce(
          (value, { value: penalty }) => Math.max(value, penalty ?? 0),
          max,
        ),
      0,
    ),
  );
  const width = Math.max(
    760,
    Math.min(2500, 100 + periods.length * (scale === "shift" ? 22 : 14)),
  );
  const left = 51;
  const right = width - 26;
  const top = 14;
  const bottom = 157;
  const slot = (right - left) / Math.max(1, periods.length);
  const x = (index: number) => left + (index + 0.5) * slot;
  const y = (value: number) => bottom - ((bottom - top) * value) / axis.max;
  const days = [
    ...groupBy(
      periods.map((_, i) => i),
      (i) => periods[i].id.slice(0, 10),
    ),
  ];
  const dayStride = Math.max(1, Math.ceil((days.length * 52) / (right - left)));
  const lineGroups = groupBy(series, (item) => item.position);
  const panels = combined
    ? [
        {
          label: "Todas las líneas seleccionadas",
          items: series,
          positions: lines,
        },
      ]
    : lines.map((line) => ({
        label: line,
        items: lineGroups.get(line) ?? [],
        positions: [line],
      }));
  const toggle = (key: string) =>
    setHidden((previous) => {
      const next = new Set(previous);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });

  return (
    <div className="space-y-3">
      <div
        className="flex flex-wrap gap-2"
        aria-label="Presentación de la evolución"
      >
        {[
          [false, "Gráficos por línea"],
          [true, "Gráfico conjunto"],
        ].map(([value, label]) => (
          <button
            key={String(label)}
            type="button"
            aria-pressed={combined === value}
            className="rounded border border-[#afc3b9] px-3 py-1 text-sm aria-pressed:bg-[#176647] aria-pressed:text-white"
            onClick={() => setCombined(value === true)}
          >
            {label}
          </button>
        ))}
      </div>
      {series.length > 0 && (
        <div
          className="flex flex-wrap gap-1"
          aria-label="Leyenda por producción"
        >
          {series.map((item) => (
            <button
              key={item.key}
              type="button"
              aria-pressed={!hidden.has(item.key)}
              className="rounded border border-[#d6e1d9] px-2 py-1 text-xs aria-pressed:font-semibold aria-[pressed=false]:opacity-50"
              onClick={() => toggle(item.key)}
            >
              <span style={{ color: item.color }} aria-hidden="true">
                ━{" "}
              </span>
              {item.label}
            </button>
          ))}
        </div>
      )}
      {!panels.length && (
        <p className="text-sm">
          No hay producciones en el intervalo seleccionado.
        </p>
      )}
      {panels.map((panel) => (
        <section
          key={panel.label}
          aria-label={`Evolución ${panel.label}`}
          className="space-y-1"
        >
          <h4 className="font-semibold">{panel.label}</h4>
          <div className="overflow-x-auto">
            <svg
              viewBox={`0 0 ${width} 202`}
              className="w-full"
              style={{ minWidth: width }}
              role="img"
              aria-label={`Penalización ponderada por duración · ${panel.label}`}
            >
              {days.map(([day, slots], index) => (
                <g key={day}>
                  <rect
                    x={left + slots[0] * slot}
                    y={top}
                    width={slots.length * slot}
                    height={bottom - top}
                    fill={index % 2 ? "#f2f6f3" : "#fafcfb"}
                  />
                  {index % dayStride === 0 && (
                    <text
                      x={left + (slots[0] + slots.length / 2) * slot}
                      y="194"
                      textAnchor="middle"
                      fontSize="11"
                      fontWeight="600"
                    >
                      {spanish(day).slice(0, 5)}
                    </text>
                  )}
                </g>
              ))}
              {axis.ticks.map((value) => (
                <g key={value}>
                  <line
                    x1={left}
                    x2={right}
                    y1={y(value)}
                    y2={y(value)}
                    stroke="#d7e1da"
                  />
                  <text
                    x={left - 8}
                    y={y(value) + 4}
                    textAnchor="end"
                    fontSize="11"
                  >
                    {fmt(value)}
                  </text>
                </g>
              ))}
              {scale === "shift" &&
                slot >= 16 &&
                periods.map((period, i) => (
                  <text
                    key={period.id}
                    x={x(i)}
                    y="175"
                    textAnchor="middle"
                    fontSize="10"
                  >
                    <title>{period.label}</title>
                    {lineLabel(period.label)}
                  </text>
                ))}
              {changes
                .filter((change) =>
                  panel.positions.includes(
                    physical(change.line, change.machine),
                  ),
                )
                .map((change, i) => {
                  const index = indexes.get(
                    bucket(change.at, scale, report.bounds).id,
                  );
                  if (index === undefined) return null;
                  const period = periods[index];
                  const at =
                    left +
                    (index +
                      (clock(change.at) - clock(period.id)) /
                        (period.size * hourMs)) *
                      slot;
                  return (
                    <line
                      key={i}
                      x1={at}
                      x2={at}
                      y1={top}
                      y2={bottom}
                      stroke="#ad7911"
                      strokeDasharray="4 3"
                    >
                      <title>
                        {spanish(change.at)} ·{" "}
                        {physical(change.line, change.machine)} · {change.zone}{" "}
                        · {change.before_model} → {change.after_model}
                      </title>
                    </line>
                  );
                })}
              {panel.items
                .filter((item) => !hidden.has(item.key))
                .map((item) => {
                  let prior = -2;
                  const track: string[] = [];
                  const points = item.periods.flatMap((period) => {
                    const index = indexes.get(period.id);
                    if (index === undefined || period.value === null) return [];
                    const cx = x(index),
                      cy = y(period.value);
                    track.push(`${index === prior + 1 ? "L" : "M"}${cx},${cy}`);
                    prior = index;
                    const severity = qualityClass(
                      operationalClass(period.stats),
                    );
                    const partial =
                      period.stats.pending > 0 ||
                      period.stats.duration < period.size;
                    const end = localHour(
                      clock(period.id) + period.size * hourMs,
                    );
                    const text = [
                      spanish(period.id) + "–" + spanish(end),
                      scale === "shift" ? period.label : "",
                      item.label,
                      `${fmt(period.value)} puntos ponderados`,
                      severity?.name ?? "Sin clasificación",
                      `Cobertura ${period.stats.official.length}/${period.stats.expected} · ${fmt(period.stats.duration)} h acreditadas`,
                      partial ? "Parcial" : "",
                      ...status.map(
                        ([id, name]) =>
                          `${name} ${period.stats.distribution[id]}`,
                      ),
                    ]
                      .filter(Boolean)
                      .join(" · ");
                    return [
                      <circle
                        key={period.id}
                        cx={cx}
                        cy={cy}
                        r="4"
                        fill={severity?.color ?? "#687872"}
                        stroke={partial ? "#32453c" : "#fff"}
                        strokeWidth="1.1"
                      >
                        <title>{text}</title>
                      </circle>,
                    ];
                  });
                  return (
                    <g key={item.key} data-series={item.label}>
                      <path
                        d={track.join(" ")}
                        fill="none"
                        stroke={item.color}
                        strokeWidth="2"
                      />
                      {points}
                    </g>
                  );
                })}
            </svg>
          </div>
          {!panel.items.some((item) =>
            item.periods.some((period) => period.value !== null),
          ) && (
            <p className="text-sm text-[#52645e]">
              Sin cierres acreditados en esta línea e intervalo.
            </p>
          )}
        </section>
      ))}
      <div className="flex flex-wrap gap-3 text-xs">
        {status.map(([id, name, color]) => (
          <span key={id} style={{ color }}>
            ● {name}
          </span>
        ))}
        <span>┆ Cambio acreditado</span>
        <span>◌ Cobertura parcial</span>
      </div>
      <p className="text-xs text-[#52645e]">
        M: mañana · T: tarde · N: noche. Misma escala en todas las líneas.
        Penalización ponderada por duración y color por máxima gravedad
        acreditada del intervalo.
      </p>
    </div>
  );
}
