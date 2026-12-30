// @vitest-environment jsdom
import { cleanup, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import type { Message } from "./protocol";
import { fromAgui } from "./agui";
import { piecesOf, replacedReplies } from "./sentBack";
import { sessionReducer } from "./sessionReducer";
import { Panel, makeCall, makeMessage, makeState, makeTurnStatus } from "./testing";

afterEach(cleanup);

/** A turn-end check sent a reply back and the agent wrote it again: the chat shows one report,
 *  the earlier one behind a line. */

const REPORT =
  "The garden export is finished. It covers forty beds and every watering rota since March, with the names of the people who drew each one up. " +
  "The spreadsheet opens in the shared folder, with one sheet for each part of the garden. Two beds still lack a soil reading, so their rows are marked empty.";
const CORRECTED = REPORT.replace("in the shared folder", "at https://example.com/garden") + " Priya can fill them in.";
/** Where the check's record stands: directly after the reply it sent back. */
const CHECK = 0.5;

const ask = () => makeMessage({ role: "user", plaintext: "export the garden data" });
const sentBack = (text = REPORT) => {
  const m = makeMessage({ plaintext: text });
  return { ...m, content: { sent_back: m.turn_index + CHECK } };
};
const say = (plaintext: string, over: Partial<Message> = {}) => makeMessage({ plaintext, ...over });

function show(messages: Message[], live = false) {
  render(<Panel state={makeState({
    messages, turn_status: makeTurnStatus(live ? { state: "working" } : { state: "done", settled: true }),
  })} />);
}
const folds = () => screen.queryAllByTestId("sent-back-fold");

describe("a reply a check sent back", () => {
  it("folds behind one line once the corrected reply follows, and stays readable there", () => {
    show([ask(), sentBack(), say(CORRECTED)]);
    expect(folds()).toHaveLength(1);
    const fold = folds()[0] as HTMLDetailsElement;
    expect(fold.open).toBe(false);
    expect(within(fold).getByTestId("sent-back-line").textContent).toBe("Earlier version of this reply, corrected below");
    expect(fold.textContent).toContain("in the shared folder");
    expect(fold.textContent).not.toContain("Priya can fill them in");
    expect(screen.getByText(/Priya can fill them in/)).toBeTruthy();
  });

  it("folds when the agent worked between the two, outside the finished turn's work", () => {
    show([ask(), ...makeCall("Bash"), sentBack(), ...makeCall("Bash"), say(CORRECTED)]);
    expect(folds()).toHaveLength(1);
    expect(within(screen.getByTestId("turn-fold")).queryByTestId("sent-back-fold")).toBeNull();
  });

  it("folds every version but the last when it was sent back twice", () => {
    show([ask(), sentBack(), sentBack(CORRECTED), say(`${CORRECTED} The rota is attached.`)]);
    expect(folds()).toHaveLength(2);
  });

  it("stays folded when a one-line note follows the corrected reply", () => {
    show([ask(), sentBack(), say(CORRECTED), say("The board is up to date.")]);
    expect(folds()).toHaveLength(1);
  });

  it.each<[string, () => Message[]]>([
    ["nothing follows it", () => [ask(), sentBack()]],
    ["only a one-line addition follows", () => [ask(), sentBack(), say("The spreadsheet is at https://example.com/garden.")]],
    ["the later reply is about something else", () => [ask(), sentBack(), say(
      "Merged now, and deployed about five minutes ago. Nothing new appeared among reported errors, " +
      "so this change looks healthy. Tomorrow morning another check runs automatically and writes here if anything breaks.")]],
    ["a person wrote in between", () => [ask(), sentBack(), makeMessage({ role: "user", plaintext: "and the shed?" }), say(CORRECTED)]],
    ["a row stored later stands between it and the check", () => {
      const old = sentBack();
      const between = say("Working on the soil readings.");
      return [ask(), { ...old, content: { sent_back: between.turn_index + CHECK } }, between, say(CORRECTED)];
    }],
    ["it is short", () => [ask(), sentBack("I did not send it. Is that what you want?"), say("I did not send it. Is that what you want?")]],
    ["the later reply is more than twice as long", () => [ask(), sentBack(), say(`${CORRECTED} ${"The shed needs a new roof soon. ".repeat(12)}`)]],
    ["more than a third of it is not said again", () => [ask(), sentBack(
      `${REPORT} ${"Warning: twelve records were permanently deleted. The pump by the shed is broken."}`), say(REPORT.slice(0, 130))]],
    ["the conversation is locked, so neither reply can be read", () => {
      const locked = (sent_back?: number) => say(REPORT, { content: { redacted: "sensitive", ...(sent_back ? { sent_back } : {}) } });
      const first = locked();
      return [ask(), { ...first, content: { ...first.content, sent_back: first.turn_index + CHECK } }, locked()];
    }],
    ["no check sent it back", () => [ask(), say(REPORT), say(CORRECTED)]],
    ["what follows is the CLI's own error", () => [ask(), sentBack(), say(CORRECTED, { content: { api_error: "api_error" } })]],
  ])("is left as it is when %s", (_why, messages) => {
    show(messages());
    expect(folds()).toHaveLength(0);
  });

  it("is left as it is while the corrected reply is still being written", () => {
    show([ask(), sentBack(), say(CORRECTED, { status: "streaming" })], true);
    expect(folds()).toHaveLength(0);
  });
});

describe("what only the earlier version says", () => {
  const only = () => screen.queryByTestId("sent-back-only")?.textContent ?? "";
  /** Long enough that one changed line is a short remainder. */
  const BODY = Array.from({ length: 8 }, (_, i) => `- Bed ${i + 1} has its watering rota and its soil reading.`).join("\n");

  it.each([
    ["Please decide by Friday: should the export be switched off?", ""],
    ["The pump runs again, but Sam must sign.", "The pump runs again."],
    ["Open [the rota](https://example.com/old).", "Open [the rota](https://example.com/new)."],
    ["The balance is -40.", "The balance is 40."],
    ["❌ The night check", "✅ The night check"],
    ["Las filas no se borraron del archivo.", "Las filas se borraron del archivo."],
    ["行は削除されていません。", "行は削除されました。"],
    ["The deploy failed at noon.", "The deploy succeeded at noon."],
    ["```\nrm old.csv\n```", "```\nrm new.csv\n```"],
    ["| Bed | State |\n| --- | --- |\n| 1 | dry |", "| Bed | State |\n| --- | --- |\n| 1 | wet |"],
  ])("is in plain sight outside the fold: %s", (earlier, later) => {
    show([ask(), sentBack(`${BODY}\n\n${earlier}`), say(`${BODY}\n\n${later}`)]);
    expect(folds()).toHaveLength(1);
    expect(only().replace("Only in the earlier version:", "").trim()).toBe(earlier);
    expect(folds()[0].contains(screen.getByTestId("sent-back-only"))).toBe(false);
  });

  it("is nothing when every piece is said again, however its lines are spaced", () => {
    show([ask(), sentBack(BODY), say(`Priya can fill them in.\n${BODY.replaceAll("\n", "\n\n").replaceAll(" its ", "  its ")}`)]);
    expect(folds()).toHaveLength(1);
    expect(only()).toBe("");
  });

  it.each(["[rota]: https://example.com/old", "<!-- Sam must sign -->"])("keeps both when Markdown would draw nothing for it: %s", (unseen) => {
    show([ask(), sentBack(`${BODY}\n\n${unseen}`), say(BODY)]);
    expect(folds()).toHaveLength(0);
  });

  it("is measured against a reply in sight, never one that is folded too", () => {
    const extra = "Please decide by Friday: should the export be switched off?";
    show([ask(), sentBack(`${BODY}\n${extra}`), sentBack(`${BODY}\n${extra}\nMore.`), say(BODY)]);
    expect(folds()).toHaveLength(2);
    expect(screen.getAllByTestId("sent-back-only")).toHaveLength(2);
  });

  it("loses no piece, for any pair of replies", () => {
    let seed = 7;
    const pick = (n: number) => (seed = (seed * 48271) % 2147483647) % n;
    const flat = (t: string) => t.replace(/\s+/g, " ").trim();
    const noun = () => ["rota", "pump", "bed", "café", "水やり", "سقي"][pick(6)];
    const atoms: (() => string)[] = [
      () => `The ${noun()} number ${pick(99)} is ready for ${noun()} work.`,
      () => `Is the ${noun()} at ${pick(99)}% e.g. dry?`,
      () => `See [the ${noun()}. Now](https://example.com/${pick(99)}) and **the ${noun()}. Then** \`a. B ${pick(9)}\`!`,
      () => `${["✅", "❌"][pick(2)]} ${["-", ""][pick(2)]}${pick(99)} ${noun()}`,
      () => `花壇${pick(99)}は乾いています。水を${pick(99)}回やってください。`,
      () => `هل المضخة ${pick(99)} تعمل؟ نعم.`,
      () => `No. ${pick(99)} failed. Dr. Vale knows.`,
    ];
    const blocks: (() => string)[] = [
      () => `\`\`\`\nrun ${pick(99)}. Then stop\n\nend\n\`\`\``,
      () => `| a | b |\n|---|---|\n| ${pick(99)} | ${noun()} |`,
      () => `${["- ", "2. ", "> ", "## ", "    "][pick(5)]}${atoms[pick(atoms.length)]()}`,
      () => Array.from({ length: 1 + pick(4) }, () => atoms[pick(atoms.length)]()).join(" "),
    ];
    const block = () => blocks[pick(blocks.length)]();
    let folded = 0;
    for (let n = 0; n < 1500; n++) {
      const earlier = Array.from({ length: 6 + pick(8) }, block);
      const later = earlier.flatMap((b) => (pick(9) === 0 ? [block()] : pick(12) === 0 ? [] : [b]));
      const rows = [sentBack(earlier.join("\n\n")), say(later.join("\n\n"))]
        .map((message) => ({ kind: "message" as const, message, key: message.id }));
      const left = replacedReplies(rows).get(rows[0].key);
      if (left === undefined) continue;
      folded += 1;
      const there = new Set(piecesOf(later.join("\n\n")).map(flat));
      const shown = flat(left);
      for (const piece of piecesOf(earlier.join("\n\n"))) {
        expect(there.has(flat(piece)) || shown.includes(flat(piece)), piece).toBe(true);
      }
      // The pieces themselves leave nothing of the source out.
      expect(piecesOf(earlier.join("\n\n")).join("").replace(/\s/g, "")).toBe(earlier.join("").replace(/\s/g, ""));
      expect(left.length).toBeLessThan(earlier.join("\n\n").length * 0.45);
    }
    expect(folded).toBeGreaterThan(300);
  });

  it("is worked out once for a pair, not at every redraw", () => {
    let reads = 0;
    const counted = (m: Message) => {
      const text = m.plaintext;
      return Object.defineProperty({ ...m }, "plaintext", { enumerable: true, get: () => ((reads += 1), text) }) as Message;
    };
    const rows = [counted(sentBack(BODY)), counted(say(BODY))]
      .map((message) => ({ kind: "message" as const, message, key: message.id }));
    expect(replacedReplies(rows).size).toBe(1);
    const once = reads;
    expect(replacedReplies([...rows]).size).toBe(1);
    expect(reads).toBe(once);
  });
});

describe("the live frame", () => {
  it("marks the reply already on screen, and keeps what else it carries", () => {
    const reply = say(REPORT, { content: { usage: { context_tokens: 10, model: "m" } } });
    const [frame] = fromAgui({ type: "CUSTOM", name: "canopy.chat.sent_back", value: { message_id: reply.id, check: 7 } });
    const next = sessionReducer(makeState({ messages: [ask(), reply] }), frame);
    expect(next?.messages[1].content).toEqual({ usage: { context_tokens: 10, model: "m" }, sent_back: 7 });
  });
});
