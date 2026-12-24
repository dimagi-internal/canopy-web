import { useCallback, useEffect, useRef, useState } from "react";
import {
  getSessionContext,
  getSessionInfo,
  getTurnContext,
  setCloseWhenFinished,
  type SessionContexts,
  type SessionInfo,
  type SessionInfoTurn,
  type TurnRanAs,
} from "@/api/chat";
import { useAuth } from "@/auth/AuthProvider";
import { relativeAge } from "@/lib/relativeAge";
import { triggerLabel } from "@/lib/vocabulary";
import { StatusChip } from "@/components/StatusChip";
import { Button, CopyButton, Loading } from "canopy-ui/ui";
import { cliLabel } from "@/lib/clis";
import { slackLabel, slackLinkTarget } from "@/lib/slackLinks";
import { Row, Section } from "./SessionInfoRows";
import { fleetMachineLabel, fleetMachinePath } from "./runnerEligibility";
import { SessionContextSection, TurnContextNowSection, TurnRanAsView, type Loaded } from "./TurnContextSections";
import { UNTITLED_SESSION } from './sessionDisplayTitle'
import { sessionTitle } from './privateConversation'

/**
 * "Session info", opened from the chat's ⋯ menu and the /ide row menu:
 * everything canopy stores about a session, read from one route
 * (`GET /api/canopy-sessions/{id}/info`).
 *
 * It exists to answer "where did this session come from?" without reading a
 * runner log. A dispatched session's name is only the slug of its brief
 * (`c-cc-ace-…`), and who sent it, through which credential and client, under
 * which parent and on which runner were all stored but shown nowhere.
 *
 * The sections are the questions in the order you ask them: what is it, who
 * started it, where it runs, what it did, the turns that drove it. "Raw" shows
 * and copies the whole record, so nothing stored is out of reach. Ids are
 * shown whole and copyable, because the usual next step is pasting one
 * somewhere else.
 */
