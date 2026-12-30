import { useCallback, useEffect, useMemo, useRef, useState, type ChangeEvent, type ReactNode } from 'react'
import { BackLink } from '@/components/BackLink'
import { PageHeader } from '@/components/PageHeader'
import { Link, useParams } from 'react-router-dom'
import { copyText } from 'canopy-ui/lib'
import { Button, buttonVariants, confirmAction, Loading } from 'canopy-ui/ui'
import { createSession, sendMessage } from '@/api/chat'
import {
  addHelper,
  listHelpers,
  type AppHelper,
  retentionApply,
  retentionPreview,
  subjectExport,
  type RetentionRule,
  addChange,
  addGrant,
  addTeamGrant,
  discardDraft,
  getDraft,
  getInstalledApp,
  listAppStore,
  listGrants,
  listMaintainers,
  listVersions,
  publishDraft,
  removeChange,
  removeGrant,
  removeMaintainer,
  rollbackTo,
  setMaintainer,
  runChecks,
  startDraft,
  startVersionDraft,
  type AppDraft,
  type AppGrant,
  type AppMaintainer,
  type AppVersionRow,
  type MaintainerLevel,
  type InstalledApp,
} from '@/api/workspaceApps'
import { listMembers, listWorkspaces, type MemberOut, type WorkspaceOut } from '@/api/workspaces'
import { PageHealthSection } from './WorkspaceAppPageHealth'
import { AppMembers } from './WorkspaceAppMembers'
import { AddPeoplePicker, type Candidate } from '@/components/people/AddPeoplePicker'
import { SharedWithList, type SharedWithRow } from '@/components/sharing/SharedWithList'
import { ShareWithPicker, type ShareRecipient } from '@/components/sharing/ShareWithPicker'
import { useScopedPath } from '@/lib/scopedLinks'
import { roleAllows } from '@/lib/workspaceRoles'
import { useWorkspaceList } from '@/workspace/WorkspaceProvider'
import { Td, Th, Tr } from '@/components/DataTable'
import { readVersionFiles } from '@/workspaceApps/versionFiles'

/**
 * Customize an installed app — built for someone who is not a developer (the
 * head of HR for Hiring). Every change goes into a DRAFT: described in plain
 * words (to an agent, or with the simple forms here), reviewed as a list of
 * plain-English changes, tried on the draft's TEST COPY (sample data, nothing
 * sent), checked, then published — and any earlier version can be restored.
 * The changes are kept apart from the template, so the template's updates still
 * arrive: as a draft of their own, tested the same way. Design:
 * docs/architecture/workspace-apps.md.
 */

type Manifest = {
  settings: Record<string, { type: string; label: string; help?: string; value?: unknown; default?: unknown }>
  collections: Record<string, { label?: string; fields: Record<string, { type: string; label?: string; options?: string[]; extensible?: boolean; fixed_first?: string; fixed_last?: string; origin?: string }> }>
  actions: Record<string, { label: string; role: string; collection: string; input: string[]; origin?: string; enabled?: boolean }>
  pages: { slug: string; title: string; audience: string; nav: boolean }[]
}

function Section({ title, children, actions }: { title: string; children: ReactNode; actions?: ReactNode }) {
  return (
    <section className="rounded-lg border border-border bg-card">
      <header className="flex flex-wrap items-center justify-between gap-2 border-b border-border px-4 py-2.5">
        <h2 className="font-semibold">{title}</h2>
        {actions}
      </header>
      <div className="p-4">{children}</div>
    </section>
  )
}

const INPUT = 'w-full'

/** A member without the maintainer role: say what this page is, who can change the app, and the way back. */
export function NotAMaintainer({ workspace, app }: { workspace: string; app: InstalledApp }) {
  const scoped = useScopedPath()
  const [admins, setAdmins] = useState<MemberOut[] | null>(null)
  useEffect(() => {
    listMembers(workspace).then((ms) => setAdmins(ms.filter((m) => m.role === 'owner' || m.role === 'admin')), () => setAdmins([]))
  }, [workspace])
  return (
    <div className="mx-auto max-w-3xl space-y-4 p-6">
      <BackLink to={scoped(`/apps/${app.key}`)}>{app.name}</BackLink>
      <PageHeader title={`Customize ${app.name}`} subtitle={<>This is where new versions of {app.name} are drafted, tested and published.</>} />
      <Section title="You can't change this app yet">
        <p className="mb-2 text-sm">Changing it needs the app's maintainer role. A workspace admin can give it to you on this page.</p>
        {admins === null ? <Loading label="Loading admins…" />
          : admins.length > 0 ? (
            <ul className="mb-3 space-y-0.5 text-sm">
              {admins.map((a) => <li key={a.user_id}><a className="hover:underline" href={`mailto:${a.email}`}>{a.display_name || a.email}</a>
                <span className="ml-1 text-xs text-muted-foreground">{a.role}</span></li>)}
            </ul>
          ) : <p className="mb-3 text-sm text-muted-foreground">Ask a workspace admin.</p>}
        <Link className={buttonVariants({ variant: 'outline' })} to={scoped(`/apps/${app.key}`)}>Open {app.name}</Link>
      </Section>
    </div>
  )
}

