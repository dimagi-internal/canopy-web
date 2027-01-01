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

/** Two replies of more pieces than this, multiplied, are not compared: a chat must not wait. */
const MAX_CELLS = 1_000_000;
/** Comparisons a turn, from its end. */
const MAX_COMPARED = 5;

/** What a remainder may not hold, as it would read otherwise there, or not be drawn at all:
 *  a tag, a comment, a footnote, a link defined elsewhere, a quote. */
const NOT_ALONE = /<[^>]*>|<!--|\[\^|\]\[|^\s*(?:(?:[-*+]|\d+[.)])\s+)*>/m;
const DEFINITION = /^\s*\[[^\]]+\]:/m;
/** A later reply with these may hold the words and still not say them. */
const TAKEN_BACK = /~~|~\S(?:[^~\n]*\S)?~|<!--/;
const TAG = /<\/?[a-z][\w-]*(?:\s[^>]*)?\/?>/i;

const TABLE_RULE = /^\s*\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)*\|?\s*$/;
const UNDERLINE = /^\s*(?:=+|-+)$/;
const RULE = /^\s*([-*_])(?:\s*\1){2,}$/;
const FENCE = /^\s*(?:(?:[-*+>]|\d+[.)])\s+)*(`{3,}|~{3,})/;
const HEADING = /^ {0,3}(#{1,6})(?:\s|$)/;
/** A line all in bold heads what follows it, below every real heading. */
const BOLD_LINE = /^(\*\*|__)(?:(?!\1).)+\1:?$/;
const BOLD_LEVEL = 7;
const ITEM = /^\s*(?:[-*+]|(\d{1,9})[.)])(?:\s|$)/;
const LABEL = /[:：]$/;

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

interface Piece {
  text: string;
  /** Its own words after those of everything it stands under: equal only in the same place. */
  key: string;
  under: Piece | null;
  block: Block;
}
interface Block { kind: "heading" | "item" | "line" | "whole"; indent: string; pieces: Piece[]; item: Block | null }

const width = (indent: string) => indent.replaceAll("\t", "    ").length;
const startsBlock = (line: string) => !line || [HEADING, ITEM, FENCE, RULE, /^\s*>/, /\|/].some((re) => re.test(line));

/** `source` in the pieces that are compared, each with what it stands under: its heading, the
 *  line that leads in its list, table or code, the item it is part of. A piece is a sentence
 *  of a line, or a whole heading, code block or table. `odd`: this reading of the Markdown may
 *  not be the reader's. `renumbered`: a list draws other numbers than it was given. */
function read(source: string): { pieces: Piece[]; odd: boolean; renumbered: boolean } {
  const lines = source.replace(/[ \t\r]+$/gm, "").split("\n");
  const pieces: Piece[] = [];
  const headings: { level: number; piece: Piece }[] = [];
  const items: { block: Block; under: Piece | null; number: number | null }[] = [];
  let before = null as Block | null;
  let odd = false;
  let renumbered = false;

  const add = (kind: Block["kind"], text: string, item: Block | null, under: Piece | null) => {
    const indent = /^\s*/.exec(text)![0];
    const block: Block = { kind, indent, pieces: [], item };
    const parts = kind === "item" || (kind === "line" && !text.includes("|")) ? sentencesOf(text) : [text];
    for (const part of parts) {
      const above = kind === "item" && block.pieces.length ? block.pieces[0] : under;
      const words = part.trim();
      block.pieces.push({ text: words, key: `${above?.key ?? ""}\0${kind}${indent}\0${words}`, under: above, block });
    }
    pieces.push(...block.pieces);
    return (before = block);
  };

  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    if (!line) continue;
    const from = i;
    const through = () => lines.slice(from, i + 1).join("\n");
    const touches = i > 0 && lines[i - 1] !== "";
    const deep = width(/^\s*/.exec(line)![0]);
    const heading = HEADING.exec(line)?.[1].length ?? (BOLD_LINE.test(line) ? BOLD_LEVEL : null);
    if (touches && UNDERLINE.test(line)) odd = true;
    if (heading !== null) {
      while (headings.length && headings.at(-1)!.level >= heading) headings.pop();
      items.length = 0;
      const block = add("heading", line, null, headings.at(-1)?.piece ?? null);
      headings.push({ level: heading, piece: block.pieces[0] });
      continue;
    }

    const fence = FENCE.exec(line)?.[1];
    const mark = fence || RULE.test(line) ? null : ITEM.exec(line);
    const isItem = mark !== null && (deep < 4 || items.length > 0);
    // A line right under an item is part of it, however little it is indented.
    const goesOn = touches && !startsBlock(line);
    if (goesOn && touches && /^\s*>/.test(lines[i - 1])) odd = true;
    let beside: (typeof items)[number] | undefined;
    while (items.length && !goesOn && width(items.at(-1)!.block.indent) >= deep) beside = items.pop();
    if (beside && width(beside.block.indent) !== deep) beside = undefined;
    const item = items.at(-1)?.block ?? null;
    const top = item?.pieces[0] ?? headings.at(-1)?.piece ?? null;
    const lead = before?.kind === "line" && before.item === item ? before.pieces.at(-1)! : null;

    if (isItem) {
      const number = mark[1] ? Number(mark[1]) : null;
      if (beside && beside.number !== null && number !== null && number !== beside.number + 1) renumbered = true;
      const under = beside ? beside.under : lead ?? top;
      items.push({ block: add("item", line, item, under), under, number });
    } else if (fence) {
      if (!line.trimStart().startsWith(fence)) odd = true;
      do i += 1;
      while (i < lines.length && !(lines[i].trim().startsWith(fence) && /^[`~]+$/.test(lines[i].trim())));
      add("whole", through(), item, lead ?? top);
    } else if (line.includes("|") && lines[i + 1]?.includes("-") && TABLE_RULE.test(lines[i + 1])) {
      while (lines[i + 1]) i += 1;
      add("whole", through(), item, lead ?? top);
    } else if (deep >= 4 && !item && !touches) {
      while (lines[i + 1] && /^(?: {4}|\t)/.test(lines[i + 1])) i += 1;
      add("whole", through(), item, lead ?? top);
    } else if (RULE.test(line)) {
      add("whole", line, item, top);
    } else {
      // A sentence, link or emphasis that runs over the line's end is one piece.
      while (!startsBlock(lines[i + 1] ?? "") && (!isClosed(through()) || (/^\s*\p{Ll}/u.test(lines[i + 1]) && !/[.!?:]$/.test(lines[i])))) i += 1;
      const text = through();
      const led = lead && (LABEL.test(lead.text) ? lead : LABEL.test(text) ? null : lead.under);
      add("line", text, item, led ?? top);
    }
  }
  return { pieces, odd, renumbered };
}

