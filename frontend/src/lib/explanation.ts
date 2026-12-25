/**
 * Pure derivations over the Mission 30.1 explanation projection.
 *
 * `result.explanation` is a deterministic, read-time derivation produced by
 * the backend (`core/domain/explanation.py`). Its certainty groups overlap by
 * design — a CONFIRMED contributing factor appears in both `confirmed_findings`
 * and `contributing_factors` — so this module assigns each hypothesis to
 * exactly one display section, verdict first, then causal role:
 *
 *   confirmed → contributing_factor → symptom → inconclusive → unverified
 *
 * A rejected hypothesis can only ever appear under "Rejected hypotheses": the
 * backend already excludes rejected items from the role groups, and rejected
 * verdicts never satisfy the earlier sections.
 *
 * Everything here reads only fields the API already returns; nothing is
 * inferred that the backend does not state. Records predating Mission 30.1
 * carry no `explanation` and fall back to the flat hypothesis list.
 */

import type {
  CausalRole,
  ExplanationHypothesis,
  InvestigationResult,
  KnowledgeReference,
  KnowledgeReferences,
  UnresolvedQuestion,
} from "../api/types";
import { hypothesisOutcomes, type HypothesisOutcome } from "./diagnosis";

/** Human label for an LLM-generated causal classification. */
export function causalRoleLabel(role: CausalRole | string | null | undefined): string | null {
  switch (role) {
    case "root_cause":
      return "root cause";
    case "contributing_factor":
      return "contributing factor";
    case "symptom":
      return "symptom";
    default:
      return null;
  }
}

/** True when the result carries the Mission 30.1 explanation projection. */
export function hasExplanation(result: InvestigationResult): boolean {
  return result.explanation != null;
}

export interface CertaintySection {
  key: string;
  title: string;
  outcomes: HypothesisOutcome[];
}

interface SectionSpec {
  key: string;
  title: string;
  items: ExplanationHypothesis[] | undefined;
}

/**
 * Partition the persisted hypotheses into disjoint certainty sections.
 *
 * Membership priority (first claim wins): confirmed findings, then the two
 * causal-role groups, then residual inconclusive hypotheses ("likely
 * causes"), then rejected, then anything still unplaced (unverified). The
 * selected root cause is excluded — it is presented by `RootCausePanel`.
 * Sections with no members are omitted.
 */
export function certaintySections(
  result: InvestigationResult,
): CertaintySection[] {
  const explanation = result.explanation;
  if (!explanation) return [];

  const outcomeById = new Map<string, HypothesisOutcome>();
  for (const outcome of hypothesisOutcomes(result)) {
    outcomeById.set(outcome.hypothesis.hypothesis_id, outcome);
  }

  const rootId = explanation.root_cause?.hypothesis_id ?? null;
  const placed = new Set<string>();
  if (rootId) placed.add(rootId);

  const specs: SectionSpec[] = [
    {
      key: "confirmed",
      title: "Confirmed findings",
      items: (explanation.confirmed_findings ?? []).filter(
        (item) => item.hypothesis_id !== rootId,
      ),
    },
    {
      key: "contributing",
      title: "Contributing factors",
      items: explanation.contributing_factors,
    },
    { key: "symptoms", title: "Symptoms", items: explanation.symptoms },
    { key: "likely", title: "Likely causes", items: explanation.likely_causes },
    { key: "rejected", title: "Rejected hypotheses", items: explanation.rejected },
  ];

  const sections: CertaintySection[] = [];
  for (const spec of specs) {
    const outcomes: HypothesisOutcome[] = [];
    for (const item of spec.items ?? []) {
      if (placed.has(item.hypothesis_id)) continue;
      const outcome = outcomeById.get(item.hypothesis_id);
      if (!outcome) continue;
      placed.add(item.hypothesis_id);
      outcomes.push(outcome);
    }
    if (outcomes.length > 0) {
      sections.push({ key: spec.key, title: spec.title, outcomes });
    }
  }

  // Anything the explanation did not classify (e.g. hypotheses added after
  // the projection, or groups missing on older payloads) stays visible.
  const rest = hypothesisOutcomes(result).filter(
    (outcome) => !placed.has(outcome.hypothesis.hypothesis_id),
  );
  if (rest.length > 0) {
    const allUnverified = rest.every(
      (outcome) =>
        !outcome.verification?.verdict && !outcome.hypothesis.verdict,
    );
    sections.push({
      key: "unverified",
      title: allUnverified ? "Unverified" : "Other hypotheses",
      outcomes: rest,
    });
  }

  return sections;
}

/**
 * The explanation's selected root cause joined with its full outcome, or
 * null when the investigation has not established a CONFIRMED root cause.
 */
export function rootCauseOutcome(
  result: InvestigationResult,
): HypothesisOutcome | null {
  const root = result.explanation?.root_cause;
  if (!root) return null;
  return (
    hypothesisOutcomes(result).find(
      (outcome) => outcome.hypothesis.hypothesis_id === root.hypothesis_id,
    ) ?? null
  );
}

/** Deterministic open questions from the explanation projection. */
export function unresolvedQuestions(
  result: InvestigationResult,
): UnresolvedQuestion[] {
  return result.explanation?.unresolved_questions ?? [];
}

/* ── Knowledge references ──────────────────────────────────────────────── */

/**
 * Human label for one unresolved-question kind. Unknown kinds fall back to a
 * generic label — the backend's `detail` text is always shown verbatim.
 */
export function unresolvedKindLabel(kind: string): string {
  switch (kind) {
    case "inconclusive_verification":
      return "Inconclusive verification";
    case "missing_verification":
      return "Missing verification";
    case "missing_evidence":
      return "Missing evidence";
    case "stage_incomplete":
      return "Incomplete stage";
    default:
      return "Open question";
  }
}

/** Short human label for a knowledge source type. */
export function knowledgeSourceLabel(ref: KnowledgeReference): string {
  switch (ref.source_type) {
    case "github_doc":
      return "GitHub doc";
    case "github_issue":
      return "GitHub issue";
    case "github_pr":
      return "GitHub PR";
    case "runbook":
      return "Runbook";
    case "doc":
      return "Document";
    default:
      return ref.source_type ?? "Reference";
  }
}

/** Primary location line for a reference: repo/path or uri. */
export function knowledgeReferenceLocation(ref: KnowledgeReference): string {
  if (ref.repo_full_name && ref.path) {
    return `${ref.repo_full_name}/${ref.path}`;
  }
  if (ref.path) return ref.path;
  if (ref.repo_full_name) return ref.repo_full_name;
  return ref.uri ?? "reference";
}

/**
 * Retrieval states that carry content worth rendering. `none` (RAG disabled)
 * and absent projections render nothing at all.
 */
export function knowledgeReferencesVisible(
  refs: KnowledgeReferences | null | undefined,
): boolean {
  return refs != null && refs.status !== "none";
}
