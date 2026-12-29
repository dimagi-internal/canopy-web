/**
 * Client for the live chat surface (/api/canopy-sessions).
 *
 * Plain fetch rather than the generated openapi-fetch client (not yet ported:
 * the MCP Apps View routes are not in the schema; the session's secrets are) — the
 * live transcript's steady-state arrives over the WebSocket
 * (apps/canopy_sessions consumer), not REST. REST covers session
 * meta/create/list, scroll-back paging (`listMessages`), the viewer liveness
 * pair (`attachSession`/`detachSession`), and the runner backfill request
 * (`requestBackfill`). CSRF is attached for mutating calls; response shapes
 * reuse the generated OpenAPI schema so the two can't drift.
 */

import { offerForNewChat, type ConversationKeyOffer, type MyVaultKey as VaultKeyNamed } from "@/vault/sealedChat";
import type { components } from "./generated";
import { apiUrl, getCsrfToken } from "./base";
import { apiV2 } from "./client.v2";
import { ApiError, ensureOk, unwrap } from "./problem";
import type { AppHost, AppResourceUpdates, AppViewResource, CallToolResult } from "canopy-ui/chat";

export type ChatSession = components["schemas"]["SessionOut"];
export type ChatSessionDetail = components["schemas"]["SessionDetailOut"];
export type MessagePage = components["schemas"]["MessagePageOut"];
export type StreamState = components["schemas"]["StreamStateOut"];
export type BackfillState = components["schemas"]["BackfillStateOut"];
export type SendResult = components["schemas"]["SendOut"];
export type TurnPlacementResult = components["schemas"]["TurnOutMinimal"];
export type SlashCommand = components["schemas"]["SlashCommandOut"];

/** A key pair for a chat this browser starts (`offerForNewChat`), or null — and the chat
 *  starts with no key — when the person has no vault key (404). Starting a chat never
 *  asks to unlock the vault key: the key is wrapped to its public half, pinned here, or
 *  trusted on first use and checked at the next unlock here. A vault key an unlock here
 *  proved is not theirs, or a failed read, THROWS: the chat is not started, and the
 *  caller shows why. */
export async function browserConversationKey(
  mine: () => Promise<MyVaultKey | VaultKeyNamed>,
): Promise<ConversationKeyOffer | null> {
  let me: VaultKeyNamed;
  try {
    me = (await mine()) as VaultKeyNamed;
  } catch (e) {
    if (e instanceof ApiError && e.status === 404) return null;
    throw e;
  }
  // An answer that names no key says the same as a 404 (and is no weaker: the server
  // could as well say 404).
  if (!me || typeof me.jkt !== "string" || !me.public_jwk) return null;
  return offerForNewChat(me);
}

// Still raw fetch (not apiV2) for most routes here (the MCP Apps View plumbing is
// not in the generated schema). The session's secrets use apiV2, whose step-up
// middleware answers a share's passkey prompt. Errors go through the shared
// ApiError all the same.

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const method = (init.method ?? "GET").toUpperCase();
  const headers = new Headers(init.headers);
  if (!["GET", "HEAD", "OPTIONS"].includes(method)) {
    const token = getCsrfToken();
    if (token) headers.set("X-CSRFToken", token);
  }
  const resp = await fetch(apiUrl(path), {
    ...init,
    method,
    headers,
    credentials: "same-origin",
  });
  if (resp.status === 204) return undefined as T;
  const body = await resp.json().catch(() => ({}));
  if (!resp.ok) throw ApiError.from(resp.status, body, `Request failed (${resp.status})`);
  return body as T;
}

export interface CreateSessionInput {
  title?: string;
  agentSlug?: string;
  // Start an agentless PROJECT chat in this repo (the emdash project name).
  // Mutually exclusive with agentSlug.
  project?: string;
  // Create in this workspace (the chosen agent's OR project's) via the tenant
  // route; omit to use the caller's default.
  workspace?: string;
  metadata?: Record<string, unknown>;
  // Directed placement: pin the session's turns to this runner from creation
  // (rather than the default assignment-cascade routing).
  runnerId?: string;
  // Directed placement on a runner FLEET: the server picks its machine by the
  // fleet's own rules and the chat stays there. Ignored with runnerId.
  fleetId?: string;
  // The agent CLI the conversation runs on for its whole life ("claude-code" |
  // "codex"); omit for the agent's default.
  cli?: string;
}

