import { useState } from "react";
import { Link, NavLink, Outlet, useNavigate } from "react-router-dom";

import { useAuth } from "../auth/AuthContext";
import { ApiError } from "../api/client";

function navClass(isActive: boolean): string {
  return isActive ? "side__link side__link--active" : "side__link";
}

/**
 * Application shell: branded sidebar navigation on desktop, compact top bar
 * on mobile, with the routed page in the content column.
 */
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
      <aside className="sidebar">
        <Link to="/" className="brand">
          <span className="brand__mark" aria-hidden="true" />
          <span className="brand__name">Sentinel</span>
        </Link>

        <nav className="side__nav" aria-label="Primary">
          <div className="side__group">
            <span className="side__label">Investigate</span>
            <NavLink to="/" end className={({ isActive }) => navClass(isActive)}>
              Investigations
            </NavLink>
            <NavLink to="/new" className={({ isActive }) => navClass(isActive)}>
              New investigation
            </NavLink>
          </div>
          <div className="side__group">
            <span className="side__label">Workspace</span>
            <NavLink
              to="/knowledge"
              className={({ isActive }) => navClass(isActive)}
            >
              Knowledge
            </NavLink>
            <NavLink
              to="/connections"
              className={({ isActive }) => navClass(isActive)}
            >
              GitHub connections
            </NavLink>
          </div>
        </nav>

        <div className="sidebar__account">
          {user?.email && (
            <span className="sidebar__user" title={user.user_id}>
              {user.email}
            </span>
          )}
          <button
            type="button"
            className="button button--ghost button--block"
            onClick={() => void handleLogout()}
          >
            Log out
          </button>
        </div>
      </aside>

      <div className="app__body">
        <main className="app__main">
          <Outlet />
        </main>
        <footer className="app__footer">
          <span>
            Sentinel 2.0 — read-only diagnosis; fixes require human approval.
          </span>
        </footer>
        {logoutError && (
          <div className="alert alert--error app__logout-error" role="alert">
            {logoutError}
          </div>
        )}
      </div>
    </div>
  );
}
