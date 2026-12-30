import type { ChatRow } from "./pairToolMessages";
import type { Message } from "./protocol";
import { mustStayVisible, rowIsInFlight } from "./turnWork";

/**
 * Which replies of a turn a later one replaces.
 *
 * A check at the end of the turn can send a reply back to the agent, which then writes the
 * whole of it again with a few words changed: the reader gets the same report twice. The
 * server marks the reply that was sent back (`content.sent_back`,
 * `transcript_ingest._mark_sent_back`); this says when it may fold behind one line.
 */

/** How much of the earlier reply the later one must hold, by length and by words, to be
 *  that reply again rather than an addition to it or an answer about something else. In 18
 *  replies sent back and rewritten, the shortest rewrite was 0.78 as long and the loosest kept 0.78 of
 *  the words; unrelated replies of one turn rarely share half. */
const SAME_REPLY = 0.6;

function words(text: string): Set<string> {
  return new Set(text.toLowerCase().match(/[\p{L}\p{N}]+/gu) ?? []);
}

function isSameReplyAgain(earlier: string, later: string): boolean {
  if (later.length < earlier.length * SAME_REPLY) return false;
  const said = words(earlier);
  const again = words(later);
  const kept = [...said].filter((w) => again.has(w)).length;
  return said.size > 0 && kept >= said.size * SAME_REPLY;
}

function replyOf(row: ChatRow): Message | null {
  if (row.kind !== "message" || row.message.role !== "assistant") return null;
  return row.message.content?.api_error ? null : row.message;
}

/** The keys of the rows in `body` (one turn's, so no person wrote in between) that a check
 *  sent back and a later, finished reply of the turn says again. */
export function replacedReplies(body: ChatRow[]): ReadonlySet<string> {
  const out = new Set<string>();
  body.forEach((row, i) => {
    const reply = replyOf(row);
    if (reply?.content?.sent_back !== true || mustStayVisible(row)) return;
    const replaced = body.slice(i + 1).some((next) => {
      const later = replyOf(next);
      return later !== null && !rowIsInFlight(next) && isSameReplyAgain(reply.plaintext, later.plaintext);
    });
    if (replaced) out.add(row.key);
  });
  return out;
}
