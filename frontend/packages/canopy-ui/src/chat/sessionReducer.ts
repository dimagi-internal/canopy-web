import type { Draft, Message, MessageAuthor, QueuedMessage, SessionState, WsEvent } from "./protocol";
import { isUnconfirmed, sameAuthor } from "./identity";
import { prependHistory } from "./history";

// Pure reducer for SessionState — extracted from useSessionSocket so it
// can be unit-tested without WebSocket plumbing. Side-effect events
// (session.title_updated → optional injected callback; session.error →
// setLastError + clear draft debounce) stay in the hook itself.
//
// Keep this file dependency-free (no React) so a vitest run doesn't pull
// jsdom or RTL.
//
// canopy adaptation vs ace: message/draft ids are STRINGS, and
// `chat.stream_start` UPSERTS the assistant message — canopy's
// `draft.committed` carries only `user_message_id` (no assistant id to
// pre-insert), so the assistant row is created lazily when its first stream
// frame arrives.
/** Frames that prove the agent is producing again.
 *
 *  `Notification` fires on the way IN to a wait and NOTHING fires on the way
 *  out — approving a permission prompt emits no hook at all. So without this,
 *  a session shows "needs you" for the rest of the turn, long after you
 *  answered. Any row the agent emits afterwards is the proof the hook cannot
 *  give. */
const UNBLOCKING_FRAMES = new Set([
  "chat.stream_start",
  "chat.delta",
  "chat.live_text",
  "chat.tool_use",
  "chat.tool_result",
]);

/** The note a runner appends to a prompt that carries attachments
 *  (`canopy_runner.execute.prompt_with_attachments`). The transcript echoes
 *  what was TYPED, so your line comes back with it, and from the laptop runner
 *  without the line break before it. Server twin: `authorship.without_attachment_note`. */
const ATTACHMENT_NOTE = /The user attached the following files?\. Read (?:it|them) with the Read tool[\s\S]*$/;

/** What the cloud runner adds under a message when code from before the chat's move
 *  arrives with it. Server twin: `authorship.without_late_clones_note`. */
const LATE_CLONES_OPENS = "[canopy] Code from before this chat moved computers has arrived: ";
const LATE_CLONES_ENDS = "Nothing else in your folder changed.";

function withoutLateClonesNote(text: string): string {
  const at = text.lastIndexOf(LATE_CLONES_OPENS);
  return at >= 0 && text.trimEnd().endsWith(LATE_CLONES_ENDS) ? text.slice(0, at) : text;
}

/** A user line as the transcript-echo match compares it: the runner's notes
 *  dropped and ALL whitespace ignored, because the laptop runner types a prompt
 *  into emdash as one line (server twin: `transcript_ingest._squash`). Without
 *  this, a send with a file, or with a line break, never met its echo: the echo
 *  landed as a second row and the pending one stayed at the bottom. */
export function comparableText(text: string): string {
  return withoutLateClonesNote(text.replace(ATTACHMENT_NOTE, "")).replace(/\s+/g, "");
}

/**
 * Every frame `sessionReducer` handles. The socket hook hands the reducer ONLY
 * these, and gives anything else to `onUnknownEvent`, so a frame missing from
 * here is a frame the reducer never sees, silently.
 * `sessionReducer.events.test.ts` fails if this and the switch below differ.
 */
export const REDUCER_EVENTS: ReadonlySet<string> = new Set([
  "session.state", "session.activity", "session.stop", "session.menu", "session.subagents",
  "session.turn_status", "session.error", "session.title_updated", "session.queued",
  "chat.stream_start", "chat.user_message", "chat.delta", "chat.live_text", "chat.stream_complete", "chat.sent_back",
  "chat.stream_error", "chat.stream_cancelled", "chat.tool_use", "chat.tool_result",
  "draft.updated", "draft.typing", "draft.committed", "draft.discarded",
  "presence.joined", "presence.left",
]);

/** The id prefix of a reply being written (`chat.live_text`). */
export const LIVE_PREFIX = "live:";

/** Is `stored` the finished form of the live reply `live`? The live text is the reply
 *  so far, so the stored one starts with it; a very short live text must match whole,
 *  so two replies that merely open the same way are not taken for one. */
function finishes(stored: string, live: string): boolean {
  const s = comparableText(stored);
  const l = comparableText(live);
  if (!l) return false;
  return l.length >= 24 ? s.startsWith(l) : s === l;
}

