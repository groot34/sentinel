/**
 * Small builders for API payloads used across the frontend tests.
 *
 * These mirror the real allowlisted response shapes (see `api/models.py`) so
 * tests exercise the same fields the backend actually returns.
 */

import type {
  EvidenceResult,
  EventHistoryItem,
  ExplanationHypothesis,
  GitHubConnection,
  GitHubContext,
  GitHubProvenance,
  HypothesisResult,
  InvestigationExplanation,
  InvestigationResult,
  KnowledgeReference,
  KnowledgeReferences,
  KnowledgeSourceSummary,
  ProposalRelationship,
  ProposalResult,
  UnresolvedQuestion,
  VerificationResult,
} from "../api/types";

export function makeEvidence(
  overrides: Partial<EvidenceResult> = {},
): EvidenceResult {
  return {
    evidence_id: "EV-LOG-001",
    source: "logs",
    type: "error",
    reference: "logs/application.log:6",
    description: "Postgres connection pool spike",
    excerpt: "ERROR Postgres connection pool spike: 50 concurrent queries",
    timestamp: "2026-08-28T14:04:20Z",
    interpretation: "Reflects increased DB load.",
    metric: null,
    value: null,
    ...overrides,
  };
}

export function makeHypothesis(
  overrides: Partial<HypothesisResult> = {},
): HypothesisResult {
  return {
    hypothesis_id: "HYP-001",
    claim: "A misconfigured cache TTL caused a stampede.",
    evidence_ids: ["EV-LOG-001"],
    verdict: null,
    supporting_reasoning: "Log and metric evidence agree.",
    falsification_criteria: ["TTL stayed above 60s"],
    verification_plan: ["Read the deployed TTL"],
    ...overrides,
  };
}

export function makeVerification(
  overrides: Partial<VerificationResult> = {},
): VerificationResult {
  return {
    hypothesis_id: "HYP-001",
    verdict: "CONFIRMED",
    confidence: 0.95,
    reasoning: "All required checks passed.",
    checks: [
      {
        check_id: "CHK-001",
        description: "Referenced evidence excerpts verified against source files.",
        result: "PASS",
        reference: "service/app.py:22",
        detail: "5 of 6 referenced evidence items grounded.",
        evidence_ids: ["EV-LOG-001"],
      },
    ],
    ...overrides,
  };
}

export function makeProposal(
  overrides: Partial<ProposalResult> = {},
): ProposalResult {
  return {
    proposal_id: "FIX-001",
    hypothesis_id: "HYP-001",
    status: "PROPOSED",
    summary: "Restore the 1-hour TTL.",
    rationale: "The shortened TTL caused the stampede.",
    patch: "--- a\n+++ b\n",
    expected_effect: "Cache hit ratio recovers.",
    risks: [],
    validation_plan: ["Run the load test"],
    rollback_plan: "Revert the commit.",
    evidence_ids: ["EV-LOG-001"],
    changes: [{ file: "service/app.py", description: "Restore TTL", start_line: 22, end_line: 22 }],
    human_approval_notice: "AWAITING HUMAN APPROVAL — this fix has not been applied.",
    ...overrides,
  };
}

export function makeResult(
  overrides: Partial<InvestigationResult> = {},
): InvestigationResult {
  return {
    investigation_id: "inc_02_cache_stampede",
    status: "COMPLETED",
    current_stage: null,
    completed_at: "2026-08-28T14:10:00Z",
    result_available: true,
    hypotheses: [makeHypothesis()],
    evidence: [makeEvidence()],
    verification: [makeVerification()],
    proposals: [makeProposal()],
    ...overrides,
  };
}

/* ── Mission 30.1 explanation & knowledge-reference fixtures ─────────── */

/** One certainty-group item (`ExplanationHypothesisResponse`). */
export function makeExplanationHypothesis(
  overrides: Partial<ExplanationHypothesis> = {},
): ExplanationHypothesis {
  return {
    hypothesis_id: "HYP-001",
    claim: "A misconfigured cache TTL caused a stampede.",
    causal_role: "root_cause",
    verdict: "CONFIRMED",
    confidence: 0.9,
    evidence_ids: ["EV-LOG-001"],
    supporting_reasoning: "Log and metric evidence agree.",
    verification_reasoning: "All required checks passed.",
    ...overrides,
  };
}

/** The deterministic explanation projection (`InvestigationExplanationResponse`). */
export function makeExplanation(
  overrides: Partial<InvestigationExplanation> = {},
): InvestigationExplanation {
  return {
    root_cause: makeExplanationHypothesis(),
    confirmed_findings: [makeExplanationHypothesis()],
    likely_causes: [],
    contributing_factors: [],
    symptoms: [],
    rejected: [],
    unresolved_questions: [],
    ...overrides,
  };
}

/** One open question (`UnresolvedQuestionResponse`). */
export function makeUnresolvedQuestion(
  overrides: Partial<UnresolvedQuestion> = {},
): UnresolvedQuestion {
  return {
    kind: "inconclusive_verification",
    hypothesis_id: "HYP-002",
    detail: "Retry policy hypothesis could not be verified.",
    ...overrides,
  };
}

