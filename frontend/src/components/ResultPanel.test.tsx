import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";

import { ResultPanel } from "./ResultPanel";
import {
  makeExplanation,
  makeExplanationHypothesis,
  makeEvidence,
  makeHypothesis,
  makeKnowledgeReferences,
  makeProposal,
  makeProposalRelationship,
  makeResult,
  makeUnresolvedQuestion,
  makeVerification,
} from "../test/fixtures";

describe("ResultPanel", () => {
  it("summarizes hypotheses, evidence and proposals from the persisted result", () => {
    render(<ResultPanel result={makeResult()} />);

    expect(screen.getByText("Hypotheses")).toBeInTheDocument();
    expect(screen.getByText("Confirmed")).toBeInTheDocument();
    expect(screen.getByText("Fix proposals")).toBeInTheDocument();
    expect(
      screen.getByRole("heading", { name: "Hypotheses and verification" }),
    ).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Evidence" })).toBeInTheDocument();
  });

  it("focuses the matching evidence card when a hypothesis evidence chip is activated", async () => {
    const user = userEvent.setup();
    const result = makeResult({
      hypotheses: [makeHypothesis({ hypothesis_id: "HYP-001", evidence_ids: ["EV-MET-001"] })],
      evidence: [
        makeEvidence({ evidence_id: "EV-MET-001", source: "metrics", type: "spike" }),
        makeEvidence({ evidence_id: "EV-LOG-001", source: "logs" }),
      ],
      verification: [
        makeVerification({ hypothesis_id: "HYP-001", checks: [] }),
      ],
      proposals: [],
    });

    render(<ResultPanel result={result} />);

    expect(document.getElementById("evidence-EV-MET-001")).not.toHaveClass(
      "evidence__item--focus",
    );

    await user.click(screen.getByRole("button", { name: /EV-MET-001/ }));

    expect(document.getElementById("evidence-EV-MET-001")).toHaveClass(
      "evidence__item--focus",
    );
  });

  it("keeps the mandatory human approval notice on fix proposals", () => {
    render(<ResultPanel result={makeResult()} />);

    expect(
      screen.getByText("AWAITING HUMAN APPROVAL — this fix has not been applied."),
    ).toBeInTheDocument();
    expect(screen.getByText("Fix proposals (awaiting human approval)")).toBeInTheDocument();
  });

  it("shows a neutral message when nothing has been persisted yet", () => {
    render(
      <ResultPanel
        result={makeResult({
          result_available: false,
          hypotheses: [],
          evidence: [],
          verification: [],
          proposals: [],
        })}
      />,
    );

    expect(
      screen.getByText(/No diagnosis has been persisted yet/),
    ).toBeInTheDocument();
  });

  /* ── Mission 30.2: explanation & certainty projection ─────────────── */

  it("renders the confirmed root cause prominently", () => {
    render(
      <ResultPanel
        result={makeResult({
          explanation: makeExplanation(),
        })}
      />,
    );

    expect(
      screen.getByRole("heading", { name: "Root cause" }),
    ).toBeInTheDocument();
    expect(screen.getByText("Established")).toBeInTheDocument();
    expect(screen.getByText("root cause")).toBeInTheDocument();
  });

  it("states when no confirmed root cause was established", () => {
    render(
      <ResultPanel
        result={makeResult({
          explanation: makeExplanation({ root_cause: null }),
        })}
      />,
    );

    expect(
      screen.getByText(/No confirmed root cause has been established/),
    ).toBeInTheDocument();
    expect(screen.getByText("Not established")).toBeInTheDocument();
  });

  it("groups hypotheses into certainty sections when an explanation exists", () => {
    render(
      <ResultPanel
        result={makeResult({
          hypotheses: [
            makeHypothesis({ hypothesis_id: "HYP-001", causal_role: "root_cause" }),
            makeHypothesis({ hypothesis_id: "HYP-002", causal_role: "symptom" }),
            makeHypothesis({ hypothesis_id: "HYP-003" }),
            makeHypothesis({ hypothesis_id: "HYP-004" }),
          ],
          verification: [
            makeVerification({ hypothesis_id: "HYP-001", verdict: "CONFIRMED" }),
            makeVerification({ hypothesis_id: "HYP-002", verdict: "REJECTED" }),
            makeVerification({ hypothesis_id: "HYP-003", verdict: "INCONCLUSIVE" }),
            makeVerification({ hypothesis_id: "HYP-004", verdict: "CONFIRMED" }),
          ],
          explanation: makeExplanation({
            root_cause: makeExplanationHypothesis({ hypothesis_id: "HYP-001" }),
            confirmed_findings: [
              makeExplanationHypothesis({ hypothesis_id: "HYP-001" }),
              makeExplanationHypothesis({
                hypothesis_id: "HYP-004",
                causal_role: "unlabeled",
              }),
            ],
            likely_causes: [
              makeExplanationHypothesis({
                hypothesis_id: "HYP-003",
                causal_role: "unlabeled",
                verdict: "INCONCLUSIVE",
              }),
            ],
            rejected: [
              makeExplanationHypothesis({
                hypothesis_id: "HYP-002",
                causal_role: "symptom",
                verdict: "REJECTED",
              }),
            ],
          }),
        })}
      />,
    );

    expect(screen.getByText("Confirmed findings")).toBeInTheDocument();
    expect(screen.getByText("Likely causes")).toBeInTheDocument();
    expect(screen.getByText("Rejected hypotheses")).toBeInTheDocument();
    // HYP-002 is rejected — its card renders exactly once, under rejected.
    expect(document.getElementById("hypothesis-HYP-002")).not.toBeNull();
    expect(screen.queryByText("Symptoms")).not.toBeInTheDocument();
    // HYP-003's INCONCLUSIVE badge stays visible inside Likely causes.
    expect(screen.getAllByText("INCONCLUSIVE").length).toBeGreaterThan(0);
  });

  it("renders causal-role badges on hypothesis cards", () => {
    render(
      <ResultPanel
        result={makeResult({
          hypotheses: [
            makeHypothesis({
              hypothesis_id: "HYP-001",
              causal_role: "contributing_factor",
            }),
          ],
        })}
      />,
    );

    expect(screen.getByText("contributing factor")).toBeInTheDocument();
  });

  it("renders unresolved questions supplied by the explanation", () => {
    render(
      <ResultPanel
        result={makeResult({
          explanation: makeExplanation({
            unresolved_questions: [
              makeUnresolvedQuestion({ hypothesis_id: "HYP-001" }),
            ],
          }),
        })}
      />,
    );

    expect(
      screen.getByRole("heading", { name: "Unresolved questions" }),
    ).toBeInTheDocument();
    expect(screen.getByText("Inconclusive verification")).toBeInTheDocument();
    expect(
      screen.getByText("Retry policy hypothesis could not be verified."),
    ).toBeInTheDocument();
  });

  it("renders knowledge references as contextual background, not evidence", () => {
    render(
      <ResultPanel
        result={makeResult({
          knowledge_references: makeKnowledgeReferences(),
        })}
      />,
    );

    expect(
      screen.getByRole("heading", { name: "Knowledge references" }),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/not incident evidence and were not used to verify/),
    ).toBeInTheDocument();
    expect(
      screen.getByText("acme/platform/runbooks/cache-stampede.md"),
    ).toBeInTheDocument();
  });

  it("renders nothing for knowledge references when RAG is disabled", () => {
    render(
      <ResultPanel
        result={makeResult({
          knowledge_references: makeKnowledgeReferences({
            status: "none",
            references: [],
          }),
        })}
      />,
    );

    expect(
      screen.queryByRole("heading", { name: "Knowledge references" }),
    ).not.toBeInTheDocument();
  });

  it("keeps the flat hypothesis list for legacy results without an explanation", () => {
    render(<ResultPanel result={makeResult()} />);

    expect(
      screen.queryByRole("heading", { name: "Root cause" }),
    ).not.toBeInTheDocument();
    expect(screen.getAllByText("HYP-001").length).toBeGreaterThan(0);
    expect(screen.getAllByText("CONFIRMED").length).toBeGreaterThan(0);
  });

  /* ── Mission 30.3: proposal relationships ─────────────────────────── */

  it("renders a strong proposal conflict with its explanation", () => {
    render(
      <ResultPanel
        result={makeResult({
          proposals: [
            makeProposal({ proposal_id: "FIX-001" }),
            makeProposal({ proposal_id: "FIX-002", hypothesis_id: "HYP-002" }),
          ],
          proposal_relationships: [makeProposalRelationship()],
        })}
      />,
    );

    expect(screen.getByText("Proposal relationships")).toBeInTheDocument();
    expect(screen.getByText("Conflict")).toBeInTheDocument();
    expect(
      screen.getByText(/retry_limit.*different values/),
    ).toBeInTheDocument();
    expect(screen.getByText("service/retry.py")).toBeInTheDocument();
    expect(screen.getByText("retry_limit")).toBeInTheDocument();
    // Advisory only — both proposal cards still render with approval UI.
    expect(document.getElementById("proposal-FIX-001")).not.toBeNull();
    expect(document.getElementById("proposal-FIX-002")).not.toBeNull();
    expect(
      screen.getAllByText(/AWAITING HUMAN APPROVAL/).length,
    ).toBeGreaterThan(0);
  });

  it("renders possible conflicts and related proposals with distinct styling", () => {
    render(
      <ResultPanel
        result={makeResult({
          proposals: [
            makeProposal({ proposal_id: "FIX-001" }),
            makeProposal({ proposal_id: "FIX-002", hypothesis_id: "HYP-002" }),
            makeProposal({ proposal_id: "FIX-003", hypothesis_id: "HYP-003" }),
          ],
          proposal_relationships: [
            makeProposalRelationship({
              relationship_id: "rel-FIX-001-FIX-002",
              proposal_ids: ["FIX-001", "FIX-002"],
              classification: "possible_conflict",
              reasons: ["Both proposals modify service/app.py."],
              affected_files: ["service/app.py"],
              affected_parameters: [],
            }),
            makeProposalRelationship({
              relationship_id: "rel-FIX-002-FIX-003",
              proposal_ids: ["FIX-002", "FIX-003"],
              classification: "related",
              reasons: ["Both proposals cite the same evidence (EV-LOG-001)."],
              affected_files: [],
              affected_parameters: [],
              human_review_required: false,
            }),
          ],
        })}
      />,
    );

    expect(screen.getByText("Possible conflict")).toBeInTheDocument();
    expect(screen.getByText("Related")).toBeInTheDocument();
    expect(
      screen.getByText("Both proposals modify service/app.py."),
    ).toBeInTheDocument();
    // Three proposal cards, no duplication from relationships.
    expect(document.getElementById("proposal-FIX-001")).not.toBeNull();
    expect(document.getElementById("proposal-FIX-002")).not.toBeNull();
    expect(document.getElementById("proposal-FIX-003")).not.toBeNull();
  });

  it("renders nothing extra for historical records without relationships", () => {
    render(<ResultPanel result={makeResult()} />);
    expect(
      screen.queryByText("Proposal relationships"),
    ).not.toBeInTheDocument();
  });
});

describe("inconclusive investigations", () => {
  it("explains honestly when no hypothesis reached a confirmed verdict", () => {
    render(
      <ResultPanel
        result={makeResult({
          hypotheses: [makeHypothesis()],
          verification: [
            makeVerification({
              verdict: "INCONCLUSIVE",
              reasoning: "Required evidence was not collected.",
            }),
          ],
          proposals: [],
        })}
      />,
    );

    expect(
      screen.getByText(/no root cause was confirmed/i),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/honest outcome, not a hidden failure/i),
    ).toBeInTheDocument();
  });

  it("does not show the notice when a hypothesis was confirmed", () => {
    render(<ResultPanel result={makeResult()} />);
    expect(
      screen.queryByText(/no root cause was confirmed/i),
    ).not.toBeInTheDocument();
  });
});
