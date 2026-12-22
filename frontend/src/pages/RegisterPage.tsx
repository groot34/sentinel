/**
 * Registration screen (Mission 28.1.3.3).
 *
 * Posts to `POST /auth/register`. Public registration is disabled by default
 * on the backend — a 403 `registration_disabled` response replaces the form
 * with a clear notice instead of leaving a broken flow. Other failures
 * (duplicate email, weak password, validation) surface the backend message.
 */

import { useState, type FormEvent } from "react";
import { Link, Navigate, useNavigate } from "react-router-dom";

import { useAuth } from "../auth/AuthContext";
import { ApiError } from "../api/client";
import { LoadingState } from "../components/States";

export function RegisterPage() {
  const { status, register } = useAuth();
  const navigate = useNavigate();

  const [email, setEmail] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [registrationDisabled, setRegistrationDisabled] = useState(false);
  const [submitting, setSubmitting] = useState(false);

  if (status === "loading") {
    return <LoadingState message="Checking your session…" />;
  }
  if (status === "authenticated") {
    return <Navigate to="/" replace />;
  }

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setError(null);

    const trimmedEmail = email.trim();
    if (!trimmedEmail || !trimmedEmail.includes("@")) {
      setError("Enter a valid email address.");
      return;
    }
    if (password.length < 8) {
      setError("Password must be at least 8 characters.");
      return;
    }

    setSubmitting(true);
    try {
      await register(
        trimmedEmail,
        password,
        displayName.trim() || undefined,
      );
      navigate("/", { replace: true });
    } catch (err) {
      if (err instanceof ApiError && err.code === "registration_disabled") {
        setRegistrationDisabled(true);
      } else {
        setError(
          err instanceof ApiError
            ? err.message
            : "Registration failed. Check your connection and try again.",
        );
      }
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <section className="page page--narrow">
      <div className="page__head">
        <div>
          <h1>Create account</h1>
          <p className="page__subtitle">
            Register to start investigating incidents.
          </p>
        </div>
      </div>

      {registrationDisabled ? (
        <div className="card">
          <div className="alert alert--info" role="status">
            Public registration is not enabled on this deployment. Contact
            your administrator for an account, or sign in if you already have
            one.
          </div>
          <p className="auth__links">
            <Link to="/login">Back to sign in</Link>
          </p>
        </div>
      ) : (
        <form className="card form" onSubmit={handleSubmit} noValidate>
          <div className="field">
            <label htmlFor="register_email">Email</label>
            <input
              id="register_email"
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
            <label htmlFor="register_display_name">Display name (optional)</label>
            <input
              id="register_display_name"
              name="display_name"
              type="text"
              autoComplete="name"
              maxLength={255}
              value={displayName}
              onChange={(event) => setDisplayName(event.target.value)}
              disabled={submitting}
            />
          </div>

          <div className="field">
            <label htmlFor="register_password">Password</label>
            <input
              id="register_password"
              name="password"
              type="password"
              autoComplete="new-password"
              required
              minLength={8}
              value={password}
              onChange={(event) => setPassword(event.target.value)}
              disabled={submitting}
            />
            <p className="field__help">At least 8 characters.</p>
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
              {submitting ? "Creating account…" : "Create account"}
            </button>
          </div>

          <p className="auth__links muted">
            Already have an account? <Link to="/login">Sign in</Link>
          </p>
        </form>
      )}
    </section>
  );
}
