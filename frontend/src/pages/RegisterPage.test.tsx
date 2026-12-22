import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { AuthProvider } from "../auth/AuthContext";
import { RegisterPage } from "./RegisterPage";

const USER = {
  user_id: "u_new",
  email: "new@example.com",
  display_name: "New User",
  role: "user",
};

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function renderRegister(registerResponse: () => Response) {
  const fetchMock = vi.fn((input: RequestInfo | URL, _init?: RequestInit) => {
    const url = String(input);
    if (url.includes("/auth/me")) {
      return Promise.resolve(
        jsonResponse({ error: "unauthorized", detail: "no session" }, 401),
      );
    }
    if (url.includes("/auth/register")) {
      return Promise.resolve(registerResponse());
    }
    return Promise.reject(new Error(`unexpected url ${url}`));
  });
  vi.stubGlobal("fetch", fetchMock);

  render(
    <MemoryRouter initialEntries={["/register"]}>
      <AuthProvider>
        <Routes>
          <Route path="/register" element={<RegisterPage />} />
          <Route path="/" element={<div>dashboard-stub</div>} />
          <Route path="*" element={<div>other-stub</div>} />
        </Routes>
      </AuthProvider>
    </MemoryRouter>,
  );
  return fetchMock;
}

async function fillForm() {
  await userEvent.type(await screen.findByLabelText(/email/i), "new@example.com");
  await userEvent.type(
    screen.getByLabelText(/display name/i),
    "New User",
  );
  await userEvent.type(screen.getByLabelText(/password/i), "sup3r-secret");
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("RegisterPage", () => {
  it("registers and navigates to the dashboard", async () => {
    const fetchMock = renderRegister(() =>
      jsonResponse({ user: USER }, 201),
    );
    await fillForm();
    await userEvent.click(
      screen.getByRole("button", { name: /create account/i }),
    );

    await waitFor(() =>
      expect(screen.getByText("dashboard-stub")).toBeInTheDocument(),
    );
    const call = fetchMock.mock.calls.find(([u]) =>
      String(u).includes("/auth/register"),
    );
    const init = call![1] as RequestInit;
    expect(JSON.parse(String(init.body))).toEqual({
      email: "new@example.com",
      password: "sup3r-secret",
      display_name: "New User",
    });
  });

  it("shows a clean notice when registration is disabled", async () => {
    renderRegister(() =>
      jsonResponse(
        { error: "registration_disabled", detail: "Public registration is not enabled." },
        403,
      ),
    );
    await fillForm();
    await userEvent.click(
      screen.getByRole("button", { name: /create account/i }),
    );

    expect(await screen.findByRole("status")).toHaveTextContent(
      /registration is not enabled/i,
    );
    expect(
      screen.getByRole("link", { name: /back to sign in/i }),
    ).toHaveAttribute("href", "/login");
    // Form is replaced — no broken retry path.
    expect(screen.queryByLabelText(/password/i)).not.toBeInTheDocument();
  });

  it("surfaces server errors such as duplicate email", async () => {
    renderRegister(() =>
      jsonResponse(
        { error: "email_taken", detail: "An account with this email already exists." },
        409,
      ),
    );
    await fillForm();
    await userEvent.click(
      screen.getByRole("button", { name: /create account/i }),
    );

    expect(await screen.findByRole("alert")).toHaveTextContent(
      /already exists/i,
    );
  });

  it("rejects short passwords client-side", async () => {
    const fetchMock = renderRegister(() => jsonResponse({ user: USER }, 201));
    await screen.findByLabelText(/email/i);
    await userEvent.type(screen.getByLabelText(/email/i), "new@example.com");
    await userEvent.type(screen.getByLabelText(/password/i), "short");
    await userEvent.click(
      screen.getByRole("button", { name: /create account/i }),
    );

    expect(await screen.findByRole("alert")).toHaveTextContent(/8 characters/i);
    expect(
      fetchMock.mock.calls.some(([u]) => String(u).includes("/auth/register")),
    ).toBe(false);
  });
});