export default function WorkspaceAppCustomizePage() {
  const { workspace = '', appKey = '' } = useParams()
  const scoped = useScopedPath()
  const role = useWorkspaceList().find((w) => w.slug === workspace)?.role ?? ''
  const mayGrant = roleAllows(role, 'members.manage')
  const [app, setApp] = useState<InstalledApp | null>(null)
  const [draft, setDraft] = useState<AppDraft | null>(null)
  const [draftApp, setDraftApp] = useState<InstalledApp | null>(null)
  const [versions, setVersions] = useState<AppVersionRow[]>([])
  const [changelog, setChangelog] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)

  const load = useCallback(async () => {
    const a = await getInstalledApp(workspace, appKey)
    setApp(a)
    const d = a.may_maintain ? await getDraft(workspace, appKey) : null
    setDraft(d)
    setDraftApp(d ? await getInstalledApp(workspace, appKey, { draft: d.id }) : null)
    if (a.may_maintain) setVersions(await listVersions(workspace, appKey))
    if (a.upgrade_available) {
      const store = await listAppStore(workspace)
      setChangelog(store.find((s) => s.key === a.template)?.changelog ?? '')
    }
  }, [workspace, appKey])
  useEffect(() => {
    load().catch((e: unknown) => setError(e instanceof Error ? e.message : String(e)))
  }, [load])

  async function run(fn: () => Promise<unknown>, done?: string) {
    setBusy(true)
    setError(null)
    setNotice(null)
    try {
      await fn()
      await load()
      if (done) setNotice(done)
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setBusy(false)
    }
  }

  if (error && !app) return <div className="p-6 text-sm text-destructive">{error}</div>
  if (!app) return <Loading rows={5} className="p-6" />
  if (!app.may_maintain) return <NotAMaintainer workspace={workspace} app={app} />
  const m = (draftApp?.manifest ?? app.manifest) as unknown as Manifest
  const testHref = (slug: string) => scoped(`/apps/${app.key}/${slug}?draft=${draft?.id}`)

  return (
    <div className="mx-auto max-w-5xl space-y-4 p-6">
      <BackLink to={scoped(`/apps/${app.key}`)}>{app.name}</BackLink>
      <PageHeader title={`Customize ${app.name}`} subtitle={<>
          Live: version {app.live_version}, on the {app.template} template {app.template_version}. Your changes are kept apart from the
          template, so its updates still reach you.</>} />
      {Object.values(app.manifest?.actions ?? {}).some((x) => ((x as { effects?: unknown[] }).effects ?? []).length > 0) && (
        <p className="text-sm">This app can write to people. <Link className="font-medium underline" to={scoped(`/apps/${app.key}/customize/email`)}>
          {app.email_on ? 'Its email is on: see what it sends' : 'Its email is off: read the messages and turn it on'}</Link>.</p>
      )}
      {error && <div className="rounded-md border border-destructive/40 bg-destructive/10 p-3 text-sm text-destructive">{error}</div>}
      {notice && <div className="rounded-md border border-border bg-muted p-3 text-sm">{notice}</div>}

      {!draft && app.upgrade_available && (
        <Section title={`Update available: ${app.template} ${app.upgrade_available}`}>
          {changelog && <p className="mb-3 whitespace-pre-wrap text-sm text-muted-foreground">{changelog}</p>}
          <p className="mb-3 text-sm">Your changes are carried onto the new version in a draft. Anything that no longer fits is set aside for you to look at — nothing breaks the live app.</p>
          <Button  disabled={busy}
            onClick={() => run(() => startDraft(workspace, app.key, { upgrade: true, note: `update to ${app.upgrade_available}` }))}>
            Try the update in a draft
          </Button>
        </Section>
      )}

      {!draft ? (
        <Section title="Make a change">
          <p className="mb-3 text-sm text-muted-foreground">
            A change starts as a draft with its own test copy — sample candidates, nothing emailed — so you can try it before anyone else sees it.
          </p>
          <AskAgent workspace={workspace} app={app} draftId={null} busy={busy}
            onAsk={(text, agent) => run(async () => {
              await startDraft(workspace, app.key, { note: text.slice(0, 200) })
              await ask(workspace, app, text, agent)
            }, 'Draft started, and the agent is on it. Its changes appear below as it makes them.')} />
          <div className="mt-3">
            <Button variant="outline" disabled={busy} onClick={() => run(() => startDraft(workspace, app.key))}>
              Or start a draft and change it yourself
            </Button>
          </div>
        </Section>
      ) : (
        <DraftPanel workspace={workspace} app={app} draft={draft} m={m} busy={busy} run={run} testHref={testHref}
          onPoll={async () => {
            const d = await getDraft(workspace, app.key)
            setDraft(d)
            if (d) setDraftApp(await getInstalledApp(workspace, app.key, { draft: d.id }))
          }} />
      )}

      {(!draft || draft.origin === 'release') && app.template === `${workspace}/${app.key}` && (
        <Section title={draft ? 'Try a newer copy of this version' : 'Try a whole new version'}>
          <p className="mb-3 text-sm text-muted-foreground">
            Choose the app's manifest file, or its folder. It opens as a draft on made-up data; the live app stays as it is until you publish.
            {draft ? ' It replaces the draft above.' : ''}
          </p>
          <VersionPicker busy={busy} onPick={(picked) => run(async () => { await startVersionDraft(workspace, app.key, await readVersionFiles(picked)) },
            'The new version is open as a draft. Open its test copy, then publish it.')} />
        </Section>
      )}
      {app.may_maintain && <PageHealthSection workspace={workspace} appKey={app.key} />}

      <Section title="Versions">
        <div className="overflow-x-auto">
          <table className="w-full text-sm">
            <thead><Tr rule="bottom" head="xs">
              <Th density="cozy" weight="inherit">Version</Th><Th density="none" weight="inherit">What</Th><Th density="none" weight="inherit">Template</Th><Th density="none" weight="inherit">Changes</Th><Th density="none" weight="inherit">Published</Th><Th density="none" weight="inherit" />
            </Tr></thead>
            <tbody>
              {versions.map((v) => (
                <Tr rule="bottom-last" key={v.number}>
                  <Td density="cozy">{v.number} {v.status === 'published' && <span className="ml-1 rounded bg-success/15 px-1.5 text-xs text-success">live</span>}{v.status === 'draft' && <span className="ml-1 rounded bg-warning/15 px-1.5 text-xs">draft</span>}</Td>
                  <td>{v.origin}{v.note ? ` — ${v.note}` : ''}</td>
                  <td>{v.template_version}</td>
                  <td>{v.changes}</td>
                  <td>
                    {v.published_at ? `${v.published_at.slice(0, 10)} by ${v.published_by ?? '—'}` : '—'}
                    {v.published_under.startsWith('maintainer') && <span className="ml-1 text-xs text-muted-foreground">(as maintainer)</span>}
                    {v.reach_changes.length > 0 && (
                      <ul className="mt-0.5 list-disc pl-4 text-xs text-warning">
                        {v.reach_changes.map((c) => <li key={c}>{c}</li>)}
                      </ul>
                    )}
                  </td>
                  <Td density="none" align="right">
                    {(v.status === 'superseded') && !draft && (
                      <Button variant="link" size="inline" disabled={busy}
                        onClick={async () => (await confirmAction({ title: `Make version ${v.number} live again?`, body: 'It becomes a new version; nothing is lost.', action: 'Restore' }))
                          && run(() => rollbackTo(workspace, app.key, v.number), `Version ${v.number} is live again.`)}>
                        Restore
                      </Button>
                    )}
                  </Td>
                </Tr>
              ))}
            </tbody>
          </table>
        </div>
      </Section>

      {app.may_manage && <Publishers workspace={workspace} app={app} />}
      {mayGrant && <Maintainers workspace={workspace} app={app} />}
      {mayGrant && app.may_maintain && <AppMembers workspace={workspace} app={app} />}
      <OfferedAgents app={app} />
      {roleAllows(role, 'integrations') && <Privacy workspace={workspace} app={app} />}
    </div>
  )
}

