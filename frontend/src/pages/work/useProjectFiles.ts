// A project's files (or a specialty's guide and skills): what is live, what is drafted, and
// what the viewer may do about it. Read once by the page and shared by the tabs that show it.
import { useCallback, useState } from 'react'

import { errorText } from '@/api/problem'
import { getProjectFiles, type ProjectFiles } from '@/api/work'
import { useLoad } from '@/hooks/useLoad'

export interface ProjectFilesState {
  data: ProjectFiles | null
  /** It could not be read. */
  loadError: string | null
  /** The last change did not work. */
  error: string | null
  busy: boolean
  /** Do something to the files, then read them again. */
  act: (fn: () => Promise<unknown>) => Promise<void>
}

export function useProjectFiles(workspace: string, handle: string): ProjectFilesState {
  const { data, error: loadError, reload } = useLoad(() => getProjectFiles(workspace, handle), [workspace, handle])
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const act = useCallback(
    async (fn: () => Promise<unknown>) => {
      setBusy(true)
      setError(null)
      try {
        await fn()
        reload()
      } catch (err) {
        setError(errorText(err, 'That did not work'))
      } finally {
        setBusy(false)
      }
    },
    [reload],
  )
  return { data, loadError: loadError ? errorText(loadError, 'Could not load the files') : null, error, busy, act }
}
