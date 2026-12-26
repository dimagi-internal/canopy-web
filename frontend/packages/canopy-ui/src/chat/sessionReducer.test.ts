import { describe, expect, it } from "vitest"

import type { Draft, Message, SessionState, WsEvent } from "./protocol"
import { sessionReducer } from "./sessionReducer"

const baseDraft: Draft = {
  id: "d1",
  slot: "next",
  status: "open",
  body: "",
  version: 0,
  last_editor: 0,
  last_edit_at: "",
}

function makeState(overrides: Partial<SessionState> = {}): SessionState {
  return {
    messages: [],
    active_draft: null,
    participants: [],
    presence_user_ids: [],
    current_user_id: 0,
    ...overrides,
  }
}

function makeMessage(overrides: Partial<Message> = {}): Message {
  return {
    id: "1",
    turn_index: 1,
    role: "assistant",
    content: {},
    plaintext: "",
    status: "pending",
    error_detail: null,
    started_at: null,
    completed_at: null,
    created_at: new Date().toISOString(),
    ...overrides,
  }
}

describe("sessionReducer — chat stream", () => {
  it("session.state replaces the whole state", () => {
    const prev = makeState({ messages: [makeMessage()] })
    const replacement = makeState({ current_user_id: 42 })
    const next = sessionReducer(prev, {
      event: "session.state",
      data: replacement,
    } as WsEvent)
    expect(next).toBe(replacement)
  })

  it("chat.stream_start flips a matching message to streaming", () => {
    const m = makeMessage({ id: "7", status: "pending" })
    const prev = makeState({ messages: [m] })
    const next = sessionReducer(prev, {
      event: "chat.stream_start",
      data: { message_id: "7", turn_index: 3 },
    } as WsEvent)
    expect(next.messages).toHaveLength(1)
    expect(next.messages[0].status).toBe("streaming")
  })

  it("chat.stream_start for an unknown id CREATES the assistant message (upsert)", () => {
    const m = makeMessage({ id: "7", role: "user", status: "complete" })
    const prev = makeState({ messages: [m] })
    const next = sessionReducer(prev, {
      event: "chat.stream_start",
      data: { message_id: "99", turn_index: 5 },
    } as WsEvent)
    expect(next.messages).toHaveLength(2)
    expect(next.messages[1]).toMatchObject({
      id: "99",
      role: "assistant",
      status: "streaming",
      plaintext: "",
      turn_index: 5,
    })
  })

  it("chat.delta appends text to plaintext", () => {
    const m = makeMessage({ id: "7", plaintext: "Hello" })
    const prev = makeState({ messages: [m] })
    const next = sessionReducer(prev, {
      event: "chat.delta",
      data: { message_id: "7", text: " world" },
    } as WsEvent)
    expect(next.messages[0].plaintext).toBe("Hello world")
  })

  it("chat.stream_complete replaces plaintext and marks complete", () => {
    const m = makeMessage({ id: "7", plaintext: "stale partial", status: "streaming" })
    const prev = makeState({ messages: [m] })
    const next = sessionReducer(prev, {
      event: "chat.stream_complete",
      data: { message_id: "7", plaintext: "final answer" },
    } as WsEvent)
    expect(next.messages[0].plaintext).toBe("final answer")
    expect(next.messages[0].status).toBe("complete")
  })

  it("chat.stream_error sets error_detail and status=error", () => {
    const m = makeMessage({ id: "7", status: "streaming" })
    const prev = makeState({ messages: [m] })
    const next = sessionReducer(prev, {
      event: "chat.stream_error",
      data: { message_id: "7", detail: "cancelled" },
    } as WsEvent)
    expect(next.messages[0].status).toBe("error")
    expect(next.messages[0].error_detail).toBe("cancelled")
  })

  it("chat.stream_cancelled stamps a partial-length detail", () => {
    const m = makeMessage({ id: "7", status: "streaming" })
    const prev = makeState({ messages: [m] })
    const next = sessionReducer(prev, {
      event: "chat.stream_cancelled",
      data: { message_id: "7", partial_len: 142 },
    } as WsEvent)
    expect(next.messages[0].status).toBe("error")
    expect(next.messages[0].error_detail).toMatch(/142/)
  })

  it("chat.tool_use appends a tool row carrying the block as its content", () => {
    // The block IS the content the UI pairs and renders on — dropping the
    // frame (the old no-op) meant a running agent's tool calls only appeared
    // after a manual reload, which is precisely when you want to see them.
    const prev = makeState({ messages: [makeMessage()] })
    const next = sessionReducer(prev, {
      event: "chat.tool_use",
      data: {
        parent_message_id: null,
        tool_message_id: "seq:64",
        turn_index: 64,
        block: { id: "toolu_1", name: "Bash", input: { command: "ls" }, text: "" },
      },
    } as WsEvent)
    expect(next.messages).toHaveLength(2)
    const row = next.messages[1]
    expect(row.role).toBe("tool_use")
    expect(row.id).toBe("seq:64")
    expect(row.turn_index).toBe(64)
    expect(row.content).toEqual({
      id: "toolu_1",
      name: "Bash",
      input: { command: "ls" },
      text: "",
    })
  })

  it("chat.tool_result carries the result body as plaintext", () => {
    const prev = makeState({ messages: [] })
    const next = sessionReducer(prev, {
      event: "chat.tool_result",
      data: {
        parent_message_id: null,
        tool_message_id: "seq:128",
        turn_index: 128,
        block: { tool_use_id: "toolu_1", is_error: false, text: "a.txt" },
      },
    } as WsEvent)
    expect(next.messages[0].role).toBe("tool_result")
    expect(next.messages[0].plaintext).toBe("a.txt")
    expect(next.messages[0].status).toBe("complete")
  })

  it("a failed tool result is marked error so the pair renders as one", () => {
    const next = sessionReducer(makeState(), {
      event: "chat.tool_result",
      data: {
        parent_message_id: null,
        tool_message_id: "seq:128",
        turn_index: 128,
        block: { tool_use_id: "toolu_1", is_error: true, text: "boom" },
      },
    } as WsEvent)
    expect(next.messages[0].status).toBe("error")
  })

  it("a re-delivered tool frame upserts instead of doubling the row", () => {
    // Reconnect catch-up and a retried post both re-ship rows; a duplicated
    // tool_use would leave one copy permanently stuck showing "running…".
    const frame = {
      event: "chat.tool_use",
      data: {
        parent_message_id: null,
        tool_message_id: "seq:64",
        turn_index: 64,
        block: { id: "toolu_1", name: "Bash", input: {}, text: "" },
      },
    } as WsEvent
    const once = sessionReducer(makeState(), frame)
    const twice = sessionReducer(once, frame)
    expect(twice.messages).toHaveLength(1)
  })

  it("a tool frame without an ordinal still lands after the newest row", () => {
    const prev = makeState({ messages: [makeMessage({ turn_index: 7 })] })
    const next = sessionReducer(prev, {
      event: "chat.tool_use",
      data: { parent_message_id: null, tool_message_id: "t1", block: {} },
    } as WsEvent)
    expect(next.messages[1].turn_index).toBe(8)
  })
})

