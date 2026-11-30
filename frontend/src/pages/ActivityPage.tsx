import { useCallback, useEffect, useMemo, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { WorkspaceBadge } from "@/components/WorkspaceBadge";
import { PageHeader } from "@/components/PageHeader";
import { EmptyState, EmptyValue } from "@/components/EmptyState";
import { ActorChip } from "@/components/people/ActorChip";
import { listTurns } from "@/api/turns";
import { EventLedger } from "@/components/activity/EventLedger";
import { JobLog } from "@/components/activity/JobLog";
import { EventLogTable, McpCallsTable } from "@/components/activity/WorkspaceLogs";
import { relativeAge } from "@/lib/relativeAge";
import { runsInLabel, triggerLabel } from "@/lib/vocabulary";
import { PhoneLine, Td, Th, Tr } from '@/components/DataTable'
import {
  type Turn,
  type TurnFilters,
  agentLabel,
  originLabel,
  launcherOf,
  matchesTurnFilters,
  statusToken,
} from "@/components/activity/turnLog";

const LIMIT = 20;

/** Mounted at BOTH /activity (all my workspaces) and /w/:workspace/activity
 * (that workspace). Same component; the api client picks the scope from the
 * URL. Read-only log of the last 20 fired turns. Sibling of the Schedule page:
 * schedules are what WILL fire, this is what DID. */
const TABS = [
  { id: "turns", label: "Runs" },
  { id: "events", label: "Event log" },
  { id: "mcp", label: "MCP calls" },
] as const;

export default function ActivityPage() {
  // ?log= picks the log, so a link can open the one you mean.
  const [params, setParams] = useSearchParams();
  const log = TABS.some((t) => t.id === params.get("log")) ? params.get("log")! : "turns";
  const [turns, setTurns] = useState<Turn[] | null>(null);
  const [error, setError] = useState("");
  // ?agent= and ?status= seed the filters, so an alert's "See failed turns" opens on them.
  const [filters, setFilters] = useState<TurnFilters>(() => ({
    agent: params.get("agent"), origin: null, status: params.get("status"),
  }));
  const [expanded, setExpanded] = useState<string | null>(null);

  const load = useCallback(async () => {
    setTurns(null);
    try {
      setTurns(await listTurns(LIMIT));
      setError("");
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to load");
      setTurns([]);
    }
  }, []);

  useEffect(() => { void load(); }, [load]);

  const shown = useMemo(
    () => (turns ?? []).filter((t) => matchesTurnFilters(t, filters)),
    [turns, filters],
  );
  const agents = useMemo(
    () => [...new Set((turns ?? []).map(agentLabel))].sort(),
    [turns],
  );
  const origins = useMemo(
    () => [...new Set((turns ?? []).map((t) => t.origin))].sort(),
    [turns],
  );
  const statuses = useMemo(
    () => [...new Set((turns ?? []).map((t) => t.status))].sort(),
    [turns],
  );

  const tz = Intl.DateTimeFormat().resolvedOptions().timeZone;
  const now = new Date();

  return (
    <div>
      <PageHeader
        title="Activity"
        subtitle={`What happened in this workspace, newest first. ${log === "turns" ? `Last ${LIMIT} runs · ` : ""}Times in ${tz}.`}
        actions={
          <button type="button" onClick={() => void load()}
            className="rounded border border-border px-2 py-1 text-sm text-foreground hover:bg-muted">
            Refresh
          </button>
        }
      />

      <nav className="mb-3 flex gap-1 border-b border-border text-sm" aria-label="Logs">
        {TABS.map((t) => (
          <button key={t.id} type="button"
            onClick={() => setParams((p) => { const n = new URLSearchParams(p); if (t.id === "turns") n.delete("log"); else n.set("log", t.id); return n; })}
            aria-current={log === t.id ? "page" : undefined}
            className={`-mb-px border-b-2 px-3 py-1.5 ${log === t.id ? "border-primary text-foreground" : "border-transparent text-muted-foreground hover:text-foreground"}`}>
            {t.label}
          </button>
        ))}
      </nav>

      {log === "events" && <EventLogTable />}
      {log === "mcp" && <McpCallsTable />}
      {log === "turns" && (<>
      <div className="mb-3 flex flex-wrap gap-2 text-xs">
        <FilterRow label="Agent" value={filters.agent} options={agents}
          onChange={(v) => setFilters((f) => ({ ...f, agent: v }))} />
        <FilterRow label="Trigger" value={filters.origin} options={origins} display={triggerLabel}
          onChange={(v) => setFilters((f) => ({ ...f, origin: v }))} />
        <FilterRow label="Status" value={filters.status} options={statuses}
          onChange={(v) => setFilters((f) => ({ ...f, status: v }))} />
      </div>

      {error && <p className="text-sm text-destructive">{error}</p>}

      {!error && (turns === null ? (
        <SkeletonRows />
      ) : shown.length === 0 ? (
        <NoRuns hasTurns={(turns ?? []).length > 0} />
      ) : (
        <div className="overflow-x-auto rounded border border-border">
          <table className="w-full text-sm">
            <thead>
              <Tr rule="bottom" head="xs">
                <Th density="roomy" hideBelow="sm">Time</Th>
                <Th density="roomy">Agent</Th>
                <Th density="roomy" hideBelow="sm">Trigger</Th>
                <Th density="roomy" hideBelow="sm" title="Where it ran (hover a row for the runner's name)">Runs in</Th>
                <Th density="roomy">Status</Th>
              </Tr>
            </thead>
            <tbody>
              {shown.map((t) => (
                <TurnRow key={t.id} turn={t} now={now}
                  open={expanded === t.id}
                  onToggle={() => setExpanded((cur) => (cur === t.id ? null : t.id))} />
              ))}
            </tbody>
          </table>
        </div>
      ))}
      </>)}
    </div>
  );
}

function TurnRow({ turn, now, open, onToggle }: {
  turn: Turn; now: Date; open: boolean; onToggle: () => void;
}) {
  return (
    <>
      <Tr rule="bottom-last" onClick={onToggle}
        className="cursor-pointer hover:bg-muted">
        <Td density="roomy" tone="secondary" hideBelow="sm" title={new Date(turn.created_at).toLocaleString()}>
          {relativeAge(turn.created_at, now, { seconds: false })}
        </Td>
        <Td density="roomy" tone="foreground">
          <span className="inline-flex items-center gap-1.5">
            {turn.agent_slug ? <ActorChip actor={{ kind: "agent", slug: turn.agent_slug }} /> : agentLabel(turn)}
            <WorkspaceBadge workspace={turn.workspace_slug} />
          </span>
          {/* A phone's card: when, what started it and where it ran, the columns hidden below sm. */}
          <PhoneLine data-testid={`phone-line-${turn.id}`}>
            <span>{relativeAge(turn.created_at, now, { seconds: false })}</span>
            <span>{originLabel(turn, { launcher: false })}</span>
            {runsInLabel(turn.claimed_by_location, turn.claimed_by_owner_name) && (
              <span>{runsInLabel(turn.claimed_by_location, turn.claimed_by_owner_name)}</span>
            )}
          </PhoneLine>
        </Td>
        <Td density="roomy" tone="muted" hideBelow="sm">
          <span className="inline-flex min-w-0 items-center gap-1.5">
            <span title={turn.origin}>{originLabel(turn, { launcher: false })}</span>
            {launcherOf(turn) && <>· <ActorChip actor={{ kind: "person", email: launcherOf(turn)! }} /></>}
          </span>
        </Td>
        <Td density="roomy" tone="secondary" hideBelow="sm" title={turn.claimed_by_name ? `Runner: ${turn.claimed_by_name}` : undefined}>
          {runsInLabel(turn.claimed_by_location, turn.claimed_by_owner_name) || <EmptyValue />}
        </Td>
        <Td density="roomy">
          <span className={`inline-block rounded border px-1.5 py-0.5 text-xs ${statusToken(turn.status)}`}>
            {turn.status}
          </span>
        </Td>
      </Tr>
      {open && (
        <Tr rule="bottom" className="bg-card">
          <Td density="roomy" colSpan={5}>
            {turn.content_hidden ? (
              <p className="text-xs text-muted-foreground">
                This run's details are visible to whoever started it, the agent's admins, and workspace admins.
              </p>
            ) : turn.job ? (
              <>
                <p className="mb-1 text-xs text-muted-foreground">Job: {turn.job} from {turn.job_repo}</p>
                <JobLog turnId={turn.id} resultNote={turn.result_note} status={turn.status} />
              </>
            ) : (
              <EventLedger turnId={turn.id} />
            )}
          </Td>
        </Tr>
      )}
    </>
  );
}

function FilterRow({ label, value, options, onChange, display = (o) => o }: {
  label: string; value: string | null; options: string[]; onChange: (v: string | null) => void;
  display?: (option: string) => string;
}) {
  return (
    <label className="flex items-center gap-1">
      <span className="text-muted-foreground">{label}</span>
      <select
        className="min-h-11 rounded border border-input bg-input px-1.5 py-1 text-foreground sm:min-h-0"
        value={value ?? ""}
        onChange={(e) => onChange(e.target.value || null)}
      >
        <option value="">All</option>
        {options.map((o) => (<option key={o} value={o}>{display(o)}</option>))}
      </select>
    </label>
  );
}

function SkeletonRows() {
  return (
    <div className="space-y-2" aria-busy="true">
      {Array.from({ length: 6 }).map((_, i) => (
        <div key={i} className="h-8 animate-pulse rounded bg-muted" />
      ))}
    </div>
  );
}

function NoRuns({ hasTurns }: { hasTurns: boolean }) {
  return hasTurns ? (
    <EmptyState title="No runs match these filters." />
  ) : (
    <EmptyState title="No runs yet.">
      Runs appear here: from a schedule, an email, a message on the web, or one started by hand.
    </EmptyState>
  );
}
