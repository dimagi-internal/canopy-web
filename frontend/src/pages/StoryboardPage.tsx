import { useCallback, useEffect, useState } from 'react'
import { Loading } from 'canopy-ui/ui'
import { useParams, useSearchParams, Link } from 'react-router-dom'
import {
  getStoryboard,
  getStoryboardNotes,
  leaveFeedback,
  type LeaveFeedbackIn,
  type Note,
  type RoundNote,
  type Storyboard,
} from '@/api/storyboards'
import { withBase } from '@/lib/basePath'
import { useScopedPath } from '@/lib/scopedLinks'
import { NoteComposer, readReviewerName } from '@/components/storyboard/NoteComposer'
import { NotesReturned, groupNotes } from '@/components/storyboard/NotesReturned'
import { PublicHeader } from '@/components/PublicHeader'
import { BriefPanel } from '@/components/storyboard/DemoBrief'
import { DecisionLog } from '@/components/storyboard/DecisionLog'
import { RoundBanner } from '@/components/storyboard/RoundBanner'
import { MyNotes } from '@/components/storyboard/MyNotes'
import { EntryCuts } from '@/components/storyboard/EntryCuts'

/**
 * The shared arc — several DDD narratives as one link.
 *
 * Runs OUTSIDE the app shell (PublicLayout) so a `?t=<share_token>` viewer with
 * no Dimagi login is served; the API self-enforces and 404s on a wrong token, so
 * there is nothing to branch on here.
 *
 * The reader sees NARRATIVES, not acts. The storage layer still groups entries
 * under an Act — that is where the curated title and the connective prose live,
 * and it is what orders the arc — but an act holding a single narrative is not a
 * second thing to a reader. Naming it one produced the confusion this removed:
 * two composers on the same narrative, one reading "leave a note on this act"
 * and one "leave a note on this demo", identical in every way that showed.
 */

type LoadState =
  | { kind: 'loading' }
  | { kind: 'ready'; data: Storyboard }
  | { kind: 'not_found' }
  | { kind: 'error'; message: string }

export default function StoryboardPage() {
  const { slug, workspace } = useParams()
  const [params] = useSearchParams()
  const token = params.get('t')
  const [state, setState] = useState<LoadState>({ kind: 'loading' })
  // Bumped to re-read the board in place (a round opened or closed) without
  // the "Loading…" flash a first load gets.
  const [reloads, setReloads] = useState(0)
  const reload = useCallback(() => setReloads((n) => n + 1), [])

  useEffect(() => {
    let live = true
    if (!slug) {
      setState({ kind: 'not_found' })
      return
    }
    if (reloads === 0) setState({ kind: 'loading' })
    getStoryboard(slug, token, workspace)
      .then((data) => live && setState({ kind: 'ready', data }))
      .catch((e: Error) => {
        if (!live) return
        setState(
          /not found|404/i.test(e.message || '')
            ? { kind: 'not_found' }
            : { kind: 'error', message: e.message },
        )
      })
    return () => {
      live = false
    }
  }, [slug, token, workspace, reloads])

  if (state.kind === 'loading') return <Centered><Loading inline /></Centered>
  if (state.kind === 'not_found')
    return (
      <Centered>
        <p className="text-foreground">This demo isn’t available.</p>
        <p className="mt-1 text-sm text-muted-foreground">
          The link may be private or may have been replaced.
        </p>
      </Centered>
    )
  if (state.kind === 'error')
    return (
      <Centered>
        <p className="text-foreground">Couldn’t load this demo.</p>
        <p className="mt-1 text-sm text-muted-foreground">{state.message}</p>
      </Centered>
    )

  return <Board board={state.data} token={token} workspace={workspace} onChanged={reload} />
}

