import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { useGradingPoll } from "./useGradingPoll";

type Sub = { id: number; status: string };

beforeEach(() => vi.useFakeTimers());
afterEach(() => vi.useRealTimers());

it("polls a queued submission and hands over the graded one", async () => {
  const queued: Sub = { id: 7, status: "queued" };
  const load = vi.fn(async (id: number): Promise<Sub> => ({ id, status: "graded" }));
  const onUpdate = vi.fn();

  const { result } = renderHook(() => useGradingPoll(queued, load, onUpdate));
  expect(result.current.polling).toBe(true);

  await act(async () => {
    await vi.advanceTimersByTimeAsync(2_000);
  });

  expect(load).toHaveBeenCalledWith(7);
  expect(onUpdate).toHaveBeenCalledWith({ id: 7, status: "graded" });
});

it("does not poll a finished submission", async () => {
  const load = vi.fn();
  const { result } = renderHook(() => useGradingPoll({ id: 1, status: "graded" }, load, vi.fn()));

  await act(async () => {
    await vi.advanceTimersByTimeAsync(60_000);
  });

  expect(result.current.polling).toBe(false);
  expect(load).not.toHaveBeenCalled();
});

it("reports a timeout and stops polling", async () => {
  const queued: Sub = { id: 3, status: "queued" };
  const load = vi.fn(async (): Promise<Sub> => ({ id: 3, status: "queued" }));
  let current = queued;
  const onUpdate = vi.fn((sub: Sub) => {
    current = sub;
  });
  const { result, rerender } = renderHook(() => useGradingPoll(current, load, onUpdate));

  await act(async () => {
    await vi.advanceTimersByTimeAsync(7 * 60_000);
  });
  rerender(); // the page re-renders with the last loaded submission

  expect(current).not.toBe(queued);
  expect(result.current).toEqual({ polling: false, timedOut: true });
  const calls = load.mock.calls.length;
  await act(async () => {
    await vi.advanceTimersByTimeAsync(60_000);
  });
  expect(load).toHaveBeenCalledTimes(calls);
});