export async function createSession(
  input: CreateSessionInput = {},
): Promise<ChatSession> {
  const path = input.workspace
    ? `/api/w/${input.workspace}/canopy-sessions/`
    : "/api/canopy-sessions/";
  // The conversation's key is made HERE: if it is, or becomes, private its words are
  // sealed to it, and canopy-web never sees the private half (vault/sealedChat.ts).
  const conversationKey = await browserConversationKey(myVaultKey);
  return request<ChatSession>(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      title: input.title ?? "",
      agent_slug: input.agentSlug ?? null,
      project: input.project ?? "",
      metadata: input.metadata ?? {},
      runner_id: input.runnerId ?? null,
      ...(input.fleetId && !input.runnerId ? { fleet_id: input.fleetId } : {}),
      ...(input.cli ? { cli: input.cli } : {}),
      ...(conversationKey ? { conversation_key: conversationKey } : {}),
    }),
  });
}

export function getSession(
  id: string,
  opts: { full?: boolean } = {},
): Promise<ChatSessionDetail> {
  const q = opts.full ? "?full=true" : "";
  return request<ChatSessionDetail>(
    `/api/canopy-sessions/${encodeURIComponent(id)}${q}`,
  );
}

export type OwnChatNotes = components["schemas"]["OwnChatNotesOut"];

/** The notes you passed on to this chat from the agent's other chats with you, newest first, and those waiting for you. */
export function listOwnChatNotes(id: string): Promise<OwnChatNotes> {
  return request<OwnChatNotes>(`/api/canopy-sessions/${encodeURIComponent(id)}/own-chat-notes`);
}

export type SessionState = "active" | "archived" | "all";

/**
 * The list URL for a state. `active` is the server default, so it sends no param.
 * `reply` asks for each session's last agent reply (`last_reply` /
 * `agent_spoke_last`) — the supervisor feed's fields, opt-in so the other list
 * callers do not carry text they never render.
 */
export function sessionsPath(
  state: SessionState = "active",
  opts: { reply?: boolean; limit?: number; workspace?: string; agent?: string } = {},
): string {
  const params = new URLSearchParams();
  if (state !== "active") params.set("state", state);
  if (opts.reply) params.set("reply", "true");
  if (opts.limit) params.set("limit", String(opts.limit));
  // One agent's sessions (its slug) — the agent page's Overview.
  if (opts.agent) params.set("agent", opts.agent);
  const q = params.toString();
  // A page under /w/:workspace (the chat home) lists that workspace's sessions
  // (and those of the workspaces below it): the tenant route, pinned.
  // Otherwise a user-level view: Supervisor and the IDE span your workspaces,
  // and this one read covers them all — the server reads each organisation on
  // its own.
  const base = opts.workspace
    ? `/api/w/${encodeURIComponent(opts.workspace)}/canopy-sessions/`
    : "/api/me/sessions/";
  return q ? `${base}?${q}` : base;
}

export function listSessions(
  state: SessionState = "active",
  opts: { reply?: boolean; limit?: number; workspace?: string; agent?: string } = {},
): Promise<ChatSession[]> {
  return request<ChatSession[]>(sessionsPath(state, opts));
}

/** One backward page of transcript, for "Load earlier" scroll-back. */
export function listMessages(
  id: string,
  before: number,
  limit?: number,
): Promise<MessagePage> {
  const q = limit != null ? `&limit=${limit}` : "";
  return request<MessagePage>(
    `/api/canopy-sessions/${encodeURIComponent(id)}/messages?before=${before}${q}`,
  );
}

/** Register this viewer as attached (starts live streaming for a bound runner). */
export function attachSession(id: string): Promise<StreamState> {
  return request<StreamState>(`/api/canopy-sessions/${encodeURIComponent(id)}/attach`, {
    method: "POST",
  });
}

/** Detach this viewer (stops streaming once the last viewer leaves). */
export function detachSession(id: string): Promise<StreamState> {
  return request<StreamState>(`/api/canopy-sessions/${encodeURIComponent(id)}/detach`, {
    method: "POST",
  });
}

/** Ask the bound runner to ship the full transcript ("Load full session"). */
export function requestBackfill(id: string): Promise<BackfillState> {
  return request<BackfillState>(`/api/canopy-sessions/${encodeURIComponent(id)}/backfill`, {
    method: "POST",
  });
}

/**
 * Send a message — commits the co-edited draft, enqueuing a session Turn.
 * `placement` is the chat banner's directed-placement decision ("wait" to
 * hold for the pinned runner, "continue" to fall back to the cascade); omit
 * to use the server default.
 */
