import { expect, it, vi } from "vitest";
import { isGradingInProgress, pollDelays, pollGrading } from "./pollGrading";

type Sub = { id: number; status: string };

function fakeClock() {
  let t = 0;
  const sleeps: number[] = [];
  return {
    sleeps,
    now: () => t,
    sleep: async (ms: number) => {
      sleeps.push(ms);
      t += ms;
    },
  };
}

it("treats queued and pending as in progress", () => {
  expect(isGradingInProgress("queued")).toBe(true);
  expect(isGradingInProgress("pending")).toBe(true);
  expect(isGradingInProgress("graded")).toBe(false);
  expect(isGradingInProgress("failed")).toBe(false);
});

it("backs off exponentially up to the cap", () => {
  expect(pollDelays(2_000, 1.5, 15_000, 7)).toEqual([2_000, 3_000, 4_500, 6_750, 10_125, 15_000, 15_000]);
});

it("polls until the review is graded", async () => {
  const clock = fakeClock();
  const statuses = ["queued", "pending", "graded"];
  const load = vi.fn(async (): Promise<Sub> => ({ id: 1, status: statuses.shift()! }));

  const result = await pollGrading(load, { ...clock, initialDelayMs: 1_000, factor: 2, maxDelayMs: 3_000 });

  expect(result).toEqual({ submission: { id: 1, status: "graded" }, timedOut: false });
  expect(load).toHaveBeenCalledTimes(3);
  expect(clock.sleeps).toEqual([1_000, 2_000, 3_000]);
});

it("stops on a failed review and keeps polling through request errors", async () => {
  const clock = fakeClock();
  const load = vi
    .fn<() => Promise<Sub>>()
    .mockRejectedValueOnce(new Error("offline"))
    .mockResolvedValueOnce({ id: 1, status: "failed" });

  const result = await pollGrading(load, clock);

  expect(result.submission?.status).toBe("failed");
  expect(result.timedOut).toBe(false);
});

it("gives up at the timeout with the last state", async () => {
  const clock = fakeClock();
  const load = vi.fn(async (): Promise<Sub> => ({ id: 1, status: "queued" }));

  const result = await pollGrading(load, { ...clock, initialDelayMs: 1_000, factor: 2, maxDelayMs: 4_000, timeoutMs: 10_000 });

  expect(result).toEqual({ submission: { id: 1, status: "queued" }, timedOut: true });
  expect(clock.now()).toBe(10_000);
  expect(clock.sleeps).toEqual([1_000, 2_000, 4_000, 3_000]);
});

it("stops without a result when aborted", async () => {
  const controller = new AbortController();
  const load = vi.fn(async (): Promise<Sub> => {
    controller.abort();
    return { id: 1, status: "queued" };
  });

  const result = await pollGrading(load, { signal: controller.signal, sleep: async () => {} });

  expect(result.timedOut).toBe(false);
  expect(load).toHaveBeenCalledTimes(1);
});
