// @vitest-environment jsdom
import { afterEach, describe, expect, it } from 'vitest'
import { cleanup, screen } from '@testing-library/react'
import { ThemeProvider } from '@/theme/ThemeProvider'
import { PublicHeader } from './PublicHeader'
import { makeMe } from '@/testing/factories'
import { renderApp } from '@/testing/render'

/**
 * The public surfaces were chrome-less because AppLayout's header fires authed
 * calls that bounce an anonymous visitor to Google. This header must carry the
 * brand without carrying that hazard.
 */
function renderAs(status: 'authenticated' | 'anonymous') {
  return renderApp(
    <ThemeProvider>
      <PublicHeader trail="Proving a programme works" />
    </ThemeProvider>,
    { me: status === 'authenticated' ? makeMe({ name: 'Jonathan Jackson', can_create_workspace: false }) : null },
  )
}

describe('PublicHeader', () => {
  afterEach(cleanup)

  it('shows the Canopy mark to an anonymous reviewer', () => {
    renderAs('anonymous')
    expect(screen.getByText('Canopy')).toBeTruthy()
    expect(screen.getByText('Proving a programme works')).toBeTruthy()
  })

  it('offers a signed-out reviewer no link into the app', () => {
    // Every route behind it is a login wall, so the link would be a trapdoor.
    const { container } = renderAs('anonymous')
    expect(container.querySelectorAll('a')).toHaveLength(0)
  })

  it('links home for someone who has one', () => {
    renderAs('authenticated')
    expect(screen.getByText('Canopy').closest('a')?.getAttribute('href')).toBe('/')
  })

  it('lets either of them change the theme', () => {
    renderAs('anonymous')
    expect(screen.getByRole('button', { name: /Switch to/ })).toBeTruthy()
  })
})
