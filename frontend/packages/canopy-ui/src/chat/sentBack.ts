import type { ChatRow } from "./pairToolMessages";
import type { Message } from "./protocol";
import { mustStayVisible, rowIsInFlight } from "./turnWork";

/**
 * Which replies of a turn a later one replaces.
 *
 * A check at the end of the turn can send a reply back to the agent, which then writes the
 * whole of it again with a few words changed: the reader gets the same report twice. The
 * server marks the reply that was sent back (`content.sent_back`,
 * `transcript_ingest._mark_sent_back`); this says when it may fold behind one line, and what only it
 * says, which is then shown beside the line: nothing folds away unsaid.
 */

/** A shorter reply is read at a glance: folding it saves nothing. */
const MIN_WORDS = 40;
/** A later reply longer than this many times the earlier one is more than its correction. */
const MAX_GROWTH = 2;
/** How much of a sentence one sentence of the later reply must hold to say it again. */
const SAME_SENTENCE = 0.7;
/** More sentences than this left unsaid, and the later reply does not replace the earlier. */
const MAX_LEFT = 2;

const NEGATION = /^(?:no|not|never|none|nothing|without|cannot|\p{L}+n't)$/u;

function wordsOf(text: string): string[] {
  return text.toLowerCase().replace(/’/g, "'").match(/[\p{L}\p{N}]+(?:'\p{L}+)?/gu) ?? [];
}

function sentencesOf(text: string): string[] {
  return text
    .split(/\n+|(?<=[.!?])\s+/)
    .map((s) => s.replace(/^\s*(?:[-*+>]|#+|\d+[.)])(?:\s+|$)/, "").trim())
    .filter((s) => wordsOf(s).length > 0);
}

/** Does `later` say `sentence` again? Most of its words, every number, and the same yes or no. */
function repeats(later: Set<string>, sentence: Set<string>): boolean {
  const said = [...sentence];
  if (said.some((w) => /\p{N}/u.test(w) && !later.has(w))) return false;
  if (said.some((w) => NEGATION.test(w)) !== [...later].some((w) => NEGATION.test(w))) return false;
  return said.filter((w) => later.has(w)).length >= said.length * SAME_SENTENCE;
}

/** The sentences only `earlier` has, or null when `later` is not that reply again. */
function leftUnsaid(earlier: string, later: string): string[] | null {
  const length = wordsOf(earlier).length;
  if (length < MIN_WORDS || wordsOf(later).length > length * MAX_GROWTH) return null;
  const again = sentencesOf(later).map((s) => new Set(wordsOf(s)));
  const left = sentencesOf(earlier).filter((s) => {
    const sentence = new Set(wordsOf(s));
    return !again.some((l) => repeats(l, sentence));
  });
  return left.length <= MAX_LEFT ? left : null;
}

/** A reply whose words are here: not the CLI's error notice, nor a private conversation's
 *  row still locked, whose text is a placeholder. */
function replyOf(row: ChatRow): Message | null {
  if (row.kind !== "message" || row.message.role !== "assistant") return null;
  const { api_error, redacted } = row.message.content ?? {};
  return api_error || redacted ? null : row.message;
}

/** Is `row` the reply its check sent back: nothing stored between the two? */
function wasSentBack(row: ChatRow, next: ChatRow | undefined): boolean {
  const check = replyOf(row)?.content?.sent_back;
  if (typeof check !== "number") return false;
  const after = next && (next.kind === "tool_pair" ? next.use : next.message).turn_index;
  return typeof after !== "number" || after > check;
}

/** The rows in `body` (one turn's, so no person wrote in between) that a check sent back
 *  and a later, finished reply in sight says again: row key -> what only the row says. */
export function replacedReplies(body: ChatRow[]): ReadonlyMap<string, string[]> {
  const out = new Map<string, string[]>();
  const inSight: string[] = [];
  for (let i = body.length - 1; i >= 0; i--) {
    const row = body[i];
    const reply = replyOf(row);
    if (!reply) continue;
    if (wasSentBack(row, body[i + 1]) && !mustStayVisible(row)) {
      const left = inSight.map((later) => leftUnsaid(reply.plaintext, later)).find((l) => l !== null);
      if (left) {
        out.set(row.key, left);
        continue;
      }
    }
    if (!rowIsInFlight(row)) inSight.push(reply.plaintext);
  }
  return out;
}
