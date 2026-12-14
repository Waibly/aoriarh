import { reportIncident, incidentReason } from "@/lib/incidents";
import { apiFetch, authFetch, DOCUMENT_READ_TIMEOUT_MS } from "@/lib/api";
import type {
  Conversation,
  ConversationCaseFile,
  ConversationWithMessages,
  MessageSource,
} from "@/types/api";

export async function createConversation(
  organisationId: string,
  token: string,
  title?: string,
  dossierId?: string
): Promise<Conversation> {
  return apiFetch<Conversation>("/conversations/", {
    method: "POST",
    body: JSON.stringify({ organisation_id: organisationId, title, dossier_id: dossierId }),
    token,
  });
}

export async function listConversations(
  organisationId: string,
  token: string
): Promise<Conversation[]> {
  return apiFetch<Conversation[]>(
    `/conversations/?organisation_id=${organisationId}`,
    { token }
  );
}

export async function getConversation(
  conversationId: string,
  token: string
): Promise<ConversationWithMessages> {
  return apiFetch<ConversationWithMessages>(
    `/conversations/${conversationId}`,
    { token }
  );
}

export async function getConversationCaseFile(
  conversationId: string,
  token: string
): Promise<ConversationCaseFile> {
  return apiFetch<ConversationCaseFile>(
    `/conversations/${conversationId}/case-file`,
    { token }
  );
}

export type CaseEntryOperation = "confirm" | "correct" | "contest" | "archive";

export function getCaseFileEvents(conversationId: string, token: string, offset = 0) {
  return apiFetch<{ items: Record<string, unknown>[]; has_more: boolean }>(
    `/conversations/${conversationId}/case-file/events?offset=${offset}`, { token }
  );
}

export async function importCaseHistory(
  conversationId: string,
  token: string,
  messageIds: string[],
  version: number
): Promise<ConversationCaseFile> {
  return apiFetch<ConversationCaseFile>(
    `/conversations/${conversationId}/case-file/import-history`,
    {
      method: "POST",
      token,
      body: JSON.stringify({
        message_ids: messageIds,
        expected_case_version: version,
      }),
    }
  );
}

export async function updateConversationCaseEntry(
  conversationId: string,
  entryId: string,
  token: string,
  data: {
    operation: CaseEntryOperation;
    expected_case_version: number;
    value?: string;
    comment?: string;
  }
): Promise<ConversationCaseFile> {
  return apiFetch<ConversationCaseFile>(
    `/conversations/${conversationId}/case-file/entries/${entryId}/revisions`,
    {
      method: "POST",
      body: JSON.stringify(data),
      token,
    }
  );
}

export async function deleteConversation(
  conversationId: string,
  token: string
): Promise<void> {
  return apiFetch<void>(`/conversations/${conversationId}`, {
    method: "DELETE",
    token,
  });
}

export async function hideAllConversations(
  organisationId: string,
  token: string
): Promise<{ hidden: number }> {
  return apiFetch<{ hidden: number }>(
    `/conversations/?organisation_id=${organisationId}`,
    {
      method: "DELETE",
      token,
    }
  );
}

export interface SourceFullContent {
  document_id: string;
  name: string;
  source_type: string;
  content: string;
  size_bytes: number;
}

export async function getSourceFullContent(
  documentId: string,
  token: string,
  conversationId?: string
): Promise<SourceFullContent> {
  return apiFetch<SourceFullContent>(
    `/conversations/sources/${documentId}/full-content${conversationId ? `?conversation_id=${encodeURIComponent(conversationId)}` : ""}`,
    { token }
  );
}

export interface GeneratedFiche {
  ficheId: string | null;
  /** La génération s'est interrompue : la fiche peut être incomplète. */
  truncated: boolean;
}

/**
 * Génère (ou régénère) la fiche pratique PDF d'une réponse, l'enregistre dans
 * « Fiches pratiques » et déclenche son téléchargement. Lève une erreur dont le
 * message est affichable à l'utilisateur.
 */