describe("sessionReducer — drafts", () => {
  it("draft.updated keeps local body when echo's last_editor matches current_user_id", () => {
    // Echo-suppression: server echo arrives stale relative to the user's
    // own keystrokes; reducer must keep the local body and only accept
    // metadata. This is the most subtle branch in the file.
    const prev = makeState({
      current_user_id: 5,
      active_draft: { ...baseDraft, body: "local typing", version: 3 },
    })
    const next = sessionReducer(prev, {
      event: "draft.updated",
      data: {
        ...baseDraft,
        body: "stale server echo",
        last_editor: 5,
        version: 3,
      } as Draft,
    } as WsEvent)
    expect(next.active_draft?.body).toBe("local typing")
    expect(next.active_draft?.version).toBe(3)
  })

  it("draft.updated carries the server's visibility into active_draft even while keeping the local body", () => {
    // The drift check in useSessionSocket (`current.visibility !==
    // typingVisibilityRef.current`) compares against THIS field — if the
    // echo-suppression branch never updated it, that check would compare
    // against a permanently stale value.
    const prev = makeState({
      current_user_id: 5,
      active_draft: { ...baseDraft, body: "local typing", version: 3, visibility: "live" },
    })
    const next = sessionReducer(prev, {
      event: "draft.updated",
      data: {
        ...baseDraft,
        body: "stale server echo",
        last_editor: 5,
        version: 4,
        visibility: "hidden",
      } as Draft,
    } as WsEvent)
    expect(next.active_draft?.body).toBe("local typing")
    expect(next.active_draft?.visibility).toBe("hidden")
  })

  it("draft.updated accepts the body when another user is editing", () => {
    const prev = makeState({
      current_user_id: 5,
      active_draft: { ...baseDraft, body: "old", last_editor: 7 },
    })
    const next = sessionReducer(prev, {
      event: "draft.updated",
      data: {
        ...baseDraft,
        body: "their text",
        last_editor: 7,
        version: 2,
      } as Draft,
    } as WsEvent)
    expect(next.active_draft?.body).toBe("their text")
  })

  it("draft.committed inserts the optimistic user message and clears the draft body", () => {
    // canopy adaptation: NO assistant placeholder here (draft.committed has
    // no assistant id) — only the user message is inserted; the assistant is
    // upserted later on chat.stream_start.
    const prev = makeState({
      active_draft: { ...baseDraft, body: "the prompt" },
      messages: [makeMessage({ id: "1", turn_index: 1 })],
    })
    const next = sessionReducer(prev, {
      event: "draft.committed",
      data: { user_message_id: "100", draft_id: "d1" },
    } as WsEvent)
    expect(next.messages).toHaveLength(2)
    expect(next.messages[1]).toMatchObject({
      id: "100",
      role: "user",
      plaintext: "the prompt",
      turn_index: 2,
    })
    // active_draft.body cleared so Enter doesn't re-send the same turn.
    expect(next.active_draft?.body).toBe("")
  })

  it("draft.committed then chat.stream_start makes the assistant reply visible", () => {
    // The load-bearing sequence: commit inserts the user msg, stream_start
    // upserts the assistant row, delta/complete fill it in.
    let s = makeState({ active_draft: { ...baseDraft, body: "hi" } })
    s = sessionReducer(s, {
      event: "draft.committed",
      data: { user_message_id: "u1", draft_id: "d1" },
    } as WsEvent)
    s = sessionReducer(s, {
      event: "chat.stream_start",
      data: { message_id: "a1", turn_index: 2 },
    } as WsEvent)
    s = sessionReducer(s, {
      event: "chat.stream_complete",
      data: { message_id: "a1", plaintext: "hello there" },
    } as WsEvent)
    expect(s.messages.map((m) => m.role)).toEqual(["user", "assistant"])
    expect(s.messages[1].plaintext).toBe("hello there")
    expect(s.messages[1].status).toBe("complete")
  })

  it("draft.discarded clears matching draft body", () => {
    const prev = makeState({
      active_draft: { ...baseDraft, id: "d1", body: "draft text" },
    })
    const next = sessionReducer(prev, {
      event: "draft.discarded",
      data: { draft_id: "d1" },
    } as WsEvent)
    expect(next.active_draft?.body).toBe("")
  })
})

