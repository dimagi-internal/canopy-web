"""The AskUserQuestion dialog as current Claude Code draws it.

Captured from a live emdash session over CDP. The tab strip no longer boxes its
tabs or draws arrows ("  Ask  Dec goals ✔   Comments   Submit"), the free-text
row reads "Type something else", and the review tab drops "Ready to submit your
answers?". Each of those left a web answer filled in but never submitted.
"""
from canopy_runner.menu import TAB, find_menu, plan_step

FIRST_TAB = """\
─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
  Ask  Dec goals   Comments   Submit

  │ Which goals go on December's list? (Carries use the November wording exactly; use Other to add your own.)
  ❯ 1. [ ] Close GiveDirectly Connect Livelihoods
           Carried from November (Success - Continue). The deal is at Stage 6, $130K, and closes 12/15.
    2. [ ] Get 2.5M of Bucket 1 in the pipeline
           Carried from November (Failure - Continue). Your note: RenPhil is the main target.
    3. [ ] Close the GiveWell Connect Interviews renewal
           New. The opp is $1.26M at Stage 6 (In Negotiations) and closes 12/15.
    4. [ ] Good Steele Q3 board deck review
           New. It's on Thu 12/11 with Steele Foundation, before your Philadelphia flight.
    5. [ ] Type something else
       Next

  ↑/↓ to navigate · ←/→ to switch · Space to toggle · Esc to cancel
"""

FIRST_TAB_TICKED = """\
─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
  Ask  Dec goals ✔   Comments   Submit

  │ Which goals go on December's list? (Carries use the November wording exactly; use Other to add your own.)
  ❯ 1. [✔] Close GiveDirectly Connect Livelihoods
           Carried from November (Success - Continue). The deal is at Stage 6, $130K, and closes 12/15.
    2. [✔] Get 2.5M of Bucket 1 in the pipeline
           Carried from November (Failure - Continue). Your note: RenPhil is the main target.
    3. [✔] Close the GiveWell Connect Interviews renewal
           New. The opp is $1.26M at Stage 6 (In Negotiations) and closes 12/15.
    4. [ ] Good Steele Q3 board deck review
           New. It's on Thu 12/11 with Steele Foundation, before your Philadelphia flight.
    5. [ ] Type something else
       Next

  ↑/↓ to navigate · ←/→ to switch · Space to toggle · Esc to cancel
"""

SECOND_TAB = """\
─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
  Ask  Dec goals ✔   Comments   Submit

  │ Notes comments for G2 (Eleanor Crook, Failure - Drop), G3 (GiveWell scoping, Success), G4 (Tarrytown, Success) and G5 (GiveDirectly,
  │ Success - Continue). Write one line each, e.g. "G2: … / G3: …". "none" is fine.
  ❯ 1. None for all four
       I'll leave the Notes cells for G2–G5 empty.
    2. I'll type them
       Use Other to type G2–G5 comments.
    3. Type something else

  ↑/↓ to navigate · ←/→ to switch · Enter to select · Esc to cancel
"""

REVIEW = """\
─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
  Ask  Dec goals ✔   Comments ✔   Submit

  Dec goals:  Close GiveDirectly Connect Livelihoods, Get 2.5M of Bucket 1 in the pipeline, Close the GiveWell Connect Interviews renewal
  Comments:   repro free text from the runner

  ❯ 1. Submit answers
    2. Cancel

  ↑/↓ to navigate · ←/→ to switch · Enter to select · Esc to cancel
"""

Q1 = ("Which goals go on December's list? (Carries use the November wording "
      "exactly; use Other to add your own.)")
Q2 = ("Notes comments for G2 (Eleanor Crook, Failure - Drop), G3 (GiveWell scoping, "
      "Success), G4 (Tarrytown, Success) and G5 (GiveDirectly, Success - Continue). "
      'Write one line each, e.g. "G2: … / G3: …". "none" is fine.')
QUESTIONS = [
    {"index": 0, "question": Q1, "multi_select": True,
     "options": [{"label": "a"}, {"label": "b"}, {"label": "c"}, {"label": "d"}]},
    {"index": 1, "question": Q2, "multi_select": False,
     "options": [{"label": "None for all four"}, {"label": "I'll type them"}]},
]


def test_the_plain_strip_parses_before_any_tab_is_answered():
    menu = find_menu(FIRST_TAB)
    assert menu.tabs == ["Dec goals", "Comments", "Submit"]
    assert menu.needs_submit
    assert menu.question == Q1


def test_a_tick_on_the_strip_does_not_weld_submit_to_a_tab():
    """The ✔ after an answered tab is a mark, not a tab-box glyph: read as one,
    it would split the strip into ["Ask  Dec goals", "Comments   Submit"] with
    no Submit tab, and the driver would stop one step short of submitting."""
    menu = find_menu(FIRST_TAB_TICKED)
    assert menu.tabs == ["Dec goals", "Comments", "Submit"]
    assert plan_step(menu, QUESTIONS, [[1, 2, 3], []]) == [TAB]


def test_the_boxes_are_toggled_on_the_first_tab():
    assert plan_step(find_menu(FIRST_TAB), QUESTIONS, [[1, 2, 3], []]) == ["1", "2", "3"]


def test_free_text_finds_the_type_something_else_row():
    menu = find_menu(SECOND_TAB)
    keys = plan_step(menu, QUESTIONS, [[1, 2, 3], []], [None, "hello"])
    assert keys == ["\x1b[B", "\x1b[B", "text:hello", "\r"]


def test_an_unanswered_single_select_tab_moves_on():
    assert plan_step(find_menu(SECOND_TAB), QUESTIONS, [[1, 2, 3], []]) == [TAB]


def test_the_review_tab_without_its_heading_is_still_the_review():
    menu = find_menu(REVIEW)
    assert menu.is_review
    assert plan_step(menu, QUESTIONS, [[1, 2, 3], []], [None, "x"]) == ["1", "\r"]