export function sendMessage(
  id: string,
  text: string,
  clientId = "",
  placement?: string,
  /** "Discard it and send" (offered once a send was blocked, `prompt_blocked`): the runner deletes any unsent text already in the
   *  session's prompt and delivers this, instead of asking on its own screen. */
  clearPrompt = false,
  signal?: AbortSignal,
): Promise<SendResult> {
  return request<SendResult>(`/api/canopy-sessions/${encodeURIComponent(id)}/send`, {
    method: "POST",
    signal,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      text,
      client_id: clientId,
      placement: placement ?? null,
      ...(clearPrompt ? { clear_prompt: true } : {}),
    }),
  });
}

/** Re-pin a session's oldest queued turn to a runner (after-the-fact directed placement). */
export function placeTurn(id: string, placement: string): Promise<TurnPlacementResult> {
  return request<TurnPlacementResult>(`/api/canopy-sessions/${encodeURIComponent(id)}/place`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ placement }),
  });
}

export type ResetResult = components["schemas"]["ResetOut"];

/**
 * Reset a session: drop canopy's derived messages and re-derive them from the
 * runner's transcript. A first-class action, not a repair — these rows are a
 * cache of a file on the runner's disk.
 *
 * Never throws on a refusal: a session with no binding, or whose runner is
 * offline, comes back `ok: false` with a `reason` to render.
 */
export function resetSession(id: string): Promise<ResetResult> {
  return request<ResetResult>(`/api/canopy-sessions/${encodeURIComponent(id)}/reset`, {
    method: "POST",
  });
}

/**
 * Push on every finished turn in this session (`true`), or only once it has
 * gone quiet for the user's chosen minutes (`false`, the default).
 */
export function setSessionNotify(id: string, everyCompletion: boolean): Promise<ChatSession> {
  return request<ChatSession>(`/api/canopy-sessions/${encodeURIComponent(id)}/notify`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ every_completion: everyCompletion }),
  });
}

/**
 * Rename this session. A typed title is never replaced by the emdash task name
 * or the first message; blank clears it. The emdash task keeps its own name.
 */
export function setSessionTitle(id: string, title: string): Promise<ChatSession> {
  return request<ChatSession>(`/api/canopy-sessions/${encodeURIComponent(id)}/title`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ title }),
  });
}

export type SessionInfo = components["schemas"]["SessionInfoOut"];
export type SessionInfoTurn = components["schemas"]["TurnOut"];

/**
 * Everything canopy stores about one session, for the Session info panel: the
 * session (who opened it, what created it, under which parent, what it did), the
 * runner binding behind it, and the turns that drove it.
 */
export function getSessionInfo(id: string): Promise<SessionInfo> {
  return request<SessionInfo>(`/api/canopy-sessions/${encodeURIComponent(id)}/info`);
}

export type SessionContexts = components["schemas"]["SessionContextsOut"];
export type SessionContextFacts = components["schemas"]["SessionContextOut"];
export type TurnContextView = components["schemas"]["TurnContextOut"];
export type TurnRanAs = components["schemas"]["TurnRanAsOut"];
export type TurnSnapshot = components["schemas"]["TurnSnapshotOut"];

/** This session's facts, and what would happen if you sent a message now. Writes nothing. */
export function getSessionContext(id: string): Promise<SessionContexts> {
  return request<SessionContexts>(`/api/canopy-sessions/${encodeURIComponent(id)}/context`);
}

/** What one turn ran as, beside what the rules say now. Asked when that turn is opened, never up front. */
export function getTurnContext(sessionId: string, turnId: string): Promise<TurnRanAs> {
  return request<TurnRanAs>(
    `/api/canopy-sessions/${encodeURIComponent(sessionId)}/turns/${encodeURIComponent(turnId)}/context`,
  );
}

export type SlackDetachResult = components["schemas"]["SlackDetachOut"];

/**
 * Disconnect this session from its Slack thread: its replies stop posting there
 * and replies in the thread stop reaching it. The thread is told once; nothing
 * already posted is deleted. Idempotent — `status: "not_bound"` when there was
 * no thread. Share it with "Keep the thread connected" again to re-attach (a
 * fresh thread).
 */
export function detachSessionFromSlack(id: string): Promise<SlackDetachResult> {
  return request<SlackDetachResult>(`/api/canopy-sessions/slack/detach`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ session_id: id }),
  });
}

