import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { KnowledgePage } from "./KnowledgePage";
import {
  makeGitHubConnection,
  makeKnowledgeSource,
} from "../test/fixtures";

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function renderPage() {
  return render(
    <MemoryRouter initialEntries={["/knowledge"]}>
      <KnowledgePage />
    </MemoryRouter>,
  );
}

/** A deferred promise so a test can assert on the in-flight state. */
function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((res) => {
    resolve = res;
  });
  return { promise, resolve };
}

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

const EMPTY_LIST = { items: [], total: 0, limit: 20, offset: 0 };

/** Route a fetch mock across every endpoint the page touches. */
function routeFetch(handlers: {
  list?: (url: string) => Response | Promise<Response>;
  detail?: (id: string) => Response | Promise<Response>;
  ingestDoc?: () => Response | Promise<Response>;
  ingestGithub?: () => Response | Promise<Response>;
  remove?: (id: string) => Response | Promise<Response>;
  connections?: () => Response | Promise<Response>;
}) {
  const calls: { url: string; method: string; body?: unknown }[] = [];
  const fetchMock = vi.fn((url: string, init?: RequestInit) => {
    const method = init?.method ?? "GET";
    calls.push({
      url,
      method,
      body: init?.body ? JSON.parse(String(init.body)) : undefined,
    });
    if (url.startsWith("/knowledge/sources/github") && method === "POST") {
      return Promise.resolve(
        handlers.ingestGithub
          ? handlers.ingestGithub()
          : jsonResponse({ error: "unexpected" }, 500),
      );
    }
    if (
      (url === "/knowledge/sources" || url.startsWith("/knowledge/sources?")) &&
      method === "GET"
    ) {
      return Promise.resolve(
        handlers.list ? handlers.list(url) : jsonResponse(EMPTY_LIST),
      );
    }
    if (url === "/knowledge/sources" && method === "POST") {
      return Promise.resolve(
        handlers.ingestDoc
          ? handlers.ingestDoc()
          : jsonResponse({ error: "unexpected" }, 500),
      );
    }
    if (url.startsWith("/knowledge/sources/") && method === "DELETE") {
      const id = decodeURIComponent(url.split("/").pop() ?? "");
      return Promise.resolve(
        handlers.remove ? handlers.remove(id) : new Response(null, { status: 204 }),
      );
    }
    if (url.startsWith("/knowledge/sources/") && method === "GET") {
      const id = decodeURIComponent(url.split("/").pop() ?? "");
      return Promise.resolve(
        handlers.detail
          ? handlers.detail(id)
          : jsonResponse({ error: "not_found" }, 404),
      );
    }
    if (url === "/integrations/github/connections" && method === "GET") {
      return Promise.resolve(
        handlers.connections
          ? handlers.connections()
          : jsonResponse({ connections: [] }),
      );
    }
    return Promise.resolve(jsonResponse({ error: "unmocked" }, 404));
  });
  vi.stubGlobal("fetch", fetchMock);
  return { fetchMock, calls };
}

function connectedRepo(overrides = {}) {
  return makeGitHubConnection({
    connection_id: "ghconn_1",
    owner: "acme",
    repo: "checkout",
    status: "connected",
    default_branch: "main",
    ...overrides,
  });
}

