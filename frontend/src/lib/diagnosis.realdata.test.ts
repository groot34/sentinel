/**
 * Regression test over a real backend response.
 *
 * `real_result_inc_02.json` is the verbatim `GET /investigations/{id}/result`
 * payload captured from the running Sentinel API for the real, completed
 * `inc_02_cache_stampede` investigation (evidence, hypotheses and verification
 * results produced by a genuine pipeline run, served from persisted state).
 *
 * It guards the workspace derivations against drift from the real contracts.
 */

import { describe, expect, it } from "vitest";

import type { InvestigationResult } from "../api/types";
import {
  buildEvidenceIndex,
  evidenceSources,
  groupEvidenceBySource,
  hypothesisOutcomes,
  verificationCounts,
} from "./diagnosis";
import realResultJson from "../test/real_result_inc_02.json";

const result = realResultJson as unknown as InvestigationResult;

describe("workspace derivations against a real completed investigation", () => {
  it("reads the persisted result without inventing sections", () => {
    expect(result.investigation_id).toBe("inc_02_cache_stampede");
    expect(result.status).toBe("COMPLETED");
    expect(result.result_available).toBe(true);
    expect(result.evidence).toHaveLength(22);
    expect(result.hypotheses).toHaveLength(4);
    expect(result.verification).toHaveLength(4);
  });

  it("groups real evidence by its backend-declared source", () => {
    expect(evidenceSources(result.evidence)).toEqual([
      "logs",
      "metrics",
      "git_diff",
      "code",
      "config",
    ]);
    const groups = groupEvidenceBySource(result.evidence);
    const counts = Object.fromEntries(
      groups.map((group) => [group.source, group.items.length]),
    );
    expect(counts).toEqual({
      logs: 5,
      metrics: 13,
      git_diff: 2,
      code: 1,
      config: 1,
    });
  });

  it("joins every real hypothesis to its verification and cited evidence", () => {
    const outcomes = hypothesisOutcomes(result);
    expect(outcomes).toHaveLength(4);
    for (const outcome of outcomes) {
      expect(outcome.verification).not.toBeNull();
      expect(outcome.hypothesis.evidence_ids.length).toBeGreaterThan(0);
      // Every cited evidence id must resolve against the real projection.
      expect(outcome.missingEvidenceIds).toEqual([]);
      expect(outcome.evidence).toHaveLength(
        outcome.hypothesis.evidence_ids.length,
      );
    }
  });

  it("uses the real verification verdicts", () => {
    expect(verificationCounts(result)).toEqual({
      confirmed: 4,
      rejected: 0,
      inconclusive: 0,
      unverified: 0,
    });
    for (const verification of result.verification) {
      expect(verification.verdict).toBe("CONFIRMED");
      expect(verification.checks.length).toBeGreaterThan(0);
      for (const check of verification.checks) {
        expect(check.result).toBe("PASS");
        expect(check.reference).toBeTruthy();
      }
    }
  });

  it("inverts real citations so evidence links back to its hypotheses", () => {
    const index = buildEvidenceIndex(result);
    // EV-CODE-002 is cited by HYP-001 in the real run.
    expect(index.citedByHypotheses.get("EV-CODE-002")).toEqual(["HYP-001"]);
    for (const [evidenceId, hypothesisIds] of index.citedByHypotheses) {
      expect(result.evidence.some((item) => item.evidence_id === evidenceId)).toBe(
        true,
      );
      for (const hypothesisId of hypothesisIds) {
        expect(
          result.hypotheses.some((h) => h.hypothesis_id === hypothesisId),
        ).toBe(true);
      }
    }
  });
});
