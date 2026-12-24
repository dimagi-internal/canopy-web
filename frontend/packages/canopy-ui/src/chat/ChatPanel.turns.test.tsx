// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import type { Message, SessionState } from "./protocol";
import { Panel, makeCall, makeMessage, makeState, makeTurnStatus, renderPanel } from "./testing";

afterEach(cleanup);

/**
 * A turn on screen: when it reads as live, what folds when it ends, that rows keep
 * their identity while the transcript changes around them, and following or
 * searching a long one.
 */

const TODOS = [
  { content: "Read the code", status: "completed", activeForm: "Reading the code" },
  { content: "Fix the bug", status: "in_progress", activeForm: "Fixing the bug" },
  { content: "Run tests", status: "pending", activeForm: "Running tests" },
];

function finishedTurn(): Message[] {
  return [
    makeMessage({ role: "user", plaintext: "fix the bug", created_at: "2026-10-24T10:00:00Z" }),
    makeMessage({ plaintext: "Looking into it." }),
    ...makeCall("TodoWrite", { todos: TODOS }),
    ...makeCall("Read", { file_path: "apps/x.py" }),
    ...makeCall("Edit", { file_path: "apps/x.py", old_string: "a\nb", new_string: "c" }, true, "2026-10-24T10:04:00Z"),
    makeMessage({ plaintext: "All fixed — the bug was in x.", created_at: "2026-10-24T10:04:12Z" }),
  ];
}

const state = (over: Partial<SessionState> = {}) => makeState({ messages: finishedTurn(), ...over });
/** The same conversation, its turn over. */
const finished = () => state({ turn_status: makeTurnStatus({ state: "done", settled: true }) });

describe("a reply whose stream_complete never arrived", () => {
  it("does not hold up 'working' and Stop, and the turn folds, once the server settled it", () => {
    const stuck = makeMessage({ plaintext: "partial reply", status: "streaming", created_at: "2026-10-24T10:00:30Z" });
    render(<Panel state={makeState({
      messages: [makeMessage({ role: "user", plaintext: "go" }), ...makeCall("Bash"), ...makeCall("Read"), stuck],
      turn_status: makeTurnStatus({ state: "done", settled: true, finished_at: "2026-10-24T10:02:00Z" }),
      activity: "idle",
    })} />);
    expect(screen.queryByTestId("pending-reply")).toBeNull();
    expect(screen.getByTestId("turn").getAttribute("data-live")).toBe("false");
    expect(screen.getByTestId("turn-fold")).toBeTruthy();
  });

  it("an older streaming row never counts — only the newest assistant row can be in flight", () => {
    render(<Panel state={makeState({
      messages: [
        makeMessage({ role: "user", plaintext: "one" }),
        makeMessage({ plaintext: "lost", status: "streaming" }),
        makeMessage({ role: "user", plaintext: "two" }),
        makeMessage({ plaintext: "done" }),
      ],
    })} />);
    expect(screen.queryByTestId("pending-reply")).toBeNull();
  });
});

