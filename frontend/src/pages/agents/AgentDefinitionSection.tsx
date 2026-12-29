import { useCallback, useEffect, useMemo, useState, type JSX } from 'react'
import { Link, useOutletContext, useSearchParams } from 'react-router-dom'
import { Button, confirmAction } from 'canopy-ui/ui'
import {
  discardRevision,
  getDefinition,
  getRevision,
  getRevisionDiff,
  getRevisionFile,
  listRevisions,
  publishRevision,
  rollbackTo,
  type DefinitionDiffOut,
  type DefinitionOut,
  type DefinitionRevisionOut,
  type DefinitionRevisionSummaryOut,
} from '@/api/agentDefinitions'
import { ApiError } from '@/api/problem'
import { Td, Th, Tr } from '@/components/DataTable'
import type { AgentOutletContext } from '@/pages/AgentWorkspacePage'
import { scopedPath } from '@/lib/scopedLinks'
import { PageHeader } from '@/components/PageHeader'

/**
 * A STORED agent's definition (docs/architecture/stored-agents.md): the files of its
 * live revision and of its drafts (one per branch), what the chosen draft changes, and every
 * revision. Publish and Rollback show only to whoever the server lets publish
 * (`can_publish`: the agent's owner and admins, or another agent that administers it);
 * Discard to anyone who may draft. A revision another agent published as an admin names it.
 * The server enforces every rule; this page only offers what it says the viewer may do.
 */
