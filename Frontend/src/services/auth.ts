const ACCESS_TOKEN_KEY = "spark_access_token";
const REFRESH_TOKEN_KEY = "spark_refresh_token";

let inMemoryAccessToken: string | null = null;
let inMemoryRefreshToken: string | null = null;

export interface TokenResponse {
  access_token: string;
  refresh_token?: string;
  token_type?: string;
}

export interface AuthUser {
  id: string;
  email: string;
  tier: string;
}

export function getAccessToken(): string | null {
  if (inMemoryAccessToken) return inMemoryAccessToken;
  try {
    return window.localStorage.getItem(ACCESS_TOKEN_KEY);
  } catch {
    return null;
  }
}

export function getRefreshToken(): string | null {
  if (inMemoryRefreshToken) return inMemoryRefreshToken;
  try {
    return window.localStorage.getItem(REFRESH_TOKEN_KEY);
  } catch {
    return null;
  }
}

export function setTokens(accessToken: string | null, refreshToken?: string | null): void {
  inMemoryAccessToken = accessToken;
  if (refreshToken !== undefined) {
    inMemoryRefreshToken = refreshToken;
  }
  try {
    if (accessToken) {
      window.localStorage.setItem(ACCESS_TOKEN_KEY, accessToken);
    } else {
      window.localStorage.removeItem(ACCESS_TOKEN_KEY);
    }
    if (refreshToken !== undefined) {
      if (refreshToken) {
        window.localStorage.setItem(REFRESH_TOKEN_KEY, refreshToken);
      } else {
        window.localStorage.removeItem(REFRESH_TOKEN_KEY);
      }
    }
  } catch {
    // Ignore storage access restrictions
  }
}

export function setAccessToken(token: string | null): void {
  setTokens(token);
}

export function clearTokens(): void {
  setTokens(null, null);
}

export async function login(email: string, password: string): Promise<TokenResponse> {
  const response = await fetch("/api/auth/login", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    credentials: "include",
    body: JSON.stringify({ email, password }),
  });
  if (!response.ok) {
    const err = (await response.json().catch(() => null)) as { detail?: string } | null;
    throw new Error(err?.detail ?? `Login failed (${response.status})`);
  }
  const data = (await response.json()) as TokenResponse;
  setTokens(data.access_token, data.refresh_token ?? null);
  return data;
}

export async function register(
  email: string,
  password: string,
  tier = "standard"
): Promise<TokenResponse> {
  const response = await fetch("/api/auth/register", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    credentials: "include",
    body: JSON.stringify({ email, password, tier }),
  });
  if (!response.ok) {
    const err = (await response.json().catch(() => null)) as { detail?: string } | null;
    throw new Error(err?.detail ?? `Registration failed (${response.status})`);
  }
  const data = (await response.json()) as TokenResponse;
  setTokens(data.access_token, data.refresh_token ?? null);
  return data;
}

export async function fetchCurrentUser(): Promise<AuthUser | null> {
  const token = getAccessToken();
  if (!token) return null;
  const response = await fetch("/api/auth/me", {
    headers: { Authorization: `Bearer ${token}` },
    credentials: "include",
  });
  if (!response.ok) return null;
  return (await response.json()) as AuthUser;
}

export async function refreshAccessToken(): Promise<boolean> {
  try {
    const refreshToken = getRefreshToken();
    const response = await fetch("/api/auth/refresh", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      credentials: "include",
      body: JSON.stringify(refreshToken ? { refresh_token: refreshToken } : {}),
    });
    if (!response.ok) return false;
    const data = (await response.json().catch(() => null)) as
      | { access_token?: string; refresh_token?: string; token?: string }
      | null;
    const nextToken = data?.access_token ?? data?.token ?? null;
    if (nextToken) {
      setTokens(nextToken, data?.refresh_token);
      return true;
    }
    return false;
  } catch {
    return false;
  }
}
