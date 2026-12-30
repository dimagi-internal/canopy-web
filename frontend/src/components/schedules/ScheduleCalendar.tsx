import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Button, Loading } from 'canopy-ui/ui';
import { PageHeader } from '@/components/PageHeader';
import type { Schedule, ScheduleWeekItem } from "@/api/schedules";
import { getScheduleWeek } from "@/api/schedules";
import { getAgent } from "@/api/agents";
import { listTriggers, type Trigger } from "@/api/triggers";
import { TriggerEditor } from "@/components/agents/TriggerEditor";
import { bucketByDay, matchesFilters, type Filters } from "./calendarGrid";

const DAY_LABELS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];

/** Monday 00:00 local of the week containing `d`. */
function mondayOf(d: Date): Date {
  const x = new Date(d);
  x.setHours(0, 0, 0, 0);
  const dow = (x.getDay() + 6) % 7; // Mon=0
  x.setDate(x.getDate() - dow);
  return x;
}

function timeLabel(d: Date): string {
  return d.toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" });
}

/** Reads no props: which workspaces it spans is decided by the ROUTE it's on
 * (flat /schedules → all; /w/:ws/schedules → that one), handled transparently
 * by the api client's tenant-rewrite middleware. */
export function ScheduleCalendar({ showWorkspaceFilter }: { showWorkspaceFilter: boolean }) {
  const [weekStart, setWeekStart] = useState(() => mondayOf(new Date()));
  const [items, setItems] = useState<ScheduleWeekItem[] | null>(null);
  const [error, setError] = useState("");
  const [filters, setFilters] = useState<Filters>({ agent: null, workspace: null });
  const [editing, setEditing] = useState<{ agentSlug: string; agentName?: string; clis?: readonly string[]; schedule: Schedule | Trigger; isAdmin: boolean } | null>(null);
  const lastOpened = useRef(0);

  // This page has no agent to hand, so it asks: the editor gets what the Triggers tab gives
  // it (`agent.is_admin`), and read-only is what it shows when that can't be told. The week lists a
  // schedule without whether it asks first or what its job may do, so the whole trigger is read too;
  // without it the editor leaves those as they are.
  async function openEditor(schedule: Schedule) {
    const opened = ++lastOpened.current;
    const slug = schedule.agent_slug;
    const [agent, whole] = await Promise.all([
      getAgent(slug).catch(() => null),
      listTriggers(slug).then((all) => all.find((t) => t.id === schedule.id), () => undefined),
    ]);
    if (opened !== lastOpened.current) return;
    setEditing({ agentSlug: slug, agentName: agent?.name, clis: agent?.clis, schedule: whole ?? schedule, isAdmin: Boolean(agent?.is_admin) });
  }

  const load = useCallback(async () => {
    setItems(null);
    try {
      setItems(await getScheduleWeek(weekStart.toISOString()));
      setError("");
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to load");
      setItems([]);
    }
  }, [weekStart]);

  useEffect(() => { void load(); }, [load]);

  const shown = useMemo(() => (items ?? []).filter((i) => matchesFilters(i, filters)), [items, filters]);
  const columns = useMemo(() => bucketByDay(shown, weekStart), [shown, weekStart]);

  const agents = useMemo(
    () => [...new Set((items ?? []).map((i) => i.schedule.agent_slug))].sort(),
    [items],
  );
  const workspaces = useMemo(
    () => [...new Set((items ?? []).map((i) => i.workspace_slug).filter(Boolean))].sort() as string[],
    [items],
  );

  const tz = Intl.DateTimeFormat().resolvedOptions().timeZone;

  function shiftWeek(days: number) {
    const d = new Date(weekStart);
    d.setDate(d.getDate() + days);
    setWeekStart(mondayOf(d));
  }

  return (
    <div>
      <PageHeader
        title="Schedule"
        subtitle={<>Week of {weekStart.toLocaleDateString(undefined, { month: "short", day: "numeric" })} · times in {tz}</>}
        actions={<div className="flex items-center gap-1">
          <Button onClick={() => shiftWeek(-7)}
            variant="outline">←</Button>
          <Button onClick={() => setWeekStart(mondayOf(new Date()))}
            variant="outline">This week</Button>
          <Button onClick={() => shiftWeek(7)}
            variant="outline">→</Button>
        </div>}
      />

      <div className="mb-3 flex flex-wrap gap-2 text-xs">
        <FilterRow label="Agent" value={filters.agent} options={agents}
          onChange={(v) => setFilters((f) => ({ ...f, agent: v }))} />
        {showWorkspaceFilter && (
          <FilterRow label="Workspace" value={filters.workspace} options={workspaces}
            onChange={(v) => setFilters((f) => ({ ...f, workspace: v }))} />
        )}
      </div>

      {error && <p className="mb-3 text-sm text-destructive">{error}</p>}
      {items === null ? (!error && <Loading />) : (
        <div className="grid grid-cols-1 gap-2 sm:grid-cols-7">
          {columns.map((col) => (
            <div key={col.index} className="rounded border border-border bg-card">
              <div className="border-b border-border px-2 py-1 text-xs font-medium text-muted-foreground">
                {DAY_LABELS[col.index]} {col.date.getDate()}
              </div>
              <ul className="min-h-16 space-y-1 p-1">
                {col.fires.map((f, i) => (
                  <li key={i}>
                    <button type="button"
                      onClick={() => void openEditor(f.item.schedule)}
                      className="min-h-11 w-full rounded bg-muted px-1.5 py-1 text-left text-xs hover:bg-primary/10 sm:min-h-0">
                      <span className="font-medium text-foreground">{timeLabel(f.when)}</span>{" "}
                      <span className="text-foreground-secondary">{f.item.schedule.agent_slug}</span>
                      <div className="truncate text-foreground-secondary">{f.item.schedule.name}</div>
                    </button>
                  </li>
                ))}
                {col.fires.length === 0 && <li className="px-1.5 py-1 text-xs text-foreground-subtle">—</li>}
              </ul>
            </div>
          ))}
        </div>
      )}

      {editing && (
        <TriggerEditor
          agentSlug={editing.agentSlug}
          agentName={editing.agentName}
          agentClis={editing.clis}
          canSetJob={editing.isAdmin}
          trigger={editing.schedule}
          onClose={() => setEditing(null)}
          onSaved={() => { setEditing(null); void load(); }}
        />
      )}
    </div>
  );
}

function FilterRow({ label, value, options, onChange }: {
  label: string; value: string | null; options: string[]; onChange: (v: string | null) => void;
}) {
  if (options.length === 0) return null;
  return (
    <label className="flex items-center gap-1">
      <span className="text-muted-foreground">{label}</span>
      <select value={value ?? ""} onChange={(e) => onChange(e.target.value || null)}>
        <option value="">All</option>
        {options.map((o) => <option key={o} value={o}>{o}</option>)}
      </select>
    </label>
  );
}