export function AgentDefinitionSection(): JSX.Element {
  const { agent } = useOutletContext<AgentOutletContext>()
  const [params, setParams] = useSearchParams()
  const [def, setDef] = useState<DefinitionOut | null>(null)
  const [revisions, setRevisions] = useState<DefinitionRevisionSummaryOut[]>([])
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState('')
  // The publish that was refused because no runner can run the draft's tests.
  const [untestable, setUntestable] = useState('')

  const load = useCallback(async () => {
    try {
      const [d, revs] = await Promise.all([getDefinition(agent.slug), listRevisions(agent.slug)])
      setDef(d)
      setRevisions(revs)
      setError(null)
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not read the definition.')
    }
  }, [agent.slug])
  useEffect(() => void load(), [load])

  const selected = Number(params.get('revision')) || def?.draft?.number || def?.live?.number || 0
  const file = params.get('file') ?? ''
  const select = (next: { revision?: number; file?: string }) => {
    const p = new URLSearchParams(params)
    if (next.revision !== undefined) p.set('revision', String(next.revision))
    if (next.file !== undefined) {
      if (next.file) p.set('file', next.file)
      else p.delete('file')
    }
    setParams(p, { replace: true })
  }

  const act = async (label: string, fn: () => Promise<unknown>) => {
    setBusy(label)
    setUntestable('')
    try {
      await fn()
      await load()
    } catch (e) {
      if (e instanceof ApiError && e.code === 'no_checker') setUntestable(label)
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setBusy('')
    }
  }

  if (def && def.source !== 'stored') {
    return (
      <div className="max-w-5xl px-6 py-8">
        <PageHeader title="Definition" />
        <p className="text-[13px] text-foreground-secondary">
          {agent.name}&apos;s definition is its git repository.
        </p>
      </div>
    )
  }

  const drafts = def?.drafts ?? []
  const shown = drafts.find((d) => d.number === selected) ?? drafts[0]
  return (
    <div className="max-w-6xl px-6 py-8">
      <PageHeader title="Definition" />
      <p className="-mt-2 mb-4 text-[13px] text-foreground-secondary">
        Canopy keeps {agent.name}&apos;s files. Its runners run the live revision. A change is a draft, and it goes
        live only when an owner or admin of {agent.name} publishes it.
      </p>
      {error && (
        <p role="alert" className="mb-4 text-[13px] text-destructive">
          {error}
        </p>
      )}

      {def && (
        <div className="overflow-x-auto">
          <table className="mb-6 w-full text-[13px]" data-testid="definition-summary">
            <tbody>
              <Tr rule="bottom">
                <Th>Live</Th>
                <Td>
                  {def.live ? <RevisionLine rev={def.live} /> : 'none'}
                </Td>
              </Tr>
              {drafts.length === 0 && (
                <Tr rule="bottom">
                  <Th>Draft</Th>
                  <Td>
                    <span className="text-muted-foreground">
                      No draft. Propose one with <code>canopy agent definition edit</code>, or push a branch.
                    </span>
                  </Td>
                </Tr>
              )}
              {drafts.map((draft) => (
                <Tr key={draft.number} rule="bottom">
                  <Th>Draft</Th>
                  <Td>
                    <div className="flex flex-wrap items-center gap-2" data-testid={`definition-draft-${draft.branch}`}>
                      <RevisionLine rev={draft} />
                      <code className="text-[11px]">{draft.branch}</code>
                      {draft.approval_id && (
                        <Link className="text-primary hover:underline"
                          to={scopedPath(agent.workspace ?? '', `/approvals/${draft.approval_id}`)}>
                          Approval request
                        </Link>
                      )}
                      {def.can_publish && (
                        <Button size="sm" disabled={Boolean(busy)}
                          onClick={() => void act(`publish-${draft.number}`, () => publishRevision(agent.slug, draft.number))}>
                          {busy === `publish-${draft.number}` ? 'Publishing…' : 'Publish'}
                        </Button>
                      )}
                      {def.can_publish && (draft.check || untestable === `publish-${draft.number}`) && (
                        <Button size="sm" variant="outline" disabled={Boolean(busy)}
                          onClick={async () => {
                            if (await confirmAction({ title: `Publish draft ${draft.number} without running its tests?`, action: 'Publish' })) {
                              void act(`publish-${draft.number}`, () => publishRevision(agent.slug, draft.number, true))
                            }
                          }}>
                          Publish without tests
                        </Button>
                      )}
                      {def.can_draft && (
                        <Button size="sm" variant="outline" disabled={Boolean(busy)}
                          onClick={() => void act(`discard-${draft.number}`, () => discardRevision(agent.slug, draft.number))}>
                          {busy === `discard-${draft.number}` ? 'Discarding…' : 'Discard'}
                        </Button>
                      )}
                    </div>
                    {draft.check && <CheckLine check={draft.check} />}
                  </Td>
                </Tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {shown && <DraftDiff slug={agent.slug} draft={shown.number} branch={shown.branch} />}

      {selected > 0 && (
        <FileBrowser
          slug={agent.slug}
          revision={selected}
          file={file}
          onFile={(f) => select({ file: f })}
        />
      )}

      <h3 className="mb-2 mt-8 text-sm font-semibold text-foreground">Revisions</h3>
      <div className="overflow-x-auto">
        <table className="w-full text-[13px]" data-testid="definition-revisions">
          <thead>
            <Tr rule="bottom" head="plain">
              <Th>#</Th>
              <Th>Status</Th>
              <Th>Message</Th>
              <Th>By</Th>
              <Th>When</Th>
              <Th>{''}</Th>
            </Tr>
          </thead>
          <tbody>
            {revisions.map((r) => (
              <Tr key={r.number} rule="bottom" aria-current={r.number === selected ? 'true' : undefined}>
                <Td>
                  <Button variant="link" size="inline"
                    onClick={() => select({ revision: r.number, file: '' })}>
                    {r.number}
                  </Button>
                </Td>
                <Td>{r.status}</Td>
                <Td title={r.message}>{r.message}</Td>
                <Td>
                  {r.acted_by ? (
                    <span data-testid="definition-acted-by"
                      title={`${r.acted_by.agent} did this as ${r.acted_by.person}, under an act-as-you permission they approved with their passkey`}>
                      {r.acted_by.agent} as {r.acted_by.person}
                    </span>
                  ) : r.author.by_agent ? `${r.author.email} (agent)` : r.author.email}
                  {r.published_by_agent && (
                    <span data-testid="definition-published-by-agent" className="block text-muted-foreground"
                      title={`Published by ${r.published_by_agent}, an agent that administers this one, signed in as itself`}>
                      published by {r.published_by}
                    </span>
                  )}
                </Td>
                <Td tone="muted" nowrap>
                  {new Date(r.published_at ?? r.created_at).toLocaleString()}
                </Td>
                <Td align="right">
                  {def?.can_publish && r.status === 'superseded' && (
                    <Button size="sm" variant="outline" disabled={Boolean(busy)}
                      onClick={async () => {
                        if (await confirmAction({ title: `Publish revision ${r.number}'s files again as a new revision?`, action: 'Publish' })) {
                          void act('rollback', () => rollbackTo(agent.slug, r.number))
                        }
                      }}>
                      Roll back to this
                    </Button>
                  )}
                </Td>
              </Tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  )
}

function RevisionLine({ rev }: { rev: DefinitionRevisionSummaryOut }): JSX.Element {
  return (
    <span>
      Revision {rev.number} · {rev.files} files · <code className="text-[11px]">{rev.root_sha256.slice(0, 12)}</code>
      {rev.message ? ` · ${rev.message}` : ''}
    </span>
  )
}

const CHECK_SAYS = {
  running: 'Its tests are running. It goes live when they pass.',
  passed: 'Its tests passed.',
  failed: 'Its tests did not pass, so it is not live.',
  skipped: '',
}

function CheckLine({ check }: { check: NonNullable<DefinitionRevisionSummaryOut['check']> }): JSX.Element {
  return (
    <div className="mt-1 text-[12px] text-muted-foreground" data-testid="definition-check">
      {check.status === 'running' && check.note ? 'Its tests have not run.' : CHECK_SAYS[check.status]}
      {check.note && <pre className="mt-1 whitespace-pre-wrap">{check.note}</pre>}
    </div>
  )
}

function DraftDiff({ slug, draft, branch }: { slug: string; draft: number; branch: string }): JSX.Element {
  const [diff, setDiff] = useState<DefinitionDiffOut | null>(null)
  const [error, setError] = useState<string | null>(null)
  useEffect(() => {
    getRevisionDiff(slug, draft)
      .then((d) => {
        setDiff(d)
        setError(null)
      })
      .catch((e) => setError(e instanceof Error ? e.message : String(e)))
  }, [slug, draft])
  return (
    <section className="mb-6" data-testid="definition-draft-diff">
      <h3 className="mb-2 text-sm font-semibold text-foreground">What draft {draft} ({branch}) changes</h3>
      {error && <p className="text-[13px] text-destructive">{error}</p>}
      {diff?.files.map((f) => (
        <details key={f.path} className="mb-2 rounded border border-border" open={diff.files.length <= 3}>
          <summary className="cursor-pointer px-2 py-1 text-[13px]">
            <span className="text-muted-foreground">{f.status}</span> {f.path}
            {f.truncated && <span className="text-muted-foreground"> (cut short)</span>}
          </summary>
          <pre className="overflow-x-auto px-2 py-1 text-[12px] leading-snug">
            {f.diff.split('\n').map((line, i) => (
              <div key={i} className={line.startsWith('+') ? 'text-success' : line.startsWith('-') ? 'text-destructive' : ''}>
                {line || ' '}
              </div>
            ))}
          </pre>
        </details>
      ))}
    </section>
  )
}

function FileBrowser({ slug, revision, file, onFile }: {
  slug: string
  revision: number
  file: string
  onFile: (path: string) => void
}): JSX.Element {
  const [rev, setRev] = useState<DefinitionRevisionOut | null>(null)
  const [text, setText] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  useEffect(() => {
    getRevision(slug, revision)
      .then((r) => {
        setRev(r)
        setError(null)
      })
      .catch((e) => setError(e instanceof Error ? e.message : String(e)))
  }, [slug, revision])
  useEffect(() => {
    setText(null)
    if (!file) return
    getRevisionFile(slug, revision, file)
      .then(setText)
      .catch((e) => setError(e instanceof Error ? e.message : String(e)))
  }, [slug, revision, file])
  const paths = useMemo(() => Object.keys(rev?.tree ?? {}).sort(), [rev])
  return (
    <section data-testid="definition-files">
      <h3 className="mb-2 text-sm font-semibold text-foreground">
        Files of revision {revision}{rev ? ` (${rev.status})` : ''}
      </h3>
      {error && <p className="text-[13px] text-destructive">{error}</p>}
      <div className="grid grid-cols-1 gap-4 md:grid-cols-[minmax(0,16rem)_minmax(0,1fr)]">
        <ul className="text-[13px]">
          {paths.map((p) => (
            <li key={p}>
              <button type="button" onClick={() => onFile(p)}
                className={`w-full truncate text-left hover:text-primary ${p === file ? 'font-semibold text-primary' : ''}`}>
                {p}{rev?.tree[p]?.executable ? ' *' : ''}
              </button>
            </li>
          ))}
        </ul>
        <div className="min-w-0">
          {file ? (
            <pre className="overflow-x-auto rounded border border-border p-2 text-[12px] leading-snug"
              data-testid="definition-file-text">
              {text ?? 'Loading…'}
            </pre>
          ) : (
            <p className="text-[13px] text-muted-foreground">Choose a file to read it.</p>
          )}
        </div>
      </div>
    </section>
  )
}