/**
 * File this session in another workspace you can edit in. Only the person whose
 * session it is (its creator, or the owner of the runner it was found on) may;
 * an agent's session refuses with a 422. Members of the old workspace who are
 * not in the new one lose it.
 */
export function moveSession(id: string, workspace: string): Promise<ChatSession> {
  return request<ChatSession>(`/api/canopy-sessions/${encodeURIComponent(id)}/move`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ workspace }),
  });
}

export type TransferResult = components["schemas"]["TransferOut"];

/**
 * Move a live session onto another runner (by id or name), history and all.
 *
 * `status: "moved"` means it happened now — `runner` names where it landed.
 * `status: "pending"` means the target belongs to someone else, so this
 * opened a TransferRequest instead and `approvers` lists who can say yes;
 * nothing has moved yet.
 *
 * Throws `ApiError` on refusal: 409 while a turn is executing on the
 * source (stop the session and retry) or while another request for it is
 * already waiting, 422 for a target the session can't move onto (already
 * there, or archived), 404 for an unknown runner or an unbound session.
 */
/** Move a session onto `target`: a runner's id, or `{ fleet }` for a runner fleet,
 *  whose machine the server picks (never the one the session is on). */
export function transferSession(id: string, target: string | { fleet: string }, brief = ""): Promise<TransferResult> {
  const to = typeof target === "string" ? { runner: target } : { fleet: target.fleet };
  return request<TransferResult>(`/api/canopy-sessions/${encodeURIComponent(id)}/transfer`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ ...to, brief }),
  });
}

/**
 * Start a new session from this one's conversation up to the end of the turn
 * `turnIndex` belongs to, on the same runner and in the same worktree.
 *
 * Throws `ApiError`: 422 when the session cannot be forked (its runner is not
 * on the Claude CLI runtime, or the message predates a transfer), 409 when the cut
 * would fall inside a turn that is still running, 404 for an unknown message.
 */
export function forkSession(id: string, turnIndex: number): Promise<ChatSession> {
  return request<ChatSession>(`/api/canopy-sessions/${encodeURIComponent(id)}/fork`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ turn_index: turnIndex }),
  });
}

/** The refusal of a message into a conversation confined to its caller, from someone who has the whole agent. */
export const CALLER_CONVERSATION = "caller_conversation";

/**
 * Carry a caller's conversation on as yourself: your own new session with the same agent, started with `text` and
 * the conversation quoted for reference. The source is left as it is.
 *
 * Throws `ApiError`: 403 when you may not use the whole agent, 409 when this is not such a conversation.
 */
export function continueSession(id: string, text: string): Promise<ChatSession> {
  return request<ChatSession>(`/api/canopy-sessions/${encodeURIComponent(id)}/continue`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ text }),
  });
}

export type CloseResult = { ok: boolean; closing: boolean; reason: string };

/**
 * Close a session for good.
 *
 * `closing: true` means it was relayed to a runner and the row is STILL LISTED —
 * the runner deletes the emdash task and its next report retires the session, so
 * the client shows a pending state rather than removing the row itself. Removing
 * it optimistically would be a lie if the delete failed.
 *
 * Never throws on a refusal: `ok: false` with a `reason` to render.
 */
export function closeSession(id: string): Promise<CloseResult> {
  return request<CloseResult>(`/api/canopy-sessions/${encodeURIComponent(id)}/close`, {
    method: "POST",
  });
}

/** Permanently delete what canopy stores of your own session. Refusals are thrown
 *  (`ApiError`), with the reason to show in `message`. */
export function deleteSessionContent(id: string): Promise<components["schemas"]["SessionContentDeletedOut"]> {
  return request(`/api/canopy-sessions/${encodeURIComponent(id)}/content`, { method: "DELETE" });
}

/** Retire a session row by hand without touching emdash; /unarchive undoes it. */
export function archiveSession(id: string): Promise<ChatSession> {
  return request<ChatSession>(`/api/canopy-sessions/${encodeURIComponent(id)}/archive`, { method: "POST" });
}

export type OwnershipChange = components["schemas"]["OwnershipIn"];

/** Take over (`handoff` to yourself), hand off (`handoff` + `handoff_to` + `reason`) or
 *  hand back (`managed`) a child session — `POST /{id}/ownership`. */
