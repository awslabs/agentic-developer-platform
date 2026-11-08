/**
 * Authentication Service for Cognito OAuth 2.0 PKCE Flow
 *
 * This module implements OAuth 2.0 Authorization Code flow with PKCE
 * (Proof Key for Code Exchange) for secure authentication with AWS Cognito.
 */

import { deploymentSetting } from '@/config/runtime';

import { apiClient } from './api';
import { AdminRole, Permission } from '@/types';
import type {
  CognitoTokenResponse,
  PKCEChallenge,
  CognitoIdTokenPayload,
  User,
} from '@/types';
import {
  getCognitoConfig,
  getCognitoAuthorizeUrl,
  getCognitoTokenUrl,
  getCognitoLogoutUrl,
} from '@/config/cognito';

// Storage keys for auth tokens and PKCE
const ACCESS_TOKEN_KEY = 'cognito_access_token';
const ID_TOKEN_KEY = 'cognito_id_token';
const REFRESH_TOKEN_KEY = 'cognito_refresh_token';
const TOKEN_EXPIRY_KEY = 'cognito_token_expiry';
const PKCE_VERIFIER_KEY = 'pkce_code_verifier';
// Issue #4133: nonce binding the GitHub broker login attempt to this browser
// session, mirroring what PKCE_VERIFIER_KEY does for the password path.
const BROKER_STATE_KEY = 'github_broker_state';

// Administrative role hints. Workflow permissions come from live workspace
// membership in AuthContext, never from a role claim in the ID token.
const ROLE_PERMISSIONS: Record<AdminRole, Permission[]> = {
  [AdminRole.PLATFORM_ADMIN]: [
    Permission.ORG_CREATE,
    Permission.ORG_READ,
    Permission.ORG_UPDATE,
    Permission.ORG_DELETE,
    Permission.BUDGET_READ,
    Permission.BUDGET_UPDATE,
    Permission.RATELIMIT_READ,
    Permission.RATELIMIT_UPDATE,
    Permission.POOL_READ,
    Permission.POOL_MANAGE,
    Permission.USAGE_READ,
    Permission.ACTIVITY_READ_ALL,
    Permission.LOGS_READ,
    Permission.LOGS_EXPORT,
    Permission.USER_READ,
    Permission.USER_MANAGE,
    Permission.METRICS_READ,
    Permission.TOOLS_MANAGE,
  ],
  [AdminRole.ORG_ADMIN]: [
    Permission.ORG_READ,
    Permission.ORG_UPDATE,
    Permission.BUDGET_READ,
    Permission.BUDGET_UPDATE,
    Permission.RATELIMIT_READ,
    Permission.RATELIMIT_UPDATE,
    Permission.USAGE_READ,
    Permission.ACTIVITY_READ_ALL,
    Permission.LOGS_READ,
    Permission.LOGS_EXPORT,
    Permission.USER_READ,
    Permission.USER_MANAGE,
    Permission.TOOLS_MANAGE,
  ],
  [AdminRole.DEPT_ADMIN]: [
    Permission.BUDGET_READ,
    Permission.RATELIMIT_READ,
    Permission.USAGE_READ,
    Permission.LOGS_READ,
    Permission.USER_READ,
  ],
  // Issue #4019: mirrors the backend's ROLE_PERMISSIONS[AdminRole.MEMBER]
  // (src/admin/config.py) exactly. A member has no admin authority — granting
  // anything more here would show admin nav to users the API will 403.
  [AdminRole.MEMBER]: [Permission.USAGE_READ],
};

// ============================================================================
// PKCE Utilities
// ============================================================================

/**
 * Generate a cryptographically random string for PKCE code verifier
 */
function generateRandomString(length: number): string {
  const charset = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~';
  const randomValues = new Uint8Array(length);
  crypto.getRandomValues(randomValues);
  return Array.from(randomValues)
    .map((v) => charset[v % charset.length])
    .join('');
}

/**
 * Generate SHA-256 hash of the code verifier for PKCE challenge
 */
async function sha256(plain: string): Promise<ArrayBuffer> {
  const encoder = new TextEncoder();
  const data = encoder.encode(plain);
  return crypto.subtle.digest('SHA-256', data);
}