export async function downloadFiche(
  messageId: string,
  token: string
): Promise<GeneratedFiche> {
  const response = await authFetch(
    `/conversations/messages/${messageId}/fiche`,
    {
      method: "POST",
      token,
      // Génération LLM + PDF : 15 à 35 s mesurées, davantage pour une longue
      // réponse. Le délai par défaut (30 s) coupait des fiches en cours.
      timeoutMs: 180_000,
    }
  );

  if (!response.ok) {
    let message = "La génération de la fiche a échoué. Veuillez réessayer.";
    try {
      const data = await response.json();
      if (typeof data?.detail === "string") message = data.detail;
    } catch {
      // pas de corps JSON — on garde le message générique
    }
    throw new Error(message);
  }

  const blob = await response.blob();
  const disposition = response.headers.get("Content-Disposition") || "";
  const match = disposition.match(/filename="?([^"]+)"?/);
  const filename = match?.[1] || "fiche-pratique.pdf";

  const url = window.URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  link.remove();
  // Différé : certains navigateurs lisent le blob après le clic.
  setTimeout(() => window.URL.revokeObjectURL(url), 10_000);

  return {
    ficheId: response.headers.get("X-Fiche-Id"),
    truncated: response.headers.get("X-Fiche-Truncated") === "1",
  };
}

export interface LinkedInPostResult {
  content: string;
  character_count: number;
  references: string[];
  warnings: string[];
}

/**
 * Génère un brouillon LinkedIn depuis une réponse assistant.
 * Le contenu reçu est renvoyé tel quel : aucun nettoyage, découpage ou
 * complément n'est appliqué côté navigateur.
 */
export async function generateLinkedInPost(
  messageId: string,
  token: string
): Promise<LinkedInPostResult> {
  const response = await authFetch(
    `/conversations/messages/${messageId}/linkedin-post`,
    {
      method: "POST",
      token,
    }
  );

  if (!response.ok) {
    let message =
      "La génération du post LinkedIn a échoué. Veuillez réessayer.";
    try {
      const data = await response.json();
      if (typeof data?.detail === "string") message = data.detail;
    } catch {
      // Corps non JSON : conserve le message technique générique.
    }
    throw new Error(message);
  }

  return response.json() as Promise<LinkedInPostResult>;
}

export type XPostFormat = "short" | "thread";

export interface XPostResult {
  content: string;
  character_count: number;
  posts: string[];
  format: XPostFormat;
  references: string[];
  warnings: string[];
  visual_raw_content: string | null;
  visual_html: string | null;
  visual_warnings: string[];
  visual_error: string | null;
}

/** Génère une publication X et conserve exactement la sortie reçue. */
export async function generateXPost(
  messageId: string,
  token: string,
  format: XPostFormat
): Promise<XPostResult> {
  const response = await authFetch(
    `/conversations/messages/${messageId}/x-post`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ format }),
      token,
    }
  );

  if (!response.ok) {
    let message = "La génération du post X a échoué. Veuillez réessayer.";
    try {
      const data = await response.json();
      if (typeof data?.detail === "string") message = data.detail;
    } catch {
      // Corps non JSON : conserve le message technique générique.
    }
    throw new Error(message);
  }

  return response.json() as Promise<XPostResult>;
}

export interface SocialMediaImageResult {
  filename: string;
  content_base64: string;
}

export interface SocialMediaGenerationResult {
  post: LinkedInPostResult | null;
  post_error: string | null;
  raw_content: string;
  html: string;
  images: SocialMediaImageResult[];
  references: string[];
  warnings: string[];
  render_error: string | null;
}

export interface SocialMediaRenderResult {
  images: SocialMediaImageResult[];
}

async function socialMediaErrorMessage(
  response: Response,
  fallback: string
): Promise<string> {
  try {
    const data = await response.json();
    if (typeof data?.detail === "string") return data.detail;
  } catch {
    // Corps non JSON : conserve le message technique générique.
  }
  return fallback;
}

/**
 * Génère un média HTML éditable, avec son post d'accompagnement si demandé.
 * Les PNG sont rendus uniquement lorsque l'utilisateur les télécharge.
 * Aucun contenu reçu n'est nettoyé ou réécrit côté navigateur.
 */
export async function generateSocialMedia(
  messageId: string,
  token: string,
  includePost = false
): Promise<SocialMediaGenerationResult> {
  const suffix = includePost ? "?include_post=true" : "";
  const response = await authFetch(
    `/conversations/messages/${messageId}/social-media${suffix}`,
    {
      method: "POST",
      token,
    }
  );

  if (!response.ok) {
    throw new Error(
      await socialMediaErrorMessage(
        response,
        "La génération du média a échoué. Veuillez réessayer."
      )
    );
  }

  return response.json() as Promise<SocialMediaGenerationResult>;
}

