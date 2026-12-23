/**
 * Pressing send must change the TRANSCRIPT, not just the header.
 *
 * The gap this closes: no assistant row exists until `chat.stream_start`, and
 * the server emits that together with `stream_complete` from one `assistant`
 * ledger event (apps/canopy_sessions/stream_map.py) — i.e. only once the reply's
 * first text exists, which on a laptop runner is a claim poll plus an emdash
 * drive plus however long the agent thinks. So the conversation would sit visibly
 * unchanged for seconds-to-minutes after a send, which reads as the app having
 * ignored you; the header chip alone does not address it.
 */
// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";

import { ChatPanel } from "./ChatPanel";
import type { Message, SessionState, TurnStatus } from "./protocol";

afterEach(cleanup);

const ME = 1;

function message(overrides: Partial<Message> = {}): Message {
  return {
    id: "m1",
    turn_index: 1,
    role: "user",
    content: { text: "hi" },
    plaintext: "hi",
    status: "complete",
    error_detail: null,
    started_at: null,
    completed_at: null,
    created_at: "2026-07-30T00:00:00Z",
    ...overrides,
  };
}

function state(overrides: Partial<SessionState> = {}): SessionState {
  return {
    messages: [message()],
    active_draft: {
      id: "d1",
      body: "",
      version: 1,
      last_editor: ME,
      last_edit_at: "2026-07-30T00:00:00Z",
      slot: "next",
      status: "open",
    },
    participants: [],
    presence_user_ids: [ME],
    current_user_id: ME,
    ...overrides,
  };
}

function panel(props: Partial<Parameters<typeof ChatPanel>[0]> = {}) {
  return render(
    <ChatPanel
      state={state()}
      connected
      currentUserId={ME}
      onSend={vi.fn()}
      onStop={vi.fn()}
      onUpdateDraft={vi.fn()}
      onTakeOver={vi.fn()}
      onDiscard={vi.fn()}
      {...props}
    />,
  );
}

describe("the pending-reply row", () => {
  it("is absent while nothing is outstanding", () => {
    panel();
    expect(screen.queryByTestId("pending-reply")).toBeNull();
  });

  it("appears the instant a send goes out, with no server round trip", () => {
    // `awaitingReply` is set synchronously by sendChat. NOTHING server-side can
    // answer sooner: the turn has to be enqueued, claimed, and driven into the
    // agent before any report could exist.
    panel({ awaitingReply: true });
    expect(screen.getByTestId("pending-reply")).not.toBeNull();
    expect(screen.getByText("Queued…")).not.toBeNull();
  });

  it("says the agent is thinking once the hook reports it started", () => {
    // The distinction is the useful part: queued means canopy has not started
    // your turn, thinking means the agent has it. Folding them together hides
    // where the delay actually is.
    panel({ state: state({ activity: "working" }), awaitingReply: false });
    expect(screen.getByText("Thinking…")).not.toBeNull();
  });

  it("survives the first reply block, because the turn has not ended", () => {
    // `awaitingReply` clears on the FIRST stream_complete, but the bridge posts
    // each assistant block as its own event — so a turn that says one sentence
    // and then works for another minute would otherwise go silent again.
    panel({ state: state({ activity: "working" }), awaitingReply: false });
    expect(screen.getByTestId("pending-reply")).not.toBeNull();
  });

  it("is not held up by your own line still waiting for its receipt", () => {
    // One user row left `pending` (never confirmed) under a turn
    // that ended 20 minutes earlier must not read as "Queued… 22m · Stop". A
    // send in its window is `awaitingReply`'s job; the row alone is not a turn.
    const reply = message({ id: "m2", turn_index: 2, role: "assistant", plaintext: "done" });
    const mine = message({ id: "local:x", turn_index: 3, plaintext: "again", status: "pending" });
    panel({ state: state({ messages: [reply, mine] }), awaitingReply: false });
    expect(screen.queryByTestId("pending-reply")).toBeNull();
  });

  it("withdraws when the agent is BLOCKED on you", () => {
    // The worst way to get this wrong: waiting on an agent that is waiting on
    // you. `blocked` must never render as work in progress.
    panel({ state: state({ activity: "blocked" }), awaitingReply: true });
    expect(screen.queryByTestId("pending-reply")).toBeNull();
  });

  it("stays under a streaming reply as its one live line", () => {
    // It carries the chat's only Stop button, so it cannot go while the reply
    // streams — but it is one line, never a second placeholder.
    panel({
      state: state({
        messages: [
          message(),
          message({ id: "m2", turn_index: 2, role: "assistant", plaintext: "", content: {}, status: "streaming" }),
        ],
      }),
      awaitingReply: true,
    });
    expect(screen.getAllByTestId("pending-reply")).toHaveLength(1);
  });

  it("shows on a first-ever send, when the empty state would otherwise win", () => {
    panel({
      state: state({ messages: [] }),
      awaitingReply: true,
      emptyState: <div>no messages yet</div>,
    });
    expect(screen.getByTestId("pending-reply")).not.toBeNull();
    expect(screen.queryByText("no messages yet")).toBeNull();
  });
});

