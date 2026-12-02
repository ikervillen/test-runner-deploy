import { afterEach, expect, it, vi } from "vitest";
import {
  api,
  ApiRequestError,
  type LiveResult,
  type LiveScores,
} from "@/services/api";
import { LiveDetails } from "./liveDetails";

const hour = (value: number) =>
  `2026-12-01T${String(value).padStart(2, "0")}:00:00`;
const row = (
  result_id: string,
  classification: string,
  end = 15,
): LiveResult => ({
  result_id,
  classification,
  detail_revision: "v1",
  production: result_id,
  line: "AV21",
  machine: 4,
  start: hour(end - 1),
  cutoff: hour(end),
  state: "complete",
  total_penalty: 50,
  normalized_score: 1,
  reason: null,
  contributions: {},
});
const view = (rows: LiveResult[], publication_id = "pin"): LiveScores => ({
  publication_id,
  published_at: hour(16),
  stale: false,
  mia_provisional: false,
  hours: [{ start: hour(14), end: hour(15), state: "closed", results: rows }],
});
const tick = (ms = 100) => vi.advanceTimersByTimeAsync(ms);
const payload = { mia_score_details: [{ defect_code: 220 }] };

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});

it("prefetches only the 20 most relevant closed results, one at a time", async () => {
  vi.useFakeTimers();
  let active = 0;
  let peak = 0;
  const requests = vi
    .spyOn(api, "getLiveDetail")
    .mockImplementation(async () => {
      peak = Math.max(peak, ++active);
      await new Promise((resolve) => setTimeout(resolve, 120));
      active--;
      return payload;
    });
  const cache = new LiveDetails(vi.fn());
  const rows = [
    row("observed-first", "observed", 19),
    row("green", "good", 20),
    row("critical-old", "critical", 11),
    row("bad-new", "bad", 13),
    ...Array.from({ length: 22 }, (_, i) =>
      row(`observed-${i}`, "observed", 7 + Math.floor(i / 4)),
    ),
  ];
  const data = view(rows);
  data.hours.push({
    start: hour(19),
    end: hour(20),
    state: "open",
    results: [row("open", "critical", 20)],
  });
  cache.observe(data);
  await tick(4_600);
  expect(peak).toBe(1);
  expect(requests).toHaveBeenCalledTimes(20);
  expect(requests.mock.calls.slice(0, 3).map(([, id]) => id)).toEqual([
    "bad-new",
    "critical-old",
    "observed-first",
  ]);
  expect(requests.mock.calls.map(([, id]) => id)).not.toContain("green");
  expect(requests.mock.calls.map(([, id]) => id)).not.toContain("open");
  cache.observe({ ...data, publication_id: "same-revisions" });
  await tick(4_600);
  expect(requests).toHaveBeenCalledTimes(20);

  const started = Date.now();
  await cache.open("same-revisions", rows[0]);
  expect(Date.now() - started).toBe(0);
  expect(requests).toHaveBeenCalledTimes(20);
  const cold = cache.open("same-revisions", rows[1]);
  await tick(120);
  await cold;
  expect(Date.now() - started).toBe(120);
  expect(requests).toHaveBeenCalledTimes(21);
  const evicted = cache.open("same-revisions", rows[3]);
  await tick(120);
  await evicted;
  expect(requests).toHaveBeenCalledTimes(22);
  cache.clear();
});

it("promotes a shared request and aborts unrelated background work for the user", async () => {
  vi.useFakeTimers();
  const requests = vi.spyOn(api, "getLiveDetail").mockImplementation(
    (_, id, signal) =>
      new Promise((resolve, reject) => {
        const timer = setTimeout(
          () => resolve(payload),
          id === "selected" ? 5 : 150,
        );
        signal?.addEventListener(
          "abort",
          () => {
            clearTimeout(timer);
            reject(signal.reason);
          },
          { once: true },
        );
      }),
  );
  const cache = new LiveDetails(vi.fn());
  const first = row("first", "bad", 16);
  const second = row("second", "observed");
  const selected = row("selected", "good");
  cache.observe(view([first, second, selected]));
  await tick();
  const opening = cache.open("pin", first);
  expect(cache.open("pin", first)).toBe(opening);
  expect(requests).toHaveBeenCalledTimes(1);
  await tick(150);
  await opening;
  await tick();
  const background = requests.mock.calls[1][2];
  const foreground = cache.open("pin", selected);
  expect(background?.aborted).toBe(true);
  await tick(5);
  await expect(foreground).resolves.toEqual(payload);
  expect(requests.mock.calls.map(([, id]) => id)).toEqual([
    "first",
    "second",
    "selected",
  ]);
  cache.clear();
});

it("invalidates corrections, withdrawals and denied authorization, including obsolete replies", async () => {
  vi.useFakeTimers();
  let finishOld!: (value: typeof payload) => void;
  const requests = vi
    .spyOn(api, "getLiveDetail")
    .mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finishOld = resolve;
        }),
    )
    .mockResolvedValueOnce(payload)
    .mockRejectedValueOnce(new ApiRequestError("withdrawn", 404))
    .mockRejectedValueOnce(new ApiRequestError("denied", 403))
    .mockResolvedValue(payload);
  const onDenied = vi.fn();
  const cache = new LiveDetails(onDenied);
  const first = row("first", "bad");
  cache.observe(view([first]));
  await tick();
  const second = { ...first, detail_revision: "v2" };
  cache.observe(view([second], "corrected"));
  expect(requests.mock.calls[0][2]?.aborted).toBe(true);
  finishOld(payload);
  await tick();
  await cache.open("corrected", second);
  expect(requests).toHaveBeenCalledTimes(2);

  cache.observe(view([], "removed"));
  await expect(cache.open("removed", second)).rejects.toMatchObject({
    status: 404,
  });
  await expect(cache.open("removed", second)).rejects.toMatchObject({
    status: 404,
  });
  expect(requests).toHaveBeenCalledTimes(3);

  const third = { ...second, detail_revision: "v3" };
  cache.observe(view([third], "next"));
  await tick();
  expect(onDenied).toHaveBeenCalledOnce();
  await cache.open("next", third);
  expect(requests).toHaveBeenCalledTimes(5);
  cache.clear();
});
