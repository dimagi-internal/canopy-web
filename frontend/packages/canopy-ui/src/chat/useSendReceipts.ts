import { useCallback, useRef, type Dispatch, type MutableRefObject, type SetStateAction } from "react";

import { jittered } from "../jitter";
import type { SessionState, WsEvent } from "./protocol";
import { markSendDelivered, markSendFailed, markSendHeld, withPendingSend } from "./sessionReducer";
import type { DraftSync } from "./useDraftSync";

/** How long a socket send may go without the server's receipt before the page
 *  resends it over HTTP. Short on purpose: the receipt normally arrives within
 *  a round trip, and a missing one means the socket is dead (a phone resuming
 *  from the background can hold one that still reads OPEN). */
const SEND_RECEIPT_TIMEOUT_MS = 4_000;
const NOT_SENT =
  "Not sent: the connection dropped before canopy got it. Your words are kept here, so copy them and send again.";
/** Shown on a message that waits for canopy to answer again. */
const HELD =
  "Canopy is updating, or your connection dropped. This message is kept and goes by itself once you are connected again.";
/** Between tries of a kept send; a reconnect tries at once. */
const RESEND_DELAYS_MS: readonly number[] = [2_000, 5_000, 10_000, 20_000];
/** How long one HTTP try may go unanswered before it counts as dropped. It is tried again
 *  under the same id, so one the server did get makes no second turn. */
const ANSWER_TIMEOUT_MS = 20_000;
/** How long a send is kept. A deploy is over well before this; a laptop opened the
 *  next morning must not send yesterday's message by surprise. */
export const HOLD_SEND_MS = 10 * 60_000;

/** Nothing answered, or what stands in front of canopy did because canopy was away. Any
 *  other answer is canopy's own, and is final. */
function connectionDropped(err: unknown): boolean {
  if (err === GIVEN_UP || err instanceof TypeError) return true; // how `fetch` reports a network failure
  const status = (err as { status?: unknown } | null)?.status;
  return typeof status === "number" && [408, 502, 503, 504].includes(status);
}

/** `signal` aborts when the try is given up (no answer in time, or the message was taken back). */
export type Post = (text: string, clientId: string, signal: AbortSignal) => Promise<unknown>;
interface KeptSend {
  clientId: string; text: string; since: number; post: Post;
  /** Told of a final refusal, with canopy's reason. */
  onRefused?: (detail: string) => void;
}

/** One try, given up with `GIVEN_UP` when nothing answers in `ms` or `giveUp` is aborted. */
const GIVEN_UP = Symbol("given up");
function tryOnce(kept: KeptSend, giveUp: AbortController, ms: number): Promise<unknown> {
  return new Promise((resolve, reject) => {
    const timer = window.setTimeout(() => giveUp.abort(), ms);
    giveUp.signal.addEventListener("abort", () => reject(GIVEN_UP));
    kept.post(kept.text, kept.clientId, giveUp.signal)
      .then(resolve, reject).finally(() => window.clearTimeout(timer));
  });
}

/** A send the server refused outright: it is not resent. */
export interface RefusedSend {
  code: string;
  text: string;
  clientId: string;
}

type Send = (frame: { action: string; data: unknown }) => boolean;

/**
 * A client-generated nonce for a send's `client_id` — exported so a host
 * driving its own HTTP send (the widget's opening message, before a socket
 * exists to send over; `ChatPage`'s `/share` command) can mint the SAME id
 * for both the REST body and the matching `noteLocalSend` call, which is what
 * lets `QueuedRows.hideClientIds` recognise the two as one send rather than
 * rendering it twice.
 */
export function newClientId(): string {
  // An idempotency nonce, not a secret — but it rides a request, so it comes
  // from the platform CSPRNG, never Math.random (CodeQL js/insecure-randomness).
  // randomUUID needs a secure context; getRandomValues does not.
  const c = (globalThis as {
    crypto?: { randomUUID?: () => string; getRandomValues?: (a: Uint8Array) => Uint8Array };
  }).crypto;
  if (c?.randomUUID) return c.randomUUID();
  if (c?.getRandomValues) {
    const bytes = c.getRandomValues(new Uint8Array(16));
    return `c${Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("")}`;
  }
  return `c${Date.now().toString(36)}${(clientIdCounter++).toString(36)}`;
}

let clientIdCounter = 0;

/**
 * Every send, for `useSessionSocket`, and what becomes of it. Each one goes
 * on screen at once as a pending row (`withPendingSend`) and ends either
 * delivered (`markSendDelivered`: the server's receipt, or the HTTP send
 * succeeding) or failed (`markSendFailed`, words kept) — never silently.
 *
 * Socket sends carry their text and a client id; without the server's receipt
 * in `SEND_RECEIPT_TIMEOUT_MS` (or when the socket closes) they are resent over
 * HTTP under the same id, so a late socket frame and the resend make one turn.
 *
 * An HTTP send that finds nobody there (a deploy, a dropped line) is kept, in order, and
 * tried again on every reconnect and on a timer for `HOLD_SEND_MS`, always under its first
 * id, so the server answers a repeat with the turn it already made. Until it has gone, the
 * person can take it back (`takeBack`).
 */
