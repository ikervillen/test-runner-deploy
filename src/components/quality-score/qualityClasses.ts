export const qualityClasses = [
  ["good", "Bueno", "#157054"],
  ["observed", "Observado", "#9c740c"],
  ["bad", "Malo", "#bc4438"],
  ["critical", "Crítico", "#a82824"],
] as const;

export type QualityClass = (typeof qualityClasses)[number][0];

const palette = new Map<string, { name: string; color: string }>(
  qualityClasses.map(([key, name, color]) => [key, { name, color }]),
);

export const qualityClass = (value: string | null | undefined) =>
  palette.get(value?.toLowerCase() ?? "");
