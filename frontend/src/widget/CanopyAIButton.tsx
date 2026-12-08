import { Sparkles } from 'lucide-react'
import { Button } from 'canopy-ui/ui'
import { useAssistant } from './assistant'

/** "Canopy AI" beside Send, where a page hides the floating bubble (it sat on
 *  Send). Opens and closes the same widget the bubble does; absent when the
 *  widget is not up. `compact` is an icon button of the same name, for a
 *  header with no room for the words (an app page's on a phone). */
export function CanopyAIButton({ compact = false }: { compact?: boolean }) {
  const assistant = useAssistant()
  if (!assistant) return null
  if (compact) {
    return (
      <button
        type="button"
        aria-label="Canopy AI"
        title="Canopy AI"
        data-testid="canopy-ai"
        onClick={() => assistant.toggle()}
        className="flex h-8 w-8 shrink-0 items-center justify-center rounded-md text-primary hover:bg-muted"
      >
        <Sparkles className="h-4 w-4" aria-hidden="true" />
      </button>
    )
  }
  return (
    <Button
      type="button"
      variant="outline"
      size="sm"
      data-testid="canopy-ai"
      onClick={() => assistant.toggle()}
    >
      Canopy AI
    </Button>
  )
}
