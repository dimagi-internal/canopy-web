import path from 'node:path'
import { mergeConfig } from 'vite'
import base from '../../vite.config'

/** The real config, plus the fixtures here, which the suite itself never picks up (scripts/hangWatchdog.test.ts). */
export default mergeConfig(base, {
  root: path.resolve(__dirname, '../..'),
  test: { include: ['scripts/hangFixtures/*.fixture.ts'] },
})