/** Rend en PNG le HTML exact transmis par l'éditeur, sans appel LLM. */
export async function renderSocialMediaHtml(
  messageId: string,
  html: string,
  token: string
): Promise<SocialMediaRenderResult> {
  const response = await authFetch(
    `/conversations/messages/${messageId}/social-media/render`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ html }),
      token,
    }
  );

  if (!response.ok) {
    throw new Error(
      await socialMediaErrorMessage(
        response,
        "Le rendu PNG a échoué. Le HTML reste disponible sans modification."
      )
    );
  }

  return response.json() as Promise<SocialMediaRenderResult>;
}

/** Exporte en PDF LinkedIn le HTML exact transmis par l'éditeur. */
export async function downloadSocialMediaPdf(
  messageId: string,
  html: string,
  token: string
): Promise<Blob> {
  const response = await authFetch(
    `/conversations/messages/${messageId}/social-media/pdf`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ html }),
      token,
    }
  );

  if (!response.ok) {
    throw new Error(
      await socialMediaErrorMessage(
        response,
        "L’export PDF a échoué. Le HTML reste disponible sans modification."
      )
    );
  }

  return response.blob();
}

export async function updateMessageFeedback(
  messageId: string,
  feedback: "up" | "down" | null,
  token: string,
  comment?: string | null
): Promise<void> {
  await apiFetch(`/conversations/messages/${messageId}/feedback`, {
    method: "PATCH",
    body: JSON.stringify({ feedback, comment: comment ?? null }),
    token,
  });
}

export interface StreamCallbacks {
  onSearchDetails?: (details: import("@/types/api").SearchDetails) => void;
  onStatus?: (step: string, notice?: string) => void;
  onSources: (sources: MessageSource[]) => void;
  onDelta: (content: string) => void;
  onCaseFileUpdated?: (event: {
    conversation_id: string;
    case_file_id: string;
    version: number;
  }) => void;
  onDone: (ids: {
    message_id: string;
    answer_id: string;
    fiche_eligible?: boolean;
  }) => void;
  onError: (message: string) => void;
  onWarning?: (message: string) => void;
}

