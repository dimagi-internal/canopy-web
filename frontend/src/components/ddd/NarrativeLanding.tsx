import { useEffect, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { Button, confirmAction, Segmented, showNotice } from 'canopy-ui/ui'
import {
  deleteNarrative,
  deleteNarrativeVersion,
  deleteRun,
  getNarrative,
  setNarrativeVisibility,
  type DddNarrativeDetail,
  type DddNarrativeRun,
  type DddNarrativeVersion,
} from '@/api/ddd'
import { withBase } from '@/lib/basePath'
import { CutVideoList } from './CutVideoList'
import { NarrativeDiff } from './NarrativeDiff'
import { pairNarrationScenes } from './narrativeScenePairing'
import { useScopedPath } from '@/lib/scopedLinks'
import { fmtDate } from '@/lib/format'

/** Small ghost button that turns red on hover — the delete affordance. */
function DeleteButton({
  label,
  busy,
  onClick,
}: {
  label: string
  busy: boolean
  onClick: (e: React.MouseEvent) => void
}) {
  return (
    <Button
      onClick={onClick}
      disabled={busy}
      title={label}
      variant="destructive" size="xs" className="shrink-0"
    >
      {busy ? '…' : 'Delete'}
    </Button>
  )
}

function RunCard({
  slug,
  run,
  latest,
  onDeleted,
}: {
  slug: string
  run: DddNarrativeRun
  latest: boolean
  onDeleted: () => void
}) {
  const navigate = useNavigate()
  const scoped = useScopedPath()
  const [busy, setBusy] = useState(false)
  const href = `/ddd/${encodeURIComponent(slug)}/${encodeURIComponent(run.run_id)}`
  // The clean, shareable RELEASE (summary) page for this run. Offered only when
  // the run rendered something (video/deck) that the release page can show.
  const hasSummary = run.has_video || run.has_deck
  const summaryHref = withBase(
    scoped(`/ddd-release/${encodeURIComponent(slug)}/${encodeURIComponent(run.run_id)}`),
  )

  async function onDelete(e: React.MouseEvent) {
    e.stopPropagation()
    if (
      !(await confirmAction({ title: `Delete run ${run.run_id}?`, body: 'Its rendered video and deck files will be removed from Drive. This cannot be undone.', action: 'Delete', destructive: true }))
    )
      return
    setBusy(true)
    try {
      await deleteRun(run.run_id)
      onDeleted()
    } catch (err) {
      showNotice('It was not deleted', (err as Error).message || String(err))
      setBusy(false)
    }
  }

  return (
    <div
      role="link"
      tabIndex={0}
      onClick={() => navigate(href)}
      onKeyDown={(e) => e.key === 'Enter' && navigate(href)}
      className="group cursor-pointer rounded-xl border border-border bg-card p-4 transition-colors hover:border-input"
    >
      <div className="flex items-center justify-between gap-2">
        <span className="truncate font-mono text-sm text-foreground-secondary">{run.run_id}</span>
        <div className="flex shrink-0 items-center gap-2">
          {latest && (
            <span className="rounded bg-primary/15 px-1.5 py-0.5 text-[9px] text-primary">
              latest
            </span>
          )}
          {hasSummary && (
            <a
              href={summaryHref}
              target="_blank"
              rel="noopener noreferrer"
              onClick={(e) => e.stopPropagation()}
              title="Open the clean, shareable summary page for this run"
              className="shrink-0 rounded px-1.5 py-0.5 text-[11px] text-primary transition-colors hover:bg-primary/10"
            >
              Summary ↗
            </a>
          )}
          <DeleteButton label="Delete run" busy={busy} onClick={onDelete} />
        </div>
      </div>
      <div className="mt-2 flex flex-wrap items-center gap-2 text-[11px] text-muted-foreground">
        {run.gate && <span>{run.gate}</span>}
        {run.status && (
          <span className="rounded bg-muted px-1.5 py-0.5 text-foreground-secondary">{run.status}</span>
        )}
        <span>· {run.scene_count} scenes</span>
        {run.has_video && <span title="has video">🎬</span>}
        {run.has_deck && <span title="has deck">🖼️</span>}
        <span className="ml-auto">{fmtDate(run.latest_at)}</span>
      </div>
    </div>
  )
}

function VersionBlock({
  slug,
  version,
  previous,
  isCurrent,
  onChanged,
}: {
  slug: string
  version: DddNarrativeVersion
  previous?: DddNarrativeVersion
  isCurrent: boolean
  onChanged: () => void
}) {
  const [open, setOpen] = useState(isCurrent)
  const scoped = useScopedPath()
  const [busy, setBusy] = useState(false)
  const label = version.version != null ? `v${version.version}` : 'no narrative'
  // A recorded narrative is several short videos, one per cut: show
  // each beside what it says, instead of the whole story as one paragraph.
  const cuts = version.cuts ?? []
  const recorded = cuts.length > 0
  // How many scenes this version changed vs the one before it — the thing that
  // actually distinguishes two versions whose story line (the title) is identical.
  const changedScenes =
    previous && previous.narration.length > 0 && version.narration.length > 0
      ? pairNarrationScenes(previous.narration, version.narration).filter(
          (p) => p.status !== 'unchanged',
        ).length
      : null

  async function onDelete(e: React.MouseEvent) {
    e.stopPropagation()
    if (version.version == null) return
    const n = version.runs.length
    if (
      !(await confirmAction({ title: `Delete ${label}${version.title ? ` — "${version.title}"` : ''}?`, body: `This removes the version and its ${n} run${n === 1 ? '' : 's'} (rendered files included). This cannot be undone.`, action: 'Delete', destructive: true }))
    )
      return
    setBusy(true)
    try {
      await deleteNarrativeVersion(slug, version.version)
      onChanged()
    } catch (err) {
      showNotice('It was not deleted', (err as Error).message || String(err))
      setBusy(false)
    }
  }

  return (
    <section className="rounded-xl border border-border bg-background/30">
      <div className="flex items-center gap-2 px-4 py-3">
        <button
          onClick={() => setOpen((o) => !o)}
          className="flex min-w-0 flex-1 flex-wrap items-center gap-x-2 gap-y-1 text-left"
        >
          <span aria-hidden className="text-muted-foreground">
            {open ? '▾' : '▸'}
          </span>
          <span className="font-mono text-xs text-primary">{label}</span>
          {isCurrent && (
            <span className="rounded bg-primary/15 px-1.5 py-0.5 text-[9px] text-primary">
              current
            </span>
          )}
          <span className="truncate text-sm text-foreground-secondary">{version.title || ''}</span>
          {changedScenes != null && changedScenes > 0 && (
            <span className="shrink-0 rounded bg-warning/15 px-1.5 py-0.5 text-[10px] text-warning">
              {changedScenes} scene{changedScenes === 1 ? '' : 's'} changed
            </span>
          )}
          <span className="ml-auto shrink-0 text-[11px] text-muted-foreground">
            {version.runs.length} run{version.runs.length === 1 ? '' : 's'} ·{' '}
            {fmtDate(version.created_at)}
          </span>
        </button>
        {version.version != null && (
          <DeleteButton label="Delete version" busy={busy} onClick={onDelete} />
        )}
      </div>

      {open && (
        <div className="border-t border-border px-4 py-3">
          {version.story && !recorded && (
            <p className="mb-3 whitespace-pre-line text-sm leading-relaxed text-foreground-secondary">
              {version.story}
            </p>
          )}
          {previous && previous.narration.length > 0 && version.narration.length > 0 && (
            <NarrativeDiff
              before={previous.narration}
              after={version.narration}
              beforeLabel={previous.version != null ? `v${previous.version}` : 'previous'}
              afterLabel={label}
            />
          )}
          {version.video_url && (
            <video
              src={withBase(version.video_url)}
              controls
              preload="metadata"
              className="mb-3 w-full max-w-2xl rounded-lg border border-border bg-black"
            />
          )}
          {recorded && (
            <div className="mb-4">
              <h3 className="mb-3 text-[10px] font-semibold uppercase tracking-wider text-muted-foreground">
                Cuts
              </h3>
              <CutVideoList
                cuts={cuts}
                scenes={version.narration.map((n, i) => ({
                  id: n.id ?? `scene-${i}`,
                  title: n.title ?? '',
                  text: n.text,
                }))}
              />
            </div>
          )}
          {version.review_id && (
            <a
              href={withBase(scoped(`/review/${version.review_id}`))}
              className="mb-3 inline-flex items-center gap-1.5 rounded-md border border-primary/30 bg-primary/10 px-3 py-1 text-xs text-primary transition-colors hover:bg-primary/20"
            >
              Review &amp; edit this version <span aria-hidden>→</span>
            </a>
          )}
          {version.runs.length > 0 ? (
            <div className="grid gap-2 sm:grid-cols-2">
              {version.runs.map((r, i) => (
                <RunCard
                  key={r.run_id}
                  slug={slug}
                  run={r}
                  latest={isCurrent && i === 0}
                  onDeleted={onChanged}
                />
              ))}
            </div>
          ) : (
            <div className="rounded-lg border border-dashed border-border px-4 py-4 text-center text-xs text-muted-foreground">
              No runs rendered from this version yet.
            </div>
          )}
        </div>
      )}
    </section>
  )
}

export function NarrativeLanding({ slug }: { slug: string }) {
  const navigate = useNavigate()
  const scoped = useScopedPath()
  const [detail, setDetail] = useState<DddNarrativeDetail | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [reloadKey, setReloadKey] = useState(0)
  const [deletingNarrative, setDeletingNarrative] = useState(false)
  const [vizBusy, setVizBusy] = useState(false)

  useEffect(() => {
    let cancelled = false
    setDetail(null)
    setError(null)
    getNarrative(slug)
      .then((d) => !cancelled && setDetail(d))
      .catch((e) => !cancelled && setError(String(e.message || e)))
    return () => {
      cancelled = true
    }
  }, [slug, reloadKey])

  async function onDeleteNarrative() {
    const n = detail?.versions.length ?? 0
    if (
      !(await confirmAction({ title: `Delete the whole narrative "${slug}"?`, body: `This removes all ${n} version${n === 1 ? '' : 's'} and every run + rendered file. This cannot be undone.`, action: 'Delete', destructive: true }))
    )
      return
    setDeletingNarrative(true)
    try {
      await deleteNarrative(slug)
      navigate('/ddd')
    } catch (err) {
      showNotice('It was not deleted', (err as Error).message || String(err))
      setDeletingNarrative(false)
    }
  }

  async function setVisibility(makePublic: boolean) {
    if (!detail) return
    if (makePublic && !(await confirmAction({
      title: 'Make this whole narrative public?',
      body: 'Anyone with a link can open its videos, decks, docs and reviews without signing in.',
      action: 'Make public',
    }))) return
    setVizBusy(true)
    try {
      const res = await setNarrativeVisibility(slug, makePublic)
      setDetail({ ...detail, visibility: res.visibility })
    } catch (err) {
      showNotice('Could not change who can see it', (err as Error).message || String(err))
    } finally {
      setVizBusy(false)
    }
  }

  if (error) return <div className="p-8 text-sm text-destructive/90">Error: {error}</div>
  if (!detail) return <div className="p-8 text-sm text-muted-foreground">Loading…</div>

  const currentVersion = detail.current_version?.version ?? null

  return (
    <div className="mx-auto max-w-4xl px-4 py-6 sm:px-8">
      <header className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between sm:gap-4">
        <div className="min-w-0">
          <div className="text-[11px] uppercase tracking-wider text-muted-foreground">Narrative</div>
          <h1 className="text-2xl font-semibold text-foreground">{detail.title || detail.slug}</h1>
          <div className="mt-1 flex items-center gap-3 text-xs text-muted-foreground">
            <span className="font-mono">{detail.slug}</span>
            {detail.phase && (
              <span className="rounded border border-input bg-muted/60 px-2 py-0.5 text-foreground-secondary">
                {detail.phase}
              </span>
            )}
            {detail.project_slug && <span>· {detail.project_slug}</span>}
          </div>
          {/* A sidebar "v2 CURRENT" link or a per-version "Edit narrative" does not say
              a story is waiting, so the way in to the review is this link. */}
          {detail.current_version?.review_id && (
            <a
              href={withBase(scoped(`/review/${detail.current_version.review_id}`))}
              className="mt-2 inline-flex items-center gap-1.5 text-sm text-primary hover:underline"
            >
              Open the current story review <span aria-hidden>→</span>
            </a>
          )}
        </div>
        <div className="flex shrink-0 items-center gap-2">
          {detail.visibility === 'mixed' && <span className="text-[12px] text-muted-foreground">Some parts are public</span>}
          <Segmented
            label="Who can see this narrative"
            value={detail.visibility === 'mixed' ? null : detail.visibility}
            disabled={vizBusy}
            onChange={(v) => void setVisibility(v === 'public')}
            options={[{ value: 'private', label: 'Private' }, { value: 'public', label: 'Public' }]}
          />
          <Button
            onClick={onDeleteNarrative}
            disabled={deletingNarrative}
            variant="destructive" size="sm"
          >
            {deletingNarrative ? 'Deleting…' : 'Delete narrative'}
          </Button>
        </div>
      </header>

      <div className="mt-6 flex items-baseline gap-2">
        <h2 className="text-[10px] font-semibold uppercase tracking-wider text-muted-foreground">
          Versions &amp; runs
        </h2>
        <span className="text-[11px] text-muted-foreground">{detail.versions.length}</span>
        <span className="h-px flex-1 bg-muted" />
      </div>

      <div className="mt-3 flex flex-col gap-3">
        {detail.versions.map((v, i) => (
          <VersionBlock
            key={v.review_id ?? 'unversioned'}
            slug={slug}
            version={v}
            previous={detail.versions[i + 1]}
            isCurrent={v.version != null && v.version === currentVersion}
            onChanged={() => setReloadKey((k) => k + 1)}
          />
        ))}
        {detail.versions.length === 0 && (
          <div className="rounded-xl border border-dashed border-border px-4 py-6 text-center text-sm text-muted-foreground">
            No narrative versions yet.
          </div>
        )}
      </div>
    </div>
  )
}
