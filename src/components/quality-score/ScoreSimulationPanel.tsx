import { useState } from "react";
import {
  api,
  type SimulationFilters,
  type SimulationPage,
  type SimulationPoint,
} from "@/services/api";

const scale = new Intl.NumberFormat("es-ES", { maximumFractionDigits: 2 });
const signed = new Intl.NumberFormat("es-ES", {
  maximumFractionDigits: 2,
  signDisplay: "exceptZero",
});
const statuses = [
  ["good", "Bueno", "#157054"],
  ["observed", "Observado", "#9c740c"],
  ["bad", "Malo", "#bc4438"],
  ["critical", "Crítico", "#a82824"],
] as const;
const positions = [
  ["AV21", 4, "AV21"],
  ["AV22", 5, "AV22"],
  ["AV23", 6, "AV23"],
  ["AV31", 7, "AV31A"],
  ["AV31", 8, "AV31B"],
  ["AV32", 9, "AV32A"],
  ["AV32", 10, "AV32B"],
] as const;
const positionLabel = (row: SimulationPoint) =>
  positions.find(
    ([line, machine]) =>
      line.toLowerCase() === row.line.toLowerCase() && machine === row.machine,
  )?.[2] ?? [row.line, row.machine].filter(Boolean).join(" / ");
const stamp = (value: string) => value.slice(0, 16).replace("T", " ");
const total = (row: SimulationPoint, kind: "official" | "simulated") =>
  row[kind].total_penalty;
const average = (rows: SimulationPoint[], kind: "official" | "simulated") =>
  rows.reduce((sum, row) => sum + total(row, kind), 0) / rows.length;

export function SimulationPanel({
  changes,
  editVersion,
  historyUntil,
  perform,
  busy,
  inputStyle,
  buttonStyle,
}: {
  changes: () => Record<string, number>;
  editVersion: string;
  historyUntil?: string;
  perform: (action: () => Promise<void>) => Promise<void>;
  busy: boolean;
  inputStyle: string;
  buttonStyle: string;
}) {
  const [values, setValues] = useState({
    start: "",
    end: "",
    line: "",
    machine: "",
    model: "",
    production: "",
  });
  const end = values.end || historyUntil?.slice(0, 16) || "";
  const [report, setReport] = useState<{
    page: SimulationPage;
    version: string;
  } | null>(null);
  const reportVersion = JSON.stringify([editVersion, end]);
  const page = report?.version === reportVersion ? report.page : null;
  const visiblePositions = positions.filter(
    ([line]) => !values.line || line === values.line,
  );

  function edit(field: keyof typeof values, value: string) {
    setValues((before) => ({
      ...before,
      [field]: value,
      ...(field === "line" ? { machine: "" } : {}),
    }));
    setReport(null);
  }

  function run(append: boolean) {
    void perform(async () => {
      const current = append ? page : null;
      const filters: SimulationFilters = {
        start: values.start,
        end,
        line: values.line || null,
        machine: Number(values.machine) || null,
        model: values.model.trim() || null,
        production: values.production.trim() || null,
      };
      try {
        const next = await api.simulateScoreRange(
          filters,
          changes(),
          current?.publication ?? null,
          current?.next_offset ?? 0,
        );
        setReport({
          version: reportVersion,
          page: current
            ? {
                ...next,
                results: [...current.results, ...next.results],
                unavailable: current.unavailable + next.unavailable,
              }
            : next,
        });
      } catch (error) {
        setReport(null);
        throw error;
      }
    });
  }

  return (
    <form
      className="space-y-4 rounded border border-[#cbd8d1] p-4"
      onSubmit={(event) => {
        event.preventDefault();
        run(false);
      }}
    >
      <h2 className="text-xl font-semibold">Simulación histórica</h2>
      <p className="text-sm">
        Compara hasta siete días en hora de planta. Los campos editados se
        aplican sobre la configuración original de cada cierre acreditado.
      </p>
      <fieldset disabled={busy} className="grid gap-3 text-sm sm:grid-cols-3">
        <label>
          Desde
          <input
            type="datetime-local"
            step={3600}
            required
            className={inputStyle}
            value={values.start}
            max={end || undefined}
            onChange={(event) => edit("start", event.target.value)}
          />
        </label>
        <label>
          Hasta
          <input
            type="datetime-local"
            step={3600}
            required
            className={inputStyle}
            value={end}
            max={historyUntil?.slice(0, 16)}
            onChange={(event) => edit("end", event.target.value)}
          />
        </label>
        <label>
          Línea
          <select
            className={inputStyle}
            value={values.line}
            onChange={(event) => edit("line", event.target.value)}
          >
            <option value="">Todas</option>
            {[...new Set(positions.map(([line]) => line))].map((line) => (
              <option key={line}>{line}</option>
            ))}
          </select>
        </label>
        <label>
          Posición
          <select
            className={inputStyle}
            value={values.machine}
            onChange={(event) => edit("machine", event.target.value)}
          >
            <option value="">Todas</option>
            {visiblePositions.map(([, machine, label]) => (
              <option key={machine} value={machine}>
                {label}
              </option>
            ))}
          </select>
        </label>
        <label>
          Código de modelo
          <input
            className={inputStyle}
            maxLength={120}
            value={values.model}
            onChange={(event) => edit("model", event.target.value)}
          />
        </label>
        <label>
          Identificador de producción
          <input
            className={inputStyle}
            maxLength={256}
            value={values.production}
            onChange={(event) => edit("production", event.target.value)}
          />
        </label>
      </fieldset>
      <div className="flex flex-wrap gap-2">
        <button type="submit" className={buttonStyle} disabled={busy}>
          Simular intervalo
        </button>
        {page?.next_offset != null && (
          <button
            type="button"
            className={buttonStyle}
            disabled={busy}
            onClick={() => run(true)}
          >
            Añadir siguientes cierres
          </button>
        )}
      </div>
      {page && <SimulationResults page={page} />}
    </form>
  );
}

