// @vitest-environment jsdom
import { cleanup, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import type { Message } from "./protocol";
import { fromAgui } from "./agui";
import { sessionReducer } from "./sessionReducer";
import { Panel, makeCall, makeMessage, makeState, makeTurnStatus } from "./testing";

afterEach(cleanup);

/** A turn-end check sent a reply back and the agent wrote it again: the chat shows one report,
 *  the earlier one behind a line. */

const REPORT =
  "The garden export is finished. It covers forty beds and every watering rota since March. " +
  "The spreadsheet opens in the shared folder. Two beds still lack a soil reading, so their rows are marked empty.";
const CORRECTED = REPORT.replace("in the shared folder", "at https://example.com/garden") + " Priya can fill them in.";

const ask = () => makeMessage({ role: "user", plaintext: "export the garden data" });
const sentBack = (text = REPORT) => makeMessage({ plaintext: text, content: { sent_back: true } });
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

describe("the live frame", () => {
  it("marks the reply already on screen, and keeps what else it carries", () => {
    const reply = say(REPORT, { content: { usage: { context_tokens: 10, model: "m" } } });
    const [frame] = fromAgui({ type: "CUSTOM", name: "canopy.chat.sent_back", value: { message_id: reply.id } });
    const next = sessionReducer(makeState({ messages: [ask(), reply] }), frame);
    expect(next?.messages[1].content).toEqual({ usage: { context_tokens: 10, model: "m" }, sent_back: true });
  });
});