/** A round note in the shape the in-place note list renders. */
function asNote(n: RoundNote): Note {
  return {
    id: n.id,
    kind: n.kind === 'suggestion' ? 'suggestion' : 'comment',
    body: n.body,
    suggested_text: n.suggested_text,
    author_name: n.author_name,
    channel: 'web',
    state: n.state === 'new' ? 'open' : n.state,
    target_kind: n.target_kind,
    target_ref: n.target_ref,
    target_version: n.target_version,
    anchor_id: n.anchor_id,
    created_at: n.created_at,
  }
}

function Centered({ children }: { children: React.ReactNode }) {
  return (
    <div className="flex min-h-screen flex-col bg-background text-foreground">
      <PublicHeader />
      <div className="mx-auto flex max-w-3xl flex-1 items-center justify-center px-6 text-center">
        <div>{children}</div>
      </div>
    </div>
  )
}

function Board({
  board,
  token,
  workspace,
  onChanged,
}: {
  board: Storyboard
  token: string | null
  workspace?: string
  onChanged: () => void
}) {
  // A shared link gets bookmarked and sits among a dozen other tabs. "Canopy"
  // tells the reader nothing about which one this is.
  useEffect(() => {
    document.title = `${board.title} · Canopy`
  }, [board.title])

  // A link into one narrative (`#entry-<slug>`, what a retired review link
  // forwards to) lands on it. The board renders after an async load, so the
  // browser's own hash jump has nothing to find; do it once it is on screen.
  useEffect(() => {
    const id = decodeURIComponent(window.location.hash.replace(/^#/, ''))
    if (id) document.getElementById(id)?.scrollIntoView?.({ block: 'start' })
  }, [board.slug])

  // The closing half of the loop: the people who sent this link open the same
  // page to read what came back, in place. Reviewers never see it — the fetch
  // is only made for members and 401s for anyone else regardless.
  const [notes, setNotes] = useState<Note[]>([])
  useEffect(() => {
    if (!board.is_member) return
    let live = true
    getStoryboardNotes(board.slug)
      .then((r) => live && setNotes(r.items))
      .catch(() => undefined) // Nothing to read is not an error worth shouting.
    return () => {
      live = false
    }
  }, [board.is_member, board.slug])

  // While a round is open every reader sees every round note (names only), so
  // the round's notes replace the member-only list.
  const roundNotes = board.round ? board.round.notes.map(asNote) : null
  const grouped = groupNotes(roundNotes ?? notes)
  const narrativeCount = board.acts.reduce((n, a) => n + a.entries.length, 0)

  // A reel is the finished product, sent to someone with nothing to do but
  // watch. Everything that asks something of the reader — the count of
  // "narratives" (our word, not theirs), the invitation to comment, the notes
  // other people left, the link into each narrative's scenes — is review
  // furniture, and on a reel it is in the way.
  const reel = board.layout === 'reel'
  // One overlay for the page, not one per card: two open players would both be
  // playing audio.
  const [expanded, setExpanded] = useState<
    Storyboard['acts'][number]['entries'][number] | null
  >(null)

  return (
    <div className="min-h-screen bg-background text-foreground">
      <PublicHeader />
      <div className="mx-auto max-w-3xl px-6 py-12 md:py-16">
        <header className="mb-4">
          {!reel && (
            <p className="mb-2 text-[11px] font-semibold uppercase tracking-[0.2em] text-primary">
              {narrativeCount === 1 ? 'One narrative' : `${narrativeCount} narratives`}
            </p>
          )}
          <h1 className="text-4xl font-semibold leading-tight tracking-tight text-foreground md:text-5xl">
            {board.title}
          </h1>
          {board.lede && (
            <p className="mt-4 text-lg leading-relaxed text-foreground-secondary">{board.lede}</p>
          )}

          {/* A domain expert opening a link cold has no way to know their notes
              are wanted, or who reads them. The composers are further down the
              page and their buttons only say what they do, not that doing it is
              the point of sending this. Members already know. */}
          {!reel && !board.is_member && board.capability !== 'read' && (
            <p className="mt-4 text-[13.5px] leading-relaxed text-muted-foreground">
              Watch each demo and read the scenes.{' '}
              <span className="text-foreground-secondary">
                Leave a note anywhere something is wrong, missing, or would be said
                differently
                {board.capability === 'suggest'
                  ? ' — or edit the narrative itself, in its own words'
                  : ''}
                .
              </span>{' '}
              {board.round?.state === 'open'
                ? 'A feedback round is open: everyone with this link sees every note, with the name you give (never your email).'
                : 'Your notes go to the team that sent you this, and to nobody else.'}
            </p>
          )}
        </header>

        {/* Who it is for, the point to land, the data disclosure, and the order
            to play it in. Absent on a board without a brief. */}
        <BriefPanel board={board} />

        <RoundBanner key={board.round?.number ?? 'none'} board={board} canManage={!!board.can_manage} ws={workspace} onChanged={onChanged} />

        {board.acts.map((act, i) => (
          <section key={`${act.title}-${i}`} className="mt-11 flex flex-col gap-4">
            {/* A reel whose entries carry their own authored titles has nothing
                left to put here, and an empty heading still draws its rule. */}
            {(act.title || act.prose) && (
              <div className="border-b border-border pb-3">
                {act.title && (
                  <h2 className="text-xl font-semibold leading-tight tracking-tight text-foreground">
                    {act.title}
                  </h2>
                )}
                {act.prose && (
                  <p className="mt-1.5 text-sm leading-relaxed text-foreground-secondary">
                    {act.prose}
                  </p>
                )}
              </div>
            )}

            {/* Notes left before this page stopped naming a separate act layer.
                They still belong to this section, so they still render in it —
                nothing anchors to `act:*` any more, but nothing is dropped. */}
            {!reel && <NotesReturned notes={grouped.byAnchor.get(act.anchor_id) ?? []} />}

            {act.entries.map((entry) => (
              <EntryCard
                key={entry.narrative_slug}
                entry={entry}
                board={board}
                token={token}
                reel={reel}
                onExpand={() => setExpanded(entry)}
                notes={grouped.byNarrative.get(entry.narrative_slug) ?? []}
              />
            ))}
          </section>
        ))}

        {/* The decision log: what must be answered, confirmed or was assumed —
            the last thing read before a reviewer sends this on. Kept on a reel
            too: a disclosure is not review furniture. */}
        <DecisionLog
          board={board}
          token={token}
          ws={workspace}
          canEdit={board.is_member}
          inRound={!!board.round}
          capability={board.capability}
          notesByAnchor={grouped.byAnchor}
        />

        {board.previous_round && (
          <MyNotes round={board.previous_round} viewerName={readReviewerName()} />
        )}

        {!reel && grouped.loose.length > 0 && (
          <section className="mt-11 flex flex-col gap-4">
            <div className="border-b border-border pb-3">
              <h2 className="text-xl font-semibold leading-tight tracking-tight text-foreground">
                On the arc as a whole
              </h2>
            </div>
            <NotesReturned notes={grouped.loose} />
          </section>
        )}

        {expanded && <Lightbox entry={expanded} onClose={() => setExpanded(null)} />}

        <footer className="mt-16 flex items-center justify-between border-t border-border pt-6 text-[11px] text-muted-foreground">
          <span>
            Generated by canopy · storyboard <span className="font-mono">{board.slug}</span>
          </span>
        </footer>
      </div>
    </div>
  )
}

/** The expanded player: big, but still a page.
 *
 *  Element fullscreen was the first answer and the wrong one — it blanks the
 *  whole display, hides the browser, and drops the viewer somewhere that looks
 *  like a different application. A demo is watched next to the email that sent
 *  it. This grows the video to the window and leaves the page around it, so
 *  Escape or a click outside puts you back where you were.
 */
function Lightbox({
  entry,
  onClose,
}: {
  entry: Storyboard['acts'][number]['entries'][number]
  onClose: () => void
}) {
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => e.key === 'Escape' && onClose()
    document.addEventListener('keydown', onKey)
    // The page behind must not scroll under the overlay — a trackpad flick
    // while the pointer is off the video otherwise moves the thing you came
    // back to.
    const prev = document.body.style.overflow
    document.body.style.overflow = 'hidden'
    return () => {
      document.removeEventListener('keydown', onKey)
      document.body.style.overflow = prev
    }
  }, [onClose])

  // shared-dialog-exception: a media lightbox: full-screen black scrim, the image or video fills the
  // viewport, own arrow-key paging. Not a card on a scrim, so the shared Dialog does not fit.
  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-label={entry.title}
      className="fixed inset-0 z-50 flex flex-col items-center justify-center bg-black/85 p-4 sm:p-8"
      onClick={onClose}
    >
      <button
        type="button"
        onClick={onClose}
        aria-label="Close video"
        className="absolute right-4 top-4 rounded-md px-3 py-1.5 text-sm text-white/80 hover:bg-white/10 hover:text-white"
      >
        Close ✕
      </button>
      <video
        controls
        autoPlay
        playsInline
        aria-label={`Demo video: ${entry.title}`}
        className="max-h-[85vh] w-full max-w-6xl rounded-lg bg-black shadow-2xl"
        src={withBase(entry.video_url ?? '')}
        // The backdrop closes; the video itself must not, or every play/pause
        // click would shut the thing the viewer just opened.
        onClick={(e) => e.stopPropagation()}
      />
      <p className="mt-3 max-w-6xl text-center text-sm text-white/70">{entry.title}</p>
    </div>
  )
}

