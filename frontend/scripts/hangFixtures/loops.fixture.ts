import { writeFileSync } from 'node:fs'
import { it } from 'vitest'

it('ends', () => {})

it('never gives timers a turn', () => {
  if (process.env.HANG_PID_FILE) writeFileSync(process.env.HANG_PID_FILE, String(process.pid))
  for (;;) { /* what a render or promise loop does to the worker */ }
})
