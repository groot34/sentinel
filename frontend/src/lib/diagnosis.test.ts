import { describe, expect, it } from "vitest";

import {
  buildEvidenceIndex,
  EMPTY_EVIDENCE_FILTER,
  evidenceSources,
  evidenceTypes,
  filterEvidence,
  groupEvidenceBySource,
  hasActiveEvidenceFilter,
  hypothesisOutcomes,
  verificationCounts,
} from "./diagnosis";
import {
  makeEvidence,
  makeHypothesis,
  makeProposal,
  makeResult,
  makeVerification,
} from "../test/fixtures";

describe("buildEvidenceIndex", () => {
  it("inverts the citations declared by hypotheses and proposals", () => {
    const result = makeResult({
      hypotheses: [
        makeHypothesis({ hypothesis_id: "HYP-001", evidence_ids: ["EV-LOG-001"] }),
        makeHypothesis({ hypothesis_id: "HYP-002", evidence_ids: ["EV-LOG-001", "EV-MET-001"] }),
      ],
      proposals: [makeProposal({ evidence_ids: ["EV-MET-001"] })],
    });

    const index = buildEvidenceIndex(result);

    expect(index.byId.get("EV-LOG-001")?.evidence_id).toBe("EV-LOG-001");
    expect(index.citedByHypotheses.get("EV-LOG-001")).toEqual(["HYP-001", "HYP-002"]);
    expect(index.citedByHypotheses.get("EV-MET-001")).toEqual(["HYP-002"]);
    expect(index.citedByProposals.get("EV-MET-001")).toEqual(["FIX-001"]);
    expect(index.citedByHypotheses.get("EV-UNKNOWN")).toBeUndefined();
  });

  it("indexes verification checks that cite each evidence item", () => {
    const result = makeResult({
      verification: [
        makeVerification({
          hypothesis_id: "HYP-001",
          checks: [
            {
              check_id: "CHK-001",
              description: "TTL check",
              result: "PASS",
              reference: null,
              detail: null,
              evidence_ids: ["EV-LOG-001", "EV-MET-001"],
            },
          ],
        }),
      ],
    });

    const index = buildEvidenceIndex(result);
    expect(index.verifiedBy.get("EV-LOG-001")).toEqual([
      {
        hypothesis_id: "HYP-001",
        check_id: "CHK-001",
        description: "TTL check",
        result: "PASS",
      },
    ]);
    expect(index.verifiedBy.get("EV-MET-001")).toHaveLength(1);
    expect(index.verifiedBy.get("EV-UNKNOWN")).toBeUndefined();
  });

  it("does not duplicate a repeated citation from the same hypothesis", () => {
    const result = makeResult({
      hypotheses: [makeHypothesis({ evidence_ids: ["EV-LOG-001", "EV-LOG-001"] })],
    });
    expect(buildEvidenceIndex(result).citedByHypotheses.get("EV-LOG-001")).toEqual([
      "HYP-001",
    ]);
  });
});

describe("hypothesisOutcomes", () => {
  it("joins a hypothesis with its verification and resolved evidence", () => {
    const result = makeResult();
    const [outcome] = hypothesisOutcomes(result);

    expect(outcome.verification?.verdict).toBe("CONFIRMED");
    expect(outcome.evidence.map((item) => item.evidence_id)).toEqual(["EV-LOG-001"]);
    expect(outcome.missingEvidenceIds).toEqual([]);
  });

  it("reports cited evidence that is missing from the projection", () => {
    const result = makeResult({
      hypotheses: [makeHypothesis({ evidence_ids: ["EV-LOG-001", "EV-GONE-999"] })],
    });
    const [outcome] = hypothesisOutcomes(result);

    expect(outcome.evidence.map((item) => item.evidence_id)).toEqual(["EV-LOG-001"]);
    expect(outcome.missingEvidenceIds).toEqual(["EV-GONE-999"]);
  });

  it("leaves verification null when the backend persisted none", () => {
    const result = makeResult({ verification: [] });
    expect(hypothesisOutcomes(result)[0].verification).toBeNull();
  });
});

describe("verificationCounts", () => {
  it("counts each real backend verdict and reports unverified hypotheses", () => {
    const result = makeResult({
      hypotheses: [
        makeHypothesis({ hypothesis_id: "HYP-001" }),
        makeHypothesis({ hypothesis_id: "HYP-002" }),
        makeHypothesis({ hypothesis_id: "HYP-003" }),
        makeHypothesis({ hypothesis_id: "HYP-004" }),
      ],
      verification: [
        makeVerification({ hypothesis_id: "HYP-001", verdict: "CONFIRMED" }),
        makeVerification({ hypothesis_id: "HYP-002", verdict: "REJECTED" }),
        makeVerification({ hypothesis_id: "HYP-003", verdict: "INCONCLUSIVE" }),
      ],
    });

    expect(verificationCounts(result)).toEqual({
      confirmed: 1,
      rejected: 1,
      inconclusive: 1,
      unverified: 1,
    });
  });
});

describe("evidence grouping and filtering", () => {
  const evidence = [
    makeEvidence({ evidence_id: "EV-LOG-001", source: "logs", type: "error" }),
    makeEvidence({ evidence_id: "EV-MET-001", source: "metrics", type: "spike" }),
    makeEvidence({ evidence_id: "EV-MET-002", source: "metrics", type: "drop" }),
    makeEvidence({ evidence_id: "EV-CODE-001", source: "git_diff", type: "added_code" }),
  ];

  it("groups by source in first-seen order", () => {
    expect(groupEvidenceBySource(evidence).map((group) => group.source)).toEqual([
      "logs",
      "metrics",
      "git_diff",
    ]);
    expect(evidenceSources(evidence)).toEqual(["logs", "metrics", "git_diff"]);
  });

  it("lists distinct types in first-seen order", () => {
    expect(evidenceTypes(evidence)).toEqual(["error", "spike", "drop", "added_code"]);
  });

  it("treats a missing source as 'unknown'", () => {
    const groups = groupEvidenceBySource([makeEvidence({ source: null })]);
    expect(groups[0].source).toBe("unknown");
  });

  it("filters by source, type and free-text query", () => {
    expect(
      filterEvidence(evidence, { ...EMPTY_EVIDENCE_FILTER, source: "metrics" }).map(
        (item) => item.evidence_id,
      ),
    ).toEqual(["EV-MET-001", "EV-MET-002"]);

    expect(
      filterEvidence(evidence, { ...EMPTY_EVIDENCE_FILTER, type: "drop" }).map(
        (item) => item.evidence_id,
      ),
    ).toEqual(["EV-MET-002"]);

    const query = filterEvidence(evidence, {
      ...EMPTY_EVIDENCE_FILTER,
      query: "EV-CODE",
    });
    expect(query.map((item) => item.evidence_id)).toEqual(["EV-CODE-001"]);
  });

  it("matches the query case-insensitively across readable fields", () => {
    const matches = filterEvidence(evidence, {
      ...EMPTY_EVIDENCE_FILTER,
      query: "application.log",
    });
    expect(matches.length).toBe(4);
  });

  it("reports whether any filter is active", () => {
    expect(hasActiveEvidenceFilter(EMPTY_EVIDENCE_FILTER)).toBe(false);
    expect(hasActiveEvidenceFilter({ ...EMPTY_EVIDENCE_FILTER, query: "  " })).toBe(false);
    expect(hasActiveEvidenceFilter({ ...EMPTY_EVIDENCE_FILTER, source: "logs" })).toBe(true);
  });
});