/** The live replies (`chat.live_text`) whose stored reply has arrived, dropped. Only
 *  stored replies after the last thing a person said count: an earlier answer that
 *  began the same way is not this one. Once the turn has settled and its stored reply
 *  is here, every live reply goes: one the stored rows never repeat (an attempt that
 *  failed over to another credential) must not stay on screen as if it were said. */
export function withoutFinishedLive(state: SessionState): SessionState {
  const messages = state.messages;
  if (!messages.some((m) => m.id.startsWith(LIVE_PREFIX))) return state;
  let since = 0;
  messages.forEach((m, i) => { if (m.role === "user") since = i + 1; });
  const stored = messages.slice(since).filter(
    (m) => m.role === "assistant" && !m.id.startsWith(LIVE_PREFIX) && m.plaintext);
  const settled = Boolean(state.turn_status?.settled) && stored.length > 0;
  const kept = messages.filter(
    (m) => !m.id.startsWith(LIVE_PREFIX)
      || (!settled && !stored.some((s) => finishes(s.plaintext, m.plaintext))));
  return kept.length === messages.length ? state : { ...state, messages: kept };
}

export function sessionReducer(prev: SessionState, frame: WsEvent): SessionState {
  return withoutFinishedLive(reduce(prev, frame));
}

function reduce(prev: SessionState, frame: WsEvent): SessionState {
  if (frame.event === "chat.stream_start" || frame.event === "draft.committed") {
    // A new turn is starting, so the previous turn's stop outcome is history —
    // leaving "your stop did not take" pinned over fresh work would be a stale
    // warning about something the human has already moved on from.
    prev = { ...prev, stopState: undefined };
  }
  if (prev.activity === "blocked" && UNBLOCKING_FRAMES.has(frame.event)) {
    // Dropping the menu with the state matters as much as the state itself —
    // the dialog is gone, and buttons that answer a gone dialog send a stray
    // keystroke into the prompt.
    prev = { ...prev, activity: "working", menu: undefined };
  }
  switch (frame.event) {
    case "session.state": {
      const carried = keepUnechoedSends(prev.messages, frame.data.messages, frame.data.queued);
      // A rebuild renumbers the rows, so nothing held before it can be kept.
      const { messages, hasMoreBefore } = frame.data.rebuilt
        ? { messages: carried, hasMoreBefore: frame.data.has_more_before }
        : keepLoadedHistory(prev, frame.data, carried);
      if (messages === frame.data.messages && hasMoreBefore === frame.data.has_more_before) return frame.data;
      return {
        ...frame.data,
        messages,
        ...(hasMoreBefore !== undefined ? { has_more_before: hasMoreBefore } : {}),
      };
    }

    case "chat.stream_start": {
      // Upsert: if the assistant message already exists (rare — a runner that
      // pre-inserts it), flip it to streaming; otherwise create it. canopy's
      // draft.committed cannot pre-send the assistant id, so this is the
      // normal path for making the streamed reply visible.
      const exists = prev.messages.some((m) => m.id === frame.data.message_id);
      if (exists) {
        return {
          ...prev,
          messages: prev.messages.map((m) =>
            m.id === frame.data.message_id
              ? { ...m, status: "streaming" as const }
              : m,
          ),
        };
      }
      const nowIso = new Date().toISOString();
      const assistant: Message = {
        id: frame.data.message_id,
        turn_index: frame.data.turn_index,
        role: "assistant",
        content: {},
        plaintext: "",
        status: "streaming",
        error_detail: null,
        started_at: nowIso,
        completed_at: null,
        created_at: nowIso,
      };
      return { ...prev, messages: [...prev.messages, assistant] };
    }

    case "session.activity":
      // A frame that says the agent is NOT waiting retracts the menu — a stale
      // dialog is worse than none, because its buttons would answer a prompt
      // that is no longer on screen.
      //
      // A `blocked` frame that carries no menu does NOT, and that asymmetry is
      // load-bearing. The hook path reports `blocked` without one on purpose
      // (reading the screen steals emdash's focus), so treating a bare
      // `blocked` as a retraction would erase every menu the snapshot and the
      // session report supply, which is now all of them.
      if (frame.data.state !== "blocked") {
        return { ...prev, activity: frame.data.state, menu: undefined };
      }
      return { ...prev, activity: "blocked", menu: frame.data.menu ?? prev.menu };

    case "session.stop":
      // Independent of `activity` on purpose. A stop that FAILED leaves the agent
      // working, and both facts have to be sayable at once: "it is still going"
      // AND "your stop did not take". Collapsing them loses whichever one loses
      // the race, and it was always the second — which is how a dead Stop button
      // stayed invisible.
      return { ...prev, stopState: frame.data.state };

    case "session.menu":
      // The authoritative producer: the session report re-derives the dialog
      // from the transcript every ~10s and pushes only the edges. `null` is the
      // retraction, and has to be honoured — somebody answered at the keyboard.
      return { ...prev, menu: frame.data.menu ?? undefined };

    case "session.subagents":
      // Wholesale: the runner sends the whole set whenever any of it changes.
      return { ...prev, subagents: frame.data.subagents };

    case "session.turn_status":
      // Wholesale, never merged. The server re-derives the whole status from
      // the turn on every transition, so a partial update could only ever
      // describe a state the server does not believe in — and a client that
      // just connected has no correct prior to merge INTO. Same argument as
      // the ACP rule in reverse: `tool_call_update` is a patch because it is
      // specified as one; this is not.
      //
      // A null status is a real answer ("nothing has been asked here"), not a
      // gap to preserve, so it is stored as such.
      return { ...prev, turn_status: frame.data.status ?? null };

    case "chat.user_message": {
      // Someone typed into emdash, OR into this page. Both reach here, and that
      // is why matching on turn_index alone is not enough: a web send writes its
      // row at a DENSE index (services._next_index), then the agent reads the
      // message and the transcript re-ships the same text at a COMPOSITE ordinal
      // (record * BLOCK_STRIDE + block). Same words, two different indices, two
      // different ids — so the upsert missed and the message rendered twice
      // live, while a reload showed it once (get_or_create dedupes server-side).
      //
      // The send's own nonce first: exact, author-proof, and not limited to the
      // tail. The echo of a web send carries it (session_sync → stream_map →
      // the AG-UI metadata), and when it does nothing else may match: a line
      // with a nonce this page does not hold is someone else's send, or one this
      // tab never drew, and it is a row of its own.
      //
      // Without one (typed straight into emdash, or a server that predates it),
      // the stored row by id, then identical text — but only against a line of
      // yours still waiting for its echo, newest first. A line already echoed is
      // a different send, however alike the words: re-keying it would move an
      // old "yes" down to the new one's place and lose the new one. Two people
      // answering "yes" are two lines, so the author must agree too; an
      // unauthored optimistic row is the viewer's own.
      const RECENT_USER_ROWS = 6;
      const incomingAuthor = frame.data.author ?? null;
      const me: MessageAuthor | null =
        prev.current_user_id != null
          ? { name: "", user_id: prev.current_user_id }
          : prev.current_contact_id != null
            ? { name: "", contact_id: prev.current_contact_id }
            : null;
      const incomingText = comparableText(frame.data.plaintext);
      const sameText = (m: Message) =>
        m.role === "user" &&
        isUnconfirmed(m) &&
        m.plaintext.trim() !== "" &&
        comparableText(m.plaintext) === incomingText &&
        sameAuthor(m.author ?? me, incomingAuthor);
      const cid = frame.data.client_id;
      const byId = prev.messages.find((m) => m.id === frame.data.message_id);
      const existing = cid
        ? prev.messages.find((m) => m.role === "user" && m.content?.client_id === cid) ?? byId
        : byId ??
          prev.messages.find((m) => m.role === "user" && !isUnconfirmed(m) && m.turn_index === frame.data.turn_index) ??
          prev.messages.filter((m) => m.role === "user").slice(-RECENT_USER_ROWS).reverse().find(sameText);
      if (existing) {
        const echoed: Message = {
          ...existing,
          id: frame.data.message_id,
          // Take the incoming ordinal: the transcript's composite index
          // is the durable one, so the row sorts where a reload puts it.
          turn_index: frame.data.turn_index,
          plaintext: frame.data.plaintext,
          // A transcript-sourced session's durable row carries no user
          // beyond the runner's own login, so this frame is the only
          // chance to say who actually typed it — keep it if we already
          // had it (an optimistic send knows its own author) and the
          // frame is silent, but let the frame win otherwise.
          author: frame.data.author ?? existing.author ?? null,
          ...(frame.data.record
            ? { content: { ...existing.content, record: frame.data.record } }
            : {}),
          ...(frame.data.automatic ? { automatic: true } : {}),
          // The agent read it, so a pending or unconfirmed row is sent.
          status: "complete" as const,
          error_detail: null,
        };
        return { ...prev, messages: placeByOrdinal(prev.messages.filter((m) => m !== existing), echoed) };
      }
      const nowIso = new Date().toISOString();
      const user: Message = {
        id: frame.data.message_id,
        turn_index: frame.data.turn_index,
        role: "user",
        // `client_id` (when the caller has one — an HTTP send) lets
        // `QueuedRows.hideClientIds` recognise the server's queued-turn
        // projection as THIS row rather than a duplicate.
        content: {
          text: frame.data.plaintext,
          ...(frame.data.client_id ? { client_id: frame.data.client_id } : {}),
          ...(frame.data.record ? { record: frame.data.record } : {}),
        },
        plaintext: frame.data.plaintext,
        status: "complete",
        error_detail: null,
        started_at: null,
        completed_at: null,
        created_at: nowIso,
        author: frame.data.author ?? null,
        ...(frame.data.automatic ? { automatic: true } : {}),
      };
      return { ...prev, messages: placeByOrdinal(prev.messages, user) };
    }

    case "chat.live_text": {
      // Upsert, whole: a watcher that missed an update still shows all of it, and
      // `withoutFinishedLive` drops it once the stored reply is here.
      const { message_id, text } = frame.data;
      if (prev.messages.some((m) => m.id === message_id)) {
        return {
          ...prev,
          messages: prev.messages.map((m) =>
            m.id === message_id ? { ...m, plaintext: text, status: "streaming" as const } : m),
        };
      }
      const nowIso = new Date().toISOString();
      const live: Message = {
        id: message_id,
        turn_index: Number.MAX_SAFE_INTEGER,
        role: "assistant",
        content: {},
        plaintext: text,
        status: "streaming",
        error_detail: null,
        started_at: nowIso,
        completed_at: null,
        created_at: nowIso,
      };
      return { ...prev, messages: [...prev.messages, live] };
    }

    case "chat.delta":
      return {
        ...prev,
        messages: prev.messages.map((m) =>
          m.id === frame.data.message_id
            ? { ...m, plaintext: m.plaintext + frame.data.text }
            : m,
        ),
      };

    case "chat.stream_complete":
      return {
        ...prev,
        messages: prev.messages.map((m) =>
          m.id === frame.data.message_id
            ? {
                ...m,
                plaintext: frame.data.plaintext,
                status: "complete" as const,
                ...(frame.data.api_error || frame.data.usage
                  ? { content: { ...m.content,
                                 ...(frame.data.api_error ? { api_error: frame.data.api_error } : {}),
                                 ...(frame.data.signed_out ? { signed_out: true } : {}),
                                 ...(frame.data.usage ? { usage: frame.data.usage } : {}) } }
                  : {}),
              }
            : m,
        ),
      };

    case "chat.sent_back":
      return {
        ...prev,
        messages: prev.messages.map((m) =>
          m.id === frame.data.message_id
            ? { ...m, content: { ...m.content, sent_back: frame.data.check,
                                 ...(frame.data.by ? { sent_back_by: frame.data.by } : {}) } }
            : m,
        ),
      };

    case "chat.stream_error":
      // A stop-driven cancellation arrives as `chat.stream_error` with
      // detail "cancelled"; `chat.stream_cancelled` (below) is the server's
      // frame for a stream it abandoned part-way.
      return {
        ...prev,
        messages: prev.messages.map((m) =>
          m.id === frame.data.message_id
            ? {
                ...m,
                status: "error" as const,
                error_detail: frame.data.detail,
              }
            : m,
        ),
      };

    case "chat.stream_cancelled":
      return {
        ...prev,
        messages: prev.messages.map((m) =>
          m.id === frame.data.message_id
            ? {
                ...m,
                status: "error" as const,
                error_detail: `cancelled (partial: ${frame.data.partial_len} chars)`,
              }
            : m,
        ),
      };

    case "chat.tool_use":
    case "chat.tool_result": {
      // Tool rows are real Message rows on the server; these frames are the
      // same row arriving live. Upsert by id so a re-delivery (reconnect
      // catch-up, a retried post) updates in place instead of doubling the
      // row — and so a tool_result that lands twice can't orphan its pair.
      const role = frame.event === "chat.tool_use" ? "tool_use" : "tool_result";
      const block = frame.data.block ?? {};
      const plaintext = typeof block.text === "string" ? block.text : "";
      const id = frame.data.tool_message_id;
      // Reconcile on the CORRELATION key, not the message id. The same tool call
      // arrives twice by design: once live from a hook (no ordinal, id `seq:-1`)
      // and once durably from the transcript (ordinal-keyed, a real id). They
      // share only `tool_use_id` / `id` in content, so matching on that is what
      // makes the live row a placeholder the durable row REPLACES rather than a
      // duplicate that sits beside it forever.
      const correlation =
        role === "tool_use"
          ? (block.id as string | undefined)
          : (block.tool_use_id as string | undefined);
      // A live row has no ordinal (turn_index -1), and an older server names
      // every one of them `seq:-1` — so its message id says nothing about which
      // call it is. Matching on it made each new live call rewrite the first
      // row still carrying that id, in place: a "running" tool rendered above
      // the previous reply instead of at the bottom.
      const live = frame.data.turn_index == null || frame.data.turn_index < 0;
      const existing = prev.messages.find(
        (m) =>
          (m.id === id && m.role === role && !(live && id === "seq:-1")) ||
          (m.role === role &&
            correlation !== undefined &&
            correlation !== "" &&
            (m.content as Record<string, unknown>)?.[
              role === "tool_use" ? "id" : "tool_use_id"
            ] === correlation),
      );
      if (existing) {
        // Adopt the incoming id and ordinal: a durable row superseding a live
        // placeholder must take over its identity, or the next update keys on a
        // `seq:-1` that no longer means anything.
        return {
          ...prev,
          messages: prev.messages.map((m) =>
            m === existing
              ? {
                  ...m,
                  // ...but a late live frame for a row already settled must
                  // not hand it back a placeholder's identity or ordinal.
                  id: live ? m.id : id,
                  turn_index: live ? m.turn_index : frame.data.turn_index!,
                  content: block,
                  plaintext,
                  ...(role === "tool_result" && "app" in frame.data && frame.data.app
                    ? { app: frame.data.app }
                    : {}),
                  ...(role === "tool_result" && "secret_request" in frame.data && frame.data.secret_request
                    ? { secret_request: frame.data.secret_request }
                    : {}),
                }
              : m,
          ),
        };
      }
      const nowIso = new Date().toISOString();
      const message: Message = {
        id,
        // Fall back to appending after the newest row when the server didn't
        // send an ordinal — order still holds, since frames arrive in order.
        turn_index: live
          ? (prev.messages[prev.messages.length - 1]?.turn_index ?? 0) + 1
          : frame.data.turn_index!,
        role,
        content: block,
        plaintext,
        ...(role === "tool_result" && "app" in frame.data && frame.data.app
          ? { app: frame.data.app }
          : {}),
        ...(role === "tool_result" && "secret_request" in frame.data && frame.data.secret_request
          ? { secret_request: frame.data.secret_request }
          : {}),
        status: block.is_error === true ? "error" : "complete",
        error_detail: null,
        started_at: nowIso,
        completed_at: nowIso,
        created_at: nowIso,
      };
      return { ...prev, messages: [...prev.messages, message] };
    }

    case "draft.updated": {
      const incoming = frame.data as Draft;
      // If we're the current editor, keep our local body — the server
      // echo is stale relative to keystrokes that happened since the
      // debounced send. Only accept metadata (version, last_editor, etc).
      // This frame now only ever carries MY OWN draft (everyone else's live
      // typing arrives as `draft.typing` instead), so `author_id` — the
      // draft's actual owner — is the reliable field to compare; fall back to
      // `last_editor` for a server that doesn't send it yet.
      if (
        prev.active_draft &&
        (incoming.author_id ?? incoming.last_editor) === prev.current_user_id
      ) {
        return {
          ...prev,
          active_draft: {
            ...prev.active_draft,
            version: incoming.version,
            last_editor: incoming.last_editor,
            last_edit_at: incoming.last_edit_at,
            // The server's CURRENT visibility, even while the body itself is
            // kept local — `useSessionSocket`'s drift check compares against
            // this field, and it must reflect what the server actually has,
            // not a value frozen at whatever it was when this draft first
            // loaded. `?? prev.active_draft.visibility` only for an older
            // server that omits the field.
            visibility: incoming.visibility ?? prev.active_draft.visibility,
          },
        };
      }
      return { ...prev, active_draft: incoming };
    }

    case "draft.typing": {
      // Someone else's box, live. Keyed by author; an empty body means they
      // sent, discarded or cleared it — UNLESS `typing` is true, which means
      // the words are simply withheld (typing/hidden visibility) while the
      // person is still mid-thought, so the row is kept rather than removed.
      const rest = (prev.peer_drafts ?? []).filter((d) => d.author.id !== frame.data.author.id);
      const keep = frame.data.body !== "" || frame.data.typing === true;
      return { ...prev, peer_drafts: keep ? [...rest, frame.data] : rest };
    }

    case "session.queued":
      // Wholesale, like session.turn_status: a client that just connected has
      // no correct prior to merge a delta into.
      return { ...prev, queued: frame.data.queued, cancelled: frame.data.cancelled ?? prev.cancelled };

    case "draft.committed": {
      // Every one of the author's sockets hears this. The draft is spent in
      // all of them: the server starts a new empty one, and leaving the sent
      // text in a box lets Enter send the same turn again.
      const clearedDraft = prev.active_draft ? { ...prev.active_draft, body: "" } : prev.active_draft;
      const cid = frame.data.client_id;
      // The tab that sent it shows its line already (a pending row stamped
      // with this client_id, see `withPendingSend`): confirm it.
      if (cid && prev.messages.some((m) => m.content?.client_id === cid)) {
        return { ...markSendDelivered(prev, cid, frame.data.user_message_id), active_draft: clearedDraft };
      }
      // Another tab of the same author: it never held the words (its own box
      // may say anything, or nothing), so it adds no row. The line arrives
      // with the transcript's echo like anyone else's.
      if (cid) return { ...prev, active_draft: clearedDraft };
      // A send with no client id (a server that predates it): the only copy
      // of the words is the draft being cleared, so show it from there.
      const prevDraftBody = prev.active_draft?.body ?? "";
      if (!prevDraftBody.trim()) return { ...prev, active_draft: clearedDraft };
      const maxTurnIndex = prev.messages.reduce(
        (acc, msg) => Math.max(acc, msg.turn_index),
        0,
      );
      const nowIso = new Date().toISOString();
      const userMessage: Message = {
        id: frame.data.user_message_id,
        turn_index: maxTurnIndex + 1,
        role: "user",
        content: { text: prevDraftBody },
        plaintext: prevDraftBody,
        status: "complete",
        error_detail: null,
        started_at: null,
        completed_at: nowIso,
        created_at: nowIso,
      };
      return {
        ...prev,
        active_draft: prev.active_draft
          ? { ...prev.active_draft, body: "" }
          : prev.active_draft,
        messages: [...prev.messages, userMessage],
      };
    }

    case "draft.discarded":
      if (prev.active_draft && prev.active_draft.id === frame.data.draft_id) {
        return {
          ...prev,
          active_draft: { ...prev.active_draft, body: "" },
        };
      }
      return prev;

    case "presence.joined": {
      const ids = new Set(prev.presence_user_ids);
      ids.add(frame.data.user_id);
      // Adopt the joiner into `participants` too. The presence ROW renders
      // participants filtered by presence, so an id with no matching
      // participant is invisible — which is what made a first-time joiner
      // unseeable by everyone already in the room until they reloaded.
      // `participant` is optional (an older server may not send it); without
      // it this degrades to exactly the previous behaviour rather than
      // inventing a nameless entry.
      const joined = frame.data.participant;
      const known = joined
        ? prev.participants.some((p) => p.user_id === joined.user_id)
        : true;
      return {
        ...prev,
        presence_user_ids: [...ids],
        participants:
          joined && !known ? [...prev.participants, joined] : prev.participants,
      };
    }

    case "presence.left":
      return {
        ...prev,
        presence_user_ids: prev.presence_user_ids.filter(
          (id) => id !== frame.data.user_id,
        ),
        // A closed tab is the retirement path for its typing row too — without
        // this a peer who left mid-keystroke leaves a stale "is typing" behind
        // with nothing left to clear it.
        peer_drafts: (prev.peer_drafts ?? []).filter((d) => d.author.id !== frame.data.user_id),
      };

    case "session.error": {
      // Side effects (setLastError, clear draft debounce) are handled
      // by the hook; the reducer only knows about the version-mismatch
      // recovery, which mutates active_draft.
      if (
        frame.data.code === "draft_version_mismatch" &&
        frame.data.detail &&
        typeof frame.data.detail === "object"
      ) {
        const detail = frame.data.detail as {
          current_version: number;
          current_body: string;
        };
        return prev.active_draft
          ? {
              ...prev,
              active_draft: {
                ...prev.active_draft,
                version: detail.current_version,
                body: detail.current_body,
              },
            }
          : prev;
      }
      return prev;
    }

    case "session.title_updated":
      // Pure reducer leaves this alone — the hook calls its optional
      // onTitleUpdated callback on receipt and short-circuits. Included
      // here so an exhaustive switch type-checks.
      return prev;

    default:
      return prev;
  }
}


