"""The AskUserQuestion dialog as Claude Code 2.1.349+ draws it: a lowercase footer.

Captured over CDP from a live emdash session on Claude Code 2.1.350. The footer
now reads "… · space to toggle · esc to cancel"; matched case-sensitively, every
such dialog read as prose, and a person's answer from the web was dropped as
"no dialog on screen now".
"""
from canopy_runner.menu import TAB, find_menu, plan_step, question_index

QUESTION = (
    "Which ace-web screens should go in the Trickle Up deck? Recent ace-web work added a "
    "Program design tab, a \"Built from\" view (which library program a run came from) and a "
    "Start Build Run banner on the Runs tab, but none of those PRs has screenshots. If it's a "
    "different screen, paste its URL via Other."
)

SCREENS = """\
─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
  Ask  Screens   Capture   Submit

  │ Which ace-web screens should go in the Trickle Up deck? Recent ace-web work added a Program design tab, a "Built from" view (which
  │ library program a run came from) and a Start Build Run banner on the Runs tab, but none of those PRs has screenshots. If it's a
  │ different screen, paste its URL via Other.
  ❯ 1. [ ] Program design tab
           The library program's components and picks, shown on the opportunity
    2. [ ] Built from view
           Links a run back to the library program it was built from
    3. [ ] Runs tab / Start Build Run
           Starting a build from the library and watching the run
    4. [ ] Run phases view
           The Smallholder Seasonal v0.7 run with its phases and outputs
    5. [ ] Type something else
       Next

  ↑/↓ to navigate · ←/→ to switch · space to toggle · esc to cancel
"""

QUESTIONS = [
    {"index": 0, "question": QUESTION, "multi_select": True,
     "options": [{"label": "Program design tab"}, {"label": "Built from view"},
                 {"label": "Runs tab / Start Build Run"}, {"label": "Run phases view"}]},
    {"index": 1, "question": "How should I get the ace-web screenshots?", "multi_select": False,
     "options": [{"label": "You log in and capture (Recommended)"}, {"label": "I'll paste them"}]},
]


def test_a_lowercase_footer_is_still_a_dialog():
    m = find_menu(SCREENS)
    assert m is not None
    assert m.tabs == ["Screens", "Capture", "Submit"]
    assert [(o.number, o.checked) for o in m.options] == [(n, False) for n in range(1, 6)]
    assert m.selected == 1


def test_the_whole_gutter_question_is_read_not_its_last_line():
    assert find_menu(SCREENS).question == QUESTION


def test_the_screen_matches_its_declared_question_and_toggles_the_boxes():
    m = find_menu(SCREENS)
    assert question_index(m, QUESTIONS) == 0
    assert plan_step(m, QUESTIONS, [[1, 2, 3, 4], [1]]) == ["1", "2", "3", "4"]


def test_a_lowercase_footer_does_not_open_prose_to_parsing():
    # The relaxed case must not make an agent's own numbered list a dialog: no
    # footer, no cursor at the bottom, so still nothing.
    prose = "Here is the plan:\n1. Read the file\n2. Change the thing\nesc is not a footer here\n"
    assert find_menu(prose) is None


def test_ticked_boxes_move_to_the_next_tab():
    ticked = SCREENS.replace("[ ] Program", "[✔] Program").replace("[ ] Built", "[✔] Built") \
        .replace("[ ] Runs", "[✔] Runs").replace("[ ] Run phases", "[✔] Run phases")
    assert plan_step(find_menu(ticked), QUESTIONS, [[1, 2, 3, 4], [1]]) == [TAB]
