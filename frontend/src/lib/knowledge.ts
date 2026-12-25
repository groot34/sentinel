/**
 * Pure presentation helpers for the Knowledge Base page.
 *
 * Everything derives from fields the backend already returns — statuses,
 * provenance and outcomes are never invented.
 */

import { ApiError } from "../api/client";

/** Human-readable label for a knowledge source type. */
export function sourceTypeLabel(sourceType: string): string {
  switch (sourceType) {
    case "doc":
      return "Document";
    case "runbook":
      return "Runbook";
    case "github_doc":
      return "GitHub doc";
    case "github_issue":
      return "GitHub issue";
    case "github_pr":
      return "GitHub PR";
    default:
      return sourceType;
  }
}

/** Human-readable label for a source status. */
export function sourceStatusLabel(status: string): string {
  switch (status) {
    case "active":
      return "Active";
    case "stale":
      return "Stale";
    case "deleted":
      return "Deleted";
    default:
      return status;
  }
}

/** Badge tone for a source status. */
export function sourceStatusTone(status: string): string {
  switch (status) {
    case "active":
      return "ok";
    case "stale":
      return "warn";
    case "deleted":
      return "danger";
    default:
      return "muted";
  }
}

/** Human-readable label for a GitHub per-file ingestion outcome. */
export function fileOutcomeLabel(outcome: string): string {
  switch (outcome) {
    case "ingested":
      return "Ingested";
    case "updated":
      return "Updated";
    case "unchanged":
      return "Unchanged";
    case "metadata_refreshed":
      return "Refreshed";
    case "skipped_binary":
      return "Skipped (binary)";
    case "skipped_oversized":
      return "Skipped (too large)";
    case "skipped_missing":
      return "Skipped (missing)";
    case "skipped_aggregate_limit":
      return "Skipped (batch limit)";
    case "failed":
      return "Failed";
    default:
      return outcome;
  }
}

/** Badge tone for a GitHub per-file ingestion outcome. */
export function fileOutcomeTone(outcome: string): string {
  switch (outcome) {
    case "ingested":
    case "updated":
      return "ok";
    case "unchanged":
    case "metadata_refreshed":
      return "muted";
    case "failed":
      return "danger";
    default:
      return "warn";
  }
}

/** Outcome families used for partial-success classification. */
const SUCCESS_OUTCOMES = new Set([
  "ingested",
  "updated",
  "unchanged",
  "metadata_refreshed",
]);

/**
 * Classify a GitHub ingestion batch honestly:
 * - `success`: every file reached a successful outcome.
 * - `partial`: at least one success and at least one skip/failure.
 * - `failure`: no file succeeded.
 */
export function batchOutcomeKind(
  counts: Record<string, number>,
): "success" | "partial" | "failure" {
  let succeeded = 0;
  let other = 0;
  for (const [outcome, count] of Object.entries(counts)) {
    if (SUCCESS_OUTCOMES.has(outcome)) succeeded += count;
    else other += count;
  }
  if (succeeded === 0) return "failure";
  if (other === 0) return "success";
  return "partial";
}

/** Maximum paths the backend accepts per GitHub ingestion call. */
export const MAX_GITHUB_PATHS = 20;

/** Maximum document input size accepted by the backend (1 MiB). */
export const MAX_DOCUMENT_BYTES = 1_048_576;

export interface ParsedPaths {
  paths: string[];
  error: string | null;
}

/**
 * Parse a newline/comma separated path list for GitHub ingestion.
 * Blank lines are ignored; duplicates and oversized batches are rejected
 * rather than silently deduplicated or truncated.
 */
export function parseRepoPaths(raw: string): ParsedPaths {
  const paths = raw
    .split(/[\n,]+/)
    .map((p) => p.trim())
    .filter((p) => p.length > 0);
  if (paths.length === 0) {
    return { paths: [], error: "Enter at least one repository file path." };
  }
  const seen = new Set<string>();
  for (const p of paths) {
    if (seen.has(p)) {
      return { paths: [], error: `Duplicate path: ${p}` };
    }
    seen.add(p);
  }
  if (paths.length > MAX_GITHUB_PATHS) {
    return {
      paths: [],
      error: `At most ${MAX_GITHUB_PATHS} files can be ingested at once.`,
    };
  }
  return { paths, error: null };
}

/** Turn a knowledge API failure into a helpful, human-readable message. */
export function describeKnowledgeError(error: unknown): string {
  if (error instanceof ApiError) {
    switch (error.code) {
      case "knowledge_unavailable":
      case "knowledge_ingestion_unavailable":
      case "knowledge_retrieval_unavailable":
        return `${error.message} The knowledge service may be unavailable on this deployment.`;
      case "knowledge_quota_exceeded":
        return `${error.message} Delete unused sources or contact an administrator to raise the limit.`;
      case "source_deleted":
        return `${error.message} This source was deleted and cannot be re-ingested at the same URI.`;
      case "connection_not_found":
        return `${error.message} It may have been disconnected already.`;
      case "github_connection_unusable":
        return `${error.message} Verify the repository connection and retry.`;
      case "github_rate_limited":
        return `${error.message} Wait before retrying the ingestion.`;
      case "github_authentication_failed":
      case "github_permission_denied":
        return `${error.message} Check the server-side GitHub credential configuration.`;
      case "github_not_found":
        return `${error.message} Check the ref and file paths.`;
      case "network_error":
        return error.message;
      default:
        return `${error.message} (${error.code})`;
    }
  }
  if (error instanceof Error) return error.message;
  return "The knowledge request could not be completed.";
}
