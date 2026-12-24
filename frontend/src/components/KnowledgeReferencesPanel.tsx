import type { KnowledgeReferences } from "../api/types";
import {
  knowledgeReferencesVisible,
  knowledgeReferenceLocation,
  knowledgeSourceLabel,
} from "../lib/explanation";

interface KnowledgeReferencesPanelProps {
  references: KnowledgeReferences | null | undefined;
}

/**
 * Contextual knowledge retrieved for the investigation.
 *
 * These references are background documentation — they are NOT incident
 * evidence, carry no EV-* identifiers and never satisfy verification. The
 * panel says so explicitly. When retrieval was disabled (`status: "none"`)
 * or the projection is absent (legacy records, RAG off), nothing renders.
 */
export function KnowledgeReferencesPanel({
  references,
}: KnowledgeReferencesPanelProps) {
  if (!knowledgeReferencesVisible(references)) return null;
  const refs = references as KnowledgeReferences;

  return (
    <div className="result-block">
      <h3>Knowledge references</h3>
      <p className="muted">
        Contextual background retrieved for this investigation. These are not
        incident evidence and were not used to verify any hypothesis.
      </p>

      {refs.status === "ok" && refs.references.length > 0 && (
        <ul className="cards">
          {refs.references.map((ref, index) => {
            const key = ref.uri ?? ref.source_id ?? index;
            const location = knowledgeReferenceLocation(ref);
            return (
              <li key={key} className="card card--nested knowledge-ref">
                <div className="card__head">
                  <span className="tag">{knowledgeSourceLabel(ref)}</span>
                  {ref.commit_sha && (
                    <span className="mono muted">
                      {ref.commit_sha.slice(0, 12)}
                    </span>
                  )}
                </div>
                <p className="card__body mono">{location}</p>
                {ref.uri && ref.uri !== location && (
                  <p className="card__body mono muted">{ref.uri}</p>
                )}
                {ref.content && (
                  <details className="details">
                    <summary>Context excerpt</summary>
                    <p className="excerpt">{ref.content}</p>
                  </details>
                )}
              </li>
            );
          })}
        </ul>
      )}

      {refs.status === "ok" && refs.references.length === 0 && (
        <p className="muted">No knowledge references were retrieved.</p>
      )}

      {(refs.status === "skipped" || refs.status === "unavailable") && (
        <p className="muted">
          Knowledge retrieval {refs.status}
          {refs.reason ? `: ${refs.reason}` : "."}
        </p>
      )}

      {!["ok", "skipped", "unavailable"].includes(refs.status) && (
        <p className="muted">
          Knowledge references status: {refs.status}
          {refs.reason ? ` — ${refs.reason}` : ""}
        </p>
      )}
    </div>
  );
}
