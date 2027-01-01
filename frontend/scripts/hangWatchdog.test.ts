import { spawn } from 'node:child_process'
import { mkdtempSync, readFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import path from 'node:path'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { HangWatchdog, hangMessage } from './hangWatchdog'

const FRONTEND = path.resolve(import.meta.dirname, '..')

/** `vitest run` on the fixtures, under the real config. */
async function runFixtures(names: string[], env: Record<string, string> = {}, args: string[] = []) {
  // This test's own worker variables must not reach the run it starts.
  const clean = Object.fromEntries(Object.entries(process.env).filter(([k]) => !/^(VITEST|TEST$|NODE_ENV$)/.test(k)))
  const child = spawn(process.execPath, [
    'node_modules/vitest/vitest.mjs', 'run', '--config', 'scripts/hangFixtures/vitest.config.ts', ...args, ...names,
  ], { cwd: FRONTEND, env: { ...clean, ...env }, stdio: ['ignore', 'pipe', 'pipe'] })
  let output = ''
  child.stdout.on('data', (d) => { output += d })
  child.stderr.on('data', (d) => { output += d })
  const code = await new Promise<number | null>((resolve) => child.on('close', resolve))
  return { code, output }
}

describe('a run with a file that hangs', () => {
  it.each([
    ['the usual reporters', []],
    ['a reporter named on the command line', ['--reporter=dot']],
  ])('fails, names the file and leaves no worker behind: %s', async (_, args) => {
    const dir = mkdtempSync(path.join(tmpdir(), 'hang-'))
    try {
      const pidFile = path.join(dir, 'pid')
      const { code, output } = await runFixtures(['loops.fixture', 'finishes.fixture'],
        { VITEST_HANG_LIMIT_S: '8', HANG_PID_FILE: pidFile, GITHUB_ACTIONS: 'true' }, args)
      expect(code, output).toBe(1)
      expect(output).toContain('no news for 8 s from a test file that is still running:\n  scripts/hangFixtures/loops.fixture.ts')
      expect(output).toContain('::error file=frontend/scripts/hangFixtures/loops.fixture.ts')
      const pid = Number(readFileSync(pidFile, 'utf8'))
      await vi.waitFor(() => expect(() => process.kill(pid, 0)).toThrow('ESRCH'))
    } finally {
      rmSync(dir, { recursive: true, force: true })
    }
  }, 60_000)

  it('leaves a run that ends alone', async () => {
    const { code, output } = await runFixtures(['finishes.fixture'])
    expect(code, output).toBe(0)
    expect(output).not.toContain('Stopped:')
  }, 60_000)
})

describe('HangWatchdog', () => {
  const LIMIT = 150_000
  const file = (name: string) => ({ moduleId: `/f/${name}`, relativeModuleId: name }) as never
  const test = (name: string, fullName: string) => ({ module: file(name), fullName }) as never
  const specs = (...names: string[]) => names.map((n) => ({ moduleId: `/f/${n}`, testModule: file(n) })) as never
  const onHang = vi.fn<ConstructorParameters<typeof HangWatchdog>[1]>()
  let dog: HangWatchdog

  beforeEach(() => {
    vi.useFakeTimers()
    onHang.mockReset()
    dog = new HangWatchdog(LIMIT, onHang)
  })
  afterEach(() => {
    dog.onTestRunEnd()
    vi.useRealTimers()
  })

  it('names the quiet file while others still finish', () => {
    dog.onTestRunStart(specs('a', 'b', 'c'))
    dog.onTestModuleQueued(file('a'))
    dog.onTestCaseResult(test('a', 'first'))
    for (let i = 0; i < 5; i++) {
      vi.advanceTimersByTime(40_000)
      if (onHang.mock.calls.length) break
      dog.onTestModuleQueued(file('b'))
      dog.onTestModuleEnd(file('b'))
    }
    expect(onHang).toHaveBeenCalledTimes(1)
    expect(onHang).toHaveBeenCalledWith({ files: [expect.objectContaining({ path: 'a', lastTest: 'first' })], unstarted: false })
  })

  it('leaves a long file alone while its tests keep ending', () => {
    dog.onTestRunStart(specs('a'))
    dog.onTestModuleQueued(file('a'))
    for (let i = 0; i < 10; i++) {
      vi.advanceTimersByTime(120_000)
      dog.onTestCaseResult(test('a', `t${i}`))
    }
    expect(onHang).not.toHaveBeenCalled()
  })

  it('lists every file without a result when no worker ever starts one', () => {
    dog.onTestRunStart(specs('a', 'b'))
    dog.onTestModuleQueued(file('a'))
    dog.onTestModuleEnd(file('a'))
    vi.advanceTimersByTime(LIMIT + 10_000)
    expect(onHang).toHaveBeenCalledWith({ files: [{ path: 'b', lastTest: '' }], unstarted: true })
  })

  it('does not count the time a laptop slept', () => {
    dog.onTestRunStart(specs('a'))
    dog.onTestModuleQueued(file('a'))
    vi.setSystemTime(Date.now() + 3_600_000)
    vi.advanceTimersByTime(20_000)
    expect(onHang).not.toHaveBeenCalled()
  })

  it('is quiet after the run ended', () => {
    dog.onTestRunStart(specs('a'))
    dog.onTestRunEnd()
    vi.advanceTimersByTime(LIMIT * 2)
    expect(onHang).not.toHaveBeenCalled()
  })

  it('says so when every file finished and the run did not end', () => {
    expect(hangMessage({ files: [], unstarted: true }, 150, true)).toContain('every test file finished')
  })
})