describe("sessionReducer — presence", () => {
  it("presence.joined adds a user_id idempotently", () => {
    const prev = makeState({ presence_user_ids: [1, 2] })
    const next = sessionReducer(prev, {
      event: "presence.joined",
      data: { user_id: 3 },
    } as WsEvent)
    expect(next.presence_user_ids.sort()).toEqual([1, 2, 3])

    // Second join is a no-op (Set semantics).
    const after = sessionReducer(next, {
      event: "presence.joined",
      data: { user_id: 3 },
    } as WsEvent)
    expect(after.presence_user_ids.filter((id) => id === 3)).toHaveLength(1)
  })

  it("presence.left filters out the user_id", () => {
    const prev = makeState({ presence_user_ids: [1, 2, 3] })
    const next = sessionReducer(prev, {
      event: "presence.left",
      data: { user_id: 2 },
    } as WsEvent)
    expect(next.presence_user_ids).toEqual([1, 3])
  })
})

describe("sessionReducer — session.error draft_version_mismatch", () => {
  it("rolls active_draft back to the server's reported version + body", () => {
    const prev = makeState({
      active_draft: { ...baseDraft, version: 9, body: "stale local" },
    })
    const next = sessionReducer(prev, {
      event: "session.error",
      data: {
        message: "version mismatch",
        code: "draft_version_mismatch",
        detail: { current_version: 11, current_body: "server body" },
      },
    } as WsEvent)
    expect(next.active_draft?.version).toBe(11)
    expect(next.active_draft?.body).toBe("server body")
  })

  it("non-version-mismatch errors are no-ops to state (side-effect handled by hook)", () => {
    const prev = makeState({
      active_draft: { ...baseDraft, body: "x" },
    })
    const next = sessionReducer(prev, {
      event: "session.error",
      data: { message: "something else", code: "other" },
    } as WsEvent)
    expect(next).toBe(prev)
  })
})

