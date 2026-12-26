/**
 * The public explainer for Canopy Brain: how it learns, and how we measure
 * whether it is working. Chrome-less and anonymous like /about, mounted
 * outside AppLayout. It shows no workspace's data: what Brain found anywhere
 * is the business of the people it was found for.
 */

type Item = { title: string; body: string }

export const STEPS: Item[] = [
  {
    title: 'You choose what it may learn from',
    body:
      'Nothing is read until a person agrees, and each person agrees for themselves, purpose by purpose. Coaching reads ' +
      'your own sessions for you. Project learning reads sessions tied to a project, for that project. System learning ' +
      'reads sessions to find where Canopy itself gets in the way. Patterns only lets your sessions count towards ' +
      'problems seen across at least five people, and nothing from them is ever quoted. An admin can add a purpose ' +
      'for a member. Only the person can take one away, and taking it away removes what was learned from them.',
  },
  {
    title: 'Learners read in dedicated runs',
    body:
      'A learner is an agent given one purpose, at one level: a person, a project, a team, an agent, a workspace, or ' +
      'the whole system. Each run is given only the sessions it may read, reads them in full, and must cite the ' +
      'exact messages behind everything it records. It never reads what other runs concluded, so one person\u2019s ' +
      'consent cannot leak into someone else\u2019s run.',
  },
  {
    title: 'It records findings, not transcripts',
    body:
      'A run records findings, practices, patterns and risks. A finding is either a problem and where it comes ' +
      'from, or a genuine improvement: something that works and that the sessions show could be clearly better. ' +
      'Each comes with ' +
      'how sure the learner is, what is at stake, and a prediction that can later be checked. When the same thing is ' +
      'seen again, the sighting is added to the finding already there, so a problem seen ten times is one finding ' +
      'seen ten times.',
  },
  {
    title: 'What it learns joins a knowledge graph',
    body:
      'Findings, projects, agents, repositories and fixes become typed facts, each pointing to the evidence it rests ' +
      'on. Every fact records how it was made (stated by its subject, concluded by a model, or recorded by someone ' +
      'else), when it was true, and when Canopy came to believe it. Each reader sees only the facts whose evidence ' +
      'they may already see, so the graph opens no new way to see anything. When the evidence goes, the fact goes.',
  },
  {
    title: 'People decide, then the loop acts',
    body:
      'A person, or an operator agent within its rails, accepts or dismisses a finding. Accepted findings go to ' +
      'the agent that owns the fix, which ships it ' +
      'and records the change that fixed it. It counts as done only when the problem stays away; if it comes back it is ' +
      'opened again for a different fix. Anything ' +
      'touching access, ' +
      'consent, money or messages to people always waits for a person. What an agent may fix without being asked ' +
      'grows only as more of its fixes hold, and shrinks when they do not.',
  },
]

export const MEASURES: Item[] = [
  {
    title: 'Precision, from samples nobody chose',
    body:
      'Each week a random sample of findings is drawn and labelled by a person who does not see how sure Brain was. ' +
      'Findings people choose to decide flatter the system, so precision comes from this blind sample only.',
  },
  {
    title: 'Recall: what it missed',
    body:
      'A random sample of sessions in which Brain found nothing is read by a person, who notes what it should have ' +
      'found. Without this, a system that says little looks accurate.',
  },
  {
    title: 'Calibration',
    body:
      'When Brain says it is 80% sure, it should be right about 80% of the time. We compare stated confidence with ' +
      'how often findings and predictions turn out right, confidence level by confidence level.',
  },
  {
    title: 'Fixes that held',
    body:
      'The share of fixed problems that did not come back within 30 days of the fix. A fix whose problem comes back ' +
      'is flagged as a contradiction for a person to confirm, and the finding goes back to be worked again.',
  },
  {
    title: 'Did the fix work, without anyone labelling it',
    body:
      'A fix can name a test that fails before it and passes after, and the one number it should move, such as an ' +
      'agent\u2019s failed runs or a tool\u2019s error rate. Two weeks after the fix, Canopy compares the two weeks ' +
      'before with the two weeks after and records whether the number improved, got worse or did not change.',
  },
  {
    title: 'The loop closes',
    body:
      'How many findings are raised and decided each week, how long the oldest have waited, how long a fix takes, ' +
      'and how many fixes were started by the loop itself rather than by someone asking.',
  },
  {
    title: 'Who it learns from',
    body:
      'How many people\u2019s sessions actually shape what Brain finds, weighted so that one heavy user counts as ' +
      'one person. A system that learns from a single person is that person\u2019s assistant, not an organisation\u2019s.',
  },
  {
    title: 'The health of what it knows',
    body:
      'The share of facts nobody has yet confirmed or refuted, how facts were made, and the open proposals to merge ' +
      'duplicates or settle contradictions. Each proposal gives its reasons as ids and scores, so it can be checked.',
  },
]

export const LIMITS: string[] = [
  'Brain learns only where people have agreed. Until many people agree, it mostly learns from a few people, and its ' +
    'numbers say so.',
  'Audit numbers need a few weeks of labels before they mean much, and recall can only be measured on sessions the ' +
    'labeller may read.',
  'A finding is only as good as the sessions behind it. That is why every finding cites the messages it came from.',
]

function Cards({ items }: { items: Item[] }) {
  return (
    <div className="mt-4 space-y-2">
      {items.map((i) => (
        <div key={i.title} className="rounded-lg border border-border bg-card p-4">
          <h3 className="text-[13px] font-semibold text-foreground">{i.title}</h3>
          <p className="mt-1 text-[13px] leading-relaxed text-foreground-secondary">{i.body}</p>
        </div>
      ))}
    </div>
  )
}

export function AboutBrainPage() {
  return (
    <div className="min-h-screen bg-background">
      <div className="mx-auto max-w-3xl px-6 py-16">
        <a href="/about" className="text-[12px] text-primary hover:underline">
          Canopy
        </a>
        <h1 className="mt-2 text-2xl font-semibold text-foreground">How Canopy Brain learns</h1>
        <p className="mt-4 text-[15px] leading-relaxed text-foreground-secondary">
          Canopy Brain is how Canopy gets better from its own use. It reads the sessions people have agreed to share,
          finds what keeps going wrong and what works, and turns that into fixes. We measure it as strictly as anything
          else we ship, because a learning system you cannot check is one you should not trust.
        </p>

        <section className="mt-12">
          <h2 className="text-sm font-semibold text-foreground">How it works</h2>
          <Cards items={STEPS} />
        </section>

        <section className="mt-12">
          <h2 className="text-sm font-semibold text-foreground">How we know it is working</h2>
          <p className="mt-2 text-[13px] leading-relaxed text-foreground-secondary">
            Counting findings measures effort, not value. These measures ask whether Brain is right, what it misses,
            and whether its fixes last. Every workspace sees them weekly on its Pulse page, for the people allowed to
            see them.
          </p>
          <Cards items={MEASURES} />
        </section>

        <section className="mt-12">
          <h2 className="text-sm font-semibold text-foreground">What it cannot do yet</h2>
          <ul className="mt-3 list-disc space-y-1.5 pl-5 text-[13px] leading-relaxed text-foreground-secondary">
            {LIMITS.map((l) => (
              <li key={l}>{l}</li>
            ))}
          </ul>
        </section>
      </div>
    </div>
  )
}
