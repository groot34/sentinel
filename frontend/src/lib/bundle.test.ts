import { describe, expect, it } from "vitest";

import {
  EMPTY_BUNDLE_DRAFT,
  buildBundleFiles,
  bundleEvidenceChannels,
  readCodeFiles,
  validateBundleDraft,
} from "./bundle";

describe("buildBundleFiles", () => {
  it("omits empty channels entirely", () => {
    const files = buildBundleFiles({
      ...EMPTY_BUNDLE_DRAFT,
      logs: "  ",
      metrics: "",
      gitDiff: "",
      codeFiles: [],
    });
    expect(files).toEqual({});
  });

  it("maps channels to their canonical bundle paths", () => {
    const files = buildBundleFiles({
      logs: "log line\n",
      metrics: "timestamp,cpu\n2026-01-01T00:00:00Z,1\n",
      gitDiff: "diff --git a/x b/x\n",
      codeFiles: [{ path: "service/app.py", name: "app.py", content: "x=1" }],
    });
    expect(Object.keys(files).sort()).toEqual([
      "git_diff.patch",
      "logs/application.log",
      "metrics/metrics.csv",
      "service/app.py",
    ]);
    expect(files["logs/application.log"]).toBe("log line\n");
  });
});

describe("validateBundleDraft", () => {
  it("rejects a completely empty draft", () => {
    expect(validateBundleDraft(EMPTY_BUNDLE_DRAFT)).toMatch(/at least one/);
  });

  it("accepts logs-only, metrics-only, code-only drafts", () => {
    expect(
      validateBundleDraft({ ...EMPTY_BUNDLE_DRAFT, logs: "err" }),
    ).toBeNull();
    expect(
      validateBundleDraft({ ...EMPTY_BUNDLE_DRAFT, metrics: "timestamp,x\n2026-01-01T00:00:00Z,1" }),
    ).toBeNull();
    expect(
      validateBundleDraft({
        ...EMPTY_BUNDLE_DRAFT,
        codeFiles: [{ path: "service/a.py", name: "a.py", content: "x" }],
      }),
    ).toBeNull();
  });
});

describe("bundleEvidenceChannels", () => {
  it("reports which evidence channels are present", () => {
    const files = buildBundleFiles({
      ...EMPTY_BUNDLE_DRAFT,
      logs: "x",
      codeFiles: [{ path: "service/a.py", name: "a.py", content: "x" }],
    });
    expect(bundleEvidenceChannels(files)).toEqual(["logs", "source code"]);
  });
});

describe("readCodeFiles", () => {
  function fakeFile(name: string, rel: string, content: string): File {
    const f = new File([content], name);
    Object.defineProperty(f, "webkitRelativePath", { value: rel });
    return f;
  }

  it("roots picked files under service/ preserving structure", async () => {
    const files = await readCodeFiles([
      fakeFile("app.py", "svc/app.py", "print(1)"),
      fakeFile("util.py", "svc/lib/util.py", "x=2"),
    ]);
    expect(files.map((f) => f.path)).toEqual([
      "service/svc/app.py",
      "service/svc/lib/util.py",
    ]);
    expect(files[0].content).toBe("print(1)");
  });

  it("drops entries with traversal segments", async () => {
    const files = await readCodeFiles([
      fakeFile("evil.py", "svc/../evil.py", "x"),
      fakeFile("ok.py", "svc/ok.py", "y"),
    ]);
    expect(files.map((f) => f.path)).toEqual(["service/svc/ok.py"]);
  });
});