// ---------------------------------------------------------------------------
// A send the SENDER is waiting to hear back about — every send, socket or HTTP,
// goes through these three.
//
// Your line goes on screen the moment you press send, as "pending", stamped
// with the send's client_id. It becomes "complete" on the server's receipt
// (`draft.committed` carrying that id), when an HTTP send or resend succeeds,
// or when the transcript echoes it back. If none of those happen it becomes
// "error", and the words stay on screen.
// ---------------------------------------------------------------------------

/** `messages` with `row` inserted where its ordinal puts it: before the first
 *  durable row numbered above it, else at the end. The live list is otherwise
 *  in arrival order, and a line echoed while the turn before it was still
 *  shipping its last rows belongs above those rows' successors, not below them —
 *  where a reload, which reads in ordinal order, puts it. A row still waiting
 *  for its echo has only a number this page made up, so it never decides. */
function placeByOrdinal(messages: Message[], row: Message): Message[] {
  const at = messages.findIndex((m) => !isUnconfirmed(m) && m.turn_index > row.turn_index);
  return at < 0 ? [...messages, row] : [...messages.slice(0, at), row, ...messages.slice(at)];
}

export function withPendingSend(
  prev: SessionState,
  { clientId, text }: { clientId: string; text: string },
): SessionState {
  // Once per send: a host that reports the same send twice gets one row.
  if (prev.messages.some((m) => m.content?.client_id === clientId)) return prev;
  const nowIso = new Date().toISOString();
  const row: Message = {
    id: `local:${clientId}`,
    turn_index: prev.messages.reduce((acc, m) => Math.max(acc, m.turn_index), 0) + 1,
    role: "user",
    content: { text, client_id: clientId },
    plaintext: text,
    status: "pending",
    error_detail: null,
    started_at: null,
    completed_at: null,
    created_at: nowIso,
  };
  return { ...prev, messages: [...prev.messages, row] };
}