export function setSessionOwnership(id: string, body: OwnershipChange): Promise<ChatSession> {
  return request<ChatSession>(`/api/canopy-sessions/${encodeURIComponent(id)}/ownership`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

/** Whether the session closes itself when its work is finished: yes, never, or (null) canopy decides. */
export function setCloseWhenFinished(id: string, enabled: boolean | null): Promise<ChatSession> {
  return request<ChatSession>(`/api/canopy-sessions/${encodeURIComponent(id)}/close-when-finished`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ enabled }),
  });
}

export function unarchiveSession(id: string): Promise<ChatSession> {
  return request<ChatSession>(`/api/canopy-sessions/${encodeURIComponent(id)}/unarchive`, { method: "POST" });
}

export type StopResult = { cancelled: boolean; interrupted: boolean; route: string };

/** The same stop as the chat's stop button: cancel open turns, else interrupt the agent. */
export function stopSession(id: string): Promise<StopResult> {
  return request<StopResult>(`/api/canopy-sessions/${encodeURIComponent(id)}/stop`, { method: "POST" });
}

export type Attachment = components["schemas"]["AttachmentOut"];

/**
 * Upload a file to a session. Multipart, so it deliberately does NOT go through
 * `request()` — that one sets a JSON content-type, and the browser must be left
 * to set its own multipart boundary.
 *
 * Returns before the message exists: the composer uploads while you are still
 * typing, and sending sweeps up whatever is attached to the session.
 */
export async function uploadAttachment(sessionId: string, file: File): Promise<Attachment> {
  const body = new FormData();
  body.append("file", file);
  const res = await fetch(apiUrl(`/api/canopy-sessions/${sessionId}/attachments`), {
    method: "POST",
    credentials: "include",
    headers: { "X-CSRFToken": getCsrfToken() },
    body,
  });
  if (!res.ok) {
    // The server's 422s are the useful ones (wrong type, too large) — surface
    // the detail rather than a bare status, since the user can act on it.
    const problem = await res.json().catch(() => undefined);
    throw ApiError.from(res.status, problem, `upload failed (${res.status})`);
  }
  return res.json();
}

/** The commands the composer offers after `/` (`useSlashCommands`). */
export function listSlashCommands(sessionId: string): Promise<SlashCommand[]> {
  return request<SlashCommand[]>(`/api/canopy-sessions/${sessionId}/slash-commands`);
}

/** Discard an attachment that has not been sent yet (the chip's "x"). */
export async function deleteAttachment(attachmentId: string): Promise<void> {
  const res = await fetch(apiUrl(`/api/canopy-sessions/attachments/${attachmentId}`), {
    method: "DELETE",
    credentials: "include",
    headers: { "X-CSRFToken": getCsrfToken() },
  });
  if (!res.ok && res.status !== 404) {
    throw ApiError.from(res.status, await res.json().catch(() => undefined), `delete failed (${res.status})`);
  }
}

/** A file sent in a private conversation, as its people's browsers open it (no name). */
export type SealedAttachment = components["schemas"]["SealedAttachmentOut"];

/** Store the people's sealed copy of a file in a private conversation
 *  (`vault/sealedFiles.ts::sealAttachment`). Once, by its uploader, before it is sent. */
export async function uploadSealedCopy(attachmentId: string, sealedName: string, blob: Uint8Array): Promise<void> {
  const body = new FormData();
  body.append("sealed_name", sealedName);
  body.append("file", new Blob([blob as Uint8Array<ArrayBuffer>], { type: "application/octet-stream" }), "sealed");
  const res = await fetch(apiUrl(`/api/canopy-sessions/attachments/${attachmentId}/sealed`), {
    method: "POST",
    credentials: "include",
    headers: { "X-CSRFToken": getCsrfToken() },
    body,
  });
  if (!res.ok) {
    throw ApiError.from(res.status, await res.json().catch(() => undefined), `sealing failed (${res.status})`);
  }
}

/** The sealed files sent in a private conversation, each at the line it was sent with. */
export function listSealedAttachments(sessionId: string): Promise<SealedAttachment[]> {
  return request<SealedAttachment[]>(`/api/canopy-sessions/${encodeURIComponent(sessionId)}/sealed-attachments`);
}

/** A sealed file's ciphertext, for this browser to open with the conversation key. */
export async function fetchSealedAttachment(attachmentId: string): Promise<Uint8Array> {
  const res = await fetch(apiUrl(`/api/canopy-sessions/attachments/${attachmentId}/sealed`), {
    credentials: "include",
  });
  if (!res.ok) {
    throw ApiError.from(res.status, await res.json().catch(() => undefined), `could not fetch the file (${res.status})`);
  }
  return new Uint8Array(await res.arrayBuffer());
}

