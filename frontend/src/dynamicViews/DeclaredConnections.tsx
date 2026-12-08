import { Fragment } from 'react'
import { Info } from 'lucide-react'
import { DropdownMenu, DropdownMenuContent, DropdownMenuTrigger } from 'canopy-ui/ui'
import type { DeclaredConnection } from './connectionCalls'
import { ConnectionLine } from '@/lib/ConnectionLine'
import { describeLines } from '@/lib/connectionLines'

const title = (s = 'a connected account') => s.charAt(0).toUpperCase() + s.slice(1)

/** "your Salesforce", "your Salesforce and your Google", "Salesforce as eva". */
function accountsWords(connections: readonly DeclaredConnection[]): string {
  const seen = new Set<string>()
  const words: string[] = []
  for (const c of connections) {
    const w = c.as === 'shared' ? `${title(c.provider)} as ${c.agent}` : `your ${title(c.provider)}`
    if (!seen.has(w)) { seen.add(w); words.push(w) }
  }
  if (words.length <= 1) return words[0] ?? ''
  return `${words.slice(0, -1).join(', ')} and ${words[words.length - 1]}`
}

function describe(connections: readonly DeclaredConnection[] | undefined) {
  if (!connections?.length) return []
  return connections
    .map((c) => ({ c, shared: c.as === 'shared', lines: describeLines(c, c.as === 'shared' ? c.agent : 'you') }))
    .filter((d) => d.lines.length)
}

function Lines({ described }: { described: ReturnType<typeof describe> }) {
  return (
    <>
      {described.map(({ c, shared, lines }, i) => (
        <p key={`${c.provider}/${c.as}/${c.agent ?? ''}/${i}`} className="mt-1">
          {shared ? `This screen acts as ${c.agent} in ${title(c.provider)}: ` : `This screen can use your ${title(c.provider)}: `}
          {lines.map((line, n) => (
            <Fragment key={line.code ?? line.words}>
              {n > 0 && ', '}
              <ConnectionLine line={line} />
            </Fragment>
          ))}
        </p>
      ))}
    </>
  )
}

/**
 * What a screen may do in a connected account — its declared connections — said where a reader of it
 * sees it, beside the declared tasks. A screen with none says nothing.
 *
 * One line by default ("This screen uses your Salesforce. What it can do"): the full list of what it
 * may do is one click away, not a paragraph pushing the screen itself below the fold.
 */
export function DeclaredConnections({ connections, className = '' }: { connections: readonly DeclaredConnection[] | undefined; className?: string }) {
  const described = describe(connections)
  if (!described.length) return null
  return (
    <details className={`text-xs text-muted-foreground ${className}`}>
      <summary className="cursor-pointer select-none">
        This screen uses {accountsWords(described.map((d) => d.c))}. <span className="underline">What it can do</span>
      </summary>
      <Lines described={described} />
    </details>
  )
}

/**
 * The same, as an info button in a compact header (an app page's): no line of its own above the
 * screen, the whole of it one click away. The button's name says which accounts, so it is heard too.
 */
export function DeclaredConnectionsInfo({ connections }: { connections: readonly DeclaredConnection[] | undefined }) {
  const described = describe(connections)
  if (!described.length) return null
  const words = accountsWords(described.map((d) => d.c))
  return (
    <DropdownMenu>
      <DropdownMenuTrigger
        aria-label={`This screen uses ${words}: what it can do`}
        title={`This screen uses ${words}`}
        data-testid="app-connections-info"
        className="flex h-8 w-8 shrink-0 items-center justify-center rounded-md text-muted-foreground hover:bg-muted hover:text-foreground"
      >
        <Info className="h-4 w-4" aria-hidden="true" />
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end" className="max-w-[min(24rem,calc(100vw-1rem))] p-3 text-xs text-muted-foreground">
        <p className="font-medium text-foreground">This screen uses {words}.</p>
        <Lines described={described} />
      </DropdownMenuContent>
    </DropdownMenu>
  )
}