describe("KnowledgePage — source list", () => {
  it("loads and displays sources with type, status, chunks and provenance", async () => {
    routeFetch({
      list: () =>
        jsonResponse({
          items: [
            makeKnowledgeSource({
              source_id: "ksrc_doc",
              uri: "docs/architecture.md",
              source_type: "doc",
              status: "active",
              chunk_count: 12,
            }),
            makeKnowledgeSource({
              source_id: "ksrc_gh",
              uri: "github/acme/checkout/README.md",
              source_type: "github_doc",
              status: "stale",
              chunk_count: 3,
              provenance: {
                  repo_full_name: "acme/checkout",
                commit_sha: "0123456789abcdef0123456789abcdef01234567",
                requested_ref: "main",
                blob_url: "https://github.com/acme/checkout/blob/x/README.md",
                path: "README.md",
                file_sha: "f".repeat(40),
              },
            }),
          ],
          total: 2,
          limit: 20,
          offset: 0,
        }),
    });

    renderPage();

    expect(await screen.findByText("docs/architecture.md")).toBeInTheDocument();
    expect(screen.getByText("github/acme/checkout/README.md")).toBeInTheDocument();
    expect(screen.getByText(/acme\/checkout @0123456/)).toBeInTheDocument();
    // Status/type labels also appear as filter options — assert ≥1 each.
    expect(screen.getAllByText("Active").length).toBeGreaterThan(0);
    expect(screen.getAllByText("Stale").length).toBeGreaterThan(0);
    expect(screen.getAllByText("Document").length).toBeGreaterThan(0);
    expect(screen.getAllByText("GitHub doc").length).toBeGreaterThan(0);
  });

  it("shows an empty state when there are no sources", async () => {
    routeFetch({});
    renderPage();
    expect(await screen.findByText("No knowledge sources")).toBeInTheDocument();
  });

  it("shows a loading state while the list request is in flight", async () => {
    const pending = deferred<Response>();
    routeFetch({ list: () => pending.promise });
    renderPage();
    expect(screen.getByText(/loading knowledge sources/i)).toBeInTheDocument();
    pending.resolve(jsonResponse(EMPTY_LIST));
    expect(await screen.findByText("No knowledge sources")).toBeInTheDocument();
  });

  it("shows an error state when the list request fails", async () => {
    routeFetch({
      list: () => jsonResponse({ error: "knowledge_unavailable" }, 503),
    });
    renderPage();
    expect(
      await screen.findByText("Could not load knowledge sources"),
    ).toBeInTheDocument();
  });

  it("passes type and status filters to the list API", async () => {
    const { calls } = routeFetch({});
    const user = userEvent.setup();
    renderPage();
    await screen.findByText("No knowledge sources");

    await user.selectOptions(screen.getByLabelText("Filter by type"), "doc");
    await waitFor(() => {
      expect(
        calls.some(
          (c) =>
            c.url.startsWith("/knowledge/sources?") &&
            c.url.includes("source_type=doc"),
        ),
      ).toBe(true);
    });

    await user.selectOptions(screen.getByLabelText("Filter by status"), "stale");
    await waitFor(() => {
      expect(
        calls.some(
          (c) =>
            c.url.startsWith("/knowledge/sources?") &&
            c.url.includes("status=stale") &&
            c.url.includes("source_type=doc"),
        ),
      ).toBe(true);
    });
  });

  it("paginates with limit/offset", async () => {
    const { calls } = routeFetch({
      list: (url) => {
        const offset = Number(new URL(url, "http://x").searchParams.get("offset") ?? 0);
        return jsonResponse({
          items:
            offset === 0
              ? [makeKnowledgeSource({ source_id: "ksrc_a", uri: "a.md" })]
              : [makeKnowledgeSource({ source_id: "ksrc_b", uri: "b.md" })],
          total: 40,
          limit: 20,
          offset,
        });
      },
    });
    const user = userEvent.setup();
    renderPage();
    await screen.findByText("a.md");
    expect(screen.getByText(/1–20 of 40/)).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Next" }));
    expect(await screen.findByText("b.md")).toBeInTheDocument();
    expect(
      calls.some((c) => c.url.includes("offset=20") && c.url.includes("limit=20")),
    ).toBe(true);
    expect(screen.getByText(/21–40 of 40/)).toBeInTheDocument();
  });

  it("renders sources missing optional ingestion/provenance metadata", async () => {
    routeFetch({
      list: () =>
        jsonResponse({
          items: [
            makeKnowledgeSource({
              source_id: "ksrc_min",
              uri: "minimal.txt",
              ingestion: null,
              provenance: null,
            }),
          ],
          total: 1,
          limit: 20,
          offset: 0,
        }),
    });
    renderPage();
    expect(await screen.findByText("minimal.txt")).toBeInTheDocument();
  });
});

