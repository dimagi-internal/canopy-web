/**
 * The page's one copy of the person's choices (`choices.ts`): the defaults until canopy-web answers, a change
 * shown at once and put back if refused, and every listener hearing what changed.
 */
import { describe, expect, it } from 'vitest'
import { ChoicesStore, DEFAULTS, type Choices, type ChoicesPatch } from './choices'

function server(start: Choices = DEFAULTS, refuse = false) {
  let kept: Choices = start
  const saves: ChoicesPatch[] = []
  return {
    saves,
    backend: {
      load: async () => kept,
      save: async (patch: ChoicesPatch) => {
        saves.push(patch)
        if (refuse) throw new Error('Could not save your choice.')
        kept = { ...kept, ...(patch.signin_path ? { signin_path: patch.signin_path } : {}) }
        return kept
      },
    },
  }
}

describe('ChoicesStore', () => {
  it('stands on the defaults until the first read, then on what canopy-web says', async () => {
    const s = new ChoicesStore(server({ signin_path: 'extension', gmail_mode: { 'dimagi/sales': 'local' } }).backend)
    expect(s.snapshot()).toEqual(DEFAULTS)
    expect(s.modeFor('dimagi/sales')).toBe('server')
    await s.ready()
    expect(s.snapshot().signin_path).toBe('extension')
    expect(s.modeFor('dimagi/sales')).toBe('local')
    expect(s.modeFor('dimagi/hiring')).toBe('server')
  })

  it('keeps the defaults when canopy-web cannot be reached', async () => {
    const s = new ChoicesStore({ load: () => Promise.reject(new Error('down')), save: () => Promise.reject(new Error('down')) })
    expect(await s.ready()).toEqual(DEFAULTS)
  })

  it('shows a change at once, sends only what changed, and tells listeners', async () => {
    const srv = server()
    const s = new ChoicesStore(srv.backend)
    const heard: string[] = []
    s.subscribe((c) => heard.push(c.signin_path))
    const saving = s.setSigninPath('extension')
    expect(s.snapshot().signin_path).toBe('extension')
    await saving
    expect(srv.saves).toEqual([{ signin_path: 'extension' }])
    expect(heard).toEqual(['extension'])
  })

  it('puts a refused change back', async () => {
    const s = new ChoicesStore(server(DEFAULTS, true).backend)
    const heard: string[] = []
    s.subscribe((c) => heard.push(c.signin_path))
    await expect(s.setSigninPath('extension')).rejects.toThrow('Could not save')
    expect(s.snapshot().signin_path).toBe('canopy_web')
    expect(heard).toEqual(['extension', 'canopy_web'])
  })

  it('sends server as null: an app back to the default is no entry', async () => {
    const srv = server()
    const s = new ChoicesStore(srv.backend)
    await s.setGmailMode('dimagi/sales', 'server')
    expect(srv.saves).toEqual([{ gmail_mode: { 'dimagi/sales': null } }])
  })

  it('ready() answers the choice as it stands now, not as first read', async () => {
    const s = new ChoicesStore(server({ signin_path: 'extension', gmail_mode: {} }).backend)
    expect((await s.ready()).signin_path).toBe('extension')
    await s.setSigninPath('canopy_web')
    expect((await s.ready()).signin_path).toBe('canopy_web')
  })
})
