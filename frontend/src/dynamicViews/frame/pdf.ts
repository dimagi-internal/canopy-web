/**
 * `canopy.pdf.text(data)`: the text of a PDF, with where it sits on the page, read inside the frame.
 *
 * The file goes nowhere: the frame has no network (`connect-src 'none'`) and pdf.js runs here, in the
 * opaque sandbox, never in the canopy page, so a hostile PDF reaches what the view's own code could.
 * `worker-src 'none'` rules out its worker, so pdf.js runs on the frame's main thread: importing the
 * worker module sets `globalThis.pdfjsWorker`, which it uses instead. Both are loaded on the first call
 * only. Text only: a scan is pictures and comes back as pages with no lines (`scanned`).
 */
import type { TextItem } from 'pdfjs-dist/types/src/display/api'

export const MAX_PDF_BYTES = 10 * 1024 * 1024
export const MAX_PDF_PAGES = 300

/** Text on one line with no wide gap in it: a column's value. Points, from the page's left. */
export interface PdfCell { x: number; right: number; text: string }
/** `y` is points from the page's top; `text` its cells joined by two spaces. */
export interface PdfLine { y: number; text: string; cells: PdfCell[] }
export interface PdfPage { number: number; width: number; height: number; lines: PdfLine[] }
export interface PdfText { pages: PdfPage[]; scanned: boolean }

type Piece = { text: string; x: number; right: number; y: number; size: number }

export class PdfError extends Error {
  code: string
  constructor(code: string, message: string) {
    super(message)
    this.code = code
  }
}

/** Pieces of text into lines (top to bottom) of cells (left to right). Pieces whose baselines are within
 * a third of the text's height share a line; a gap wider than the text's height starts a new cell. */
export function layout(pieces: Piece[]): PdfLine[] {
  const lines: { y: number; size: number; pieces: Piece[] }[] = []
  for (const p of pieces.filter((q) => q.text.trim()).sort((a, b) => a.y - b.y || a.x - b.x)) {
    const line = lines[lines.length - 1]
    if (line && Math.abs(line.y - p.y) <= Math.min(line.size, p.size) / 3) line.pieces.push(p)
    else lines.push({ y: p.y, size: p.size, pieces: [p] })
  }
  return lines.map(({ y, pieces: on }) => {
    const cells: PdfCell[] = []
    for (const p of on.sort((a, b) => a.x - b.x)) {
      const last = cells[cells.length - 1]
      const gap = last ? p.x - last.right : Infinity
      if (!last || gap > p.size) cells.push({ x: p.x, right: p.right, text: p.text })
      else {
        last.text += (gap > p.size * 0.15 && !/\s$/.test(last.text) && !/^\s/.test(p.text) ? ' ' : '') + p.text
        last.right = Math.max(last.right, p.right)
      }
    }
    const tidy = cells.map((c) => ({ x: round(c.x), right: round(c.right), text: c.text.replace(/\s+/g, ' ').trim() }))
    return { y: round(y), text: tidy.map((c) => c.text).join('  '), cells: tidy }
  })
}

const round = (n: number) => Math.round(n * 10) / 10

function bytesOf(data: unknown): Uint8Array {
  // A copy: pdf.js may take the buffer it is given.
  if (data instanceof Uint8Array) return data.slice()
  if (Object.prototype.toString.call(data) === '[object ArrayBuffer]') return new Uint8Array(data as ArrayBuffer).slice()
  throw new PdfError('bad_request', 'canopy.pdf.text takes an ArrayBuffer or a Uint8Array.')
}

async function load() {
  await import('pdfjs-dist/legacy/build/pdf.worker.min.mjs' as string)
  return import('pdfjs-dist/legacy/build/pdf.min.mjs' as string) as Promise<typeof import('pdfjs-dist')>
}

export async function pdfText(data: unknown, { password }: { password?: string } = {}): Promise<PdfText> {
  const bytes = bytesOf(data)
  if (bytes.length > MAX_PDF_BYTES) throw new PdfError('too_large', `That PDF is over ${MAX_PDF_BYTES / 1024 / 1024} MB.`)
  const pdfjs = await load()
  const task = pdfjs.getDocument({ data: bytes, password, verbosity: 0, disableFontFace: true, stopAtErrors: false })
  try {
    const doc = await task.promise
    if (doc.numPages > MAX_PDF_PAGES) throw new PdfError('too_many_pages', `That PDF has over ${MAX_PDF_PAGES} pages.`)
    const pages: PdfPage[] = []
    for (let number = 1; number <= doc.numPages; number++) {
      const page = await doc.getPage(number)
      const view = page.getViewport({ scale: 1 })
      const { items } = await page.getTextContent()
      const pieces = (items as TextItem[]).filter((i) => typeof i.str === 'string').map((i) => {
        const [x, y] = view.convertToViewportPoint(i.transform[4], i.transform[5]) as [number, number]
        return { text: i.str, x, right: x + i.width, y, size: i.height || Math.hypot(i.transform[2], i.transform[3]) || 10 }
      })
      pages.push({ number, width: round(view.width), height: round(view.height), lines: layout(pieces) })
      page.cleanup()
    }
    return { pages, scanned: pages.every((p) => p.lines.length === 0) }
  } catch (e) {
    if (e instanceof PdfError) throw e
    const err = e as { name?: string; code?: number }
    if (err?.name === 'PasswordException') {
      if (err.code === 2) throw new PdfError('wrong_password', 'That password does not open this PDF.')
      throw new PdfError('needs_password', 'This PDF needs a password to open.')
    }
    throw new PdfError('unreadable', 'That file could not be read as a PDF.')
  } finally {
    await task.destroy()
  }
}
