import { reportIncident } from "@/lib/incidents";
import { getSession, signOut } from "next-auth/react";

export const API_BASE_URL =
  process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000/api/v1";

/** 30 s: long enough for Stripe/OpenAI proxies under load, short enough that
 * a frozen request surfaces as an error instead of an endless spinner. */
const DEFAULT_TIMEOUT_MS = 30_000;

/** Envoi d'un document lu sur le moment par le serveur : un PDF long (100 pages)
 * prend environ une minute à lire. 5 min laissent de la marge sans spinner infini. */
export const DOCUMENT_READ_TIMEOUT_MS = 300_000;

type FetchOptions = RequestInit & {
  token?: string;
  /** Délai avant les en-têtes de réponse ; défaut DEFAULT_TIMEOUT_MS. */
  timeoutMs?: number;
};

/** Wraps fetch with an AbortController so requests never hang indefinitely. */
async function fetchWithTimeout(
  input: RequestInfo | URL,
  init: RequestInit = {},
  timeoutMs: number = DEFAULT_TIMEOUT_MS,
): Promise<Response> {
  const controller = new AbortController();
  const started = performance.now();
  const headers = new Headers(init.headers);
  const requestId = globalThis.crypto?.randomUUID?.();
  if (requestId) headers.set("X-Aoria-Request-ID", requestId);
  const id = setTimeout(() => controller.abort(), timeoutMs);
  try {
    return await fetch(input, { ...init, headers, signal: controller.signal });
  } catch (e) {
    if ((e as Error)?.name === "AbortError") {
      reportIncident("request_timeout", {
        request_id: requestId,
        request_path: new URL(String(input)).pathname,
        method: init.method || "GET",
        elapsed_ms: Math.round(performance.now() - started),
        timeout_ms: timeoutMs,
        token: headers.get("Authorization")?.replace(/^Bearer /i, ""),
      });
      throw new Error(
        "La requête a expiré. Votre connexion est peut-être instable, réessayez.",
      );
    }
    // TypeError("Failed to fetch") = échec réseau pur (offline, CORS, DNS, refus
    // de connexion). On masque la stacktrace browser native par un message clair.
    if (e instanceof TypeError) {
      throw new Error(
        "Connexion impossible. Vérifiez votre réseau et réessayez.",
      );
    }
    throw e;
  } finally {
    clearTimeout(id);
  }
}

class TransientAuthError extends Error {
  constructor() {
    super("Connexion momentanément impossible. Réessayez dans un instant.");
  }
}

// Concurrent expired requests share a refresh, then each retries once.
let refreshSession: ReturnType<typeof getSession> | null = null;

async function handleUnauthorized(
  path: string,
  options: FetchOptions,
  buildHeaders: (token?: string) => HeadersInit,
  originalResponse: Response,
): Promise<Response> {
  let failureResponse = originalResponse;
  try {
    if (!refreshSession) {
      refreshSession = getSession().finally(() => { refreshSession = null; });
    }
    const newSession = await refreshSession;
    if (newSession?.error === "RefreshUnavailable") {
      // Panne passagère du renouvellement : la session n'est pas perdue.
      throw new TransientAuthError();
    }
    if (newSession?.access_token && !newSession.error) {
      const { headers: _, token: _t, timeoutMs, ...rest } = options;
      // No deferral header on the final attempt: all failures are reported.
      const retryResponse = await fetchWithTimeout(`${API_BASE_URL}${path}`, {
        ...rest,
        headers: buildHeaders(newSession.access_token),
      }, timeoutMs);
      if (retryResponse.status !== 401) return retryResponse;
      failureResponse = retryResponse;
    }
  } catch (e) {
    if (e instanceof TransientAuthError) throw e;
    // The first 401 was deferred; a failed refresh must still be reported.
  }
  reportIncident("http_error", {
    status: 401,
    request_id: failureResponse.headers.get("X-Request-ID"),
  });
  void signOut({ callbackUrl: "/login" });
  throw new Error("Session expirée");
}

