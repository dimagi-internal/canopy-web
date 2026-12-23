import type { JSX } from 'react'

import { relativeAge } from '@/lib/relativeAge'

/** How long ago, in words ("3 min ago", "yesterday"; "never" for no time), with the full local time on hover. */
export function Ago({ at }: { at: string | null | undefined }): JSX.Element {
  const words = relativeAge(at, new Date(), { seconds: false, words: true })
  if (!at) return <>{words}</>
  return <time dateTime={at} title={new Date(at).toLocaleString()}>{words}</time>
}
