// "Suggest a change" on a specialty: say it in words, and its lead agent drafts it. Anyone who
// uses a specialty can improve it without knowing it is files.
import type { JSX } from 'react'
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from 'canopy-ui/ui'

import { AskAgentBox } from '@/components/agents/AskAgentBox'
import { useAgentName } from '@/components/people/ActorChip'

/** The message its lead agent gets: the person's words, then what to do with them. */
export function suggestionMessage(name: string, address: string, words: string): string {
  return (
    `A suggestion for the ${name} specialty (${address}):\n\n${words}\n\n` +
    'Read its current files, then put the change up as a draft (put_project_files_draft) and tell me what you changed. ' +
    'If you think it should not change, say why instead.'
  )
}

export function SuggestChange({ open, onOpenChange, project, agent }: {
  open: boolean
  onOpenChange: (open: boolean) => void
  project: { name: string; address: string }
  agent: { slug: string; workspace: string }
}): JSX.Element {
  const name = useAgentName(agent.workspace)(agent.slug)
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>Suggest a change to {project.name}</DialogTitle>
          <DialogDescription>{name} keeps it. {name} drafts your change, and it is live for every agent once published.</DialogDescription>
        </DialogHeader>
        <AskAgentBox
          bare
          autoFocus
          agent={{ slug: agent.slug, name, workspace: agent.workspace }}
          label="What should change?"
          placeholder="For example: always check the page on a phone before calling it done."
          action="Send suggestion"
          note={`Opens a session with ${name}.`}
          compose={(words) => suggestionMessage(project.name, project.address, words)}
        />
      </DialogContent>
    </Dialog>
  )
}