/**
 * Base64 URL encode (without padding) for PKCE challenge
 */
function base64UrlEncode(buffer: ArrayBuffer): string {
  const bytes = new Uint8Array(buffer);
  let binary = '';
  bytes.forEach((b) => {
    binary += String.fromCharCode(b);
  });
  return btoa(binary)
    .replace(/\+/g, '-')
    .replace(/\//g, '_')
    .replace(/=+$/, '');
}

/**
 * Generate PKCE code verifier and challenge pair
 */
export async function generatePKCEChallenge(): Promise<PKCEChallenge> {
  // Generate a random 43-128 character string for the verifier
  const verifier = generateRandomString(64);
  // Create SHA-256 hash and base64url encode for the challenge
  const hashed = await sha256(verifier);
  const challenge = base64UrlEncode(hashed);

  return { verifier, challenge };
}

/**
 * Store PKCE verifier in sessionStorage for the callback
 */
export function storePKCEVerifier(verifier: string): void {
  sessionStorage.setItem(PKCE_VERIFIER_KEY, verifier);
}

/**
 * Retrieve and clear PKCE verifier from sessionStorage
 */
export function getPKCEVerifier(): string | null {
  const verifier = sessionStorage.getItem(PKCE_VERIFIER_KEY);
  sessionStorage.removeItem(PKCE_VERIFIER_KEY);
  return verifier;
}

// ============================================================================
// OAuth Login/Logout URLs
// ============================================================================

/**
 * Build the Cognito hosted UI login URL with PKCE challenge
 */
export async function buildLoginUrl(): Promise<string> {
  const config = getCognitoConfig();
  const pkce = await generatePKCEChallenge();

  // Store verifier for the callback
  storePKCEVerifier(pkce.verifier);

  // An older deployment's Cognito client may not allow the session-check
  // scope yet. Request it only after this same client advertises native approval.
  let scopes = 'openid email profile';
  try {
    const response = await fetch(`${deploymentSetting('VITE_API_URL') || '/api'}/.well-known/cognito-config`, {
      credentials: 'omit', cache: 'no-store', redirect: 'error', signal: AbortSignal.timeout(3000),
    });
    if (response.ok) {
      const discovery = await response.json();
      if (discovery.client_id === config.clientId && discovery.user_pool_id === config.userPoolId
          && discovery.native_credential_approval_enabled === true) {
        scopes += ' aws.cognito.signin.user.admin';
      }
    }
  } catch { /* Older or temporarily unavailable discovery preserves ordinary login. */ }

  // Build the authorization URL with PKCE
  const params = new URLSearchParams({
    response_type: 'code',
    client_id: config.clientId,
    redirect_uri: config.redirectUri,
    scope: scopes,
    code_challenge: pkce.challenge,
    code_challenge_method: 'S256',
  });

  return `${getCognitoAuthorizeUrl()}?${params.toString()}`;
}

/**
 * Build the GitHub sign-in URL via the Lambda auth broker (Issue #520).
 *
 * Instead of routing through Cognito hosted UI (which requires OIDC discovery
 * that GitHub doesn't support), this redirects to our broker Lambda's /start
 * endpoint. The broker handles the GitHub OAuth flow and returns Cognito tokens.
 *
 * The broker URL is configured via VITE_GITHUB_AUTH_BROKER_URL env var.
 *
 * Issue #4133: also generates a nonce, stores it in sessionStorage, and passes it
 * to the broker as `app_state`. The broker signs it into its state token and
 * echoes it back on the callback, so AuthCallback can reject a callback this
 * browser never initiated (login CSRF / session fixation).
 */
export async function buildGitHubLoginUrl(): Promise<string> {
  const brokerUrl = deploymentSetting('VITE_GITHUB_AUTH_BROKER_URL');
  if (!brokerUrl) {
    throw new Error('GitHub sign-in is not configured (VITE_GITHUB_AUTH_BROKER_URL not set)');
  }
  const appState = generateBrokerState();
  storeBrokerState(appState);
  // The broker's /start endpoint handles state generation and redirects to GitHub
  const params = new URLSearchParams({ app_state: appState });
  return `${brokerUrl.replace(/\/$/, '')}/start?${params.toString()}`;
}

/**
 * Generate the broker login nonce (Issue #4133).
 *
 * Uses a charset WITHOUT "." — the broker's signed state token is dot-delimited,
 * so a dot in the nonce would make its fields ambiguous (the broker rejects such
 * values outright, which would break login rather than weaken it).
 */
function generateBrokerState(): string {
  const charset = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_~';
  const randomValues = new Uint8Array(32);
  crypto.getRandomValues(randomValues);
  return Array.from(randomValues)
    .map((v) => charset[v % charset.length])
    .join('');
}

const POST_LOGIN_REDIRECT_KEY = 'post_login_redirect';

/**
 * Remember where an unauthenticated user was headed, across the external
 * OAuth round-trip (GitHub broker or Cognito hosted UI both leave the SPA
 * entirely, so router state does not survive). Deep links like the CLI
 * approval page (/cli-auth?code=...) land here via ProtectedRoute → Login.
 */
export function storePostLoginRedirect(path: string): void {
  sessionStorage.setItem(POST_LOGIN_REDIRECT_KEY, path);
}

/**
 * Retrieve and clear the stored destination. Single-use, and validated to be
 * an internal path ("/x..." but not "//host") so a crafted value can never
 * turn the login flow into an open redirect.
 */
export function consumePostLoginRedirect(): string | null {
  const path = sessionStorage.getItem(POST_LOGIN_REDIRECT_KEY);
  sessionStorage.removeItem(POST_LOGIN_REDIRECT_KEY);
  if (!path || !path.startsWith('/') || path.startsWith('//')) {
    return null;
  }
  return path;
}

/**
 * Store the broker login nonce for the callback (Issue #4133)
 */
export function storeBrokerState(state: string): void {
  sessionStorage.setItem(BROKER_STATE_KEY, state);
}

/**
 * Retrieve and clear the broker login nonce (Issue #4133).
 *
 * Single-use, like getPKCEVerifier: clearing on read means a replayed callback
 * URL finds nothing to match against.
 */
export function getBrokerState(): string | null {
  const state = sessionStorage.getItem(BROKER_STATE_KEY);
  sessionStorage.removeItem(BROKER_STATE_KEY);
  return state;
}

/**
 * Exchange a broker handoff code for Cognito tokens (Issue #4133).
 *
 * The broker no longer puts tokens in the redirect URL; it hands over a
 * single-use code which we POST back (alongside the nonce that code was bound
 * to) to receive the tokens in a response body instead.
 */
export async function exchangeBrokerCode(
  code: string,
  appState: string
): Promise<CognitoTokenResponse> {
  const brokerUrl = deploymentSetting('VITE_GITHUB_AUTH_BROKER_URL');
  if (!brokerUrl) {
    throw new Error('GitHub sign-in is not configured (VITE_GITHUB_AUTH_BROKER_URL not set)');
  }

  // nosemgrep: tmp.gitlab.nodejs_scan.javascript-ssrf-rule-node_ssrf — browser-side fetch of our own configured broker endpoint; SSRF is not a client-side vulnerability
  const response = await fetch(`${brokerUrl.replace(/\/$/, '')}/exchange`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ code, app_state: appState }),
    redirect: 'error',
  });

  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    throw new Error(error.error || 'Failed to complete GitHub sign-in');
  }

  return response.json();
}