function updateSend(prev: SessionState, clientId: string, patch: Partial<Message>): SessionState {
  let changed = false;
  const messages = prev.messages.map((m) => {
    if (m.content?.client_id !== clientId) return m;
    changed = true;
    return { ...m, ...patch };
  });
  return changed ? { ...prev, messages } : prev;
}

export function markSendDelivered(prev: SessionState, clientId: string, messageId?: string): SessionState {
  return updateSend(prev, clientId, {
    status: "complete",
    error_detail: null,
    completed_at: new Date().toISOString(),
    ...(messageId ? { id: messageId } : {}),
  });
}

export function markSendFailed(prev: SessionState, clientId: string, detail: string): SessionState {
  // Only a row still waiting can fail: a late failure must not overturn a
  // receipt or a transcript echo that already proved the send landed.
  const row = prev.messages.find((m) => m.content?.client_id === clientId);
  if (!row || row.status !== "pending") return prev;
  return updateSend(prev, clientId, { status: "error", error_detail: detail });
}

/** A send still pending, waiting for canopy to answer again: `why` shows under its words. */
export function markSendHeld(prev: SessionState, clientId: string, why: string): SessionState {
  const row = prev.messages.find((m) => m.content?.client_id === clientId);
  if (!row || row.status !== "pending" || row.error_detail === why) return prev;
  return updateSend(prev, clientId, { error_detail: why });
}

