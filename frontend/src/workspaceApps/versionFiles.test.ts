// @vitest-environment jsdom
import { describe, expect, it } from 'vitest'
import { batches, readVersionFiles } from './versionFiles'

function file(path: string, body: string): File {
  const f = new File([body], path.split('/').pop()!)
  Object.defineProperty(f, 'webkitRelativePath', { value: path.includes('/') ? path : '' })
  // jsdom's File has no text()/arrayBuffer() in every version.
  Object.defineProperty(f, 'text', { value: async () => body })
  Object.defineProperty(f, 'arrayBuffer', { value: async () => new TextEncoder().encode(body).buffer })
  return f
}

describe('a version read from what a person picks', () => {
  it('takes one manifest file of any name', async () => {
    const v = await readVersionFiles([file('sales-2.json', '{"key":"sales","pages":[]}')])
    expect(v).toEqual({ manifest: { key: 'sales', pages: [] }, files: [] })
  })

  it("reads a folder: pages' code, fixtures and scenarios join the manifest; the rest are bundle files", async () => {
    const manifest = { key: 'a', pages: [{ slug: 'home' }, { slug: 'kept', code: 'mine' }, { slug: 'b', kind: 'bundle', entry: 'b/i.html' }] }
    const v = await readVersionFiles([
      file('app/manifest.json', JSON.stringify(manifest)), file('app/pages/home.jsx', 'function View(){}'),
      file('app/pages/kept.jsx', 'other'), file('app/fixtures.json', '{"note":[]}'), file('app/scenarios.json', '[]'),
      file('app/b/i.html', 'hi'), file('app/b/manifest.json', '{}'), file('app/.git/config', 'secret'),
    ])
    expect(v.manifest).toMatchObject({ fixtures: { note: [] }, scenarios: [] })
    expect((v.manifest.pages as { code?: string }[]).map((p) => p.code)).toEqual(['function View(){}', 'mine', undefined])
    expect(v.files).toEqual([{ path: 'b/i.html', base64: btoa('hi') }, { path: 'b/manifest.json', base64: btoa('{}') }])
  })

  it("takes shared code, and only the bundle folder's files when there is one", async () => {
    const v = await readVersionFiles([
      file('app/manifest.json', JSON.stringify({ key: 'a', pages: [{ slug: 'home' }, { slug: 'b', kind: 'bundle', entry: 'i.html' }] })),
      file('app/pages/home.tsx', 'function View(){}'), file('app/shared.jsx', 'const a = 1'),
      file('app/bundle/i.html', 'hi'), file('app/src/i.ts', 'source'), file('app/README.md', 'notes'),
    ])
    expect(v.manifest).toMatchObject({ shared: 'const a = 1', pages: [{ code: 'function View(){}' }, {}] })
    expect(v.files).toEqual([{ path: 'i.html', base64: btoa('hi') }])
  })

  it('says what is wrong', async () => {
    await expect(readVersionFiles([file('a/x.txt', ''), file('a/y.txt', '')])).rejects.toThrow("Choose the app's manifest.json")
    await expect(readVersionFiles([file('m.json', '{')])).rejects.toThrow('m.json is not valid JSON')
    await expect(readVersionFiles([file('m.json', '[]')])).rejects.toThrow("is not an app's manifest")
  })

  it('splits files so no request is too large', () => {
    const f = (n: number) => ({ base64: 'x'.repeat(n) })
    expect(batches([f(4), f(4), f(20), f(1)], 10).map((b) => b.length)).toEqual([2, 1, 1])
  })
})
