import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { App } from "./App";

const USER = {
  user_id: "u_abc",
  email: "alice@example.com",
  display_name: null,
  role: "user",
};

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

/** Route-aware fetch mock for the whole app shell. */
function mockBackend(options: {
  session?: Response;
  login?: Response;
  investigations?: unknown;
}) {
  const fetchMock = vi.fn((input: RequestInfo | URL, _init?: RequestInit) => {
    const url = String(input);
    if (url.includes("/auth/me")) {
      return Promise.resolve(options.session ?? jsonResponse({ error: "unauthorized" }, 401));
    }
    if (url.includes("/auth/login")) {
      return Promise.resolve(options.login ?? jsonResponse({ user: USER }));
    }
    if (url.includes("/auth/logout")) {
      return Promise.resolve(new Response(null, { status: 204 }));
    }
    if (url === "/investigations") {
      return Promise.resolve(
        jsonResponse({ investigations: (options.investigations as string[]) ?? [] }),
      );
    }
    // Workspace/detail endpoints — enough for routing assertions.
    if (url.includes("/investigations/")) {
      return Promise.resolve(
        jsonResponse({ error: "investigation_not_found", detail: "not found" }, 404),
      );
    }
    return Promise.reject(new Error(`unexpected url ${url}`));
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

afterEach(() => {
  vi.unstubAllGlobals();
  window.history.pushState({}, "", "/");
});

describe("App routing + auth guards", () => {
  it("redirects unauthenticated users to /login and preserves the destination", async () => {
    window.history.pushState({}, "", "/investigations/inc_42");
    const fetchMock = mockBackend({});
    render(<App />);

    // Login form appears — protected workspace never renders first.
    expect(await screen.findByLabelText(/email/i)).toBeInTheDocument();
    expect(screen.queryByText(/workspace/i)).not.toBeInTheDocument();

    // Log in; the app must return to the originally requested route.
    await userEvent.type(screen.getByLabelText(/email/i), "alice@example.com");
    await userEvent.type(screen.getByLabelText(/password/i), "sup3r-secret");
    await userEvent.click(screen.getByRole("button", { name: /sign in/i }));

    await waitFor(() => {
      expect(
        fetchMock.mock.calls.some(([u]) => String(u).includes("/investigations/inc_42")),
      ).toBe(true);
    });
  });

  it("shows a loading state while the session check is in flight", async () => {
    let resolveMe: ((r: Response) => void) | null = null;
    const fetchMock = vi.fn((input: RequestInfo | URL, _init?: RequestInit) => {
      const url = String(input);
      if (url.includes("/auth/me")) {
        return new Promise<Response>((resolve) => {
          resolveMe = resolve;
        });
      }
      return Promise.reject(new Error(`unexpected url ${url}`));
    });
    vi.stubGlobal("fetch", fetchMock);
    window.history.pushState({}, "", "/");
    render(<App />);

    expect(await screen.findByText(/checking your session/i)).toBeInTheDocument();
    expect(screen.queryByLabelText(/email/i)).not.toBeInTheDocument();

    resolveMe!(jsonResponse({ error: "unauthorized" }, 401));
    expect(await screen.findByLabelText(/email/i)).toBeInTheDocument();
  });

  it("redirects authenticated users away from /login", async () => {
    window.history.pushState({}, "", "/login");
    mockBackend({
      session: jsonResponse({
        user: USER,
        session: { expires_at: "2030-01-01T00:00:00Z" },
      }),
    });
    render(<App />);

    await waitFor(() =>
      expect(screen.getByText(/no investigations yet/i)).toBeInTheDocument(),
    );
    expect(screen.queryByLabelText(/password/i)).not.toBeInTheDocument();
  });

  it("logs out and returns to the login screen", async () => {
    window.history.pushState({}, "", "/");
    const fetchMock = mockBackend({
      session: jsonResponse({
        user: USER,
        session: { expires_at: "2030-01-01T00:00:00Z" },
      }),
    });
    render(<App />);

    await screen.findByText(/no investigations yet/i);
    await userEvent.click(screen.getByRole("button", { name: /log out/i }));

    await waitFor(() =>
      expect(screen.getByLabelText(/email/i)).toBeInTheDocument(),
    );
    expect(
      fetchMock.mock.calls.some(([u]) => String(u).includes("/auth/logout")),
    ).toBe(true);
  });
});