/** Your own sends the snapshot does not hold yet, carried across it.
 *
 *  A snapshot REPLACES the message list, and in a transcript-sourced session
 *  your line is not a server row until the agent has read it. That can be
 *  minutes if a turn is still running, since a session runs one turn at a
 *  time. So every reconnect in that window (a phone resuming, a flaky network)
 *  took the line off screen, and it came back only when the agent read it. It
 *  looked lost. A row is kept only while the snapshot lacks it: once the
 *  transcript echo is in the snapshot (same words among its recent user rows),
 *  the snapshot's copy wins.
 *
 *  Only a row still unconfirmed is carried. A row the transcript already echoed
 *  keeps its client_id but is a server row now, and a snapshot is only the TAIL:
 *  a long reply's tool rows push the line out of its window, and carrying it
 *  re-numbered it to the bottom, below the reply it started.
 *
 *  The snapshot's `queued` is the server's answer to "has it landed": it lists
 *  a send until its line is stored, including for a while after its turn ends
 *  (`send.queued_messages`), so where it is present an accepted send is carried
 *  only while it is listed. One the server has not accepted yet (pending) or
 *  refused (error) has no turn to list, and is always kept.
 *
 *  A snapshot row with a nonce is a different send unless the nonce matches, so
 *  only rows without one are compared by words (an echo the server could not
 *  attribute).
 */
