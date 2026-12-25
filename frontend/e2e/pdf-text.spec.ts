import { api, expect, test } from './fixtures'

// `canopy.pdf.text` (src/dynamicViews/frame/pdf.ts) in the real frame: pdf.js loads and runs under the
// sandbox's own CSP (no network, no worker, opaque origin), which no unit test can show.

const PAGE = `
function onePage(text) {
  const body = 'BT /F1 10 Tf 40 700 Td (' + text + ') Tj ET BT /F1 10 Tf 500 700 Td (-4.50) Tj ET'
  const objects = ['<< /Type /Catalog /Pages 2 0 R >>', '<< /Type /Pages /Kids [4 0 R] /Count 1 >>',
    '<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>',
    '<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 5 0 R /Resources << /Font << /F1 3 0 R >> >> >>',
    '<< /Length ' + body.length + ' >>\\nstream\\n' + body + '\\nendstream']
  let out = '%PDF-1.4\\n'
  const at = objects.map((o, i) => { const pos = out.length; out += (i + 1) + ' 0 obj\\n' + o + '\\nendobj\\n'; return pos })
  const xref = out.length
  out += 'xref\\n0 6\\n0000000000 65535 f \\n' + at.map((n) => String(n).padStart(10, '0') + ' 00000 n \\n').join('')
  return new TextEncoder().encode(out + 'trailer\\n<< /Size 6 /Root 1 0 R >>\\nstartxref\\n' + xref + '\\n%%EOF')
}
function View({ canopy }) {
  const [said, setSaid] = useState('')
  useEffect(() => {
    canopy.pdf.text(onePage('COFFEE')).then((r) => setSaid(r.pages[0].lines[0].text), (e) => setSaid('refused ' + e.code))
  }, [])
  return <p id="said">{said}</p>
}
`

test('a page reads a PDF inside its own sandbox', async ({ page }) => {
  const key = `pdf-${Date.now().toString(36)}`
  await api(page, 'POST', '/api/workspace-apps/dimagi/', {
    manifest: { key, name: 'PDF e2e', collections: { note: { fields: { body: { type: 'text' } } } }, pages: [{ slug: 'read', title: 'Read', code: PAGE }] },
  })
  try {
    await page.goto(`/w/dimagi/apps/${key}/read`)
    await expect(page.frameLocator('iframe[title="Read"]').locator('#said')).toHaveText('COFFEE  -4.50')
  } finally {
    await api(page, 'DELETE', `/api/workspace-apps/dimagi/${key}`)
  }
})
