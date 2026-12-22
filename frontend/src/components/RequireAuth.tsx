/**
 * Route guard for authenticated pages (Mission 28.1.3.3).
 *
 * While the session check is in flight a loading state is shown — protected
 * pages never render before authentication resolves. Unauthenticated users
 * are redirected to /login with the attempted location preserved in router
 * state so LoginPage can send them back afterwards.
 */

import type { ReactNode } from "react";
import { Navigate, useLocation } from "react-router-dom";

import { useAuth } from "../auth/AuthContext";
import { ErrorState, LoadingState } from "./States";

export function RequireAuth({ children }: { children: ReactNode }) {
  const { status, error, refresh } = useAuth();
  const location = useLocation();

  if (status === "loading") {
    return <LoadingState message="Checking your session…" />;
  }
  if (status === "error") {
    return (
      <ErrorState
        title="Session check failed"
        message={
          error ??
          "The session could not be verified. Check that the backend is running."
        }
        onRetry={() => void refresh()}
      />
    );
  }
  if (status === "unauthenticated") {
    return (
      <Navigate
        to="/login"
        state={{ from: location }}
        replace
      />
    );
  }
  return <>{children}</>;
}