function SimulationResults({ page }: { page: SimulationPage }) {
  const byPosition = new Map<string, SimulationPoint[]>();
  const byHour = new Map<string, SimulationPoint[]>();
  for (const row of page.results) {
    const position = positionLabel(row);
    byPosition.set(position, [...(byPosition.get(position) ?? []), row]);
    byHour.set(row.hour, [...(byHour.get(row.hour) ?? []), row]);
  }
  const rows = page.results;
  return (
    <div className="space-y-4 text-sm">
      <p role="status">
        {rows.length} de {page.complete} cierres completos comparados ·{" "}
        {page.incomplete} incompletos
        {page.unavailable > 0 &&
          ` · ${page.unavailable} con bases no verificables`}
      </p>
      {rows.length > 0 && (
        <>
          <p>
            Variación media de penalización{" "}
            <strong>
              {signed.format(
                average(rows, "simulated") - average(rows, "official"),
              )}
            </strong>
          </p>
          <Trend byHour={byHour} />
          <div className="grid gap-5 lg:grid-cols-2">
            <div className="overflow-auto">
              <table className="w-full text-left tabular-nums">
                <caption className="mb-1 text-left font-semibold">
                  Distribución del semáforo
                </caption>
                <thead>
                  <tr>
                    <th>Clasificación</th>
                    <th>Oficial</th>
                    <th>Simulada</th>
                    <th>Variación</th>
                  </tr>
                </thead>
                <tbody>
                  {statuses.map(([key, label, color]) => {
                    const before = rows.filter(
                      (row) => row.official.estado_interpretacion === key,
                    ).length;
                    const after = rows.filter(
                      (row) => row.simulated.estado_interpretacion === key,
                    ).length;
                    return (
                      <tr key={key}>
                        <th scope="row" style={{ color }}>
                          {label}
                        </th>
                        <td>{before}</td>
                        <td>{after}</td>
                        <td>{signed.format(after - before)}</td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
            <div className="overflow-auto">
              <table className="w-full text-left tabular-nums">
                <caption className="mb-1 text-left font-semibold">
                  Penalización media por línea y posición
                </caption>
                <thead>
                  <tr>
                    <th>Posición</th>
                    <th>Cierres</th>
                    <th>Oficial</th>
                    <th>Simulada</th>
                    <th>Variación</th>
                  </tr>
                </thead>
                <tbody>
                  {[...byPosition]
                    .sort(([a], [b]) => a.localeCompare(b))
                    .map(([position, points]) => {
                      const before = average(points, "official");
                      const after = average(points, "simulated");
                      return (
                        <tr key={position}>
                          <th scope="row">{position}</th>
                          <td>{points.length}</td>
                          <td>{scale.format(before)}</td>
                          <td>{scale.format(after)}</td>
                          <td>{signed.format(after - before)}</td>
                        </tr>
                      );
                    })}
                </tbody>
              </table>
            </div>
          </div>
        </>
      )}
    </div>
  );
}

function Trend({ byHour }: { byHour: Map<string, SimulationPoint[]> }) {
  const points = [...byHour]
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([hour, rows]) => ({
      hour,
      time: Date.parse(hour + "Z"),
      official: average(rows, "official"),
      simulated: average(rows, "simulated"),
    }));
  const first = points[0].time;
  const span = points[points.length - 1].time - first;
  const max = Math.max(
    1,
    ...points.flatMap(({ official, simulated }) => [official, simulated]),
  );
  const x = (time: number) => (span ? 62 + (792 * (time - first)) / span : 458);
  const y = (value: number) => 144 - (value / max) * 126;
  return (
    <figure>
      <figcaption className="flex flex-wrap gap-x-4">
        <strong>Penalización media por hora</strong>
        <span className="text-[#176647]">● Oficial</span>
        <span className="text-[#235894]">◆ Simulada</span>
      </figcaption>
      <svg
        viewBox="0 0 900 173"
        className="mt-2 w-full"
        role="img"
        aria-label="Penalización oficial y simulada de los cierres comparados"
      >
        {[0, 0.5, 1].map((factor) => (
          <g key={factor}>
            <line
              x1="62"
              x2="854"
              y1={y(max * factor)}
              y2={y(max * factor)}
              stroke="#cbd8d1"
            />
            <text x="54" y={y(max * factor) + 4} textAnchor="end" fontSize="12">
              {scale.format(max * factor)}
            </text>
          </g>
        ))}
        {(["official", "simulated"] as const).map((kind) => {
          const color = kind === "official" ? "#176647" : "#235894";
          return (
            <g key={kind}>
              {points.map((point, index) => {
                const previous = points[index - 1];
                const cx = x(point.time);
                const cy = y(point[kind]);
                return (
                  <g key={point.hour}>
                    <title>
                      {stamp(point.hour)} ·{" "}
                      {kind === "official" ? "Oficial" : "Simulada"}{" "}
                      {scale.format(point[kind])}
                    </title>
                    {previous && point.time - previous.time === 3_600_000 && (
                      <line
                        x1={x(previous.time)}
                        x2={cx}
                        y1={y(previous[kind])}
                        y2={cy}
                        stroke={color}
                        strokeWidth="2"
                        strokeDasharray={
                          kind === "simulated" ? "5 4" : undefined
                        }
                      />
                    )}
                    {kind === "official" ? (
                      <circle cx={cx} cy={cy} r="4" fill={color} />
                    ) : (
                      <path d={`M${cx} ${cy - 3}l3 3-3 3-3-3z`} fill={color} />
                    )}
                  </g>
                );
              })}
            </g>
          );
        })}
        <text
          x={span ? 62 : 458}
          y="164"
          textAnchor={span ? "start" : "middle"}
          fontSize="12"
        >
          {stamp(points[0].hour)}
        </text>
        {!!span && (
          <text x="854" y="164" textAnchor="end" fontSize="12">
            {stamp(points[points.length - 1].hour)}
          </text>
        )}
      </svg>
    </figure>
  );
}