describe("rows keep their identity", () => {
  it("a send's receipt (local id → server id) does not remount its turn", () => {
    const pending = makeMessage({ id: "local:c1", role: "user", plaintext: "hello", status: "pending", content: { client_id: "c1" } });
    const tool = makeCall("Bash");
    const { rerender } = render(<Panel state={makeState({ messages: [pending, ...tool] })} />);
    const before = screen.getByTestId("turn");
    const confirmed = { ...pending, id: "981", status: "complete" as const };
    rerender(<Panel state={makeState({ messages: [confirmed, ...tool] })} />);
    expect(screen.getByTestId("turn")).toBe(before);
  });

  it("a live tool row adopting its durable id stays the same row", () => {
    const user = makeMessage({ role: "user", plaintext: "go" });
    const live = makeMessage({ id: "seq:-1", role: "tool_use", content: { id: "tu1", name: "Bash", input: {} } });
    const working = makeTurnStatus();
    const { rerender } = render(<Panel state={makeState({ messages: [user, live], turn_status: working })} />);
    const row = screen.getByTestId("tool-row");
    rerender(<Panel state={makeState({ messages: [user, { ...live, id: "4417", turn_index: 99 }], turn_status: working })} />);
    expect(screen.getByTestId("tool-row")).toBe(row);
  });

  it("a run growing from two calls to three keeps its rows mounted (an opened row stays open)", () => {
    const user = makeMessage({ role: "user", plaintext: "go" });
    const a = makeCall("Bash");
    const b = makeCall("Read");
    const working = makeTurnStatus();
    const { rerender } = render(<Panel state={makeState({ messages: [user, ...a, ...b], turn_status: working })} />);
    const first = screen.getAllByTestId("tool-row")[0] as HTMLDetailsElement;
    first.open = true;
    expect(screen.getByTestId("tool-run").getAttribute("data-grouped")).toBe("false");
    rerender(<Panel state={makeState({ messages: [user, ...a, ...b, ...makeCall("Grep")], turn_status: working })} />);
    expect(screen.getByTestId("tool-run").getAttribute("data-grouped")).toBe("true");
    expect(screen.getAllByTestId("tool-row")[0]).toBe(first);
    expect(first.open).toBe(true);
  });
});

describe("tool rows say their status", () => {
  it("data-tool-status follows the one failure rule", () => {
    const id = "tx";
    render(<Panel state={makeState({
      messages: [
        makeMessage({ role: "user", plaintext: "go" }),
        makeMessage({ role: "tool_use", content: { id, name: "Bash", input: {} } }),
        makeMessage({ role: "tool_result", content: { tool_use_id: id, is_error: true }, plaintext: "boom" }),
      ],
    })} />);
    expect(screen.getByTestId("tool-row").getAttribute("data-tool-status")).toBe("error");
  });
});

describe("message rows carry their place", () => {
  it("each row says its role and ordinal", () => {
    render(<Panel state={makeState({ messages: [makeMessage({ role: "user", plaintext: "hi", turn_index: 4 }), makeMessage({ plaintext: "hello", turn_index: 5 })] })} />);
    const rows = screen.getAllByTestId("message-row");
    expect(rows.map((r) => [r.getAttribute("data-role"), r.getAttribute("data-turn-index")])).toEqual([
      ["user", "4"], ["assistant", "5"],
    ]);
  });
});

describe("a finished turn", () => {
  it("folds its tool calls into one line, with the agent's words and reply in full below", () => {
    renderPanel({ state: finished() });
    const fold = screen.getByTestId("turn-fold");
    expect(screen.getByTestId("turn-fold-line").textContent).toBe(
      "Worked for 4m 12s · 3 tool calls · 1 file changed",
    );
    expect((fold as HTMLDetailsElement).open).toBe(false);
    // The tool calls are inside the fold; what the agent said is outside it.
    expect(within(fold).getByTestId("todowrite-row")).not.toBeNull();
    expect(fold.contains(screen.getByText("Looking into it."))).toBe(false);
    const reply = screen.getByText("All fixed — the bug was in x.");
    expect(fold.contains(reply)).toBe(false);
    // Opened, it lists the files with their line counts.
    const files = within(fold).getByTestId("files-changed");
    expect(files.textContent).toContain("+1");
    expect(files.textContent).toContain("−2");
    expect(files.textContent).toContain("apps/x.py");
  });

  it("shows its TodoWrite row as a checklist, not JSON", () => {
    renderPanel({ state: finished() });
    const row = screen.getByTestId("todowrite-row");
    expect(row.textContent).toContain("1/3 done");
    expect(within(row).getByText("Fixing the bug")).not.toBeNull();
    expect(row.textContent).not.toContain('"status"');
  });
});

