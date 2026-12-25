/** Small presentation helpers shared across the UI. */

/** Format an ISO-8601 timestamp (UTC `Z`) for display, or a dash when absent. */
export function formatTimestamp(value?: string | null): string {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toLocaleString(undefined, {
    year: "numeric",
    month: "short",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

/** Human-readable duration between two timestamps, or null if not computable. */
export function formatDuration(
  start?: string | null,
  end?: string | null,
): string | null {
  if (!start || !end) return null;
  const startMs = new Date(start).getTime();
  const endMs = new Date(end).getTime();
  if (Number.isNaN(startMs) || Number.isNaN(endMs) || endMs < startMs) {
    return null;
  }
  const seconds = Math.round((endMs - startMs) / 1000);
  if (seconds < 60) return `${seconds}s`;
  const minutes = Math.floor(seconds / 60);
  const remainder = seconds % 60;
  return remainder === 0 ? `${minutes}m` : `${minutes}m ${remainder}s`;
}

/** Turn a snake/kebab token like `hypothesis_engine` into a readable label. */
export function humanizeToken(value: string): string {
  return value
    .split(/[_\-\s]+/)
    .filter(Boolean)
    .map((part) => part.charAt(0).toUpperCase() + part.slice(1))
    .join(" ");
}

/** Turn a pipeline stage key like `hypothesis_engine` into a readable label. */
export function humanizeStageName(stage: string): string {
  return humanizeToken(stage);
}

/** Turn an event type like `StageCompleted` into a readable label. */
export function humanizeEventType(eventType: string): string {
  return eventType
    .replace(/([a-z0-9])([A-Z])/g, "$1 $2")
    .replace(/^./, (char) => char.toUpperCase());
}

/** CSS modifier suffix used for status-coloured badges. */
export function statusTone(status: string): string {
  switch (status) {
    case "COMPLETED":
    case "SUCCEEDED":
    case "CONFIRMED":
    case "APPROVED":
    case "PASS":
      return "ok";
    case "RUNNING":
    case "PENDING":
    case "PROPOSED":
      return "active";
    case "PARTIAL":
    case "INCONCLUSIVE":
    case "CACHED":
    case "REUSED":
      return "warn";
    case "FAILED":
    case "REJECTED":
    case "FAIL":
      return "danger";
    case "SKIPPED":
      return "muted";
    default:
      return "muted";
  }
}
