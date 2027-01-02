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

  it.each([
    ["numbered item under a bold heading", "**What happens next:**\n\n1. The pump is ordered, and the shop calls when it arrives. ", "\n2. Sam fits it on the same day.", /What happens next:.*The pump is ordered.*I will then run it once\./s],
    ["bullet under a # heading", "## What happens next\n\n- The pump is ordered, and the shop calls when it arrives. ", "\n- Sam fits it on the same day.", /What happens next.*The pump is ordered.*I will then run it once\./s],
    ["item inside an item", "**What happens next:**\n\n- The pump is ordered from the shop.\n  - The shop calls when it arrives. ", "\n- Sam fits it on the same day.", /What happens next:.*The pump is ordered.*The shop calls.*I will then run it once\./s],
    ["item under a line that leads in", "These steps are left, in this order:\n\n1. The pump is ordered, and the shop calls when it arrives. ", "\n2. Sam fits it on the same day.", /These steps are left.*The pump is ordered.*I will then run it once\./s],
  ])("folds when only a later sentence differs, and shows what it stands under: %s", (_, before, after, shown) => {
    const report = (first: string, second: string) =>
      `The garden export is not finished. ${first}\n\n**What is done**\n\n${BODY}\n\n${before}${second}${after}`;
    show([ask(), sentBack(report("It waits for a part.", "I will then run it once.")), say(report("It waits for the pump.", "I will then run it twice."))]);
    expect(folds()).toHaveLength(1);
    expect(only()).toContain("It waits for a part.");
    expect(only()).toMatch(shown);
    expect(only()).not.toContain("Sam fits it");
  });

  it.each([
    ["under a heading", "**What happens next:**\n\n", ""],
    ["inside an item", "- What happens next in the garden.\n", "  "],
  ])("shows the numbered items between two that differ, so each keeps its number: %s", (_, before, indent) => {
    const report = (first: string, third: string) =>
      `The garden export is not finished.\n\n${BODY}\n\n${before}${indent}1. ${first}\n${indent}2. Sam fits the pump on the same day.\n` +
      `${indent}3. Then the gate is closed. ${third}\n${indent}4. The key goes back to the shop.`;
    show([ask(), sentBack(report("The pump is ordered.", "I will run it once.")), say(report("The pump is paid for.", "I will run it twice."))]);
    expect(folds()).toHaveLength(1);
    expect(only()).toMatch(/What happens next.*The pump is ordered.*Sam fits the pump.*the gate is closed.*I will run it once\./s);
    expect(only()).not.toContain("The key goes back");
  });

  it("is nothing when every piece is said again, however its lines are spaced", () => {
    show([ask(), sentBack(BODY), say(`${BODY.replaceAll("\n", "  \n\n")}\n\nPriya can fill them in.`)]);
    expect(folds()).toHaveLength(1);
    expect(only()).toBe("");
  });

  it.each(["[rota]: https://example.com/old", "<!-- Sam must sign -->"])("keeps both when Markdown would draw nothing for it: %s", (unseen) => {
    show([ask(), sentBack(`${BODY}\n\n${unseen}`), say(BODY)]);
    expect(folds()).toHaveLength(0);
  });

  it("is measured against a reply in sight, never one that is folded too", () => {
    const extra = "Please decide by Friday: should the export be switched off?";
    show([ask(), sentBack(`${BODY}\n\n${extra}`), sentBack(`${BODY}\n\n${extra}\n\nMore.`), say(BODY)]);
    expect(folds()).toHaveLength(2);
    expect(screen.getAllByTestId("sent-back-only")).toHaveLength(2);
  });

  const fold = (earlier: string, later: string, over: Partial<Message> = {}) => {
    const rows = [{ ...sentBack(earlier), ...over }, say(later)]
      .map((message) => ({ kind: "message" as const, message, key: message.id }));
    return replacedReplies(rows).get(rows[0].key);
  };
  const LONG = Array.from({ length: 6 }, (_, i) => `The bed by gate ${i + 1} has its watering rota and its soil reading.`).join("\n\n");

  it.each([
    ["a line dropped under one heading and kept under another",
      "## Production\n\n- Not tested yet\n\n## Staging\n\n- Not tested yet",
      "## Production\n\n## Staging\n\n- Not tested yet",
      "## Production\n\n- Not tested yet"],
    ["items that changed places", "Failed:\n- the night check\n\nPassed:\n- the day check",
      "Failed:\n- the day check\n\nPassed:\n- the night check",
      "Failed:\n\n- the night check\n\nPassed:\n\n- the day check"],
    ["a step in each of two lists", "## Now\n\n1. Open it\n2. Turn it\n\n---\n\n1. Close it\n2. Lock it", "## Now\n\n2. Turn it\n\n---\n\n1. Close it",
      "## Now\n\n1. Open it\n\n2. Lock it"],
    ["steps left with a gap between them", "Do this:\n1. Open it\n2. Turn it\n3. Close it", "Do this:\n2. Turn it",
      "Do this:\n\n1. Open it\n\n2. Turn it\n\n3. Close it"],
    ["a numbered step", "Do this:\n1. Open the gate\n2. Turn the pump off\n3. Close it", "Do this:\n1. Open the gate\n3. Close it",
      "Do this:\n\n2. Turn the pump off"],
    ["an item under its parent", "## Now\n- Pump\n  - runs\n  - leaks\n- Shed", "## Now\n- Pump\n  - runs\n- Shed", "## Now\n\n- Pump\n\n  - leaks"],
    ["an item moved out from under another", "The state now\n- Pump\n- Shed\n  - leaks", "The state now\n- Pump\n- Shed\n- leaks", "The state now\n\n- Shed\n\n  - leaks"],
  ])("comes with what it stood under: %s", (_what, earlier, later, shown) => {
    expect(fold(`${LONG}\n\n${earlier}`, `${LONG}\n\n${later}`)).toBe(shown);
  });

  it.each<[string, string, string, Partial<Message>?]>([
    ["steps all numbered 1", "1. Open it\n1. Turn it\n1. Close it", "1. Open it\n1. Close it"],
    ["a sentence that would be drawn as a list by itself", "The night check ran and failed. - Next thing to do now.", "The night check ran and failed."],
    ["a quote", "> Sam must sign", ""],
    ["a heading made by underlining", "Old rotas\n---\nGone.", "Old rotas\n---"],
    ["a reference link", "See [the rota][r].\n\n[r]: https://example.com/r", "[r]: https://example.com/r"],
    ["a footnote", "It is dry.[^1]", ""],
    ["struck-out text in the later reply", "Done.", "~~Done.~~\n\nDone."],
    ["a comment in the later reply", "Done.", "Done. <!-- Done. -->"],
    ["an earlier reply that ended in an error", "Done.", "Done.", { status: "error" }],
  ])("keeps both replies for %s", (_what, earlier, later, over) => {
    expect(fold(`${LONG}\n\n${earlier}`, `${LONG}\n\n${later}`, over)).toBeUndefined();
  });

  /** Can `earlier`, piece by piece and in order, be read off `later` and `shown`, each piece there used once? */
  function accounted(earlier: string[], later: string[], shown: string[]): boolean {
    let at = new Set(["0,0"]);
    for (const piece of earlier) {
      const next = new Set<string>();
      for (const [l, s] of [...at].map((p) => p.split(",").map(Number))) {
        const inLater = later.indexOf(piece, l);
        const inShown = shown.indexOf(piece, s);
        if (inLater >= 0) next.add(`${inLater + 1},${s}`);
        if (inShown >= 0) next.add(`${l},${inShown + 1}`);
      }
      at = next;
    }
    return at.size > 0;
  }

  it("loses no piece, nor its count or order, for any pair of replies", () => {
    let seed = 7;
    const pick = (n: number) => (seed = (seed * 48271) % 2147483647) % n;
    const noun = () => ["rota", "pump", "bed", "café", "水やり", "سقي"][pick(6)];
    const atoms: (() => string)[] = [
      () => `The ${noun()} number ${pick(9)} is ready for ${noun()} work.`,
      () => `Is the ${noun()} at ${pick(9)}% e.g. dry?`,
      () => `See [the ${noun()}. Now](https://example.com/${pick(9)}) and **the ${noun()}. Then** \`a. B ${pick(9)}\`!`,
      () => `${["✅", "❌"][pick(2)]} ${["-", ""][pick(2)]}${pick(9)} ${noun()}`,
      () => `花壇${pick(9)}は乾いています。水を${pick(9)}回やってください。`,
      () => `هل المضخة ${pick(9)} تعمل؟ نعم.`,
      () => "Not tested yet.",
    ];
    const blocks: (() => string)[] = [
      () => `\`\`\`\nrun ${pick(9)}. Then stop\n\nend\n\`\`\``,
      () => `| a | b |\n|---|---|\n| ${pick(9)} | ${noun()} |`,
      () => `${["- ", "- ", "  - ", "2. ", "## ", "### ", "    "][pick(7)]}${atoms[pick(atoms.length)]()}`,
      () => ["Failed:", "**Passed:**", "Left:"][pick(3)],
      () => Array.from({ length: 1 + pick(4) }, () => atoms[pick(atoms.length)]()).join(" "),
    ];
    const block = () => blocks[pick(blocks.length)]();
    const join = (list: string[]) => list.join("\n\n");
    let folded = 0;
    for (let n = 0; n < 3000; n++) {
      const earlier = Array.from({ length: 6 + pick(10) }, block);
      const later = [...earlier];
      for (let edits = 1 + pick(2); edits > 0; edits--) {
        const [a, b] = [pick(later.length), pick(later.length)];
        const how = pick(4);
        if (how === 0) later.splice(a, 1);
        else if (how === 1) later[a] = block();
        else if (how === 2) later.splice(a, 0, block());
        else [later[a], later[b]] = [later[b], later[a]];
      }
      expect(piecesOf(join(earlier)).join("").replace(/\s/g, "")).toBe(earlier.join("").replace(/\s/g, ""));
      const left = fold(join(earlier), join(later));
      if (left === undefined) continue;
      folded += 1;
      expect(accounted(piecesOf(join(earlier)), piecesOf(join(later)), piecesOf(left)), `${join(earlier)}\n=====\n${join(later)}\n=====\n${left}`).toBe(true);
    }
    expect(folded).toBeGreaterThan(300);
  });

  it("never folds over a line removed from a report, or two that changed places, without showing it", () => {
    const report = [
      "The garden export is finished and every bed is in it.", "## Production", "Failed:", "- the night check", "- Not tested yet",
      "Passed:", "- the day check", "  - on both pumps", "## Staging", "Passed:", "- the night check", "- Not tested yet",
      "## Next", "Do this in order:", "1. Open the gate", "2. Turn the pump off", "3. Close the gate",
      "The balance is -40 after the last order.", "The archive keeps every older rota, and nobody has to do anything about it.",
      "Two beds still lack a soil reading, so their rows are marked empty in the export.",
    ];
    // How many of `line` stand in `text`, as lines.
    const count = (text: string, line: string) => text.split("\n").filter((l) => l === line).length;
    const source = report.join("\n\n");
    let folded = 0;
    for (let a = 0; a < report.length; a++) {
      const left = fold(source, report.filter((_, i) => i !== a).join("\n\n"));
      if (left !== undefined) {
        folded += 1;
        expect(count(left, report[a]), report[a]).toBeGreaterThan(0);
      }
      for (let b = a + 1; b < report.length; b++) {
        if (report[a] === report[b]) continue;
        const swapped = [...report];
        [swapped[a], swapped[b]] = [report[b], report[a]];
        const both = fold(source, swapped.join("\n\n"));
        if (both === undefined) continue;
        folded += 1;
        expect(count(both, report[a]) + count(both, report[b]), `${report[a]} <> ${report[b]}`).toBeGreaterThan(0);
      }
    }
    expect(folded).toBeGreaterThan(40);
  });

  it("is looked for in the turn's last few replies only, so a long turn stays fast", () => {
    let reads = 0;
    const rows = Array.from({ length: 300 }, (_, i) => {
      const m = sentBack(`${LONG}\n\nTry ${i}: ${"x".repeat(i)}`);
      return Object.defineProperty({ ...m }, "plaintext", { enumerable: true, get: () => ((reads += 1), `${LONG}\n\nTry ${i}.`) }) as Message;
    }).map((message) => ({ kind: "message" as const, message, key: message.id }));
    const found = replacedReplies([...rows, { kind: "message" as const, message: say(LONG), key: "last" }]);
    expect([...found.keys()]).toEqual(rows.slice(-5).reverse().map((r) => r.key));
    expect(reads).toBeLessThan(20);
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

  it("says which check it was, as the stored row does", () => {
    const reply = say(REPORT);
    const by = { "7": ["open-pr"] };
    const [frame] = fromAgui({ type: "CUSTOM", name: "canopy.chat.sent_back", value: { message_id: reply.id, check: 7, by } });
    const next = sessionReducer(makeState({ messages: [ask(), reply] }), frame);
    expect(next?.messages[1].content).toEqual({ sent_back: 7, sent_back_by: by });
  });
});
