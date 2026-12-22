import { afterEach, describe, expect, it, vi } from "vitest";

import {
  ApiError,
  createInvestigation,
  getInvestigation,
  getSession,
  listInvestigations,
  login,
  logout,
  register,
  submitApproval,
  UNAUTHORIZED_EVENT,
} from "./client";

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("listInvestigations", () => {
  it("returns the investigation IDs from the allowlisted payload", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(jsonResponse({ investigations: ["a", "b"] })),
    );

    await expect(listInvestigations()).resolves.toEqual(["a", "b"]);
  });
});

describe("error handling", () => {
  it("maps a backend error body onto a typed ApiError", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        jsonResponse({ error: "incident_not_found", detail: "Incident 'x' not found." }, 404),
      ),
    );

    await expect(getInvestigation("x")).rejects.toMatchObject({
      name: "ApiError",
      status: 404,
      code: "incident_not_found",
      message: "Incident 'x' not found.",
    });
  });

  it("falls back to a generic message for a non-JSON error body", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(new Response("<html>nope</html>", { status: 502 })),
    );

    const error = await getInvestigation("x").catch((e: unknown) => e);
    expect(error).toBeInstanceOf(ApiError);
    expect((error as ApiError).status).toBe(502);
    expect((error as ApiError).code).toBe("request_failed");
  });

  it("reports an unreachable backend as a network error", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new TypeError("failed to fetch")));

    const error = await listInvestigations().catch((e: unknown) => e);
    expect(error).toBeInstanceOf(ApiError);
    expect((error as ApiError).code).toBe("network_error");
    expect((error as ApiError).status).toBe(0);
  });
});

describe("createInvestigation", () => {
  it("posts the backend request shape and opts into async dispatch", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValue(
        jsonResponse({ investigation_id: "inc_01", status: "RUNNING" }, 202),
      );
    vi.stubGlobal("fetch", fetchMock);

    await createInvestigation("inc_01");

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/investigations");
    expect(init.method).toBe("POST");
    expect(init.body).toBe(JSON.stringify({ incident_id: "inc_01" }));
    expect((init.headers as Record<string, string>).Prefer).toBe("respond-async");
  });
});

describe("submitApproval", () => {
  it("posts the backend approval contract and returns the persisted record", async () => {
    const body = {
      investigation_id: "inc_01",
      approval: {
        proposal_id: "FIX-001",
        status: "APPROVED",
        decision: "approved",
        approved_by: "dana",
        timestamp: "2026-08-28T15:00:00Z",
        notes: null,
      },
      status: "APPROVED",
      human_approval_notice:
        "HUMAN REVIEW RECORDED — fix patch has not been applied.",
    };
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse(body));
    vi.stubGlobal("fetch", fetchMock);

    const response = await submitApproval("inc_01", {
      proposal_id: "FIX-001",
      decision: "approved",
      reviewer: "dana",
      notes: "looks correct",
    });

    expect(response).toEqual(body);
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/investigations/inc_01/approval");
    expect(init.method).toBe("POST");
    expect((init.headers as Record<string, string>)["Content-Type"]).toBe(
      "application/json",
    );
    expect(init.body).toBe(
      JSON.stringify({
        proposal_id: "FIX-001",
        decision: "approved",
        reviewer: "dana",
        notes: "looks correct",
      }),
    );
  });

  it("surfaces a 409 from a repeated decision as a typed error", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        jsonResponse(
          {
            error: "proposal_already_reviewed",
            detail: "Proposal 'FIX-001' has already been reviewed.",
          },
          409,
        ),
      ),
    );

    await expect(
      submitApproval("inc_01", {
        proposal_id: "FIX-001",
        decision: "rejected",
        reviewer: "dana",
      }),
    ).rejects.toMatchObject({
      name: "ApiError",
      status: 409,
      code: "proposal_already_reviewed",
    });
  });
});

/* ── Mission 28.1.3.3 — cookie-session auth endpoints ─────────────────── */

describe("credentials mode", () => {
  it("sends credentials: include on every request", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValue(jsonResponse({ investigations: [] }));
    vi.stubGlobal("fetch", fetchMock);

    await listInvestigations();
    const init = fetchMock.mock.calls[0][1] as RequestInit;
    expect(init.credentials).toBe("include");
  });
});

describe("auth endpoints", () => {
  it("getSession returns the user profile and session expiry", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        jsonResponse({
          user: { user_id: "u_1", email: "a@b.c", display_name: null, role: "user" },
          session: { expires_at: "2030-01-01T00:00:00Z" },
        }),
      ),
    );

    const me = await getSession();
    expect(me.user.email).toBe("a@b.c");
    expect(me.session.expires_at).toBe("2030-01-01T00:00:00Z");
  });

  it("login posts email+password and returns the safe user", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      jsonResponse({
        user: { user_id: "u_1", email: "a@b.c", display_name: null, role: "user" },
      }),
    );
    vi.stubGlobal("fetch", fetchMock);

    const user = await login("a@b.c", "secret-pass");
    expect(user.user_id).toBe("u_1");
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/auth/login");
    expect(init.method).toBe("POST");
    expect(JSON.parse(String(init.body))).toEqual({
      email: "a@b.c",
      password: "secret-pass",
    });
    expect(init.credentials).toBe("include");
  });

  it("register sends display_name only when provided", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      jsonResponse(
        {
          user: { user_id: "u_2", email: "c@d.e", display_name: "Cee", role: "user" },
        },
        201,
      ),
    );
    vi.stubGlobal("fetch", fetchMock);

    await register("c@d.e", "secret-pass", "Cee");
    expect(JSON.parse(String(fetchMock.mock.calls[0][1]!.body))).toEqual({
      email: "c@d.e",
      password: "secret-pass",
      display_name: "Cee",
    });
  });

  it("logout tolerates the 204 empty response", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(new Response(null, { status: 204 })),
    );
    await expect(logout()).resolves.toBeUndefined();
  });

  it("dispatches sentinel:unauthorized on a 401 response", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        jsonResponse({ error: "unauthorized", detail: "expired" }, 401),
      ),
    );
    const listener = vi.fn();
    window.addEventListener(UNAUTHORIZED_EVENT, listener);
    try {
      await expect(listInvestigations()).rejects.toBeInstanceOf(ApiError);
      expect(listener).toHaveBeenCalledTimes(1);
    } finally {
      window.removeEventListener(UNAUTHORIZED_EVENT, listener);
    }
  });

  it("does not dispatch the event for non-401 errors", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        jsonResponse({ error: "boom", detail: "nope" }, 500),
      ),
    );
    const listener = vi.fn();
    window.addEventListener(UNAUTHORIZED_EVENT, listener);
    try {
      await expect(listInvestigations()).rejects.toBeInstanceOf(ApiError);
      expect(listener).not.toHaveBeenCalled();
    } finally {
      window.removeEventListener(UNAUTHORIZED_EVENT, listener);
    }
  });
});