describe("KnowledgePage — local document ingestion", () => {
  /** Set a field's value directly — bulk text via user.type is unreliable here. */
  function setField(label: string | RegExp, value: string) {
    fireEvent.change(screen.getByLabelText(label), { target: { value } });
  }

  async function fillDocForm(user: ReturnType<typeof userEvent.setup>) {
    await user.selectOptions(screen.getByLabelText("Type"), "runbook");
    setField("Source URI", "runbooks/rollback.md");
    setField("Content", "# Rollback\n\nSteps to revert.");
  }

  it("submits a valid document and refreshes the list", async () => {
    let listCalls = 0;
    const { calls } = routeFetch({
      list: () => {
        listCalls += 1;
        return jsonResponse(
          listCalls === 1
            ? EMPTY_LIST
            : {
                items: [makeKnowledgeSource({ source_id: "ksrc_new", uri: "runbooks/rollback.md" })],
                total: 1,
                limit: 20,
                offset: 0,
              },
        );
      },
      ingestDoc: () =>
        jsonResponse(
          makeKnowledgeSource({ source_id: "ksrc_new", uri: "runbooks/rollback.md" }),
          201,
        ),
    });
    const user = userEvent.setup();
    renderPage();
    await screen.findByText("No knowledge sources");

    await fillDocForm(user);
    await user.click(screen.getByRole("button", { name: "Ingest document" }));

    expect(await screen.findByText(/Created: runbooks\/rollback\.md/)).toBeInTheDocument();
    const post = calls.find((c) => c.method === "POST" && c.url === "/knowledge/sources");
    expect(post?.body).toMatchObject({
      source_type: "runbook",
      uri: "runbooks/rollback.md",
      content: "# Rollback\n\nSteps to revert.",
    });
    expect(await screen.findByText("runbooks/rollback.md")).toBeInTheDocument();
  });

  it("reports a 200 response as an existing source (not 'created')", async () => {
    routeFetch({
      ingestDoc: () =>
        jsonResponse(
          makeKnowledgeSource({ source_id: "ksrc_old", uri: "docs/arch.md" }),
          200,
        ),
    });
    const user = userEvent.setup();
    renderPage();
    await screen.findByText("No knowledge sources");
    await fillDocForm(user);
    await user.click(screen.getByRole("button", { name: "Ingest document" }));
    expect(
      await screen.findByText(/already existed/i),
    ).toBeInTheDocument();
  });

  it("requires URI and content before submitting", async () => {
    const { calls } = routeFetch({});
    const user = userEvent.setup();
    renderPage();
    await screen.findByText("No knowledge sources");

    await user.click(screen.getByRole("button", { name: "Ingest document" }));
    expect(await screen.findByText(/source uri is required/i)).toBeInTheDocument();

    setField("Source URI", "x.md");
    await user.click(screen.getByRole("button", { name: "Ingest document" }));
    expect(await screen.findByText(/content cannot be empty/i)).toBeInTheDocument();

    expect(calls.some((c) => c.method === "POST")).toBe(false);
  });

  it("rejects documents over the 1 MiB limit client-side", async () => {
    const { calls } = routeFetch({});
    const user = userEvent.setup();
    renderPage();
    await screen.findByText("No knowledge sources");

    setField("Source URI", "big.md");
    setField("Content", "x".repeat(1024 * 1024 + 1));
    await user.click(screen.getByRole("button", { name: "Ingest document" }));

    expect(await screen.findByText(/limit is/i)).toBeInTheDocument();
    expect(calls.some((c) => c.method === "POST")).toBe(false);
  });

  it("prevents duplicate submissions while a request is in flight", async () => {
    const pending = deferred<Response>();
    routeFetch({ ingestDoc: () => pending.promise });
    const user = userEvent.setup();
    renderPage();
    await screen.findByText("No knowledge sources");
    await fillDocForm(user);

    const button = screen.getByRole("button", { name: "Ingest document" });
    await user.click(button);
    expect(button).toBeDisabled();
    expect(screen.getByRole("button", { name: /ingesting/i })).toBeInTheDocument();

    pending.resolve(
      jsonResponse(makeKnowledgeSource(), 201),
    );
    await screen.findByText(/Created:/);
    expect(screen.getByRole("button", { name: "Ingest document" })).toBeEnabled();
  });

  it("surfaces quota errors from the API", async () => {
    routeFetch({
      ingestDoc: () =>
        jsonResponse(
          { error: "knowledge_quota_exceeded", detail: "Knowledge quota exceeded." },
          409,
        ),
    });
    const user = userEvent.setup();
    renderPage();
    await screen.findByText("No knowledge sources");
    await fillDocForm(user);
    await user.click(screen.getByRole("button", { name: "Ingest document" }));
    expect(await screen.findByText(/quota/i)).toBeInTheDocument();
  });
});

