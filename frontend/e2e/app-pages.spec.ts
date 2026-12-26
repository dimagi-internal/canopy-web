import { api, expect, makePdf, test } from './fixtures'

// A workspace app's pages drawn in the BUILT sandbox frame (backend.sh builds it, Django serves it with
// its real policy): a JSX page compiles, draws with the kit and writes through canopy, and `canopy.pdf`
// reads a file inside the sandbox on a JSX page and on a bundle page alike.

const PDF = makePdf([[40, 700, 'Date'], [300, 700, 'Amount'], [40, 680, '01/02'], [300, 680, '-4.50']])
const READ = 'Date  Amount|01/02  -4.50'

const NOTES = `
const lines = (got) => got.pages[0].lines.map((l) => l.text).join('|')
function View({ app, data, canopy }) {
  const [body, setBody] = useState('')
  const [pdf, setPdf] = useState('')
  const [bad, setBad] = useState('')
  const [net, setNet] = useState('')
  useEffect(() => {
    canopy.pdf.text(new TextEncoder().encode(${JSON.stringify(PDF)})).then((g) => setPdf(lines(g)), (e) => setPdf(e.message))
    canopy.pdf.text(new TextEncoder().encode('not a pdf')).catch((e) => setBad(e.code))
    fetch('/api/me/').then(() => setNet('reached'), () => setNet('blocked'))
  }, [])
  return (
    <Card title="Notes">
      <Form onSubmit={() => app.act('add_note', { input: { body } }).then(app.refresh)}>
        <Input label="Note" value={body} onChange={setBody} />
        <Button type="submit">Add</Button>
      </Form>
      <Table rows={data.notes} columns={[{ key: 'body', label: 'Body' }]} />
      <p id="pdf">{pdf}</p><p id="bad">{bad}</p><p id="net">{net}</p>
    </Card>
  )
}`

const READER_JS = `
const out = (id, text) => { document.getElementById(id).textContent = text }
const bytes = (s) => new TextEncoder().encode(s)
canopy.pdf.text(bytes(${JSON.stringify(PDF)})).then((g) => out('pdf', g.pages[0].lines.map((l) => l.text).join('|')), (e) => out('pdf', e.message))
canopy.pdf.text(bytes('not a pdf')).catch((e) => out('bad', e.code))
`

test('a JSX page and a bundle page draw in the built frame and read a PDF there', async ({ page }) => {
  const key = `pgs-${Date.now().toString(36)}`
  await api(page, 'POST', '/api/workspace-apps/dimagi/', {
    manifest: {
      key, name: 'Pages e2e',
      collections: { note: { fields: { body: { type: 'text' } } } },
      actions: { add_note: { role: 'member', op: 'create', collection: 'note', input: ['body'] } },
      pages: [
        { slug: 'notes', title: 'Notes', code: NOTES, sources: [{ alias: 'notes', collection: 'note' }] },
        { slug: 'reader', title: 'Reader', kind: 'bundle', entry: 'index.html' },
      ],
    },
    files: [
      { path: 'index.html', text: '<html><body><p id="pdf"></p><p id="bad"></p><script src="reader.js"></script></body></html>' },
      { path: 'reader.js', text: READER_JS },
    ],
  })
  try {
    await page.goto(`/w/dimagi/apps/${key}/notes`)
    const notes = page.frameLocator('iframe[title="Dynamic view"]')
    await notes.getByLabel('Note').fill('kept')
    await notes.getByRole('button', { name: 'Add' }).click()
    await expect(notes.getByRole('cell', { name: 'kept' })).toBeVisible()
    await expect(notes.locator('#pdf')).toHaveText(READ)
    await expect(notes.locator('#bad')).toHaveText('unreadable')
    await expect(notes.locator('#net')).toHaveText('blocked')

    await page.goto(`/w/dimagi/apps/${key}/reader`)
    const reader = page.frameLocator('iframe[title="Reader"]')
    await expect(reader.locator('#pdf')).toHaveText(READ)
    await expect(reader.locator('#bad')).toHaveText('unreadable')
  } finally {
    await api(page, 'DELETE', `/api/workspace-apps/dimagi/${key}`)
  }
})

const MANY = `function View({ app, canopy }) {
  const [said, setSaid] = useState('')
  const [broken, setBroken] = useState(false)
  async function make() {
    await app.createMany('add_note', Array.from({ length: 120 }, (_, i) => ({ body: 'n' + i })))
    const first = await app.query('note', { order: 'created_at', limit: 100, count: true })
    const rest = await app.query('note', { order: 'created_at', limit: 100, after: first.next })
    setSaid([first.length, first.more, first.count, rest.length, rest.more].join(' '))
  }
  if (broken) {
    return <p>{broken.none.name}</p>
  }
  return <Card title="Many"><Button onClick={make}>Make</Button><Button onClick={() => setBroken(true)}>Break</Button><p id="said">{said}</p></Card>
}`

test('a page makes many records, reads them a page at a time, and its error is counted by line alone', async ({ page }) => {
  const key = `many-${Date.now().toString(36)}`
  await api(page, 'POST', '/api/workspace-apps/dimagi/', {
    manifest: {
      key, name: 'Many e2e',
      collections: { note: { fields: { body: { type: 'text' } } } },
      actions: { add_note: { role: 'member', op: 'create', collection: 'note', input: ['body'] } },
      pages: [{ slug: 'many', title: 'Many', code: MANY }],
    },
  })
  try {
    await page.goto(`/w/dimagi/apps/${key}/many`)
    const frame = page.frameLocator('iframe[title="Dynamic view"]')
    await frame.getByRole('button', { name: 'Make' }).click()
    await expect(frame.locator('#said')).toHaveText('100 true 120 20 false')
    await frame.getByRole('button', { name: 'Break' }).click()
    await expect(frame.getByText('This view crashed')).toBeVisible()
    await page.goto(`/w/dimagi/apps/${key}/customize`)
    const row = page.getByRole('row').filter({ hasText: 'TypeError' })
    await expect(row).toContainText('Many')
    await expect(row.getByRole('cell').nth(2)).toHaveText('11')
  } finally {
    await api(page, 'DELETE', `/api/workspace-apps/dimagi/${key}`)
  }
})