export function useSendReceipts({
  send,
  setState,
  stateRef,
  setAwaitingReply,
  setLastError,
  resendOverHttp,
  sendOverHttp,
  drafts,
  onRefusedRef,
}: {
  send: Send;
  stateRef: MutableRefObject<SessionState>;
  setState: Dispatch<SetStateAction<SessionState>>;
  setAwaitingReply: (v: boolean) => void;
  setLastError: (v: string | null) => void;
  resendOverHttp: MutableRefObject<Post | undefined>;
  sendOverHttp?: Post;
  drafts: DraftSync;
  /** Told of a send the server refused, with its reason's code and the words. */
  onRefusedRef: MutableRefObject<((refused: RefusedSend) => void) | undefined>;
}) {
  // Sends awaiting the server's receipt: client_id -> {text, since, timer, post}.
  const unconfirmedRef = useRef(new Map<string, {
    text: string; since: number; timer: number | null; post: Post | undefined;
  }>());
  // Sends on their way over HTTP, oldest first: one at a time, so they arrive in order.
  const keptRef = useRef<KeptSend[]>([]);
  const flushingRef = useRef(false);
  // The try under way, so taking its message back ends it.
  const tryRef = useRef<{ clientId: string; giveUp: AbortController } | null>(null);
  // Taken back here, though an earlier try may have reached canopy unseen.
  const takenBackRef = useRef(new Set<string>());
  const retryRef = useRef<{ timer: number | null; tries: number }>({ timer: null, tries: 0 });

  const flushKept = useCallback(async () => {
    if (flushingRef.current) return; // the loop below takes whatever was added
    const retry = retryRef.current;
    if (retry.timer != null) window.clearTimeout(retry.timer);
    retry.timer = null;
    flushingRef.current = true;
    const done = (kept: KeptSend) => {
      keptRef.current = keptRef.current.filter((k) => k !== kept);
    };
    const failed = (kept: KeptSend, why: string) => {
      done(kept);
      setAwaitingReply(false);
      setState((prev) => markSendFailed(prev, kept.clientId, why));
    };
    let away = false;
    while (!away && keptRef.current.length > 0) {
      const kept = keptRef.current[0];
      const left = kept.since + HOLD_SEND_MS - Date.now();
      if (left <= 0) {
        failed(kept, NOT_SENT);
        continue;
      }
      const giveUp = new AbortController();
      tryRef.current = { clientId: kept.clientId, giveUp };
      try {
        await tryOnce(kept, giveUp, Math.min(ANSWER_TIMEOUT_MS, left));
        done(kept);
        retry.tries = 0;
        // Not when its line already landed: then its reply may be over too.
        const waiting = stateRef.current.messages.find((m) => m.content?.client_id === kept.clientId);
        if (waiting?.status === "pending") setAwaitingReply(true);
        setState((prev) => markSendDelivered(prev, kept.clientId));
      } catch (err) {
        if (!keptRef.current.includes(kept)) continue; // taken back, or its receipt came
        if (!connectionDropped(err)) {
          const said = err instanceof Error ? err.message : "";
          const why = kept.onRefused ? said || "the message could not be sent"
            : (err as { status?: unknown } | null)?.status ? said : "";
          failed(kept, why ? `Not sent: ${why}` : NOT_SENT);
          kept.onRefused?.(why);
          continue;
        }
        // Its time may have run out while it hung: then the top of the loop ends it.
        away = Date.now() - kept.since < HOLD_SEND_MS;
      } finally {
        tryRef.current = null;
      }
    }
    flushingRef.current = false;
    if (keptRef.current.length === 0) return;
    setAwaitingReply(false);
    const ids = keptRef.current.map((k) => k.clientId);
    setState((prev) => ids.reduce((acc, id) => markSendHeld(acc, id, HELD), prev));
    const delay = RESEND_DELAYS_MS[Math.min(retry.tries, RESEND_DELAYS_MS.length - 1)];
    retry.tries += 1;
    const left = Math.max(0, keptRef.current[0].since + HOLD_SEND_MS - Date.now()); // the oldest one's time
    retry.timer = window.setTimeout(() => void flushKept(), Math.min(jittered(delay), left));
  }, [setAwaitingReply, setState, stateRef]);

  const keep = useCallback((send: KeptSend) => {
    keptRef.current.push(send);
    void flushKept();
  }, [flushKept]);

  /** Take back a message that has not gone: it leaves the screen and is not sent. */
  const takeBack = useCallback((clientId: string) => {
    if (!keptRef.current.some((k) => k.clientId === clientId)) return; // gone meanwhile
    keptRef.current = keptRef.current.filter((k) => k.clientId !== clientId);
    if (tryRef.current?.clientId === clientId) tryRef.current.giveUp.abort();
    takenBackRef.current.add(clientId);
    if (keptRef.current.length === 0) setAwaitingReply(false);
    setState((prev) => ({
      ...prev, messages: prev.messages.filter((m) => !(m.role === "user" && m.content?.client_id === clientId)),
    }));
  }, [setAwaitingReply, setState]);

  // A send that got no receipt: resend it over HTTP under the same client_id,
  // or, with no HTTP route, say plainly that it did not go.
  const rescueSend = useCallback((clientId: string) => {
    const entry = unconfirmedRef.current.get(clientId);
    if (!entry) return; // the receipt got here first
    if (entry.timer != null) window.clearTimeout(entry.timer);
    unconfirmedRef.current.delete(clientId);
    if (!entry.post) {
      setAwaitingReply(false);
      setState((prev) => markSendFailed(prev, clientId, NOT_SENT));
      return;
    }
    keep({ clientId, text: entry.text, since: entry.since, post: entry.post });
  }, [keep, setAwaitingReply, setState]);

  /** The server's receipt for one of OUR sends: stop waiting on it. */
  const handleFrame = useCallback((frame: WsEvent) => {
    if (frame.event === "draft.committed" && frame.data.client_id) {
      const entry = unconfirmedRef.current.get(frame.data.client_id);
      if (entry?.timer != null) window.clearTimeout(entry.timer);
      unconfirmedRef.current.delete(frame.data.client_id);
      const received = frame.data.client_id;
      keptRef.current = keptRef.current.filter((k) => k.clientId !== received);
    }
    // Connected again: what was kept goes now.
    if (frame.event === "session.state") {
      retryRef.current.tries = 0;
      void flushKept();
    }
    // The server refused this send and says why: final, so it is not resent.
    const refused = frame.event === "session.error"
      ? (frame.data.detail as { client_id?: string } | undefined)?.client_id : undefined;
    const entry = refused ? unconfirmedRef.current.get(refused) : undefined;
    if (refused && entry && frame.event === "session.error") {
      if (entry.timer != null) window.clearTimeout(entry.timer);
      unconfirmedRef.current.delete(refused);
      const why = frame.data.message;
      setState((prev) => markSendFailed(prev, refused, why ? `Not sent: ${why}` : NOT_SENT));
      onRefusedRef.current?.({ code: frame.data.code, text: entry.text, clientId: refused });
    }
  }, [flushKept, onRefusedRef, setState]);

  /** The socket closed: a send still waiting for its receipt will not get one on it. */
  const rescueAll = useCallback(() => {
    for (const clientId of [...unconfirmedRef.current.keys()]) rescueSend(clientId);
  }, [rescueSend]);

  const { takeBody } = drafts;
  const sendChat = useCallback((text?: string) => {
    const body = takeBody(text);
    if (!body) return;
    const clientId = newClientId();
    setAwaitingReply(true);
    setState((prev) => withPendingSend(prev, { clientId, text: body }));
    unconfirmedRef.current.set(clientId, {
      text: body, since: Date.now(), timer: null, post: resendOverHttp.current,
    });
    // Behind one that is still kept: over the socket it would arrive first.
    if (keptRef.current.length > 0 && resendOverHttp.current) {
      rescueSend(clientId);
      return;
    }
    const sent = send({ action: "chat.send", data: { client_id: clientId, text: body } });
    if (!sent) {
      rescueSend(clientId);
      return;
    }
    const entry = unconfirmedRef.current.get(clientId);
    if (entry) entry.timer = window.setTimeout(() => rescueSend(clientId), SEND_RECEIPT_TIMEOUT_MS);
  }, [takeBody, send, rescueSend, resendOverHttp, setAwaitingReply, setState]);

  /** A send the HOST already made over HTTP: shown, as delivered, and a reply
   *  awaited. The transcript's echo later adopts the row (by client id, else by
   *  its words), so it never shows twice. */
  const noteLocalSend = useCallback((text: string, clientId?: string) => {
    setAwaitingReply(true);
    const body = text.trim();
    if (!body) return;
    const cid = clientId ?? newClientId();
    setState((prev) => markSendDelivered(withPendingSend(prev, { clientId: cid, text: body }), cid));
  }, [setAwaitingReply, setState]);

  // A read-only principal's send: over HTTP, pending until it answers.
  const { localDraft, clearLocalDraft, restoreFailedLocalDraft } = drafts;
  const sendChatOverHttp = useCallback((text?: string) => {
    const body = (text ?? localDraft?.body ?? "").trim();
    if (!body || !sendOverHttp) return;
    // ONE id for both halves of this send — the pending row and the REST body —
    // so the server's queued-turn projection and this row compare equal.
    const clientId = newClientId();
    setAwaitingReply(true);
    setState((prev) => withPendingSend(prev, { clientId, text: body }));
    clearLocalDraft();
    // Behind any still on its way, so they arrive in the order they were written.
    keep({
      clientId, text: body, since: Date.now(), post: sendOverHttp,
      onRefused: (detail) => {
        setLastError(detail);
        // Put the words back in the box too, unless something newer is there.
        restoreFailedLocalDraft(body);
      },
    });
  }, [localDraft, sendOverHttp, keep, clearLocalDraft, restoreFailedLocalDraft, setAwaitingReply, setLastError, setState]);

  return { sendChat, sendChatOverHttp, noteLocalSend, handleFrame, rescueAll, takeBack, takenBackRef };
}
