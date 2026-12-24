// Who has been given use of a specialty: a workspace, an agent or a person, of any organisation. Use opens its
// guide, skills and files and nothing else of the project, and only once the side named accepts
// (`docs/architecture/specialties.md` § Giving use to others). An admin of its workspace offers and ends it.
import { useCallback, useEffect, useState, type FormEvent, type JSX } from 'react'
import { Button } from 'canopy-ui/ui'

import { listSpecialtyGrants, offerSpecialty, withdrawSpecialty, type GrantKind, type SpecialtyGrant } from '@/api/work'
import { Section } from '@/components/objectPage/settingsLayout'
import { SharedWithList, type SharedWithRow } from '@/components/sharing/SharedWithList'
import { roleAllows } from '@/lib/workspaceRoles'
import { useWorkspaceRole } from '@/workspace/WorkspaceProvider'

const WHO: Record<GrantKind, { label: string; hint: string }> = {
  workspace: { label: 'Workspace', hint: 'The name in its address, after /w/' },
  agent: { label: 'Agent', hint: 'Its short name, such as eva' },
  person: { label: 'Person', hint: 'Their email address' },
}

export function SpecialtyUse({ workspace, handle }: { workspace: string; handle: string }): JSX.Element | null {
  const manages = roleAllows(useWorkspaceRole(workspace), 'members.manage')
  const [grants, setGrants] = useState<SpecialtyGrant[]>([])
  const [kind, setKind] = useState<GrantKind>('workspace')
  const [who, setWho] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const load = useCallback(
    () =>
      listSpecialtyGrants(workspace, handle)
        .then(setGrants)
        .catch((e: unknown) => setError(e instanceof Error ? e.message : 'Could not load who can use it')),
    [workspace, handle],
  )
  useEffect(() => void load(), [load])

  const run = async (act: () => Promise<unknown>) => {
    setBusy(true)
    setError(null)
    try {
      await act()
      await load()
      return true
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not change it')
      return false
    } finally {
      setBusy(false)
    }
  }
  const submit = async (e: FormEvent) => {
    e.preventDefault()
    if (who.trim() && (await run(() => offerSpecialty(workspace, handle, kind, who.trim())))) setWho('')
  }

  if (!grants.length && !manages) return null
  const rows: SharedWithRow[] = grants.map((g) => ({
    key: String(g.id),
    kind: g.kind,
    name: g.subject,
    note: g.status === 'waiting' ? 'Waiting for them to accept' : 'Can use it',
    warn: g.status === 'waiting',
    fixed: !manages,
  }))

  return (
    <Section
      id="specialty-use"
      title="Can use it"
      description="Workspaces, agents and people, in any organisation, who can open its guide, skills and files. They always get the published version, and see nothing else of the project."
    >
      <div className="space-y-3">
        <SharedWithList
          rows={rows}
          onRemove={(r) => void run(() => withdrawSpecialty(workspace, handle, Number(r.key)))}
          disabled={busy}
          testId="specialty-use"
          empty="Nobody outside this project has been given use of it."
        />
        {manages && (
          <form onSubmit={(e) => void submit(e)} className="flex flex-wrap items-end gap-2 text-[13px]">
            <label className="flex flex-col gap-1">
              <span className="text-muted-foreground">Give use to</span>
              <select value={kind} onChange={(e) => setKind(e.target.value as GrantKind)}>
                {(Object.keys(WHO) as GrantKind[]).map((k) => (
                  <option key={k} value={k}>
                    {WHO[k].label}
                  </option>
                ))}
              </select>
            </label>
            <label className="flex min-w-0 flex-1 flex-col gap-1">
              <span className="text-muted-foreground">{WHO[kind].hint}</span>
              <input
                type={kind === 'person' ? 'email' : 'text'}
                value={who}
                onChange={(e) => setWho(e.target.value)}
                className="w-full"
              />
            </label>
            <Button type="submit" size="sm" disabled={busy || !who.trim()}>
              Offer
            </Button>
          </form>
        )}
        {error && <p role="alert" className="text-[12px] text-destructive">{error}</p>}
      </div>
    </Section>
  )
}
