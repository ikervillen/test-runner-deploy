import { afterEach, expect, it, vi } from "vitest";
import { api, type LiveResult, type LiveScores } from "@/services/api";
import { LiveDetails } from "./liveDetails";

const row = { result_id: "result", detail_revision: "v1" } as LiveResult;
const view = (results: LiveResult[], publication_id = "pin") =>
  ({ publication_id, hours: [{ state: "closed", results }] }) as LiveScores;
const payload = { mia_score_details: [{ defect_code: 220 }] };
afterEach(() => vi.restoreAllMocks());

it("opens only by demand, shares manual requests and invalidates their accredited revisions", async () => {
  const request = vi.spyOn(api, "getLiveDetail").mockResolvedValue(payload);
  const cache = new LiveDetails(vi.fn());
  cache.observe(view([row]));
  expect(request).not.toHaveBeenCalled();
  const first = cache.open("pin", row);
  expect(cache.open("pin", row)).toBe(first);
  await first;
  cache.observe(view([row], "same"));
  await cache.open("same", row);
  expect(request).toHaveBeenCalledTimes(1);

  const revised = { ...row, detail_revision: "v2" };
  cache.observe(view([revised], "corrected"));
  await cache.open("corrected", revised);
  cache.observe(view([], "withdrawn"));
  cache.observe(view([revised], "restored"));
  await cache.open("restored", revised);
  expect(request).toHaveBeenCalledTimes(3);
  cache.clear();
});