/**
 * Fetch public login-page options from the gateway (Issue #2746).
 *
 * Reads whether "Sign in with GitHub" is actually wired on this deployment from
 * the unauthenticated GET /auth/login-options endpoint. FAIL-OPEN: on any error
 * (network, non-2xx, timeout) return { github_login_enabled: true } so the
 * GitHub button keeps today's behavior and federated users are never locked out
 * by a transient backend hiccup.
 */
export async function fetchLoginOptions(): Promise<{ github_login_enabled: boolean }> {
  try {
    const response = await apiClient.get<{ github_login_enabled: boolean }>(
      '/auth/login-options'
    );
    return { github_login_enabled: response.github_login_enabled !== false };
  } catch {
    return { github_login_enabled: true };
  }
}

/**
 * Build the Cognito logout URL
 */
export function buildLogoutUrl(): string {
  const config = getCognitoConfig();

  const params = new URLSearchParams({
    client_id: config.clientId,
    logout_uri: window.location.origin,
  });

  return `${getCognitoLogoutUrl()}?${params.toString()}`;
}

// ============================================================================
// Token Exchange and Refresh
// ============================================================================

/**
 * Exchange authorization code for tokens using PKCE verifier
 */
export async function exchangeCodeForTokens(
  code: string,
  verifier: string
): Promise<CognitoTokenResponse> {
  const config = getCognitoConfig();

  const params = new URLSearchParams({
    grant_type: 'authorization_code',
    client_id: config.clientId,
    code,
    redirect_uri: config.redirectUri,
    code_verifier: verifier,
  });

  // nosemgrep: tmp.gitlab.nodejs_scan.javascript-ssrf-rule-node_ssrf — browser-side fetch of own Cognito token endpoint; SSRF is not a client-side vulnerability
  const response = await fetch(getCognitoTokenUrl(), {
    method: 'POST',
    headers: {
      'Content-Type': 'application/x-www-form-urlencoded',
    },
    body: params.toString(),
    redirect: 'error',
  });

  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    throw new Error(error.error_description || 'Token exchange failed');
  }

  return response.json();
}

