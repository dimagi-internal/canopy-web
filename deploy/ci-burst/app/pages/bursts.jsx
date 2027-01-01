// Ask for a burst, watch it, wind it down. Asking makes a request a workspace owner approves with a passkey;
// then canopy runs the job (canopy-web: deploy/ci-burst/burst.py), which does the work and reports the numbers back.
const RATE = '0.28' // dollars per machine-hour in us-east-1: an m7a.xlarge (0.23), its fast disk (0.04) and address (0.005)
const LIVE = ['asked', 'requested', 'running', 'winding_down']
const LABEL = { asked: 'Waiting for approval', requested: 'Starting', running: 'On', winding_down: 'Winding down', done: 'Finished', failed: "Didn't work", cancelled: 'Cancelled' }
const TONE = { asked: 'warning', requested: 'warning', running: 'success', winding_down: 'warning', done: 'default', failed: 'destructive', cancelled: 'default' }
const dollars = (n) => money.format(n, { currency: 'USD', places: money.compare(n, 10) < 0 ? 2 : 0 })
const clock = (t) => (t ? new Date(t).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' }) : '')
const day = (t) => (t ? new Date(t).toLocaleString([], { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' }) : '')
const names = (t) => (t || '').split(/[\s,]+/).filter(Boolean)
const tokenLink = (n) => 'https://github.com/settings/personal-access-tokens/new?' + new URLSearchParams({
  name: n, target_name: 'dimagi-internal', expires_in: '90', administration: 'write', actions_variables: 'write', actions: 'read' })
const spent = (b) => money.divide(money.times(b.machine_minutes, RATE), 60, 4)

function Start({ act, busy, repos }) {
  const [hours, setHours] = useState('3')
  const [machines, setMachines] = useState('16')
  const [off, setOff] = useState([])
  const picked = repos.filter((r) => !off.includes(r))
  const most = money.times(money.times(hours, machines), RATE)
  return (
    <Card title="Start a burst">
      <Stack gap={3}>
        <p>Runs the slowest test jobs of these repos on our own machines, so GitHub's slots are free for everything else. Machines start as jobs come and end when there are none, so it usually costs well under the most shown.</p>
        <Grid cols={2}>
          <Select label="For" value={hours} onChange={setHours} options={[
            { value: '0.5', label: '30 minutes' }, { value: '1', label: '1 hour' }, { value: '2', label: '2 hours' },
            { value: '3', label: '3 hours' }, { value: '4', label: '4 hours' }, { value: '6', label: '6 hours' }, { value: '8', label: '8 hours' }]} />
          <Select label="At most, machines at once" value={machines} onChange={setMachines} options={[
            { value: '4', label: '4 (a trial)' }, { value: '8', label: '8' }, { value: '12', label: '12' }, { value: '16', label: '16 (the most)' }]} />
        </Grid>
        <div role="group" aria-label="Repos" className="flex flex-wrap gap-4">
          {repos.map((r) => (
            <label key={r} className="flex items-center gap-2">
              <input type="checkbox" checked={!off.includes(r)} onChange={() => setOff(off.includes(r) ? off.filter((x) => x !== r) : [...off, r])} />{r}
            </label>))}
        </div>
        <div>
          <Button tone="primary" disabled={busy || !picked.length}
            onClick={() => act('start', { input: { hours: Number(hours), machines: Number(machines), repos: picked.join(', ') } })}>
            Ask to start, up to {dollars(most)}
          </Button>
        </div>
        <p className="text-sm text-muted-foreground">Nothing starts until a workspace owner approves it with a passkey. It winds itself down when the time is up, and you can stop it sooner.</p>
      </Stack>
    </Card>
  )
}

function Asked({ b, act, busy, may, canopy }) {
  return (
    <Card title={<span>Burst <Badge tone={TONE.asked}>{LABEL.asked}</Badge></span>}
      actions={may && <Button disabled={busy} onClick={() => act('cancel', { record: b.id })}>Cancel</Button>}>
      <Stack gap={3}>
        <p>{b.requested_by} asked for up to {b.machines} machines for {b.hours === 0.5 ? '30 minutes' : b.hours === 1 ? '1 hour' : `${b.hours} hours`}, for {b.repos}. A workspace owner needs to approve it with a passkey. No machines are on yet.</p>
        {b.approval_url && <div><Button tone="primary" onClick={() => canopy.open(b.approval_url)}>Open the approval</Button></div>}
      </Stack>
    </Card>
  )
}

function Tokens({ repos, vault, canopy }) {
  return (
    <Card title="GitHub tokens">
      <Stack gap={3}>
        <p>An admin of each repo saves a token here once. It stays locked, and opens only while an approved burst is on.</p>
        <Table rows={repos.map((r) => ({ id: r, repo: r, name: `GITHUB_TOKEN_${r.toUpperCase().replace(/[^A-Z0-9]/g, '_')}` }))} columns={[
          { key: 'repo', label: 'Repo' },
          { key: 'name', label: 'Save it as' },
          { key: 'make', label: 'Make one', render: (r) => <Button onClick={() => canopy.open(tokenLink(`ci-burst ${r.repo}`))}>Open GitHub</Button> },
        ]} />
        <p>On GitHub's page, choose "Only select repositories" and pick just that repo. The token can change that repo's settings, so save it nowhere else.</p>
        <p>The repo also needs one setting, or a burst refuses to start: Settings, Actions, General, "Require approval for all external contributors".</p>
        {vault ? <div><Button tone="primary" onClick={() => canopy.open(vault)}>Open the locked vault</Button></div> : <p role="alert">The locked vault is not set up yet.</p>}
      </Stack>
    </Card>
  )
}

function Now({ b, act, busy, may }) {
  const quietFor = (Date.now() - new Date(b.seen_at || b.requested_at).getTime()) / 60000
  const up = b.online || 0 // GitHub sees it ready for a job. b.machines_up also counts those still starting
  // After an error `machines_up` may be from an earlier look: then b.message says what went wrong, and nothing is promised
  const starting = b.message ? 0 : Math.max(0, (b.machines_up || 0) - up)
  const short = b.status === 'running' && b.waiting > 0 && up < b.machines
  const line = {
    requested: b.message ? 'Jobs move over once every repo has a machine ready.' : 'Machines are starting. Jobs move over once every repo has one ready, usually within 2 minutes.',
    running: `Heavy test jobs are going to our machines until ${clock(b.ends_at)}.`,
    winding_down: "New jobs are back on GitHub's machines. Ours shut down as their last jobs finish.",
  }[b.status]
  return (
    <Card title={<span>Burst <Badge tone={TONE[b.status]}>{LABEL[b.status]}</Badge></span>}
      actions={may && b.status !== 'winding_down' && (
        <Button tone="destructive" disabled={busy} confirm="Wind down now? Running jobs finish first." onClick={() => act('wind_down', { record: b.id })}>Wind down</Button>)}>
      <Stack gap={3}>
        <p>{line}{b.repos ? ` Repos: ${b.repos}.` : ''}</p>
        {short && <p role="status">Fewer machines are up than asked for ({up} of {b.machines}), and {b.waiting} {b.waiting === 1 ? 'job is' : 'jobs are'} waiting. {b.message ? '' : starting ? `${starting} more ${starting === 1 ? 'is' : 'are'} starting.` : 'No more are starting yet.'}</p>}
        {b.message && <p>{b.message}</p>}
        {quietFor > 5 && <p role="alert">No update for {Math.round(quietFor)} minutes. canopy starts the burst's job again by itself. If this stays, machines still shut themselves off at their time limit, but jobs could be left waiting; ask Hal to check.</p>}
        <Grid cols={4}>
          <Stat label="Machines up" value={`${up} of ${b.machines}`} hint={starting ? `${starting} starting` : 'they follow the jobs'} />
          <Stat label="Running a job" value={b.busy || 0} />
          <Stat label="Jobs waiting for one" value={b.waiting || 0} />
          <Stat label="Spent so far" value={dollars(spent(b))} hint="estimate" />
        </Grid>
        <p className="text-sm text-muted-foreground">Started by {b.requested_by} at {clock(b.requested_at)}{b.seen_at ? `. Updated ${clock(b.seen_at)}.` : '.'}</p>
      </Stack>
    </Card>
  )
}

function View({ data, app, canopy }) {
  const [state, setState] = useState({ busy: false, error: null })
  const bursts = data.bursts || []
  const live = bursts.filter((b) => LIVE.includes(b.status)).pop()
  const past = bursts.filter((b) => !LIVE.includes(b.status))
  const may = (app.roles || []).includes('operator')
  const repos = names(app.settings.repos)
  useEffect(() => {
    const t = setInterval(() => app.refresh(), live ? 15000 : 60000)
    return () => clearInterval(t)
  }, [Boolean(live)])
  async function act(name, args) {
    setState({ busy: true, error: null })
    try {
      await app.act(name, args)
      app.refresh()
      setState({ busy: false, error: null })
    } catch (err) {
      setState({ busy: false, error: err.message })
    }
  }
  return (
    <Stack gap={4}>
      {state.error && <p role="alert">{state.error}</p>}
      {live && live.status === 'asked' ? <Asked b={live} act={act} busy={state.busy} may={may} canopy={canopy} />
        : live ? <Now b={live} act={act} busy={state.busy} may={may} />
          : may ? <Start act={act} busy={state.busy} repos={repos} />
            : <Card title="No burst is on"><p>All jobs are on GitHub's machines. A workspace admin can ask for a burst.</p></Card>}
      <Card title="Earlier bursts">
        <Table rows={past} empty="None yet." columns={[
          { key: 'requested_at', label: 'Started', render: (b) => day(b.requested_at) },
          { key: 'requested_by', label: 'By' },
          { key: 'machines', label: 'At most' },
          { key: 'cost', label: 'Cost', render: (b) => dollars(spent(b)) },
          { key: 'status', label: 'Result', render: (b) => <Badge tone={TONE[b.status]}>{LABEL[b.status]}</Badge> },
          { key: 'message', label: 'Note' },
        ]} />
      </Card>
      {may && <Tokens repos={repos} vault={app.settings.vault_url} canopy={canopy} />}
    </Stack>
  )
}
