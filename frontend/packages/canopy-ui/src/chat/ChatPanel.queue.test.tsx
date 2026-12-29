// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { withCancelledSends } from "./cancelledSends";
import type { CancelledSend, Message, QueuedMessage } from "./protocol";
import { Panel, makeCall, makeMessage, makeState, makeTurnStatus, renderPanel } from "./testing";

afterEach(cleanup);

/** A send on its way: waiting in the queue, withdrawn from it, or cancelled. */

const me = { name: "Alice A", user_id: 1 };
const bo = { name: "Bo B", user_id: 2 };
const mine = (client_id: string, text: string, over: Partial<Message> = {}) =>
  makeMessage({ id: `local:${client_id}`, role: "user", content: { text, client_id }, plaintext: text, status: "pending", author: me, ...over });
const queued = (turn_id: string, client_id: string, text: string, over: Partial<QueuedMessage> = {}): QueuedMessage =>
  ({ turn_id, client_id, author: me, text, sent_at: "", state: "queued", ...over });

describe("a send waiting in the queue", () => {
  // A finished turn: your line, a tool call, the reply. It folds.
  const waiting = {
    messages: [
      makeMessage({ role: "user", plaintext: "do it", author: me }), ...makeCall("Bash", { command: "ls" }),
      makeMessage({ plaintext: "done" }), mine("c1", "next"),
    ],
    queued: [queued("t", "c1", "next")],
    turn_status: makeTurnStatus({ state: "waiting_runner", claimed_by: null }),
  };

  it("leaves the finished turn above it folded", () => {
    // Unfolding the whole previous turn while the send sits in the
    // queue, then folding it back when a runner takes it, would shrink the page by
    // that much at once and could paint blank until scrolled.
    render(<Panel awaitingReply
      state={makeState(waiting)} />);
    expect(screen.getByTestId("queued-row").textContent).toContain("next");
    expect(screen.getAllByTestId("turn-fold")).toHaveLength(1);
  });

  it("still shows the turn above it unfolded while that turn is running", () => {
    render(<Panel awaitingReply
      state={makeState({ ...waiting, activity: "working" })} />);
    expect(screen.queryByTestId("turn-fold")).toBeNull();
  });
});

it("names an agent's waiting report as automatic, not as somebody's line", () => {
  render(<Panel onUnqueue={vi.fn()} state={makeState({
    queued: [queued("t1", "", "REPORT BACK: done", { author: { name: "Hal", agent: "hal" } })],
  })} />);
  expect(screen.getByTestId("queued-row").textContent).toContain("Hal (automatic)");
  expect(screen.queryByTestId("queued-cancel")).toBeNull();
});

describe("cancelling a queued send", () => {
  it("offers Cancel on my own queued line and withdraws that turn", () => {
    const onUnqueue = vi.fn();
    render(<Panel onUnqueue={onUnqueue}
      state={makeState({ messages: [mine("c1", "first")], queued: [queued("t1", "c1", "first")] })} />);
    fireEvent.click(screen.getByTestId("queued-cancel"));
    expect(onUnqueue).toHaveBeenCalledWith("t1");
  });

  it("offers nothing once a runner has it, or for a teammate's line", () => {
    render(<Panel onUnqueue={vi.fn()} state={makeState({
      messages: [mine("c1", "first")],
      queued: [queued("t1", "c1", "first", { state: "delivering" }), queued("t2", "c9", "theirs", { author: bo })],
    })} />);
    expect(screen.queryByTestId("queued-cancel")).toBeNull();
  });
});

describe("a cancelled send", () => {
  // A is sent and cancelled; B is sent and answered. A must read
  // between the earlier reply and B — not under B's reply — and say it was cancelled.
  const row = (role: Message["role"], plaintext: string, created_at: string, over: Partial<Message> = {}) =>
    makeMessage({ role, plaintext, created_at, author: role === "user" ? me : null, ...over });
  const cancelledA: CancelledSend = {
    turn_id: "t-a", client_id: "ca", author: me, text: "message A", sent_at: "2026-10-25T10:01:00Z", cancelled_by: "Jon",
  };
  const transcript = [
    row("user", "earlier", "2026-10-25T10:00:00Z", { id: "m0" }),
    row("assistant", "earlier reply", "2026-10-25T10:00:30Z", { id: "m1" }),
    row("user", "message B", "2026-10-25T10:02:00Z", { id: "m2" }),
    row("assistant", "reply to B", "2026-10-25T10:02:30Z", { id: "m3" }),
  ];

  it("is ordered by when it was sent, not pinned to the tail", () => {
    const out = withCancelledSends(transcript, [cancelledA]);
    expect(out.map((m) => m.plaintext)).toEqual(["earlier", "earlier reply", "message A", "message B", "reply to B"]);
  });

  it("replaces the optimistic row of the same send", () => {
    const optimistic = mine("ca", "message A", { created_at: "2026-10-25T10:03:00Z" });
    const out = withCancelledSends([...transcript, optimistic], [cancelledA]);
    expect(out.filter((m) => m.plaintext === "message A")).toHaveLength(1);
    expect(out.map((m) => m.plaintext)).toEqual(["earlier", "earlier reply", "message A", "message B", "reply to B"]);
  });

  it("is left out when it predates the loaded tail", () => {
    const old = { ...cancelledA, sent_at: "2026-10-24T00:00:00Z" };
    expect(withCancelledSends(transcript, [old]).map((m) => m.id)).toEqual(["m0", "m1", "m2", "m3"]);
  });

  it("renders muted with a Cancelled label naming who cancelled it", () => {
    renderPanel({ state: makeState({ messages: transcript, cancelled: [cancelledA] }) });
    const label = screen.getByTestId("message-cancelled");
    expect(label.textContent).toContain("Cancelled by Jon");
    const texts = screen.getAllByText(/message A|message B|reply to B/).map((e) => e.textContent);
    expect(texts).toEqual(["message A", "message B", "reply to B"]);
  });

  it("says a send that failed was not delivered, with the runner's reason", () => {
    const failed: CancelledSend = { ...cancelledA, cancelled_by: "", state: "failed", detail: "runner went away" };
    renderPanel({ state: makeState({ messages: transcript, cancelled: [failed] }) });
    const label = screen.getByTestId("message-cancelled");
    expect(label.textContent).toContain("Not delivered");
    expect(label.textContent).toContain("runner went away");
    expect(label.textContent).not.toContain("Cancelled");
  });
});
