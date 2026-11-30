// @vitest-environment jsdom
import { afterEach, describe, expect, it } from 'vitest'
import { cleanup, render, screen } from '@testing-library/react'

import { ActorChip, actorOf, actorView } from './ActorChip'

afterEach(cleanup)

describe('actorView', () => {
  it('names a person by display name, with the email on hover', () => {
    const v = actorView({ kind: 'person', email: 'jj@dimagi.com', name: 'Jo Jackson' })
    expect(v).toMatchObject({ name: 'Jo Jackson', hover: 'jj@dimagi.com', isAgent: false, initial: 'J' })
  })

  it('falls back to the email name and the agent slug when no name is known', () => {
    expect(actorView({ kind: 'person', email: 'jj@dimagi.com' }).name).toBe('jj')
    const a = actorView({ kind: 'agent', slug: 'hal' })
    expect(a).toMatchObject({ name: 'Hal', hover: '@hal · Agent', isAgent: true })
  })
})

describe('actorOf', () => {
  const names = {
    people: [{ email: 'jj@dimagi.com', display_name: 'Jo Jackson' }],
    agents: [{ slug: 'ace', name: 'ACE', avatar_url: '/a.png' }],
  }
  it('fills names and avatars in from a directory', () => {
    expect(actorOf({ agent: 'ace' }, names)).toEqual({ kind: 'agent', slug: 'ace', name: 'ACE', avatarUrl: '/a.png' })
    expect(actorOf({ email: 'jj@dimagi.com' }, names)).toMatchObject({ kind: 'person', name: 'Jo Jackson' })
    expect(actorOf({}, names)).toBeNull()
  })
})

describe('ActorChip', () => {
  it('shows an agent with its name and an Agent tag, its handle on hover', () => {
    render(<ActorChip actor={{ kind: 'agent', slug: 'hal', name: 'Hal' }} testId="c" />)
    const chip = screen.getByTestId('c')
    expect(chip.textContent).toBe('HHalAgent')
    expect(chip.getAttribute('title')).toBe('@hal · Agent')
    expect(chip.getAttribute('data-kind')).toBe('agent')
  })

  it('shows a person without the tag, the email on hover', () => {
    render(<ActorChip actor={{ kind: 'person', email: 'jj@dimagi.com', name: 'Jo Jackson' }} testId="c" />)
    const chip = screen.getByTestId('c')
    expect(chip.textContent).toBe('JJo Jackson')
    expect(chip.getAttribute('title')).toBe('jj@dimagi.com')
  })

  it('compact keeps the avatar and moves the name into the tooltip', () => {
    render(<ActorChip actor={{ kind: 'person', email: 'jj@dimagi.com', name: 'Jo' }} compact testId="c" />)
    expect(screen.getByTestId('c').getAttribute('title')).toBe('Jo · jj@dimagi.com')
  })
})
