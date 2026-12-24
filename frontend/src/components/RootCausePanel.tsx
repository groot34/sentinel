import type { InvestigationResult } from "../api/types";
import {
  causalRoleLabel,
  hasExplanation,
  rootCauseOutcome,
} from "../lib/explanation";
import { StatusBadge } from "./StatusBadge";

interface RootCausePanelProps {
  result: InvestigationResult;
  onFocusEvidence: (evidenceId: string) => void;
}

/**
 * Prominent root-cause block.
 *
 * Renders only what the backend's deterministic explanation projection
 * states: `root_cause` is populated exclusively for a CONFIRMED selection,
 * so this panel can never present a candidate as established fact. When the
 * projection exists but selected nothing, the panel says so explicitly;
 * records predating Mission 30.1 render nothing at all.
 */
export function RootCausePanel({
  result,
  onFocusEvidence,
}: RootCausePanelProps) {
  if (!hasExplanation(result)) return null;

  const root = result.explanation?.root_cause ?? null;

  if (!root) {
    return (
      <div className="result-block">
        <h3>Root cause</h3>
        <p className="muted">
          No confirmed root cause has been established by this investigation.
        </p>
      </div>
    );
  }

  const outcome = rootCauseOutcome(result);
  const roleLabel = causalRoleLabel(root.causal_role);
  const evidenceIds =
    outcome?.hypothesis.evidence_ids ?? root.evidence_ids ?? [];

  return (
    <div className="result-block root-cause" id="root-cause">
      <h3>Root cause</h3>
      <div className="card card--nested root-cause__card">
        <div className="card__head">
          <span className="mono">{root.hypothesis_id}</span>
          {root.verdict && <StatusBadge status={root.verdict} />}
          {roleLabel && <span className="tag">{roleLabel}</span>}
          {typeof root.confidence === "number" && (
            <span className="muted">
              confidence {Math.round(root.confidence * 100)}%
            </span>
          )}
        </div>
        <p className="card__claim">{root.claim}</p>
        {root.supporting_reasoning && (
          <p className="card__body">{root.supporting_reasoning}</p>
        )}
        {evidenceIds.length > 0 && (
          <div className="chips">
            {evidenceIds.map((evidenceId) => (
              <button
                key={evidenceId}
                type="button"
                className="chip chip--link mono"
                onClick={() => onFocusEvidence(evidenceId)}
              >
                {evidenceId}
              </button>
            ))}
          </div>
        )}
        <p className="muted root-cause__note">
          Selected by deterministic verification as the confirmed root cause.
        </p>
      </div>
    </div>
  );
}
