# Canopy Brain: findings

What happens to an output after a run writes it: who sets its status, how a repeat folds in, how dismissals are
remembered, when it fades, and how far it reaches. Part of [brain.md](brain.md).

## A finding's lifecycle, and repeats (`apps/brain/findings.py`)

An output's `state` is the cascade's (active, withdrawn, stale) and nobody sets it. Its `status` is the people's:
`open` when made, then `accepted`, `dismissed` or `done` (`POST /api/w/<ws>/brain/outputs/{id}/status`, by the management
rule, each change an event in its workspace naming who made it). Only someone who sees it AND acts for its audience sets it
(`findings.may_set`; an admin agent only a `system` or `project` one, `findings.actor_may_set`): a `system` finding's workspace owners and admins (or an ancestor's) or a canopy admin, a `project`
output's members who may read the project, an `individual` or `memory` output's own person.

**A project's update drafts: only the newest stands** (`findings.current`). Each run may write one, so an open draft with a
newer one of the same learner, workspace and project is left out of every list and count (the outputs list, the scorecard,
the levels, the graph, a run's `open_findings`), worked out when read. It keeps its status, words and sources, and is
read by its id. Letting the newest go or posting it brings none back; a removal that takes an undecided one does, since
nobody turned down the one before it. A new list or count of outputs reads through `findings.current`.

**What fixed it** (`apps/brain/evidence.py`, `BrainOutput.fix_refs`). A status change to `done` may carry `refs`: pull
request or commit URLs, other https links, or canopy task keys (a task only one the actor's login is a member of the
workspace of), stored as `{kind, url}`. **An agent marking a finding done must give at least one** (422 otherwise,
unless the finding carries one already), **and how the fix stops the problem (`how`) with what it repeated on what is
live to see it stopped (`checked`)**, kept as `BrainOutput.fix_proof`; `apps/brain/proof.py` says what each `how` means and
what is refused: a rule that only asks agents to do better leaves the finding `accepted`, and pull requests that changed
only documents are neither `prevents` nor `catches`. A person may omit all of it. References are added to a finding already done by the
same people (`POST /api/w/<ws>/brain/outputs/{id}/refs`, `findings.add_refs`): only added, never taken away, each once.
The Learning page shows them on the finding as links. The fix brief (`fixes.brief`) asks the fixer for them.
A **regression test** is a reference too, given as `test:<owner>/<repo>:<path>[::<test id>]` (`evidence.TEST_FORM`) and
stored as kind `test` with a `url` to the file on the repository's default branch (the test id after `#`): the test that
failed before the fix and passes after it. The done and evidenced facts count them (`tests`, `evidence.proven`); the
knowledge graph's `fixed_by` takes no test, as a test proves the change rather than being it.

**Did the numbers move** (`apps/brain/outcomes.py`). A finding may name one outcome signal from a closed list in
`body.outcome_signal` (`outcomes.SIGNALS`): `agent_failed_runs:<agent slug>` (that agent's failed or lost runs over its
finished ones, from `turn.finished`) or `mcp_tool_errors:<tool>` (MCP calls to that tool that came back an error over
all of them, from `mcp.call`; `<prefix>*` takes every tool starting with the prefix) or
`area_metric:<product>/<area>:<metric>` (one weekly number of a product's area, read in the direction better for it,
`products.md` § Brain). It is checked at emit and at a
restatement (`outcomes.check_signal`: an unknown name, or an agent that does not exist, refuses it), and a fixer may
name it when marking the finding done or after (`outcome_signal` on the status and refs routes). A done finding that
names none, whose `fix_belongs.agent` is an agent that exists, is read as that agent's failed runs (`derived`). The
check (`outcomes.check`) compares the rate in the 14 whole UTC days before the day it was marked done with the 14
starting the day after it: `waiting` until the after window ends, `too_few` under 20 runs or calls in either window,
else `improved` or `worse` by a pooled two-proportion z-test at |z| >= 1.96, otherwise `no_change`. Counted in the
finding's workspace and the ones below it, it is `outcome` on each done finding the outputs routes return
(`outcomes.checks`, two grouped reads per workspace), shown on the Learning page beside the finding's status.

**Asking an agent** (`apps/brain/fixes.py`, `GET|POST /api/w/<ws>/brain/outputs/{id}/fix`). The person who may set its
status asks the learner's operator, or any agent of the finding's organisation that would answer them whole
(`fixes.askable`), to `fix` it (it becomes `accepted`), only to `check` whether it is already fixed (it stays as it
is), or to `talk` it over: the agent answers, and starts nothing until the person asks for it there. Asked to fix it, an agent of the finding's workspace opens that finding and marks it done, and gains nothing else (below). Asked to check or to talk, one that may not set the status reports back.
A finding whose next step is a person's to choose carries a question. Asking `fix` with `answers` set to that question
is the person's yes, and the brief says it covers what the question asks and nothing wider; without it the brief calls
the question still open. A question that changed since the person read it is refused (409). Their own `note` is added
after. The question stays with what the run wrote, inside the fence; only the yes and the note stand as the person's.
**The conversation closes itself once the fix is done** (`apps/brain/fix_done.py`; the rule is
[session-ownership.md](session-ownership.md) → "set to close when finished"): the finding is `done`, names what fixed
it, and no pull request named there is still open on GitHub, or closed with none merged. GitHub is asked without a
credential, so a private repository's is taken on the agent's word. A `check` never closes itself: its answer is there to
be read. What the fixer wants people to know but needs no answer to is `worth_knowing` on the status route, one line
kept on the finding's body and shown on its page. The reason that stood before `done` (a person's yes, say) stays beside its proof
(`reason_before`), whether or not `done` gives one of its own.