export function SessionInfoPanel({ sessionId }: { sessionId: string }) {
  const [info, setInfo] = useState<SessionInfo | null>(null);
  const [error, setError] = useState("");
  const [raw, setRaw] = useState(false);
  // The two contexts: read once when the panel opens. A turn's is read only when that turn is opened.
  const [contexts, setContexts] = useState<Loaded<SessionContexts>>({ state: "loading" });
  const [turnContexts, setTurnContexts] = useState<Record<string, Loaded<TurnRanAs>>>({});
  const asked = useRef(new Set<string>());
  const current = useRef(sessionId);
  const auth = useAuth();
  const me = auth.user?.user_id ?? null;

  useEffect(() => {
    let cancelled = false;
    current.current = sessionId;
    asked.current = new Set();
    setContexts({ state: "loading" });
    setTurnContexts({});
    getSessionInfo(sessionId)
      .then((r) => !cancelled && setInfo(r))
      .catch((e) => !cancelled && setError(e instanceof Error ? e.message : "Could not load session info."));
    getSessionContext(sessionId)
      .then((r) => !cancelled && setContexts({ state: "done", data: r }))
      .catch(
        (e) =>
          !cancelled &&
          setContexts({ state: "error", message: e instanceof Error ? e.message : "Could not load what a run here may do." }),
      );
    return () => {
      cancelled = true;
    };
  }, [sessionId]);

  const openTurn = useCallback(
    (turnId: string) => {
      // Once per turn per panel: reopening a turn shows what was read, and only a failed read is asked again.
      if (asked.current.has(turnId)) return;
      asked.current.add(turnId);
      const sid = sessionId;
      setTurnContexts((m) => ({ ...m, [turnId]: { state: "loading" } }));
      getTurnContext(sid, turnId)
        .then((r) => sid === current.current && setTurnContexts((m) => ({ ...m, [turnId]: { state: "done", data: r } })))
        .catch((e) => {
          if (sid !== current.current) return;
          asked.current.delete(turnId);
          setTurnContexts((m) => ({
            ...m,
            [turnId]: { state: "error", message: e instanceof Error ? e.message : "Could not load what this run ran as." },
          }));
        });
    },
    [sessionId],
  );

  if (error) return <p className="text-[12px] text-destructive">{error}</p>;
  if (!info) return <Loading rows={2} />;

  const s = info.session;
  const b = info.binding;
  // The turn that started it: the oldest one listed when the list is complete.
  const first = info.turn_count <= info.turns.length ? info.turns[info.turns.length - 1] : undefined;
  const prov = (s.provenance ?? {}) as Record<string, unknown>;
  const activity = (s.activity ?? {}) as Record<string, unknown>;
  // Raw is everything the panel read: the session's record, its two contexts, and each turn's that was opened.
  const rawText = JSON.stringify(
    {
      ...info,
      context: contexts.state === "done" ? contexts.data : null,
      turn_contexts: Object.fromEntries(
        Object.entries(turnContexts).flatMap(([id, l]) => (l.state === "done" ? [[id, l.data]] : [])),
      ),
    },
    null,
    2,
  );

  return (
    <div data-testid="session-info" className="max-h-[70vh] space-y-4 overflow-y-auto pr-1 text-[12px]">
      <div className="flex justify-end gap-2">
        <Button
          variant="outline" size="xs"
          onClick={() => setRaw((r) => !r)}
          data-testid="session-info-raw-toggle"
        >
          {raw ? "Formatted" : "Raw"}
        </Button>
        <CopyButton text={rawText} variant="outline" resetMs={1200} title="Copy everything">Copy all</CopyButton>
      </div>

      {raw ? (
        <pre data-testid="session-info-raw" className="overflow-x-auto whitespace-pre-wrap break-all rounded bg-muted p-2 font-mono text-[11px]">
          {rawText}
        </pre>
      ) : (
        <>
          <Section title="Session">
            <Row label="Title" value={s.title || UNTITLED_SESSION} />
            <Row label="Id" value={s.id} mono copy />
            <Row label="With" value={s.agent_slug ? `agent ${s.agent_slug}` : s.project ? `repo ${s.project}` : "—"} />
            <Row label="Workspace" value={s.workspace} />
            <Row label="Status" value={s.status} />
            <Row label="Origin" value={originText(s)} />
            <Row label="Mode" value={s.turn_mode ? `${s.turn_mode}, started by ${s.turn_origin || "?"}` : ""} />
            <Row label="Created" value={when(s.created_at)} />
            <Row label="Last activity" value={when(s.last_activity_at)} />
            <Row label="Updated" value={when(info.updated_at)} />
            <Row label="Messages" value={String(info.message_count)} />
            <Row label="People" value={String(info.participant_count)} />
            {Object.keys(info.metadata ?? {}).length > 0 && (
              <Row label="Metadata" value={JSON.stringify(info.metadata)} mono />
            )}
          </Section>

          <TurnContextNowSection loaded={contexts} />

          {contexts.state === "done" && (
            <SessionContextSection facts={contexts.data.session_context} binding={b} me={me} />
          )}

          <Section title="Where it came from">
            <Row label="Opened by" value={s.created_by ?? info.contact ?? (first ? "" : "a runner (no person)")} />
            {first && (
              <>
                <Row label="Asked by" value={initiatorText(first)} />
                <Row label="Sent as" value={first.enqueued_by_email ?? ""} />
                <Row label="Via" value={`${first.origin}${first.initiator.via ? ` · ${first.initiator.via}` : ""}`} />
                <Row label="Verified" value={first.initiator.assurance} />
              </>
            )}
            <Row label="Credential" value={credentialText(prov.credential ?? first?.provenance?.credential)} />
            <Row label="Client" value={str(prov.client ?? first?.provenance?.client)} />
            <Row label="User agent" value={str(prov.user_agent ?? first?.provenance?.user_agent)} />
            <Row label="Request id" value={str(prov.request_id ?? first?.provenance?.request_id)} mono copy />
            <Row label="MCP tool" value={str(prov.mcp_tool ?? first?.provenance?.mcp_tool)} />
            <Row label="Parent session" value={s.parent_session_id ?? ""} mono copy href={s.parent_session_id ? `/ide/${s.parent_session_id}` : undefined} />
            <Row label="Parent run" value={s.parent_turn_id ?? ""} mono copy />
            <Row label="Parent task" value={s.parent_task} mono copy />
            <Row label="Parent Claude session" value={s.parent_claude_session} mono copy />
            {prov.parent != null && <Row label="Parent (as sent)" value={JSON.stringify(prov.parent)} mono />}
            {first?.prompt && <Row label="Brief" value={first.prompt.slice(0, 400) + (first.prompt.length > 400 ? "…" : "")} />}
          </Section>

          <Section title="When it closes">
            <ClosingRows
              key={s.id}
              closing={info.closing}
              closed={s.status === "archived"}
              onSet={async (enabled) => {
                await setCloseWhenFinished(s.id, enabled);
                const fresh = await getSessionInfo(s.id);
                if (s.id === current.current) setInfo(fresh);
              }}
            />
          </Section>

          <Section title="Ownership">
            <div data-testid="session-info-ownership">
              <Row label="Owned" value={ownershipText(s)} />
              <Row label="Relation" value={s.relation ?? ""} />
              <Row label="Owner agent" value={s.owner_agent_slug ?? ""} />
              <Row label="Reaper" value={s.reap_state === "needs_judgment" ? "needs a decision: close or hand off" : s.reap_state ?? ""} />
            </div>
            {(info.children ?? []).length > 0 && (
              <ul className="space-y-0.5" data-testid="session-info-children">
                {(info.children ?? []).map((c) => (
                  <li key={c.id} className="flex gap-2">
                    <a href={`/ide/${c.id}`} className="truncate underline">{sessionTitle(c)}</a>
                    <span className="text-muted-foreground">
                      {[c.relation, c.ownership, c.status === "archived" ? "closed" : ""].filter(Boolean).join(" · ")}
                    </span>
                  </li>
                ))}
              </ul>
            )}
            {(info.carried_approvals ?? []).length > 0 && (
              <ul className="space-y-0.5" data-testid="session-info-carried-approvals">
                {(info.carried_approvals ?? []).map((a) => (
                  <li key={a.turn_id}>
                    {when(a.at)} · {a.dispatched_by} carried {a.approved_by}'s approval to {a.agent_slug}
                    {a.scope ? ` for: ${a.scope}` : ""}
                  </li>
                ))}
              </ul>
            )}
            {(info.ownership_log ?? []).length > 0 && (
              <ul className="space-y-0.5" data-testid="session-info-ownership-log">
                {(info.ownership_log ?? []).map((e, i) => (
                  <li key={i} className="text-muted-foreground">
                    {when(e.at)} · {e.actor} · {e.kind.replace(/_/g, " ")}
                    {e.handoff_to ? ` → ${e.handoff_to}` : ""}
                    {e.reason ? ` — ${e.reason}` : ""}
                  </li>
                ))}
              </ul>
            )}
          </Section>

          <Section title="Where it runs">
            {s.cli && (
              <div data-testid="session-info-cli">
                <Row label="Agent CLI" value={cliLabel(s.cli)} />
              </div>
            )}
            {b ? (
              <>
                <Row
                  label="Runner"
                  value={b.runner_name ? `${b.runner_name}${b.runner_kind ? ` (${b.runner_kind})` : ""} · ${s.runner_status ?? "?"}` : "unbound"}
                />
                {s.runner_fleet && (
                  <Row
                    label="Runner fleet"
                    value={fleetMachineLabel(s.runner_fleet)}
                    href={fleetMachinePath(s.runner_fleet)}
                    testId="session-info-fleet"
                  />
                )}
                <Row label="Host" value={b.host} />
                <Row label="emdash project" value={b.emdash_project} mono />
                <Row label="emdash task" value={b.session_key} mono copy />
                <Row label="Thread key" value={b.thread_key} mono copy />
                <Row label="Claude session" value={b.transcript_id} mono copy />
                <Row label="Task uid" value={b.task_uid} mono copy />
                <Row label="Board task" value={b.agent_task_ext_id} mono />
                <Row label="Runner status" value={[b.status, b.agent_status].filter(Boolean).join(" · ")} />
                <Row label="Summary" value={b.summary} />
                <Row label="Moved from" value={b.transferred_from_name ? `${b.transferred_from_name}, ${when(b.transferred_at)}` : ""} />
                <Row label="Last reported" value={when(b.reported_at)} />
                <Row label="Last seen live" value={when(b.live_seen_at)} />
                <Row label="Last interacted" value={when(b.last_interacted_at)} />
              </>
            ) : s.turn_runner_name ? (
              <Row label="Runner" value={`${s.turn_runner_name} · ran its turns, not bound to it`} />
            ) : (
              <p className="text-muted-foreground">No runner has backed this session yet.</p>
            )}
            <Row label="GitHub identity" value={githubIdentityText(info.github_identity)} />
            {s.slack && (
              <Row label="Slack" value={slackLabel(s.slack)} href={s.slack.app_url || s.slack.url || undefined}
                target={slackLinkTarget()} />
            )}
          </Section>

          {Object.keys(activity).length > 0 && (
            <Section title="What it did">
              {Object.entries(activity).map(([k, v]) => (
                <Row key={k} label={k} value={activityText(v)} mono />
              ))}
            </Section>
          )}

          <Section title={`Runs (${info.turn_count > info.turns.length ? `latest ${info.turns.length} of ${info.turn_count}` : info.turn_count})`}>
            {info.turns.length === 0 ? (
              <p className="text-muted-foreground">No run has driven this session yet.</p>
            ) : (
              <ul className="space-y-1">
                {info.turns.map((t) => (
                  <TurnRow key={t.id} turn={t} ranAs={turnContexts[t.id]} onOpen={openTurn} />
                ))}
              </ul>
            )}
          </Section>
        </>
      )}
    </div>
  );
}