/**
 * Refresh access token using refresh token
 */
export async function refreshAccessToken(refreshToken: string): Promise<CognitoTokenResponse> {
  const config = getCognitoConfig();

  const params = new URLSearchParams({
    grant_type: 'refresh_token',
    client_id: config.clientId,
    refresh_token: refreshToken,
  });

  const response = await fetch(getCognitoTokenUrl(), {
    method: 'POST',
    headers: {
      'Content-Type': 'application/x-www-form-urlencoded',
    },
    body: params.toString(),
    redirect: 'error',
  });

  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    throw new Error(error.error_description || 'Token refresh failed');
  }

  return response.json();
}

// ============================================================================
// Token Storage
// ============================================================================

/**
 * Store tokens in sessionStorage
 */
export function storeTokens(tokens: CognitoTokenResponse): void {
  sessionStorage.setItem(ACCESS_TOKEN_KEY, tokens.access_token);
  sessionStorage.setItem(ID_TOKEN_KEY, tokens.id_token);
  if (tokens.refresh_token) {
    sessionStorage.setItem(REFRESH_TOKEN_KEY, tokens.refresh_token);
  }

  // Calculate and store expiry time
  const expiryTime = Date.now() + tokens.expires_in * 1000;
  sessionStorage.setItem(TOKEN_EXPIRY_KEY, expiryTime.toString());
}

/**
 * Get stored access token
 */
export function getAccessToken(): string | null {
  return sessionStorage.getItem(ACCESS_TOKEN_KEY);
}

/**
 * Get stored ID token
 */
export function getIdToken(): string | null {
  return sessionStorage.getItem(ID_TOKEN_KEY);
}

/**
 * Get stored refresh token
 */
export function getRefreshToken(): string | null {
  return sessionStorage.getItem(REFRESH_TOKEN_KEY);
}

/**
 * Get token expiry timestamp
 */
export function getTokenExpiry(): number | null {
  const expiry = sessionStorage.getItem(TOKEN_EXPIRY_KEY);
  return expiry ? parseInt(expiry, 10) : null;
}

/**
 * Clear all stored tokens
 */
export function clearTokens(): void {
  sessionStorage.removeItem(ACCESS_TOKEN_KEY);
  sessionStorage.removeItem(ID_TOKEN_KEY);
  sessionStorage.removeItem(REFRESH_TOKEN_KEY);
  sessionStorage.removeItem(TOKEN_EXPIRY_KEY);
  sessionStorage.removeItem(PKCE_VERIFIER_KEY);
  // Also clear legacy auth tokens if present
  sessionStorage.removeItem('auth_token');
  sessionStorage.removeItem('auth_expires');
}