**An agent sent to fix one finding closes it** (`apps/brain/fixer.py`), though it manages no learning: it reads that one
finding (`get_output`) and sets it `done` from open or accepted, with the references and proof any agent gives. No other
status, no other finding, no list. Sent is a fact canopy recorded: a dispatch whose sender may set the status named it
(`fixes` on `enqueue_turn`, kept as `harness.SentToFix`), or a person asked for the fix in this conversation, until they
ask only to check or talk there. A dispatch
carries the person who answers for it, so its turn may be one nobody else answers for; it holds for that turn, and for
each later one canopy itself starts there to go on with the work (its wait for a pull request ended, or its run was cut
off: `sent_to_fix.carry_on`), never one that a person's or another agent's message started. It ends when the sender may
no longer set the status. The agent is a member of the finding's workspace, in its own
organisation, and for a project's or a group's finding reads that learning itself (`fixer._reads_subject`). It reads what a brief carries (`fixer.WORDS`), and of the evidence only quotes from sessions its login may
read (`source_sessions`); `evidence_withheld` counts the rest. The same link serves a failure investigation →
[api-turns-and-routing.md](api-turns-and-routing.md) § Auto-debug (`tests/test_an_agent_sent_to_fix_a_record.py`).

**A scheduled check records its own result.** A schedule may name the ONE finding whose fix it checks (`checks` on
`create_schedule`, kept as `harness.ScheduleCheck`), judged as a dispatch is when it is made: whoever makes it may set the
finding's status. Each turn its clock starts, never Run now, is sent to that finding, with the person who answered for
the making, though nobody answers for the schedule itself. It sets `done` with proof, or `open` with `why` when the fix
did not hold, from open, accepted or done; nothing else. Each check records one result, a carried-on one included, and none once a
person has set the status, or said the same one again, since it started (`fixer.Sent.take_result`). An agent whose turn
may set the finding's status anyway is not held to this: being sent never narrows. An edit of more than its pause or notices, with a
login that could not have given `checks`, drops the link and says so (`schedule_services._recheck`, `tests/test_a_scheduled_check_records_its_result.py`).

**When it happened** (`apps/brain/happened.py`): `happened_at` is the time of the message its evidence quotes, read not
stored; `last_seen_at` is when a run last read of it, often a day later. Compare a fix with the first, never the second.

