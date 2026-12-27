// What Hiring's pages share. Public and link pages get this too, so nothing private belongs here.

// --- small readers
function arr(x) { return Array.isArray(x) ? x : [] }
function blank(v) { return v == null || v === '' }
function lines(text) { return String(text || '').split('\n').map((l) => l.trim()).filter(Boolean) }
function tagList(tags) { return String(tags || '').split(',').map((t) => t.trim()).filter(Boolean) }
function people(text) { return String(text || '').split(/[,;\s]+/).map((e) => e.trim().toLowerCase()).filter(Boolean) }
function daysSince(iso) {
  if (!iso) return null
  const t = new Date(iso).getTime()
  return Number.isNaN(t) ? null : Math.max(0, Math.floor((Date.now() - t) / 86400000))
}
function actionOf(app, name) { return ((app.dataModel && app.dataModel._actions) || {})[name] }
function inputsOf(app, action, fallback) { return (actionOf(app, action) || {}).input || fallback }
// Whether this person may run an action here: the workspace can switch one off or give it to another role.
function can(app, name, role) {
  const a = actionOf(app, name)
  if (a && a.enabled === false) return false
  return app.roles.includes(a ? a.role : role)
}

// --- reading everything: canopy answers at most 2,000 records at a time
const PAGE_ROWS = 2000
const MOST_ROWS = 20000 // past this a page says so instead of reading on
// Every record of a read, page after page, starting from `first` when a page of it is already here.
// `state` on the answer, for <ReadNote>: 'cut' when there are more than MOST_ROWS, else undefined.
async function readAll(app, collection, read, first) {
  let page = first || await app.query(collection, { ...read, limit: PAGE_ROWS })
  const rows = [...page]
  while (page.more && rows.length < MOST_ROWS) {
    page = await app.query(collection, { ...read, limit: PAGE_ROWS, after: page.next })
    rows.push(...page)
  }
  if (page.more) rows.state = 'cut'
  return rows
}
// Records by id, however many: a `where` list takes 200.
async function byIds(app, collection, ids) {
  const parts = []
  for (let i = 0; i < ids.length; i += 200) parts.push(ids.slice(i, i + 200))
  return (await Promise.all(parts.map((part) => app.query(collection, { where: { id: part }, limit: 200 })))).flat()
}
// A page source, then the rest of it. `read` repeats the source's own `where` and `order`. Its `state` may also
// be 'reading' or 'failed'.
function useEvery(app, first, collection, read) {
  const [rest, setRest] = useState(null)
  useEffect(() => {
    if (!first || !first.more) return undefined
    let live = true
    readAll(app, collection, read, first)
      .then((rows) => { if (live) setRest({ first, rows, state: rows.state }) },
        () => { if (live) setRest({ first, rows: arr(first), state: 'failed' }) })
    return () => { live = false }
  }, [first])
  return useMemo(() => {
    let rows = [...arr(first)]
    if (!first || !first.more) return rows
    if (rest && rest.first === first) {
      rows = [...rest.rows]
      rows.state = rest.state
    } else {
      // After a refresh the later pages are read again; until then they show as they were.
      const have = new Set(rows.map((r) => r.id))
      if (rest) rows.push(...rest.rows.filter((r) => !have.has(r.id)))
      rows.state = 'reading'
    }
    return rows
  }, [first, rest])
}
// Says when the lists a page counts from are not all here. Draws nothing when they are.
function ReadNote({ lists }) {
  const has = (state) => lists.some((l) => l && l.state === state)
  const text = has('failed') ? 'Some records could not be read, so this page is missing some. Reload to try again.'
    : has('reading') ? 'Still reading: there is more to come, and the numbers will go up.'
      : has('cut') ? `There are more than ${MOST_ROWS.toLocaleString('en-US')} records here. This page shows and counts the first ${MOST_ROWS.toLocaleString('en-US')}.`
        : ''
  return text ? <p className="text-sm text-warning" role="status">{text}</p> : null
}

// --- pay
// "120,000" or "45.50": whole when it is whole, cents when it has them, written one way everywhere
// because job posts and approval requests carry it out of the app.
function amount(v) {
  const whole = money.round(v, 0)
  const text = money.compare(v, whole) === 0 ? whole : money.round(v, 2)
  return text.replace(/\B(?=(\d{3})+(?!\d))/g, ',')
}
// A job's pay range, "USD 90,000–120,000 per year"; '' when it has none.
function payRange(job, app, per = 'per') {
  if (!job || (blank(job.pay_min) && blank(job.pay_max))) return ''
  const from = blank(job.pay_min) ? job.pay_max : job.pay_min
  const to = blank(job.pay_max) ? from : job.pay_max
  const range = money.compare(from, to) === 0 ? amount(from) : `${amount(from)}–${amount(to)}`
  const period = job.pay_period || 'YEAR'
  return `${job.pay_currency || 'USD'} ${range} ${per} ${app.optionLabel('job', 'pay_period', period) || period.toLowerCase()}`
}
// An offer's pay, "USD 120,000 per year"; '' when it has none.
function salaryText(offer, per = 'per') {
  return blank(offer.salary) ? '' : `${offer.currency || 'USD'} ${amount(offer.salary)} ${per} ${offer.pay_period || 'year'}`
}

// --- choices and looks
// When a rejection email goes: held-back letters are cancelled if the candidate is un-rejected first.
const DELAYS = [{ value: '0', label: 'Send now' }, { value: '24', label: 'Send tomorrow (in 24 hours)' }, { value: '72', label: 'Send in 3 days' }]
const FOCUS = 'focus:outline-none focus-visible:ring-2 focus-visible:ring-primary focus-visible:ring-offset-2'
// The frame of a candidate's private link pages.
function Shell({ app, children }) {
  const company = (app.settings && app.settings.company_name) || ''
  return (
    <main className="min-h-screen bg-background px-4 py-8 text-foreground sm:py-12">
      <div className="mx-auto max-w-xl">
        {company && <div className="mb-6 text-sm font-semibold tracking-wide text-muted-foreground">{company}</div>}
        {children}
      </div>
    </main>
  )
}
