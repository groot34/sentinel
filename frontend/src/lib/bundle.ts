/**
 * Helpers for the "new incident" bundle editor on the Create Investigation page.
 *
 * The backend accepts an incident bundle as a JSON map of bundle-relative
 * POSIX paths to UTF-8 text (`POST /incidents`). The allowlist mirrors
 * `agents/bundle_ingest.py`: `logs/application.log`, `metrics/metrics.csv`,
 * `git_diff.patch`, `docker-compose.yml`, and anything under `service/`.
 * Evaluation artefacts (`ground_truth.md`, …) are never submittable.
 */

/** One source-code file picked from a directory upload. */
export interface BundleCodeFile {
  /** Bundle-relative path, always under `service/`. */
  path: string;
  name: string;
  content: string;
}

/** Everything the user can supply for a brand-new incident bundle. */
export interface BundleDraft {
  logs: string;
  metrics: string;
  gitDiff: string;
  codeFiles: BundleCodeFile[];
}

export const EMPTY_BUNDLE_DRAFT: BundleDraft = {
  logs: "",
  metrics: "",
  gitDiff: "",
  codeFiles: [],
};

/** Evidence channels the bundle contract understands, in display order. */
export const BUNDLE_CHANNELS = [
  { key: "logs", label: "Logs", path: "logs/application.log" },
  { key: "metrics", label: "Metrics", path: "metrics/metrics.csv" },
  { key: "gitDiff", label: "Code diff", path: "git_diff.patch" },
  { key: "code", label: "Source code", path: "service/" },
] as const;

/**
 * Convert a directory-picker FileList into `service/`-rooted bundle files.
 *
 * `webkitRelativePath` preserves the folder structure (e.g.
 * `myservice/app.py` → `service/myservice/app.py`). Entries without a
 * relative path or with unsafe segments are dropped — the backend re-validates
 * strictly regardless.
 */
function readFileText(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result ?? ""));
    reader.onerror = () => reject(reader.error);
    reader.readAsText(file);
  });
}

export async function readCodeFiles(
  files: FileList | File[],
): Promise<BundleCodeFile[]> {
  const out: BundleCodeFile[] = [];
  for (const file of Array.from(files)) {
    const rel =
      (file as File & { webkitRelativePath?: string }).webkitRelativePath ||
      file.name;
    if (!rel || rel.endsWith("/")) continue;
    const segments = rel.split("/");
    if (segments.some((s) => !s || s === "." || s === ".." || s.includes("\\"))) {
      continue;
    }
    out.push({
      path: `service/${segments.join("/")}`,
      name: rel,
      content: await readFileText(file),
    });
  }
  return out;
}

/**
 * Build the `files` map for `POST /incidents`. Empty optional channels are
 * omitted entirely so an absent channel stays absent (the validator treats a
 * present-but-empty file differently from a missing one).
 */
export function buildBundleFiles(draft: BundleDraft): Record<string, string> {
  const files: Record<string, string> = {};
  if (draft.logs.trim()) files["logs/application.log"] = draft.logs;
  if (draft.metrics.trim()) files["metrics/metrics.csv"] = draft.metrics;
  if (draft.gitDiff.trim()) files["git_diff.patch"] = draft.gitDiff;
  for (const f of draft.codeFiles) files[f.path] = f.content;
  return files;
}

/** Human-readable list of evidence channels present in a files map. */
export function bundleEvidenceChannels(
  files: Record<string, string>,
): string[] {
  const present = new Set(Object.keys(files));
  const labels: string[] = [];
  if (present.has("logs/application.log")) labels.push("logs");
  if (present.has("metrics/metrics.csv")) labels.push("metrics");
  if (present.has("git_diff.patch")) labels.push("code diff");
  if ([...present].some((p) => p.startsWith("service/"))) {
    labels.push("source code");
  }
  return labels;
}

/**
 * Validate a draft before submission. Returns an error message, or null when
 * the bundle carries at least one evidence channel. The backend performs the
 * authoritative validation; this exists for fast, friendly feedback.
 */
export function validateBundleDraft(draft: BundleDraft): string | null {
  const files = buildBundleFiles(draft);
  if (Object.keys(files).length === 0) {
    return (
      "Provide at least one evidence source: logs, metrics, a code diff, " +
      "or source files. An empty bundle cannot be investigated."
    );
  }
  return null;
}