**On the project's task list** (`to_task.py`, `POST …/outputs/{id}/task`). A finding about a project (never an update or
a page) becomes ONE task of that project, by whoever may set its status and work there. `BrainOutput.task` is the link
and only the server writes it. The task gets the title and a link back, no more, since more people read a project's
tasks than its learning; a removal that empties the finding takes the title off the task (`taken_back`). Where a project
keeps its learning to its people no task is made. The task's end never settles the finding: the page offers "Mark done"
to whoever may (`findings.actor_may_set`). `GET …/outputs/?project=<workspace>/<handle>` is one project's findings.

**Reopened.** A done finding set back to `open` or `accepted` (`findings.set_status`) records `brain.finding.reopened`
(`facts.reopened`): the people saying its fix did not do it. An agent must say `why`. The reason stays
on `fix_proof` (`findings.REOPENED`) through later reasons and later fixes, and is read as `reopened_why`.

**How the change was started** (`facts.initiative_of`), on the decided and done facts: `unprompted` (an agent in a
turn no person asked for: a schedule, a learning run, its own work), `asked` (an agent in a turn a person asked for:
their chat, their dispatch, carried through `turn_asker.asking_person`), or `person` (a person acting as themselves).
The schedule's creator answers for a scheduled turn (`turn_asker.accountable_person`) but did not ask for it, so it is
`unprompted`.

A run names what an output is with a `key`. An emit whose kind and key match an output of the same learner, subject and
workspace that is still active and `open` or `accepted` is a repeat and folds into it (`findings.match`, `fold`): `seen`
counts it, the newer words replace the old, and this run's reads join the lineage, so a removal of any session either
run read still reaches it. A `dismissed` one takes a repeat the same way while it is within its target's cooldown
(`budget.dismiss_cooldown_days`, from when it was dismissed) and **stays
dismissed**: a sighting, not news; after the cooldown a repeat is a new output. A `done` one takes a
repeat only when every message it quotes was written before it was done (`happened.all_before`): a run read it late, so
it is a sighting, and the status, words and judgment stay. Any other repeat of it is a new output naming it (`BrainOutput.recurs_of`, `findings.came_back_of`; `came_back` on the page), a fix that
did not hold. It carries what was tried (`tried`, `opinions.tried`), and an agent asked to fix it is told to find out why
that failed and make a different fix. A repeat spends no output of the run's budget. Every emit that makes or folds into an output adds a
sighting (`BrainOutput.sightings`, `findings.sighted`). A finding's reach (`findings.breadth`) is its distinct cited
sessions and the distinct people in them across every fold (`OutputLineage.participant_scope`): a `system` finding in
one session is a `single session`, in two or more a `pattern` (`findings.breadth_label`); a one-off is labelled, never
refused.

**A review of a finding is not a sighting of it** (`apps/brain/reviewing.py`). A session that goes through findings, or
was opened about one, says the problem's words without having the problem. An emit that repeats a finding (or brings back
a done one) and cites such a session is refused, naming it: the words quoted come after the session first opened that
finding, or their own line names it. What the session went through before it opened the finding still counts.
A project's update or a contributor's page (`needs.READING`) is words to read, not a problem that can recur, so a session
that opened or named one may still bring it up to date.

**Taking a session back out of the count** (`apps/brain/uncount.py`,
`POST /api/w/<ws>/brain/outputs/{id}/uncount` with `session_id` and `why`, the `uncount_output` tool). One counted before
that, or wrongly, is taken out by the people who set the finding's status. It stops being cited and its quotes leave the
evidence, so reach, `happened_at` and rank follow; its lineage row stays, so its removal still reaches the finding. A
sighting goes only when the run that made it had read no other session the finding cites; one that may rest on another,
or whose run is not known, stays and the answer names it (`left`). Refused: a merged finding (take it out of the one it
went into) and a finding's only session (dismiss it). It changes no status and no words: correct those with a
restatement. A note stays on the body (`uncounted`), and a later run is refused the words the session held by then; what
is said in it afterwards may count. An `output.uncounted` event records it, without the reason's words.