function keepUnechoedSends(
  previous: Message[],
  snapshot: Message[],
  queued: QueuedMessage[] | undefined,
): Message[] {
  const waiting = queued ? new Set(queued.map((q) => q.client_id).filter(Boolean)) : null;
  const mine = previous.filter(
    (m) => m.role === "user" && typeof m.content?.client_id === "string" &&
      isUnconfirmed(m) &&
      // By id, or by the send's own nonce: a private conversation's copy is
      // sealed (no words to compare below) and sits at the transcript's ordinal.
      !snapshot.some((s) => s.id === m.id || s.content?.client_id === m.content.client_id) &&
      (waiting === null || m.status === "pending" || m.status === "error" ||
        waiting.has(m.content.client_id as string)),
  );
  if (mine.length === 0) return snapshot;
  // Compared as the live echo is (`comparableText`): the snapshot's copy of a
  // send with a file carries the runner's attachment note, so an exact match
  // missed it and carried the line to the bottom on every reconnect.
  const recent = new Set(
    snapshot.filter((m) => m.role === "user" && !m.content?.client_id).slice(-12)
      .map((m) => comparableText(m.plaintext)),
  );
  const carried = mine.filter((m) => !recent.has(comparableText(m.plaintext)));
  if (carried.length === 0) return snapshot;
  const top = snapshot.reduce((acc, m) => Math.max(acc, m.turn_index), 0);
  return [...snapshot, ...carried.map((m, i) => ({ ...m, turn_index: top + 1 + i }))];
}

