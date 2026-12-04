export function HistoryMultiSelect({
  name,
  options,
  selection,
  change,
  open,
  loading,
}: {
  name: string;
  options: { value: string; label: string }[];
  selection: string[];
  change: (selection: string[]) => void;
  open?: () => void;
  loading?: boolean;
}) {
  const values = new Set(selection);
  const title = selection.length
    ? options
        .filter((option) => values.has(option.value))
        .map((option) => option.label)
        .join(", ")
    : "Todos (sin filtro)";
  return (
    <details
      className="relative min-w-0"
      onToggle={(event) => {
        if (event.currentTarget.open) open?.();
      }}
    >
      <summary className="cursor-pointer rounded border border-[#afc3b9] bg-white px-2 py-2">
        {name}{" "}
        <span className="block truncate text-xs text-[#52645e]" title={title}>
          {title}
        </span>
      </summary>
      <div className="absolute z-10 mt-1 w-full min-w-48 rounded border border-[#afc3b9] bg-white p-2 shadow-lg">
        <div className="mb-2 flex flex-wrap gap-2 text-xs">
          <button
            type="button"
            className="underline"
            disabled={!options.length || loading}
            onClick={() => change(options.map((option) => option.value))}
          >
            Seleccionar todos
          </button>
          <button
            type="button"
            className="underline"
            disabled={!selection.length}
            onClick={() => change([])}
          >
            Limpiar selección
          </button>
        </div>
        <div
          className="max-h-60 space-y-1 overflow-y-auto"
          role="group"
          aria-label={name}
        >
          {loading && <p role="status">Cargando catálogo…</p>}
          {!loading && !options.length && <p>Sin opciones acreditadas</p>}
          {options.map(({ value, label }) => (
            <label
              key={value}
              className="flex items-center gap-2 rounded px-1 hover:bg-[#edf5f0]"
            >
              <input
                type="checkbox"
                checked={values.has(value)}
                onChange={() =>
                  change(
                    values.has(value)
                      ? selection.filter((item) => item !== value)
                      : [...selection, value],
                  )
                }
              />
              <span>{label}</span>
            </label>
          ))}
        </div>
      </div>
    </details>
  );
}