/** The pieces of `source`, in order: the whole of it, white space at a line's end aside. */
export const piecesOf = (source: string): string[] => read(source).pieces.map((p) => p.block.indent + p.text);

/** The pieces of `a` that `b` does not hold in the same order and place, each of `b`'s used
 *  once (longest common subsequence). */
function leftOf(a: Piece[], b: Piece[]): Set<Piece> {
  const ids = new Map<string, number>();
  const id = (p: Piece) => ids.get(p.key) ?? (ids.set(p.key, ids.size), ids.size - 1);
  const [x, y] = [a.map(id), b.map(id)];
  const row = y.length + 1;
  const best = new Uint32Array((x.length + 1) * row);
  for (let i = x.length - 1; i >= 0; i--) {
    for (let j = y.length - 1; j >= 0; j--) {
      best[i * row + j] = x[i] === y[j] ? best[(i + 1) * row + j + 1] + 1 : Math.max(best[(i + 1) * row + j], best[i * row + j + 1]);
    }
  }
  const left = new Set<Piece>();
  for (let i = 0, j = 0; i < x.length; ) {
    if (j < y.length && x[i] === y[j]) [i, j] = [i + 1, j + 1];
    else if (j < y.length && best[i * row + j + 1] >= best[(i + 1) * row + j]) j += 1;
    else left.add(a[i++]);
  }
  return left;
}

/** `left` as Markdown with all it stood under, in the source's order; null when that would
 *  not read as it did there. */