// ============================================================================
// Token Parsing and Validation
// ============================================================================

/**
 * Parse JWT token payload without verification (client-side only)
 * For actual verification, the backend validates against JWKS
 */
export function parseTokenPayload<T>(token: string): T | null {
  try {
    const parts = token.split('.');
    if (parts.length !== 3) return null;

    const payload = JSON.parse(atob(parts[1]));
    return payload as T;
  } catch {
    return null;
  }
}

/**
 * Check if access token is expired or about to expire
 */
export function isTokenExpired(bufferMinutes: number = 5): boolean {
  const expiry = getTokenExpiry();
  if (!expiry) return true;

  const bufferMs = bufferMinutes * 60 * 1000;
  return Date.now() >= expiry - bufferMs;
}

/**
 * Parse ID token to extract user information.
 * Handles both native Cognito users and GitHub-federated users.
 */
export function parseIdTokenForUser(idToken: string): User | null {
  const payload = parseTokenPayload<CognitoIdTokenPayload>(idToken);
  if (!payload) return null;

  // Platform groups match backend authority, including after a workspace switch.
  // Otherwise determine role from custom attribute. Leave undefined when the JWT
  // carries no claim — the UI hides the role badge in that case rather
  // than showing a misleading default like "org admin" for users who
  // haven't been approved/assigned yet.
  let role: AdminRole | undefined;
  const customRole = payload['custom:role'];
  const groups = payload['cognito:groups'] ?? [];
  if (customRole === 'platform_admin' || customRole === 'admin' || groups.includes('admins') || groups.includes('platform-admins')) {
    role = AdminRole.PLATFORM_ADMIN;
  } else if (customRole === 'org_admin') {
    role = AdminRole.ORG_ADMIN;
  } else if (customRole === 'dept_admin') {
    role = AdminRole.DEPT_ADMIN;
  } else if (customRole === 'member' || customRole === 'user' || customRole === 'viewer') {
    // Issue #4389: without this branch `role` stayed undefined for a member and
    // ROLE_PERMISSIONS[AdminRole.MEMBER] above was unreachable, so every member
    // resolved `permissions: []` and any USAGE_READ-gated view rendered blank.
    // The three strings are the synonym set the backend treats as MEMBER
    // (_MEMBERSHIP_ROLE_TO_ADMIN_ROLE in src/admin/config.py) — keep in sync.
    role = AdminRole.MEMBER;
  }

  // Extract GitHub identity info if present
  let avatarUrl: string | undefined;
  let githubLogin: string | undefined;

  if (payload.identities) {
    try {
      const identities = JSON.parse(payload.identities);
      const githubIdentity = identities.find(
        (id: { providerName: string }) => id.providerName === 'GitHub'
      );
      if (githubIdentity) {
        githubLogin = githubIdentity.userId;
      }
    } catch {
      // Ignore parse errors for identities
    }
  }

  // Use picture claim (Cognito maps GitHub avatar_url to picture)
  if (payload.picture) {
    avatarUrl = payload.picture;
  } else if (githubLogin) {
    // Fallback: construct avatar URL from GitHub login
    avatarUrl = `https://avatars.githubusercontent.com/${githubLogin}`;
  }

  // Use GitHub login as display name fallback
  const displayName = payload.name || githubLogin;

  return {
    id: payload.sub,
    email: payload.email,
    name: displayName,
    role,
    orgId: payload['custom:org_id'],
    teamId: payload['custom:team_id'],
    deptId: payload['custom:department_id'],
    // Issue #4389: `?? []` keeps this total. A role present in the AdminRole enum
    // but absent from ROLE_PERMISSIONS would otherwise yield `undefined`, and
    // AuthContext.hasPermission does `user.permissions.includes(...)` unguarded.
    permissions: role ? (ROLE_PERMISSIONS[role] ?? []) : [],
    createdAt: new Date(payload.auth_time * 1000).toISOString(),
    avatarUrl,
    githubLogin,
  };
}

// ============================================================================
// User Session Management
// ============================================================================

/**
 * Get the current authenticated user from stored tokens
 */