describe("a running turn", () => {
  it("stays expanded, with its latest to-do list pinned at the top of its work", () => {
    const messages = [...finishedTurn().slice(0, -1), ...makeCall("Bash", { command: "npm test" }, false)];
    renderPanel({ state: state({ messages, turn_status: makeTurnStatus() }) });
    expect(screen.queryByTestId("turn-fold")).toBeNull();
    const turn = screen.getAllByTestId("turn")[0];
    const pinned = within(turn).getAllByTestId("todo-checklist")[0];
    expect(pinned.className).toContain("sticky");
    // ◐ in progress is said in its "doing" words.
    const items = pinned.querySelectorAll("li");
    expect([...items].map((li) => li.dataset.status)).toEqual(["completed", "in_progress", "pending"]);
    expect(items[1].textContent).toContain("Fixing the bug");
    expect(screen.getByTestId("activity-text").textContent).toBe("Running npm test");
  });

  it("is not folded while the agent is blocked on a question", () => {
    renderPanel({ state: state({ activity: "blocked", turn_status: makeTurnStatus({ state: "blocked", menu_pending: true, stuck: true }) }) });
    expect(screen.queryByTestId("turn-fold")).toBeNull();
  });

  it("is not folded while an agent it started is still running, though the main loop has stopped", () => {
    const messages = finishedTurn();
    const agent = makeCall("Agent", { description: "fix the tests" });
    messages.splice(-1, 0, ...agent);
    const sub = {
      agent_id: "a1", tool_use_id: (agent[0].content as { id: string }).id, parent_agent_id: "",
      description: "fix the tests", agent_type: "general-purpose", background: true,
      state: "running" as const, steps: 3, last: "Bash · make test",
      started_at: "2026-10-24T10:00:00Z", updated_at: "2026-10-24T10:01:00Z",
    };
    const settled = makeTurnStatus({ state: "done", settled: true });
    const { rerender } = renderPanel({ state: state({ messages, subagents: [sub], turn_status: settled }) });
    expect(screen.queryByTestId("turn-fold")).toBeNull();
    // Once it is done, the turn folds as any finished turn does.
    rerender(<Panel state={state({ messages, subagents: [{ ...sub, state: "done" }], turn_status: settled })} />);
    expect(screen.getByTestId("turn-fold")).not.toBeNull();
  });
});

