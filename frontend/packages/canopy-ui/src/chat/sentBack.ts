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
/** How much of the earlier reply, by length, the later one must hold word for word. */
const MIN_REPEATED = 2 / 3;
/** A shorter piece says too little by itself ("No.", "Dr.", "1."), so it stays with the next. */
const MIN_PIECE = 20;

/** Source Markdown may draw nothing for: a link's definition, a comment, a tag. */
const UNDRAWN = /^\s*\[[^\]]+\]:|<[^>]*>|<!--/m;

const flat = (text: string) => text.replace(/\s+/g, " ").trim();
const TABLE_RULE = /^\s*\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)*\|?\s*$/;

/** Is no link, code or emphasis still open at the end of `text`? */
function isClosed(text: string): boolean {
  const count = (re: RegExp) => (text.match(re) ?? []).length;
  return (
    count(/\[/g) === count(/\]/g) && count(/\(/g) === count(/\)/g) && count(/</g) === count(/>/g) &&
    [/`/g, /~~/g, /_/g, /(?<!^\s*)\*/g].every((re) => count(re) % 2 === 0)
  );
}

function sentencesOf(line: string): string[] {
  const out: string[] = [];
  let from = 0;
  for (const end of line.matchAll(/[.!?؟।]+(?=\s+[^\s\p{Ll}\p{N}])|[。！？]+/gu)) {
    const to = end.index + end[0].length;
    const piece = line.slice(from, to);
    if (piece.trim().length < MIN_PIECE || !isClosed(piece)) continue;
    out.push(piece);
    from = to;
  }
  return [...out, line.slice(from)].filter((s) => s.trim());
}

/** `source` in the pieces that are compared: a sentence of a prose line, else a whole line;
 *  a code block and a table are one piece each, as neither reads in part. When in doubt a
 *  bigger piece. Together they are the whole source, white space aside. */
export function piecesOf(source: string): string[] {
  const lines = source.split("\n");
  const out: string[] = [];
  for (let i = 0; i < lines.length; i++) {
    const from = i;
    const fence = /^\s*(?:(?:[-*+>]|\d+[.)])\s+)*(`{3,}|~{3,})/.exec(lines[i])?.[1];
    if (fence) {
      do i += 1;
      while (i < lines.length && !(lines[i].trim().startsWith(fence) && /^[`~]+$/.test(lines[i].trim())));
      out.push(lines.slice(from, i + 1).join("\n"));
    } else if (lines[i].includes("|") && lines[i + 1]?.includes("-") && TABLE_RULE.test(lines[i + 1])) {
      while (i + 1 < lines.length && lines[i + 1].trim()) i += 1;
      out.push(lines.slice(from, i + 1).join("\n"));
    } else if (/^(?: {4}|\t)/.test(lines[i]) || lines[i].includes("|")) {
      if (lines[i].trim()) out.push(lines[i]);
    } else {
      out.push(...sentencesOf(lines[i]));
    }
  }
  return out;
}

/** The Markdown only `earlier` has ("" for none), or null when too little of it stands in
 *  `later`. A piece is there only as the very same source text: likeness would hide the one
 *  word, link or sign that differs. */
function compare(earlier: string, later: string): string | null {
  if ((earlier.match(/[\p{L}\p{N}]+/gu) ?? []).length < MIN_WORDS || later.length > earlier.length * MAX_GROWTH) return null;
  const there = new Set(piecesOf(later).map(flat));
  const pieces = piecesOf(earlier);
  const left = pieces.filter((p) => !there.has(flat(p)));
  const size = (list: string[]) => list.reduce((sum, p) => sum + flat(p).length, 0);
  if (size(left) > size(pieces) * (1 - MIN_REPEATED)) return null;
  if (left.some((p) => UNDRAWN.test(p))) return null;
  // Apart, so a line that stood in a paragraph is not drawn as part of its new neighbour.
  return left.map((p) => (p.includes("\n") ? p : p.trim())).join("\n\n");
}

/** Each pair's answer, kept while its messages are: a chat is redrawn on every frame. */
const compared = new WeakMap<Message, WeakMap<Message, { left: string | null }>>();

function leftUnsaid(earlier: Message, later: Message): string | null {
  const known = compared.get(earlier) ?? new WeakMap<Message, { left: string | null }>();
  compared.set(earlier, known);
  const answer = known.get(later) ?? { left: compare(earlier.plaintext, later.plaintext) };
  known.set(later, answer);
  return answer.left;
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
 *  and a later, finished reply in sight says again: row key -> the Markdown only the
 *  row has, "" for none. */
export function replacedReplies(body: ChatRow[]): ReadonlyMap<string, string> {
  const out = new Map<string, string>();
  const inSight: Message[] = [];
  for (let i = body.length - 1; i >= 0; i--) {
    const row = body[i];
    const reply = replyOf(row);
    if (!reply) continue;
    if (wasSentBack(row, body[i + 1]) && !mustStayVisible(row)) {
      const left = inSight.map((later) => leftUnsaid(reply, later)).find((l) => l !== null);
      if (left !== undefined && left !== null) {
        out.set(row.key, left);
        continue;
      }
    }
    if (!rowIsInFlight(row)) inSight.push(reply);
  }
  return out;
}
