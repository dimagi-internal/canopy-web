/**
 * Mocks of the API modules (`src/api/*`) are typed against the module they replace, so a test
 * cannot go on passing against an answer the API no longer gives
 * (docs/architecture/testing.md § Mocks and fixtures). Two rules, over every test file:
 *
 * - the module is named by `import(...)`, not a string: `vi.mock(import('@/api/agents'), ...)`;
 * - a function in the factory is `vi.fn<typeof AgentsApi.getAgent>()`, not a bare `vi.fn()`.
 *
 * `api/client.v2` is the HTTP client under those modules, generic over every route: a test of
 * an API module answers for the server there, and types nothing.
 */
import { readdirSync, readFileSync } from 'node:fs'
import path from 'node:path'
import ts from 'typescript'
import { describe, expect, it } from 'vitest'

const SRC = path.resolve(__dirname)
const API = path.join(SRC, 'api')

function testFiles(dir: string): string[] {
  return readdirSync(dir, { withFileTypes: true, recursive: true })
    .filter((e) => e.isFile() && /\.test\.tsx?$/.test(e.name))
    .map((e) => path.join(e.parentPath, e.name))
}

/** The API module `spec` names from `file`, or null for any other module. */
function apiModule(spec: string, file: string): string | null {
  if (!/^[@.]/.test(spec)) return null
  const at = spec.startsWith('@/') ? path.join(SRC, spec.slice(2)) : path.resolve(path.dirname(file), spec)
  const name = path.relative(API, at)
  return name.startsWith('..') || path.isAbsolute(name) || name === 'client.v2' ? null : name
}

function problems(file: string, source: string): string[] {
  const sf = ts.createSourceFile(file, source, ts.ScriptTarget.Latest, true,
    file.endsWith('x') ? ts.ScriptKind.TSX : ts.ScriptKind.TS)
  const found: string[] = []
  const say = (n: ts.Node, what: string) =>
    found.push(`${path.relative(SRC, file)}:${sf.getLineAndCharacterOfPosition(n.getStart()).line + 1} ${what}`)

  const isVi = (n: ts.Node, ...names: string[]): n is ts.CallExpression =>
    ts.isCallExpression(n) && ts.isPropertyAccessExpression(n.expression)
    && n.expression.expression.getText() === 'vi' && names.includes(n.expression.name.text)
  const bare = (e: ts.Node): ts.Node => (ts.isParenthesizedExpression(e) || ts.isAsExpression(e) ? bare(e.expression) : e)
  const returned = (fn: ts.Node | undefined): ts.Node | undefined => {
    if (!fn || !(ts.isArrowFunction(fn) || ts.isFunctionExpression(fn))) return undefined
    if (!ts.isBlock(fn.body)) return bare(fn.body)
    const last = fn.body.statements.find(ts.isReturnStatement)?.expression
    return last && bare(last)
  }

  // What each name in the file stands for, through `vi.hoisted` and destructuring.
  const names = new Map<string, ts.Node>()
  const each = (n: ts.Node, visit: (n: ts.Node) => void) => { visit(n); n.forEachChild((c) => each(c, visit)) }
  const member = (o: ts.Node | undefined, key: string) => o && ts.isObjectLiteralExpression(o)
    ? o.properties.filter(ts.isPropertyAssignment).find((p) => p.name.getText() === key)?.initializer : undefined
  each(sf, (n) => {
    if (!ts.isVariableDeclaration(n) || !n.initializer) return
    const init = bare(n.initializer)
    const value = isVi(init, 'hoisted') ? returned(init.arguments[0]) : init
    if (!value) return
    if (ts.isIdentifier(n.name)) names.set(n.name.text, value)
    else if (ts.isObjectBindingPattern(n.name)) {
      for (const e of n.name.elements) {
        const at = member(value, (e.propertyName ?? e.name).getText())
        if (at) names.set(e.name.getText(), at)
      }
    }
  })

  const untyped = (value: ts.Node | undefined, seen = 0): boolean => {
    if (!value || seen > 5) return false
    const e = bare(value)
    if (isVi(e, 'fn')) return !e.typeArguments
    if (ts.isIdentifier(e)) return untyped(names.get(e.text), seen + 1)
    if (ts.isArrowFunction(e) && ts.isCallExpression(bare(e.body))) return untyped((bare(e.body) as ts.CallExpression).expression, seen + 1)
    if (ts.isPropertyAccessExpression(e)) {
      // `api.getAgent`, or `vi.fn().mockResolvedValue`
      return ts.isIdentifier(e.expression)
        ? untyped(member(names.get(e.expression.text), e.name.text), seen + 1) : untyped(e.expression, seen + 1)
    }
    return ts.isCallExpression(e) && untyped(e.expression, seen + 1)
  }
  const checkAnswer = (answer: ts.Node | undefined) => {
    const o = answer && ts.isIdentifier(answer) ? names.get(answer.text) : answer
    if (!o || !ts.isObjectLiteralExpression(o)) return
    for (const p of o.properties) {
      if (ts.isSpreadAssignment(p)) { if (ts.isIdentifier(p.expression)) checkAnswer(p.expression); continue }
      const value = ts.isPropertyAssignment(p) ? p.initializer : ts.isShorthandPropertyAssignment(p) ? p.name : undefined
      if (untyped(value)) say(p, `${p.name?.getText()} is a bare vi.fn(): give it the function's type, vi.fn<typeof XApi.${p.name?.getText()}>()`)
    }
  }

  each(sf, (n) => {
    if (!isVi(n, 'mock', 'doMock')) return
    const [target, factory] = n.arguments
    if (ts.isStringLiteralLike(target)) {
      if (apiModule(target.text, file) !== null) say(n, `vi.mock(${target.getText()}) is untyped: vi.mock(import(${target.getText()}), ...)`)
    } else if (ts.isCallExpression(target) && target.expression.kind === ts.SyntaxKind.ImportKeyword) {
      const spec = target.arguments[0]
      if (ts.isStringLiteralLike(spec) && apiModule(spec.text, file) !== null) checkAnswer(returned(factory))
    }
  })
  return found
}