describe("sessionReducer — live/durable reconciliation", () => {
  const liveToolUse = {
    event: "chat.tool_use",
    data: {
      parent_message_id: null,
      tool_message_id: "seq:-1",
      turn_index: -1,
      block: { id: "toolu_9", name: "Bash", input: { command: "ls" }, text: "" },
    },
  } as WsEvent

  const durableToolUse = {
    event: "chat.tool_use",
    data: {
      parent_message_id: null,
      tool_message_id: "42",
      turn_index: 128,
      block: { id: "toolu_9", name: "Bash", input: { command: "ls" }, text: "" },
    },
  } as WsEvent

  it("a durable row REPLACES the live placeholder for the same tool call", () => {
    // The same call arrives twice by design — live from a hook (no ordinal) and
    // durably from the transcript. They share only tool_use_id, so without
    // reconciling on it the user sees every tool call twice.
    const live = sessionReducer(makeState(), liveToolUse)
    expect(live.messages).toHaveLength(1)
    const settled = sessionReducer(live, durableToolUse)
    expect(settled.messages).toHaveLength(1)
  })

  it("the surviving row takes the durable identity, not the placeholder's", () => {
    // Otherwise later updates key on a `seq:-1` that no longer means anything.
    const settled = sessionReducer(
      sessionReducer(makeState(), liveToolUse),
      durableToolUse,
    )
    expect(settled.messages[0].id).toBe("42")
    expect(settled.messages[0].turn_index).toBe(128)
  })

  it("reconciles tool_result on tool_use_id too", () => {
    const mk = (id: string, turn_index: number) =>
      ({
        event: "chat.tool_result",
        data: {
          parent_message_id: null,
          tool_message_id: id,
          turn_index,
          block: { tool_use_id: "toolu_9", is_error: false, text: "a.txt" },
        },
      }) as WsEvent
    const settled = sessionReducer(
      sessionReducer(makeState(), mk("seq:-1", -1)),
      mk("77", 192),
    )
    expect(settled.messages).toHaveLength(1)
    expect(settled.messages[0].id).toBe("77")
  })

  it("two different tool calls stay two rows", () => {
    const other = {
      event: "chat.tool_use",
      data: {
        parent_message_id: null,
        tool_message_id: "seq:-1b",
        turn_index: -1,
        block: { id: "toolu_OTHER", name: "Read", input: {}, text: "" },
      },
    } as WsEvent
    const next = sessionReducer(sessionReducer(makeState(), liveToolUse), other)
    expect(next.messages).toHaveLength(2)
  })

  it("a new live call never rewrites an earlier row that still holds seq:-1", () => {
    // Every live row from an older server is `seq:-1`. Matching on that id put
    // the running call into the FIRST such row — above the previous reply.
    const reply = {
      event: "chat.stream_start",
      data: { message_id: "a1", turn_index: 200 },
    } as WsEvent
    const nextCall = {
      event: "chat.tool_use",
      data: {
        parent_message_id: null,
        tool_message_id: "seq:-1",
        turn_index: -1,
        block: { id: "toolu_NEXT", name: "", input: {}, status: "pending" },
      },
    } as WsEvent
    const s = [liveToolUse, reply, nextCall].reduce(sessionReducer, makeState())
    expect(s.messages.map((m) => m.id)).toEqual(["seq:-1", "a1", "seq:-1"])
    expect((s.messages[0].content as { id: string }).id).toBe("toolu_9")
    expect((s.messages[2].content as { id: string }).id).toBe("toolu_NEXT")
    expect(s.messages[2].turn_index).toBe(201)
  })

  it("a late live frame does not hand a settled row back its placeholder id", () => {
    const s = [durableToolUse, liveToolUse].reduce(sessionReducer, makeState())
    expect(s.messages).toHaveLength(1)
    expect(s.messages[0].id).toBe("42")
    expect(s.messages[0].turn_index).toBe(128)
  })

  it("a row with no correlation id still falls back to matching on message id", () => {
    const noId = {
      event: "chat.tool_use",
      data: { parent_message_id: null, tool_message_id: "t1", block: {} },
    } as WsEvent
    const next = sessionReducer(sessionReducer(makeState(), noId), noId)
    expect(next.messages).toHaveLength(1)
  })
})

describe("sessionReducer — pending → complete lifecycle", () => {
  const mk = (status: string, id = "seq:-1") =>
    ({
      event: "chat.tool_use",
      data: {
        parent_message_id: null,
        tool_message_id: id,
        turn_index: -1,
        block: { id: "toolu_LIVE", name: "Bash", input: { command: "npm test" }, status, text: "" },
      },
    }) as WsEvent

  it("a pending row from PreToolUse appears immediately, with no result", () => {
    // The whole point: a long tool call should read as RUNNING, not as nothing
    // happening. Before PreToolUse was forwarded, the row only appeared once the
    // call had already finished.
    const next = sessionReducer(makeState(), mk("pending"))
    expect(next.messages).toHaveLength(1)
    expect(next.messages[0].role).toBe("tool_use")
    expect(next.messages[0].content.status).toBe("pending")
    // No tool_result row — that's what makes ToolCallPair render "running…".
    expect(next.messages.some((m) => m.role === "tool_result")).toBe(false)
  })

  it("the completed row REPLACES the pending one rather than doubling it", () => {
    const pending = sessionReducer(makeState(), mk("pending"))
    const done = sessionReducer(pending, mk("complete", "seq:-1"))
    expect(done.messages).toHaveLength(1)
    expect(done.messages[0].content.status).toBe("complete")
  })

  it("the durable transcript row then supersedes both", () => {
    // Three deliveries of one call — pending hook, completed hook, transcript —
    // must converge on a single row carrying the durable identity.
    const durable = {
      event: "chat.tool_use",
      data: {
        parent_message_id: null,
        tool_message_id: "991",
        turn_index: 4096,
        block: { id: "toolu_LIVE", name: "Bash", input: { command: "npm test" }, text: "" },
      },
    } as WsEvent
    const settled = sessionReducer(
      sessionReducer(sessionReducer(makeState(), mk("pending")), mk("complete")),
      durable,
    )
    expect(settled.messages).toHaveLength(1)
    expect(settled.messages[0].id).toBe("991")
    expect(settled.messages[0].turn_index).toBe(4096)
  })
})

