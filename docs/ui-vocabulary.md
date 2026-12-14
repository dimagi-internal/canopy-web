# UI vocabulary

The words canopy-web shows people, one per concept. Code, API fields and logs keep their
own names (`turn`, `runner`, `turn_mode`); this file is about what a **person reads on a
screen**. When two screens disagree, the term here wins. A new concept gets a row here before
it gets a label in the UI.

Chosen to match what people already learned from the agent products they use (GitHub
Copilot, Linear, Devin, Claude Code, ChatGPT, OpenAI's Agents SDK, LangGraph, Copilot
Studio), so a newcomer arrives with the word already in their head. Evidence for each row is
at the bottom.

## The terms

| Concept | Say | Don't say on screen | Why |
|---|---|---|---|
| A piece of work with an agent: its messages, what it did, its state | **Session** | chat, conversation, thread, turn log | The agent-work products all say session (GitHub Copilot agent sessions, Linear `AgentSession`, Devin sessions, Claude Code sessions). "Chat" and "conversation" are what consumer assistants call pure Q&A; a canopy session also runs tools, waits on approvals and outlives the tab. |
| Starting one | **Ask \<agent\>** (button / box), creating a session | New chat | The action is the person's intent (ask the agent for something); the thing it creates is a session. One verb everywhere an agent can be reached. |
| One unit of execution: the agent picking up a message or a trigger and working until it stops or needs someone | **Run** | turn | LangGraph and the OpenAI Agents SDK both call one execution a run (the SDK: "one run = one turn of your app"). "Turn" is chat-protocol jargon. Lists of them are **Activity**; counts are "Runs (7 days)", "Last run". |
| What a run was triggered by | **Web**, **Email**, **Slack**, **Schedule**, **API**, **API (ace-web)**, **Task**, **Local** (a person's own Claude Code session), **Site** (a message a host site relayed) | `canopy_web_chat`, `canopy_scheduler`, `api` | Show a person's words for the source; the enum stays in Details. |
| Something an agent needs from a person | **Waiting on you** (the one list and the one count), each item one of: **Approval**, **Question**, **Review** | parked on you, ask, decide, request, interruption | OpenAI's SDK and LangChain call a held action an approval (approve / reject); Linear calls a clarifying ask a question. One list, one query, the same count on Home and on Tasks. |
| How independently an agent may act | **Approval mode**: **Asks first (manual)** / **Acts on its own (auto)** | "Manual" / "Auto" alone, turn mode | Codex calls this the approval policy and Claude Code permission modes. "Manual" alone reads like "a person does it by hand", the opposite of what it means, so the plain words lead; the code word follows in brackets so the screen matches the docs, the API and the CLI. Every place a mode is chosen uses the same switch (`TurnModeSwitch`). |
| Steering a running session | **Reply** (to the session) | send to runner, relay | GitHub calls it steering; for a newcomer "reply" is the plain word. |
| A tracked piece of work, owned by a person or an agent | **Task** | issue, card, item | Already canopy's term; Linear and GitHub keep it for the same thing. Giving a task to an agent is **Assign to \<agent\>**. |
| A container of related work, knowledge and people | **Project** | — | ChatGPT and Claude both use Projects this way. |
| An agent's reusable instructions for a kind of job | **Skill** | prompt, procedure | Anthropic's term (instructions plus optional scripts, loaded when the task calls for it). |
| An agent's or a person's access to an outside system (Gmail, Salesforce, an MCP server) | **Connector** | connection, capability, host site, MCP server, integration | Anthropic and ChatGPT both call MCP-backed access connectors. "Connected" stays fine as a state ("Salesforce · connected"). |
| What an agent knows from documents | **Knowledge** | knowledge base (KB), corpus | Copilot Studio's term; short and plain. |
| Where a session runs | **Runs in:** *Canopy cloud* / *\<name\>'s computer* | runner, cloud-ec2-live, local, `· local` | GitHub splits cloud and local sessions; Cursor says Cloud Agents. The runner's name belongs in Details and in admin screens, where **Runner** stays the term. **Shown to operators only** (admins and up of the workspace, `useOperatorCheck`): the Sessions list, Activity's Runs in column and runner tooltip, and the "Run on" step of Ask \<agent\>. Shown to every member, "\<name\>'s computer" on every row read as "\<name\> does the work" or "my data runs on their laptop". |
| A person or an agent shown anywhere | **One chip**: avatar, display name, a small "Agent" tag for agents | email in one place, handle in another, slug in a third | One identity, one look. Emails appear only where an address is the point (members, invites). |
| Someone in only some of a workspace's apps, at an app role | **App member** ("App member: Home (household)") | guest, outside collaborator | "Guest" reads as look-only, but an app member usually reads and writes; "app member" names where their membership stops. The stored role is still `guest`; nothing on a screen says it. |
| An org's space | **Workspace** | tenant, org | Already canopy's term. A row from a child workspace carries a **workspace chip**. |

## Words kept, but only where they are the point

- **Runner**, **Triggers**, **Capabilities**, **Turn mode**, **MCP server**: admin and
  operator screens (Settings, Topology, an agent's Settings), never a member's everyday view.
- **Huddle**, **Triage**, **Learning**: canopy's own features. Each needs a one-line subtitle the
  first time it appears on a page, and never appears as a bare noun in a column header.

## Rules that follow

1. **One concept, one word, on every screen.** A rename happens everywhere at once, or not at all.
2. **Counts with the same label run the same query**, and every count links to the list it counts.
3. **A status is a chip with a person's word** ("Running", "Waiting on you", "Done", "Failed"),
   the same set on Sessions, Activity and Tasks. One map holds the words for all three,
   `frontend/src/lib/statusWords.ts::statusWord`, drawn by `frontend/src/components/StatusChip.tsx`:
   - a **run**: Queued, Starting, Running, Waiting on you, Done, Failed, Missed (a schedule slot
     that never ran), Interrupted (its computer stopped answering mid-run), Cancelled;
   - a **session**: Running, Waiting on you, **Stalled** (it says it is running but has written
     nothing for half an hour; `sessionDisplay.ts` decides when), Idle, Computer offline,
     Computer paused;
   - a **task**: its status category's name (Triage, Backlog, Todo, In progress, Done, Canceled),
     or the workspace's own name for it.
4. **An empty value is "—"**; an absent thing is a sentence ("No projects yet").
5. **Internal names go behind Details**: ids, enums, runner names, template versions.

`frontend/src/uiVocabulary.test.ts` fails when a retired word from the table reaches a member's
screen: in JSX text, in a prose string of any `.ts`/`.tsx` file ("turn" included, "Chat" as a
heading), or as a raw `{x.status}` / `{x.origin}` child. A screen where this doc keeps a word gets
an exemption for that one rule, on that one line, with the reason (`EXEMPT`); the screens not yet
reworded are counted in `NOT_YET`, a list that only shrinks.

## Evidence

- Sessions: [GitHub Copilot: track agent sessions](https://docs.github.com/en/copilot/how-tos/use-copilot-agents/coding-agent/track-copilot-sessions),
  [Linear: agent interaction (AgentSession, activities, delegate)](https://linear.app/developers/agent-interaction),
  [Claude Code: sessions](https://code.claude.com/docs/en/sessions),
  [Devin handoff](https://docs.devin.ai/work-with-devin/devin-handoff),
  [OpenAI Agents SDK: sessions](https://openai.github.io/openai-agents-python/sessions/).
- Runs: [LangGraph: threads and runs](https://langchain-ai.github.io/langgraph/cloud/concepts/runs),
  [OpenAI Agents SDK: running agents](https://openai.github.io/openai-agents-python/running_agents/).
- Approvals: [OpenAI Agents SDK: human in the loop](https://openai.github.io/openai-agents-python/human_in_the_loop/),
  [LangChain: human in the loop](https://docs.langchain.com/oss/python/langchain/human-in-the-loop),
  [Introducing ambient agents (agent inbox)](https://blog.langchain.com/introducing-ambient-agents).
- Approval mode: [Codex: agent approvals and security](https://developers.openai.com/codex/agent-approvals-security.md),
  [Permission modes in Claude Code, Codex and Cursor](https://flaviocopes.com/ai-glossary/permission-modes/).
- Skills and connectors: [Claude: extend overview (connectors, skills, plugins)](https://claude.com/docs/extend/overview),
  [Claude: connectors](https://support.claude.com/en/collections/15399129-connectors),
  [ChatGPT Business release notes (connectors, apps)](https://help.openai.com/en/articles/11391654-chatgpt-business-release-notes).
- Knowledge and tools: [Copilot Studio: knowledge, tools and MCP servers](https://learn.microsoft.com/en-us/training/modules/understand-features-copilot-studio-agents/describe-knowledge-tools).
- Where agents run: [Cursor: Cloud Agents](https://cursor.com/docs/cloud-agent),
  [Codex: cloud environments](https://developers.openai.com/codex/cloud/environments).
