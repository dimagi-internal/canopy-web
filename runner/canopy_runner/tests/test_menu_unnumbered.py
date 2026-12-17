"""Dialogs Claude Code 2.1.350 draws with no numbers on their rows.

The folder-trust gate and the "Autocompact now defaults to 400k tokens" notice,
both captured over CDP from a live emdash session. Read as nothing, a send into
the session bounced off the dialog and nobody away from the laptop could clear
it. They are answered by walking the cursor, because a number key chooses
nothing here.
"""
from canopy_runner import hooks
from canopy_runner.menu import DOWN, UP, answer_keys, find_menu, plan_step

RULE = "─" * 141

TRUST = f"""\
❯ is the build green?
⏺ Yes — all checks passed.

{RULE}
 Accessing workspace:

 /Users/acedimagi/emdash/worktrees/canopy-web-05b9fcc4/emdash-c-this-is-a-test-of-canopy-s-menu-0c04-yb5oq

 Quick safety check: Is this a project you created or one you trust? (Like your own code, a well-known open source project, or work from
 your team). If not, take a moment to review what's in this folder first.

 Claude Code'll be able to read, edit, and execute files here.

 ⚠ This folder configures plugins

 Trusting this folder loads .claude/settings.local.json.
 Files here can run code and change settings without asking. Security guide

 This folder is part of the repository at:
 /Users/acedimagi/emdash/repositories/canopy-web
 Saying yes trusts that whole repository, including anything added there later, and its settings can run commands.

 ❯ No, exit
   Yes, I trust this folder and its repository

 enter to confirm · esc to cancel



"""

AUTOCOMPACT = f"""\
⏺ You chose all four screens, and you want me to sign in and take the screenshots myself.

✻ Brewed for 6s · done 4:14 PM

{RULE}
  Autocompact now defaults to 400k tokens

  Auto will now compact near 400k tokens instead of 1M. Quality should stay the same for most tasks at lower usage and cost, especially on
  long sessions. You can change your model's compaction threshold at any time with /autocompact.

  ❯ Apply (all models)
    Apply (Opus 5.5 only)
    Keep 1M

  enter to confirm · esc to close

"""


def test_the_trust_gate_is_a_dialog_with_its_question_not_the_scrollbacks():
    menu = find_menu(TRUST)
    assert menu is not None
    assert not menu.numbered
    assert [(o.number, o.label) for o in menu.options] == [
        (1, "No, exit"), (2, "Yes, I trust this folder and its repository")]
    assert menu.selected == 1
    assert menu.question == "Quick safety check: Is this a project you created or one you trust?"
    assert menu.title == "Accessing workspace:"


def test_the_autocompact_notice_is_a_dialog_headed_by_its_heading():
    menu = find_menu(AUTOCOMPACT)
    assert menu is not None
    assert [o.label for o in menu.options] == [
        "Apply (all models)", "Apply (Opus 5.5 only)", "Keep 1M"]
    assert menu.selected == 1
    assert menu.question == "Autocompact now defaults to 400k tokens"
    assert menu.body.startswith("Auto will now compact near 400k tokens")


def test_the_notice_still_reads_with_no_blank_lines_around_its_rows():
    tight = "\n".join(l for l in AUTOCOMPACT.splitlines() if l.strip())
    menu = find_menu(tight)
    assert menu is not None
    assert [o.label for o in menu.options] == [
        "Apply (all models)", "Apply (Opus 5.5 only)", "Keep 1M"]


def test_an_unnumbered_answer_walks_the_cursor_and_presses_enter():
    menu = find_menu(AUTOCOMPACT)
    assert answer_keys(1, menu) == ["\r"]
    assert answer_keys(3, menu) == [DOWN, DOWN, "\r"]
    assert answer_keys(None, menu) == ["\x1b"]
    moved = AUTOCOMPACT.replace("  ❯ Apply (all models)", "    Apply (all models)") \
                       .replace("    Keep 1M", "  ❯ Keep 1M")
    assert answer_keys(1, find_menu(moved)) == [UP, UP, "\r"]


def test_a_structured_single_answer_walks_the_cursor_too():
    menu = find_menu(TRUST)
    questions = [{"index": 0, "question": menu.question, "options": [{}, {}]}]
    assert plan_step(menu, questions, [[2]]) == [DOWN, "\r"]


def test_answering_from_the_web_presses_the_walk_not_a_number():
    class Emdash:
        sent = None
        def read_terminal(self, *a, **k): return TRUST
        def send_keys(self, task, keys, **k): Emdash.sent = keys
    assert hooks.answer_menu_with(Emdash(), "t", 2) == (hooks.ANSWERED, None)
    assert Emdash.sent == [DOWN, "\r"]
    outcome, screen = hooks.answer_menu_with(Emdash(), "t", 3)
    assert outcome == hooks.NOT_ON_MENU and screen["options"][1]["label"].startswith("Yes")


def test_it_still_fails_closed():
    # No footer: an agent's "❯" lines in its own output are not a dialog.
    assert find_menu(AUTOCOMPACT.replace("  enter to confirm · esc to close", "")) is None
    # Something drawn under the footer: a dialog is the last thing on screen.
    assert find_menu(AUTOCOMPACT + "⏺ and then the agent kept talking\n") is None
    # A row we cannot read (a description under an option) means we do not know it.
    described = AUTOCOMPACT.replace("    Keep 1M", "    Keep 1M\n       stay at one million")
    assert find_menu(described) is None
    # One row is not a choice.
    single = AUTOCOMPACT.replace("    Apply (Opus 5.5 only)\n", "").replace("    Keep 1M\n", "")
    assert find_menu(single) is None
    # No rule opening the dialog: its words cannot be told from scrollback.
    assert find_menu(AUTOCOMPACT.replace(RULE, "")) is None