describe("jump to latest", () => {
  function scrolledUp(el: HTMLElement) {
    Object.defineProperty(el, "scrollHeight", { configurable: true, value: 2000 });
    Object.defineProperty(el, "clientHeight", { configurable: true, value: 500 });
    // From the bottom, as a person gets there: only a move up leaves it.
    el.scrollTop = 1500;
    fireEvent.scroll(el);
    el.scrollTop = 200;
    fireEvent.scroll(el);
  }

  it("appears when scrolled up, says so when new rows land, and goes back down", () => {
    const s = finished();
    const view = renderPanel({ state: s });
    expect(screen.queryByTestId("jump-to-latest")).toBeNull();
    const scroller = screen.getByTestId("chat-scroll");
    scrolledUp(scroller);
    expect(screen.getByTestId("jump-to-latest").textContent).toBe("Jump to latest");
    view.rerender(<Panel state={{ ...s, messages: [...s.messages, makeMessage({ role: "user", plaintext: "and another" })] }} />);
    expect(screen.getByTestId("jump-to-latest").textContent).toBe("New messages");
    fireEvent.click(screen.getByTestId("jump-to-latest"));
    expect(scroller.scrollTop).toBe(2000);
    expect(screen.queryByTestId("jump-to-latest")).toBeNull();
  });

  it("says nothing is new when only the turn's state changed (a runner claimed the send)", () => {
    const s = finished();
    const view = renderPanel({ state: s });
    scrolledUp(screen.getByTestId("chat-scroll"));
    view.rerender(<Panel state={{ ...s, turn_status: makeTurnStatus({ state: "picking_up" }) }} />);
    expect(screen.getByTestId("jump-to-latest").textContent).toBe("Jump to latest");
  });

  // Reading just above the bottom while a reply streams in: the first pixels
  // of a scroll-up must already stop the view following, or each new chunk
  // snaps the reader back down before they get anywhere.
  function tall(el: HTMLElement) {
    Object.defineProperty(el, "scrollHeight", { configurable: true, value: 2000 });
    Object.defineProperty(el, "clientHeight", { configurable: true, value: 500 });
  }
  function grow(view: ReturnType<typeof renderPanel>, s: ReturnType<typeof state>, text: string) {
    view.rerender(<Panel state={{ ...s, messages: [...s.messages, makeMessage({ plaintext: text })] }} />);
  }

  it("stops following on a small scroll up, even close to the bottom", () => {
    const s = finished();
    const view = renderPanel({ state: s });
    const scroller = screen.getByTestId("chat-scroll");
    tall(scroller);
    scroller.scrollTop = 1500;
    fireEvent.scroll(scroller);
    scroller.scrollTop = 1460;
    fireEvent.scroll(scroller);
    grow(view, s, "more text");
    expect(scroller.scrollTop).toBe(1460);
    expect(screen.getByTestId("jump-to-latest").textContent).toBe("New messages");
  });

  it("stops following when the wheel turns up, before the scroll lands", () => {
    const s = finished();
    const view = renderPanel({ state: s });
    const scroller = screen.getByTestId("chat-scroll");
    tall(scroller);
    scroller.scrollTop = 1500;
    fireEvent.scroll(scroller);
    fireEvent.wheel(scroller, { deltaY: -40 });
    grow(view, s, "more text");
    expect(scroller.scrollTop).toBe(1500);
  });

  it("follows again once scrolled back down near the bottom", () => {
    const s = finished();
    const view = renderPanel({ state: s });
    const scroller = screen.getByTestId("chat-scroll");
    tall(scroller);
    scroller.scrollTop = 1500;
    fireEvent.scroll(scroller);
    scroller.scrollTop = 800;
    fireEvent.scroll(scroller);
    scroller.scrollTop = 1450;
    fireEvent.scroll(scroller);
    grow(view, s, "more text");
    expect(scroller.scrollTop).toBe(2000);
    expect(screen.queryByTestId("jump-to-latest")).toBeNull();
  });

  // Reopening a chat paints the tab's cached tail, then the socket's snapshot
  // replaces it: both 60 rows, both ending on a textless tool row. Nothing the
  // old dep looked at changed, so the view stayed where the cached copy left it.
  it("snaps to the bottom when a same-length transcript replaces the one shown", () => {
    const s = finished();
    const view = renderPanel({ state: s });
    const scroller = screen.getByTestId("chat-scroll");
    tall(scroller);
    scroller.scrollTop = 1500;
    fireEvent.scroll(scroller);
    Object.defineProperty(scroller, "scrollHeight", { configurable: true, value: 3000 });
    const swapped = s.messages.map((m) => ({ ...m, id: `${m.id}-new` }));
    view.rerender(<Panel state={{ ...s, messages: swapped }} />);
    expect(scroller.scrollTop).toBe(3000);
  });

  // A finished turn folding, markdown or a View laying out: the content grows
  // with no new row at all. A following view keeps to the bottom; a reader
  // scrolled up is left where they are.
  describe("content that grows with no new row", () => {
    let fire: (() => void) | null = null;
    const RealRO = globalThis.ResizeObserver;
    afterEach(() => {
      globalThis.ResizeObserver = RealRO;
      fire = null;
    });
    function fakeResizeObserver() {
      globalThis.ResizeObserver = class {
        constructor(cb: () => void) { fire = cb; }
        observe() {}
        unobserve() {}
        disconnect() {}
      } as unknown as typeof ResizeObserver;
    }

    it("follows it while at the bottom", () => {
      fakeResizeObserver();
      renderPanel({ state: finished() });
      const scroller = screen.getByTestId("chat-scroll");
      tall(scroller);
      scroller.scrollTop = 1500;
      fireEvent.scroll(scroller);
      Object.defineProperty(scroller, "scrollHeight", { configurable: true, value: 2600 });
      act(() => fire?.());
      expect(scroller.scrollTop).toBe(2600);
    });

    it("leaves a reader who scrolled up where they are", () => {
      fakeResizeObserver();
      renderPanel({ state: finished() });
      const scroller = screen.getByTestId("chat-scroll");
      tall(scroller);
      scroller.scrollTop = 1500;
      fireEvent.scroll(scroller);
      scroller.scrollTop = 900;
      fireEvent.scroll(scroller);
      Object.defineProperty(scroller, "scrollHeight", { configurable: true, value: 2600 });
      act(() => fire?.());
      expect(scroller.scrollTop).toBe(900);
    });

    // The browser delivers the scroll event for a snap a frame later. When the
    // transcript grows more in between (a snapshot replacing the cached tail,
    // markdown laying out), that event finds the view short of the new bottom —
    // but nobody moved up, so it must not stop following and strand the view.
    it("keeps following when content grows between a snap and its scroll event", () => {
      fakeResizeObserver();
      renderPanel({ state: finished() });
      const scroller = screen.getByTestId("chat-scroll");
      tall(scroller);
      scroller.scrollTop = 1500;
      fireEvent.scroll(scroller);
      Object.defineProperty(scroller, "scrollHeight", { configurable: true, value: 2600 });
      act(() => fire?.()); // snap to the bottom
      Object.defineProperty(scroller, "scrollHeight", { configurable: true, value: 3400 });
      fireEvent.scroll(scroller); // the snap's late event, after the growth
      expect(screen.queryByTestId("jump-to-latest")).toBeNull();
      act(() => fire?.());
      expect(scroller.scrollTop).toBe(3400);
    });
  });
});

