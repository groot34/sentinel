/**
 * Derivations over the durable event history / live SSE event stream.
 *
 * Events carry a `stage` in their (already allowlisted) payload for every
 * stage lifecycle event; investigation-level events such as
 * `InvestigationStarted`/`InvestigationCompleted` carry `initial_stage` or
 * nothing at all. These helpers group the flat, chronologically ordered event
 * list by stage without dropping or reordering events.
 */

import type { EventHistoryItem } from "../api/types";
import { humanizeStageName } from "./format";

export type StageEventStatus =
  | "running"
  | "succeeded"
  | "failed"
  | "skipped"
  | "cached";

/** Event type → the stage status it implies. */
const STAGE_STATUS_BY_EVENT: Record<string, StageEventStatus> = {
  StageStarted: "running",
  StageCompleted: "succeeded",
  StageFailed: "failed",
  StageSkipped: "skipped",
  StageCached: "cached",
};

export interface StageEventGroup {
  /** Pipeline stage key, or null for investigation-level lifecycle events. */
  stage: string | null;
  /** Display label ("Investigation" for lifecycle events). */
  label: string;
  events: EventHistoryItem[];
  /** Latest status implied by the group's events, or null if none imply one. */
  status: StageEventStatus | null;
  startedAt: string | null;
  completedAt: string | null;
}

/** Timestamp to display: the domain-event time, falling back to outbox time. */
export function eventTimestamp(event: EventHistoryItem): string {
  return event.timestamp ?? event.created_at;
}

/**
 * The pipeline stage an event belongs to, or null for lifecycle events.
 *
 * Only `payload.stage` counts as stage membership. Investigation-level events
 * may name `initial_stage` / `resume_stage`, but that describes where the run
 * starts, not which stage group the event itself belongs to.
 */
export function eventStage(event: EventHistoryItem): string | null {
  const stage = (event.payload ?? {}).stage;
  return typeof stage === "string" && stage ? stage : null;
}

/** Latest status implied by a stage's events (last status-bearing event wins). */
export function deriveStageStatus(
  events: EventHistoryItem[],
): StageEventStatus | null {
  let status: StageEventStatus | null = null;
  for (const event of events) {
    const next = STAGE_STATUS_BY_EVENT[event.event_type];
    if (next) status = next;
  }
  return status;
}

/**
 * Group events by stage, keeping lifecycle events in their own leading group.
 *
 * Stage groups appear in first-appearance order, which is pipeline order for a
 * normal run. Events inside a group keep their original relative order.
 */
export function groupEventsByStage(
  events: EventHistoryItem[],
): StageEventGroup[] {
  const lifecycle: EventHistoryItem[] = [];
  const stageOrder: string[] = [];
  const byStage = new Map<string, EventHistoryItem[]>();

  for (const event of events) {
    const stage = eventStage(event);
    if (!stage) {
      lifecycle.push(event);
      continue;
    }
    const existing = byStage.get(stage);
    if (existing) existing.push(event);
    else {
      byStage.set(stage, [event]);
      stageOrder.push(stage);
    }
  }

  const groups: StageEventGroup[] = [];

  if (lifecycle.length > 0) {
    groups.push({
      stage: null,
      label: "Investigation",
      events: lifecycle,
      status: null,
      startedAt: eventTimestamp(lifecycle[0]),
      completedAt: eventTimestamp(lifecycle[lifecycle.length - 1]),
    });
  }

  for (const stage of stageOrder) {
    const stageEvents = byStage.get(stage) ?? [];
    const status = deriveStageStatus(stageEvents);
    groups.push({
      stage,
      label: humanizeStageName(stage),
      events: stageEvents,
      status,
      startedAt: stageEvents.length > 0 ? eventTimestamp(stageEvents[0]) : null,
      // A stage still running has no completion time yet.
      completedAt:
        status === "running" || stageEvents.length === 0
          ? null
          : eventTimestamp(stageEvents[stageEvents.length - 1]),
    });
  }

  return groups;
}

export interface StageProgress {
  total: number;
  completed: number;
  running: number;
  failed: number;
}

/** Stage-level progress implied by the grouped events. */
export function stageProgress(groups: StageEventGroup[]): StageProgress {
  const progress: StageProgress = {
    total: 0,
    completed: 0,
    running: 0,
    failed: 0,
  };
  for (const group of groups) {
    if (group.stage === null) continue;
    progress.total += 1;
    if (group.status === "succeeded") progress.completed += 1;
    else if (group.status === "running") progress.running += 1;
    else if (group.status === "failed") progress.failed += 1;
  }
  return progress;
}
