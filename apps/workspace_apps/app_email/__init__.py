"""App email: everything between an action's declared email and the provider.

Design, and why each rule is there: docs/architecture/app-email.md. In reading order:

* `words.py`   — an email's text from a record, who typed each value, and the footer and MIME canopy adds.
* `checks.py`  — what looks like a mistake or spam in one finished message. Pure: no database.
* `control.py` — the four switches, an admin's approval of each message, suppression, the caps.
* `outbox.py`  — an action writes rows here (`write`); a person confirms, releases, discards, undoes.
* `sender.py`  — the one place that calls the provider: claim once, send, record the answer; its events.
* `screen.py`  — what the Email screen reads.
"""
