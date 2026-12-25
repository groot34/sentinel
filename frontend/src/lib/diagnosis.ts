/**
 * Pure derivations over the persisted investigation result.
 *
 * Everything here works only on fields the backend already returns from
 * `GET /investigations/{id}/result`: evidence items carry their own
 * `evidence_id`, hypotheses cite `evidence_ids`, verification results are keyed
 * by `hypothesis_id`, and proposals cite `evidence_ids`. No relationship is
 * inferred that the backend does not state.
 */

import type {
  EvidenceResult,
  HypothesisResult,
  InvestigationResult,
  VerificationResult,
} from "../api/types";

/** One verification check that cites an evidence item. */
export interface EvidenceVerificationRef {
  hypothesis_id: string;
  check_id?: string | null;
  description?: string | null;
  result?: string | null;
}

/** Reverse index from evidence ID to the hypotheses/proposals that cite it. */
export interface EvidenceLinkIndex {
  byId: Map<string, EvidenceResult>;
  citedByHypotheses: Map<string, string[]>;
  citedByProposals: Map<string, string[]>;
  /** Evidence ID → verification checks that exercised it. */
  verifiedBy: Map<string, EvidenceVerificationRef[]>;
}

function addLink(map: Map<string, string[]>, key: string, value: string): void {
  const existing = map.get(key);
  if (existing) {
    if (!existing.includes(value)) existing.push(value);
    return;
  }
  map.set(key, [value]);
}

/** Index evidence by ID and invert the citations declared by the backend. */
export function buildEvidenceIndex(
  result: InvestigationResult,
): EvidenceLinkIndex {
  const byId = new Map<string, EvidenceResult>();
  for (const item of result.evidence) byId.set(item.evidence_id, item);

  const citedByHypotheses = new Map<string, string[]>();
  for (const hypothesis of result.hypotheses) {
    for (const evidenceId of hypothesis.evidence_ids) {
      addLink(citedByHypotheses, evidenceId, hypothesis.hypothesis_id);
    }
  }

  const citedByProposals = new Map<string, string[]>();
  for (const proposal of result.proposals) {
    for (const evidenceId of proposal.evidence_ids) {
      addLink(citedByProposals, evidenceId, proposal.proposal_id);
    }
  }

  const verifiedBy = new Map<string, EvidenceVerificationRef[]>();
  for (const verification of result.verification) {
    for (const check of verification.checks) {
      const ref: EvidenceVerificationRef = {
        hypothesis_id: verification.hypothesis_id,
        check_id: check.check_id ?? null,
        description: check.description ?? null,
        result: check.result ?? null,
      };
      for (const evidenceId of check.evidence_ids) {
        const existing = verifiedBy.get(evidenceId);
        if (existing) existing.push(ref);
        else verifiedBy.set(evidenceId, [ref]);
      }
    }
  }

  return { byId, citedByHypotheses, citedByProposals, verifiedBy };
}

/** One hypothesis joined with its verification outcome and cited evidence. */
export interface HypothesisOutcome {
  hypothesis: HypothesisResult;
  /** Backend verification for this hypothesis, or null when unverified. */
  verification: VerificationResult | null;
  /** Evidence items actually present in the persisted result, citation order. */
  evidence: EvidenceResult[];
  /** Cited evidence IDs with no matching item in the result projection. */
  missingEvidenceIds: string[];
}

/**
 * Join each hypothesis with its verification result and resolved evidence.
 *
 * A citation whose target is absent from `result.evidence` is reported as
 * missing instead of being silently dropped or fabricated.
 */
