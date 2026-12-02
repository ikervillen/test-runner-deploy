export const MAX_VIEW_AGE = 30 * 60_000;
const MAX_CHARS = 128 * 1024;
type Key = "live" | "archive" | "archive-trend";
const maxChars = (kind: Key) =>
  kind === "archive-trend" ? 768 * 1024 : MAX_CHARS;

export type SavedView<T> = { payload: T; receivedAt: number };

const keyFor = (kind: Key) => `fenix:last-view:v1:${kind}`;

export function forgetViews() {
  try {
    for (const kind of ["live", "archive", "archive-trend"] as const) {
      sessionStorage.removeItem(keyFor(kind));
    }
  } catch {
    // The browser may disable storage.
  }
}

export function loadView<T>(kind: Key): SavedView<T> | null {
  try {
    const raw = sessionStorage.getItem(keyFor(kind));
    if (!raw || raw.length > maxChars(kind)) return null;
    const saved = JSON.parse(raw) as SavedView<T>;
    const timestamp = saved.receivedAt;
    const age = Date.now() - timestamp;
    if (
      !saved.payload ||
      !Number.isFinite(timestamp) ||
      age < 0 ||
      age >= MAX_VIEW_AGE
    )
      return null;
    return saved;
  } catch {
    return null;
  }
}

export function saveView<T>(kind: Key, payload: T, receivedAt: number) {
  try {
    const raw = JSON.stringify({ payload, receivedAt });
    // Do not retain the previous snapshot when the new authoritative one is too large.
    if (raw.length > maxChars(kind)) sessionStorage.removeItem(keyFor(kind));
    else sessionStorage.setItem(keyFor(kind), raw);
  } catch {
    try {
      sessionStorage.removeItem(keyFor(kind));
    } catch {
      // Memory-only fallback when storage is unavailable.
    }
  }
}