/** Where to render an attachment from. No signed URL to expire or leak — the
 *  server streams the bytes and gates on session membership. */
export function attachmentUrl(attachmentId: string): string {
  return apiUrl(`/api/canopy-sessions/attachments/${attachmentId}/content`);
}

/**
 * Answer the dialog a blocked agent is waiting on.
 *
 * `option = null` refuses (the runner sends Escape). A refusal comes back as a
 * 200 with `ok:false` and a reason rather than a 4xx: the dialog can go stale
 * between the phone rendering it and a thumb reaching it, and the runner can go
 * offline in between — both ordinary, neither a client error.
 */
export function answerMenu(
  id: string,
  option: number | null,
  selections?: number[][] | null,
  texts?: (string | null)[] | null,
): Promise<{ ok: boolean; reason: string }> {
  return request<{ ok: boolean; reason: string }>(
    `/api/canopy-sessions/${encodeURIComponent(id)}/answer-menu`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      // `option` rides along with `selections` rather than being replaced by it:
      // it is the only field a runner older than this understands, and sending
      // it the first pick keeps such a runner doing what it does today instead
      // of reading a null option as "refuse" and pressing Escape.
      body: JSON.stringify(selections ? { option, selections, texts } : { option }),
    },
  );
}

export type Participant = components["schemas"]["ParticipantOut"];

/** Everyone explicitly given this chat. */
export function listParticipants(id: string): Promise<Participant[]> {
  return request<Participant[]>(`/api/canopy-sessions/${encodeURIComponent(id)}/participants`);
}

export type ParticipantCandidate = components["schemas"]["ParticipantCandidateOut"];

/** Who you could add to this chat: its workspace's members not in it yet. */
export function listParticipantCandidates(id: string): Promise<ParticipantCandidate[]> {
  return request<ParticipantCandidate[]>(`/api/canopy-sessions/${encodeURIComponent(id)}/participants/candidates`);
}

export type SealedKeyWrapIn = components["schemas"]["SealedKeyWrapIn"];
export type ParticipantRecipient = components["schemas"]["ParticipantRecipientOut"];

/** Owner only: give a workspace teammate this chat, or change their role. In a
 *  sensitive conversation a NEW person needs `wrap`: its key, wrapped in this
 *  browser to their vault key (vault/sealedChat.ts::wrapForRecipient). */
export function addParticipant(id: string, email: string, role: "editor" | "viewer",
                               wrap?: SealedKeyWrapIn): Promise<Participant[]> {
  return request<Participant[]>(`/api/canopy-sessions/${encodeURIComponent(id)}/participants`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(wrap ? { email, role, wrap } : { email, role }),
  });
}

/** The vault key to wrap a sensitive chat's key to, before adding `email`. */
export function participantRecipient(id: string, email: string): Promise<ParticipantRecipient> {
  return request<ParticipantRecipient>(
    `/api/canopy-sessions/${encodeURIComponent(id)}/participants/recipient?email=${encodeURIComponent(email)}`);
}

/** Give someone already in a private chat their copy of its key — they were given the
 *  chat before it became private, or replaced their vault key. `wrap` is made in this
 *  browser (vault/sealedChat.ts::wrapForRecipient). */
export function giveKeyCopy(id: string, userId: number, wrap: SealedKeyWrapIn): Promise<Participant[]> {
  return request<Participant[]>(`/api/canopy-sessions/${encodeURIComponent(id)}/key-copies`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ user_id: userId, wrap }),
  });
}

export type MyKeyCopy = components["schemas"]["MyKeyCopyOut"];
export type MyVaultKey = components["schemas"]["MyVaultKeyOut"];

/** Every private chat whose key I hold a copy of (to re-wrap before replacing my vault key). */
export function myKeyCopies(): Promise<MyKeyCopy[]> {
  return request<MyKeyCopy[]>("/api/canopy-sessions/my-keys");
}

/** Store my copies, re-wrapped to my NEW vault key (to its RSA key when it has one). */
export function putMyKeyCopies(copies: components["schemas"]["MyKeyCopyIn"][]): Promise<{ stored: number }> {
  return request<{ stored: number }>("/api/canopy-sessions/my-keys", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ copies }),
  });
}