describe('mocks of the API modules', () => {
  it('are typed against the module they replace', () => {
    const found = testFiles(SRC).flatMap((file) => {
      const source = readFileSync(file, 'utf8')
      return file !== __filename && /\bvi\s*\.\s*(mock|doMock)\b/.test(source) && /api\//.test(source) ? problems(file, source) : []
    })
    expect(found).toEqual([])
  })

  it.each([
    ["vi.mock('@/api/agents', () => ({}))", 1],
    ["vi.mock('../api/agents')", 1],
    ["vi.doMock('@/api/agents', () => ({}))", 1],
    ["vi.mock(import('@/api/agents'), () => ({ getAgent: vi.fn() }))", 1],
    ["vi.mock(import('@/api/agents'), () => ({ getAgent: vi.fn().mockResolvedValue(1) }))", 1],
    ["const getAgent = vi.fn()\nvi.mock(import('@/api/agents'), () => ({ getAgent }))", 1],
    ["const get = vi.fn()\nvi.mock(import('@/api/agents'), () => ({ getAgent: (...a) => get(...a) }))", 1],
    ["const api = vi.hoisted(() => ({ getAgent: vi.fn() }))\nvi.mock(import('@/api/agents'), () => api)", 1],
    ["const api = vi.hoisted(() => ({ getAgent: vi.fn() }))\nvi.mock(import('@/api/agents'), async (o) => ({ ...(await o()), ...api }))", 1],
    ["const api = vi.hoisted(() => ({ getAgent: vi.fn() }))\nvi.mock(import('@/api/agents'), () => ({ getAgent: api.getAgent }))", 1],
    ["const { getAgent } = vi.hoisted(() => ({ getAgent: vi.fn() }))\nvi.mock(import('@/api/agents'), () => ({ getAgent }))", 1],
    ["vi.mock(import('@/api/agents'), () => ({ getAgent: vi.fn<typeof AgentsApi.getAgent>() }))", 0],
    ["vi.mock('@/api/client.v2', () => ({ apiV2: { GET: vi.fn() } }))", 0],
    ["vi.mock('@/vault/operations', () => ({ unlock: vi.fn() }))", 0],
  ])('%s: %i found', (source, count) => {
    expect(problems(path.join(SRC, 'pages', 'x.test.tsx'), source)).toHaveLength(count)
  })
})
