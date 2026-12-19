// @vitest-environment jsdom
//
// The runner page tells the box's owner when its canopy is too old for the vault's RSA keys;
// a box with no canopy CLI gets a quiet line, never "update"; a current box nothing.
import { afterEach, describe, expect, it } from 'vitest'
import { cleanup, render, screen } from '@testing-library/react'

import { RunnerVaultKeysNotice } from './RunnerVaultKeys'

afterEach(cleanup)

const base = { min_cli: '0.2.989', canopy_version: '0.2.950', guard_on: true }

describe('RunnerVaultKeysNotice', () => {
  it('renders nothing for a current box', () => {
    const { container } = render(<RunnerVaultKeysNotice crypto={null} />)
    expect(container.innerHTML).toBe('')
  })

  it('tells the owner to run canopy update when the box is behind', () => {
    render(<RunnerVaultKeysNotice crypto={{ ...base, state: 'behind', blocks: true,
      note: 'runs canopy 0.2.950, needs 0.2.989: run `canopy update` on it' }} />)
    const n = screen.getByTestId('runner-vault-keys')
    expect(n.textContent).toContain('too old to use the new vault keys')
    expect(n.textContent).toContain('run canopy update on it')
    expect(n.textContent).toContain('wait and are not granted')
  })

  it('says only a quiet line for a box with no canopy CLI', () => {
    render(<RunnerVaultKeysNotice crypto={{ ...base, state: 'no_cli', blocks: false, canopy_version: '',
      note: 'no canopy CLI: it passes on no vault keys' }} />)
    expect(screen.queryByTestId('runner-vault-keys')).toBeNull()
    expect(screen.getByTestId('runner-vault-keys-no-cli').textContent).toContain('no canopy CLI')
  })
})
