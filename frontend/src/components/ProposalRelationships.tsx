import type { ProposalRelationship } from "../api/types";

interface ProposalRelationshipsProps {
  relationships: ProposalRelationship[] | null | undefined;
}

function classificationLabel(classification: string): string {
  switch (classification) {
    case "conflict":
      return "Conflict";
    case "possible_conflict":
      return "Possible conflict";
    case "related":
      return "Related";
    default:
      return classification.replace(/_/g, " ");
  }
}

function classificationBadgeClass(classification: string): string {
  switch (classification) {
    case "conflict":
      return "badge badge--danger";
    case "possible_conflict":
      return "badge badge--warn";
    default:
      return "badge badge--muted";
  }
}

/**
 * Advisory proposal relationships (Mission 30.3).
 *
 * Deterministic, read-time detection — conflicts are warnings for human
 * review, never automatic decisions. Rendering never disables or alters
 * the underlying approval actions on the proposal cards.
 */
export function ProposalRelationships({
  relationships,
}: ProposalRelationshipsProps) {
  if (!relationships || relationships.length === 0) return null;

  return (
    <div className="proposal-rels">
      <h4 className="proposal-rels__title">Proposal relationships</h4>
      <ul className="proposal-rels__list">
        {relationships.map((rel) => (
          <li
            key={rel.relationship_id}
            className={`proposal-rel proposal-rel--${rel.classification}`}
          >
            <div className="proposal-rel__head">
              <span className={classificationBadgeClass(rel.classification)}>
                {classificationLabel(rel.classification)}
              </span>
              <span className="proposal-rel__ids mono">
                {rel.proposal_ids.join(" ↔ ")}
              </span>
              {rel.human_review_required && (
                <span className="muted">human review recommended</span>
              )}
            </div>
            {rel.reasons.length > 0 && (
              <ul className="proposal-rel__reasons">
                {rel.reasons.map((reason, index) => (
                  <li key={index}>{reason}</li>
                ))}
              </ul>
            )}
            {(rel.affected_files.length > 0 ||
              rel.affected_parameters.length > 0) && (
              <div className="chips">
                {rel.affected_files.map((file) => (
                  <span key={file} className="chip mono" title="Shared file">
                    {file}
                  </span>
                ))}
                {rel.affected_parameters.map((param) => (
                  <span
                    key={param}
                    className="chip mono"
                    title="Parameter set to different values"
                  >
                    {param}
                  </span>
                ))}
              </div>
            )}
            <p className="proposal-rel__links">
              {rel.proposal_ids.map((proposalId) => (
                <a
                  key={proposalId}
                  className="chip chip--link mono"
                  href={`#proposal-${proposalId}`}
                >
                  {proposalId}
                </a>
              ))}
            </p>
          </li>
        ))}
      </ul>
      <p className="muted proposal-rels__note">
        Advisory only — relationships never merge, rank or block proposals.
        Approval decisions remain yours.
      </p>
    </div>
  );
}