/** One contextual knowledge reference (`KnowledgeReferenceResponse`). */
export function makeKnowledgeReference(
  overrides: Partial<KnowledgeReference> = {},
): KnowledgeReference {
  return {
    uri: "doc://runbooks/cache-stampede.md",
    source_id: "ksrc_01",
    source_type: "runbook",
    content: "When p95 latency spikes, check the cache TTL first.",
    repo_full_name: "acme/platform",
    commit_sha: "abcdef1234567890abcdef1234567890abcdef12",
    path: "runbooks/cache-stampede.md",
    ...overrides,
  };
}

/** One advisory proposal relationship (`ProposalRelationshipResponse`). */
export function makeProposalRelationship(
  overrides: Partial<ProposalRelationship> = {},
): ProposalRelationship {
  return {
    relationship_id: "rel-FIX-001-FIX-002",
    proposal_ids: ["FIX-001", "FIX-002"],
    classification: "conflict",
    reasons: [
      "Both proposals set 'retry_limit' to different values (2 vs 5).",
    ],
    affected_files: ["service/retry.py"],
    affected_parameters: ["retry_limit"],
    human_review_required: true,
    ...overrides,
  };
}

/** Knowledge references wrapper (`KnowledgeReferencesResponse`). */
export function makeKnowledgeReferences(
  overrides: Partial<KnowledgeReferences> = {},
): KnowledgeReferences {
  return {
    status: "ok",
    reason: null,
    references: [makeKnowledgeReference()],
    ...overrides,
  };
}

export function makeEvent(
  id: string,
  type: string,
  payload: Record<string, unknown> = {},
  overrides: Partial<EventHistoryItem> = {},
): EventHistoryItem {
  return {
    event_id: id,
    investigation_id: "inc_02_cache_stampede",
    event_type: type,
    timestamp: "2026-08-28T14:04:00Z",
    created_at: "2026-08-28T14:04:00Z",
    status: "processed",
    retry_count: 0,
    payload,
    ...overrides,
  };
}

/** One knowledge source summary (`KnowledgeSourceSummaryResponse`). */
export function makeKnowledgeSource(
  overrides: Partial<KnowledgeSourceSummary> = {},
): KnowledgeSourceSummary {
  return {
    source_id: "ksrc_01",
    source_type: "doc",
    uri: "docs/architecture.md",
    status: "active",
    content_hash: "a".repeat(64),
    chunk_count: 4,
    created_at: "2026-08-28T13:00:00Z",
    updated_at: "2026-08-28T14:00:00Z",
    ingestion: {
      normalised_chars: 1200,
      chunk_count: 4,
      chunker_version: "v1",
      embedding_provider: "fastembed",
      embedding_model: "BAAI/bge-small-en-v1.5",
    },
    provenance: null,
    ...overrides,
  };
}

/** A persisted GitHub connection (`GitHubConnectionResponse`). */
export function makeGitHubConnection(
  overrides: Partial<GitHubConnection> = {},
): GitHubConnection {
  return {
    connection_id: "ghconn_01",
    provider: "github",
    label: "Checkout service",
    owner: "acme",
    repo: "checkout",
    default_branch: "main",
    visibility: "private",
    status: "connected",
    scopes: ["contents:read"],
    last_verified_at: "2026-08-28T14:00:00Z",
    created_at: "2026-08-28T13:00:00Z",
    updated_at: "2026-08-28T14:00:00Z",
    ...overrides,
  };
}

/** Nested `github` provenance on one GitHub-derived evidence item. */
export function makeGitHubProvenance(
  overrides: Partial<GitHubProvenance> = {},
): GitHubProvenance {
  return {
    owner: "acme",
    repo: "checkout",
    connection_id: "ghconn_01",
    ref: "main",
    commit_sha: "abcdef1234567890abcdef1234567890abcdef12",
    path: "service/cache.py",
    source_url:
      "https://github.com/acme/checkout/blob/abcdef1234567890abcdef1234567890abcdef12/service/cache.py#L12",
    line_anchor: "#L12",
    retrieved_at: "2026-08-28T14:05:00Z",
    content_hash: "sha256:deadbeef",
    ...overrides,
  };
}

/** Investigation-level GitHub retrieval context (`GitHubContextResponse`). */
export function makeGitHubContext(
  overrides: Partial<GitHubContext> = {},
): GitHubContext {
  return {
    provider: "github",
    connection_id: "ghconn_01",
    owner: "acme",
    repo: "checkout",
    requested_ref: "main",
    commit_sha: "abcdef1234567890abcdef1234567890abcdef12",
    retrieved_at: "2026-08-28T14:05:00Z",
    retrieved_file_count: 8,
    evidence_count: 3,
    total_bytes: 20480,
    truncated: false,
    truncation_reason: null,
    status: "success",
    skipped: [],
    error: null,
    ...overrides,
  };
}