function shownAlone(pieces: Piece[], left: Set<Piece>): string | null {
  const wanted = new Set<Piece>();
  // Not `wanted`: an item's first piece is wanted with the others before what it stands under is.
  const climbed = new Set<Piece>();
  for (const piece of left) {
    for (let p: Piece | null = piece; p && !climbed.has(p); p = p.under) {
      climbed.add(p);
      // An item is one thought: all of it, or none.
      for (const q of p.block.kind === "item" ? p.block.pieces : [p]) wanted.add(q);
    }
  }
  // A numbered list counts on from its first item: those between two wanted ones are shown too.
  const lists: { key: string; number: number; items: Piece[] }[] = [];
  for (const p of pieces) {
    const number = p.block.kind === "item" && p.block.pieces[0] === p ? Number(ITEM.exec(p.text)?.[1] ?? NaN) : NaN;
    if (Number.isNaN(number)) continue;
    const key = `${p.under?.key ?? ""}\0${p.block.indent}`;
    const list = lists.findLast((l) => l.key === key);
    if (list && number === list.number + 1) {
      list.number = number;
      list.items.push(p);
    } else lists.push({ key, number, items: [p] });
  }
  for (const { items } of lists) {
    const from = items.findIndex((p) => wanted.has(p));
    const to = items.findLastIndex((p) => wanted.has(p));
    for (const p of from < 0 ? [] : items.slice(from, to)) for (const q of p.block.pieces) wanted.add(q);
  }
  const shown = pieces.filter((p) => wanted.has(p));
  const text = [...new Set(shown.map((p) => p.block))]
    .map((block) => block.indent + block.pieces.filter((p) => wanted.has(p)).map((p) => p.text).join(" "))
    .join("\n\n");
  const again = read(text);
  const same = again.pieces.length === shown.length && again.pieces.every((p, i) => p.key === shown[i].key);
  return same && !again.odd && !again.renumbered && !NOT_ALONE.test(text) ? text : null;
}

/** The Markdown only `earlier` has ("" for none), with what it stood under there; or null when
 *  both replies should stay. A piece is in `later` only as the very same source text in the
 *  same place: likeness would hide the one word, link or sign that differs. */
function compare(earlier: string, later: string): string | null {
  if ((earlier.match(/[\p{L}\p{N}]+/gu) ?? []).length < MIN_WORDS || later.length > earlier.length * MAX_GROWTH) return null;
  if (DEFINITION.test(earlier) || TAKEN_BACK.test(later) || TAG.test(later.replace(/`[^`\n]*`/g, ""))) return null;
  const [a, b] = [read(earlier), read(later)];
  if (a.odd || a.renumbered || b.odd || a.pieces.length * b.pieces.length > MAX_CELLS) return null;
  const left = leftOf(a.pieces, b.pieces);
  const size = (list: Iterable<Piece>) => [...list].reduce((sum, p) => sum + p.text.length, 0);
  if (size(left) > size(a.pieces) * (1 - MIN_REPEATED)) return null;
  return shownAlone(a.pieces, left);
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

/** A reply whose words are here: not one that ended in an error, nor a private conversation's
 *  row still locked, whose text is a placeholder. */
function replyOf(row: ChatRow): Message | null {
  if (row.kind !== "message" || row.message.role !== "assistant") return null;
  const { api_error, redacted } = row.message.content ?? {};
  return api_error || redacted || row.message.status === "error" ? null : row.message;
}

/** Is `row` the reply its check sent back: nothing stored between the two? */
function wasSentBack(row: ChatRow, next: ChatRow | undefined): boolean {
  const check = replyOf(row)?.content?.sent_back;
  if (typeof check !== "number") return false;
  const after = next && (next.kind === "tool_pair" ? next.use : next.message).turn_index;
  return typeof after !== "number" || after > check;
}

/** At most `MAX_COMPARED` comparisons, so a turn of hundreds stays fast: the rest stay as they are.
 *
 *  The rows in `body` (one turn's, so no person wrote in between) that a check sent back
 *  and a later, finished reply in sight says again: row key -> the Markdown only the
 *  row has, "" for none. */
export function replacedReplies(body: ChatRow[]): ReadonlyMap<string, string> {
  const out = new Map<string, string>();
  const inSight: Message[] = [];
  let compared = 0;
  for (let i = body.length - 1; i >= 0; i--) {
    const row = body[i];
    const reply = replyOf(row);
    if (!reply) continue;
    if (wasSentBack(row, body[i + 1]) && !mustStayVisible(row)) {
      let left: string | null = null;
      for (const later of inSight) {
        if (left !== null || compared === MAX_COMPARED) break;
        compared += 1;
        left = leftUnsaid(reply, later);
      }
      if (left !== null) {
        out.set(row.key, left);
        continue;
      }
    }
    if (!rowIsInFlight(row)) inSight.push(reply);
  }
  return out;
}
