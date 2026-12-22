/**
 * Login screen (Mission 28.1.3.3).
 *
 * Posts credentials to `POST /auth/login`; the backend sets the HttpOnly
 * session cookie and returns the safe user profile. On success the auth
 * provider becomes authenticated and the user is returned to the page they
 * originally requested (router state `from`), defaulting to the dashboard.
 */

import { useState, type FormEvent } from "react";
import {
  Link,
  Navigate,
  useLocation,
  useNavigate,
} from "react-router-dom";

import { useAuth } from "../auth/AuthContext";
import { ApiError } from "../api/client";
import { LoadingState } from "../components/States";

interface LocationState {
  from?: { pathname?: string };
}

export function LoginPage() {
  const { status, login } = useAuth();
  const navigate = useNavigate();
  const location = useLocation();

  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  const from =
    (location.state as LocationState | null)?.from?.pathname ?? "/";

  // Already authenticated (or session check still running): leave the form.
  if (status === "loading") {
    return <LoadingState message="Checking your session…" />;
  }
  if (status === "authenticated") {
    return <Navigate to={from} replace />;
  }

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setError(null);

    const trimmedEmail = email.trim();
    if (!trimmedEmail || !trimmedEmail.includes("@")) {
      setError("Enter a valid email address.");
      return;
    }
    if (!password) {
      setError("Enter your password.");
      return;
    }

    setSubmitting(true);
    try {
      await login(trimmedEmail, password);
      navigate(from, { replace: true });
    } catch (err) {
      setError(
        err instanceof ApiError
          ? err.message
          : "Sign-in failed. Check your connection and try again.",
      );
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <section className="page page--narrow">
      <div className="page__head">
        <div>
          <h1>Sign in</h1>
          <p className="page__subtitle">
            Sign in to view and manage your investigations.
          </p>
        </div>
      </div>

      <form className="card form" onSubmit={handleSubmit} noValidate>
        <div className="field">
          <label htmlFor="login_email">Email</label>
          <input
            id="login_email"
            name="email"
            type="email"
            autoComplete="email"
            autoFocus
            required
            value={email}
            onChange={(event) => setEmail(event.target.value)}
            disabled={submitting}
          />
        </div>

        <div className="field">
          <label htmlFor="login_password">Password</label>
          <input
            id="login_password"
            name="password"
            type="password"
            autoComplete="current-password"
            required
            value={password}
            onChange={(event) => setPassword(event.target.value)}
            disabled={submitting}
          />
        </div>

        {error && (
          <div className="alert alert--error" role="alert">
            {error}
          </div>
        )}

        <div className="form__actions">
          <button
            type="submit"
            className="button button--primary"
            disabled={submitting}
          >
            {submitting ? "Signing in…" : "Sign in"}
          </button>
        </div>

        <p className="auth__links muted">
          New to Sentinel? <Link to="/register">Create an account</Link>
        </p>
      </form>
    </section>
  );
}
