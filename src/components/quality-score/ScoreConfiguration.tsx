import { useCallback, useEffect, useRef, useState } from "react";
import { api, ApiRequestError } from "@/services/api";
import type {
  LiveArchive,
  ScorePolicyView,
  ScoreComparison,
} from "@/services/api";

import { subscribeLive } from "./liveEvents";

const titles: Record<string, string> = {
  "weights.mia_defect": "MIA por defecto",
  "weights.categories.Critico": "AQL crítico",
  "weights.categories.Grave": "AQL grave",
  "weights.categories.Mayor": "AQL mayor",
  "weights.categories.Menor": "AQL menor",
  "weights.categories.Leve": "AQL leve",
  "weights.dar": "DAR",
  "weights.zc": "ZC",
  "score.interpretation.good_max": "Límite bueno",
  "score.interpretation.observed_max": "Límite observado",
  "score.interpretation.bad_max": "Límite malo",
};

const isDenied = (error: unknown) =>
  error instanceof ApiRequestError && [401, 403].includes(error.status);
const number = new Intl.NumberFormat("es-ES", { maximumFractionDigits: 4 });
const errorMessage = (error: unknown) =>
  error instanceof Error ? error.message : "La operación no está disponible.";
const leaf = (score: Record<string, unknown>, path: string): string => {
  let value: unknown = score;
  for (const key of path.split(".")) {
    value =
      value && typeof value === "object"
        ? (value as Record<string, unknown>)[key]
        : undefined;
  }
  return typeof value === "number" ? String(value) : "";
};

