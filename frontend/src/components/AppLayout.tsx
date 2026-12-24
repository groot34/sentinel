import { useState } from "react";
import { Link, NavLink, Outlet, useNavigate } from "react-router-dom";

import { useAuth } from "../auth/AuthContext";
import { ApiError } from "../api/client";

/** Application shell: header, primary navigation and page outlet. */
export function AppLayout() {
  const { user, logout } = useAuth();
  const navigate = useNavigate();
  const [logoutError, setLogoutError] = useState<string | null>(null);

  async function handleLogout() {
    setLogoutError(null);
    try {
      await logout();
      navigate("/login", { replace: true });
    } catch (err) {
      // The session is still valid server-side — the provider kept the
      // authenticated state, so surface the failure honestly.
      setLogoutError(
        err instanceof ApiError
          ? err.message
          : "Logout failed. Check your connection and try again.",
      );
    }
  }

  return (
    <div className="app">
      <header className="app__header">
        <Link to="/" className="brand">
          <span className="brand__mark" aria-hidden="true" />
          <span className="brand__name">Sentinel</span>
          <span className="brand__tag">Incident Investigator</span>
        </Link>
        <nav className="nav" aria-label="Primary">
          <NavLink
            to="/"
            end
            className={({ isActive }) => (isActive ? "nav__link nav__link--active" : "nav__link")}
          >
            Investigations
          </NavLink>
          <NavLink
            to="/new"
            className={({ isActive }) => (isActive ? "nav__link nav__link--active" : "nav__link")}
          >
            New investigation
          </NavLink>
          <NavLink
            to="/connections"
            className={({ isActive }) => (isActive ? "nav__link nav__link--active" : "nav__link")}
          >
            GitHub connections
          </NavLink>
          <NavLink
            to="/knowledge"
            className={({ isActive }) => (isActive ? "nav__link nav__link--active" : "nav__link")}
          >
            Knowledge
          </NavLink>
        </nav>
        <div className="nav__account">
          {user?.email && (
            <span className="nav__user" title={user.user_id}>
              {user.email}
            </span>
          )}
          <button
            type="button"
            className="button button--ghost"
            onClick={() => void handleLogout()}
          >
            Log out
          </button>
        </div>
        {logoutError && (
          <div className="alert alert--error app__logout-error" role="alert">
            {logoutError}
          </div>
        )}
      </header>
      <main className="app__main">
        <Outlet />
      </main>
      <footer className="app__footer">
        <span>Sentinel 2.0 — read-only diagnosis; fixes require human approval.</span>
      </footer>
    </div>
  );
}