function EntryCard({
  entry,
  board,
  token,
  reel,
  onExpand,
  notes,
}: {
  entry: Storyboard['acts'][number]['entries'][number]
  board: Storyboard
  token: string | null
  reel: boolean
  onExpand: () => void
  notes: Note[]
}) {
  const { workspace = '' } = useParams()
  const scoped = useScopedPath()
  const submit = (payload: LeaveFeedbackIn) =>
    leaveFeedback(board.slug, payload, token, workspace).then(() => undefined)
  // A recorded narrative is several cuts. Its card shows each one — video,
  // words, notes, and a comment box — rather than a single hero thumbnail that
  // hid every cut after the first.
  const cuts = entry.cuts ?? []
  if (cuts.length > 0) {
    const cutAnchors = new Set(cuts.map((c) => c.anchor_id))
    return (
      <article
        id={`entry-${entry.narrative_slug}`}
        className="flex scroll-mt-6 flex-col gap-4 rounded-lg border border-border bg-card p-3.5 sm:p-5"
      >
        <div className="flex min-w-0 flex-col gap-2">
          <div className="flex flex-wrap items-center gap-2">
            <h3 className="text-[17px] font-semibold text-foreground">{entry.title}</h3>
            {!reel && (
              <span className="rounded-full border border-info/30 bg-info/10 px-2 py-0.5 text-[11px] tabular-nums text-info">
                v{entry.version}
              </span>
            )}
          </div>
          {entry.lede && (
            <p className="text-[13.5px] leading-relaxed text-foreground-secondary">{entry.lede}</p>
          )}
        </div>
        <EntryCuts
          entry={entry}
          board={board}
          notes={notes}
          onSubmit={submit}
        />
        {!reel && (
          <div className="flex flex-col gap-2 border-t border-border pt-3">
            <Link
              to={scoped(
                `/narrative/${entry.narrative_slug}?b=${encodeURIComponent(board.slug)}${token ? `&t=${encodeURIComponent(token)}` : ''}`,
              )}
              className="text-[12.5px] font-medium text-primary hover:underline"
            >
              Read and edit the script, scene by scene →
            </Link>
            <NotesReturned notes={notes.filter((n) => !cutAnchors.has(n.anchor_id))} />
            <NoteComposer
              capability={board.capability}
              anchorLabel={`On “${entry.title}” · v${entry.version}`}
              cta="Leave a note on this demo as a whole"
              seedText={entry.lede}
              defaults={{ narrative_slug: entry.narrative_slug, target_version: entry.version }}
              onSubmit={submit}
            />
          </div>
        )}
      </article>
    )
  }
  return (
    <article
      id={`entry-${entry.narrative_slug}`}
      className={
        reel
          ? 'flex scroll-mt-6 flex-col gap-3 rounded-lg border border-border bg-card p-3.5'
          : 'grid scroll-mt-6 grid-cols-1 gap-4 rounded-lg border border-border bg-card p-3.5 sm:grid-cols-[168px_1fr]'
      }
    >
      <div
        className={`relative overflow-hidden rounded-md border border-border bg-muted ${
          reel ? 'aspect-video w-full' : 'aspect-[16/10]'
        }`}
      >
        {entry.published && entry.video_url ? (
          reel ? (
            // No inline controls on a reel: a click on a `controls` video
            // toggles play, so opening the overlay would ALSO start the
            // thumbnail playing behind it. The card is a poster with one job.
            <button
              type="button"
              onClick={onExpand}
              aria-label={`Play ${entry.title}`}
              className="group relative block h-full w-full cursor-pointer"
            >
              <video
                muted
                playsInline
                preload="metadata"
                aria-label={`Demo video: ${entry.title}`}
                className="pointer-events-none h-full w-full object-contain"
                src={withBase(entry.video_url)}
              />
              <span className="absolute inset-0 flex items-center justify-center bg-black/20 transition-colors group-hover:bg-black/35">
                <span className="flex h-14 w-14 items-center justify-center rounded-full bg-black/60 text-2xl leading-none text-white shadow-lg">
                  ▶
                </span>
              </span>
            </button>
          ) : (
            <video
              controls
              playsInline
              preload="metadata"
              aria-label={`Demo video: ${entry.title}`}
              className="h-full w-full object-cover"
              src={withBase(entry.video_url)}
            />
          )
        ) : (
          <div className="grid h-full w-full place-items-center px-2 text-center text-[11px] text-foreground-subtle">
            {/* Two different situations, and telling a reader "not filmed yet"
                about a demo that was filmed but never made public sends them
                to ask the wrong question. */}
            {entry.published ? 'Video not shared' : 'Not filmed yet'}
          </div>
        )}
      </div>

      <div className="flex min-w-0 flex-col gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <h3 className="text-[15px] font-semibold text-foreground">{entry.title}</h3>
          {/* Which draft this is answers a question only we are asking. */}
          {!reel &&
            (entry.published ? (
              <span className="rounded-full border border-info/30 bg-info/10 px-2 py-0.5 text-[11px] tabular-nums text-info">
                v{entry.version}
              </span>
            ) : (
              <span className="rounded-full border border-warning/30 bg-warning/10 px-2 py-0.5 text-[11px] text-warning">
                Being built
              </span>
            ))}
        </div>

        {entry.lede && (
          <p className="text-[13.5px] leading-relaxed text-foreground-secondary">{entry.lede}</p>
        )}

        {!reel && (
          <div className="mt-0.5 flex flex-wrap items-center gap-3.5">
            {entry.published ? (
              <Link
                to={scoped(
                  `/narrative/${entry.narrative_slug}?b=${encodeURIComponent(board.slug)}${token ? `&t=${encodeURIComponent(token)}` : ''}`,
                )}
                className="text-[12.5px] font-medium text-primary hover:underline"
              >
                Read the scenes →
              </Link>
            ) : (
              <span className="text-[12px] text-foreground-subtle">
                Nothing to watch until this one is built.
              </span>
            )}
          </div>
        )}

        {!reel && <NotesReturned notes={notes} />}

        {!reel && entry.published && (
          <NoteComposer
            capability={board.capability}
            anchorLabel={`On “${entry.title}” · v${entry.version}`}
            cta="Leave a note on this narrative"
            seedText={entry.lede}
            defaults={{ narrative_slug: entry.narrative_slug, target_version: entry.version }}
            onSubmit={submit}
          />
        )}
      </div>
    </article>
  )
}