describe("sessionReducer — a web send arriving twice", () => {
  it("does not render the same message twice at two different ordinals", () => {
    // THE live bug: a web send writes its row at a DENSE index
    // (_next_index), then the agent reads it and the transcript re-ships the
    // same text at a COMPOSITE ordinal. Different index, different id, so
    // matching on turn_index alone missed and the message appeared twice — while
    // a reload showed it once, because get_or_create dedupes server-side.
    const seeded = makeState({
      messages: [
        makeMessage({ id: "501", turn_index: 37, role: "user", plaintext: "try one more time" }),
      ],
    })
    const fromTranscript = {
      event: "chat.user_message",
      data: { message_id: "902", turn_index: 144448, plaintext: "try one more time" },
    } as WsEvent
    const next = sessionReducer(seeded, fromTranscript)
    expect(next.messages).toHaveLength(1)
    // And it adopts the durable ordinal, so it sorts where a reload puts it.
    expect(next.messages[0].turn_index).toBe(144448)
    expect(next.messages[0].id).toBe("902")
  })

  it("meets its echo when the runner appended the attachment note and dropped the line breaks", () => {
    // The live bug: a send with a screenshot stayed at the bottom
    // as "pending" while its echo rendered above, because the echo carried the
    // runner's attachment note, glued on with no line break.
    const seeded = makeState({
      messages: [
        makeMessage({ id: "501", turn_index: 37, role: "user", status: "pending",
                      plaintext: "why is this here?\nsee [Image #1]" }),
      ],
    })
    const next = sessionReducer(seeded, {
      event: "chat.user_message",
      data: { message_id: "902", turn_index: 144448,
              plaintext: "why is this here? see [Image #1]The user attached the following file. " +
                "Read it with the Read tool before replying:- [Image #1] /Users/x/.canopy/attachments/a/1.png" },
    } as WsEvent)
    expect(next.messages).toHaveLength(1)
    expect(next.messages[0].id).toBe("902")
    expect(next.messages[0].status).toBe("complete")
  })

  it("meets its echo when code from before the chat's move arrived with it", () => {
    const seeded = makeState({
      messages: [makeMessage({ id: "501", turn_index: 37, role: "user", status: "pending", plaintext: "carry on" })],
    })
    const next = sessionReducer(seeded, {
      event: "chat.user_message",
      data: { message_id: "902", turn_index: 144448,
              plaintext: "carry on\n\n[canopy] Code from before this chat moved computers has arrived: /a is now " +
                "at /b. It was not here until now. Nothing else in your folder changed." },
    } as WsEvent)
    expect(next.messages.map((m) => m.id)).toEqual(["902"])
  })

  it("a genuine repeat sent much later is still its own row", () => {
    // The dedupe must not swallow real repetition — only the tail is compared.
    const many = Array.from({ length: 9 }, (_, i) =>
      makeMessage({ id: `u${i}`, turn_index: i, role: "user", plaintext: i === 0 ? "yes" : `m${i}` }),
    )
    const next = sessionReducer(makeState({ messages: many }), {
      event: "chat.user_message",
      data: { message_id: "new", turn_index: 500, plaintext: "yes" },
    } as WsEvent)
    expect(next.messages).toHaveLength(10)
  })

  it("keeps the record's provenance, so a compaction summary is known live", () => {
    const next = sessionReducer(makeState(), {
      event: "chat.user_message",
      data: { message_id: "9", turn_index: 9, plaintext: "This session is being continued…",
              record: { compact_summary: true } },
    } as WsEvent)
    expect(next.messages[0].content.record).toEqual({ compact_summary: true })
  })

  it("an empty-text frame never collapses onto another empty row", () => {
    const seeded = makeState({
      messages: [makeMessage({ id: "1", turn_index: 1, role: "user", plaintext: "" })],
    })
    const next = sessionReducer(seeded, {
      event: "chat.user_message",
      data: { message_id: "2", turn_index: 2, plaintext: "" },
    } as WsEvent)
    expect(next.messages).toHaveLength(2)
  })
})