export function getCurrentUserFromToken(): User | null {
  const idToken = getIdToken();
  if (!idToken) return null;

  return parseIdTokenForUser(idToken);
}

/**
 * Get the current user from the backend /auth/me endpoint
 */
export async function getCurrentUser(): Promise<User | null> {
  try {
    // Issue #4389: `role` and `permissions` are optional because /auth/me does not
    // currently return them. Declaring them required was the type lie that hid the
    // undefined-permissions bug handled below.
    const response = await apiClient.get<{
      user_id: string;
      role?: AdminRole;
      org_id?: string;
      dept_id?: string;
      permissions?: Permission[];
      created_at: string;
      email?: string;
      name?: string;
    }>('/auth/me');

    return {
      id: response.user_id,
      role: response.role,
      orgId: response.org_id,
      deptId: response.dept_id,
      // Issue #4389: GET /auth/me (src/auth/routes.py) returns neither `role` nor
      // `permissions`, so the old `response.permissions || ROLE_PERMISSIONS[response.role]`
      // evaluated to ROLE_PERMISSIONS[undefined] === undefined — which would make
      // AuthContext.hasPermission throw on `.includes()`. Latent today only because
      // this function has no production caller. Always resolve to an array.
      permissions:
        response.permissions ?? (response.role ? (ROLE_PERMISSIONS[response.role] ?? []) : []),
      createdAt: response.created_at,
      email: response.email,
      name: response.name,
    };
  } catch {
    return null;
  }
}

/**
 * Perform logout - clear local tokens and redirect to Cognito logout
 */
export async function logout(): Promise<void> {
  try {
    // Optionally notify backend of logout
    await apiClient.post('/auth/logout').catch(() => {
      // Ignore logout errors
    });
  } finally {
    // Clear all local tokens
    clearTokens();
  }
}

/**
 * Perform full logout with redirect to Cognito logout page
 */
export function logoutWithRedirect(): void {
  // Clear local tokens first
  clearTokens();
  // Redirect to Cognito logout
  window.location.href = buildLogoutUrl();
}

// ============================================================================
// Legacy API Support (for gradual migration)
// ============================================================================

export interface LoginResponse {
  user: User;
  token: string;
  expiresAt: string;
}

/**
 * Handle the OAuth callback - exchange code for tokens and return user info
 */
export async function handleOAuthCallback(code: string): Promise<LoginResponse> {
  const verifier = getPKCEVerifier();
  if (!verifier) {
    throw new Error('PKCE verifier not found - please restart login');
  }

  // Exchange authorization code for tokens
  const tokens = await exchangeCodeForTokens(code, verifier);

  // Store tokens
  storeTokens(tokens);

  // Parse user from ID token
  const user = parseIdTokenForUser(tokens.id_token);
  if (!user) {
    throw new Error('Failed to parse user from ID token');
  }

  return {
    user,
    token: tokens.access_token,
    expiresAt: new Date(Date.now() + tokens.expires_in * 1000).toISOString(),
  };
}

/**
 * Refresh the current session using stored refresh token
 */
let pendingRefresh: Promise<{ token: string; expiresAt: string }> | null = null;

export async function refreshToken(options: { fresh?: boolean } = {}): Promise<{ token: string; expiresAt: string }> {
  // A workspace switch needs a refresh started AFTER the server saved claims.
  // Serialize against the background timer so an older response cannot later
  // overwrite the new session tokens.
  if (options.fresh && pendingRefresh) await pendingRefresh.catch(() => undefined);
  if (pendingRefresh) return pendingRefresh;
  pendingRefresh = performTokenRefresh();
  try {
    return await pendingRefresh;
  } finally {
    pendingRefresh = null;
  }
}

async function performTokenRefresh(): Promise<{ token: string; expiresAt: string }> {
  const storedRefreshToken = getRefreshToken();
  if (!storedRefreshToken) {
    throw new Error('No refresh token available');
  }

  const tokens = await refreshAccessToken(storedRefreshToken);
  storeTokens(tokens);

  return {
    token: tokens.access_token,
    expiresAt: new Date(Date.now() + tokens.expires_in * 1000).toISOString(),
  };
}
