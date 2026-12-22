import { StrictMode } from "react";
import { act, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { UNAUTHORIZED_EVENT } from "../api/client";
import { AuthProvider, useAuth } from "./AuthContext";

const USER = {
  user_id: "u_abc",
  email: "alice@example.com",
  display_name: "Alice",
  role: "user",
};

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

/** Probe exposing auth state plus action buttons for tests. */
function Probe() {
  const { status, user, error, refresh, login, logout } = useAuth();
  return (
    <div>
      <span data-testid="status">{status}</span>
      <span data-testid="user">{user?.email ?? ""}</span>
      <span data-testid="error">{error ?? ""}</span>
      <button onClick={() => void refresh()}>refresh</button>
      <button onClick={() => void login("a@b.com", "pw")}>do-login</button>
      <button onClick={() => void logout().catch(() => undefined)}>do-logout</button>
    </div>
  );
}

function renderProvider() {
  return render(
    <StrictMode>
      <AuthProvider>
        <Probe />
      </AuthProvider>
    </StrictMode>,
  );
}

function mockFetch(handler: (url: string) => Response | Promise<Response>) {
  const fn = vi.fn((input: RequestInfo | URL, _init?: RequestInit) => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
    return Promise.resolve(handler(url));
  });
  vi.stubGlobal("fetch", fn);
  return fn;
}

const ME_OK = () =>
  jsonResponse({ user: USER, session: { expires_at: "2030-01-01T00:00:00Z" } });

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("AuthProvider session check", () => {
  it("checks /auth/me once on mount and becomes authenticated", async () => {
    const fetchMock = mockFetch(() => ME_OK());
    renderProvider();

    await waitFor(() =>
      expect(screen.getByTestId("status")).toHaveTextContent("authenticated"),
    );
    expect(screen.getByTestId("user")).toHaveTextContent("alice@example.com");
    // StrictMode double-mount must not duplicate the session check.
    const meCalls = fetchMock.mock.calls.filter(([u]) => String(u).includes("/auth/me"));
    expect(meCalls).toHaveLength(1);
  });

  it("becomes unauthenticated on 401", async () => {
    mockFetch(() =>
      jsonResponse({ error: "unauthorized", detail: "nope" }, 401),
    );
    renderProvider();

    await waitFor(() =>
      expect(screen.getByTestId("status")).toHaveTextContent("unauthenticated"),
    );
  });

  it("enters error state on network failure and recovers via refresh", async () => {
    let calls = 0;
    mockFetch(() => {
      calls += 1;
      if (calls === 1) return Promise.reject(new TypeError("offline"));
      return ME_OK();
    });
    renderProvider();

    await waitFor(() =>
      expect(screen.getByTestId("status")).toHaveTextContent("error"),
    );

    screen.getByText("refresh").click();
    await waitFor(() =>
      expect(screen.getByTestId("status")).toHaveTextContent("authenticated"),
    );
  });
});

describe("AuthProvider actions", () => {
  it("login() authenticates with the returned user", async () => {
    mockFetch((url) => {
      if (url.includes("/auth/me")) {
        return jsonResponse({ error: "unauthorized" }, 401);
      }
      if (url.includes("/auth/login")) {
        return jsonResponse({ user: USER });
      }
      throw new Error(`unexpected ${url}`);
    });
    renderProvider();
    await waitFor(() =>
      expect(screen.getByTestId("status")).toHaveTextContent("unauthenticated"),
    );

    screen.getByText("do-login").click();
    await waitFor(() =>
      expect(screen.getByTestId("status")).toHaveTextContent("authenticated"),
    );
    expect(screen.getByTestId("user")).toHaveTextContent("alice@example.com");
  });

  it("logout() clears the session on success", async () => {
    mockFetch((url) => {
      if (url.includes("/auth/me")) return ME_OK();
      if (url.includes("/auth/logout")) return new Response(null, { status: 204 });
      throw new Error(`unexpected ${url}`);
    });
    renderProvider();
    await waitFor(() =>
      expect(screen.getByTestId("status")).toHaveTextContent("authenticated"),
    );

    screen.getByText("do-logout").click();
    await waitFor(() =>
      expect(screen.getByTestId("status")).toHaveTextContent("unauthenticated"),
    );
    expect(screen.getByTestId("user")).toHaveTextContent("");
  });

  it("logout() keeps the authenticated state when the session is still valid", async () => {
    mockFetch((url) => {
      if (url.includes("/auth/me")) return ME_OK();
      if (url.includes("/auth/logout")) {
        return jsonResponse({ error: "request_failed", detail: "boom" }, 500);
      }
      throw new Error(`unexpected ${url}`);
    });
    renderProvider();
    await waitFor(() =>
      expect(screen.getByTestId("status")).toHaveTextContent("authenticated"),
    );

    screen.getByText("do-logout").click();
    // refresh() re-checks /auth/me → still authenticated → logout throws,
    // probe swallows it, state must remain authenticated (honest, not stale).
    await waitFor(() =>
      expect(screen.getByTestId("status")).toHaveTextContent("authenticated"),
    );
  });

  it("drops to unauthenticated when the API reports 401 mid-session", async () => {
    mockFetch(() => ME_OK());
    renderProvider();
    await waitFor(() =>
      expect(screen.getByTestId("status")).toHaveTextContent("authenticated"),
    );

    act(() => {
      window.dispatchEvent(new Event(UNAUTHORIZED_EVENT));
    });
    await waitFor(() =>
      expect(screen.getByTestId("status")).toHaveTextContent("unauthenticated"),
    );
  });
});
