import { useEffect, useRef, useState } from "react";
import {
  api,
  type SimulationFilters,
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
const kinds = ["official", "simulated"] as const;
type Kind = (typeof kinds)[number];
type Totals = { count: number; official: number; simulated: number };
const totals = (): Totals => ({ count: 0, official: 0, simulated: 0 });
const average = (values: Totals, kind: Kind) => values[kind] / values.count;
function accumulate(values: Totals, row: SimulationPoint) {
  values.count++;
  for (const kind of kinds) values[kind] += row[kind].total_penalty;
}
function group(map: Map<string, Totals>, key: string, row: SimulationPoint) {
  const values = map.get(key) ?? totals();
  accumulate(values, row);
  map.set(key, values);
}
type Summary = {
  publication: string;
  complete: number;
  incomplete: number;
  unavailable: number;
  total: Totals;
  positions: Map<string, Totals>;
  timeline: Map<string, Totals>;
  distribution: Record<Kind, Map<string, number>>;
  bucketHours: number;
};
const hours = Array.from(
  { length: 24 },
  (_, i) => `${String(i).padStart(2, "0")}:00`,
);
const hourMs = 3_600_000;
// Gold labels plant-clock hours without an offset. Use UTC arithmetic on those labels.
const clock = (value: string) => Date.parse(`${value}Z`);
const label = (value: number) => new Date(value).toISOString().slice(0, 16);
const spanish = (value: string) =>
  `${value.slice(0, 10).split("-").reverse().join("/")} ${value.slice(11, 16)}`;

export function SimulationPanel({
  changes,
  editVersion,
  historyUntil,
  historyFrom,
  perform,
  busy,
  inputStyle,
  buttonStyle,
}: {
  changes: () => Record<string, number>;
  editVersion: string;
  historyUntil?: string;
  historyFrom?: string | null;
  perform: (action: () => Promise<void>) => Promise<void>;
  busy: boolean;
  inputStyle: string;
  buttonStyle: string;
}) {
  const [values, setValues] = useState({
    startDate: "",
    startHour: "00:00",
    endDate: historyUntil?.slice(0, 10) ?? "",
    endHour: historyUntil?.slice(11, 16) ?? "00:00",
    line: "",
    machine: "",
    model: "",
    production: "",
  });
  const start = `${values.startDate}T${values.startHour}`;
  const end = `${values.endDate}T${values.endHour}`;
  const earliest = historyFrom?.slice(0, 16);
  const latest = historyUntil?.slice(0, 16);
  const [progress, setProgress] = useState<{
    through: string;
    compared: number;
  } | null>(null);
  const [validation, setValidation] = useState("");
  const controller = useRef<AbortController | null>(null);
  useEffect(() => () => controller.current?.abort(), [editVersion]);
  const [report, setReport] = useState<{
    page: Summary;
    version: string;
  } | null>(null);
  const reportVersion = editVersion;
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
    setValidation("");
    setReport(null);
  }

  function shortcut(duration: number | "shift") {
    if (!latest || !earliest || earliest >= latest) return;
    let finish = clock(latest);
    if (duration === "shift") {
      const hour = Number(latest.slice(11, 13));
      const boundary = hour >= 22 ? 22 : hour >= 14 ? 14 : hour >= 6 ? 6 : -2;
      finish -= (hour - boundary) * hourMs;
    }
    const begin = Math.max(
      clock(earliest),
      finish - (duration === "shift" ? 8 : duration) * hourMs,
    );
    if (begin >= finish) {
      setValidation("Todavía no hay un turno cerrado disponible para simular.");
      return;
    }
    const from = label(begin);
    const to = label(finish);
    setValues((current) => ({
      ...current,
      startDate: from.slice(0, 10),
      startHour: from.slice(11),
      endDate: to.slice(0, 10),
      endHour: to.slice(11),
    }));
    setValidation("");
    setReport(null);
  }

  function run() {
    if (controller.current) return;
    if (
      !values.startDate ||
      !values.endDate ||
      !hours.includes(values.startHour) ||
      !hours.includes(values.endHour) ||
      !earliest ||
      !latest ||
      start < earliest ||
      end > latest ||
      start >= end
    ) {
      setValidation(
        "Selecciona horas enteras entre el inicio del Histórico y el último cierre disponible. El inicio debe ser anterior al fin.",
      );
      return;
    }
    const request = new AbortController();
    controller.current = request;
    setValidation("");
    setReport(null);
    setProgress({ through: start, compared: 0 });
    void perform(async () => {
      const filters: SimulationFilters = {
        start,
        end,
        line: values.line || null,
        machine: Number(values.machine) || null,
        model: values.model.trim() || null,
        production: values.production.trim() || null,
      };
      try {
        const proposed = changes();
        let publication: string | null = null;
        let cursor: string | null = null;
        let offset = 0;
        let batch = { hours: 4, size: 16 };
        const firstHour = clock(start) + hourMs;
        const summary: Summary = {
          publication: "",
          complete: 0,
          incomplete: 0,
          unavailable: 0,
          total: totals(),
          positions: new Map(),
          timeline: new Map(),
          distribution: { official: new Map(), simulated: new Map() },
          bucketHours: Math.max(
            1,
            Math.ceil((clock(end) - clock(start)) / hourMs / 168),
          ),
        };
        const bucketWidth = summary.bucketHours * hourMs;
        do {
          const next = await api.simulateScoreRange(
            filters,
            proposed,
            publication,
            offset,
            cursor,
            request.signal,
            batch,
          );
          if (request.signal.aborted) return;
          const nextHour = next.next_start?.slice(0, 16);
          const previousHour = (cursor ?? start).slice(0, 16);
          const nextBatch = {
            hours: next.batch_hours ?? batch.hours,
            size: next.batch_size ?? batch.size,
          };
          const smaller =
            nextBatch.hours <= batch.hours &&
            nextBatch.size <= batch.size &&
            (nextBatch.hours < batch.hours || nextBatch.size < batch.size);
          if (
            (publication && next.publication !== publication) ||
            (nextHour &&
              (nextHour < previousHour ||
                (nextHour === previousHour &&
                  ((next.next_offset ?? 0) < offset ||
                    (next.next_offset === offset && !smaller)))))
          ) {
            throw new Error(
              "Gold no pudo continuar la simulación con la misma publicación.",
            );
          }
          publication = next.publication;
          cursor = next.next_start;
          offset = next.next_offset ?? 0;
          batch = nextBatch;
          summary.publication = publication;
          summary.complete += next.complete;
          summary.incomplete += next.incomplete;
          summary.unavailable += next.unavailable;
          for (const row of next.results) {
            accumulate(summary.total, row);
            group(summary.positions, positionLabel(row), row);
            group(
              summary.timeline,
              label(
                firstHour +
                  Math.floor((clock(row.hour) - firstHour) / bucketWidth) *
                    bucketWidth,
              ),
              row,
            );
            for (const kind of kinds) {
              const status = row[kind].estado_interpretacion;
              const distribution = summary.distribution[kind];
              distribution.set(status, 1 + (distribution.get(status) ?? 0));
            }
          }
          setProgress({ through: next.through, compared: summary.total.count });
          if (!cursor) {
            setReport({
              version: reportVersion,
              page: summary,
            });
          }
        } while (cursor && !request.signal.aborted);
      } catch (error) {
        if (!request.signal.aborted) throw error;
      } finally {
        controller.current = null;
        setProgress(null);
      }
    });
  }

  return (
    <form
      className="space-y-4 rounded border border-[#cbd8d1] p-4"
      onSubmit={(event) => {
        event.preventDefault();
        run();
      }}
    >
      <h2 className="text-xl font-semibold">Simulación histórica</h2>
      <p className="text-sm">
        Los pesos editados se aplican sobre la configuración original de cada
        cierre acreditado.
      </p>
      {earliest && latest && (
        <p className="text-sm">
          Disponible desde {spanish(earliest)} hasta {spanish(latest)} (hora de
          planta)
        </p>
      )}
      <div className="flex flex-wrap gap-2">
        {(
          [
            ["Último turno cerrado", "shift"],
            ["24 h", 24],
            ["2 días", 48],
            ["7 días", 168],
          ] as const
        ).map(([name, duration]) => (
          <button
            key={name}
            type="button"
            className={buttonStyle}
            disabled={busy || !earliest || !latest || earliest >= latest}
            onClick={() => shortcut(duration)}
          >
            {name}
          </button>
        ))}
      </div>
      <fieldset disabled={busy} className="grid gap-3 text-sm sm:grid-cols-3">
        <div className="grid gap-3 sm:col-span-3 sm:grid-cols-2">
          <label>
            Fecha de inicio
            <input
              type="date"
              lang="es-ES"
              required
              className={inputStyle}
              value={values.startDate}
              min={earliest?.slice(0, 10)}
              max={values.endDate || latest?.slice(0, 10)}
              onChange={(event) => edit("startDate", event.target.value)}
            />
          </label>
          <label>
            Hora de inicio
            <select
              className={inputStyle}
              value={values.startHour}
              onChange={(event) => edit("startHour", event.target.value)}
            >
              {hours.map((hour) => (
                <option key={hour}>{hour}</option>
              ))}
            </select>
          </label>
          <label>
            Fecha de fin
            <input
              type="date"
              lang="es-ES"
              required
              className={inputStyle}
              value={values.endDate}
              min={values.startDate || earliest?.slice(0, 10)}
              max={latest?.slice(0, 10)}
              onChange={(event) => edit("endDate", event.target.value)}
            />
          </label>
          <label>
            Hora de fin
            <select
              className={inputStyle}
              value={values.endHour}
              onChange={(event) => edit("endHour", event.target.value)}
            >
              {hours.map((hour) => (
                <option key={hour}>{hour}</option>
              ))}
            </select>
          </label>
        </div>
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
        <button
          type="submit"
          className={buttonStyle}
          disabled={busy || !earliest || !latest}
        >
          Simular intervalo
        </button>
        {progress && (
          <button
            type="button"
            className={buttonStyle}
            onClick={() => controller.current?.abort()}
          >
            Cancelar simulación
          </button>
        )}
      </div>
      {validation && (
        <p role="alert" className="text-sm text-red-800">
          {validation}
        </p>
      )}
      {progress && (
        <div className="space-y-1 text-sm" role="status">
          <p>
            Revisado hasta {spanish(progress.through)} · {progress.compared}{" "}
            cierres comparados
          </p>
          <progress
            aria-label="Progreso de la simulación"
            className="w-full"
            max={(clock(end) - clock(start)) / hourMs}
            value={
              (clock(progress.through.slice(0, 16)) - clock(start)) / hourMs
            }
          />
        </div>
      )}
      {page && <SimulationResults page={page} />}
    </form>
  );
}