describe("KnowledgePage — GitHub ingestion", () => {
  function setField(label: string | RegExp, value: string) {
    fireEvent.change(screen.getByLabelText(label), { target: { value } });
  }

  function fillGithubForm(paths = "README.md\ndocs/arch.md") {
    fireEvent.change(screen.getByLabelText("Repository"), {
      target: { value: "ghconn_1" },
    });
    setField("Git ref", "release/1.2");
    setField(/file paths/i, paths);
  }

  function ghResponse(files: unknown[], counts: Record<string, number>) {
    return jsonResponse({
      connection_id: "ghconn_1",
      owner: "acme",
      repo: "checkout",
      requested_ref: "release/1.2",
      commit_sha: "0123456789abcdef0123456789abcdef01234567",
      files,
      outcome_counts: counts,
    });
  }

  it("offers only connected repositories and prefills the default branch", async () => {
    routeFetch({
      connections: () =>
        jsonResponse({
          connections: [
            connectedRepo(),
            makeGitHubConnection({
              connection_id: "ghconn_err",
              owner: "acme",
              repo: "broken",
              status: "error",
            }),
          ],
        }),
    });
    renderPage();
    await screen.findByText("No knowledge sources");

    const select = await screen.findByLabelText("Repository");
    await waitFor(() => {
      expect(select).toHaveValue("ghconn_1");
    });
    const options = Array.from(select.querySelectorAll("option")).map(
      (o) => o.textContent,
    );
    expect(options).toEqual(["acme/checkout"]);
    expect(screen.getByLabelText("Git ref")).toHaveValue("main");
  });

  it("submits connection, ref and paths; shows pinned SHA and per-file outcomes", async () => {
    const { calls } = routeFetch({
      connections: () => jsonResponse({ connections: [connectedRepo()] }),
      ingestGithub: () =>
        ghResponse(
          [
            {
              path: "README.md",
              outcome: "ingested",
              source_id: "ksrc_1",
              source: makeKnowledgeSource({ source_id: "ksrc_1" }),
            },
            {
              path: "docs/arch.md",
              outcome: "skipped_missing",
              detail: "not_found",
            },
          ],
          { ingested: 1, skipped_missing: 1 },
        ),
    });
    const user = userEvent.setup();
    renderPage();
    await screen.findByText("No knowledge sources");

    fillGithubForm();
    await user.click(screen.getByRole("button", { name: "Ingest from GitHub" }));

    expect(await screen.findByText("GitHub ingestion result")).toBeInTheDocument();
    expect(
      screen.getByText(/acme\/checkout @ release\/1\.2/),
    ).toBeInTheDocument();
    expect(screen.getByText("0123456")).toBeInTheDocument();
    expect(screen.getByText(/Skipped \(missing\)/)).toBeInTheDocument();
    expect(screen.getByText(/partial success/i)).toBeInTheDocument();

    const post = calls.find(
      (c) => c.method === "POST" && c.url === "/knowledge/sources/github",
    );
    expect(post?.body).toEqual({
      connection_id: "ghconn_1",
      ref: "release/1.2",
      paths: ["README.md", "docs/arch.md"],
    });
  });

  it("refreshes the source list after a successful GitHub batch", async () => {
    let listCalls = 0;
    routeFetch({
      connections: () => jsonResponse({ connections: [connectedRepo()] }),
      list: () => {
        listCalls += 1;
        return jsonResponse(
          listCalls > 1
            ? {
                items: [
                  makeKnowledgeSource({
                    source_id: "ksrc_gh",
                    uri: "github/acme/checkout/README.md",
                    source_type: "github_doc",
                  }),
                ],
                total: 1,
                limit: 20,
                offset: 0,
              }
            : EMPTY_LIST,
        );
      },
      ingestGithub: () =>
        ghResponse(
          [{ path: "README.md", outcome: "ingested", source_id: "ksrc_gh" }],
          { ingested: 1 },
        ),
    });
    const user = userEvent.setup();
    renderPage();
    await screen.findByText("No knowledge sources");
    fillGithubForm("README.md");
    await user.click(screen.getByRole("button", { name: "Ingest from GitHub" }));
    expect(
      await screen.findByText("github/acme/checkout/README.md"),
    ).toBeInTheDocument();
  });

  it("rejects duplicate and blank paths client-side", async () => {
    const { calls } = routeFetch({
      connections: () => jsonResponse({ connections: [connectedRepo()] }),
    });
    const user = userEvent.setup();
    renderPage();
    await screen.findByText("No knowledge sources");

    fillGithubForm("README.md\n\nREADME.md");
    await user.click(screen.getByRole("button", { name: "Ingest from GitHub" }));
    expect(await screen.findByText(/Duplicate path/i)).toBeInTheDocument();

    setField(/file paths/i, "   \n  ");
    await user.click(screen.getByRole("button", { name: "Ingest from GitHub" }));
    expect(await screen.findByText(/at least one/i)).toBeInTheDocument();

    expect(calls.some((c) => c.method === "POST")).toBe(false);
  });

  it("surfaces fatal API errors (e.g. rate limit) without a result card", async () => {
    routeFetch({
      connections: () => jsonResponse({ connections: [connectedRepo()] }),
      ingestGithub: () =>
        jsonResponse(
          { error: "github_rate_limited", detail: "GitHub API rate limit exceeded." },
          429,
        ),
    });
    const user = userEvent.setup();
    renderPage();
    await screen.findByText("No knowledge sources");
    fillGithubForm("README.md");
    await user.click(screen.getByRole("button", { name: "Ingest from GitHub" }));
    expect(await screen.findByText(/rate.?limit/i)).toBeInTheDocument();
    expect(screen.queryByText("GitHub ingestion result")).not.toBeInTheDocument();
  });
});