describe("blocked — the agent is waiting on YOU", () => {
  it("renders as its own state, not as working", () => {
    const state = sessionReducer(makeState(), {
      event: "session.activity",
      data: { state: "blocked" },
    });
    expect(state.activity).toBe("blocked");
  });

  it("clears once the agent produces a row again", () => {
    // Notification fires on the way INTO a wait and nothing fires on the way
    // out — approving a permission prompt emits no hook at all. A row is the
    // only proof the wait ended, so without this the chip says "needs you" for
    // the rest of the turn, long after you answered.
    const blocked = sessionReducer(makeState(), {
      event: "session.activity",
      data: { state: "blocked" },
    });
    const after = sessionReducer(blocked, {
      event: "chat.tool_use",
      data: {
        parent_message_id: null,
        tool_message_id: "m1",
        turn_index: 3,
        block: { id: "toolu_1", name: "Bash" },
      },
    });
    expect(after.activity).toBe("working");
  });

  it("is not cleared by traffic that proves nothing about the agent", () => {
    // A teammate typing, or presence churn, says nothing about whether the
    // agent is still waiting for an answer.
    const blocked = sessionReducer(makeState(), {
      event: "session.activity",
      data: { state: "blocked" },
    });
    const after = sessionReducer(blocked, {
      event: "presence.joined",
      data: { user_id: 2, display_name: "Someone" },
    });
    expect(after.activity).toBe("blocked");
  });
});

describe("the dialog an agent is blocked on", () => {
  const MENU = {
    question: "Do you want to proceed?",
    title: "Bash command",
    body: "rm target.txt",
    options: [{ number: 1, label: "Yes" }, { number: 2, label: "No" }],
  };

  it("is carried with the blocked state", () => {
    const state = sessionReducer(makeState(), {
      event: "session.activity",
      data: { state: "blocked", menu: MENU },
    });
    expect(state.menu?.options).toHaveLength(2);
    expect(state.menu?.body).toBe("rm target.txt");
  });

  it("is dropped when the agent starts producing again", () => {
    // Buttons that answer a dialog no longer on screen send a stray keystroke
    // into the prompt — worse than showing nothing.
    const blocked = sessionReducer(makeState(), {
      event: "session.activity",
      data: { state: "blocked", menu: MENU },
    });
    const after = sessionReducer(blocked, {
      event: "chat.tool_use",
      data: { parent_message_id: null, tool_message_id: "m1", turn_index: 3, block: { id: "t1" } },
    });
    expect(after.activity).toBe("working");
    expect(after.menu).toBeUndefined();
  });

  it("is cleared by a later activity frame that says the agent is not waiting", () => {
    const blocked = sessionReducer(makeState(), {
      event: "session.activity",
      data: { state: "blocked", menu: MENU },
    });
    const idle = sessionReducer(blocked, { event: "session.activity", data: { state: "idle" } });
    expect(idle.menu).toBeUndefined();
  });

  it("survives a blocked frame that carries no menu", () => {
    // The hook path reports `blocked` WITHOUT a menu — it deliberately does not
    // read the screen. Treating that as a
    // retraction would erase a menu the snapshot or the session report had
    // already supplied, which is every menu we now have.
    const blocked = sessionReducer(makeState(), {
      event: "session.activity",
      data: { state: "blocked", menu: MENU },
    });
    const again = sessionReducer(blocked, { event: "session.activity", data: { state: "blocked" } });
    expect(again.menu?.question).toBe("Do you want to proceed?");
  });

  it("arrives in the connect snapshot, not only in a live frame", () => {
    // THE fix for "when I click on the session I don't see the menu". Activity
    // frames are view-only and reach a client only if it was connected when
    // they fired; you open the session precisely because it stopped.
    const state = sessionReducer(makeState(), {
      event: "session.state",
      data: makeState({ activity: "blocked", menu: MENU }),
    });
    expect(state.menu?.question).toBe("Do you want to proceed?");
  });

  it("appears while you are already watching, via its own frame", () => {
    const state = sessionReducer(makeState(), {
      event: "session.menu",
      data: { menu: MENU },
    });
    expect(state.menu?.options).toHaveLength(2);
  });

  it("is retracted when somebody answers at the keyboard", () => {
    // `menu: null` from the session report. Buttons that outlive their dialog
    // press a number into what is now an ordinary prompt, where the agent reads
    // a bare "1" as an instruction.
    const blocked = sessionReducer(makeState(), {
      event: "session.menu",
      data: { menu: MENU },
    });
    const cleared = sessionReducer(blocked, { event: "session.menu", data: { menu: null } });
    expect(cleared.menu).toBeUndefined();
  });

  it("keeps an option's description, which is often the whole difference", () => {
    const state = sessionReducer(makeState(), {
      event: "session.menu",
      data: {
        menu: {
          question: "How should the run proceed?",
          options: [
            { number: 1, label: "Proceed to Phase 4", description: "nothing reaches a real LLO" },
            { number: 2, label: "Stop the run here", description: "end at the Phase 3 boundary" },
          ],
        },
      },
    });
    expect(state.menu?.options[0].description).toContain("real LLO");
  });
});