/** Older history this tab had loaded, kept across a snapshot.
 *
 *  A snapshot is only the TAIL, and it replaces the list — so a reconnect threw
 *  away everything "Load all messages" had brought in. Rows below the
 *  snapshot's oldest (`oldest_loaded_turn_index`, else its lowest ordinal) are
 *  kept and merged in as a scroll-back page would be (`prependHistory`) — but
 *  only when what this tab holds reaches the snapshot (some row is in both).
 *  When it does not, so much happened while away that keeping the old rows
 *  would leave a hole in the middle, so they go, and the server holds more
 *  before the tail again.
 *
 *  `hasMoreBefore` follows the rows: the kept older rows' own answer when they
 *  are kept, `true` when they are dropped, else the snapshot's. Undefined when
 *  nothing says (a server that does not send `has_more_before`). */
function keepLoadedHistory(
  prev: SessionState,
  snapshot: SessionState,
  messages: Message[],
): { messages: Message[]; hasMoreBefore: boolean | undefined } {
  const fromServer = snapshot.has_more_before;
  if (snapshot.messages.length === 0) return { messages, hasMoreBefore: fromServer };
  const lowest =
    snapshot.oldest_loaded_turn_index ??
    snapshot.messages.reduce((acc, m) => Math.min(acc, m.turn_index), Infinity);
  const older = prev.messages.filter((m) => m.turn_index < lowest && m.turn_index >= 0 && !isUnconfirmed(m));
  if (older.length === 0) return { messages, hasMoreBefore: fromServer ?? prev.has_more_before };
  const ids = new Set(snapshot.messages.map((m) => m.id));
  if (!prev.messages.some((m) => ids.has(m.id))) return { messages, hasMoreBefore: true };
  return { messages: prependHistory(messages, older), hasMoreBefore: prev.has_more_before ?? fromServer };
}