function status(over: Partial<TurnStatus> = {}): TurnStatus {
  return {
    state: "working",
    agent_slug: "hal",
    runners: ["jj-mbp"],
    claimed_by: "jj-mbp",
    pinned: false,
    cloud_runner: null,
    cloud_runner_id: null,
    last_seen_at: null,
    menu_pending: false,
    settled: false,
    stuck: false,
    ...over,
  };
}

describe("the server's turn status", () => {
  it("replaces the spinner with a reason when nothing will pick the turn up", () => {
    // The regression the whole projection exists for. A client cannot know
    // this: it pressed send, and from here an offline runner and a slow one
    // are identical.
    panel({
      state: state({
        turn_status: status({ state: "waiting_runner", stuck: true, claimed_by: null }),
      }),
      awaitingReply: true,
    });
    expect(screen.queryByTestId("pending-reply")).toBeNull();
    expect(screen.getByRole("status").textContent).toContain("jj-mbp is offline");
  });

  it("reads differently when waiting cannot possibly help", () => {
    panel({
      state: state({
        turn_status: status({ state: "unrouted", stuck: true, runners: [], claimed_by: null }),
      }),
      awaitingReply: true,
    });
    expect(screen.getByRole("status").textContent).toContain("no runner is set up to run hal");
  });

  it("names the box in the spinner once a runner really has it", () => {
    panel({ state: state({ turn_status: status({ state: "working" }) }) });
    const line = screen.getByTestId("pending-reply");
    expect(screen.getByTestId("activity-text").textContent).toBe("Thinking…");
    expect(line.textContent).toContain("on jj-mbp");
  });

  it("says what the turn is doing now, for how long, and offers Stop", () => {
    const onStop = vi.fn();
    const sent = new Date(Date.now() - 72_000).toISOString();
    panel({
      onStop,
      state: state({
        messages: [
          message({ created_at: sent }),
          message({
            id: "u1", turn_index: 2, role: "tool_use", plaintext: "",
            content: { id: "t1", name: "Bash", input: { command: "npm test\n--watch" }, status: "pending" },
          }),
        ],
        turn_status: status({ state: "working", claimed_at: sent }),
      }),
    });
    expect(screen.getByTestId("activity-text").textContent).toBe("Running npm test");
    expect(screen.getByTestId("activity-elapsed").textContent).toBe("· 1m 12s");
    fireEvent.click(screen.getByRole("button", { name: "Stop" }));
    expect(onStop).toHaveBeenCalledWith(null);
  });

  it("times a queued message from when it was queued, not from the last one answered", () => {
    panel({
      state: state({
        messages: [message({ created_at: new Date(Date.now() - 754_000).toISOString() })],
        turn_status: status({
          state: "picking_up", claimed_by: null, full: "turns", full_cap: 10,
          queued_at: new Date(Date.now() - 72_000).toISOString(),
        }),
      }),
    });
    const line = screen.getByTestId("pending-reply").textContent;
    expect(line).toContain("jj-mbp is full (10 of 10 turns running)");
    expect(line).toContain("1m 12s");
  });

  it("offers no Stop on the line to a viewer, who has no composer", () => {
    panel({ state: state({ active_draft: null, turn_status: status({ state: "working" }) }) });
    expect(screen.getByTestId("pending-reply")).not.toBeNull();
    expect(screen.queryByRole("button", { name: "Stop" })).toBeNull();
  });

  it("clears a stuck spinner even if the stream frame that ends it never arrived", () => {
    // `awaitingReply` only clears on a stream frame; a dropped socket used to
    // leave it spinning forever. The server's settled flag is the backstop.
    panel({
      state: state({ turn_status: status({ state: "done", settled: true }) }),
      awaitingReply: true,
    });
    expect(screen.queryByTestId("pending-reply")).toBeNull();
  });

  it("stays silent when the host has its own, richer banner for the same fact", () => {
    // canopy's chat page raises <PlacementBanner> here, with buttons to wait
    // or continue elsewhere. Our sentence underneath would restate it as a
    // dead end directly below the thing you can actually press.
    panel({
      state: state({
        turn_status: status({ state: "waiting_runner", stuck: true, claimed_by: null }),
      }),
      banner: <div>continue on another runner?</div>,
    });
    expect(screen.queryByRole("status")).toBeNull();
    expect(screen.getByText("continue on another runner?")).not.toBeNull();
  });

  it("leaves a blocked agent entirely to the menu", () => {
    panel({ state: state({ turn_status: status({ state: "blocked", stuck: true }) }) });
    expect(screen.queryByRole("status")).toBeNull();
    expect(screen.queryByTestId("pending-reply")).toBeNull();
  });
});

