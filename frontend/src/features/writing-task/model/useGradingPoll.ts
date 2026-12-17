"use client";

import { useEffect, useRef, useState } from "react";
import { isGradingInProgress, pollGrading } from "./pollGrading";

/**
 * Polls a submission while it is queued or being graded and reports the final
 * state through `onUpdate`. Returns `timedOut` once the review is still running
 * after the poll timeout; giving the hook a new submission object (a manual
 * refresh or a retry) starts polling again.
 */
export function useGradingPoll<T extends { id: number; status?: string }>(
  submission: T | null,
  load: (id: number) => Promise<T>,
  onUpdate: (submission: T) => void,
): { polling: boolean; timedOut: boolean } {
  const [timedOutOn, setTimedOutOn] = useState<T | null>(null);
  const callbacks = useRef({ load, onUpdate });
  useEffect(() => {
    callbacks.current = { load, onUpdate };
  });

  const timedOut = submission !== null && timedOutOn === submission;
  const polling = submission !== null && isGradingInProgress(submission.status) && !timedOut;

  useEffect(() => {
    if (!polling || submission === null) return;
    const controller = new AbortController();
    const id = submission.id;
    pollGrading(() => callbacks.current.load(id), { signal: controller.signal }).then((result) => {
      if (controller.signal.aborted) return;
      const latest = result.submission ?? submission;
      if (result.timedOut) setTimedOutOn(latest);
      if (latest !== submission) callbacks.current.onUpdate(latest);
    });
    return () => controller.abort();
  }, [polling, submission]);

  return { polling, timedOut };
}
