import { useEffect, useRef, useState } from "react";
import type { SimulationFilters, SimulationProduction } from "@/services/api";
import {
  clock,
  collectComparison,
  hourMs,
  localHour,
  positionFilter,
  positions,
  spanish,
  type ComparisonRun,
} from "./simulationComparison";
import { SimulationComparisonResult } from "./SimulationComparisonResult";
import { SimulationProductionSelector } from "./SimulationProductionSelector";

const hours = Array.from(
  { length: 24 },
  (_, i) => `${String(i).padStart(2, "0")}:00`,
);
const shortcuts = [
  ["Último turno cerrado", "shift"],
  ["24 h", 24],
  ["2 días", 48],
  ["7 días", 168],
] as const;

export function SimulationPanel({
  changes,
  commonChanges,
  editVersion,
  historyUntil,
  historyFrom,
  perform,
  busy,
  inputStyle,
  buttonStyle,
}: {
  changes: () => Record<string, number>;
  commonChanges: () => Record<string, number>;
  editVersion: string;
  historyUntil?: string;
  historyFrom?: string | null;
  perform: (action: () => Promise<void>) => Promise<void>;
  busy: boolean;
  inputStyle: string;
  buttonStyle: string;
}) {
  const [preselected] = useState(() =>
    new URLSearchParams(location.search).get("production"),
  );
  const [mode, setMode] = useState<"interval" | "production">(
    preselected ? "production" : "interval",
  );
  const [common, setCommon] = useState(false);
  const [values, setValues] = useState({
    startDate: "",
    startHour: "00:00",
    endDate: historyUntil?.slice(0, 10) ?? "",
    endHour: historyUntil?.slice(11, 16) ?? "00:00",
    line: "",
  });
  const start = `${values.startDate}T${values.startHour}`;
  const end = `${values.endDate}T${values.endHour}`;
  const earliest = historyFrom?.slice(0, 16);
  const latest = historyUntil?.slice(0, 16);
  const [progress, setProgress] = useState<
    Parameters<Parameters<typeof collectComparison>[5]>[0] | null
  >(null);
  const [validation, setValidation] = useState("");
  const controller = useRef<AbortController | null>(null);
  const dateInput = useRef<HTMLInputElement>(null);
  const [report, setReport] = useState<{
    run: ComparisonRun;
    version: string;
  } | null>(null);
  const version = JSON.stringify([editVersion, mode, common]);
  useEffect(() => () => controller.current?.abort(), [version]);

  function edit(field: keyof typeof values, value: string) {
    setValues((current) => ({ ...current, [field]: value }));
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
    const from = localHour(begin),
      to = localHour(finish);
    setValues((current) => ({
      ...current,
      startDate: from.slice(0, 10),
      startHour: from.slice(11, 16),
      endDate: to.slice(0, 10),
      endHour: to.slice(11, 16),
    }));
    setValidation("");
    setReport(null);
  }

  function run(
    tasks: SimulationFilters[],
    productions: SimulationProduction[] = [],
    pin: string | null = null,
  ) {
    if (controller.current || !tasks.length) return;
    const request = new AbortController();
    controller.current = request;
    setValidation("");
    setReport(null);
    setProgress({
      through: tasks[0].start,
      compared: 0,
      finished: 0,
      total: 0,
    });
    void perform(async () => {
      try {
        const result = await collectComparison(
          tasks,
          productions,
          common ? commonChanges() : changes(),
          pin,
          request.signal,
          setProgress,
        );
        if (!request.signal.aborted) setReport({ run: result, version });
      } catch (error) {
        if (!request.signal.aborted) throw error;
      } finally {
        controller.current = null;
        setProgress(null);
      }
    });
  }

  function temporal() {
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
    run([
      {
        start,
        end,
        ...positionFilter(values.line),
        model: null,
        production: null,
        mode: "interval",
      },
    ]);
  }

  return (
    <section className="space-y-4 rounded border border-[#cbd8d1] p-4">
      <h2 className="text-xl font-semibold">
        Simulación y comparativa de calidad
      </h2>
      <div className="grid gap-2 sm:grid-cols-2" aria-label="Modalidad">
        {(
          [
            ["interval", "Por intervalo temporal"],
            ["production", "Por producciones"],
          ] as const
        ).map(([id, name]) => (
          <button
            key={id}
            type="button"
            disabled={busy}
            aria-pressed={id === mode}
            className="rounded border border-[#cbd8d1] px-3 py-2 aria-pressed:bg-[#176647] aria-pressed:font-semibold aria-pressed:text-white"
            onClick={() => {
              setMode(id);
              setValidation("");
            }}
          >
            {name}
          </button>
        ))}
      </div>
      <label className="block text-sm">
        Configuración que se aplicará
        <select
          className={inputStyle}
          value={common ? "common" : "edited"}
          disabled={busy}
          onChange={(event) => setCommon(event.target.value === "common")}
        >
          <option value="edited">
            Solo parámetros editados sobre la configuración original
          </option>
          <option value="common">
            Pesos y umbrales comunes (vigentes más edición)
          </option>
        </select>
      </label>
      {mode === "production" ? (
        <SimulationProductionSelector
          preselected={preselected}
          busy={busy}
          inputStyle={inputStyle}
          buttonStyle={buttonStyle}
          compare={(productions, pin) =>
            run(
              productions.map((row) => ({
                start: row.start.slice(0, 16),
                end: row.end.slice(0, 16),
                line: row.line,
                machine: row.machine,
                model: null,
                production: row.production,
                mode: "production",
              })),
              productions,
              pin,
            )
          }
        />
      ) : (
        <form
          className="space-y-3"
          onSubmit={(event) => {
            event.preventDefault();
            temporal();
          }}
        >
          {earliest && latest && (
            <p className="text-sm">
              Disponible desde {spanish(earliest)} hasta {spanish(latest)} (hora
              de planta)
            </p>
          )}
          <fieldset
            className="grid gap-3 text-sm sm:grid-cols-2"
            disabled={busy}
          >
            <label>
              Fecha de inicio
              <input
                ref={dateInput}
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
            <div className="space-y-1 sm:col-span-2">
              <p>Intervalos rápidos</p>
              <div className="flex flex-wrap gap-2">
                {shortcuts.map(([name, duration]) => (
                  <button
                    key={name}
                    type="button"
                    className="rounded border border-[#cbd8d1] px-2 py-1"
                    disabled={!earliest || !latest || earliest >= latest}
                    onClick={() => shortcut(duration)}
                  >
                    {name}
                  </button>
                ))}
                <button
                  type="button"
                  className="rounded border border-[#cbd8d1] px-2 py-1"
                  onClick={() => dateInput.current?.focus()}
                >
                  Personalizado
                </button>
              </div>
            </div>
            <label className="sm:col-span-2">
              Línea
              <select
                className={inputStyle}
                value={values.line}
                onChange={(event) => edit("line", event.target.value)}
              >
                <option value="">Todas</option>
                {positions.map(([, , position]) => (
                  <option key={position}>{position}</option>
                ))}
              </select>
            </label>
          </fieldset>
          <button
            type="submit"
            className={buttonStyle}
            disabled={busy || !earliest || !latest}
          >
            Simular intervalo
          </button>
        </form>
      )}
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
            max={progress.total || 1}
            value={progress.finished}
          />
          <button
            type="button"
            className="rounded border px-3 py-1"
            onClick={() => controller.current?.abort()}
          >
            Cancelar simulación
          </button>
        </div>
      )}
      {report?.version === version && (
        <SimulationComparisonResult run={report.run} />
      )}
    </section>
  );
}