describe("session.stop — whether the stop actually landed", () => {
  const base = (over: Partial<SessionState> = {}): SessionState => ({
    messages: [],
    active_draft: null,
    participants: [],
    presence_user_ids: [],
    current_user_id: 1,
    ...over,
  });

  it("records a requested stop without claiming it worked", () => {
    const out = sessionReducer(base(), {
      event: "session.stop",
      data: { state: "requested" },
    } as WsEvent);
    expect(out.stopState).toBe("requested");
  });

  it("keeps the agent WORKING when the stop failed", () => {
    // The whole point of a separate axis. A failed stop leaves the agent running,
    // and both facts have to survive together — collapsing them into `activity`
    // loses whichever one loses the race, and it was always the stop.
    const out = sessionReducer(base({ activity: "working" }), {
      event: "session.stop",
      data: { state: "failed" },
    } as WsEvent);
    expect(out.stopState).toBe("failed");
    expect(out.activity).toBe("working");
  });

  it("a new turn clears a stale stop outcome", () => {
    // "your stop did not take" pinned over fresh work is a warning about
    // something the human has already moved on from.
    const out = sessionReducer(base({ stopState: "failed" }), {
      event: "chat.stream_start",
      data: { message_id: "m1" },
    } as WsEvent);
    expect(out.stopState).toBeUndefined();
  });
});

describe("per-person drafts", () => {
  it("draft.typing upserts a peer by author and an empty body removes it", () => {
    let s = sessionReducer(makeState(), {
      event: "draft.typing",
      data: { author: { id: 2, name: "Bo" }, body: "hi", at: null },
    } as WsEvent);
    s = sessionReducer(s, {
      event: "draft.typing",
      data: { author: { id: 2, name: "Bo" }, body: "hi there", at: null },
    } as WsEvent);
    expect(s.peer_drafts).toEqual([{ author: { id: 2, name: "Bo" }, body: "hi there", at: null }]);
    s = sessionReducer(s, {
      event: "draft.typing",
      data: { author: { id: 2, name: "Bo" }, body: "", at: null },
    } as WsEvent);
    expect(s.peer_drafts).toEqual([]);
  });

  it("keeps an empty-body row when the server says the person is still typing", () => {
    // `typing`/`hidden` visibility withholds the words but not the fact of
    // typing — the row must survive rather than being read as "sent/cleared".
    const s = sessionReducer(makeState(), {
      event: "draft.typing",
      data: { author: { id: 2, name: "Bo" }, body: "", at: null, typing: true },
    } as WsEvent);
    expect(s.peer_drafts).toEqual([
      { author: { id: 2, name: "Bo" }, body: "", at: null, typing: true },
    ]);
  });

  it("removes the row when the body is empty and typing is not true", () => {
    let s = sessionReducer(makeState(), {
      event: "draft.typing",
      data: { author: { id: 2, name: "Bo" }, body: "", at: null, typing: true },
    } as WsEvent);
    s = sessionReducer(s, {
      event: "draft.typing",
      data: { author: { id: 2, name: "Bo" }, body: "", at: null, typing: false },
    } as WsEvent);
    expect(s.peer_drafts).toEqual([]);
  });

  it("presence.left drops that person's typing row", () => {
    let s = sessionReducer(makeState(), {
      event: "draft.typing",
      data: { author: { id: 2, name: "Bo" }, body: "x", at: null },
    } as WsEvent);
    s = sessionReducer(s, { event: "presence.left", data: { user_id: 2 } } as WsEvent);
    expect(s.peer_drafts).toEqual([]);
  });

  it("session.queued replaces the whole list", () => {
    const q = {
      turn_id: "t1",
      client_id: "c1",
      author: { name: "Bo", user_id: 2 },
      text: "yo",
      sent_at: "2026-09-26T00:00:00Z",
      state: "queued" as const,
    };
    let s = sessionReducer(makeState(), {
      event: "session.queued",
      data: { queued: [q] },
    } as WsEvent);
    expect(s.queued).toEqual([q]);
    s = sessionReducer(s, { event: "session.queued", data: { queued: [] } } as WsEvent);
    expect(s.queued).toEqual([]);
  });

  it("chat.user_message keeps the author", () => {
    const s = sessionReducer(makeState(), {
      event: "chat.user_message",
      data: { message_id: "m1", turn_index: 5, plaintext: "hi", author: { name: "Bo", user_id: 2 } },
    } as WsEvent);
    expect(s.messages.at(-1)?.author).toEqual({ name: "Bo", user_id: 2 });
  });
});

