import { describe, expect, it } from "vitest";

import {
  causalRoleLabel,
  certaintySections,
  hasExplanation,
  knowledgeReferenceLocation,
  knowledgeReferencesVisible,
  rootCauseOutcome,
  unresolvedKindLabel,
  unresolvedQuestions,
} from "./explanation";
import {
  makeExplanation,
  makeExplanationHypothesis,
  makeHypothesis,
  makeKnowledgeReference,
  makeKnowledgeReferences,
  makeResult,
  makeUnresolvedQuestion,
  makeVerification,
} from "../test/fixtures";

describe("causalRoleLabel", () => {
  it("labels known roles and hides unlabeled/absent roles", () => {
    expect(causalRoleLabel("root_cause")).toBe("root cause");
    expect(causalRoleLabel("contributing_factor")).toBe("contributing factor");
    expect(causalRoleLabel("symptom")).toBe("symptom");
    expect(causalRoleLabel("unlabeled")).toBeNull();
    expect(causalRoleLabel(null)).toBeNull();
    expect(causalRoleLabel(undefined)).toBeNull();
  });
});

describe("certaintySections", () => {
  it("returns no sections for legacy results without an explanation", () => {
    expect(certaintySections(makeResult())).toEqual([]);
    expect(hasExplanation(makeResult())).toBe(false);
  });

  it("partitions hypotheses into disjoint certainty sections", () => {
    const result = makeResult({
      hypotheses: [
        makeHypothesis({ hypothesis_id: "HYP-001", causal_role: "root_cause" }),
        makeHypothesis({ hypothesis_id: "HYP-002", causal_role: "contributing_factor" }),
        makeHypothesis({ hypothesis_id: "HYP-003", causal_role: "symptom" }),
        makeHypothesis({ hypothesis_id: "HYP-004" }),
        makeHypothesis({ hypothesis_id: "HYP-005" }),
      ],
      verification: [
        makeVerification({ hypothesis_id: "HYP-001", verdict: "CONFIRMED" }),
        makeVerification({ hypothesis_id: "HYP-002", verdict: "CONFIRMED" }),
        makeVerification({ hypothesis_id: "HYP-003", verdict: "INCONCLUSIVE" }),
        makeVerification({ hypothesis_id: "HYP-004", verdict: "INCONCLUSIVE" }),
        makeVerification({ hypothesis_id: "HYP-005", verdict: "REJECTED" }),
      ],
      explanation: makeExplanation({
        root_cause: makeExplanationHypothesis({ hypothesis_id: "HYP-001" }),
        confirmed_findings: [
          makeExplanationHypothesis({ hypothesis_id: "HYP-001" }),
          makeExplanationHypothesis({
            hypothesis_id: "HYP-002",
            causal_role: "contributing_factor",
          }),
        ],
        contributing_factors: [
          makeExplanationHypothesis({
            hypothesis_id: "HYP-002",
            causal_role: "contributing_factor",
          }),
        ],
        symptoms: [
          makeExplanationHypothesis({
            hypothesis_id: "HYP-003",
            causal_role: "symptom",
            verdict: "INCONCLUSIVE",
          }),
        ],
        likely_causes: [
          makeExplanationHypothesis({
            hypothesis_id: "HYP-004",
            causal_role: "unlabeled",
            verdict: "INCONCLUSIVE",
          }),
        ],
        rejected: [
          makeExplanationHypothesis({
            hypothesis_id: "HYP-005",
            verdict: "REJECTED",
          }),
        ],
      }),
    });

    const sections = certaintySections(result);
    const byKey = new Map(sections.map((s) => [s.key, s]));

    // Root cause excluded from confirmed findings; HYP-002 confirmed wins
    // over its contributing-factor label.
    expect(byKey.get("confirmed")?.outcomes.map((o) => o.hypothesis.hypothesis_id))
      .toEqual(["HYP-002"]);
    // HYP-003 is an inconclusive symptom → symptoms group claims it before
    // the generic likely-causes lens.
    expect(byKey.get("symptoms")?.outcomes.map((o) => o.hypothesis.hypothesis_id))
      .toEqual(["HYP-003"]);
    expect(byKey.get("likely")?.outcomes.map((o) => o.hypothesis.hypothesis_id))
      .toEqual(["HYP-004"]);
    expect(byKey.get("rejected")?.outcomes.map((o) => o.hypothesis.hypothesis_id))
      .toEqual(["HYP-005"]);

    // Every hypothesis rendered exactly once across all sections.
    const all = sections.flatMap((s) =>
      s.outcomes.map((o) => o.hypothesis.hypothesis_id),
    );
    expect(all.sort()).toEqual(["HYP-002", "HYP-003", "HYP-004", "HYP-005"]);
  });

  it("keeps unplaced hypotheses visible under a fallback section", () => {
    const result = makeResult({
      hypotheses: [makeHypothesis({ hypothesis_id: "HYP-009" })],
      verification: [],
      explanation: makeExplanation({
        root_cause: null,
        confirmed_findings: [],
        likely_causes: [],
        contributing_factors: [],
        symptoms: [],
        rejected: [],
      }),
    });
    const sections = certaintySections(result);
    expect(sections).toHaveLength(1);
    expect(sections[0].title).toBe("Unverified");
    expect(sections[0].outcomes[0].hypothesis.hypothesis_id).toBe("HYP-009");
  });
});

