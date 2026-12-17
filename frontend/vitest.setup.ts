import { configure } from '@testing-library/dom'
import { webcrypto } from 'node:crypto'

// Testing Library's 1 s findBy/waitFor default is too tight on a loaded CI runner.
configure({ asyncUtilTimeout: 5000 })

// Under the vmForks pool a DOM test's global IS the jsdom window, whose `crypto`
// has getRandomValues but no `subtle`. The vault and sealing code needs WebCrypto,
// so give it Node's (the same implementation the browser-less tests already use).
if (!globalThis.crypto?.subtle) {
  Object.defineProperty(globalThis, 'crypto', { value: webcrypto, configurable: true })
}

// The slow-runner model (src/testing/slowMocks.ts): `VITEST_SLOW_MOCKS_MS=300 npx vitest run …`
// makes every mocked promise settle late, so a test that races a busy component fails here
// instead of in the merge queue.
const slowMocksMs = Number(process.env.VITEST_SLOW_MOCKS_MS ?? 0)
if (slowMocksMs > 0) {
  const { installSlowMocks } = await import('./src/testing/slowMocks')
  installSlowMocks(slowMocksMs)
}
