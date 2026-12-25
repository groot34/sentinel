import { describe, expect, it } from "vitest";

import {
  deriveStageStatus,
  eventStage,
  eventTimestamp,
  groupEventsByStage,
  stageProgress,
} from "./events";
import { makeEvent } from "../test/fixtures";

describe("eventStage", () => {
  it("reads the stage key from stage events", () => {
    expect(eventStage(makeEvent("e1", "StageStarted", { stage: "logs" }))).toBe("logs");
  });

  it("treats investigation-level events as stage-less even when they name a stage", () => {
    // `initial_stage` / `resume_stage` describe where a run starts, not which
    // stage group the event belongs to.
    expect(
      eventStage(makeEvent("e1", "InvestigationStarted", { initial_stage: "logs" })),
    ).toBeNull();
    expect(
      eventStage(makeEvent("e2", "InvestigationResumed", { resume_stage: "metrics" })),
    ).toBeNull();
  });

  it("returns null for lifecycle events without a stage", () => {
    expect(eventStage(makeEvent("e1", "InvestigationCompleted", { status: "COMPLETED" }))).toBeNull();
  });
});

describe("eventTimestamp", () => {
  it("prefers the domain-event timestamp over the outbox insertion time", () => {
    const event = makeEvent("e1", "StageStarted", {}, {
      timestamp: "2026-01-01T00:00:05Z",
      created_at: "2026-01-01T00:00:09Z",
    });
    expect(eventTimestamp(event)).toBe("2026-01-01T00:00:05Z");
  });

  it("falls back to created_at when there is no domain timestamp", () => {
    const event = makeEvent("e1", "StageStarted", {}, { timestamp: null });
    expect(eventTimestamp(event)).toBe("2026-08-28T14:04:00Z");
  });
});

describe("deriveStageStatus", () => {
  it("uses the last status-bearing event", () => {
    expect(
      deriveStageStatus([
        makeEvent("e1", "StageStarted", { stage: "logs" }),
        makeEvent("e2", "StageCompleted", { stage: "logs" }),
      ]),
    ).toBe("succeeded");
  });

  it("returns running while a stage has only started", () => {
    expect(deriveStageStatus([makeEvent("e1", "StageStarted", { stage: "logs" })])).toBe("running");
  });

  it("returns null when no event implies a status", () => {
    expect(deriveStageStatus([makeEvent("e1", "Unknown", {})])).toBeNull();
  });
});

describe("groupEventsByStage", () => {
  it("puts lifecycle events in a leading group and stages in first-seen order", () => {
    const events = [
      makeEvent("e1", "InvestigationStarted", { initial_stage: "logs" }),
      makeEvent("e2", "StageStarted", { stage: "logs" }),
      makeEvent("e3", "StageCompleted", { stage: "logs" }),
      makeEvent("e4", "StageStarted", { stage: "metrics" }),
      makeEvent("e5", "StageCompleted", { stage: "metrics" }),
      makeEvent("e6", "InvestigationCompleted", { status: "COMPLETED" }),
    ];

    const groups = groupEventsByStage(events);

    expect(groups.map((group) => group.stage)).toEqual([null, "logs", "metrics"]);
    expect(groups[0].label).toBe("Investigation");
    expect(groups[0].events.map((event) => event.event_id)).toEqual(["e1", "e6"]);
    expect(groups[0].completedAt).toBe("2026-08-28T14:04:00Z");
    expect(groups[1].status).toBe("succeeded");
    expect(groups[2].label).toBe("Metrics");
  });

  it("keeps a running stage without a completion time", () => {
    const groups = groupEventsByStage([
      makeEvent("e1", "StageStarted", { stage: "code" }),
    ]);

    expect(groups).toHaveLength(1);
    expect(groups[0].stage).toBe("code");
    expect(groups[0].status).toBe("running");
    expect(groups[0].completedAt).toBeNull();
  });

  it("preserves event order within a stage group", () => {
    const groups = groupEventsByStage([
      makeEvent("e1", "StageStarted", { stage: "logs" }),
      makeEvent("e2", "StageFailed", { stage: "logs", error: "boom" }),
    ]);
    expect(groups[0].events.map((event) => event.event_id)).toEqual(["e1", "e2"]);
    expect(groups[0].status).toBe("failed");
  });

  it("returns no groups for an empty event list", () => {
    expect(groupEventsByStage([])).toEqual([]);
  });
});

describe("stageProgress", () => {
  it("counts stage groups by their latest status", () => {
    const groups = groupEventsByStage([
      makeEvent("e1", "StageStarted", { stage: "logs" }),
      makeEvent("e2", "StageCompleted", { stage: "logs" }),
      makeEvent("e3", "StageStarted", { stage: "metrics" }),
      makeEvent("e4", "StageFailed", { stage: "metrics", error: "boom" }),
      makeEvent("e5", "StageStarted", { stage: "code" }),
    ]);

    expect(stageProgress(groups)).toEqual({
      total: 3,
      completed: 1,
      running: 1,
      failed: 1,
    });
  });
});
