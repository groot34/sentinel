import { describe, expect, it } from "vitest";

import type { ApprovalRecord } from "../api/types";
import { makeProposal } from "../test/fixtures";
import {
  hasRenderablePatch,
  indexApprovalsByProposal,
  isAutomatedDefaultApproval,
  parseUnifiedDiff,
  proposalView,
  proposalViews,
  upsertApproval,
} from "./proposals";

function makeApproval(overrides: Partial<ApprovalRecord> = {}): ApprovalRecord {
  return {
    proposal_id: "FIX-001",
    status: "REJECTED",
    decision: "rejected",
    approved_by: "human",
    timestamp: "2026-08-28T15:00:00Z",
    notes: "Defaulting to rejected: no interactive reviewer.",
    ...overrides,
  };
}

describe("isAutomatedDefaultApproval", () => {
  it("detects the non-interactive gate's default record", () => {
    expect(isAutomatedDefaultApproval(makeApproval())).toBe(true);
  });

  it("is case-insensitive on the note fragment", () => {
    expect(
      isAutomatedDefaultApproval(
        makeApproval({ notes: "DEFAULTING TO REJECTED by the gate" }),
      ),
    ).toBe(true);
  });

  it("treats a hand-written human decision as a real decision", () => {
    expect(
      isAutomatedDefaultApproval(
        makeApproval({ approved_by: "dana", notes: "Reviewed and accepted." }),
      ),
    ).toBe(false);
  });

  it("requires the automated reviewer identity", () => {
    expect(
      isAutomatedDefaultApproval(
        makeApproval({ approved_by: "sentinel-gate" }),
      ),
    ).toBe(false);
  });

  it("is false when nothing has been recorded", () => {
    expect(isAutomatedDefaultApproval(null)).toBe(false);
    expect(isAutomatedDefaultApproval(undefined)).toBe(false);
  });
});

describe("indexApprovalsByProposal / upsertApproval", () => {
  it("indexes records by proposal id", () => {
    const index = indexApprovalsByProposal([
      makeApproval({ proposal_id: "FIX-001" }),
      makeApproval({ proposal_id: "FIX-002" }),
    ]);

    expect(index.get("FIX-002")?.proposal_id).toBe("FIX-002");
  });

  it("appends a record for a proposal that has none", () => {
    const next = upsertApproval([makeApproval()], makeApproval({ proposal_id: "FIX-002" }));

    expect(next.map((item) => item.proposal_id)).toEqual(["FIX-001", "FIX-002"]);
  });

  it("replaces the existing record for the same proposal", () => {
    const next = upsertApproval(
      [makeApproval({ notes: "old" })],
      makeApproval({ status: "APPROVED", decision: "approved", notes: "new" }),
    );

    expect(next).toHaveLength(1);
    expect(next[0].notes).toBe("new");
  });
});

describe("proposalView", () => {
  it("awaits a decision when nothing is recorded", () => {
    const view = proposalView(makeProposal(), []);

    expect(view.approval).toBeNull();
    expect(view.awaitingDecision).toBe(true);
    expect(view.terminal).toBe(false);
    expect(view.effectiveStatus).toBe("PROPOSED");
  });

  it("still awaits a decision when only the automated record exists", () => {
    const view = proposalView(makeProposal(), [makeApproval()]);

    expect(view.awaitingDecision).toBe(true);
    expect(view.terminal).toBe(false);
    expect(view.effectiveStatus).toBe("PROPOSED");
  });

  it("treats a real human decision as terminal and shows its status", () => {
    const view = proposalView(makeProposal(), [
      makeApproval({ status: "APPROVED", decision: "approved", approved_by: "dana" }),
    ]);

    expect(view.awaitingDecision).toBe(false);
    expect(view.terminal).toBe(true);
    expect(view.effectiveStatus).toBe("APPROVED");
  });

  it("joins several proposals with their own records", () => {
    const views = proposalViews(
      [makeProposal({ proposal_id: "FIX-001" }), makeProposal({ proposal_id: "FIX-002" })],
      [makeApproval({ proposal_id: "FIX-002", approved_by: "dana" })],
    );

    expect(views[0].terminal).toBe(false);
    expect(views[1].terminal).toBe(true);
  });
});

describe("hasRenderablePatch", () => {
  it("is false for missing or blank patches", () => {
    expect(hasRenderablePatch(null)).toBe(false);
    expect(hasRenderablePatch(undefined)).toBe(false);
    expect(hasRenderablePatch("   \n ")).toBe(false);
  });

  it("is true for real patch text", () => {
    expect(hasRenderablePatch("--- a/f\n+++ b/f\n@@ -1 +1 @@\n-old\n+new\n")).toBe(
      true,
    );
  });
});

describe("parseUnifiedDiff", () => {
  it("classifies every line kind without altering the text", () => {
    const patch = [
      "--- a/service/app.py",
      "+++ b/service/app.py",
      "@@ -22,1 +22,1 @@",
      "-        ttl = 5",
      "+        ttl = 3600",
      " context",
    ].join("\n");

    expect(parseUnifiedDiff(patch)).toEqual([
      { kind: "meta", text: "--- a/service/app.py" },
      { kind: "meta", text: "+++ b/service/app.py" },
      { kind: "hunk", text: "@@ -22,1 +22,1 @@" },
      { kind: "remove", text: "-        ttl = 5" },
      { kind: "add", text: "+        ttl = 3600" },
      { kind: "context", text: " context" },
    ]);
  });

  it("drops a single trailing newline but keeps interior blank lines", () => {
    expect(parseUnifiedDiff("a\n\nb\n")).toEqual([
      { kind: "context", text: "a" },
      { kind: "context", text: "" },
      { kind: "context", text: "b" },
    ]);
  });

  it("returns nothing for an empty patch", () => {
    expect(parseUnifiedDiff("")).toEqual([]);
  });
});