export function hypothesisOutcomes(
  result: InvestigationResult,
): HypothesisOutcome[] {
  const verificationByHypothesis = new Map<string, VerificationResult>();
  for (const verification of result.verification) {
    verificationByHypothesis.set(verification.hypothesis_id, verification);
  }

  const evidenceById = new Map<string, EvidenceResult>();
  for (const item of result.evidence) evidenceById.set(item.evidence_id, item);

  return result.hypotheses.map((hypothesis) => {
    const evidence: EvidenceResult[] = [];
    const missingEvidenceIds: string[] = [];
    for (const evidenceId of hypothesis.evidence_ids) {
      const item = evidenceById.get(evidenceId);
      if (item) evidence.push(item);
      else missingEvidenceIds.push(evidenceId);
    }
    return {
      hypothesis,
      verification:
        verificationByHypothesis.get(hypothesis.hypothesis_id) ?? null,
      evidence,
      missingEvidenceIds,
    };
  });
}

export interface VerificationCounts {
  confirmed: number;
  rejected: number;
  inconclusive: number;
  unverified: number;
}

/** Count hypothesis outcomes using the backend's own verdict strings. */
export function verificationCounts(
  result: InvestigationResult,
): VerificationCounts {
  const counts: VerificationCounts = {
    confirmed: 0,
    rejected: 0,
    inconclusive: 0,
    unverified: 0,
  };
  const verdictByHypothesis = new Map<string, string>();
  for (const verification of result.verification) {
    verdictByHypothesis.set(
      verification.hypothesis_id,
      verification.verdict.toUpperCase(),
    );
  }
  for (const hypothesis of result.hypotheses) {
    switch (verdictByHypothesis.get(hypothesis.hypothesis_id)) {
      case "CONFIRMED":
        counts.confirmed += 1;
        break;
      case "REJECTED":
        counts.rejected += 1;
        break;
      case "INCONCLUSIVE":
        counts.inconclusive += 1;
        break;
      default:
        counts.unverified += 1;
    }
  }
  return counts;
}

export interface EvidenceSourceGroup {
  source: string;
  items: EvidenceResult[];
}

/** Group evidence by its `source`, preserving first-seen source order. */
export function groupEvidenceBySource(
  evidence: EvidenceResult[],
): EvidenceSourceGroup[] {
  const groups = new Map<string, EvidenceResult[]>();
  for (const item of evidence) {
    const source = item.source ?? "unknown";
    const existing = groups.get(source);
    if (existing) existing.push(item);
    else groups.set(source, [item]);
  }
  return [...groups.entries()].map(([source, items]) => ({ source, items }));
}

/** Distinct sources present, in first-seen order. */
export function evidenceSources(evidence: EvidenceResult[]): string[] {
  return groupEvidenceBySource(evidence).map((group) => group.source);
}

/** Distinct evidence types present, in first-seen order. */
export function evidenceTypes(evidence: EvidenceResult[]): string[] {
  const types = new Set<string>();
  for (const item of evidence) if (item.type) types.add(item.type);
  return [...types];
}

export interface EvidenceFilter {
  /** Selected `source` value, or null for "all sources". */
  source: string | null;
  /** Selected `type` value, or null for "all types". */
  type: string | null;
  /** Free-text query matched against the human-readable evidence fields. */
  query: string;
}

export const EMPTY_EVIDENCE_FILTER: EvidenceFilter = {
  source: null,
  type: null,
  query: "",
};

/** Apply the explorer's source/type/text filters. */
export function filterEvidence(
  evidence: EvidenceResult[],
  filter: EvidenceFilter,
): EvidenceResult[] {
  const query = filter.query.trim().toLowerCase();
  return evidence.filter((item) => {
    if (filter.source && (item.source ?? "unknown") !== filter.source) {
      return false;
    }
    if (filter.type && item.type !== filter.type) return false;
    if (!query) return true;
    const haystack = [
      item.evidence_id,
      item.description,
      item.reference,
      item.excerpt,
      item.interpretation,
      item.metric,
    ]
      .filter((value): value is string => typeof value === "string")
      .join(" ")
      .toLowerCase();
    return haystack.includes(query);
  });
}

/** True when any filter is active. */
export function hasActiveEvidenceFilter(filter: EvidenceFilter): boolean {
  return Boolean(filter.source || filter.type || filter.query.trim());
}