function initialAuthHeaders(headers: HeadersInit): Headers {
  const result = new Headers(headers);
  result.set("X-Aoria-Auth-Retry", "managed");
  return result;
}

/** Réponse de Caddy pendant une livraison (voir aoria_maintenance_api). */
function isMaintenance(data: unknown): data is { code: "maintenance"; detail: string } {
  const body = data as { code?: unknown; detail?: unknown } | null;
  return body?.code === "maintenance" && typeof body.detail === "string";
}

export async function apiFetch<T>(
  path: string,
  options: FetchOptions = {}
): Promise<T> {
  const { token, headers, timeoutMs, ...rest } = options;

  const buildHeaders = (t?: string): HeadersInit => ({
    "Content-Type": "application/json",
    ...(t ? { Authorization: `Bearer ${t}` } : {}),
    ...headers,
  });

  const response = await fetchWithTimeout(`${API_BASE_URL}${path}`, {
    headers: initialAuthHeaders(buildHeaders(token)),
    ...rest,
  }, timeoutMs);

  if (response.status === 401) {
    const retryResponse = await handleUnauthorized(path, options, buildHeaders, response);
    if (retryResponse) {
      if (!retryResponse.ok) {
        const errorData = await retryResponse.json().catch(() => null);
        const detail = errorData?.detail;
        if (isMaintenance(errorData)) throw new Error(detail);
        if (retryResponse.status >= 500) {
          // eslint-disable-next-line no-console
          console.error("[api] server error after retry", retryResponse.status, detail);
          throw new Error(
            "Une erreur est survenue de notre côté. Réessayez dans un instant ou contactez-nous si le problème persiste.",
          );
        }
        throw new Error(
          typeof detail === "string" ? detail : `Erreur ${retryResponse.status}`,
        );
      }
      if (retryResponse.status === 204) return undefined as T;
      return retryResponse.json() as Promise<T>;
    }
  }

  if (!response.ok) {
    const errorData = await response.json().catch(() => null);
    const detail = errorData?.detail;
    // Livraison en cours : Caddy répond à la place de l'API indisponible.
    if (isMaintenance(errorData)) throw new Error(detail);
    // Erreurs serveur (5xx) : le détail est souvent une stacktrace ou un
    // message Stripe/SQLAlchemy non destiné à l'utilisateur final.
    // On log côté console pour le debug et on affiche un message générique.
    if (response.status >= 500) {
      // eslint-disable-next-line no-console
      console.error("[api] server error", response.status, detail);
      throw new Error(
        "Une erreur est survenue de notre côté. Réessayez dans un instant ou contactez-nous si le problème persiste.",
      );
    }
    throw new Error(
      typeof detail === "string"
        ? detail
        : Array.isArray(detail)
          ? detail.map((d: { msg?: string }) => d.msg || d).join(". ")
          : `Erreur ${response.status}`,
    );
  }

  if (response.status === 204) {
    return undefined as T;
  }

  return response.json() as Promise<T>;
}

/**
 * Fetch brut avec gestion du 401. Pour les cas où apiFetch ne convient pas
 * (FormData upload, streaming SSE). Ne parse pas le JSON automatiquement.
 */
export async function authFetch(
  path: string,
  options: FetchOptions = {}
): Promise<Response> {
  const { token, headers, timeoutMs, ...rest } = options;

  const buildHeaders = (t?: string): HeadersInit => ({
    ...(t ? { Authorization: `Bearer ${t}` } : {}),
    ...headers,
  });

  // The timer ends when headers arrive; it never limits the SSE response body.
  const response = await fetchWithTimeout(`${API_BASE_URL}${path}`, {
    headers: initialAuthHeaders(buildHeaders(token)),
    ...rest,
  }, timeoutMs);

  if (response.status === 401) {
    const retryResponse = await handleUnauthorized(path, options, buildHeaders, response);
    if (retryResponse) return retryResponse;
  }

  return response;
}
