import { describe, expect, it } from 'vitest'
import { breather } from './breathe'

/** Whether anything else on the page got a turn while `steps` awaits ran. */
async function othersRan(every: number, stepMs: number, steps: number): Promise<boolean> {
  let ran = false
  const { port1, port2 } = new MessageChannel()
  port1.onmessage = () => { ran = true }
  port2.postMessage(null)
  const breathe = breather(every)
  for (let i = 0; i < steps; i++) {
    const until = performance.now() + stepMs
    while (performance.now() < until) { /* work */ }
    await breathe()
  }
  port1.close()
  return ran
}

describe('breather', () => {
  it('lets the page have a turn during a long loop', async () => {
    expect(await othersRan(5, 2, 20)).toBe(true)
  })

  it('does not give one up before the time is reached', async () => {
    expect(await othersRan(10_000, 0, 20)).toBe(false)
  })
})