A run is told the open findings its learner already holds for its subject and workspace (`findings.open_for`, in the
run context's `open_findings`: id, key, title, sightings, most recently seen first, capped) and told to reuse a key for
the same problem; it may also name the finding outright (`brain_emit`'s `same_as`, `findings.match_id`). It is told
the ones dismissed within the cooldown too (`findings.dismissed_for`, `dismissed_findings`, most recently dismissed
first, capped), as "don't re-raise unless something changed".
**Why** (`BrainOutput.status_why`, `why` on the status route): the reason a person gives, on the page or in a
conversation about the finding, is shown on it and sent quoted with both lists, to be applied to findings like it. That
is how a learner learns what people want from it. The next status replaces it; the same status adds only the reason. The page's copy of a run's context leaves both lists out
(`state.context_shown`): who sees a run is not who sees its findings. Two outputs
that are one problem are merged (`POST /api/w/<ws>/brain/outputs/{id}/merge`, by the rule that sets a status, on both;
`findings.merge`): the kept one takes the other's sightings, lineage and a `merged_from` note, the other becomes
`duplicate` with `merged_into`, a repeat of its key folds into the kept one, and an `output.merged` event records it.
Both are of one learner, workspace and subject, or of two project learners about one subject (below), or a system
learner's finding about one agent goes into its finding about the workspace, because the same people read both (`findings._may_be_one`). A repeat of the agent's key by its later
runs is a sighting of the kept one and leaves its words as they are; those runs are not told of it.
An open or accepted finding no run re-saw within the fade window of its type is **faded** (`findings.faded`,
computed, nothing deleted). The window is by its body's `type`, else its `signal` (`budget.fade_days_for`,
`budget.FADE_BY_TYPE`, under the target's own settings).
A faded finding is left out of runs' context, listed last on the page, fresh again when a
repeat folds in or someone sets it open or accepted (`set_status` moves its `last_seen_at`).

A month after it happened, or after somebody last checked it (`checked_at`), a live finding is **due a re-check**
(`apps/brain/recheck.py`; `recheck_due` on it, `status=recheck` on the list). Fading asks whether learning read of it
again; this asks whether it is still true. It closes nothing: who looks closes it with what overtook it, or says it still
holds (its own status again, or a restatement), which starts the month again. The steps are canopy's
`brain-recheck` skill; an agent that manages learning runs them.

## One problem, several learners and several things (`apps/brain/alike.py`, `apps/brain/concerns.py`)

There is one Brain. A specialty, a project and an agent are things a finding is about, not separate learners each with
its own copy of the problem.

**Two learners, one problem.** Findings of two `project` learners about the same subject have the same readers
(`alike.same_readers`: same workspace, subject and audience), so they may be one. A run's context lists the other
learners' open findings on its subject (`others_findings`) and it names one with `same_as`; the finding keeps its words
and gains the sighting. Each knowledge tick `alike.look` pairs open ones that share at least half the sessions of the one
citing fewer (`SESSIONS_AT`) and enough words (`WORDS_AT`), and merges them: into the one somebody took up, else the one
learning is surer of. The kept one lists what it took in (`took_in`), and a person who may set both takes one out again
(`…/apart`, `findings.split`): it gets back its status, sightings and quotes (`BrainOutput.merge_took`), and the two are
never merged again. Where both were taken up, or neither learner may read what the other rests on, each shows the other as
`looks_like` instead, for a person to merge (`…/merge`) or keep apart. A project's finding and its learning group's have different readers and are never one.

**Consent follows.** `OutputLineage.learners` names each other learner whose reads fed a finding, and
`cascade.lineage_reason` judges the row for all of them. A merge is refused when the kept finding's learner may not read
what the other rests on, and keeps everyone who was in a session when either read it (`participant_scope`). Not reached: a session with no person in it, whose owner answers for it when it is read but is
not in its scope (`cascade.removed_reason`), merged or not; a run is told only of findings resting wholly on sessions its own learner may read, and adds
to one only if that finding's learner may read all the run has read.

**What it affects, and what has to change** (`apps/brain/places.py`). The subject of a finding is where the problem was
seen; `BrainOutput.fix_in` is the one thing that has to change: a product, one of its areas, a project, an agent or a
specialty's skill. They are often different, so one is never taken from the other. A run asks for a shortlist
(`brain_places`, in plain words), is given at most `SHORTLIST` candidates with what each is about, and names one in
`brain_emit` or none: unsure means none. It gets whole products first and a product's areas with `within`, and only
places it could name anyway. Words only rank them: the run chooses, and `emit` checks that the place exists.

The finding is then on the list of that thing (`places.homes`): the project, the agent, the specialty of a skill, or the
product whose area or repository it is. Nobody has to own the thing. Its owner (a project's lead, an agent's owner,
`Product.owner`) is asked its question; with none it is asked of nobody and only listed. The subject's own page shows it
under "Handled elsewhere". A project's task list takes it; a product or an agent has none to offer. It stays with its
subject when the thing is in another workspace than the finding, is a repository of no product, or is a project that is
closed, personal or keeps its learning to its people, and when the subject does the last two. Who may read it never changes
(`outputs.visible_to`). A choice only the subject's people can make is a finding of its own, with no `fix_in`. Whoever may
set its status may say otherwise (`POST …/outputs/{id}/home`, `set_output_home`), and no later run changes what they said.

**Everything a finding touches lists it** (`places.about`, `GET …/outputs/?on=<type>:<key>`): a project, product, area,
repository or agent lists what is about it, what has to change in it and what names it, in any workspace of the read, to
those who may read each. The Learning pages of a project, a product and an agent are one list (`LearnedList.tsx`).

**One problem found about two projects** has two sets of readers, so it is never merged. Findings on one list that read
alike name each other (`also_found`, `alike.elsewhere`) to whoever reads both. Only findings of one list are compared, at
most `MAX_COMPARED`, so this grows with a list and not with everything found.

**What it also concerns.** `body.facts` names other projects, agents, repos, areas and a specialty's skills;
`brain_read` gives each session's `may_name`. A skill (`skill:<specialty id>/<skill>`) may be named only when a cited
session loaded it, from the call log (`concerns.skills_used`); a session with no canopy turn has none. What it
names lists the finding (`GET …/outputs/?project=`, `?on=`), still only for those `outputs.visible_to` already lets
read it. A reader is given the names of projects they read (`concerns`), never `body.facts` itself, and
a skill never enters the knowledge graph. A specialty that is personal, of another organisation or keeps its learning to its
people is not named.

## How sure, and what happens next (`apps/brain/judgment.py`)

A `finding` carries a **judgment** (`BrainOutput.judgment`, required by `brain_emit`; its parts are the `judgment`
module docstring): how sure, on what basis, the stakes, the next step (`route`), a prediction checked by a set day, and
the link of the work on it. High stakes never route to `act` (an agent shipping the fix itself). A repeat brings the newer judgment, but a prediction still waiting stays, so a finding seen every week is still checked.
The run that saw it last adds the `link` of its own fix by emitting it again: no sighting, and the finding's words stay.
A new finding whose `link` is a pull request one of its cited sessions opened and merged is refused (`emit._shipped_there`):
that session was the fix. A repeat, or one that came back after being done, still takes such a link.

**A question goes with the words it was asked with** (`judgment.older`). Only a `finding` must bring a judgment, so a
repeat of another kind may change the words and bring none. The first one that does writes a hash of each thing the finding
said (`judgment.words`: its title and body fields, without case, spacing, empty fields, labels, evidence and the fixer's
note) beside the question, and the question is out of date while the finding says something not among them. It is then put
to nobody (Home, `answer`, a fix's yes) and shown as out of date (`question_out_of_date`) until a repeat with a judgment or
a restatement says it again, or the words are back. A status never changes that. A merge puts a twin's current question in
the place of one that is out of date (`judgment.take_question`), and a split gives it back. A run is told the question of
each open finding that asks one, and whether it is out of date. Migration 0061 marked the ones held
before this that nobody had checked, restated or set a status on, where only one judgment ever came; in doubt it left them.
A run that saw a finding before it was restated does not undo that by sending again the judgment that was replaced: only
its link is taken, and the restated words and question stay (`judgment.restated_over`). What it newly asks is asked.

A later run of the same learner, subject and workspace is told the predictions whose day has come (`predictions_due`) and
marks each held or not with what showed it (`brain_mark_prediction`, `POST /api/brain/run/prediction`) and `because`: what a
miss was (a weak fix, a wrong cause, no fix yet, a claim that tested something else, ...) or what a success rests on (seen
working, read in the code, not met). `GET /api/w/<ws>/brain/autonomy` counts the judged fixes by it (`reasons`); it never
changes which fixes held. A marked one is
kept with the confidence it was made at (`scored`), and the scorecard counts them per band of confidence. An open finding
is said again by the people who may set its status, or an admin agent under the same rule
(`POST /api/w/<ws>/brain/outputs/{id}/restate`): its judgment and its words, never its evidence, as an `output.restated`
event that names what changed and not the words.

## Whether a person has looked (`apps/brain/opened.py`)

Agents write findings, set their status and ask about them, so a finding can look busy that no person ever saw. Each one
says whether a person opened it on a page (`opened`, from `POST /api/brain/outputs/{id}/opened`, which the page sends and
an agent's call does not count for) and when a person last set its status themselves (`person_said_at`). A yes or
no, never who, how many or when they looked; neither is sent for a finding about a person, nor to an agent sent to fix one. With neither, its question is an agent's idea nobody has shown
interest in: an agent settles it or leaves it, and does not take it to a person.

## What a finding needs next (`apps/brain/needs.py`)

`needs.of` is the one rule, sent as `needs` on every output. The page lists each as its
own group, `answer` first (**Your answer**), apart from `start` (**Ready to hand off**), so the few only a person can
decide are not lost among the ones an agent can take:

- `answer`: open, and its next step is a person's to choose (`route: owner`), however sure the learner is.
- `start`: open, still at least `needs.SURE` sure (`sure_now`, below), nothing to choose: an agent can take it on.
- `working`: accepted.
- `watch`: a fix went out and it is too soon to say the problem stopped (`after` is `watching`).
- `wait`: open but unsure (by now), unrated, held (`route: hold`), faded, or asking a question older than its words.
- `read`: an update or a contributor page, which is read and not fixed.
- `closed`: stopped, dismissed or a duplicate.

`rank` is `review.score`, the order inside a group: `impact` (`review.impact`, severity and stakes in one word), times how
sure to be of it today. Those, and when it last happened, are what each row shows, so the order explains itself; what else a finding reached only settles ties. Deciding one takes its row
off the list, with an Undo (`components/UndoBar.tsx`). One handed over keeps its row, with the link to its conversation
(`fix_session`, only when the viewer reads it).

**How sure falls with age** (`judgment.sure_now`, sent as `sure_now`): the stated confidence, halved every
`judgment.HALF_LIFE_DAYS` since it last happened (not since it was read) or was last checked, whichever is later. A
repeat or a check makes it new again. Nothing is dismissed for being old: a dismissed finding swallows its repeats for
its cooldown, so an old one that is still true would go quiet, where one that merely faded comes back by itself. The
stated confidence is kept as it was, because calibration is scored on it.

The outputs list takes `status=live`, `closed` or `recheck` as well as one
status, and `GET /api/w/<ws>/brain/outputs/{id}` reads one, so a link opens a finding however old it is.

## Whether it works for the people it is for (`apps/brain/opinions.py`)

Status says what was done with a finding, and an operator agent sets most of them, so status alone never says a learner is
good. Nobody is asked whether a finding was useful: what they do with it, and the reason they give (Why, above), says
so. Beside it stand what happened after a finding was done (`after`) and the learner's own
record at that confidence (`record`). The scorecard counts, per target, how many findings a person decided, how many
came back, and why a target that is on has never run.

**A fix is done when the problem stops, not when it ships.** `status` `done` records that a fix went out. The page shows it
as **Fixed, watching** for `opinions.WATCH_DAYS`, and as stopped only if it has not come back by then; the scorecard counts it
under `done` only from then (`fixed` before). It came back (`opinions.returned`) when a repeat cites a session that began after
the fix was in place, or when a check of its prediction made after the fix found it had not held. The second matters: a run
that names the repeat with another key folds into nothing, so "not seen again" alone flatters. Such a check opens the finding
again by itself (`judgment.mark`, `findings.reopen`), with the reason as its `why`. What a check saw only in sessions that
began before the fix was in (`sources` of the mark, dated by the server) says nothing of the fix: nothing is counted, the
finding stays done, and the claim is due again `judgment.AGAIN_DAYS` later. A fix whose problem happens less often but did not
stop still counts as not held; `progress` says beside it how many those are (`less_often`).

## Run health (`apps/brain/health.py`, `alerts_run_health.py`)

A finding must quote a session the run read, so a run cannot write one about its own trouble. Run health carries
that instead, as counts and kinds, never a session's words: each finished run gets a verdict (`health.verdict`, from
the reads never acknowledged and what its own turn reported with `brain_report`; a failed turn has its own alert). The scorecard lists each target's latest runs
with theirs and the runs list shows it per run. A run with trouble is looked into like a failed turn: its end opens a
failure investigation for each separate fault and one debug turn for all of them (`health.investigate`,
`auto_debug.on_turn_troubles`), except one that only said where its budget ended. A fault an open investigation already
has, going by what the run said of it and the sessions it named, counts there whatever kind it was filed under. One
the run says an open pull request fixes (`fixed_by`, read from GitHub when it is reported) sends nobody to look: it counts on the investigation
that pull request came from, else stays on the run. While a target's latest finished run could not read (`health.could_not_read`) it has a
`learning_run_health` alert, which the next run that reads ends, or the fix of its fault when nothing is left to read (`alerts_run_health._over`): the operator agent's and silent after one such run, the
accountable person's after two in a row that no agent has in hand (`alerts_run_health._in_hand`). A run that read what it was served and left notes raises no alert.

## What learning may fix by itself (`apps/brain/autonomy.py`, `GET /api/brain/autonomy`)

Earned by fixes that hold, never by agreement with people, who decide too few findings to earn anything with. The module
docstring says which fixes are judged and how; `LEVELS` says what each level works. A level is how readily a finding is worked
(how lately it happened, in how many sessions, how sure learning still is), never a number of fixes: an operator works
everything it offers. The share that held is read as the lower end of its Wilson interval (`bounds.wilson_lower`), so few
fixes earn little, and the level falls as it rises, down to nothing when more fixes fail than hold (`STOPPED`).

A workspace's owners and admins may choose a level instead, for at most `pace.MOST_DAYS`, for it and what is below it
(`PUT /api/brain/autonomy/level`, `apps/brain/pace.py`); when that ends the earned level is back by itself. `Maximum` is only
ever chosen. It also has learners read until they have caught up, whatever their targets' runs and outputs a day (`budget`).
`STOPPED` stands whatever was chosen.

The read returns the record, the level in force, the one earned and the one chosen, what was started today, the same record
after `EARLY_DAYS` (a first look at the newest fixes, which earns nothing) and the open findings the level offers
(`may_fix`); an operator agent works from that list and never from a rule of its own. A finding routed `act` is left out while
a learning run that emitted it or saw it again is at work (open and within its time limit), since that run fixes it before it
ends. Anything that needs a
person's choice is on it at no level. High stakes are on it only when the fix just makes something stricter:
`judgment.stricter` says what it then refuses, hides, narrows or records, and is left empty when any part gives access, spends,
changes consent, sends to people, deletes data or takes away what people use. The Setup and audit tab shows it (`frontend/src/pages/brain/Autonomy.tsx`).

## The shadow auto-decider (`apps/brain/autodecide.py`)

Every hour `autodecide.sweep` proposes `accept` or `dismiss` for each open finding by deterministic rules (the module
docstring) and stores it on the finding (`BrainOutput.shadow`, with a `brain.finding.shadowed` fact). **It changes no
status and opens no gate.** When a person makes the finding's first decision, the decision fact records the proposal and
whether they agreed, which Pulse counts. The accept rule trusts a confidence band only by the Wilson lower bound of people's
acceptance in it (`MIN_BAND_PRECISION`, `MIN_BAND_DECIDED`).

## The weekly review (`apps/brain/review.py`, `GET /api/brain/review`)

A person is asked to decide at most `review.CAP` findings a week, never the whole inbox: those that need an answer or
are ready to start (`needs`), ranked by `review.score`. Only findings they may
decide (`findings.acts_for`), as themselves only. On the Learning page each group is in the same order.

A question (`needs.ANSWER`) also goes to Home (`apps/brain/attention.py`), to one person: whoever owns what has to
change, else what it is about (`attention.asked`), never every admin who could answer it, and to nobody when what has to
change has no owner. Three at a time; the rest wait on the Learning page. It
is written in everyday words (`apps/attention/plain.py`): `emit` refuses one that is not.

## Brain's record (`apps/brain/facts.py`)

Every analytics fact about learning is written through this one module, where its event happens: a finding raised,
decided (its first decision, a merge included), done (with its initiative and how many references it carried),
evidenced (references added after it was done), shadowed; a prediction checked; a run finished with how much it
read and whose words were in it. Closed words and ids only. Pulse's Learning lens counts them (pulse.md); the backfill
writes the same shapes (`backfill_activity --only findings`), and `--only initiative` puts an initiative on past
decided and done facts from the status change their workspace logged (who acted, and for an agent its turn), or
`unknown` where that log does not say.

## Random audits (`apps/brain/audits.py`) and "is it getting better" (`apps/brain/progress.py`)

Precision measured on the findings people chose to decide flatters a learner, and a count of findings says how busy it was.
So once a week `audits.draw` makes a **round** for each workspace a system learner covers whole, two days after the week
ends: `SESSIONS` sessions started in that week and as many from the four weeks before, drawn uniformly from every session
the learner may read (read or not), half with a person's words in them and half with none so that more automatic runs do
not look like fewer problems, and findings raised in each span: `FINDINGS` of a
problem and, drawn apart because they are few, `IMPROVEMENTS` of an improvement (`audits.is_improvement`). The learner's operator agent judges them
in its own turn (`GET /api/brain/audits`, `POST …/{id}/label`), through a fresh agent that knows nothing else:

* a finding: is the problem (or the need for the improvement) real, is the cause right, would the fix stop (or meet) it;
* a session: how many separate problems, of which types, and how many improvements it clearly showed a need for though
  nothing broke. Only once that is saved does the answer show what the learner had
  found there, and the labeller says how many of its own, of each, are among them (`POST …/{id}/match`).

**Blind**: no week, no stated confidence, nothing of what the learner found before the label is in. **Same grader**: now
and before are mixed in one round, so a stricter model next month is not read as Brain getting worse. What Brain did about
a session counts only up to two days after its week, so older sessions have no head start. A label is written once and
changes nothing: no finding, no level learning earns (`autonomy`), no fact's verification (`knowledge.project`). Only
counts and types are kept, never what went wrong in words.

`GET /api/brain/progress` reads the answers, for whoever manages learning there: per part of Brain's work a share now, the
share before and a verdict by the two-proportion test (`outcomes.verdict`; under 20 on a side is `too_few`). Sessions with
a problem, sessions read, problems caught, findings that are real, causes right and fixes right come from the latest round;
fixes that held (`autonomy.judged`) and runs that went well (`health.verdict`) are counted from the record. It heads the
Setup and audit tab (`frontend/src/pages/brain/Progress.tsx`). Pulse's Learning lens counts the same labels by the week
they were made (pulse.md).

**By kind.** Each part says what it is `about`. Problems and improvements are never pooled: an improvement has its own caught,
real and fix parts, and `imp_helped` (did the number it named as its outcome signal move) where a problem has `held`.
`progress.found` counts what became of the problems, improvements and project ideas raised in each of the last weeks, over
the outputs the reader may read; no audit judges an idea. `place` (does a real finding name the right place to change) is asked of
both kinds together; a label that was not asked it is counted nowhere. Ada runs a round with her `brain-measure` skill.