describe("find in transcript", () => {
  it("opens on Cmd/Ctrl+F, counts matches in loaded messages, and opens a folded match", () => {
    renderPanel({ state: finished() });
    fireEvent.keyDown(screen.getByTestId("chat-scroll"), { key: "f", metaKey: true });
    const box = screen.getByRole("textbox", { name: "Find in loaded messages" });
    expect(screen.getByTestId("chat-find-count").textContent).toBe("loaded messages only");
    act(() => {
      fireEvent.change(box, { target: { value: "1/3 done" } });
    });
    // Only inside the fold: the to-do list rides the folded TodoWrite call.
    expect(screen.getByTestId("chat-find-count").textContent).toBe("1 of 3");
    // The match was folded shut; finding it opened the fold.
    expect((screen.getByTestId("turn-fold") as HTMLDetailsElement).open).toBe(true);
    act(() => {
      fireEvent.change(box, { target: { value: "nowhere-in-here" } });
    });
    expect(screen.getByTestId("chat-find-count").textContent).toBe("No matches");
    fireEvent.keyDown(box, { key: "Escape" });
    expect(screen.queryByTestId("chat-find")).toBeNull();
  });

  it("steps through several matches", () => {
    renderPanel({ state: finished() });
    fireEvent.click(screen.getByRole("button", { name: "Find in loaded messages" }));
    const box = screen.getByRole("textbox", { name: "Find in loaded messages" });
    act(() => {
      fireEvent.change(box, { target: { value: "x.py" } });
    });
    const count = screen.getByTestId("chat-find-count");
    const total = Number(count.textContent?.split(" of ")[1]);
    expect(total).toBeGreaterThan(1);
    fireEvent.keyDown(box, { key: "Enter" });
    expect(count.textContent).toBe(`2 of ${total}`);
    fireEvent.keyDown(box, { key: "Enter", shiftKey: true });
    fireEvent.keyDown(box, { key: "Enter", shiftKey: true });
    expect(count.textContent).toBe(`${total} of ${total}`);
  });
});