export function ScoreConfiguration() {
  const [policy, setPolicy] = useState<ScorePolicyView | null>(null);
  const [draft, setDraft] = useState<Record<string, string>>({});
  const [archive, setArchive] = useState<LiveArchive | null>(null);
  const [result, setResult] = useState("");
  const [comparison, setComparison] = useState<ScoreComparison | null>(null);
  const [cutoff, setCutoff] = useState("");
  const [reason, setReason] = useState("");
  const [restore, setRestore] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const version = useRef<string>();
  const denied = useCallback(() => {
    version.current = undefined;
    setPolicy(null);
    setArchive(null);
    setComparison(null);
    setDraft({});
    setError("Autorización de Gold no disponible.");
  }, []);
  useEffect(() => {
    const controller = new AbortController();
    const events = new EventTarget();
    let pending = false;
    let changed = false;
    async function refresh() {
      if (pending) {
        changed = true;
        return;
      }
      pending = true;
      try {
        const updated = await api.getScorePolicy(controller.signal);
        if (controller.signal.aborted) return;
        const identity = updated.effective.config_id;
        if (version.current && version.current !== identity) {
          setDraft({});
          setRestore("");
          setComparison(null);
        }
        version.current = identity;
        setPolicy(updated);
      } catch (caught) {
        if (!controller.signal.aborted) {
          if (isDenied(caught)) denied();
          else setError(errorMessage(caught));
        }
      } finally {
        pending = false;
        if (changed && !controller.signal.aborted) {
          changed = false;
          void refresh();
        }
      }
    }
    events.addEventListener("configuration", refresh);
    const unsubscribe = subscribeLive(events, denied);
    void refresh();
    return () => {
      controller.abort();
      unsubscribe();
    };
  }, [denied]);

  const changes = () =>
    Object.fromEntries(
      Object.entries(draft).map(([field, value]) => {
        if (
          value.trim() === "" ||
          !Number.isFinite(Number(value)) ||
          Number(value) < 0
        )
          throw new Error("Introduce un valor numérico no negativo.");
        return [field, Number(value)];
      }),
    );

  async function perform(action: () => Promise<void>) {
    setError("");
    setNotice("");
    setBusy(true);
    try {
      await action();
    } catch (caught) {
      if (isDenied(caught)) denied();
      else setError(errorMessage(caught));
    } finally {
      setBusy(false);
    }
  }

  const archived =
    archive?.shifts
      .flatMap((shift) =>
        shift.hours.flatMap((hour) =>
          hour.results
            .filter(
              (row) =>
                row.result_id &&
                row.state === "complete" &&
                row.total_penalty !== null,
            )
            .map((row) => ({ ...row, hour: hour.end })),
        ),
      )
      .sort((a, b) => b.hour.localeCompare(a.hour)) ?? [];
  const previous = [
    ...new Set(
      policy?.events.flatMap((event) => [event.config_id, event.base]) ?? [],
    ),
  ];

  const loadArchive = (before: string | null) =>
    perform(async () => {
      const page = await api.getLiveArchive(
        before,
        new AbortController().signal,
      );
      setArchive(page);
      setResult("");
      setComparison(null);
    });

  async function schedule() {
    if (!policy) return;
    await perform(async () => {
      const proposed = restore ? {} : changes();
      await api.activateScorePolicy({
        base: policy.effective.config_id,
        head: policy.head,
        effective_from: cutoff,
        reason,
        changes: proposed,
        restore: restore || null,
      });
      setNotice(
        `Cambio programado desde ${cutoff.replace("T", " ")}. Gold lo aplicará al acreditar ese corte.`,
      );
      setDraft({});
      setRestore("");
      setPolicy(await api.getScorePolicy());
    });
  }

  const inputStyle =
    "mt-1 block w-full rounded border border-[#cbd8d1] bg-white px-2 py-1";
  const buttonStyle =
    "rounded bg-[#176647] px-3 py-2 text-sm font-semibold text-white disabled:opacity-50";
  return (
    <main className="space-y-5 px-6 py-6 text-[#182c25]">
      <h1 className="text-3xl font-semibold">Configuración de Gold</h1>
      {error && (
        <p role="alert" className="text-sm text-red-800">
          {error}
        </p>
      )}
      {notice && (
        <p role="status" className="text-sm">
          {notice}
        </p>
      )}
      {!policy && !error && (
        <p role="status">Consultando la configuración acreditada…</p>
      )}
      {policy && (
        <>
          <dl className="space-y-1 text-sm">
            <div>
              <dt className="inline font-semibold">Versión acreditada </dt>
              <dd className="inline break-all font-mono">
                {policy.effective.config_id}
              </dd>
            </div>
            <div>
              <dt className="inline font-semibold">Publicación Gold </dt>
              <dd className="inline break-all font-mono">
                {policy.effective.publication_id}
              </dd>
            </div>
            {policy.effective.cutoff && (
              <div>
                <dt className="inline font-semibold">Corte confirmado </dt>
                <dd className="inline">
                  {policy.effective.cutoff.replace("T", " ")}
                </dd>
              </div>
            )}
          </dl>
          <fieldset
            className="grid gap-3 rounded border border-[#cbd8d1] p-4 sm:grid-cols-3 lg:grid-cols-4"
            disabled={busy}
          >
            <legend className="px-2 font-semibold">Pesos y semáforo</legend>
            {policy.editable.map((key) => (
              <label key={key} className="text-sm">
                {titles[key] ?? key}
                <input
                  type="number"
                  min="0"
                  step="any"
                  className={inputStyle}
                  value={draft[key] ?? leaf(policy.score, key)}
                  onChange={(event) => {
                    setDraft({ ...draft, [key]: event.target.value });
                    setComparison(null);
                  }}
                />
              </label>
            ))}
          </fieldset>
          <details className="rounded border border-[#cbd8d1] p-3 text-sm">
            <summary className="cursor-pointer font-semibold">
              Configuración completa de solo lectura
            </summary>
            <pre className="mt-2 overflow-auto text-xs">
              {JSON.stringify(policy.score, null, 2)}
            </pre>
          </details>
          <section
            aria-label="Simulación histórica"
            className="space-y-3 rounded border border-[#cbd8d1] p-4"
          >
            <h2 className="font-semibold">Simulación histórica</h2>
            <p className="text-sm">
              Los campos editados se aplican sobre la versión original del
              cierre.
            </p>
            <div className="flex flex-wrap gap-2">
              <button
                type="button"
                className={buttonStyle}
                disabled={busy}
                onClick={() => void loadArchive(null)}
              >
                Cargar cierres históricos
              </button>
              {archive?.next_before && (
                <button
                  type="button"
                  className={buttonStyle}
                  disabled={busy}
                  onClick={() => void loadArchive(archive.next_before)}
                >
                  Turnos anteriores
                </button>
              )}
            </div>
            {archive && (
              <label className="block text-sm">
                Cierre oficial
                <select
                  value={result}
                  className={inputStyle}
                  onChange={(event) => {
                    setResult(event.target.value);
                    setComparison(null);
                  }}
                >
                  <option value="">
                    {archived.length
                      ? "Seleccionar cierre"
                      : "Sin cierres completos en esta página"}
                  </option>
                  {archived.map((row) => (
                    <option key={row.result_id} value={row.result_id!}>
                      {row.hour.replace("T", " ")} · {row.line}/{row.machine} ·{" "}
                      {row.model ?? row.production}
                    </option>
                  ))}
                </select>
              </label>
            )}
            <button
              type="button"
              className={buttonStyle}
              disabled={!archive || !result || busy}
              onClick={() =>
                void perform(async () => {
                  if (archive)
                    setComparison(
                      await api.simulateScorePolicy(
                        archive.publication,
                        result,
                        changes(),
                      ),
                    );
                })
              }
            >
              Comparar con el score oficial
            </button>
            {comparison && <Comparison result={comparison} />}
          </section>
          <form
            className="space-y-3 rounded border border-[#cbd8d1] p-4"
            onSubmit={(event) => {
              event.preventDefault();
              void schedule();
            }}
          >
            <h2 className="font-semibold">Programar activación</h2>
            {!policy.can_activate && (
              <p className="text-sm">
                La activación requiere un gestor autenticado y el propietario de
                Gold operativo.
              </p>
            )}
            <fieldset
              disabled={!policy.can_activate || busy}
              className="grid gap-3 sm:grid-cols-2"
            >
              <label className="text-sm">
                Corte futuro en hora de planta
                <input
                  type="datetime-local"
                  value={cutoff}
                  onChange={(event) => setCutoff(event.target.value)}
                  className={inputStyle}
                  required
                />
              </label>
              <label className="text-sm">
                Restaurar pesos y umbrales de una versión
                <select
                  value={restore}
                  onChange={(event) => setRestore(event.target.value)}
                  className={inputStyle}
                >
                  <option value="">Aplicar los cambios editados</option>
                  {previous.map((id) => (
                    <option key={id} value={id}>
                      {id}
                    </option>
                  ))}
                </select>
              </label>
              <label className="text-sm sm:col-span-2">
                Motivo de auditoría
                <input
                  value={reason}
                  onChange={(event) => setReason(event.target.value)}
                  required
                  maxLength={400}
                  className={inputStyle}
                />
              </label>
              <div>
                <button
                  type="submit"
                  className={buttonStyle}
                  disabled={
                    !policy.can_activate ||
                    busy ||
                    (!restore && !Object.keys(draft).length)
                  }
                >
                  Confirmar activación desde el corte
                </button>
              </div>
            </fieldset>
            <details className="text-sm">
              <summary className="cursor-pointer font-semibold">
                Historial de activaciones
              </summary>
              <ul className="space-y-2 py-2">
                {policy.events.map((event) => (
                  <li key={event.id}>
                    <time>{event.effective_from.replace("T", " ")}</time> ·{" "}
                    {event.restore ? "Restauración" : "Activación"} ·{" "}
                    <code className="break-all">{event.config_id}</code>
                    {event.actor && (
                      <p>
                        {event.actor} · {event.reason}
                      </p>
                    )}
                  </li>
                ))}
              </ul>
            </details>
          </form>
        </>
      )}
    </main>
  );
}

