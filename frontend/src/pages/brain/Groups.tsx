import { useState, type JSX } from 'react'
import { Button, confirmAction } from 'canopy-ui/ui'

import { createLearningGroup, deleteLearningGroup, listLearningGroups, type LearningGroup } from '@/api/brain'
import { Td, Th, Tr } from '@/components/DataTable'
import { useLoad } from '@/hooks/useLoad'
import { Empty, messageOf, Section, Table } from './parts'

/** Learning groups: projects learned from together, to find what spans them. A name, what to look for and the projects,
 *  nothing more; each project keeps its own learning. A learner is aimed at one in Targets. */
export function Groups({ ws, canManage, onChanged }: { ws: string; canManage: boolean; onChanged: () => void }): JSX.Element {
  const { data: groups, error, reload } = useLoad<LearningGroup[]>(() => listLearningGroups(ws), [ws])
  const [name, setName] = useState('')
  const [projects, setProjects] = useState('')
  const [about, setAbout] = useState('')
  const [busy, setBusy] = useState(false)
  const [note, setNote] = useState('')
  const act = async (what: () => Promise<unknown>, done: string) => {
    setBusy(true)
    setNote('')
    try {
      await what()
      setNote(done)
      reload()
      onChanged()
    } catch (e) {
      setNote(messageOf(e, 'Could not do that'))
    } finally {
      setBusy(false)
    }
  }
  return (
    <Section
      title="Learning groups"
      note="Projects learned from together, to find what spans them. Each project keeps its own learning; only people who read every project in a group see what it finds."
    >
      {groups?.length === 0 && <Empty>No learning groups here.</Empty>}
      {(groups?.length ?? 0) > 0 && (
        <Table>
          <thead>
            <Tr head="label">
              <Th>Group</Th>
              <Th>Projects</Th>
              <Th hideBelow="md">Looks for</Th>
              <Th srOnly>Manage</Th>
            </Tr>
          </thead>
          <tbody>
            {groups?.map((g) => (
              <Tr key={g.handle} rule="bottom-last">
                <Td>{g.name} <span className="font-mono text-muted-foreground">{g.handle}</span></Td>
                <Td>{g.projects.map((p) => p.name).join(', ')}</Td>
                <Td hideBelow="md" tone="muted">{g.about}</Td>
                <Td>
                  {g.can_manage && (
                    <Button size="sm" variant="ghost" disabled={busy} aria-label={`Delete ${g.name}`}
                            onClick={async () => {
                              if (!(await confirmAction({ title: `Delete ${g.name}?`, body: 'Its schedule stops and its findings are removed. Its projects stay as they are.', action: 'Delete', destructive: true }))) return
                              void act(() => deleteLearningGroup(ws, g.handle), `Deleted ${g.name}`)
                            }}>
                      Delete
                    </Button>
                  )}
                </Td>
              </Tr>
            ))}
          </tbody>
        </Table>
      )}
      {canManage && (
        <form aria-label="Make a learning group" className="flex flex-wrap items-center gap-2 text-xs"
              onSubmit={(e) => {
                e.preventDefault()
                void act(() => createLearningGroup(ws, {
                  name: name.trim(), about: about.trim(), handle: '',
                  projects: projects.split(',').map((h) => h.trim()).filter(Boolean),
                }), 'Group made. Aim a learner at it in Targets')
              }}>
          <input aria-label="Group name" placeholder="name" value={name} onChange={(e) => setName(e.target.value)}
                 className="w-40" />
          <input aria-label="Projects in the group" placeholder="projects, comma separated" value={projects}
                 onChange={(e) => setProjects(e.target.value)} className="w-48" />
          <input aria-label="What to look for" placeholder="what to look for (optional)" value={about}
                 onChange={(e) => setAbout(e.target.value)} className="w-64" />
          <Button size="sm" variant="outline" type="submit" disabled={busy || !name.trim() || !projects.trim()}>
            Make group
          </Button>
        </form>
      )}
      {error && <p className="text-xs text-destructive">{messageOf(error, 'Could not load')}</p>}
      {note && <p role="status" className="text-xs text-muted-foreground">{note}</p>}
    </Section>
  )
}
