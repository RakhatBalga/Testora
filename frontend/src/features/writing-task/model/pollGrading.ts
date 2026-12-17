/**
 * Waiting for a Writing review that is graded in the background.
 *
 * With GRADING_MODE=queue the API answers POST /writing/submit (and retry) with
 * 202 and a "queued" submission; a worker grades it. The client polls
 * GET /writing/submissions/{id} with exponential backoff until the status is
 * final (graded or failed) or the timeout passes. A "pending" submission (sync
 * mode: grading still running in another request) is polled the same way.
 */

export const GRADING_POLL = {
  initialDelayMs: 2_000,
  maxDelayMs: 15_000,
  factor: 1.5,
  /** Longer than a normal Gemini review (under a minute) plus a queue wait. */
  timeoutMs: 6 * 60_000,
} as const;

export type PollOptions = {
  signal?: AbortSignal;
  initialDelayMs?: number;
  maxDelayMs?: number;
  factor?: number;
  timeoutMs?: number;
  /** Injected in tests. */
  sleep?: (ms: number, signal?: AbortSignal) => Promise<void>;
  now?: () => number;
};

export type PollResult<T> = {
  /** The last submission seen (null if no request succeeded). */
  submission: T | null;
  /** True when the review was still running at the timeout. */
  timedOut: boolean;
};

export function isGradingInProgress(status: string | undefined): boolean {
  return status === "queued" || status === "pending";
}

/** Delays between polls: initial, initial*factor, ... capped at maxDelayMs. */
export function pollDelays(initialDelayMs: number, factor: number, maxDelayMs: number, count: number): number[] {
  const delays: number[] = [];
  let delay = initialDelayMs;
  for (let i = 0; i < count; i++) {
    delays.push(delay);
    delay = Math.min(Math.round(delay * factor), maxDelayMs);
  }
  return delays;
}

function abortableSleep(ms: number, signal?: AbortSignal): Promise<void> {
  return new Promise((resolve) => {
    if (signal?.aborted) return resolve();
    const timer = setTimeout(done, ms);
    function done() {
      clearTimeout(timer);
      signal?.removeEventListener("abort", done);
      resolve();
    }
    signal?.addEventListener("abort", done, { once: true });
  });
}

export async function pollGrading<T extends { status?: string }>(
  load: () => Promise<T>,
  options: PollOptions = {},
): Promise<PollResult<T>> {
  const {
    signal,
    initialDelayMs = GRADING_POLL.initialDelayMs,
    maxDelayMs = GRADING_POLL.maxDelayMs,
    factor = GRADING_POLL.factor,
    timeoutMs = GRADING_POLL.timeoutMs,
    sleep = abortableSleep,
    now = Date.now,
  } = options;
  const deadline = now() + timeoutMs;
  let delay = initialDelayMs;
  let last: T | null = null;
  while (!signal?.aborted) {
    const wait = Math.min(delay, Math.max(0, deadline - now()));
    await sleep(wait, signal);
    if (signal?.aborted) break;
    try {
      last = await load();
      if (!isGradingInProgress(last.status)) return { submission: last, timedOut: false };
    } catch {
      // A failed poll (network blip, cold start) is not a failed review: keep waiting.
    }
    if (now() >= deadline) return { submission: last, timedOut: true };
    delay = Math.min(Math.round(delay * factor), maxDelayMs);
  }
  return { submission: last, timedOut: false };
}