const CLOSING: { value: string; enabled: boolean | null; label: string }[] = [
  { value: "auto", enabled: null, label: "Canopy decides" },
  { value: "on", enabled: true, label: "When its work is finished" },
  { value: "off", enabled: false, label: "Only when a person closes it" },
];

/** `close_when_finished`, and what an open session set to close is waiting for. */
function ClosingRows({
  closing,
  closed,
  onSet,
}: {
  closing: SessionInfo["closing"];
  closed: boolean;
  onSet: (enabled: boolean | null) => Promise<void>;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const enabled = closing?.enabled ?? null;
  const current = CLOSING.find((c) => c.enabled === enabled) ?? CLOSING[0];
  return (
    <div data-testid="session-info-closing">
      <label className="flex items-center gap-2">
        <span className="text-muted-foreground">Closes itself</span>
        <select
          className="w-auto"
          value={current.value}
          disabled={busy || closed}
          onChange={(e) => {
            const next = CLOSING.find((c) => c.value === e.target.value) ?? CLOSING[0];
            setBusy(true);
            setError("");
            onSet(next.enabled)
              .catch((err) => setError(err instanceof Error ? err.message : "Could not change it."))
              .finally(() => setBusy(false));
          }}
        >
          {CLOSING.map((c) => (
            <option key={c.value} value={c.value}>{c.label}</option>
          ))}
        </select>
      </label>
      <Row label="Right now" value={closing?.now ?? ""} />
      {error && <p className="text-destructive">{error}</p>}
    </div>
  );
}

/** Who drives a child session and must end it, in a few words. */
export function ownershipText(s: {
  ownership?: string;
  owner_agent_slug?: string | null;
  handoff_to?: string | null;
  handoff_reason?: string;
}): string {
  if (s.ownership === "managed") return `managed by ${s.owner_agent_slug ?? "its parent agent"}`;
  if (s.ownership === "own") return s.owner_agent_slug ? `${s.owner_agent_slug}'s own work` : "its agent's own work";
  if (s.ownership === "handoff")
    return `handed to ${s.handoff_to ?? "a person"}${s.handoff_reason ? ` — ${s.handoff_reason}` : ""}`;
  return "";
}

/** Whose GitHub token this session's runs borrow, and why — the answer to "which agent's token is this?" */
export function githubIdentityText(g: { agent: string; source: string; repo: string }): string {
  if (g.source === "agent") return `${g.agent} — this session's own agent`
  if (g.source === "repo_default") return `${g.agent} — the default agent for the ${g.repo} repo`
  return g.repo
    ? `none — ${g.repo} has no default agent, so its runs get no GitHub token`
    : "none — no agent, so its runs get no GitHub token"
}

function TurnRow({
  turn: t,
  ranAs,
  onOpen,
}: {
  turn: SessionInfoTurn;
  ranAs: Loaded<TurnRanAs> | undefined;
  onOpen: (turnId: string) => void;
}) {
  const [open, setOpen] = useState(false);
  return (
    <li className="rounded border border-border" data-testid="session-info-turn">
      <button
        type="button"
        className="flex w-full items-center gap-2 px-2 py-1 text-left hover:bg-muted"
        onClick={() => {
          if (!open) onOpen(t.id);
          setOpen((o) => !o);
        }}
        aria-expanded={open}
      >
        <span className="text-muted-foreground">{open ? "▾" : "▸"}</span>
        <span className="shrink-0 tabular-nums text-muted-foreground" title={t.created_at}>{relativeAge(t.created_at)}</span>
        <span className="shrink-0" title={t.origin}>{triggerLabel(t.origin)}</span>
        <StatusChip kind="run" status={t.status} />
        <span className="truncate">{initiatorText(t)}</span>
      </button>
      {open && (
        <dl className="space-y-0.5 border-t border-border px-2 py-1">
          <div className="pb-1">
            <p className="mb-0.5 text-[11px] font-semibold uppercase tracking-wide text-muted-foreground">Run context</p>
            <TurnRanAsView loaded={ranAs} />
          </div>
          <Row label="Run id" value={t.id} mono copy />
          <Row label="Asked by" value={initiatorText(t)} />
          <Row label="Sent as" value={t.enqueued_by_email ?? ""} />
          <Row label="Verified" value={t.initiator.assurance} />
          <Row label="Credential" value={credentialText(t.provenance?.credential)} />
          <Row label="Client" value={str(t.provenance?.client)} />
          <Row label="Mode" value={t.turn_mode ? `${t.turn_mode}${t.turn_mode_basis ? ` (${t.turn_mode_basis})` : ""}` : ""} />
          <Row label="Runner" value={t.claimed_by_name ?? ""} />
          <Row label="Plugins loaded" value={t.claimed_by_name ? loadedPluginsText(t.loaded_plugins) : ""} testId="session-info-turn-plugins" />
          <Row label="Memory used" value={t.claimed_by_name && t.finished_at ? memoryUseText(t.memory_use) : ""} testId="session-info-turn-memory" />
          <Row label="Claude session" value={t.session_id} mono copy />
          <Row label="Claimed" value={when(t.claimed_at)} />
          <Row label="Finished" value={when(t.finished_at)} />
          <Row label="Parent session" value={t.parent_session_id ?? ""} mono copy href={t.parent_session_id ? `/ide/${t.parent_session_id}` : undefined} />
          <Row label="Parent run" value={t.parent_turn_id ?? ""} mono copy />
          <Row label="Parent Claude session" value={t.parent_claude_session} mono copy />
          {t.content_hidden ? (
            <p className="text-muted-foreground">Its content is hidden: you may not read this run's prompt.</p>
          ) : (
            <>
              <Row label="Prompt" value={t.prompt} />
              <Row label="Result" value={t.result_note} />
            </>
          )}
        </dl>
      )}
    </li>
  );
}

/** {"canopy@canopy": {version, sha}} → "canopy@canopy 0.2.920 (a1b2c3d4)", one per line.
 *  A turn its runner sent none for reads "not recorded": nothing is inferred from the runner. */
export function loadedPluginsText(v: unknown): string {
  if (!v || typeof v !== "object" || !Object.keys(v).length) return "not recorded";
  return Object.entries(v as Record<string, { version?: string; sha?: string }>)
    .map(([key, p]) => `${key} ${p?.version || "?"}${p?.sha ? ` (${p.sha.slice(0, 8)})` : ""}`)
    .join("\n");
}

const mb = (n: number) => (n >= 1024 ? `${(n / 1024).toFixed(1)} GB` : `${n} MB`);

/** What a run's processes used on its machine, and which programs held it at the peak.
 *  A run its runner did not measure reads "not recorded". */
export function memoryUseText(v: unknown): string {
  const m = (v ?? {}) as { peak_mb?: number; average_mb?: number; top?: { name: string; mb: number }[] };
  if (!m.peak_mb) return "not recorded";
  const average = m.average_mb ? `, ${mb(m.average_mb)} on average` : "";
  const top = (m.top ?? []).map((p) => `${p.name} ${mb(p.mb)}`).join(", ");
  return `${mb(m.peak_mb)} at its peak${average}${top ? `\nAt the peak: ${top}` : ""}`;
}

function when(iso: string | null | undefined): string {
  if (!iso) return "";
  return `${new Date(iso).toLocaleString()} (${relativeAge(iso)})`;
}

/** `origin` says which side created the row (canopy-web, or a runner that found it), not where
 *  the conversation began: a Slack or email caller's session is a web row. */
export function originText(s: { origin: string; turn_origin?: string }): string {
  if (s.origin === "runner") return "runner (discovered or dispatched)";
  if (s.turn_origin === "slack") return "web (opened from Slack)";
  if (s.turn_origin === "email") return "web (opened from email)";
  return "web (started in canopy)";
}

function str(v: unknown): string {
  return typeof v === "string" ? v : v == null ? "" : JSON.stringify(v);
}

/** {type, id, label} → "pat 47 · DIM-SI-W144"; a browser session reads "browser session". */
export function credentialText(v: unknown): string {
  if (!v || typeof v !== "object") return "";
  const c = v as Record<string, unknown>;
  if (c.type === "session") return "browser session";
  return [c.type, c.id, c.label].filter((x) => x !== null && x !== undefined && x !== "").join(" · ");
}

/** Who a turn was for: a person, a contact, or an agent. */
export function initiatorText(t: SessionInfoTurn): string {
  const i = t.initiator;
  const person = i.user ?? i.contact;
  if (person) return person.name && person.name !== person.email ? `${person.name} <${person.email}>` : person.email;
  if (i.agent) return `agent ${i.agent}`;
  return i.kind || "";
}

function activityText(v: unknown): string {
  if (Array.isArray(v)) return v.map((x) => (typeof x === "string" ? x : JSON.stringify(x))).join("\n");
  return str(v);
}