function SimulationResults({ page }: { page: Summary }) {
  return (
    <div className="space-y-4 text-sm">
      <p role="status">
        {page.total.count} de {page.complete} cierres completos comparados ·{" "}
        {page.incomplete} incompletos
        {page.unavailable > 0 &&
          ` · ${page.unavailable} con bases no verificables`}
      </p>
      <p className="text-xs" title={page.publication}>
        Publicación Gold {page.publication.slice(0, 12)}
      </p>
      {page.total.count > 0 && (
        <>
          <p>
            Variación media de penalización{" "}
            <strong>
              {signed.format(
                average(page.total, "simulated") -
                  average(page.total, "official"),
              )}
            </strong>
          </p>
          <Trend byHour={page.timeline} bucketHours={page.bucketHours} />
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
                    const before = page.distribution.official.get(key) ?? 0;
                    const after = page.distribution.simulated.get(key) ?? 0;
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
                  {[...page.positions]
                    .sort(([a], [b]) => a.localeCompare(b))
                    .map(([position, points]) => {
                      const before = average(points, "official");
                      const after = average(points, "simulated");
                      return (
                        <tr key={position}>
                          <th scope="row">{position}</th>
                          <td>{points.count}</td>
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

function Trend({
  byHour,
  bucketHours,
}: {
  byHour: Map<string, Totals>;
  bucketHours: number;
}) {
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
        <strong>
          {bucketHours === 1
            ? "Penalización media por hora"
            : `Penalización media por tramos de ${bucketHours} h`}
        </strong>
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
                    {previous &&
                      point.time - previous.time === bucketHours * hourMs && (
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