describe("rootCauseOutcome", () => {
  it("joins the selected root cause to its full hypothesis outcome", () => {
    const result = makeResult({
      explanation: makeExplanation(),
    });
    const outcome = rootCauseOutcome(result);
    expect(outcome?.hypothesis.hypothesis_id).toBe("HYP-001");
    expect(outcome?.verification?.verdict).toBe("CONFIRMED");
  });

  it("returns null when no confirmed root cause was established", () => {
    const result = makeResult({
      explanation: makeExplanation({ root_cause: null }),
    });
    expect(rootCauseOutcome(result)).toBeNull();
  });
});

describe("unresolvedQuestions", () => {
  it("passes through the backend-derived questions only", () => {
    const question = makeUnresolvedQuestion();
    const result = makeResult({
      explanation: makeExplanation({
        unresolved_questions: [question],
      }),
    });
    expect(unresolvedQuestions(result)).toEqual([question]);
    expect(unresolvedQuestions(makeResult())).toEqual([]);
  });

  it("labels known kinds and falls back for unknown kinds", () => {
    expect(unresolvedKindLabel("inconclusive_verification")).toBe(
      "Inconclusive verification",
    );
    expect(unresolvedKindLabel("stage_incomplete")).toBe("Incomplete stage");
    expect(unresolvedKindLabel("something_new")).toBe("Open question");
  });
});

describe("knowledge references", () => {
  it("is visible for ok/skipped/unavailable and hidden for none/absent", () => {
    expect(knowledgeReferencesVisible(makeKnowledgeReferences())).toBe(true);
    expect(
      knowledgeReferencesVisible(makeKnowledgeReferences({ status: "skipped" })),
    ).toBe(true);
    expect(
      knowledgeReferencesVisible(makeKnowledgeReferences({ status: "unavailable" })),
    ).toBe(true);
    expect(
      knowledgeReferencesVisible(makeKnowledgeReferences({ status: "none" })),
    ).toBe(false);
    expect(knowledgeReferencesVisible(null)).toBe(false);
    expect(knowledgeReferencesVisible(undefined)).toBe(false);
  });

  it("prefers repo/path for the location and falls back to uri", () => {
    expect(
      knowledgeReferenceLocation(makeKnowledgeReference()),
    ).toBe("acme/platform/runbooks/cache-stampede.md");
    expect(
      knowledgeReferenceLocation(
        makeKnowledgeReference({ repo_full_name: null, path: null }),
      ),
    ).toBe("doc://runbooks/cache-stampede.md");
  });
});