/** The app's retention rules (what the clock will anonymize or delete) and a
 * data-subject export — the parts of privacy an admin acts on, for any app. */
function Privacy({ workspace, app }: { workspace: string; app: InstalledApp }) {
  const [rules, setRules] = useState<RetentionRule[] | null>(null)
  const [email, setEmail] = useState('')
  const [msg, setMsg] = useState<string | null>(null)
  const reload = useCallback(() => {
    retentionPreview(workspace, app.key).then(setRules, (e) => setMsg(String(e instanceof Error ? e.message : e)))
  }, [workspace, app.key])
  useEffect(reload, [reload])
  if (rules === null && !msg) return null
  return (
    <Section title="Privacy">
      <p className="text-sm text-muted-foreground">
        These rules run on their own twice a day. Anonymized records keep their counts for reports, without anything that identifies the person.
      </p>
      {rules && rules.length > 0 ? (
        <div className="overflow-x-auto">
          <table className="mt-3 w-full text-sm">
            <thead><Tr head="plain"><Th weight="inherit">Rule</Th><Th density="none" weight="inherit">Due now</Th><Th density="none" weight="inherit">Examples</Th></Tr></thead>
            <tbody>
              {rules.map((r) => (
                <tr key={r.name} className="border-t">
                  <Td density="cozy">{r.label}</Td>
                  <td>{r.count} to {r.does}</td>
                  <Td density="none" tone="muted">{r.examples.map((x) => x.title).filter(Boolean).slice(0, 3).join(', ')}</Td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : <p className="mt-2 text-sm">This app has no retention rules.</p>}
      {rules && rules.some((r) => r.count > 0) && (
        <Button variant="outline" className="mt-3" onClick={async () => {
          if (!(await confirmAction({ title: 'Anonymize or delete these records now?', body: 'This cannot be undone.', action: 'Apply the rules', destructive: true }))) return
          try {
            const done = await retentionApply(workspace, app.key)
            setMsg(`Done: ${Object.entries(done).map(([k, n]) => `${k} ${n}`).join(', ')}`)
            reload()
          } catch (e) {
            setMsg(e instanceof Error ? e.message : String(e))
          }
        }}>Run the rules now</Button>
      )}
      <div className="mt-5 flex flex-wrap items-end gap-2">
        <label className="block text-sm">
          <span className="mb-1 block font-medium">Export everything about one person (a data request)</span>
          <input className={INPUT} type="email" placeholder="their email" value={email} onChange={(e) => setEmail(e.target.value)} />
        </label>
        <Button variant="outline" disabled={!email} onClick={async () => {
          try {
            const data = await subjectExport(workspace, app.key, email)
            const url = URL.createObjectURL(new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' }))
            const a = document.createElement('a')
            a.href = url
            a.download = `${app.key}-${email}.json`
            a.click()
            URL.revokeObjectURL(url)
          } catch (e) {
            setMsg(e instanceof Error ? e.message : String(e))
          }
        }}>Download</Button>
      </div>
      {msg && <p className="mt-2 text-sm">{msg}</p>}
    </Section>
  )
}

/** Let the agent onto the open draft, then open a chat with it where it lives (its
 * home workspace, which need not be the app's) and hand it the request. */
async function ask(workspace: string, app: InstalledApp, text: string, agent: AppHelper) {
  await addHelper(workspace, app.key, agent.slug)
  const session = await createSession({ workspace: agent.home, agentSlug: agent.slug, title: `Customize ${app.name}` })
  const page = customizeUrl(workspace, app.key)
  await sendMessage(session.id, [
    `Please change the ${app.name} app in the "${workspace}" workspace for me. Here is what I want, in my words:`,
    '',
    `> ${text.split('\n').join('\n> ')}`,
    '',
    `How: read the app's guide first (tool get_workspace_app_guide, workspace="${workspace}", key="${app.key}", brief=true; then page=<slug> for the code of a page you will change), then add each`,
    'change to the open draft with add_workspace_app_change, putting my words in its `intent`. Prefer adding fields,',
    'options, settings and slot fills over replacing pages. Do NOT publish — I will try the draft\'s test copy and publish',
    `it myself at ${page}. Tell me in plain words what you changed and anything you could not do.`,
  ].join('\n'))
  return session
}

function customizeUrl(workspace: string, key: string) {
  return `${window.location.origin}${import.meta.env.BASE_URL.replace(/\/$/, '')}/w/${encodeURIComponent(workspace)}/apps/${key}/customize`
}

const MCP_URL = `${window.location.origin}${import.meta.env.BASE_URL.replace(/\/$/, '')}/api/mcp/`

function AskAgent({ workspace, app, draftId, busy, onAsk }: {
  workspace: string; app: InstalledApp; draftId: number | null; busy: boolean; onAsk: (text: string, agent: AppHelper) => void
}) {
  const [helpers, setHelpers] = useState<AppHelper[] | null>(null)
  const [agent, setAgent] = useState('')
  const [text, setText] = useState('')
  useEffect(() => {
    listHelpers(workspace, app.key).then((rows) => {
      setHelpers(rows)
      setAgent((cur) => cur || rows.find((h) => h.reachable)?.slug || '')
    }, () => setHelpers([]))
  }, [workspace, app.key])
  const reachable = (helpers ?? []).filter((h) => h.reachable)
  const outside = (helpers ?? []).filter((h) => !h.reachable)
  const picked = reachable.find((h) => h.slug === agent)
  return (
    <div className="space-y-2">
      <label className="block text-sm font-medium" htmlFor="ask">Describe what you want, in your own words</label>
      <textarea id="ask" className={INPUT} rows={3} value={text} onChange={(e) => setText(e.target.value)}
        placeholder={`e.g. “Ask applicants whether they need visa sponsorship, and add a Phone screen stage before Interview.”`} />
      <div className="flex flex-wrap items-center gap-2">
        {reachable.length > 0 ? (
          <>
            <select aria-label="Agent to ask" value={agent} onChange={(e) => setAgent(e.target.value)}>
              {reachable.map((a) => <option key={a.slug} value={a.slug}>{a.name}{a.home !== workspace ? ` (from ${a.home})` : ''}</option>)}
            </select>
            <Button  disabled={busy || !text.trim() || !picked}
              onClick={() => { if (picked) { onAsk(text.trim(), picked); setText('') } }}>
              {draftId ? 'Ask' : 'Start a draft and ask'}
            </Button>
          </>
        ) : helpers === null ? (
          <span className="text-sm text-muted-foreground">Looking for agents you can ask…</span>
        ) : (
          <span className="text-sm text-muted-foreground">No agent can reach this workspace yet. Use your own Claude (below), or the forms.</span>
        )}
      </div>
      {outside.length > 0 && reachable.length === 0 && (
        <p className="text-xs text-muted-foreground">
          {outside.slice(0, 3).map((h) => h.name).join(', ')}{outside.length > 3 ? ' and others' : ''} could help, but{' '}
          {outside.length === 1 ? 'is' : 'are'} not a member of this workspace. A workspace admin adds{' '}
          {outside.slice(0, 3).map((h) => h.login).join(', ')} as a member (a viewer is enough).
        </p>
      )}
      {reachable.length > 0 && (
        <p className="text-xs text-muted-foreground">
          The agent works in a chat you can follow. It may change and test only this draft, for as long as the draft is open,
          and never publishes: you try the test copy and publish it yourself.
        </p>
      )}
      {helpers !== null && <OwnClaude workspace={workspace} app={app} open={reachable.length === 0} />}
    </div>
  )
}

/** The other way in: the person's own Claude (or any MCP client), signed in as them
 * to canopy's MCP server, where every route of this page is a tool. */
function OwnClaude({ workspace, app, open }: { workspace: string; app: InstalledApp; open: boolean }) {
  const [copied, setCopied] = useState('')
  const prompt = [
    `Change the ${app.name} app in my canopy workspace "${workspace}" (app key "${app.key}").`,
    `First read its guide with get_workspace_app_guide (brief=true, then page=<slug> for the code of a page you will change). Start a draft with start_workspace_app_draft if none is open,`,
    `add each change with add_workspace_app_change (put my words in "intent"), then run check_workspace_app_draft.`,
    `Do not publish: I will try the test copy and publish at ${customizeUrl(workspace, app.key)}`,
    ``,
    `What I want: `,
  ].join('\n')
  async function copy(what: string, value: string) {
    setCopied((await copyText(value)) ? what : '')
  }
  return (
    <details className="mt-4 rounded-md border border-border p-3 text-sm" open={open}>
      <summary className="cursor-pointer font-medium">{open ? 'Use your own Claude' : 'Or use your own Claude'}</summary>
      <ol className="mt-2 list-decimal space-y-2 pl-5 text-muted-foreground">
        <li>
          In Claude, add a custom connector with this address, and sign in to canopy when it asks:
          <div className="mt-1 flex flex-wrap items-center gap-2">
            <code className="rounded bg-muted px-2 py-1 text-xs text-foreground">{MCP_URL}</code>
            <Button variant="link" size="inline" className="text-xs" onClick={() => copy('url', MCP_URL)}>{copied === 'url' ? 'Copied' : 'Copy'}</Button>
          </div>
        </li>
        <li>
          Start a chat with this, and finish the last line in your own words:
          <pre className="mt-1 whitespace-pre-wrap rounded bg-muted p-2 text-xs text-foreground">{prompt}</pre>
          <Button variant="link" size="inline" className="text-xs" onClick={() => copy('prompt', prompt)}>{copied === 'prompt' ? 'Copied' : 'Copy'}</Button>
        </li>
        <li>Its changes appear in the draft here, like anyone else's. It acts as you, so it can do only what you can.</li>
      </ol>
    </details>
  )
}

function VersionPicker({ busy, onPick }: { busy: boolean; onPick: (files: File[]) => void }) {
  const file = useRef<HTMLInputElement>(null)
  const folder = useRef<HTMLInputElement>(null)
  const pick = (e: ChangeEvent<HTMLInputElement>) => {
    const files = Array.from(e.target.files ?? [])
    e.target.value = '' // the same file, changed, can be chosen again
    if (files.length) onPick(files)
  }
  return (
    <div className="flex flex-wrap gap-2">
      <input ref={file} type="file" accept=".json" hidden onChange={pick} aria-label="Manifest file" />
      <input ref={folder} type="file" hidden onChange={pick} aria-label="App folder" {...{ webkitdirectory: '' }} />
      <Button variant="outline" disabled={busy} onClick={() => file.current?.click()}>Choose a manifest file</Button>
      <Button variant="outline" disabled={busy} onClick={() => folder.current?.click()}>Choose a folder</Button>
    </div>
  )
}

export function DraftPanel({ workspace, app, draft, m, busy, run, testHref, onPoll }: {
  workspace: string; app: InstalledApp; draft: AppDraft; m: Manifest; busy: boolean
  run: (fn: () => Promise<unknown>, done?: string) => Promise<void>; testHref: (slug: string) => string
  onPoll: () => Promise<void>
}) {
  const r = draft.review
  const [polling, setPolling] = useState(0)
  // After asking an agent, watch the draft for its changes for a few minutes.
  useEffect(() => {
    if (!polling) return
    const t = setInterval(() => { onPoll().catch(() => {}) }, 5000)
    const stop = setTimeout(() => setPolling(0), 5 * 60 * 1000)
    return () => { clearInterval(t); clearTimeout(stop) }
  }, [polling, onPoll])
  const checks = r.checks
  const updateRisks = r.template_change?.risks ?? []
  const needsAdmin = (r.risks.length > 0 || updateRisks.length > 0) && !app.may_manage
  const pages = m.pages.filter((p) => p.nav)
  const whole = draft.origin === 'release'

  return (
    <>
      <Section title={`Draft v${draft.number}${draft.origin === 'upgrade' ? ` — update to template ${draft.template_version}` : whole ? `: the whole of version ${draft.template_version}` : ''}`}
        actions={<Button variant="link-danger" size="inline" className="text-sm" disabled={busy}
          onClick={async () => (await confirmAction({ title: 'Discard this draft and its test copy?', action: 'Discard', destructive: true })) && run(() => discardDraft(workspace, app.key), 'Draft discarded.')}>Discard draft</Button>}>
        {r.template_change && (
          <div className="mb-4 rounded-md border border-primary/30 bg-primary/10 p-3 text-sm">
            <div className="font-medium">{whole ? 'New version' : 'Template update'} {r.template_change.from} → {r.template_change.to}</div>
            {r.template_change.changelog && <div className="mt-1 whitespace-pre-wrap text-muted-foreground">{r.template_change.changelog}</div>}
            {updateRisks.length > 0 ? (
              <div className="mt-3 rounded-md border border-warning/40 bg-warning/10 p-2">
                <div className="font-medium">{whole
                  ? 'This version changes what the app can reach, or who can see or do what. A workspace admin publishes it, or a maintainer allowed to change permissions:'
                  : 'This update changes who can see or do what — a workspace admin publishes it:'}</div>
                <ul className="mt-1 list-disc pl-5">{updateRisks.map((x) => <li key={x}>{x}</li>)}</ul>
              </div>
            ) : (
              <div className="mt-2 text-xs text-muted-foreground">Compared with the version you run, this {whole ? 'version' : 'update'} changes no roles, no access to records or fields, nothing public, no email recipients and no retention.</div>
            )}
          </div>
        )}
        {r.quarantine.length > 0 && (
          <div className="mb-4 rounded-md border border-destructive/40 bg-destructive/10 p-3 text-sm">
            <div className="font-medium text-destructive">{r.quarantine.length} of your changes no longer fit and were set aside</div>
            <ul className="mt-2 space-y-2">
              {r.quarantine.map((q) => (
                <li key={q.id} className="flex flex-wrap items-start justify-between gap-2">
                  <div>
                    <div>{q.summary}</div>
                    <div className="text-xs text-muted-foreground">Why: {q.reason}{q.intent ? ` · You asked: “${q.intent}”` : ''}</div>
                  </div>
                  <Button variant="outline" disabled={busy} onClick={() => run(() => removeChange(workspace, app.key, q.id))}>Remove</Button>
                </li>
              ))}
            </ul>
            <div className="mt-2 text-xs">Ask the agent to redo any of these the new way, then remove the old one.</div>
          </div>
        )}
        <h3 className="mb-2 text-sm font-semibold">Changes ({r.changes.length})</h3>
        {r.changes.length === 0 ? (
          <p className="text-sm text-muted-foreground">{whole ? "None of the workspace's own changes: this is the version exactly as it was sent." : 'No changes yet — this is the app as the template ships it.'}</p>
        ) : (
          <ul className="divide-y divide-border rounded-md border border-border">
            {r.changes.map((c) => (
              <li key={c.id} className="flex flex-wrap items-start justify-between gap-2 px-3 py-2 text-sm">
                <div className="min-w-0">
                  <div>{c.summary} {!c.new && <span className="text-xs text-muted-foreground">(already live)</span>}
                    {c.risk && c.new && <span className="ml-1 rounded bg-warning/15 px-1.5 text-xs">needs an admin: {c.risk}</span>}</div>
                  {c.intent && <div className="text-xs text-muted-foreground">“{c.intent}” — {c.by}</div>}
                </div>
                <Button variant="link-danger" size="inline" className="text-xs" disabled={busy}
                  onClick={() => run(() => removeChange(workspace, app.key, c.id))}>Remove</Button>
              </li>
            ))}
          </ul>
        )}
        {(r.warnings ?? []).map((w) => <p key={w} className="mt-2 text-xs text-warning">{w}.</p>)}
        {r.forked_pages.length > 0 && (
          <p className="mt-2 text-xs text-warning">Replaced pages ({r.forked_pages.join(', ')}) no longer receive template updates.</p>
        )}
      </Section>

      <Section title="Ask for a change">
        <AskAgent workspace={workspace} app={app} draftId={draft.id} busy={busy}
          onAsk={(text, agent) => run(async () => { await ask(workspace, app, text, agent); setPolling(Date.now()) },
            'The agent is on it. Its changes appear above as it makes them.')} />
      </Section>

      <Section title="Or change it yourself">
        <div className="grid gap-6 md:grid-cols-2">
          <AddQuestion m={m} busy={busy} add={(ops) => run(async () => { for (const op of ops) await addChange(workspace, app.key, op) }, 'Added to the draft.')} />
          <AddOption m={m} busy={busy} add={(op) => run(() => addChange(workspace, app.key, op), 'Added to the draft.')} />
        </div>
        <Settings m={m} busy={busy} save={(ops) => run(async () => { for (const op of ops) await addChange(workspace, app.key, op) }, 'Settings saved to the draft.')} />
      </Section>

      <Section title="Try it, then publish">
        <p className="mb-2 text-sm">Open the draft's test copy: made-up data, and nothing is emailed or made live.</p>
        <div className="mb-4 flex flex-wrap gap-2">
          {pages.map((p) => (
            <Link key={p.slug} className={buttonVariants({ variant: 'outline' })} to={testHref(p.slug)}>{p.title}{p.audience === 'public' ? ' (as a visitor)' : ''}</Link>
          ))}
        </div>
        <div className="mb-4">
          <div className="flex items-center gap-2">
            <Button variant="outline" disabled={busy} onClick={() => run(() => runChecks(workspace, app.key))}>Run the checks</Button>
            {checks.ran_at && <span className={`text-sm ${checks.ok ? 'text-success' : 'text-destructive'}`}>{checks.ok ? 'All checks pass.' : 'Some checks fail.'}</span>}
          </div>
          {checks.results && (
            <ul className="mt-2 space-y-1 text-sm">
              {checks.results.map((c) => (
                <li key={c.name}>{c.ok ? '✓' : '✗'} {c.name}{c.origin === 'workspace' ? ' (yours)' : ''}{c.error && <span className="block pl-4 text-xs text-destructive">{c.error}</span>}</li>
              ))}
            </ul>
          )}
        </div>
        <div className="flex flex-wrap items-center gap-3">
          <Button  disabled={busy || r.quarantine.length > 0 || needsAdmin}
            onClick={() => run(() => publishDraft(workspace, app.key, draft.digest), 'Published — the draft is now the live app.')}>
            Publish
          </Button>
          {needsAdmin && <span className="text-sm text-muted-foreground">This draft{updateRisks.length > 0 && !whole ? '’s template update' : ''} changes what the public sees or who can do what, so a workspace admin publishes it.</span>}
          {r.quarantine.length > 0 && <span className="text-sm text-muted-foreground">Deal with the set-aside changes first.</span>}
          <span className="text-xs text-muted-foreground">Publishing runs the checks again first, and makes live exactly what this page shows.</span>
        </div>
      </Section>
    </>
  )
}

function AddQuestion({ m, busy, add }: { m: Manifest; busy: boolean; add: (ops: Record<string, unknown>[]) => void }) {
  const forms = useMemo(() => Object.entries(m.actions).filter(([, a]) => a.enabled !== false && a.input.length > 0), [m])
  const [action, setAction] = useState(forms.find(([k]) => k === 'apply')?.[0] ?? forms[0]?.[0] ?? '')
  const [label, setLabel] = useState('')
  const [type, setType] = useState('text')
  const [options, setOptions] = useState('')
  const [required, setRequired] = useState(false)
  const a = m.actions[action]
  const key = 'x_' + label.toLowerCase().replace(/[^a-z0-9]+/g, '_').replace(/^_+|_+$/g, '').slice(0, 36)
  const intent = `Add the question “${label}” to “${a?.label}”.`
  return (
    <div className="space-y-2">
      <h3 className="text-sm font-semibold">Add a question to a form</h3>
      <select className={INPUT} value={action} onChange={(e) => setAction(e.target.value)}>
        {forms.map(([k, f]) => <option key={k} value={k}>{f.label}{f.role === 'public' ? ' (public form)' : ''}</option>)}
      </select>
      <input className={INPUT} placeholder="The question, e.g. Do you need visa sponsorship?" value={label} onChange={(e) => setLabel(e.target.value)} />
      <div className="flex flex-wrap items-center gap-2 text-sm">
        <select value={type} onChange={(e) => setType(e.target.value)}>
          <option value="text">Short answer</option><option value="longtext">Long answer</option><option value="bool">Yes / no</option>
          <option value="enum">Choose one</option><option value="number">Number</option><option value="date">Date</option>
          <option value="url">Link</option><option value="file">File</option>
        </select>
        <label className="flex items-center gap-1"><input type="checkbox" checked={required} onChange={(e) => setRequired(e.target.checked)} /> Required</label>
      </div>
      {type === 'enum' && <input className={INPUT} placeholder="Choices, separated by commas" value={options} onChange={(e) => setOptions(e.target.value)} />}
      <Button variant="outline" disabled={busy || key.length < 3 || !a}
        onClick={() => {
          const field: Record<string, unknown> = { type, label, required }
          if (type === 'enum') field.options = options.split(',').map((s) => s.trim()).filter(Boolean)
          add([{ op: 'add_field', collection: a.collection, key, field, intent },
            { op: 'set_action', action, add_input: [key], intent }])
          setLabel('')
          setOptions('')
        }}>Add question</Button>
      {required && <p className="text-xs text-muted-foreground">A required question can make the checks fail if a form the app relies on doesn't ask it — run the checks to see.</p>}
    </div>
  )
}

function AddOption({ m, busy, add }: { m: Manifest; busy: boolean; add: (op: Record<string, unknown>) => void }) {
  const lists = useMemo(() => Object.entries(m.collections).flatMap(([c, col]) => Object.entries(col.fields)
    .filter(([, f]) => f.type === 'enum' && f.extensible)
    .map(([f, spec]) => ({ id: `${c}.${f}`, collection: c, field: f, label: `${spec.label ?? f} (${col.label ?? c})`, options: spec.options ?? [] }))), [m])
  const [id, setId] = useState(lists.find((l) => l.field === 'stage')?.id ?? lists[0]?.id ?? '')
  const [option, setOption] = useState('')
  const [before, setBefore] = useState('')
  const list = lists.find((l) => l.id === id)
  return (
    <div className="space-y-2">
      <h3 className="text-sm font-semibold">Add a stage or a choice to a list</h3>
      <select className={INPUT} value={id} onChange={(e) => { setId(e.target.value); setBefore('') }}>
        {lists.map((l) => <option key={l.id} value={l.id}>{l.label}</option>)}
      </select>
      <input className={INPUT} placeholder="New choice, e.g. Phone screen" value={option} onChange={(e) => setOption(e.target.value)} />
      <select className={INPUT} value={before} onChange={(e) => setBefore(e.target.value)}>
        <option value="">At the end (before any fixed last step)</option>
        {list?.options.map((o) => <option key={o} value={o}>Before “{o}”</option>)}
      </select>
      <div className="text-xs text-muted-foreground">Now: {list?.options.join(' → ')}</div>
      <Button variant="outline" disabled={busy || !option.trim() || !list}
        onClick={() => {
          add({ op: 'add_option', collection: list!.collection, field: list!.field, option: option.trim(), ...(before ? { before } : {}),
            intent: `Add “${option.trim()}” to ${list!.label}${before ? ` before “${before}”` : ''}.` })
          setOption('')
        }}>Add</Button>
    </div>
  )
}

function Settings({ m, busy, save }: { m: Manifest; busy: boolean; save: (ops: Record<string, unknown>[]) => void }) {
  const current = useMemo(() => Object.fromEntries(Object.entries(m.settings).map(([k, s]) => [k, s.value ?? s.default ?? ''])), [m])
  const [values, setValues] = useState<Record<string, unknown>>(current)
  useEffect(() => setValues(current), [current])
  const changed = Object.keys(values).filter((k) => values[k] !== current[k])
  if (Object.keys(m.settings).length === 0) return null
  return (
    <div className="mt-6 space-y-3">
      <h3 className="text-sm font-semibold">Settings and wording</h3>
      <p className="text-xs text-muted-foreground">Emails can use {'{{name}}'}, {'{{job.title}}'} and {'{{settings.company_name}}'}.</p>
      <div className="grid gap-3 md:grid-cols-2">
        {Object.entries(m.settings).map(([k, s]) => (
          <label key={k} className={`block text-sm ${s.type === 'longtext' ? 'md:col-span-2' : ''}`}>
            <span className="mb-1 block font-medium">{s.label}</span>
            {s.type === 'bool' ? (
              <input type="checkbox" checked={values[k] === true} onChange={(e) => setValues({ ...values, [k]: e.target.checked })} />
            ) : s.type === 'longtext' ? (
              <textarea className={INPUT} rows={5} value={String(values[k] ?? '')} onChange={(e) => setValues({ ...values, [k]: e.target.value })} />
            ) : s.type === 'number' ? (
              <input className={INPUT} type="number" min={0} value={String(values[k] ?? '')}
                onChange={(e) => setValues({ ...values, [k]: e.target.value === '' ? null : Number(e.target.value) })} />
            ) : (
              <input className={INPUT} type={s.type === 'color' ? 'color' : 'text'} value={String(values[k] ?? '')}
                onChange={(e) => setValues({ ...values, [k]: e.target.value })} />
            )}
          </label>
        ))}
      </div>
      <Button variant="outline" disabled={busy || changed.length === 0}
        onClick={() => save(changed.map((k) => ({ op: 'set_setting', key: k, value: values[k], intent: `Set “${m.settings[k].label}”.` })))}>
        Save {changed.length || ''} setting{changed.length === 1 ? '' : 's'} to the draft
      </Button>
    </div>
  )
}

/** The agents this app offers: an agent of the workspace with an entry for it, and the app roles its access
 *  list offers that entry to (an `app_role` line). Whoever holds one of those roles reaches the agent here,
 *  by email and in any chat, held to that entry. Changed on the agent's access page, by its admin. */
function OfferedAgents({ app }: { app: InstalledApp }) {
  const scoped = useScopedPath()
  const agents = app.agents ?? []
  if (agents.length === 0) return null
  return (
    <Section title="Agents this app offers">
      <ul className="divide-y divide-border text-sm">
        {agents.map((a) => (
          <li key={a.slug} className="flex flex-wrap items-baseline justify-between gap-2 py-1.5">
            <Link className="font-medium hover:underline" to={scoped(`/agents/${a.slug}/settings/roles`)}>{a.name}</Link>
            <span className="text-muted-foreground">
              {(a.to_app_roles ?? []).length > 0
                ? `to everyone with the app role ${(a.to_app_roles ?? []).join(', ')}`
                : 'to nobody by app role yet'}
              {a.named_people ? ` · and ${a.named_people} named ${a.named_people === 1 ? 'person' : 'people'}` : ''}
            </span>
          </li>
        ))}
      </ul>
      <p className="mt-2 text-xs text-muted-foreground">
        The agent's admin chooses which app roles reach it, on the agent's access page.
      </p>
    </Section>
  )
}

export function Maintainers({ workspace, app }: { workspace: string; app: InstalledApp }) {
  const [grants, setGrants] = useState<AppGrant[]>([])
  // App roles go only to members of the workspace, or to a team the admin is in: pick, never type an address.
  const [members, setMembers] = useState<MemberOut[] | null>(null)
  const [tree, setTree] = useState<WorkspaceOut[]>([])
  const load = useCallback(() => {
    listGrants(workspace, app.key).then((gs) => setGrants(gs.filter((g) => g.role !== 'maintainer')), () => setGrants([]))
  }, [workspace, app.key])
  useEffect(load, [load])
  useEffect(() => { listMembers(workspace).then(setMembers, () => setMembers([])) }, [workspace])
  useEffect(() => { listWorkspaces().then(setTree, () => setTree([])) }, [])
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const roles = Object.keys((app.manifest as { roles?: Record<string, unknown> } | null)?.roles ?? {})
  const [giving, setGiving] = useState('')
  if (roles.length === 0) return null
  const role = roles.includes(giving) ? giving : roles[0]
  const change = (fn: () => Promise<unknown>) => {
    setError(null)
    setBusy(true)
    return fn().then(load, (e: unknown) => setError(e instanceof Error ? e.message : String(e))).finally(() => setBusy(false))
  }
  const give = (g: { kind?: string; email?: string; team?: string }, r: string) =>
    g.kind === 'team' ? addTeamGrant(workspace, app.key, g.team ?? '', r) : addGrant(workspace, app.key, g.email ?? '', r)
  // A grant is one (person or team, role) row, so changing a role gives the new one first and only then
  // takes the old one back: a refused grant leaves them with the role they had.
  const changeRole = (g: AppGrant, r: string) => {
    if (r === g.role) return
    change(() => give(g, r).then(() => removeGrant(workspace, app.key, g.id)))
  }
  const nameOf = (g: AppGrant) => (g.kind === 'team' ? g.name || g.team || 'a team' : g.email)
  const rows: SharedWithRow[] = grants.map((g) => ({
    key: String(g.id),
    kind: g.kind === 'team' ? 'team' : 'person',
    name: nameOf(g),
    note: g.kind === 'team' ? 'each of its people who is a member here' : undefined,
    // A team the admin is not in reads "a team elsewhere": they may take it back, not change it.
    control: g.kind === 'team' && g.team === 'elsewhere'
      ? <span className="text-[12px] text-muted-foreground">{g.role}</span>
      : (
        <select aria-label={`Role for ${nameOf(g)}`}
          value={g.role} disabled={busy} onChange={(e) => changeRole(g, e.target.value)}>
          {roles.map((r) => <option key={r} value={r}>{r}</option>)}
        </select>
      ),
  }))
  const holding = new Set(grants.filter((g) => g.role === role).map((g) => (g.kind === 'team' ? `team:${g.team}` : `person:${g.email}`)))
  const root = tree.find((w) => w.slug === workspace)?.root
  const choices: ShareRecipient[] = [
    ...(members ?? [])
      .filter((m) => !holding.has(`person:${m.email}`))
      .map((m) => ({ kind: 'person' as const, id: m.email, name: m.email, group: 'People' })),
    // The workspaces list holds only the teams the admin is in.
    ...tree
      .filter((w) => w.kind === 'team' && root && w.root === root && !holding.has(`team:${w.slug}`))
      .map((w) => ({ kind: 'team' as const, id: w.slug, name: w.display_name || w.slug, group: 'Teams' })),
  ]
  const add = (c: ShareRecipient) =>
    change(() => give(c.kind === 'team' ? { kind: 'team', team: c.id } : { kind: 'person', email: c.id }, role))
  return (
    <Section title="Who has which role in this app">
      <p className="mb-2 text-sm text-muted-foreground">
        The app's own roles come with workspace roles; give one here to someone, or a team, who needs it.
      </p>
      {error && <div className="mb-2 text-sm text-destructive">{error}</div>}
      <div className="mb-3">
        <SharedWithList rows={rows} disabled={busy} empty="Nobody yet." testId="app-grants"
          onRemove={(r) => change(() => removeGrant(workspace, app.key, Number(r.key)))} />
      </div>
      <label className="mb-2 flex items-center gap-2 text-sm">
        Give the role
        <select aria-label="Role to give"
          value={role} onChange={(e) => setGiving(e.target.value)}>
          {roles.map((r) => <option key={r} value={r}>{r}</option>)}
        </select>
      </label>
      {members === null
        ? <Loading label="Loading members…" rows={2} />
        : <ShareWithPicker choices={choices} onAdd={(c) => void add(c)} disabled={busy} label="to" placeholder="Choose a member or a team"
            empty={`Everyone here already has ${role}.`} testId="app-grant-picker" />}
      <p className="mt-1 text-xs text-muted-foreground">To let someone publish new versions, use <b>Who can publish new versions</b> above. Only members of this workspace are listed, and the teams you are in: a team's role is held by each of its people who is a member of this workspace. For someone outside it, invite them under <b>App members</b> below.</p>
    </Section>
  )
}

const LEVELS: { value: MaintainerLevel; label: string }[] = [
  { value: 'content', label: 'Content only' },
  { value: 'permissions', label: 'Content and permissions' },
]

/** Who may publish new versions of this one app without an admin each time — a person, or
 * an agent whose login is a member — and how far: content only, or permissions too. */
function Publishers({ workspace, app }: { workspace: string; app: InstalledApp }) {
  const [rows, setRows] = useState<AppMaintainer[]>([])
  const [members, setMembers] = useState<MemberOut[] | null>(null)
  const [error, setError] = useState<string | null>(null)
  const load = useCallback(() => { listMaintainers(workspace, app.key).then(setRows, () => setRows([])) }, [workspace, app.key])
  useEffect(load, [load])
  useEffect(() => { listMembers(workspace).then(setMembers, () => setMembers([])) }, [workspace])
  const candidates: Candidate[] = (members ?? []).map((m) => ({ user_id: m.user_id, email: m.email, display_name: m.display_name || m.email }))
  const change = (fn: () => Promise<unknown>) => {
    setError(null)
    fn().then(load, (e: unknown) => setError(e instanceof Error ? e.message : String(e)))
  }
  return (
    <Section title="Who can publish new versions">
      <p className="mb-1 text-sm">Maintainers draft, test and publish new versions of {app.name} without asking an admin each time.</p>
      <details className="mb-3 text-sm text-muted-foreground">
        <summary className="cursor-pointer select-none">What the two levels allow</summary>
        <ul className="mt-1 list-disc space-y-0.5 pl-5">
          <li><b>Content only</b>: versions that change nothing about who can see or do what.</li>
          <li><b>Content and permissions</b>: also versions that change its roles, actions, public pages, Salesforce calls or
            the browser tabs it opens beside. Choose this for someone who reworks the app itself.</li>
        </ul>
        <p className="mt-1">Every version records who published it and what it changed.</p>
      </details>
      {error && <div className="mb-2 text-sm text-destructive">{error}</div>}
      <div className="overflow-x-auto">
        <table className="mb-3 w-full text-sm">
          <tbody>
            {rows.map((r) => (
              <Tr rule="bottom-last" key={r.id}>
                <Td density="cozy">{r.name}{r.agent && <span className="ml-1 text-xs text-muted-foreground">agent</span>}
                  <div className="text-xs text-muted-foreground">{r.email}</div></Td>
                <td>
                  <select aria-label={`Level for ${r.name}`}
                    value={r.level} onChange={(e) => change(() => setMaintainer(workspace, app.key, r.email, e.target.value as MaintainerLevel))}>
                    {LEVELS.map((l) => <option key={l.value} value={l.value}>{l.label}</option>)}
                  </select>
                </td>
                <Td density="none" tone="muted" className="text-xs">{r.granted_by ? `by ${r.granted_by}, ` : ''}{r.granted_at.slice(0, 10)}</Td>
                <Td density="none" align="right">
                  <Button variant="link-danger" size="inline" className="text-xs"
                    onClick={async () => (await confirmAction({ title: `Stop ${r.name} publishing new versions of ${app.name}?`, action: 'Stop' }))
                      && change(() => removeMaintainer(workspace, app.key, r.id))}>Remove</Button>
                </Td>
              </Tr>
            ))}
            {rows.length === 0 && <Tr><Td density="cozy" tone="muted">Only workspace admins, for now.</Td></Tr>}
          </tbody>
        </table>
      </div>
      <AddPeoplePicker candidates={candidates} loading={members === null} options={LEVELS} defaultRole="content"
        onAdd={(email, level) => setMaintainer(workspace, app.key, email, level as MaintainerLevel).then(load)} />
      <p className="mt-1 text-xs text-muted-foreground">Only members of this workspace are listed; an agent appears once its login is a member.</p>
    </Section>
  )
}