function Comparison({ result }: { result: ScoreComparison }) {
  const components = new Map(
    result.simulated_components.map((part) => [
      part.componente,
      part.contribucion,
    ]),
  );
  return (
    <div className="overflow-auto text-sm">
      <p className="break-all">
        Versión original <code>{result.original_config_id}</code>
      </p>
      <table className="mt-2 w-full text-left tabular-nums">
        <thead>
          <tr>
            <th>Concepto</th>
            <th>Oficial</th>
            <th>Simulado</th>
          </tr>
        </thead>
        <tbody>
          {result.official_components.map((part) => (
            <tr key={part.componente}>
              <th scope="row">{part.componente}</th>
              <td>{number.format(part.contribucion)}</td>
              <td>{number.format(components.get(part.componente)!)}</td>
            </tr>
          ))}
          <tr>
            <th scope="row">Penalización total</th>
            <td>{number.format(result.official.total_penalty)}</td>
            <td>{number.format(result.simulated.total_penalty)}</td>
          </tr>
          <tr>
            <th scope="row">Score normalizado</th>
            <td>{number.format(result.official.normalized_score)}</td>
            <td>{number.format(result.simulated.normalized_score)}</td>
          </tr>
          <tr>
            <th scope="row">Clasificación</th>
            <td>{result.official.estado_interpretacion}</td>
            <td>{result.simulated.estado_interpretacion}</td>
          </tr>
        </tbody>
      </table>
    </div>
  );
}
