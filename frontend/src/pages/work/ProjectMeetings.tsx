// A project's meetings: the history of what its people talked about, and what they want done with
// the notes. Those instructions are what an agent works from when it follows up.
import { useCallback, useEffect, useState, type JSX } from 'react'
import { Button, Textarea } from 'canopy-ui/ui'
import { listMeetings, type MeetingRow } from '@/api/meetings'
import { errorText } from '@/api/problem'
import { type ProjectDetail } from '@/api/work'
import { Section } from '@/components/objectPage/settingsLayout'
import { AddMeeting } from '@/components/meetings/AddMeeting'
import { MeetingList } from '@/components/meetings/MeetingList'

export function ProjectMeetings({
  detail,
  workspace,
  handle,
  onSave,
  startAdding = false,
}: {
  detail: ProjectDetail
  workspace: string
  handle: string
  /** Save the instructions; resolves to what went wrong, or null. */
  onSave: (instructions: string) => Promise<string | null>
  /** Opened to add one (the page's Add menu). */
  startAdding?: boolean
}): JSX.Element {
  const [rows, setRows] = useState<MeetingRow[]>([])
  const [error, setError] = useState<string | null>(null)
  const [adding, setAdding] = useState(startAdding)
  const [editing, setEditing] = useState(false)
  const [draft, setDraft] = useState(detail.meeting_instructions ?? '')
  const address = `${workspace}/${handle}`

  const load = useCallback(() => {
    listMeetings({ project: address })
      .then((res) => setRows(res.meetings))
      .catch((err: unknown) => setError(errorText(err, 'Could not load meetings')))
  }, [address])
  useEffect(() => load(), [load])
  const save = async () => {
    const failed = await onSave(draft.trim())
    setError(failed)
    if (!failed) setEditing(false)
  }

  return (
    <Section
      id="project-meetings"
      title="Meetings"
      action={<Button size="sm" variant="outline" onClick={() => setAdding((on) => !on)}>{adding ? 'Close' : 'Add a meeting'}</Button>}
    >
      <div className="space-y-4" data-testid="project-meetings">
        {adding && (
          <AddMeeting workspace={workspace} project={address} projectAgent={detail.agent_slug ?? ''} onSaved={load} />
        )}
        {rows.length > 0 ? (
          <MeetingList rows={rows} showProject={false} />
        ) : (
          !adding && <p className="text-[13px] text-muted-foreground">No meetings in this project yet.</p>
        )}
        {(detail.may_edit || detail.meeting_instructions) && (
          <div className="rounded-lg border border-border bg-card p-4 text-[13px]">
            <div className="flex items-start justify-between gap-2">
              <div>
                <h3 className="font-medium text-foreground">What to do with the notes</h3>
                <p className="text-[12px] text-muted-foreground">An agent follows this after each meeting.</p>
              </div>
              {detail.may_edit && !editing && (
                <Button size="sm" variant="ghost" onClick={() => setEditing(true)}>{detail.meeting_instructions ? 'Edit' : 'Write it'}</Button>
              )}
            </div>
            {editing ? (
              <>
                <Textarea
                  aria-label="What to do with the notes"
                  className="mt-2 min-h-24"
                  value={draft}
                  onChange={(e) => setDraft(e.target.value)}
                  placeholder="For example: file action items as tasks, and draft a recap for the partner."
                />
                <div className="mt-2 flex gap-2">
                  <Button size="sm" onClick={() => void save()}>Save</Button>
                  <Button size="sm" variant="outline" onClick={() => { setDraft(detail.meeting_instructions ?? ''); setEditing(false) }}>Cancel</Button>
                </div>
              </>
            ) : (
              <p className="mt-2 whitespace-pre-wrap text-muted-foreground">
                {detail.meeting_instructions || 'Nothing yet. An agent following up will ask what you need.'}
              </p>
            )}
          </div>
        )}
        {error && <p role="alert" className="text-[12px] text-destructive">{error}</p>}
      </div>
    </Section>
  )
}
