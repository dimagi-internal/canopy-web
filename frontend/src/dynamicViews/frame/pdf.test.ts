// @vitest-environment node
import { describe, expect, it } from 'vitest'
import { layout, MAX_PDF_BYTES, pdfText } from './pdf'

/** A one-page-per-entry PDF: each entry is [x, y from the bottom, text]. */
function makePdf(pages: [number, number, string][][]): Uint8Array {
  const kids = pages.map((_, i) => `${4 + i * 2} 0 R`).join(' ')
  const objects = ['<< /Type /Catalog /Pages 2 0 R >>', `<< /Type /Pages /Kids [${kids}] /Count ${pages.length} >>`,
    '<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>']
  pages.forEach((texts, i) => {
    const body = texts.map(([x, y, t]) => `BT /F1 10 Tf ${x} ${y} Td (${t.replace(/[()\\]/g, '\\$&')}) Tj ET`).join('\n')
    objects.push(`<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents ${5 + i * 2} 0 R /Resources << /Font << /F1 3 0 R >> >> >>`,
      `<< /Length ${body.length} >>\nstream\n${body}\nendstream`)
  })
  let out = '%PDF-1.4\n'
  const at = objects.map((o, i) => { const pos = out.length; out += `${i + 1} 0 obj\n${o}\nendobj\n`; return pos })
  const xref = out.length
  out += `xref\n0 ${objects.length + 1}\n0000000000 65535 f \n${at.map((n) => `${String(n).padStart(10, '0')} 00000 n \n`).join('')}`
  out += `trailer\n<< /Size ${objects.length + 1} /Root 1 0 R >>\nstartxref\n${xref}\n%%EOF`
  return new TextEncoder().encode(out)
}

describe('pdfText', () => {
  it('gives each line its columns, in reading order, page by page', async () => {
    const got = await pdfText(makePdf([
      [[500, 680, '-4.50'], [40, 700, 'Date'], [100, 700, 'Description'], [500, 700, 'Amount'], [40, 680, '01/02'], [100, 680, 'COFFEE (MAIN ST)']],
      [[40, 700, 'Page two']],
    ]))
    expect(got.scanned).toBe(false)
    expect(got.pages.map((p) => p.lines.map((l) => l.text))).toEqual([
      ['Date  Description  Amount', '01/02  COFFEE (MAIN ST)  -4.50'], ['Page two']])
    const [first] = got.pages
    expect([first.number, first.width, first.height]).toEqual([1, 612, 792])
    expect(first.lines[1].y).toBe(112)
    expect(first.lines[1].cells.map((c) => c.x)).toEqual([40, 100, 500])
  })

  it('leaves the bytes it was given alone, and takes an ArrayBuffer', async () => {
    const bytes = makePdf([[[40, 700, 'Hello']]])
    await pdfText(bytes)
    expect((await pdfText(bytes.buffer)).pages[0].lines[0].text).toBe('Hello')
  })

  it('says a page with no text is a scan', async () => {
    expect((await pdfText(makePdf([[]]))).scanned).toBe(true)
  })

  it('refuses what it cannot read, with a code', async () => {
    await expect(pdfText(new TextEncoder().encode('Date,Amount'))).rejects.toMatchObject({ code: 'unreadable' })
    await expect(pdfText('text')).rejects.toMatchObject({ code: 'bad_request' })
    await expect(pdfText(new Uint8Array(MAX_PDF_BYTES + 1))).rejects.toMatchObject({ code: 'too_large' })
  })
})

describe('layout', () => {
  const p = (text: string, x: number, right: number, y = 10) => ({ text, x, right, y, size: 10 })
  it('joins the pieces of a word, spaces words, and splits columns', () => {
    expect(layout([p('1,2', 100, 115), p('34.50', 115.2, 140), p('GRO', 10, 30), p('CERY', 30, 50), p('STORE', 53, 80)])[0].cells.map((c) => c.text))
      .toEqual(['GROCERY STORE', '1,234.50'])
  })
  it('keeps a slightly raised piece on its line and the next line apart', () => {
    expect(layout([p('a', 10, 15), p('b', 40, 45, 12), p('c', 10, 15, 22)]).map((l) => l.text)).toEqual(['a  b', 'c'])
  })
})
