import { subscribe } from 'node:diagnostics_channel'
import type { ChildProcess } from 'node:child_process'
import { writeSync } from 'node:fs'
import type { Plugin } from 'vite'
import type { Reporter, TestCase, TestModule, TestSpecification } from 'vitest/node'

/**
 * Stops a test run one of whose files hangs, and names the file.
 *
 * vitest's own test timeout is a timer inside the worker, so it never fires in a test that loops without
 * giving timers a turn (`while (true)`, or promise callbacks that queue each other): the run waited for the CI
 * job's limit and the log did not say for which file. This counts in the main process instead.
 *
 * The limit sits above the longest pause one test or hook is allowed (120 s, `src/vault/flows.test.tsx`).
 * `VITEST_HANG_LIMIT_S` changes it; 0 turns the watchdog off. It is off in watch mode and under a debugger,
 * where a file standing still is a person looking at it.
 */
export const DEFAULT_LIMIT_S = 150

interface Hang {
  /** The files that stand still, relative to the root. Empty: every file finished, and the run did not end. */
  files: { path: string; lastTest: string }[]
  /** True when no running file is known, so `files` is every file without a result. */
  unstarted: boolean
}

export class HangWatchdog implements Reporter {
  private running = new Map<string, { path: string; quietMs: number; lastTest: string }>()
  private unfinished = new Map<string, string>()
  private quietMs = 0
  private timer: ReturnType<typeof setInterval> | undefined
  private readonly limitMs: number
  private readonly onHang: (hang: Hang) => void

  constructor(limitMs: number, onHang: (hang: Hang) => void) {
    this.limitMs = limitMs
    this.onHang = onHang
  }

  onTestRunStart(specifications: ReadonlyArray<TestSpecification>) {
    this.stop()
    this.running.clear()
    this.quietMs = 0
    this.unfinished = new Map(specifications.map((s) => [s.moduleId, s.testModule?.relativeModuleId ?? s.moduleId]))
    const tickMs = this.limitMs / 30
    let last = Date.now()
    this.timer = setInterval(() => {
      const now = Date.now()
      // A laptop that slept, or a main process too busy to read its workers' messages, is not a quiet file.
      const passed = Math.min(now - last, tickMs * 2)
      last = now
      this.tick(passed)
    }, tickMs)
    this.timer.unref()
  }

  onTestModuleQueued(module: TestModule) { this.heard(module) }
  onTestModuleCollected(module: TestModule) { this.heard(module) }
  onTestModuleStart(module: TestModule) { this.heard(module) }
  onTestCaseReady(test: TestCase) { this.heard(test.module, test.fullName) }
  onTestCaseResult(test: TestCase) { this.heard(test.module, test.fullName) }
  onTestModuleEnd(module: TestModule) {
    this.quietMs = 0
    this.running.delete(module.moduleId)
    this.unfinished.delete(module.moduleId)
  }
  onTestRunEnd() { this.stop() }

  private heard(module: TestModule, lastTest?: string) {
    this.quietMs = 0
    const before = this.running.get(module.moduleId)
    this.running.set(module.moduleId, {
      path: module.relativeModuleId, quietMs: 0, lastTest: lastTest ?? before?.lastTest ?? '',
    })
  }

  private tick(passed: number) {
    this.quietMs += passed
    for (const file of this.running.values()) file.quietMs += passed
    const still = [...this.running.values()].filter((f) => f.quietMs >= this.limitMs)
    if (still.length) {
      this.stop()
      this.onHang({ files: still, unstarted: false })
    } else if (this.quietMs >= this.limitMs) {
      this.stop()
      this.onHang({ files: [...this.unfinished.values()].map((path) => ({ path, lastTest: '' })), unstarted: true })
    }
  }

  private stop() {
    clearInterval(this.timer)
    this.timer = undefined
  }
}

export function hangMessage({ files, unstarted }: Hang, limitS: number, annotate: boolean): string {
  const lines = [!files.length
    ? `Stopped: every test file finished, but the run did not end within ${limitS} s.`
    : unstarted
      ? `Stopped: no news from any test file for ${limitS} s. Files without a result:`
      : `Stopped: no news for ${limitS} s from a test file that is still running:`]
  for (const { path, lastTest } of files) lines.push(`  ${path}${lastTest ? ` (last heard of: ${lastTest})` : ''}`)
  if (files.length && !unstarted) {
    lines.push('A loop that never gives timers a turn hangs like this, in the test or in what it renders; vitest cannot time it out.')
    // A GitHub annotation, so the file is named on the run's page too.
    if (annotate) for (const { path } of files) lines.push(`::error file=frontend/${path},title=Test file hung::No news for ${limitS} s.`)
  }
  return `\n${lines.join('\n')}\n`
}

/** A plugin and not a `reporters` entry: `--reporter` on the command line replaces that list, and setting it drops
 *  the GitHub annotations vitest adds by default. */
export function hangWatchdog(): Plugin {
  return {
    name: 'canopy:hang-watchdog',
    configureVitest({ vitest }) {
      const limitS = Number(process.env.VITEST_HANG_LIMIT_S || DEFAULT_LIMIT_S)
      if (!(limitS > 0) || vitest.config.watch || vitest.config.inspector.enabled) return
      const children = new Set<ChildProcess>()
      subscribe('child_process', (message) => {
        const child = (message as { process: ChildProcess }).process
        children.add(child)
        child.once('exit', () => children.delete(child))
      })
      vitest.config.reporters.push(new HangWatchdog(limitS * 1000, (hang) => {
        const text = hangMessage(hang, limitS, !!process.env.GITHUB_ACTIONS)
        // Past vitest's own stream handling, which holds lines back to redraw a terminal.
        try { writeSync(2, text) } catch { process.stderr.write(text) }
        // A looping worker outlives its parent, and never gets to handle a polite signal.
        for (const child of children) child.kill('SIGKILL')
        process.exit(1)
      }) as never)
    },
  }
}
