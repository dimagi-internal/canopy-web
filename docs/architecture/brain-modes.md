# Modes: how a learner reads (`apps/brain/modes.py`, `lanes.py`)

A **mode** says what a run reads, when one starts and which learners' questions it asks: one row in `modes.MODES`, found
from the learner (`mode_of`). `system`, `project`, `team`, `judge`, `patterns` and `person` ask their own learner's
questions. **`general`** (the learner `general-learning`) reads each finished session once and asks what System learning
and Project learning ask. Every mode can be aimed at the same place at the same time: what one read does not count as
read for another, so two can be compared on the same sessions.

- **Lanes.** A run that asks several learners' questions has a lane for each learner and subject it may file under
  (`system-learning`, `project-learning:<id>`). Each output names its `lane` and is that learner's from then on: consent,
  audience, folding, predictions, statuses and fixes are its rules. General learning holds nothing itself, and its purpose
  class is not one a person agrees to, so anything that does not know of lanes reads nothing for it.
- **Nothing is asked that was not agreed to.** Everything a run reads sits in one conversation, so a run reads only
  sessions that may all be asked all of its lanes' questions, and none that could be asked one more: that one is another
  run's. The lanes are chosen as the run starts, for the sessions most worth reading, and kept on it (`BrainRun.lanes`).
- **Whose lanes.** A project has one when project learning is already on for it, or when the run is aimed at it. Aimed at
  one project, a run files for no other. The system lane is the nearest list already kept, at the workspace or above, and
  only when whoever aimed the run manages learning there now (an agent and the person it did it for, both). The run's agent must operate each lane's learner there.
- **What a run is told.** Of findings already held, only those resting on sessions that every one of its lanes may read
  (`alike.tellable`) and that everyone who reads any of its lanes reads too (`lanes.read_by_every_lane`), so a title
  never crosses from one question's sessions, or readers, to another's. So a run with a project lane is not told of the
  system list. It may file again what it was not told of; a repeat by key still folds, and joining the rest is for a step
  that looks across findings, not for the reader of sessions.
- **Finished.** A mode may wait for the session to be over: `canopy_sessions.staleness.finished_q`, canopy's own rule
  (closed, or nothing holds it any more). An agent's `finished` handback is not it, since its person may still answer.
  `targets.start_finished` asks every two minutes and starts a target's run when one is due and none is open; the target's
  schedule is the fallback, and switching it off or pausing it stops both.
- **Removal.** A run is judged by each of its lanes: dropping one class takes back that lane's outputs, and the run's
  conversation with them. A rule naming General learning reaches what it found for the others (`OutputLineage.learners`).

A session left open for weeks is read only when it closes, and one tied to a project later is read again, whole.