/** My vault key's public half, for this browser to wrap a new chat's key to. */
export function myVaultKey(): Promise<MyVaultKey> {
  return request<MyVaultKey>("/api/canopy-sessions/my-vault-key");
}

/** Your copy of a private chat's key does not open: drop it, so someone in it can give
 *  you a fresh one (`POST /{id}/key-copies`). Only you can, for your own copy. */
export function setAsideMyKeyCopy(id: string): Promise<Participant[]> {
  return request<Participant[]>(
    `/api/canopy-sessions/${encodeURIComponent(id)}/key-copies/mine`,
    { method: "DELETE" },
  );
}

/** Owner removes someone; anyone can remove themselves. */
export function removeParticipant(id: string, userId: number): Promise<Participant[]> {
  return request<Participant[]>(
    `/api/canopy-sessions/${encodeURIComponent(id)}/participants/${userId}`,
    { method: "DELETE" },
  );
}

export type JoinRequest = components["schemas"]["JoinRequestOut"];

/** A private conversation you can see but are not in: ask its owner to add you.
 *  Carries nothing the conversation said; asking again returns the open request. */
export function askToJoin(id: string): Promise<JoinRequest> {
  return request<JoinRequest>(`/api/canopy-sessions/${encodeURIComponent(id)}/join-requests`,
    { method: "POST" });
}

/** Its owner: the people asking to be added (empty for anyone else). */
export function listJoinRequests(id: string): Promise<JoinRequest[]> {
  return request<JoinRequest[]>(`/api/canopy-sessions/${encodeURIComponent(id)}/join-requests`);
}

/** Its owner keeps them out. (Letting them in is `addParticipant`, which answers it.) */
export function declineJoinRequest(requestId: string): Promise<JoinRequest> {
  return request<JoinRequest>(
    `/api/canopy-sessions/join-requests/${encodeURIComponent(requestId)}/decline`, { method: "POST" });
}

export type SessionMove = components["schemas"]["SessionMoveOut"];

/** Withdraw a move that waits for the running answer to end. */
export function cancelMove(requestId: string): Promise<unknown> {
  return request<unknown>(
    `/api/canopy-sessions/transfer-requests/${encodeURIComponent(requestId)}/cancel`, { method: "POST" });
}

export interface SharedSecret {
  name: string;
  created_by: string | null;
  created_at: string;
  updated_at: string;
  last_used_at: string | null;
  /** Deleted 30 minutes after it was shared. */
  expires_at: string;
}

/** Who a secret shared into this chat is sealed to: the device keys of the machine running it. */
export interface SecretRecipients {
  binding_id: string;
  kv: number;
  runner_id: string | null;
  runner_name: string | null;
  recipients: {
    kind: "device"; target: string; label: string; public_jwk: { x?: string; y?: string };
    /** Its approved RSA-4096 key and kid: a zks3 entry to it is RSA. */
    rsa_public_jwk?: Record<string, unknown> | null; rsa_kid?: string;
    /** The policy's algs for this machine, preferred first; whether its canopy CLI reads zk-v3. */
    kem_algs?: string[] | null; reads_v3?: boolean | null;
  }[];
  /** Why nothing can be shared yet, as a sentence; null when it can. */
  refusal: string | null;
}

export async function getSecretRecipients(id: string): Promise<SecretRecipients> {
  return unwrap(await apiV2.GET("/api/canopy-sessions/{session_id}/secrets/recipients", {
    params: { path: { session_id: id } },
  }), "Could not read who this chat's secrets are sealed to") as SecretRecipients;
}

/**
 * Hand this chat a secret, already sealed (`zks3`, or `zks1`) in this browser to the
 * recipients above — canopy-web takes nothing it can read. Nothing is posted
 * into the chat: mention it by name, and the session bound to this chat finds
 * it with `canopy secret list`.
 */
export async function shareSecret(id: string, name: string, valueZk: string): Promise<SharedSecret> {
  return unwrap(await apiV2.POST("/api/canopy-sessions/{session_id}/secrets", {
    params: { path: { session_id: id } }, body: { name, value_zk: valueZk },
  }), "Could not share the secret") as SharedSecret;
}

export async function listSecrets(id: string): Promise<SharedSecret[]> {
  return Array.from(unwrap(await apiV2.GET("/api/canopy-sessions/{session_id}/secrets", {
    params: { path: { session_id: id } },
  }), "Could not load the shared secrets")) as SharedSecret[];
}

