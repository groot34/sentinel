import { describe, it, expect } from "vitest";

import { parseGitHubUrl } from "../lib/github";

describe("parseGitHubUrl", () => {
  it("parses a valid GitHub URL", () => {
    const result = parseGitHubUrl("https://github.com/owner/repo");
    expect(result).toEqual({ owner: "owner", repo: "repo", ref: undefined });
  });

  it("parses URL with branch", () => {
    const result = parseGitHubUrl("https://github.com/owner/repo/tree/main");
    expect(result).toEqual({ owner: "owner", repo: "repo", ref: "main" });
  });

  it("parses URL with commit SHA", () => {
    const result = parseGitHubUrl("https://github.com/owner/repo/commit/abc123");
    expect(result).toEqual({ owner: "owner", repo: "repo", ref: "abc123" });
  });

  it("rejects invalid URLs", () => {
    expect(() => parseGitHubUrl("not-a-url")).toThrow();
    expect(() => parseGitHubUrl("https://example.com/owner/repo")).toThrow();
    expect(() => parseGitHubUrl("https://github.com/")).toThrow();
  });

  it("rejects URLs with extra path segments beyond ref", () => {
    // Tree URLs are the only accepted 3-segment form; others reject
    expect(() => parseGitHubUrl("https://github.com/owner/repo/blob/main/file.py")).toThrow();
  });
});