describe("KnowledgePage — detail and deletion", () => {
  it("loads and displays source detail with provenance", async () => {
    routeFetch({
      list: () =>
        jsonResponse({
          items: [makeKnowledgeSource({ source_id: "ksrc_gh" })],
          total: 1,
          limit: 20,
          offset: 0,
        }),
      detail: (id) =>
        jsonResponse(
          makeKnowledgeSource({
            source_id: id,
            uri: "github/acme/checkout/README.md",
            source_type: "github_doc",
            provenance: {
              repo_full_name: "acme/checkout",
              commit_sha: "0123456789abcdef0123456789abcdef01234567",
              requested_ref: "main",
              blob_url: "https://example.invalid/blob",
              path: "README.md",
              file_sha: "f".repeat(40),
            },
          }),
        ),
    });
    const user = userEvent.setup();
    renderPage();
    await screen.findByText("docs/architecture.md");

    await user.click(screen.getByRole("button", { name: "Details" }));
    expect(await screen.findByText("Source detail")).toBeInTheDocument();
    expect(screen.getByText("acme/checkout")).toBeInTheDocument();
    expect(screen.getByText("README.md")).toBeInTheDocument();
    expect(screen.getByText("main")).toBeInTheDocument();
    expect(screen.getByText("Embedder")).toBeInTheDocument();
  });

  it("deletes a source after confirmation and refreshes the list", async () => {
    let deleted = false;
    const { calls } = routeFetch({
      list: () =>
        jsonResponse(
          deleted
            ? EMPTY_LIST
            : {
                items: [makeKnowledgeSource({ source_id: "ksrc_del", uri: "doomed.md" })],
                total: 1,
                limit: 20,
                offset: 0,
              },
        ),
      detail: (id) => jsonResponse(makeKnowledgeSource({ source_id: id, uri: "doomed.md" })),
      remove: () => {
        deleted = true;
        return new Response(null, { status: 204 });
      },
    });
    const user = userEvent.setup();
    renderPage();
    await screen.findByText("doomed.md");

    await user.click(screen.getByRole("button", { name: "Details" }));
    await screen.findByText("Source detail");
    await user.click(screen.getByRole("button", { name: "Delete source" }));
    expect(screen.getByText(/cannot be undone/i)).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Confirm delete" }));

    expect(await screen.findByText("No knowledge sources")).toBeInTheDocument();
    expect(
      calls.some(
        (c) => c.method === "DELETE" && c.url === "/knowledge/sources/ksrc_del",
      ),
    ).toBe(true);
    expect(
      await screen.findByText("Knowledge source deleted."),
    ).toBeInTheDocument();
  });

  it("cancelling the confirmation does not delete", async () => {
    const { calls } = routeFetch({
      list: () =>
        jsonResponse({
          items: [makeKnowledgeSource({ source_id: "ksrc_keep", uri: "keep.md" })],
          total: 1,
          limit: 20,
          offset: 0,
        }),
      detail: (id) => jsonResponse(makeKnowledgeSource({ source_id: id, uri: "keep.md" })),
    });
    const user = userEvent.setup();
    renderPage();
    await screen.findByText("keep.md");
    await user.click(screen.getByRole("button", { name: "Details" }));
    await screen.findByText("Source detail");
    await user.click(screen.getByRole("button", { name: "Delete source" }));
    await user.click(screen.getByRole("button", { name: "Cancel" }));

    expect(calls.some((c) => c.method === "DELETE")).toBe(false);
    expect(screen.getAllByText("keep.md").length).toBeGreaterThan(0);
  });

  it("handles a 404 on delete by refreshing the list", async () => {
    let gone = false;
    routeFetch({
      list: () =>
        jsonResponse(
          gone
            ? EMPTY_LIST
            : {
                items: [makeKnowledgeSource({ source_id: "ksrc_gone", uri: "gone.md" })],
                total: 1,
                limit: 20,
                offset: 0,
              },
        ),
      detail: (id) => jsonResponse(makeKnowledgeSource({ source_id: id, uri: "gone.md" })),
      remove: () => {
        gone = true;
        return jsonResponse({ error: "source_not_found" }, 404);
      },
    });
    const user = userEvent.setup();
    renderPage();
    await screen.findByText("gone.md");
    await user.click(screen.getByRole("button", { name: "Details" }));
    await screen.findByText("Source detail");
    await user.click(screen.getByRole("button", { name: "Delete source" }));
    await user.click(screen.getByRole("button", { name: "Confirm delete" }));

    // The stale row is gone after the refresh; the error is surfaced too.
    await waitFor(() => {
      expect(screen.queryByText("gone.md")).not.toBeInTheDocument();
    });
  });

  it("shows an error when the detail request fails", async () => {
    routeFetch({
      list: () =>
        jsonResponse({
          items: [makeKnowledgeSource({ source_id: "ksrc_x", uri: "x.md" })],
          total: 1,
          limit: 20,
          offset: 0,
        }),
      detail: () => jsonResponse({ error: "source_not_found" }, 404),
    });
    const user = userEvent.setup();
    renderPage();
    await screen.findByText("x.md");
    await user.click(screen.getByRole("button", { name: "Details" }));
    expect(
      await screen.findByText("Could not load source"),
    ).toBeInTheDocument();
  });
});
