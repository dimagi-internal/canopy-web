import { describe, expect, it } from 'vitest'
import { readdirSync, readFileSync, statSync } from 'node:fs'
import { join, relative } from 'node:path'

/**
 * Every list and menu names a session with `sessionTitle` / `<SessionTitle>`
 * (privateConversation.tsx), so one session never reads differently on /ide, the
 * Feed and the Sessions list. A screen that calls the lower-level name helpers
 * itself is how they drifted apart; only these files may.
 */
const ALLOWED = new Set([
  'components/chat/sessionDisplayTitle.ts',
  'components/chat/privateConversation.tsx',
  // The chat header falls back to "Session with <agent>", not "Untitled session".
  'pages/ChatPage.tsx',
])

const SRC = join(__dirname, '..', '..')

function* sources(dir: string): Generator<string> {
  for (const name of readdirSync(dir)) {
    const path = join(dir, name)
    if (statSync(path).isDirectory()) {
      if (name !== 'node_modules') yield* sources(path)
    } else if (/\.tsx?$/.test(name) && !/\.test\.tsx?$/.test(name)) {
      yield path
    }
  }
}

describe('session names come from one function', () => {
  it('no screen calls readableSessionTitle / sessionDisplayTitle itself', () => {
    const offenders = [...sources(SRC)]
      .map((p) => relative(SRC, p))
      .filter((rel) => !ALLOWED.has(rel))
      .filter((rel) => /\b(readableSessionTitle|sessionDisplayTitle)\(/.test(readFileSync(join(SRC, rel), 'utf8')))
    expect(offenders, 'use sessionTitle / <SessionTitle> from components/chat/privateConversation').toEqual([])
  })
})