export async function streamMessage(
  conversationId: string,
  message: string,
  token: string,
  callbacks: StreamCallbacks,
  signal?: AbortSignal,
  documentReferences?: ChatDocumentReference[]
): Promise<void> {
  // Do NOT pass signal to fetch — React Strict Mode aborts it in dev.
  // Instead we check signal.aborted manually in the read loop.
  const started = performance.now();
  const measured = new Set<string>();
  const measure = (step: string) => {
    if (measured.has(step)) return;
    measured.add(step);
    // Browser Performance timeline only; no text, token or external telemetry.
    try {
      performance.measure(`aoriarh.chat.${step}`, { start: started, end: performance.now() });
    } catch { /* Observability must never interrupt the stream. */ }
  };
  const response = await authFetch(
    `/conversations/${conversationId}/chat/stream`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        message,
        document_references: documentReferences,
      }),
      token,
    }
  );

  measure("headers");
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    callbacks.onError(chatRejectionMessage(response.status, body));
    return;
  }

  const reader = response.body?.getReader();
  if (!reader) {
    reportIncident("stream_error", { request_id: response.headers?.get("X-Request-ID") });
    callbacks.onError("Streaming non supporté par le navigateur.");
    return;
  }

  const decoder = new TextDecoder();
  let buffer = "";
  // Persist across reads so split events are reassembled correctly
  let eventType = "";
  let dataStr = "";
  let terminal = false;
  const incidentOptions = { request_id: response.headers?.get("X-Request-ID"), id: globalThis.crypto?.randomUUID?.() };

  function processLine(line: string) {
    if (line.startsWith("event: ")) {
      eventType = line.slice(7).trim();
    } else if (line.startsWith("data: ")) {
      dataStr = line.slice(6);
    } else if (line === "" && eventType && dataStr) {
      try {
        const parsed = JSON.parse(dataStr);
        switch (eventType) {
          case "chat_status":
            measure("first_status");
            callbacks.onStatus?.(parsed.step, parsed.notice);
            break;
          case "chat_search_details":
            callbacks.onSearchDetails?.(parsed);
            break;
          case "chat_sources":
            callbacks.onSources(parsed.sources);
            break;
          case "chat_delta":
            if (parsed.content) measure("first_text");
            callbacks.onDelta(parsed.content);
            break;
          case "case_file_updated":
            callbacks.onCaseFileUpdated?.(parsed);
            break;
          case "chat_done":
            terminal = true;
            measure("done");
            callbacks.onDone(parsed);
            // Signal the sidebar (and any other listener) that the monthly
            // question counter just changed, so the quota display refreshes
            // without a page reload.
            if (typeof window !== "undefined") {
              window.dispatchEvent(new Event("quota-updated"));
            }
            break;
          case "chat_error":
            terminal = true;
            reportIncident("stream_error", { ...incidentOptions, reason: incidentReason(parsed.error) });
            measure("error");
            callbacks.onError(parsed.message);
            break;
          case "chat_warning":
            callbacks.onWarning?.(parsed.message);
            break;
        }
      } catch {
        reportIncident("stream_parse_error", incidentOptions);
        throw new Error("Événement SSE illisible");
      }
      eventType = "";
      dataStr = "";
    }
  }

  try {
    while (true) {
      if (signal?.aborted) break;
      const { done, value } = await reader.read();
      if (done) break;

      buffer += decoder.decode(value, { stream: true });
      const lines = buffer.split("\n");
      buffer = lines.pop() || "";

      for (const line of lines) {
        processLine(line);
      }
    }

    // Flush remaining buffer after stream ends
    if (buffer.trim()) {
      for (const line of buffer.split("\n")) {
        processLine(line);
      }
      if (eventType && dataStr) {
        processLine("");
      }
    }
    if (!terminal && !signal?.aborted) {
      reportIncident("stream_incomplete", incidentOptions);
      callbacks.onError("La connexion s’est terminée avant la fin de la réponse.");
    }
  } catch {
    if (signal?.aborted) return;
    reportIncident("stream_error", incidentOptions);
    callbacks.onError(
      "La connexion au serveur a été interrompue. Veuillez réessayer."
    );
  } finally {
    reader.releaseLock();
  }
}

/** Message lisible quand le serveur refuse une question (jamais une liste technique). */
export function chatRejectionMessage(status: number, body: unknown): string {
  const detail = (body as { detail?: unknown } | null)?.detail;
  if (typeof detail === "string") return detail;
  if (status === 422 && Array.isArray(detail)) {
    const tooLong = detail.some(
      (item) =>
        Array.isArray(item?.loc) &&
        item.loc.includes("message") &&
        item.type === "string_too_long"
    );
    if (tooLong)
      return "Votre message dépasse 5 000 caractères. Raccourcissez-le ou joignez le texte en document.";
    return "Votre message n’a pas pu être envoyé. Rechargez la page puis réessayez.";
  }
  return "Une erreur est survenue lors du traitement de votre question.";
}

export interface ChatDocumentReference {
  scope?: "dossier";
  document_id: string;
  extraction_id: string;
  name?: string;
  text_bytes?: number;
  reading_mode?: "full" | "targeted";
  processing_status?: "ready" | "preparing" | "error";
  search_status?: "ready" | "preparing" | "error";
}

export async function uploadChatDocument(
  conversationId: string,
  file: File,
  token: string,
  scope?: "dossier" | "conversation"
): Promise<ChatDocumentReference> {
  const body = new FormData();
  body.append("file", file);
  const response = await authFetch(
    `/conversations/${conversationId}/documents${scope ? `?scope=${scope}` : ""}`,
    {
      method: "POST",
      body,
      token,
      timeoutMs: DOCUMENT_READ_TIMEOUT_MS,
    }
  );
  const result = await response.json();
  if (!response.ok)
    throw new Error(
      typeof result.detail === "string"
        ? result.detail
        : "Échec du dépôt du document"
    );
  return result;
}

export async function getChatDocumentReadiness(
  conversationId: string,
  reference: ChatDocumentReference,
  token: string
): Promise<ChatDocumentReference> {
  const params = new URLSearchParams({
    extraction_id: reference.extraction_id,
  });
  const result = await apiFetch<ChatDocumentReference>(
    `/conversations/${conversationId}/documents/${reference.document_id}/readiness?${params}`,
    { token }
  );
  return { ...reference, ...result };
}