describe("sessionReducer — two people saying the same thing (final review I5)", () => {
  const yes = (over: Partial<Message>) =>
    makeMessage({ role: "user", plaintext: "yes", status: "complete", ...over })

  it("two confirmed 'yes' rows from different authors stay two", () => {
    const seeded = makeState({
      messages: [yes({ id: "a1", turn_index: 10, author: { name: "Alice", user_id: 1 } })],
    })
    const next = sessionReducer(seeded, {
      event: "chat.user_message",
      data: { message_id: "b1", turn_index: 20, plaintext: "yes", author: { name: "Bo", user_id: 2 } },
    } as WsEvent)
    expect(next.messages).toHaveLength(2)
    expect(next.messages.map((m) => m.author?.name)).toEqual(["Alice", "Bo"])
  })

  it("a confirmed unauthored row is not adopted by someone else's line", () => {
    const seeded = makeState({ messages: [yes({ id: "a1", turn_index: 10 })] })
    const next = sessionReducer(seeded, {
      event: "chat.user_message",
      data: { message_id: "b1", turn_index: 20, plaintext: "yes", author: { name: "Bo", user_id: 2 } },
    } as WsEvent)
    expect(next.messages).toHaveLength(2)
  })

  it("an optimistic pending 'yes' still reconciles with its echo", () => {
    const seeded = makeState({
      current_user_id: 1,
      messages: [yes({ id: "local:c1", turn_index: 3, status: "pending", content: { client_id: "c1" } })],
    })
    const next = sessionReducer(seeded, {
      event: "chat.user_message",
      data: { message_id: "901", turn_index: 144448, plaintext: "yes", author: { name: "Alice", user_id: 1 } },
    } as WsEvent)
    expect(next.messages).toHaveLength(1)
    expect(next.messages[0].id).toBe("901")
    expect(next.messages[0].status).toBe("complete")
  })

  it("an echo carrying the send's client_id meets its row even past the recent-text window", () => {
    // Words alone are a guess, and the guess only looks at the last
    // few user rows. The nonce is exact wherever the row sits.
    const mine = yes({ id: "local:c1", turn_index: 3, status: "pending", content: { client_id: "c1" } })
    const later = Array.from({ length: 8 }, (_, i) =>
      yes({ id: `u${i}`, turn_index: 10 + i, plaintext: `other ${i}`, author: { name: "Bo", user_id: 2 } }))
    const seeded = makeState({ current_user_id: 1, messages: [mine, ...later] })
    const next = sessionReducer(seeded, {
      event: "chat.user_message",
      data: { message_id: "901", turn_index: 144448, plaintext: "yes", client_id: "c1",
              author: { name: "Alice", user_id: 1 } },
    } as WsEvent)
    expect(next.messages).toHaveLength(9)
    const row = next.messages.find((m) => m.id === "901")
    expect(row?.status).toBe("complete")
    expect(row?.content?.client_id).toBe("c1")
  })

  it("a receipted send (transient id) still reconciles with its transcript echo", () => {
    // A transcript-sourced send writes no durable row; its receipt carries a
    // `transient:` id, so the row is still waiting for the line the agent read.
    const seeded = makeState({
      current_user_id: 1,
      messages: [yes({ id: "transient:abc", turn_index: 3, content: { client_id: "c1" } })],
    })
    const next = sessionReducer(seeded, {
      event: "chat.user_message",
      data: { message_id: "901", turn_index: 144448, plaintext: "yes", author: { name: "Alice", user_id: 1 } },
    } as WsEvent)
    expect(next.messages).toHaveLength(1)
  })

  it("my pending 'yes' is not taken by a teammate's 'yes'", () => {
    const seeded = makeState({
      current_user_id: 1,
      messages: [yes({ id: "local:c1", turn_index: 3, status: "pending", content: { client_id: "c1" } })],
    })
    const next = sessionReducer(seeded, {
      event: "chat.user_message",
      data: { message_id: "b1", turn_index: 20, plaintext: "yes", author: { name: "Bo", user_id: 2 } },
    } as WsEvent)
    expect(next.messages).toHaveLength(2)
    expect(next.messages[0].id).toBe("local:c1")
  })

  it("a snapshot's sealed copy of my send replaces it, matched by the send's nonce", () => {
    // A private conversation's row has no words to compare and sits at the
    // transcript's ordinal; only `client_id` says it is this send.
    const seeded = makeState({
      current_user_id: 1,
      messages: [yes({ id: "local:c1", turn_index: 1, status: "pending", content: { client_id: "c1" } })],
    })
    const sealed = makeMessage({ id: "901", role: "user", turn_index: 0, plaintext: "",
                                 content: { redacted: "sensitive", client_id: "c1" } })
    const next = sessionReducer(seeded, {
      event: "session.state",
      data: makeState({ current_user_id: 1, messages: [sealed] }),
    } as WsEvent)
    expect(next.messages.map((m) => m.id)).toEqual(["901"])
  })
})
