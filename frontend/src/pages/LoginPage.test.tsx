import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { AuthProvider } from "../auth/AuthContext";
import { LoginPage } from "./LoginPage";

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

function renderLogin(initialPath = "/login") {
  return render(
    <MemoryRouter initialEntries={[initialPath]}>
      <AuthProvider>
        <Routes>
          <Route path="/login" element={<LoginPage />} />
          <Route path="/" element={<div>dashboard-stub</div>} />
          <Route path="/investigations/:id" element={<div>workspace-stub</div>} />
          <Route path="*" element={<div>other-stub</div>} />
        </Routes>
      </AuthProvider>
    </MemoryRouter>,
  );
}

function mockSessionAndLogin(loginResponse: () => Response) {
  const fetchMock = vi.fn((input: RequestInfo | URL, _init?: RequestInit) => {
    const url = String(input);
    if (url.includes("/auth/me")) {
      return Promise.resolve(
        jsonResponse({ error: "unauthorized", detail: "no session" }, 401),
      );
    }
    if (url.includes("/auth/login")) {
      return Promise.resolve(loginResponse());
    }
    return Promise.reject(new Error(`unexpected url ${url}`));
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("LoginPage", () => {
  it("renders email and password fields", async () => {
    mockSessionAndLogin(() => jsonResponse({ user: USER }));
    renderLogin();

    expect(await screen.findByLabelText(/email/i)).toBeInTheDocument();
    expect(screen.getByLabelText(/password/i)).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: /create an account/i }),
    ).toHaveAttribute("href", "/register");
  });

  it("validates required fields before calling the API", async () => {
    const fetchMock = mockSessionAndLogin(() => jsonResponse({ user: USER }));
    renderLogin();
    await screen.findByLabelText(/email/i);

    await userEvent.click(screen.getByRole("button", { name: /sign in/i }));

    expect(await screen.findByRole("alert")).toHaveTextContent(/valid email/i);
    expect(
      fetchMock.mock.calls.some(([u]) => String(u).includes("/auth/login")),
    ).toBe(false);
  });

  it("logs in successfully and navigates to the requested destination", async () => {
    const fetchMock = mockSessionAndLogin(() => jsonResponse({ user: USER }));
    // Simulate a guard redirect: login was reached with a `from` location.
    render(
      <MemoryRouter
        initialEntries={[
          {
            pathname: "/login",
            state: { from: { pathname: "/investigations/inc_9" } },
          },
        ]}
      >
        <AuthProvider>
          <Routes>
            <Route path="/login" element={<LoginPage />} />
            <Route path="/investigations/:id" element={<div>workspace-stub</div>} />
            <Route path="*" element={<div>other-stub</div>} />
          </Routes>
        </AuthProvider>
      </MemoryRouter>,
    );

    await userEvent.type(await screen.findByLabelText(/email/i), "alice@example.com");
    await userEvent.type(screen.getByLabelText(/password/i), "sup3r-secret");
    await userEvent.click(screen.getByRole("button", { name: /sign in/i }));

    await waitFor(() =>
      expect(screen.getByText("workspace-stub")).toBeInTheDocument(),
    );
    const loginCall = fetchMock.mock.calls.find(([u]) =>
      String(u).includes("/auth/login"),
    );
    expect(loginCall).toBeDefined();
    const init = loginCall![1] as RequestInit;
    expect(init.method).toBe("POST");
    expect(JSON.parse(String(init.body))).toEqual({
      email: "alice@example.com",
      password: "sup3r-secret",
    });
  });

  it("shows the backend error on invalid credentials", async () => {
    mockSessionAndLogin(() =>
      jsonResponse(
        { error: "invalid_credentials", detail: "Invalid email or password." },
        401,
      ),
    );
    renderLogin();

    await userEvent.type(await screen.findByLabelText(/email/i), "a@b.com");
    await userEvent.type(screen.getByLabelText(/password/i), "wrong-pass");
    await userEvent.click(screen.getByRole("button", { name: /sign in/i }));

    expect(await screen.findByRole("alert")).toHaveTextContent(
      /invalid email or password/i,
    );
  });

  it("redirects authenticated users away from the login form", async () => {
    const fetchMock = vi.fn((input: RequestInfo | URL, _init?: RequestInit) => {
      const url = String(input);
      if (url.includes("/auth/me")) {
        return Promise.resolve(jsonResponse({ user: USER, session: { expires_at: "2030-01-01T00:00:00Z" } }));
      }
      if (url === "/investigations") {
        return Promise.resolve(jsonResponse({ investigations: [] }));
      }
      return Promise.reject(new Error(`unexpected url ${url}`));
    });
    vi.stubGlobal("fetch", fetchMock);
    renderLogin();

    await waitFor(() =>
      expect(screen.getByText("dashboard-stub")).toBeInTheDocument(),
    );
    expect(screen.queryByLabelText(/password/i)).not.toBeInTheDocument();
  });
});
