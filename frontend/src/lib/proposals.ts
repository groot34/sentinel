/**
 * Derivations for the human approval workflow, over the real backend contract.
 *
 * Two backend facts drive everything here:
 *
 * 1. `POST /investigations/{id}/approval` records a decision in
 *    `state.approvals`; it never mutates the proposal's own `status`. The
 *    persisted decision is therefore read from
 *    `GET /investigations/{id}` → `approvals[]` (or the POST response), not
 *    from `proposal.status`.
 * 2. The pipeline's non-interactive approvals stage writes an automated
 *    default REJECTED record for every proposal. The approval endpoint treats
 *    exactly that record as overridable and rejects any other prior decision
 *    with 409 `proposal_already_reviewed`. The rule below mirrors the backend
 *    check in `api/routes.py:submit_approval` byte for byte.
 */

import type {
  ApprovalRecord,
  ProposalResult,
} from "../api/types";

/** Exact fragment the automated gate writes; mirrors the backend check. */
const AUTOMATED_REJECTION_NOTE = "defaulting to rejected";

/** Identity the non-interactive gate records automated decisions under. */
const AUTOMATED_REVIEWER = "human";

/**
 * True when a recorded decision came from the non-interactive pipeline gate
 * rather than a human, and so may still be overridden. Mirrors
 * `api/routes.py:submit_approval`.
 */
export function isAutomatedDefaultApproval(
  approval: ApprovalRecord | null | undefined,
): boolean {
  if (!approval) return false;
  return (
    approval.approved_by === AUTOMATED_REVIEWER &&
    (approval.notes ?? "").toLowerCase().includes(AUTOMATED_REJECTION_NOTE)
  );
}

/** Index persisted approval records by `proposal_id` (one record each). */
export function indexApprovalsByProposal(
  approvals: readonly ApprovalRecord[],
): Map<string, ApprovalRecord> {
  const byProposal = new Map<string, ApprovalRecord>();
  for (const approval of approvals) {
    byProposal.set(approval.proposal_id, approval);
  }
  return byProposal;
}

/**
 * Merge one persisted approval record into a list, replacing any record for the
 * same proposal. Used to fold the POST response into the loaded state.
 */
export function upsertApproval(
  approvals: readonly ApprovalRecord[],
  record: ApprovalRecord,
): ApprovalRecord[] {
  const next: ApprovalRecord[] = [];
  let replaced = false;
  for (const approval of approvals) {
    if (approval.proposal_id === record.proposal_id) {
      next.push(record);
      replaced = true;
    } else {
      next.push(approval);
    }
  }
  if (!replaced) next.push(record);
  return next;
}

/** A proposal joined with its recorded human decision. */
export interface ProposalView {
  proposal: ProposalResult;
  /** The persisted decision for this proposal, if any. */
  approval: ApprovalRecord | null;
  /**
   * Status to display: the recorded decision once it is a real human decision,
   * otherwise the proposal's own persisted status (normally `PROPOSED`).
   */
  effectiveStatus: string;
  /** True while a human decision is still required (no decision, or only the automated one). */
  awaitingDecision: boolean;
  /**
   * True once a non-automated decision is recorded. The backend refuses any
   * further decision for this proposal (409 `proposal_already_reviewed`).
   */
  terminal: boolean;
}

/** Join one proposal with its persisted approval record (if any). */
function toProposalView(
  proposal: ProposalResult,
  approval: ApprovalRecord | null,
): ProposalView {
  const automated = isAutomatedDefaultApproval(approval);
  const terminal = approval !== null && !automated;
  return {
    proposal,
    approval,
    effectiveStatus: terminal
      ? (approval as ApprovalRecord).status
      : (proposal.status ?? "PROPOSED"),
    awaitingDecision: approval === null || automated,
    terminal,
  };
}

/** Join one proposal with the persisted approvals for its investigation. */
export function proposalView(
  proposal: ProposalResult,
  approvals: readonly ApprovalRecord[],
): ProposalView {
  const approval =
    approvals.find((item) => item.proposal_id === proposal.proposal_id) ?? null;
  return toProposalView(proposal, approval);
}

/** Join every proposal with the persisted approvals for its investigation. */
export function proposalViews(
  proposals: readonly ProposalResult[],
  approvals: readonly ApprovalRecord[],
): ProposalView[] {
  const byProposal = indexApprovalsByProposal(approvals);
  return proposals.map((proposal) =>
    toProposalView(proposal, byProposal.get(proposal.proposal_id) ?? null),
  );
}

// ---------------------------------------------------------------------------
// Proposed-change presentation
// ---------------------------------------------------------------------------

export type DiffLineKind = "meta" | "hunk" | "add" | "remove" | "context";

/** One rendered line of a unified diff. */
export interface DiffLine {
  kind: DiffLineKind;
  text: string;
}

/** True when a patch is present and worth rendering as a diff. */
export function hasRenderablePatch(patch: string | null | undefined): boolean {
  return typeof patch === "string" && patch.trim() !== "";
}

/**
 * Split a unified-diff `patch` string into typed lines.
 *
 * The backend only ever gives us the raw patch text; it does not expose
 * before/after file contents. This renders exactly what is stored — nothing is
 * reconstructed or invented.
 */
export function parseUnifiedDiff(patch: string): DiffLine[] {
  if (!patch) return [];
  const lines = patch.split(/\r?\n/);
  if (lines.length > 0 && lines[lines.length - 1] === "") lines.pop();
  return lines.map((text) => {
    let kind: DiffLineKind = "context";
    if (text.startsWith("+++") || text.startsWith("---")) {
      kind = "meta";
    } else if (text.startsWith("@@")) {
      kind = "hunk";
    } else if (text.startsWith("+")) {
      kind = "add";
    } else if (text.startsWith("-")) {
      kind = "remove";
    }
    return { kind, text };
  });
}