export async function deleteSecret(id: string, name: string): Promise<void> {
  ensureOk(await apiV2.DELETE("/api/canopy-sessions/{session_id}/secrets/{name}", {
    params: { path: { session_id: id, name } },
  }), "Could not forget the secret");
}

// --- MCP Apps: the browser plumbing behind a rendered View ---

/** How canopy's own chat page reaches a session's MCP Apps Views. Every call
 *  runs as the SIGNED-IN person (session cookie) — the person looking, never
 *  the agent. A sandbox URL (absolute, if the sandbox ever moves to its own
 *  origin) passes through; a path gets the app's base. */
export function appHostFor(sessionId: string, updates?: AppResourceUpdates): AppHost {
  const base = `/api/canopy-sessions/${encodeURIComponent(sessionId)}/apps`;
  const at = (callId: string) => `${base}/${encodeURIComponent(callId)}`;
  const json = (method: string, body: unknown): RequestInit => ({
    method,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  return {
    load: (callId) => request<AppViewResource>(`${at(callId)}/resource`),
    callTool: (callId, name, args) =>
      request<CallToolResult>(`${at(callId)}/call`, json("POST", { name, arguments: args })),
    readResource: (callId, uri) => request(`${at(callId)}/read`, json("POST", { uri })),
    updateContext: (callId, params) =>
      request<void>(`${at(callId)}/context`, json("PUT", params)).then(() => undefined),
    sendMessage: (callId, text) =>
      request<void>(`${at(callId)}/message`, json("POST", { text, client_id: `appview-${crypto.randomUUID()}` }))
        .then(() => undefined),
    // A View's `resources/subscribe`: canopy holds it; the host's update comes
    // back over the session socket (`app.resource_updated`, into `updates`).
    subscribe: (callId, uri) =>
      request<void>(`${at(callId)}/subscribe`, json("POST", { uri })).then(() => undefined),
    unsubscribe: (callId, uri) =>
      request<void>(`${at(callId)}/unsubscribe`, json("POST", { uri })).then(() => undefined),
    ...(updates ? { onResourceUpdated: updates.onResourceUpdated } : {}),
    resolveUrl: (path) => (/^https?:\/\//.test(path) ? path : apiUrl(path)),
    // A View may ask to fill the window (a results table, a chart).
    fullscreen: true,
  };
}

export type KeyRotation = components["schemas"]["KeyRotationOut"];
export type KeyRotationIn = components["schemas"]["KeyRotationIn"];
export type ResealResult = components["schemas"]["ConversationResealOut"];

/** Where a private chat's key rotation stands, the next page of what is still sealed to an
 *  older key, and who a new rotation must wrap to (vault/conversationRotation.ts). */
export function keyRotation(id: string): Promise<KeyRotation> {
  return request<KeyRotation>(`/api/canopy-sessions/${encodeURIComponent(id)}/conversation-key/rotation`);
}

/** Start a rotation: a new RSA-4096 key made in this browser, wrapped to everyone still in the chat. */
export function rotateConversationKey(id: string, body: KeyRotationIn): Promise<KeyRotation> {
  return request<KeyRotation>(`/api/canopy-sessions/${encodeURIComponent(id)}/conversation-key/rotate`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

/** Store messages re-sealed in this browser to the chat's newest key. */
export function resealMessages(id: string, messages: { id: number; sealed: string }[]): Promise<ResealResult> {
  return request<ResealResult>(`/api/canopy-sessions/${encodeURIComponent(id)}/conversation-key/reseal`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ messages }),
  });
}

/** Store one file's people's copy re-sealed in this browser to the chat's newest key. */
export async function resealAttachmentCopy(id: string, attachmentId: string, sealedName: string,
                                           blob: Uint8Array): Promise<ResealResult> {
  const body = new FormData();
  body.append("sealed_name", sealedName);
  body.append("file", new Blob([blob as Uint8Array<ArrayBuffer>], { type: "application/octet-stream" }), "sealed");
  const res = await fetch(apiUrl(
    `/api/canopy-sessions/${encodeURIComponent(id)}/conversation-key/reseal-attachment/${encodeURIComponent(attachmentId)}`), {
    method: "POST",
    credentials: "include",
    headers: { "X-CSRFToken": getCsrfToken() },
    body,
  });
  const out = await res.json().catch(() => undefined);
  if (!res.ok) throw ApiError.from(res.status, out, `re-sealing the file failed (${res.status})`);
  return out as ResealResult;
}
