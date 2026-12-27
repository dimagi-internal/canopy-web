/**
 * A whole new version of an app, read from what a person picks on their computer: one `manifest.json`, or the
 * app's folder. In a folder, `pages/<slug>.jsx` (or `.tsx`) is that page's code, and `shared.jsx`, `fixtures.json`
 * and `scenarios.json` are those parts of the manifest, unless the manifest already carries them. The app's bundle
 * files are what its `bundle/` folder holds, by their path in it; without one, every other file beside the manifest.
 * The same layout `canopy app` reads (canopy's `app_folder.py`).
 */
export interface AppVersionFiles {
  manifest: Record<string, unknown>
  files: { path: string; base64: string }[]
}

const pathOf = (f: File) => f.webkitRelativePath || f.name

async function json(f: File): Promise<unknown> {
  try {
    return JSON.parse(await f.text())
  } catch {
    throw new Error(`${pathOf(f)} is not valid JSON`)
  }
}

async function base64(f: File): Promise<string> {
  const bytes = new Uint8Array(await f.arrayBuffer())
  let out = ''
  for (let i = 0; i < bytes.length; i += 0x8000) out += String.fromCharCode(...bytes.subarray(i, i + 0x8000))
  return btoa(out)
}

export async function readVersionFiles(picked: readonly File[]): Promise<AppVersionFiles> {
  const jsons = picked.filter((f) => f.name.endsWith('.json'))
  const main = picked.length === 1 ? jsons[0]
    : jsons.filter((f) => f.name === 'manifest.json').sort((a, b) => pathOf(a).split('/').length - pathOf(b).split('/').length)[0]
  if (!main) throw new Error("Choose the app's manifest.json, or the folder that holds it.")
  const manifest = await json(main)
  if (!manifest || typeof manifest !== 'object' || Array.isArray(manifest)) throw new Error(`${main.name} is not an app's manifest`)
  const m = manifest as Record<string, unknown> & { pages?: Record<string, unknown>[] }
  const root = pathOf(main).slice(0, -main.name.length)
  const files: AppVersionFiles['files'] = []
  const pages = Array.isArray(m.pages) ? m.pages : []
  const bundled = pages.some((p) => p.kind === 'bundle')
  const own = picked.some((f) => pathOf(f).startsWith(`${root}bundle/`)) ? 'bundle/' : ''
  for (const f of picked) {
    if (f === main || !pathOf(f).startsWith(root)) continue
    const path = pathOf(f).slice(root.length)
    if (path.split('/').some((part) => part.startsWith('.'))) continue
    const page = pages.find((p) => path === `pages/${String(p.slug)}.jsx` || path === `pages/${String(p.slug)}.tsx`)
    if (page) {
      page.code ??= await f.text()
    } else if (path === 'shared.jsx') {
      m.shared ??= await f.text()
    } else if (path === 'fixtures.json' || path === 'scenarios.json') {
      m[path.slice(0, -5)] ??= await json(f)
    } else if (bundled && path.startsWith(own)) {
      files.push({ path: path.slice(own.length), base64: await base64(f) })
    }
  }
  return { manifest: m, files }
}

/** Split files so no batch holds more than `max` characters (a file over it goes alone). */
export function batches<T extends { base64: string }>(files: readonly T[], max: number): T[][] {
  const out: T[][] = []
  let size = 0
  for (const f of files) {
    const last = out[out.length - 1]
    if (last && size + f.base64.length <= max) {
      last.push(f)
      size += f.base64.length
    } else {
      out.push([f])
      size = f.base64.length
    }
  }
  return out
}