describe("Stop follows the same signal as the pending row", () => {
  it("is offered while the agent is working with no reply row yet", () => {
    // A runner turn busy in tools has no streaming message (the row exists only
    // once text does) and `awaitingReply` has already cleared — the bubble said
    // "Thinking…" while Stop and Esc did nothing.
    const onStop = vi.fn();
    panel({ state: state({ activity: "working" }), awaitingReply: false, onStop });
    fireEvent.keyDown(screen.getByTestId("composer"), { key: "Escape" });
    expect(onStop).toHaveBeenCalledWith(null);
    expect(screen.getByText(/stopping the agent/i)).not.toBeNull();
  });

  it("is clickable on the live line while the reply streams", () => {
    // The composer has no Stop button; this is the one to click.
    const onStop = vi.fn();
    panel({
      state: state({
        messages: [
          message(),
          message({ id: "m2", turn_index: 2, role: "assistant", plaintext: "hal", content: {}, status: "streaming" }),
        ],
      }),
      onStop,
    });
    fireEvent.click(within(screen.getByTestId("pending-reply")).getByRole("button", { name: /^stop$/i }));
    expect(onStop).toHaveBeenCalledWith("m2");
  });

  it("says stopping in both places whichever control asked — Stop or Esc", () => {
    // One stop, one answer: the live line's Stop used to say nothing under the
    // composer, while Esc did, until the server's frame came back.
    for (const ask of ["click", "esc"] as const) {
      const { unmount } = panel({ state: state({ activity: "working" }), awaitingReply: false, onStop: vi.fn() });
      if (ask === "click") {
        fireEvent.click(within(screen.getByTestId("pending-reply")).getByRole("button", { name: /^stop$/i }));
      } else {
        fireEvent.keyDown(screen.getByTestId("composer"), { key: "Escape" });
      }
      expect(screen.getByText(/stopping the agent/i)).not.toBeNull();
      expect(within(screen.getByTestId("pending-reply")).getByText(/stopping…/)).not.toBeNull();
      unmount();
    }
  });

  it("is absent once the agent is idle", () => {
    panel({ state: state({ activity: "idle" }) });
    expect(screen.queryByRole("button", { name: /^stop$/i })).toBeNull();
  });
});
