import type { InvestigationResult } from "../api/types";
import {
  unresolvedKindLabel,
  unresolvedQuestions,
} from "../lib/explanation";

interface UnresolvedQuestionsProps {
  result: InvestigationResult;
}

/**
 * Open questions derived deterministically from investigation state —
 * inconclusive or missing verification, missing evidence citations and
 * incomplete pipeline stages. The backend supplies every entry; this
 * component never invents questions.
 */
export function UnresolvedQuestions({ result }: UnresolvedQuestionsProps) {
  const questions = unresolvedQuestions(result);
  if (questions.length === 0) return null;

  return (
    <div className="result-block">
      <h3>Unresolved questions</h3>
      <ul className="unresolved">
        {questions.map((question, index) => (
          <li key={index} className="unresolved__item">
            <span className="tag tag--muted">
              {unresolvedKindLabel(question.kind)}
            </span>
            <span className="unresolved__detail">
              {question.detail ?? question.kind}
            </span>
            {question.hypothesis_id && (
              <a
                className="chip chip--link mono"
                href={`#hypothesis-${question.hypothesis_id}`}
              >
                {question.hypothesis_id}
              </a>
            )}
            {question.stage && (
              <span className="mono muted">{question.stage}</span>
            )}
          </li>
        ))}
      </ul>
    </div>
  );
}
