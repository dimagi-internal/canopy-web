/**
 * No `waitFor` callback acts on the page. `waitFor` asks again on every change to the page, before any timer gets a
 * turn, so a callback that changes it and is not satisfied at once hangs the worker, past every timeout.
 * `actUntil` (./interact.ts) is the one to use; a package that cannot import it passes `waitFor` a
 * `container` nothing changes, as `actUntil` does.
 */
import { readdirSync, readFileSync } from 'node:fs'
import path from 'node:path'
import ts from 'typescript'
import { describe, expect, it } from 'vitest'

const FRONTEND = path.resolve(__dirname, '../..')
const ACTS = /\b(fireEvent|userEvent)\b|\bclickClosed\(|\.(click|focus|blur|setAttribute|removeAttribute|dispatchEvent)\(/
/** Its key press reaches a mock and changes nothing on the page, so it cannot loop. */
const HARMLESS = ['packages/canopy-ui/src/ui/kit.test.tsx']

function problems(file: string, source: string): string[] {
  const sf = ts.createSourceFile(file, source, ts.ScriptTarget.Latest, true,
    file.endsWith('x') ? ts.ScriptKind.TSX : ts.ScriptKind.TS)
  const found: string[] = []
  const visit = (n: ts.Node) => {
    if (ts.isCallExpression(n) && ts.isIdentifier(n.expression) && n.expression.text === 'waitFor'
      && n.arguments[0] && ACTS.test(n.arguments[0].getText())
      && !/\bcontainer\b/.test(n.arguments[1]?.getText() ?? '')) {
      found.push(`${file}:${sf.getLineAndCharacterOfPosition(n.getStart()).line + 1}`)
    }
    ts.forEachChild(n, visit)
  }
  visit(sf)
  return found
}

function sources(dir: string): string[] {
  return readdirSync(path.join(FRONTEND, dir), { withFileTypes: true }).flatMap((e) => {
    const at = path.join(dir, e.name)
    if (e.isDirectory()) return e.name === 'node_modules' || e.name === 'dist' ? [] : sources(at)
    return /\.tsx?$/.test(e.name) && !/^waitForActs\.test\.ts$/.test(e.name) ? [at] : []
  })
}

describe('waitFor callbacks', () => {
  it('only look', () => {
    const found = [...sources('src'), ...sources('packages')]
      .filter((f) => !HARMLESS.includes(f))
      .flatMap((f) => {
        const source = readFileSync(path.join(FRONTEND, f), 'utf8')
        return source.includes('waitFor(') ? problems(f, source) : []
      })
    expect(found, 'Use actUntil (src/testing/interact.ts): a waitFor that acts on the page can hang the run').toEqual([])
  })

  it('catches the ways of acting, and leaves looking alone', () => {
    const at = (code: string) => problems('x.test.tsx', code).length
    expect(at('waitFor(() => { fireEvent.click(b); expect(x).toBe(1) })')).toBe(1)
    expect(at('waitFor(() => { clickClosed(b) }, { timeout: 9 })')).toBe(1)
    expect(at('waitFor(function () { el.focus() })')).toBe(1)
    expect(at('waitFor(() => { fireEvent.click(b) }, { container: still })')).toBe(0)
    expect(at('waitFor(() => expect(click).toHaveBeenCalled())')).toBe(0)
  })
})
