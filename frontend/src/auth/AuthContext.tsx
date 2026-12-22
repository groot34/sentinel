/**
 * Central authentication state for the Sentinel 2.0 web UI (Mission 28.1.3.3).
 *
 * The provider validates the HttpOnly `sentinel_session` cookie once on
 * startup via `GET /auth/me` and keeps only the *safe* user profile in
 * memory. No session token, password or credential is ever written to
 * localStorage/sessionStorage — the browser owns the cookie.
 *
 * States: `loading` (initial check in flight), `authenticated`,
 * `unauthenticated` and `error` (session check failed for a non-auth reason,
 * e.g. the backend is unreachable). Route guards read `status`; pages call
 * `login` / `register` / `logout`.
 */

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";

import {
  ApiError,
  getSession,
  login as apiLogin,
  logout as apiLogout,
  register as apiRegister,
  UNAUTHORIZED_EVENT,
} from "../api/client";
import type { AuthUser } from "../api/types";

export type AuthStatus =
  | "loading"
  | "authenticated"
  | "unauthenticated"
  | "error";

export interface AuthContextValue {
  status: AuthStatus;
  /** Safe profile of the signed-in user (null when unauthenticated). */
  user: AuthUser | null;
  /** ISO-8601 session expiry reported by /auth/me, when known. */
  sessionExpiresAt: string | null;
  /** Last session-check error message (status === "error"). */
  error: string | null;
  /** Re-run the /auth/me check (deduplicated while one is in flight). */
  refresh: () => Promise<AuthStatus>;
  /** POST /auth/login; resolves with nothing — state is updated on success. */
  login: (email: string, password: string) => Promise<void>;
  /** POST /auth/register; throws ApiError (e.g. registration_disabled). */
  register: (
    email: string,
    password: string,
    displayName?: string,
  ) => Promise<void>;
  /**
   * POST /auth/logout. On success the local session is cleared. If the
   * request fails, the real session state is re-checked: while the session
   * is still valid server-side the error is rethrown so the UI never claims
   * a logout that did not happen.
   */
  logout: () => Promise<void>;
}

const AuthContext = createContext<AuthContextValue | null>(null);

function isUnauthorized(error: unknown): boolean {
  return error instanceof ApiError && error.status === 401;
}

export function AuthProvider({ children }: { children: ReactNode }) {
  const [status, setStatus] = useState<AuthStatus>("loading");
  const [user, setUser] = useState<AuthUser | null>(null);
  const [sessionExpiresAt, setSessionExpiresAt] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  // Deduplicate concurrent /auth/me checks (mount + StrictMode + retry).
  const inflight = useRef<Promise<AuthStatus> | null>(null);

  const refresh = useCallback((): Promise<AuthStatus> => {
    if (!inflight.current) {
      inflight.current = (async (): Promise<AuthStatus> => {
        try {
          const me = await getSession();
          setUser(me.user);
          setSessionExpiresAt(me.session.expires_at);
          setError(null);
          setStatus("authenticated");
          return "authenticated";
        } catch (err) {
          if (isUnauthorized(err)) {
            setUser(null);
            setSessionExpiresAt(null);
            setError(null);
            setStatus("unauthenticated");
            return "unauthenticated";
          }
          setError(
            err instanceof ApiError
              ? err.message
              : "Could not verify the session. Check your connection.",
          );
          setStatus("error");
          return "error";
        } finally {
          inflight.current = null;
        }
      })();
    }
    return inflight.current;
  }, []);

  // One session check per provider lifetime — the ref survives StrictMode's
  // double effect invocation, so /auth/me is not requested twice.
  const checked = useRef(false);
  useEffect(() => {
    if (checked.current) return;
    checked.current = true;
    void refresh();
  }, [refresh]);

  // Any 401 from the API (expired/revoked session mid-use) drops the local
  // session so route guards redirect to login on the next render.
  useEffect(() => {
    const onUnauthorized = () => {
      setStatus((current) => {
        if (current === "authenticated") {
          setUser(null);
          setSessionExpiresAt(null);
          return "unauthenticated";
        }
        return current;
      });
    };
    window.addEventListener(UNAUTHORIZED_EVENT, onUnauthorized);
    return () => window.removeEventListener(UNAUTHORIZED_EVENT, onUnauthorized);
  }, []);

  const login = useCallback(async (email: string, password: string) => {
    const user = await apiLogin(email, password);
    setUser(user);
    setSessionExpiresAt(null);
    setError(null);
    setStatus("authenticated");
  }, []);

  const register = useCallback(
    async (email: string, password: string, displayName?: string) => {
      const user = await apiRegister(email, password, displayName);
      setUser(user);
      setSessionExpiresAt(null);
      setError(null);
      setStatus("authenticated");
    },
    [],
  );

  const logout = useCallback(async () => {
    try {
      await apiLogout();
    } catch (err) {
      // The request failed — the cookie may still be valid. Re-check the real
      // session state; only surface the error while still authenticated.
      const outcome = await refresh();
      if (outcome === "authenticated") {
        throw err;
      }
    }
    setUser(null);
    setSessionExpiresAt(null);
    setError(null);
    setStatus("unauthenticated");
  }, [refresh]);

  const value = useMemo<AuthContextValue>(
    () => ({
      status,
      user,
      sessionExpiresAt,
      error,
      refresh,
      login,
      register,
      logout,
    }),
    [status, user, sessionExpiresAt, error, refresh, login, register, logout],
  );

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

/** Access the authentication context; throws outside <AuthProvider>. */
export function useAuth(): AuthContextValue {
  const ctx = useContext(AuthContext);
  if (!ctx) {
    throw new Error("useAuth must be used inside <AuthProvider>");
  }
  return ctx;
}
