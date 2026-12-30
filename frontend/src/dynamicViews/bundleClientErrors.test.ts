// @vitest-environment jsdom
/// <reference types="node" />
/**
 * canopy's bundle client (apps/workspace_apps/bundle_client.js) reports a bundle page's own
 * script errors to the host, which draws them as a red banner. It must NOT report errors from
 * code that merely runs in the frame: a browser extension's main-world script, which in the
 * sandboxed frame throws "Failed to read the 'localStorage' property…".
 */
import { beforeAll, beforeEach, describe, expect, it, vi, type MockInstance } from 'vitest'
import { readFileSync } from 'node:fs'
import path from 'node:path'

const SRC = readFileSync(path.resolve(__dirname, '../../../apps/workspace_apps/bundle_client.js'), 'utf8')
const STORAGE = "Failed to read the 'localStorage' property from 'Window': The document is sandboxed and lacks the 'allow-same-origin' flag."

let post: MockInstance<typeof window.postMessage>
const errors = () => post.mock.calls.map((c: unknown[]) => c[0] as { type: string }).filter((m: { type: string }) => m.type === 'error')

function fireError(filename: string, message = STORAGE, error?: Error) {
  window.dispatchEvent(new ErrorEvent('error', { filename, message, lineno: 3, colno: 7, error }))
}
function fireRejection(reason: unknown) {
  window.dispatchEvent(Object.assign(new Event('unhandledrejection'), { reason }))
}
function errorWithStack(message: string, stack: string) {
  const e = new Error(message)
  e.stack = `Error: ${message}\n${stack}`
  return e
}

beforeAll(() => {
  ;(window as unknown as { CANOPY_DV: unknown }).CANOPY_DV = { origins: ['https://canopy.example'] }
  post = vi.spyOn(window, 'postMessage').mockImplementation(() => undefined)
  new Function(SRC)()
})
beforeEach(() => {
  post.mockClear()
  vi.spyOn(console, 'warn').mockImplementation(() => undefined)
})

describe('canopy.connection.prompt', () => {
  type Prompt = (error: unknown, into: Element | string | null, options?: { title?: string }) => boolean
  const prompt: Prompt = (...a) => (window as unknown as { canopy: { connection: { prompt: Prompt } } }).canopy.connection.prompt(...a)
  const into = () => document.body.appendChild(document.createElement('div'))

  it('draws the reason and a button that goes where the refusal says', () => {
    const box = into()
    expect(prompt(Object.assign(new Error('Google is <b>not</b> connected.'), { connect_url: 'https://canopy.example/connect' }), box)).toBe(true)
    expect(box.textContent).toContain('Google is <b>not</b> connected.')
    box.querySelector('button')!.click()
    expect(post.mock.calls.map((c: unknown[]) => c[0])).toContainEqual(expect.objectContaining({ type: 'navigate', path: 'https://canopy.example/connect' }))
    expect(prompt(null, box)).toBe(false)
    expect(box.childNodes).toHaveLength(0)
  })

  it('only says why when connecting would not help, and needs somewhere to draw', () => {
    const box = into()
    expect(prompt(new Error('Not declared.'), box)).toBe(false)
    expect(box.querySelector('button')).toBeNull()
    expect(box.querySelector('[role=alert]')?.textContent).toBe('Not declared.')
    expect(() => prompt(new Error('x'), '#nowhere')).toThrow(/must be an element/)
  })
})

describe('bundle client error reporting', () => {
  it("does not report an extension script's error (the sandboxed-localStorage banner)", () => {
    fireError('chrome-extension://abcdefghijklmnop/content.js')
    expect(errors()).toEqual([])
    expect(console.warn).toHaveBeenCalled()
  })

  it('does not report injected code Chrome attributes to the page document itself', () => {
    // An extension's executeScript code has no URL; Chrome names the document as the source.
    fireError(`${location.origin}/program.html`)
    fireRejection(errorWithStack(STORAGE, `    at x (${location.origin}/program.html:1:9)`))
    expect(errors()).toEqual([])
  })

  it('does not report a cross-origin "Script error." with no source file', () => {
    fireError('', 'Script error.')
    expect(errors()).toEqual([])
  })

  it('counts its own errors by type and line, with nothing of the message', () => {
    const faults = () => post.mock.calls.map((c: unknown[]) => c[0] as { type: string }).filter((m) => m.type === 'fault')
    fireError(`${location.origin}/app.js`, 'SECRET', new TypeError('SECRET'))
    fireRejection(errorWithStack('SECRET', `    at x (${location.origin}/app-bundles/client.js:9:9)\n    at y (${location.origin}/app.js:42:7)`))
    fireRejection('SECRET')
    fireError('chrome-extension://abcdefghijklmnop/content.js')
    expect(faults()).toMatchObject([{ error: 'TypeError', line: 3 }, { error: 'Error', line: 42 }, { error: 'Error', line: 0 }])
    expect(JSON.stringify(faults())).not.toContain('SECRET')
  })

  it("reports the page's own script error, with where it happened", () => {
    fireError(`${location.origin}/app.js`, 'boom', new Error('boom'))
    const [m] = errors() as unknown as { message: string; source: string; stack?: string }[]
    expect(m.message).toBe('boom')
    expect(m.source).toBe(`${location.origin}/app.js:3:7`)
    expect(m.stack).toContain('boom')
  })

  it('does not report a rejection whose stack is all extension code', () => {
    fireRejection(errorWithStack(STORAGE, '    at read (chrome-extension://abc/inject.js:10:5)'))
    expect(errors()).toEqual([])
  })

  it("reports a rejection raised in the page's own code", () => {
    fireRejection(errorWithStack('nope', `    at load (${location.origin}/app.js:120:9)`))
    expect(errors()).toHaveLength(1)
  })

  it('reports a rejection it cannot place (no stack)', () => {
    fireRejection('plain string')
    expect(errors()).toHaveLength(1)
  })
})
